"""Named pipe server exposing face verification + credential retrieval.

Protocol: line-delimited JSON.  Client sends {"cmd": "...", ...}, server replies
with a single JSON line and closes the connection.

Commands:
  {"cmd":"ping"}
      -> {"ok":true,"pong":true}
  {"cmd":"verify"}
      -> {"ok":true,"match":bool,"distance":float,"real":bool}
  {"cmd":"unlock"}             # verify + return credentials on success
      -> {"ok":true,"username":"...","password":"...","domain":"..."}  (on match)
      -> {"ok":false,"reason":"..."}
  {"cmd":"presence"}           # single-frame presence probe
      -> {"ok":true,"present":bool,"real":bool,"mode":"recognition|detection"}
  {"cmd":"status"}             # service metadata for GUI
      -> {"ok":true,"uptime_s":float,"config":{...},"enrollment":bool}
  {"cmd":"reload_config"}      # re-read config.toml from disk
      -> {"ok":true,"config":{...}}
  {"cmd":"pause_camera","seconds":120}   # release webcam for N seconds so
                                          # the enrollment GUI can own it
      -> {"ok":true,"paused_until":float}
  {"cmd":"resume_camera"}                 # clear the camera lease early
      -> {"ok":true}
  {"cmd":"build_enrollment"}              # (re)compute embeddings from ENROLL_DIR
      -> {"ok":true,"count":int} | {"ok":false,"reason":str}
  {"cmd":"shutdown"}           # stop the service cleanly (tray Quit uses this)
      -> {"ok":true,"shutting_down":true}
"""
from __future__ import annotations
import json
import logging
import threading
import time
from dataclasses import asdict
from typing import Callable

import pywintypes  # type: ignore
import ntsecuritycon  # type: ignore
import win32api  # type: ignore
import win32file  # type: ignore
import win32gui  # type: ignore
import win32pipe  # type: ignore
import win32security  # type: ignore
import win32ts  # type: ignore


def win32api_get_last_error() -> int:
    return win32api.GetLastError()

from .camera import Camera
from .config import Config, LOG_PATH, PIPE_NAME
from .credentials import load_password
from .detector import FaceDetector
from .recognizer import Recognizer

log = logging.getLogger(__name__)

# How long a verify waits for a face to show up. Only frames without a face
# are free; every judged face still counts against ``verify_frames``.
FACE_WAIT_S = 2.5

# How long a camera opened by ``prepare`` stays on if no scan follows.
PREPARE_HOLD_S = 15.0

# Windows selects the tile by itself the moment the session locks. Ignore
# ``prepare`` for this long, so the webcam does not light up as the user leaves.
LOCK_GRACE_S = 5.0

WM_WTSSESSION_CHANGE = 0x02B1
WTS_SESSION_LOCK = 7


def _build_pipe_sa() -> win32security.SECURITY_ATTRIBUTES:
    """Pipe ACL: only this user and SYSTEM.

    The pipe hands out the plaintext Windows password on a face match, so a
    NULL DACL (which is what this used to be) let *any* local account ask for
    it. SYSTEM is mandatory: the Credential Provider DLL runs inside
    LogonUI.exe as SYSTEM and is the actual consumer.
    """
    token = win32security.OpenProcessToken(
        win32api.GetCurrentProcess(), win32security.TOKEN_QUERY
    )
    try:
        user_sid = win32security.GetTokenInformation(
            token, win32security.TokenUser
        )[0]
    finally:
        win32api.CloseHandle(token)
    system_sid = win32security.ConvertStringSidToSid("S-1-5-18")

    dacl = win32security.ACL()
    for sid in (user_sid, system_sid):
        dacl.AddAccessAllowedAce(
            win32security.ACL_REVISION, ntsecuritycon.FILE_ALL_ACCESS, sid
        )

    sd = win32security.SECURITY_DESCRIPTOR()
    sd.SetSecurityDescriptorDacl(1, dacl, 0)
    sa = win32security.SECURITY_ATTRIBUTES()
    sa.SECURITY_DESCRIPTOR = sd
    sa.bInheritHandle = 0
    return sa


class FaceService:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.recog = Recognizer(cfg)
        self.detector = FaceDetector()
        self._stop = threading.Event()
        self._cam_lock = threading.Lock()
        # Kept open when persistent_camera=True, else closed after each reply.
        self._cam: Camera | None = None
        self._hold: threading.Timer | None = None  # closes a prepared camera
        self._locked_at = float("-inf")  # time.monotonic() of the last lock
        self._started_at = time.time()
        # When the enrollment wizard is running it needs exclusive access to
        # the webcam. ``_camera_paused_until`` holds an epoch timestamp: probes
        # and verify calls short-circuit until that time passes. The service
        # also releases the persistent camera so the tray can open it.
        self._camera_paused_until: float = 0.0

    def _camera_leased_out(self) -> bool:
        return time.time() < self._camera_paused_until

    def _get_camera(self) -> Camera:
        """Return the shared camera, opening it if needed."""
        if self._cam is None:
            cam = Camera(self.cfg.camera_index, self.cfg.camera_warmup_frames)
            cam.open()
            self._cam = cam
        return self._cam

    def _release_camera(self) -> None:
        if self._hold is not None:
            self._hold.cancel()
            self._hold = None
        if self._cam is not None:
            self._cam.close()
            self._cam = None

    def _prepare_camera(self) -> None:
        """Open the webcam ahead of a scan; close it if none comes."""
        if self._camera_leased_out():
            return
        if time.monotonic() - self._locked_at < LOCK_GRACE_S:
            log.info("prepare ignored: the session was only just locked")
            return
        with self._cam_lock:
            if self._cam is not None:  # already on; do not extend the hold
                return
            t0 = time.monotonic()
            try:
                self._get_camera()
            except Exception as e:
                log.warning("camera prepare failed: %s", e)
                return
            log.info("camera prepared in %.2fs", time.monotonic() - t0)
            if not self.cfg.persistent_camera:
                self._hold = threading.Timer(PREPARE_HOLD_S, self._hold_expired)
                self._hold.daemon = True
                self._hold.start()

    def _hold_expired(self) -> None:
        with self._cam_lock:
            # A scan may have used this camera, and a newer one replaced it,
            # while this timer waited for the lock.
            if self._hold is threading.current_thread():
                log.info("no scan followed prepare; camera closed")
                self._release_camera()

    def _on_lock(self) -> None:
        self._locked_at = time.monotonic()
        log.info("session locked")
        with self._cam_lock:
            # The tile's prepare can beat this notification.
            if self._hold is not None:
                self._release_camera()

    def _watch_lock(self) -> None:
        """Report session locks to _on_lock; runs a message loop forever."""
        def on_change(_hwnd, _msg, event, _session):
            if event == WTS_SESSION_LOCK:
                self._on_lock()
            return 0

        try:
            wc = win32gui.WNDCLASS()
            wc.lpszClassName = "FaceUnlockLockWatch"
            wc.lpfnWndProc = {WM_WTSSESSION_CHANGE: on_change}
            win32gui.RegisterClass(wc)
            hwnd = win32gui.CreateWindow(wc.lpszClassName, "", 0, 0, 0, 0, 0, 0, 0, 0, None)
            win32ts.WTSRegisterSessionNotification(hwnd, win32ts.NOTIFY_FOR_THIS_SESSION)
        except Exception as e:
            log.warning("lock detection unavailable: %s", e)
            return
        win32gui.PumpMessages()

    # ---------- core ops ----------

    def _capture_and_verify(self) -> tuple[bool, float, bool]:
        if self._camera_leased_out():
            log.info("verify skipped: camera leased out to enrollment")
            return False, 1.0, False
        matches = 0
        judged = 0
        best = 1.0
        real_seen = False
        no_face = 0
        spoof = 0
        with self._cam_lock:
            t0 = time.monotonic()
            cam = self._get_camera()
            opened = time.monotonic() - t0
            # drain stale buffered frames
            for _ in range(2):
                cam.read()
            deadline = time.monotonic() + FACE_WAIT_S
            while judged < self.cfg.verify_frames and time.monotonic() < deadline:
                frame = cam.read()
                if frame is None:
                    time.sleep(0.03)
                    continue
                try:
                    result = self.recog.verify_frame(frame)
                except Exception as e:
                    log.warning("verify error: %s", e)
                    judged += 1
                    continue
                if result is None:  # nobody in frame yet
                    no_face += 1
                    real_seen = True
                    continue
                judged += 1
                ok, dist, real = result
                spoof += not real
                real_seen = real_seen or real
                if dist < best:
                    best = dist
                if ok:
                    matches += 1
                    if matches >= self.cfg.verify_required:
                        return True, best, True
        log.info("no match: camera %.2fs, %d frames without a face, %d judged "
                 "(%d spoof, %d matched), best distance %.3f",
                 opened, no_face, judged, spoof, matches, best)
        return False, best, real_seen

    def _presence_probe(self) -> tuple[bool, bool]:
        """(present, real) — semantics depend on config.presence_mode.

        recognition: ``present`` = enrolled face detected AND passes anti-spoofing.
        detection:   ``present`` = *any* face detected by YuNet. ``real`` is
                     reported as True (anti-spoofing not evaluated).
        """
        if self._camera_leased_out():
            log.info("presence probe skipped: camera leased out to enrollment")
            # Return (True, True) so the monitor doesn't rack up strikes
            # while the user is enrolling their face.
            return True, True
        if self.cfg.presence_mode == "detection":
            return self._presence_probe_detection()
        return self._presence_probe_recognition()

    def _presence_probe_recognition(self) -> tuple[bool, bool]:
        with self._cam_lock:
            cam = self._get_camera()
            for _ in range(2):
                cam.read()
            for _ in range(3):
                frame = cam.read()
                if frame is None:
                    continue
                try:
                    result = self.recog.verify_frame(frame)
                except Exception:
                    continue
                if result and result[0]:
                    return True, result[2]
        return False, False

    def _presence_probe_detection(self) -> tuple[bool, bool]:
        with self._cam_lock:
            cam = self._get_camera()
            for _ in range(2):
                cam.read()
            for _ in range(5):
                frame = cam.read()
                if frame is None:
                    continue
                try:
                    if self.detector.has_face(frame):
                        return True, True
                except Exception as e:
                    log.warning("detector error: %s", e)
                    continue
        return False, True

    # ---------- pipe ----------

    def _status(self) -> dict:
        from .config import EMBED_PATH
        return {
            "ok": True,
            "uptime_s": time.time() - self._started_at,
            "config": asdict(self.cfg),
            "enrollment": EMBED_PATH.exists(),
        }

    def _reload_config(self) -> dict:
        new_cfg = Config.load()
        try:
            new_cfg.validate()
        except ValueError as e:
            return {"ok": False, "reason": f"invalid-config: {e}"}
        old_index = self.cfg.camera_index
        old_persistent = self.cfg.persistent_camera
        self.cfg = new_cfg
        self.recog.cfg = new_cfg
        # Reset camera if camera-affecting settings changed
        if new_cfg.camera_index != old_index or new_cfg.persistent_camera != old_persistent:
            with self._cam_lock:
                self._release_camera()
        return {"ok": True, "config": asdict(new_cfg)}

    def _handle(self, req: dict) -> dict:
        cmd = req.get("cmd")
        if cmd == "ping":
            return {"ok": True, "pong": True}

        if cmd == "prepare":
            return {"ok": True}  # _serve_one opens the camera after replying

        if cmd == "status":
            return self._status()

        if cmd == "reload_config":
            return self._reload_config()

        if cmd == "shutdown":
            log.info("shutdown requested via pipe")
            self._stop.set()
            return {"ok": True, "shutting_down": True}

        if cmd == "pause_camera":
            # Release the webcam and ignore probe/verify for the requested
            # number of seconds so the enrollment wizard can own it.
            seconds = float(req.get("seconds", 120))
            self._camera_paused_until = time.time() + max(5.0, seconds)
            with self._cam_lock:
                self._release_camera()
            log.info("camera leased out for %.0fs (enrollment)", seconds)
            return {"ok": True, "paused_until": self._camera_paused_until}

        if cmd == "resume_camera":
            was = self._camera_paused_until
            self._camera_paused_until = 0.0
            log.info("camera lease cleared (was until %s)", was)
            return {"ok": True}

        if cmd == "build_enrollment":
            try:
                from .config import ENROLL_DIR
                n = self.recog.enroll_from_dir(ENROLL_DIR)
                return {"ok": True, "count": n}
            except Exception as e:
                log.exception("build_enrollment failed")
                return {"ok": False, "reason": str(e)}

        if cmd == "verify":
            ok, dist, real = self._capture_and_verify()
            return {"ok": True, "match": ok, "distance": dist, "real": real}

        if cmd == "presence":
            present, real = self._presence_probe()
            return {"ok": True, "present": present, "real": real, "mode": self.cfg.presence_mode}

        if cmd == "unlock":
            ok, dist, real = self._capture_and_verify()
            if not ok:
                return {"ok": False, "reason": "no-match", "distance": dist, "real": real}
            creds = load_password()
            if not creds:
                return {"ok": False, "reason": "no-credentials"}
            return {
                "ok": True,
                "username": creds["u"],
                "password": creds["p"],
                "domain": creds.get("d", "."),
            }

        return {"ok": False, "reason": "unknown-command"}

    def _serve_one(self) -> None:
        sa = _build_pipe_sa()
        handle = win32pipe.CreateNamedPipe(
            PIPE_NAME,
            win32pipe.PIPE_ACCESS_DUPLEX,
            win32pipe.PIPE_TYPE_MESSAGE | win32pipe.PIPE_READMODE_MESSAGE | win32pipe.PIPE_WAIT,
            win32pipe.PIPE_UNLIMITED_INSTANCES,
            65536, 65536, 0, sa,
        )
        cmd = None
        try:
            win32pipe.ConnectNamedPipe(handle, None)
            _hr, data = win32file.ReadFile(handle, 65536)
            req = json.loads(data.decode("utf-8"))
            cmd = req.get("cmd")
            log.info("request cmd=%s", cmd)
            t0 = time.monotonic()
            try:
                resp = self._handle(req)
            except Exception as e:
                log.exception("handler error")
                resp = {"ok": False, "reason": f"exception: {e}"}
            log.info("handled cmd=%s ok=%s in %.2fs",
                     cmd, resp.get("ok"), time.monotonic() - t0)
            try:
                win32file.WriteFile(handle, (json.dumps(resp) + "\n").encode("utf-8"))
                win32file.FlushFileBuffers(handle)
            except pywintypes.error as e:
                # Normal for a prepare that timed out while the camera opened.
                log.info("client left before the reply to cmd=%s: %s", cmd, e.strerror)
        finally:
            try:
                win32pipe.DisconnectNamedPipe(handle)
            except pywintypes.error:
                pass
            win32file.CloseHandle(handle)
            # Opening or closing the webcam is slow; do it after the client
            # has its reply.
            if cmd == "prepare":
                self._prepare_camera()
            elif cmd in ("verify", "unlock", "presence") and not self.cfg.persistent_camera:
                with self._cam_lock:
                    self._release_camera()

    def _warmup(self) -> None:
        """Load enrollment, preload heavy models so the first real call is fast."""
        import numpy as np
        try:
            self.recog.load()
            log.info("enrollment loaded: %s", self.recog._refs is not None)
        except Exception as e:
            log.warning("enrollment load: %s", e)

        # Force-load ArcFace + detector + MiniFASNet with a dummy image.
        # Using one of our enrolled photos guarantees a face is present.
        try:
            from .config import ENROLL_DIR
            import cv2
            enroll_imgs = list(ENROLL_DIR.glob("*.jpg")) + list(ENROLL_DIR.glob("*.png"))
            if enroll_imgs:
                img = cv2.imread(str(enroll_imgs[0]))
                if img is not None:
                    t0 = time.time()
                    self.recog.verify_frame(img)
                    log.info("model warmup ok in %.2fs", time.time() - t0)
        except Exception as e:
            log.warning("model warmup failed: %s", e)

        # A non-persistent camera is reopened per request, so opening it here
        # would only delay the pipe and flash the LED at logon.
        if not self.cfg.persistent_camera:
            return
        try:
            self._get_camera().read()
            log.info("camera warmup ok")
        except Exception as e:
            log.warning("camera warmup failed: %s", e)

    def serve_forever(self) -> None:
        import win32event  # type: ignore
        import winerror    # type: ignore
        # Single-instance guard: if another FaceService is already serving
        # this pipe, bail out cleanly instead of competing for connections.
        try:
            mutex = win32event.CreateMutex(None, False, "Local\\FaceUnlockService")
            if win32api_get_last_error() == winerror.ERROR_ALREADY_EXISTS:
                log.warning("another FaceService instance already running; exiting")
                return
        except Exception as e:
            log.warning("mutex check failed, continuing: %s", e)

        log.info("FaceService starting; pipe=%s", PIPE_NAME)
        if self.cfg.warmup_on_start:
            self._warmup()
        threading.Thread(target=self._watch_lock, daemon=True).start()

        while not self._stop.is_set():
            try:
                self._serve_one()
            except Exception:
                log.exception("pipe error")
                time.sleep(0.5)

        log.info("FaceService stopped")
        with self._cam_lock:
            self._release_camera()

    def stop(self) -> None:
        self._stop.set()


def _setup_logging() -> None:
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[logging.FileHandler(LOG_PATH, encoding="utf-8"), logging.StreamHandler()],
    )


def main() -> None:
    _setup_logging()
    cfg = Config.load()
    svc = FaceService(cfg)
    try:
        svc.serve_forever()
    except KeyboardInterrupt:
        svc.stop()


if __name__ == "__main__":
    main()

# Face Unlock Credential Provider (C++)

A minimal Windows Credential Provider that — when the user selects its tile on
the logon / lock screen — connects to the Python `FaceService` over a named
pipe (`\\.\pipe\FaceUnlock`), asks it to perform face verification, receives
the stored Windows credentials (decrypted via DPAPI in the user context), and
hands them to LogonUI through a standard
`KERB_INTERACTIVE_UNLOCK_LOGON` serialization.

## Build (Visual Studio 2022)

Prerequisites:
- Visual Studio 2022 with **Desktop development with C++** workload
- CMake 3.20+
- Windows SDK 10 (any recent version)

```powershell
cd credential_provider
cmake -B build -A x64
cmake --build build --config Release
```

Output: `build\Release\FaceCredentialProvider.dll`.

## Register (Administrator PowerShell)

```powershell
.\register.ps1 -Action register
```

This copies the DLL to `C:\Program Files\FaceUnlock` and registers it there.
LogonUI loads it as `SYSTEM`, so it must not sit in a folder that ordinary
accounts can write to.

To remove: `.\register.ps1 -Action unregister`.

Registration writes:
- `HKCR\CLSID\{F50C7625-CF2E-4572-A0CB-BCF578F9BECA}` — COM class
- `HKCR\CLSID\{F50C7625-CF2E-4572-A0CB-BCF578F9BECA}\InprocServer32` — DLL path, Apartment threading
- `HKLM\SOFTWARE\Microsoft\Windows\CurrentVersion\Authentication\Credential Providers\{F50C7625-CF2E-4572-A0CB-BCF578F9BECA}`
  — enables the CP in LogonUI

After (un)registering, lock the workstation (Win+L) and the new "Face Unlock"
tile should appear.

## How it talks to the Python service

1. User selects the Face Unlock tile on lock screen.
2. `SetSelected` sends `{"cmd":"prepare"}` in the background. The service
   opens the webcam and closes it after 15 s if no scan follows. It ignores
   the request during the first 5 s after a lock, because Windows selects the
   tile by itself at that moment. Nothing is verified until the user presses
   the arrow.
3. `GetSerialization` opens `\\.\pipe\FaceUnlock`, sends
   `{"cmd":"unlock"}`, and waits up to 12 s.
4. `FaceService` performs the camera capture + OpenCV SFace verify +
   liveness check, decrypts the DPAPI password blob, and returns
   `{"ok":true,"username":"...","password":"...","domain":"..."}`.
5. The CP packs those into a `KERB_INTERACTIVE_UNLOCK_LOGON` and returns
   `CPGSR_RETURN_CREDENTIAL_FINISHED`. LogonUI performs the actual logon.

## Important caveats

- **The DLL runs inside `LogonUI.exe` under the `SYSTEM` account.** Because
  the DPAPI blob is encrypted with the *user* key, the Python service (which
  runs in the user session) is the one that decrypts it and passes plaintext
  over the pipe — the CP itself never touches DPAPI. The pipe is local-only
  and its DACL allows only the owning user plus `SYSTEM`, so another local
  account cannot ask for the password (`python -m tools.check_pipe_acl`).
- This is a **skeleton**: no custom tile bitmap, no localisation, no progress
  UI while the service captures frames, and only the single "unlock /
  interactive logon" scenario is implemented. The Microsoft
  [SampleCredentialProvider](https://github.com/microsoft/Windows-classic-samples/tree/main/Samples/CredentialProvider)
  is a good reference for polishing.
- The `CLSID_FaceCredentialProvider` GUID in `guid.h`
  (`{F50C7625-CF2E-4572-A0CB-BCF578F9BECA}`) is private to this fork —
  `dll.cpp` derives the registry string from that constant via
  `StringFromGUID2`, so there is no duplicated literal to keep in sync. If
  you distribute your own builds, still generate a fresh GUID
  (`uuidgen.exe`) so your CP never collides with this one.
- If `GetSerialization` returns `S_FALSE` the user can fall back to the
  standard password tile.

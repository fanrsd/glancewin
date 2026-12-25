"""The C++ reply parser must read back exactly what the service's json.dumps wrote.

Build first, from a VS developer prompt in the repo root:
  cl /nologo /EHsc /std:c++17 /DUNICODE /Fe:build\\test_pipe_client.exe /Fobuild\\ ^
     tests\\test_pipe_client.cpp credential_provider\\PipeClient.cpp
Run: python -m unittest tests.test_pipe_client
"""
import json
import subprocess
import unittest
from pathlib import Path

EXE = Path(__file__).resolve().parent.parent / "build" / "test_pipe_client.exe"

PASSWORDS = [
    "plain123", 'a"b', "a\\b", '\\"', "\\", '"', "tab\there", "a,b:{c}", "a/b",
    "pässwörd", "пароль", "密码", "emoji😀x", " leading and trailing ",
    "domain", "password", '","ok":false,"x":"', "\\u0041", "\x7f\x01",
]
BROKEN = ["", "{", "null", '{"ok": true}', '{"ok": true, "username": "u", "password": "x',
          '{"ok": true, "username": "u", "password": "\\ud83d"}',
          '{"ok": true, "username": "u", "password": "\\u12"}',
          '{"ok": false, "reason": "no-match", "distance": 1.0, "real": true}']


def parse(lines):
    out = subprocess.run([EXE], input="\n".join(lines) + "\n", encoding="utf-8",
                         capture_output=True, check=True).stdout.splitlines()
    for row in out:
        ok, *fields = row.split("|")
        yield (ok == "1", *(bytes.fromhex(f).decode("utf-16-be") for f in fields))


@unittest.skipUnless(EXE.exists(), "build/test_pipe_client.exe not built")
class ParseTest(unittest.TestCase):
    def test_round_trip(self):
        for escape in (True, False):
            lines = [json.dumps({"ok": True, "username": u, "password": p, "domain": "."},
                                ensure_ascii=escape)
                     for p in PASSWORDS for u in ("user", "domain", p)]
            want = [(True, u, p, ".") for p in PASSWORDS for u in ("user", "domain", p)]
            self.assertEqual(list(parse(lines)), want)

    def test_rejects_failures_and_truncated_replies(self):
        self.assertEqual([r[0] for r in parse(BROKEN)], [False] * len(BROKEN))


if __name__ == "__main__":
    unittest.main()

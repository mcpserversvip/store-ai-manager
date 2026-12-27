"""Local-only manager PIN for closing patrol. Never reuse the web login PIN."""
import hashlib
import json
import os
from pathlib import Path
import secrets
import time


class PatrolPin:
    def __init__(self, db_path: Path, clock=time.monotonic):
        self.path = Path(db_path).with_suffix(".patrol-pin")
        self.clock = clock
        self.failures = 0
        self.locked_until = 0.0

    @property
    def configured(self):
        return self.path.exists()

    @staticmethod
    def _derive(pin, salt):
        return hashlib.pbkdf2_hmac("sha256", pin.encode("ascii"), bytes.fromhex(salt), 600000).hex()

    def setup(self, pin):
        if len(pin) != 6 or not pin.isascii() or not pin.isdigit():
            raise ValueError("请输入六位数字")
        salt = secrets.token_hex(16)
        data = {"salt": salt, "hash": self._derive(pin, salt)}
        with os.fdopen(os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as out:
            json.dump(data, out)

    def check(self, pin):
        if self.clock() < self.locked_until:
            return False
        try:
            data = json.loads(self.path.read_text())
            match = secrets.compare_digest(self._derive(pin, data["salt"]), data["hash"])
        except (OSError, KeyError, ValueError, TypeError, AttributeError):
            match = False
        if match:
            self.failures = 0
            return True
        self.failures += 1
        if self.failures >= 5:
            self.locked_until = self.clock() + 60
            self.failures = 0
        return False

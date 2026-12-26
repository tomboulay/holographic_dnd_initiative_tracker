"""
Who is the DM? Only matters for the "DM only" switch: the tracker has no accounts, so the DM
proves who they are with a passcode, and their browser then keeps a cookie.

The passcode is chosen on the page the first time the switch is used (stored as a salted hash
in dm.json), or set as dm_password in config.yaml, which wins. Forgot it? Delete dm.json and
restart the tracker.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import secrets
import time
from pathlib import Path

log = logging.getLogger("holo.dm")

COOKIE = "holo_dm"
MIN_LENGTH = 4
MAX_FAILURES = 5          # wrong passcodes from one address...
LOCKOUT_SECONDS = 30      # ...before it has to wait this long


def _hash(passcode: str, salt: str) -> str:
    return hashlib.scrypt(passcode.encode(), salt=bytes.fromhex(salt), n=2 ** 14, r=8, p=1).hex()


class DMAccess:
    def __init__(self, file: Path, config_password: str = "") -> None:
        self.file = file
        self.fixed = bool(config_password)            # set in config.yaml: can't be chosen on the page
        self.data: dict[str, str] = {}
        self.failures: dict[str, tuple[int, float]] = {}
        try:
            data = json.loads(file.read_text())
            if all(isinstance(data.get(key), str) for key in ("salt", "hash", "token")):
                self.data = data
        except FileNotFoundError:
            pass
        except (OSError, ValueError, AttributeError) as error:
            log.warning("Ignoring unreadable %s: %s", file.name, error)
        if config_password and not self.matches(config_password):
            self.set_passcode(config_password)        # new or changed: older DM browsers are signed out

    @property
    def has_passcode(self) -> bool:
        return bool(self.data)

    def set_passcode(self, passcode: str) -> None:
        salt = secrets.token_hex(16)
        self.data = {"salt": salt, "hash": _hash(passcode, salt), "token": secrets.token_urlsafe(32)}
        temporary = self.file.with_name(self.file.name + ".tmp")
        with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as handle:
            json.dump(self.data, handle)
        os.replace(temporary, self.file)

    def matches(self, passcode: str) -> bool:
        return self.has_passcode and hmac.compare_digest(_hash(passcode, self.data["salt"]), self.data["hash"])

    def is_dm(self, cookie: str | None) -> bool:
        return bool(cookie) and self.has_passcode and \
            hmac.compare_digest(cookie.encode(), self.data["token"].encode())

    # ---- guessing ----------------------------------------------------------
    def wait_seconds(self, address: str) -> int:
        count, last = self.failures.get(address, (0, 0.0))
        left = LOCKOUT_SECONDS - (time.monotonic() - last)
        if left <= 0:
            self.failures.pop(address, None)
            return 0
        return int(left) + 1 if count >= MAX_FAILURES else 0

    def failed(self, address: str) -> None:
        self.failures[address] = (self.failures.get(address, (0, 0.0))[0] + 1, time.monotonic())

    def succeeded(self, address: str) -> None:
        self.failures.pop(address, None)

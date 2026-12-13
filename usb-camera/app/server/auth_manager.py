"""Application access password hashing, HMAC session tokens, internal bridge auth, and brute-force protection."""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
import secrets
import threading
import time
from pathlib import Path

PBKDF2_ITERATIONS = 200_000
MAX_FAILURES = 5
FAIL_WINDOW_SEC = 60.0
LOCKOUT_SEC = 60.0
PIN_PATTERN = re.compile(r"^[0-9]{6}$")


def is_valid_pin(password: str) -> bool:
    """Return True if password is a 6-digit numeric PIN."""
    return bool(isinstance(password, str) and PIN_PATTERN.fullmatch(password))


def hash_password(password: str) -> str:
    """Hash a user password with salted PBKDF2-HMAC-SHA256."""
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Verify plaintext password against stored PBKDF2 hash in constant time."""
    if not password or not stored_hash:
        return False
    parts = stored_hash.split("$")
    if len(parts) != 4 or parts[0] != "pbkdf2_sha256":
        return False
    try:
        iters = int(parts[1])
        salt = bytes.fromhex(parts[2])
        expected = bytes.fromhex(parts[3])
    except (ValueError, TypeError):
        return False
    if iters < 10_000 or not salt or not expected:
        return False
    actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iters)
    return hmac.compare_digest(actual, expected)


class AuthManager:
    """Manages HMAC-signed session tokens, per-process go2rtc bridge secret, and unlock rate limiting."""

    def __init__(self, data_var: Path) -> None:
        self.data_var = Path(data_var)
        self.data_var.mkdir(parents=True, exist_ok=True)
        self.secret_file = self.data_var / ".auth_secret"
        self.bridge_token_file = self.data_var / ".bridge_token"
        self._lock = threading.Lock()
        self._failures: dict[str, tuple[int, float, float]] = {}  # key -> (count, window_start, locked_until)
        self._signing_secret = self._load_or_create_secret()
        self.bridge_token = self._create_bridge_token()

    def _load_or_create_secret(self) -> bytes:
        if self.secret_file.exists():
            try:
                raw = self.secret_file.read_text(encoding="utf-8").strip()
                data = bytes.fromhex(raw)
                if len(data) >= 16:
                    return data
            except (OSError, ValueError):
                pass
        secret_bytes = secrets.token_bytes(32)
        tmp = self.secret_file.with_suffix(".tmp")
        tmp.write_text(secret_bytes.hex(), encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.secret_file)
        return secret_bytes

    def _create_bridge_token(self) -> str:
        tok = secrets.token_hex(24)
        tmp = self.bridge_token_file.with_suffix(".tmp")
        tmp.write_text(tok, encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.bridge_token_file)
        return tok

    def issue_token(
        self,
        auth_version: int,
        session_minutes: int | None = None,
        session_hours: int | None = None,
        now: float | None = None,
    ) -> tuple[str, int]:
        """Issue HMAC-SHA256 signed session token and return (token, max_age_sec)."""
        cur = time.time() if now is None else float(now)
        if session_minutes is not None:
            mins = int(session_minutes)
            # 0 means per-open ephemeral lock: issue an in-memory active-page token (12h) not persisted in Cookie/localStorage
            max_age = (12 * 3600) if mins <= 0 else max(1, min(43200, mins)) * 60
        else:
            max_age = max(1, min(720, int(session_hours or 24))) * 3600
        exp_ts = int(cur) + max_age
        nonce = secrets.token_hex(8)
        payload = f"{int(auth_version)}:{exp_ts}:{nonce}".encode("utf-8")
        payload_b64 = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
        sig = hmac.new(self._signing_secret, payload_b64.encode("ascii"), hashlib.sha256).hexdigest()
        return f"{payload_b64}.{sig}", max_age

    def verify_token(self, token: str, expected_version: int, now: float | None = None) -> bool:
        """Verify HMAC signature, auth_version match, and expiration."""
        if not token or "." not in token:
            return False
        payload_b64, sig = token.split(".", 1)
        if not payload_b64 or not sig:
            return False
        expected_sig = hmac.new(self._signing_secret, payload_b64.encode("ascii"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected_sig):
            return False
        try:
            padded = payload_b64 + "=" * (-len(payload_b64) % 4)
            decoded = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
            ver_s, exp_s, _nonce = decoded.split(":", 2)
            ver = int(ver_s)
            exp_ts = int(exp_s)
        except Exception:
            return False
        if ver != int(expected_version):
            return False
        cur = time.time() if now is None else float(now)
        return cur < exp_ts

    def issue_media_ticket(
        self,
        auth_version: int,
        ttl_sec: int = 30,
        now: float | None = None,
    ) -> tuple[str, int]:
        """Issue short-lived HMAC-SHA256 media/WebSocket ticket valid only for media streams/files."""
        cur = time.time() if now is None else float(now)
        ttl = max(5, min(120, int(ttl_sec or 30)))
        exp_ts = int(cur) + ttl
        nonce = secrets.token_hex(6)
        payload = f"ticket:{int(auth_version)}:{exp_ts}:{nonce}".encode("utf-8")
        payload_b64 = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
        sig = hmac.new(self._signing_secret, payload_b64.encode("ascii"), hashlib.sha256).hexdigest()
        return f"{payload_b64}.{sig}", ttl

    def verify_media_ticket(self, ticket: str, expected_version: int, now: float | None = None) -> bool:
        """Verify short-lived media ticket signature, auth_version, and TTL."""
        if not ticket or "." not in ticket:
            return False
        payload_b64, sig = ticket.split(".", 1)
        if not payload_b64 or not sig:
            return False
        expected_sig = hmac.new(self._signing_secret, payload_b64.encode("ascii"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected_sig):
            return False
        try:
            padded = payload_b64 + "=" * (-len(payload_b64) % 4)
            decoded = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
            kind, ver_s, exp_s, _nonce = decoded.split(":", 3)
            if kind != "ticket":
                return False
            ver = int(ver_s)
            exp_ts = int(exp_s)
        except Exception:
            return False
        if ver != int(expected_version):
            return False
        cur = time.time() if now is None else float(now)
        return cur < exp_ts

    def _prune_failures_locked(self, cur: float) -> None:
        stale = [
            k
            for k, (_cnt, win_start, locked_until) in self._failures.items()
            if cur >= locked_until and (cur - win_start) > FAIL_WINDOW_SEC
        ]
        for k in stale:
            self._failures.pop(k, None)
        if len(self._failures) > 512:
            ordered = sorted(self._failures.items(), key=lambda kv: max(kv[1][1], kv[1][2]))
            for k, _ in ordered[: len(self._failures) - 512]:
                self._failures.pop(k, None)

    def check_rate_limit(self, client_key: str, now: float | None = None) -> tuple[bool, int]:
        """Return (allowed, retry_after_sec) for unlock attempts."""
        cur = time.time() if now is None else float(now)
        with self._lock:
            self._prune_failures_locked(cur)
            entry = self._failures.get(client_key)
            if not entry:
                return True, 0
            _cnt, _win_start, locked_until = entry
            if cur < locked_until:
                return False, max(1, int(locked_until - cur) + 1)
            return True, 0

    def record_failure(self, client_key: str, now: float | None = None) -> int:
        """Record a failed unlock attempt and return lockout seconds if limit reached."""
        cur = time.time() if now is None else float(now)
        with self._lock:
            self._prune_failures_locked(cur)
            cnt, win_start, _locked_until = self._failures.get(client_key, (0, cur, 0.0))
            if (cur - win_start) > FAIL_WINDOW_SEC:
                cnt = 0
                win_start = cur
            cnt += 1
            locked_until = cur + LOCKOUT_SEC if cnt >= MAX_FAILURES else 0.0
            self._failures[client_key] = (cnt, win_start, locked_until)
            self._prune_failures_locked(cur)
            return int(LOCKOUT_SEC) if locked_until > cur else 0

    def clear_failures(self, client_key: str) -> None:
        with self._lock:
            self._failures.pop(client_key, None)

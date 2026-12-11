"""Passwords, tokens, CSRF, rate limits and input validation."""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import threading
import time
from collections import deque

SCRYPT_N, SCRYPT_R, SCRYPT_P, SCRYPT_DKLEN = 2 ** 14, 8, 1, 32
_MAXMEM = 64 * 1024 * 1024
# scrypt at these settings uses about 16 MB per call. Cap how many run at once so a burst of
# login attempts cannot exhaust memory.
_scrypt_gate = threading.BoundedSemaphore(4)

PASSWORD_MIN, PASSWORD_MAX = 10, 128
USERNAME_RE = re.compile(r"[a-z0-9_]{3,20}")
DISPLAY_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]| (?! )){1,22}[A-Za-z0-9]")
INVITE_RE = re.compile(r"[A-Z2-7]{4}(?:-[A-Z2-7]{4}){3}")
RESERVED = ("admin", "administrator", "matthiessen", "mtc", "founder", "staff", "official", "moderator", "support", "system")


class ValidationError(ValueError):
    """Bad input from a client. The message is safe to show them."""


# ---- passwords ---------------------------------------------------------------------------

def _scrypt(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    with _scrypt_gate:
        return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p, maxmem=_MAXMEM, dklen=SCRYPT_DKLEN)


def hash_password(password: str) -> str:
    """scrypt with a fresh 16-byte salt per user. Returns `scrypt$n$r$p$salt$hash` (hex)."""
    salt = secrets.token_bytes(16)
    digest = _scrypt(password, salt, SCRYPT_N, SCRYPT_R, SCRYPT_P)
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    """Constant-time check of a password against a stored hash. Never raises."""
    try:
        scheme, n, r, p, salt, digest = stored.split("$")
        if scheme != "scrypt" or not isinstance(password, str) or len(password) > PASSWORD_MAX:
            return False
        got = _scrypt(password, bytes.fromhex(salt), int(n), int(r), int(p))
        return hmac.compare_digest(got, bytes.fromhex(digest))
    except (ValueError, TypeError):
        return False


_DUMMY_HASH = None


def burn_password_check(password: str) -> None:
    """Spend the same time as a real check, so a missing username looks like a wrong password."""
    global _DUMMY_HASH
    if _DUMMY_HASH is None:
        _DUMMY_HASH = hash_password(secrets.token_hex(16))
    verify_password(password if isinstance(password, str) else "", _DUMMY_HASH)


# ---- tokens ------------------------------------------------------------------------------

def new_token() -> str:
    """A random 32-byte token (URL-safe text) for a session cookie."""
    return secrets.token_urlsafe(32)


def token_hash(token: str) -> str:
    """What is stored for a session: a database leak does not leak usable cookies."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def csrf_token(secret: bytes, cookie_token: str) -> str:
    """The CSRF token that goes with a cookie: HMAC(server secret, cookie value)."""
    return hmac.new(secret, b"csrf:" + cookie_token.encode("utf-8"), hashlib.sha256).hexdigest()


def csrf_ok(secret: bytes, cookie_token: str | None, presented: str | None) -> bool:
    if not cookie_token or not presented or not isinstance(presented, str):
        return False
    return hmac.compare_digest(csrf_token(secret, cookie_token), presented)


def new_invite_code() -> str:
    """80 random bits as XXXX-XXXX-XXXX-XXXX (base32 alphabet, no 0/1/8/9)."""
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"
    raw = "".join(secrets.choice(alphabet) for _ in range(16))
    return "-".join(raw[i:i + 4] for i in range(0, 16, 4))


# ---- validation --------------------------------------------------------------------------

def clean_username(value) -> str:
    if not isinstance(value, str):
        raise ValidationError("username is required")
    value = value.strip().lower()
    if not USERNAME_RE.fullmatch(value):
        raise ValidationError("username must be 3-20 characters: a-z, 0-9 and underscore")
    return value


def clean_display_name(value, *, admin: bool = False) -> str:
    if not isinstance(value, str):
        raise ValidationError("display name is required")
    value = value.strip()
    if not DISPLAY_RE.fullmatch(value):
        raise ValidationError("display name must be 3-24 characters: letters, digits, spaces, dot, dash and "
                              "underscore, starting and ending with a letter or digit")
    folded = display_key(value)
    if not admin and any(word in folded for word in RESERVED):
        raise ValidationError("that display name is reserved")
    return value


def display_key(name: str) -> str:
    """Display names are unique ignoring case, spaces and punctuation (no look-alike names)."""
    return re.sub(r"[^a-z0-9]", "", name.lower())


def clean_password(value) -> str:
    if not isinstance(value, str) or not (PASSWORD_MIN <= len(value) <= PASSWORD_MAX):
        raise ValidationError(f"password must be {PASSWORD_MIN}-{PASSWORD_MAX} characters")
    return value


def clean_invite(value) -> str:
    if not isinstance(value, str):
        raise ValidationError("invite code is required")
    value = value.strip().upper()
    if not INVITE_RE.fullmatch(value):
        raise ValidationError("that invite code is not valid")
    return value


def clean_text(value, *, max_len: int, what: str, required: bool = True) -> str:
    """Free text typed by an admin (challenge names, notes). Printable, single-spaced."""
    if value is None and not required:
        return ""
    if not isinstance(value, str):
        raise ValidationError(f"{what} is required")
    value = " ".join(value.split())
    if required and not value:
        raise ValidationError(f"{what} is required")
    if len(value) > max_len or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValidationError(f"{what} must be at most {max_len} printable characters")
    return value


def clean_number(value, *, what: str, lo: float, hi: float, integer: bool = False):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValidationError(f"{what} must be a number")
    if value != value or value in (float("inf"), float("-inf")):
        raise ValidationError(f"{what} must be a number")
    if integer and int(value) != value:
        raise ValidationError(f"{what} must be a whole number")
    if not (lo <= value <= hi):
        raise ValidationError(f"{what} must be between {lo:g} and {hi:g}")
    return int(value) if integer else float(value)


# ---- rate limiting -----------------------------------------------------------------------

class RateLimiter:
    """Sliding-window counters kept in memory. `allow` counts the event; `blocked` only looks."""

    def __init__(self, clock=time.time):
        self._clock = clock
        self._events: dict[str, deque] = {}
        self._lock = threading.Lock()

    def _trim(self, key: str, window: float, now: float) -> deque:
        q = self._events.get(key)
        if q is None:
            q = self._events[key] = deque()
        while q and q[0] <= now - window:
            q.popleft()
        return q

    def blocked(self, key: str, limit: int, window: float) -> bool:
        with self._lock:
            return len(self._trim(key, window, self._clock())) >= limit

    def record(self, key: str, window: float) -> None:
        with self._lock:
            now = self._clock()
            self._trim(key, window, now).append(now)
            if len(self._events) > 50_000:      # forget idle keys
                for k in [k for k, q in self._events.items() if not q or q[-1] <= now - 3600]:
                    del self._events[k]

    def allow(self, key: str, limit: int, window: float) -> bool:
        with self._lock:
            now = self._clock()
            q = self._trim(key, window, now)
            if len(q) >= limit:
                return False
            q.append(now)
            return True

    def reset(self, key: str) -> None:
        with self._lock:
            self._events.pop(key, None)

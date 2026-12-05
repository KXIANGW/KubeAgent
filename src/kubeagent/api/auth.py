"""Demo authentication: fixed accounts, scrypt password hashes, opaque session tokens.

Local-demo grade only (PROJECT_SPEC 7): identities come from a verified login, never from
a client-supplied actor id. Tokens are 256-bit random values; only their SHA-256 is stored.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets

from kubeagent.db.database import Database

_N, _R, _P = 2**14, 8, 1


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=_N, r=_R, p=_P, dklen=32)
    salt_b64 = base64.b64encode(salt).decode()
    digest_b64 = base64.b64encode(digest).decode()
    return f"scrypt${_N}${_R}${_P}${salt_b64}${digest_b64}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt_b64, digest_b64 = stored.split("$")
        if scheme != "scrypt":
            return False
        digest = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt_b64),
                                n=int(n), r=int(r), p=int(p), dklen=32)
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(digest, base64.b64decode(digest_b64))


# Constant-ish work for unknown users so login timing does not reveal valid names.
_DUMMY_HASH = hash_password(secrets.token_urlsafe(16))


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class SessionStore:
    def __init__(self, db: Database, ttl_seconds: int = 12 * 3600) -> None:
        self.db = db
        self.ttl = ttl_seconds

    def login(self, user_id: str, password: str) -> str | None:
        with self.db.tx() as conn:
            row = conn.execute("SELECT credential_hash FROM users WHERE user_id=%s",
                               (user_id,)).fetchone()
        if row is None:
            verify_password(password, _DUMMY_HASH)
            return None
        if not verify_password(password, row["credential_hash"]):
            return None
        token = secrets.token_urlsafe(32)
        with self.db.tx() as conn:
            conn.execute("DELETE FROM sessions WHERE expires_at < clock_timestamp()")
            conn.execute(
                "INSERT INTO sessions (token_hash, user_id, expires_at) VALUES "
                "(%s, %s, clock_timestamp() + make_interval(secs => %s))",
                (_token_hash(token), user_id, self.ttl))
        return token

    def resolve(self, token: str | None) -> str | None:
        if not token or len(token) > 200:
            return None
        with self.db.tx() as conn:
            row = conn.execute(
                "SELECT user_id FROM sessions WHERE token_hash=%s "
                "AND expires_at > clock_timestamp()", (_token_hash(token),)).fetchone()
        return row["user_id"] if row else None

    def logout(self, token: str) -> None:
        with self.db.tx() as conn:
            conn.execute("DELETE FROM sessions WHERE token_hash=%s", (_token_hash(token),))

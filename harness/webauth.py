"""
Shared WebUI authentication store for ARTEX-NX.

Credentials live in a small JSON file (username + a salted PBKDF2 hash of the
password), so they can be changed at runtime from the Settings page or the
reset-auth script without editing the systemd unit. Resolution order used by the
WebUI:

  1. the credentials file, if it exists   (preferred; survives restarts)
  2. ARTEXNX_WEB_USER / ARTEXNX_WEB_PASSWORD env vars   (legacy / bootstrap)
  3. nothing -> auth only required off-loopback (see app.py)

Both webui/app.py and scripts/reset-auth.py import this, so the hash format and
file location stay in one place. Stdlib only.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
from typing import Optional

PBKDF2_ITERATIONS = 200_000


def default_auth_file(db_path: str) -> str:
    """Store the creds file next to the database by default."""
    d = os.path.dirname(os.path.abspath(db_path)) or "."
    return os.path.join(d, "web_auth.json")


def auth_file_path(cfg: dict) -> str:
    return (os.environ.get("ARTEXNX_WEB_AUTH_FILE")
            or cfg.get("web_auth_file")
            or default_auth_file(cfg.get("db_path", "data/artexnx.db")))


def hash_password(password: str, salt: Optional[str] = None,
                  iterations: int = PBKDF2_ITERATIONS) -> dict:
    salt = salt or os.urandom(16).hex()
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                             bytes.fromhex(salt), iterations)
    return {"salt": salt, "iterations": iterations, "hash": dk.hex()}


def save_creds(path: str, user: str, password: str) -> None:
    rec = hash_password(password)
    rec["user"] = user
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(rec, f)
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def load_creds(path: str) -> Optional[dict]:
    try:
        with open(path) as f:
            data = json.load(f)
        if {"user", "salt", "iterations", "hash"} <= set(data):
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return None


def verify_password(creds: dict, password: str) -> bool:
    rec = hash_password(password, creds["salt"], creds["iterations"])
    return hmac.compare_digest(rec["hash"], creds["hash"])


def verify(path: str, user: str, password: str,
           env_user: str = "", env_password: str = "") -> bool:
    """True if (user, password) is valid, checking the file first then env."""
    creds = load_creds(path)
    if creds:
        return (hmac.compare_digest(user, creds["user"])
                and verify_password(creds, password))
    if env_password:
        return (hmac.compare_digest(user, env_user)
                and hmac.compare_digest(password, env_password))
    return False


def current_user(path: str, env_user: str = "operator") -> str:
    creds = load_creds(path)
    return creds["user"] if creds else env_user


def auth_is_configured(path: str, env_password: str = "") -> bool:
    """True if any credential source is set (file or env password)."""
    return load_creds(path) is not None or bool(env_password)

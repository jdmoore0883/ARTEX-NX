"""
Image/logo storage + data-URI helpers for ARTEX-NX.

Client logos (per target) and the operator org logo are uploaded through the
WebUI, stored under an uploads dir next to the database, and embedded into
reports as data: URIs (so a report HTML is self-contained). Stdlib only.
"""

from __future__ import annotations

import base64
import os

ALLOWED_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg"}
MIME = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".gif": "image/gif", ".webp": "image/webp", ".svg": "image/svg+xml",
}
MAX_BYTES = 2 * 1024 * 1024  # 2 MB


def uploads_dir(cfg: dict) -> str:
    return (os.environ.get("ARTEXNX_UPLOADS")
            or os.path.join(os.path.dirname(os.path.abspath(
                cfg.get("db_path", "data/artexnx.db"))) or ".", "uploads"))


def _ext(filename: str) -> str:
    return os.path.splitext(filename or "")[1].lower()


def save_image_to(directory: str, name_base: str, filename: str,
                  data: bytes) -> tuple[str, str]:
    """Save uploaded image bytes into `directory`. Returns (absolute_path, mime).
    Raises ValueError on an unsupported type or oversize file."""
    ext = _ext(filename)
    if ext not in ALLOWED_EXT:
        raise ValueError(f"unsupported image type '{ext or '?'}'; "
                         f"allowed: {', '.join(sorted(ALLOWED_EXT))}")
    if len(data) > MAX_BYTES:
        raise ValueError(f"image too large ({len(data)} bytes; max {MAX_BYTES})")
    os.makedirs(directory, exist_ok=True)
    for e in ALLOWED_EXT:                       # clean any previous logo (other ext)
        old = os.path.join(directory, name_base + e)
        if os.path.exists(old):
            try:
                os.remove(old)
            except OSError:
                pass
    path = os.path.join(directory, name_base + ext)
    with open(path, "wb") as f:
        f.write(data)
    return path, MIME[ext]


def save_image(cfg: dict, name_base: str, filename: str, data: bytes) -> tuple[str, str]:
    """Save into the shared uploads dir (used for the operator org logo)."""
    return save_image_to(uploads_dir(cfg), name_base, filename, data)


def data_uri(path: str, mime: str = "") -> str:
    """Return a data: URI for an image path, or '' if missing/unreadable."""
    if not path or not os.path.exists(path):
        return ""
    if not mime:
        mime = MIME.get(_ext(path), "application/octet-stream")
    try:
        with open(path, "rb") as f:
            b64 = base64.b64encode(f.read()).decode("ascii")
        return f"data:{mime};base64,{b64}"
    except OSError:
        return ""

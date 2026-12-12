"""Object storage on local disk: `<root>/<bucket>/<path>`, served through HMAC-signed URLs.

A signed URL is `{PUBLIC_BASE_URL}/media/{bucket}/{path}?exp=<unix>&sig=<hex>` where
`sig = HMAC-SHA256(INTERNAL_SECRET, "{bucket}/{path}:{exp}")`. The server's media route calls
`verify_signed` before it sends the file. The content type is derived from the file extension.
"""
from __future__ import annotations

import hashlib
import hmac
import mimetypes
import os
import re
import tempfile
import time
from pathlib import Path
from urllib.parse import quote

from sherlock_core import config

_BUCKET = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")


def _secret(secret: str | None) -> bytes:
    key = config.INTERNAL_SECRET if secret is None else secret
    if not key:
        raise RuntimeError("INTERNAL_SECRET is not set")
    return key.encode()


def _check_path(bucket: str, path: str) -> None:
    if not _BUCKET.match(bucket or ""):
        raise ValueError(f"invalid bucket: {bucket!r}")
    if (not path or path.startswith("/") or "\\" in path or "\x00" in path
            or any(part in ("", ".", "..") for part in path.split("/"))):
        raise ValueError(f"invalid object path: {path!r}")


def sign(bucket: str, path: str, exp: int, *, secret: str | None = None) -> str:
    return hmac.new(_secret(secret), f"{bucket}/{path}:{exp}".encode(), hashlib.sha256).hexdigest()


def verify_signed(bucket: str, path: str, exp: int | str, sig: str, *, secret: str | None = None,
                  now: float | None = None) -> bool:
    """True when `sig` is the signature of this object and `exp` has not passed."""
    try:
        exp_i = int(exp)
        _check_path(bucket, path)
    except (TypeError, ValueError):
        return False
    if exp_i < (time.time() if now is None else now):
        return False
    return hmac.compare_digest(sign(bucket, path, exp_i, secret=secret), str(sig or ""))


def content_type_for(path: str) -> str:
    return mimetypes.guess_type(path)[0] or "application/octet-stream"


class LocalObjectStorage:
    def __init__(self, root: str | os.PathLike[str] | None = None, *, secret: str | None = None,
                 base_url: str | None = None):
        self.root = Path(root if root is not None else config.MEDIA_DIR).resolve()
        self._secret, self._base_url = secret, base_url

    def _file(self, bucket: str, path: str) -> Path:
        _check_path(bucket, path)
        full = (self.root / bucket / path).resolve()
        if not full.is_relative_to(self.root / bucket):
            raise ValueError(f"invalid object path: {path!r}")
        return full

    def file_path(self, bucket: str, path: str) -> Path | None:
        """The file on disk (for the media route), or None when the object does not exist."""
        full = self._file(bucket, path)
        return full if full.is_file() else None

    def put(self, bucket: str, path: str, data: bytes) -> None:
        full = self._file(bucket, path)
        full.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=full.parent, prefix=".upload-")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
            os.replace(tmp, full)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def download(self, bucket: str, path: str, *, max_bytes: int) -> bytes:
        full = self.file_path(bucket, path)
        if full is None:
            raise LookupError(f"{bucket}/{path} does not exist")
        if full.stat().st_size > max_bytes:
            raise ValueError(f"larger than {max_bytes} bytes")
        return full.read_bytes()

    def signed_url(self, bucket: str, path: str, expires_s: int) -> str:
        if self.file_path(bucket, path) is None:
            raise LookupError(f"{bucket}/{path} does not exist")
        exp = int(time.time()) + int(expires_s)
        base = (config.PUBLIC_BASE_URL if self._base_url is None else self._base_url).rstrip("/")
        sig = sign(bucket, path, exp, secret=self._secret)
        return f"{base}/media/{bucket}/{quote(path)}?exp={exp}&sig={sig}"

    def delete(self, bucket: str, paths: list[str]) -> int:
        n = 0
        for p in paths:
            full = self.file_path(bucket, p)
            if full is not None:
                full.unlink(missing_ok=True)
                n += 1
        return n

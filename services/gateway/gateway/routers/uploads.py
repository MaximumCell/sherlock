"""Photo uploads for image searches, signed URLs and the media route that serves them.

Files live under `uploads/<owner id>/<uuid>.<ext>` in the `media` bucket. The original file name is
never used. The media route is public but every URL carries an HMAC signature and an expiry.
"""
from __future__ import annotations

import asyncio
import logging
import mimetypes
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response, UploadFile
from sherlock_core import config, uploads
from sherlock_core.storage_local import content_type_for, verify_signed
from sherlock_core.store import Store, get_store

from gateway.auth import CurrentPrincipal

log = logging.getLogger("sherlock.gateway.uploads")
router = APIRouter(tags=["uploads"])
StoreDep = Annotated[Store, Depends(get_store)]

CHUNK = 64 * 1024
_TOO_LARGE = "The photo is larger than 8 MB."
_BAD_TYPE = "Only JPEG, PNG, WebP or GIF photos are accepted."


def sniff_extension(head: bytes) -> str | None:
    """The photo type from its magic bytes (the browser's claimed type is never trusted)."""
    if head.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    return None


@router.post("/uploads", status_code=201)
async def upload(file: UploadFile, principal: CurrentPrincipal, store: StoreDep):
    if config.REQUIRE_SIGN_IN and principal.is_anonymous:
        raise HTTPException(403, "Sign in to upload a photo.")
    chunks: list[bytes] = []
    size = 0
    while chunk := await file.read(CHUNK):
        size += len(chunk)
        if size > uploads.MAX_BYTES:
            raise HTTPException(413, _TOO_LARGE)
        chunks.append(chunk)
    data = b"".join(chunks)
    ext = sniff_extension(data[:16])
    if ext is None:
        raise HTTPException(415, _BAD_TYPE)
    path = f"uploads/{principal.user_id.lower()}/{uuid.uuid4()}.{ext}"
    content_type = mimetypes.types_map.get(f".{ext}", "application/octet-stream")
    await asyncio.to_thread(store.put_object, uploads.BUCKET, path, data, content_type)
    return {"value": f"{uploads.SCHEME}{uploads.BUCKET}/{path}"}


@router.get("/uploads/url")
async def upload_url(value: Annotated[str, Query()], principal: CurrentPrincipal, store: StoreDep):
    try:
        up = uploads.parse_upload(value)
    except ValueError:
        raise HTTPException(404, "photo not found") from None
    if up.owner_id != principal.user_id.lower():
        raise HTTPException(404, "photo not found")
    try:
        url = await asyncio.to_thread(store.create_signed_url, up.bucket, up.path, uploads.SIGNED_URL_TTL_S)
    except LookupError:
        raise HTTPException(404, "photo not found") from None
    return {"url": url}


@router.get("/media/{bucket}/{path:path}")
async def media(bucket: str, path: str, store: StoreDep, exp: str = "", sig: str = ""):
    if not verify_signed(bucket, path, exp, sig):
        raise HTTPException(403, "invalid or expired link")
    try:
        data = await asyncio.to_thread(store.download_object, bucket, path, max_bytes=uploads.MAX_BYTES)
    except (LookupError, ValueError):
        raise HTTPException(404, "not found") from None
    return Response(data, media_type=content_type_for(path),
                    headers={"Cache-Control": "private, max-age=3600", "X-Content-Type-Options": "nosniff"})

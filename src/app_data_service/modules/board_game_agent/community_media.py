"""Shared community image upload, Pillow sanitization/compression, and public read API."""

from __future__ import annotations

import asyncio
import hashlib
import io
import os
import re
import time
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal
from uuid import uuid4

import anyio
import sqlalchemy as sa
from fastapi import HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from PIL import Image, ImageOps, ImageSequence, UnidentifiedImageError

from app_data_service.dependencies import Actor, Application, Credential, identity
from app_data_service.store import user_transaction

from .models import community_media

PREFIX = "/v1/apps/board_game_agent"
MEDIA_ID_RE = re.compile(r"^m[a-f0-9]{32}$")
STORAGE_KEY_RE = re.compile(r"^(full|thumb)/([a-f0-9]{2})/([a-f0-9]{64})\.webp$")

MAX_UPLOAD_BYTES = 10 * 1024 * 1024
# One decoder per 1 GiB API worker. Bound both decoded canvas and retained frames.
MAX_IMAGE_PIXELS = 24_000_000
MAX_ANIMATED_PIXELS = 24_000_000
MAX_ANIMATED_CANVAS = 4_000_000
MAX_FULL_EDGE = 2048
MAX_THUMB_EDGE = 480
MAX_ANIMATED_EDGE = 800
MAX_ANIMATED_FRAMES = 60
UPLOAD_TIMEOUT_SECONDS = 30
UPLOAD_WINDOW_SECONDS = 600.0
UPLOAD_LIMIT_PER_WINDOW = 60
ORPHAN_CLEANUP_INTERVAL_SECONDS = 3600.0
ORPHAN_MAX_AGE_HOURS = 30 * 24


@dataclass(frozen=True)
class ProcessedMedia:
    full_bytes: bytes
    thumb_bytes: bytes
    sha256: str
    width: int
    height: int
    mime_type: str = "image/webp"


def media_urls(media_id: str) -> dict[str, str]:
    base = f"{PREFIX}/community/media/{media_id}"
    return {"thumb_url": f"{base}?variant=thumb", "full_url": f"{base}?variant=full"}


def _has_magic_header(raw: bytes) -> bool:
    if len(raw) < 12:
        return False
    return (
        raw.startswith(b"\xff\xd8\xff")
        or raw.startswith(b"\x89PNG\r\n\x1a\n")
        or raw.startswith((b"GIF87a", b"GIF89a"))
        or (raw[:4] == b"RIFF" and raw[8:12] == b"WEBP")
    )


def _normalize_mode(image: Image.Image) -> Image.Image:
    has_alpha = image.mode in {"RGBA", "LA", "PA"} or (
        image.mode == "P" and "transparency" in image.info
    )
    return image.convert("RGBA" if has_alpha else "RGB")


def _encode_static_webp(
    image: Image.Image, *, max_edge: int, quality: int
) -> tuple[bytes, int, int]:
    work = image
    if max(image.size) > max_edge:
        work = image.copy()
        work.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
    output = io.BytesIO()
    # Intentionally omit exif/icc_profile/xmp so GPS and camera metadata are stripped.
    work.save(output, format="WEBP", quality=quality, method=4)
    return output.getvalue(), work.width, work.height


def process_image(raw: bytes) -> ProcessedMedia:
    if not raw:
        raise HTTPException(422, "media_empty")
    if len(raw) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, "media_too_large")
    if not _has_magic_header(raw):
        raise HTTPException(422, "media_unsupported_type")

    try:
        with Image.open(io.BytesIO(raw)) as source:
            if source.format not in {"JPEG", "PNG", "WEBP", "GIF"}:
                raise HTTPException(422, "media_unsupported_type")
            if source.width < 1 or source.height < 1:
                raise HTTPException(422, "media_invalid")
            if source.width * source.height > MAX_IMAGE_PIXELS:
                raise HTTPException(422, "media_dimensions_too_large")

            # Avoid counting every GIF frame before applying the decode budget.
            if getattr(source, "is_animated", False):
                if source.width * source.height > MAX_ANIMATED_CANVAS:
                    raise HTTPException(422, "media_dimensions_too_large")
                decoded_pixels = 0
                frames: list[Image.Image] = []
                durations: list[int] = []
                for idx, frame in enumerate(ImageSequence.Iterator(source)):
                    decoded_pixels += frame.width * frame.height
                    if (
                        idx >= MAX_ANIMATED_FRAMES
                        or decoded_pixels > MAX_ANIMATED_PIXELS
                        or frame.width * frame.height > MAX_ANIMATED_CANVAS
                    ):
                        raise HTTPException(422, "media_animation_too_large")
                    copied = frame.convert("RGBA")
                    copied.thumbnail(
                        (MAX_ANIMATED_EDGE, MAX_ANIMATED_EDGE), Image.Resampling.LANCZOS
                    )
                    frames.append(copied)
                    duration = frame.info.get("duration", 100)
                    durations.append(
                        int(duration)
                        if isinstance(duration, (int, float)) and duration > 0
                        else 100
                    )
                if not frames:
                    raise HTTPException(422, "media_invalid")
                full_buf = io.BytesIO()
                frames[0].save(
                    full_buf,
                    format="WEBP",
                    save_all=True,
                    append_images=frames[1:],
                    duration=durations,
                    loop=0,
                    quality=80,
                    method=4,
                )
                full_bytes = full_buf.getvalue()
                width, height = frames[0].size
                thumb_bytes, _, _ = _encode_static_webp(
                    frames[0], max_edge=MAX_THUMB_EDGE, quality=78
                )
            else:
                # thumbnail uses JPEG draft decoding. Resize before EXIF conversion
                # so rotation and color conversion only copy the bounded canvas.
                if source.mode in ("P", "1"):
                    clean = _normalize_mode(source)
                else:
                    clean = source
                clean.thumbnail((MAX_FULL_EDGE, MAX_FULL_EDGE), Image.Resampling.LANCZOS)
                ImageOps.exif_transpose(clean, in_place=True)
                if clean.mode not in ("RGB", "RGBA"):
                    clean = _normalize_mode(clean)
                full_bytes, width, height = _encode_static_webp(
                    clean, max_edge=MAX_FULL_EDGE, quality=84
                )
                thumb_bytes, _, _ = _encode_static_webp(clean, max_edge=MAX_THUMB_EDGE, quality=78)
    except HTTPException:
        raise
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as error:
        raise HTTPException(422, "media_invalid") from error

    if not full_bytes or len(full_bytes) > MAX_UPLOAD_BYTES or not thumb_bytes:
        raise HTTPException(413, "media_too_large")
    digest = hashlib.sha256(full_bytes).hexdigest()
    return ProcessedMedia(
        full_bytes=full_bytes,
        thumb_bytes=thumb_bytes,
        sha256=digest,
        width=width,
        height=height,
    )


def _is_link(path: Path) -> bool:
    return path.is_symlink() or getattr(path, "is_junction", lambda: False)()


def media_root(value: str | None) -> Path:
    if not value:
        raise HTTPException(503, "community_media_not_configured")
    root = Path(value)
    if not root.is_absolute() or not root.is_dir():
        raise HTTPException(503, "community_media_unavailable")
    if any(_is_link(p) for p in (root, *root.parents)):
        raise HTTPException(503, "community_media_unavailable")
    return root


def media_file_path(root: Path, key: str) -> Path:
    if not STORAGE_KEY_RE.fullmatch(key):
        raise HTTPException(503, "community_media_unavailable")
    path = root / key
    if any(_is_link(p) for p in (path, *path.parents)):
        raise HTTPException(503, "community_media_unavailable")
    return path


def _write_immutable(root: Path, key: str, payload: bytes) -> None:
    target = media_file_path(root, key)
    if target.is_file():
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    media_file_path(root, key)
    staged = target.with_name(f"{target.name}.{uuid4().hex}.tmp")
    try:
        with staged.open("xb") as output:
            output.write(payload)
            output.flush()
            os.fsync(output.fileno())
        try:
            os.link(staged, target, follow_symlinks=False)
        except FileExistsError:
            pass
    finally:
        staged.unlink(missing_ok=True)


def store_processed_media(root: Path, processed: ProcessedMedia) -> tuple[str, str]:
    storage_key = f"full/{processed.sha256[:2]}/{processed.sha256}.webp"
    thumb_key = f"thumb/{processed.sha256[:2]}/{processed.sha256}.webp"
    _write_immutable(root, storage_key, processed.full_bytes)
    _write_immutable(root, thumb_key, processed.thumb_bytes)
    return storage_key, thumb_key


def cleanup_orphan_media(
    engine,
    root: Path,
    *,
    max_age_hours: int = ORPHAN_MAX_AGE_HOURS,
    batch_size: int = 100,
) -> int:
    cutoff = datetime.now(UTC) - timedelta(hours=max_age_hours)
    with user_transaction(engine, "system-cleaner", app_id="board_game_agent") as connection:
        # Serialize pruning against concurrent uploads of identical content.
        connection.execute(sa.text("SELECT pg_advisory_xact_lock(714, 1)"))
        rows = (
            connection.execute(
                sa.text(
                    "SELECT storage_key, thumb_key "
                    "FROM board_game_agent.prune_orphan_media(:cutoff, :limit)"
                ),
                {"cutoff": cutoff, "limit": batch_size},
            )
            .mappings()
            .all()
        )
        removed = 0
        for row in rows:
            for key in (row["storage_key"], row["thumb_key"]):
                if not key:
                    continue
                try:
                    path = media_file_path(root, key)
                    if path.is_file():
                        path.unlink(missing_ok=True)
                        removed += 1
                except (OSError, HTTPException):
                    pass
    return removed


class _UploadLimiter:
    def __init__(self) -> None:
        self._hits: dict[str, deque[float]] = {}

    def check(self, actor_id: str) -> None:
        now = time.monotonic()
        cutoff = now - UPLOAD_WINDOW_SECONDS
        bucket = self._hits.get(actor_id)
        if bucket is None:
            if len(self._hits) >= 4096:
                self._hits.clear()
            bucket = deque()
            self._hits[actor_id] = bucket
        while bucket and bucket[0] < cutoff:
            bucket.popleft()
        if len(bucket) >= UPLOAD_LIMIT_PER_WINDOW:
            raise HTTPException(429, "media_upload_rate_limited")
        bucket.append(now)


def install(router, runtime) -> None:
    uploads = asyncio.Semaphore(1)
    limiter = _UploadLimiter()
    last_cleanup = 0.0

    def storage_root() -> Path:
        settings = runtime.application_settings.get("board_game_agent", {})
        return media_root(settings.get("public_file_roots", {}).get("community_media"))

    @router.post(PREFIX + "/community/media")
    async def upload_media(request: Request, actor: Actor):
        nonlocal last_cleanup
        root = storage_root()
        limiter.check(actor.user_id)
        declared = request.headers.get("content-length")
        if declared is not None:
            if not declared.isdigit() or int(declared) > MAX_UPLOAD_BYTES:
                raise HTTPException(413, "media_too_large")
            if int(declared) == 0:
                raise HTTPException(422, "media_empty")
        try:
            await asyncio.wait_for(uploads.acquire(), 1)
        except TimeoutError as error:
            raise HTTPException(429, "media_upload_busy") from error
        try:
            payload = bytearray()
            try:
                async with asyncio.timeout(UPLOAD_TIMEOUT_SECONDS):
                    async for chunk in request.stream():
                        payload.extend(chunk)
                        if len(payload) > MAX_UPLOAD_BYTES:
                            raise HTTPException(413, "media_too_large")
            except TimeoutError as error:
                raise HTTPException(408, "media_upload_timeout") from error

            processed = await anyio.to_thread.run_sync(process_image, bytes(payload))
            media_id = "m" + uuid4().hex

            def save_upload():
                with user_transaction(runtime.engine, actor.user_id, app_id=actor.app_id) as c:
                    c.execute(sa.text("SELECT pg_advisory_xact_lock_shared(714, 1)"))
                    storage_key, thumb_key = store_processed_media(root, processed)
                    c.execute(
                        community_media.insert().values(
                            id=media_id,
                            user_id=actor.user_id,
                            sha256=processed.sha256,
                            storage_key=storage_key,
                            thumb_key=thumb_key,
                            mime_type=processed.mime_type,
                            width=processed.width,
                            height=processed.height,
                            size_bytes=len(processed.full_bytes),
                        )
                    )

            await anyio.to_thread.run_sync(save_upload)
            now = time.monotonic()
            if now - last_cleanup >= ORPHAN_CLEANUP_INTERVAL_SECONDS:
                last_cleanup = now
                try:
                    await anyio.to_thread.run_sync(cleanup_orphan_media, runtime.engine, root)
                except Exception:
                    pass

            return {
                "id": media_id,
                "width": processed.width,
                "height": processed.height,
                "size_bytes": len(processed.full_bytes),
                "mime_type": processed.mime_type,
                **media_urls(media_id),
            }
        finally:
            uploads.release()

    @router.get(PREFIX + "/community/media/{media_id}")
    @router.head(PREFIX + "/community/media/{media_id}")
    def read_media(
        media_id: str,
        request: Request,
        app_id: Application,
        credentials: Credential,
        variant: Literal["thumb", "full"] = Query(default="full"),
    ):
        if not MEDIA_ID_RE.fullmatch(media_id):
            raise HTTPException(404, "media_unavailable")
        root = storage_root()
        actor = identity(request, credentials, app_id).user_id if credentials else None
        with user_transaction(runtime.engine, actor or "public-reader", app_id=app_id) as c:
            row = (
                c.execute(sa.select(community_media).where(community_media.c.id == media_id))
                .mappings()
                .one_or_none()
            )
            is_public = bool(
                row is not None
                and row["attached_at"] is not None
                and c.scalar(
                    sa.text("SELECT board_game_agent.is_public_media(:id)"), {"id": media_id}
                )
            )
        if row is None or (row["attached_at"] is not None and not is_public):
            raise HTTPException(404, "media_unavailable")
        key = row["thumb_key"] if variant == "thumb" else row["storage_key"]
        path = media_file_path(root, key)
        try:
            status = path.stat()
        except OSError as error:
            raise HTTPException(404, "media_unavailable") from error
        etag = f'"{row["sha256"]}-{variant}"'
        headers = {
            "ETag": etag,
            "Cache-Control": (
                "public, no-cache, must-revalidate" if is_public else "private, no-store"
            ),
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
        }
        if is_public and etag in [
            v.strip() for v in request.headers.get("if-none-match", "").split(",")
        ]:
            return Response(status_code=304, headers=headers)
        return FileResponse(
            path,
            media_type=row["mime_type"],
            headers=headers,
            stat_result=status,
        )

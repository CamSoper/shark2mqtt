"""Small helpers for reading cloud responses safely."""

from __future__ import annotations

import aiohttp

# MARD files seen so far are ~160 KB; nothing legitimate is near this.
MAX_DOWNLOAD_BYTES = 8 * 1024 * 1024


class DownloadTooLarge(Exception):
    """A download went past the size cap."""


async def read_capped(resp: aiohttp.ClientResponse, limit: int = MAX_DOWNLOAD_BYTES) -> bytes:
    """Read a response body, refusing anything over `limit` bytes (SHK-23)."""
    if resp.content_length is not None and resp.content_length > limit:
        raise DownloadTooLarge(f"{resp.content_length} bytes > {limit}")
    buf = bytearray()
    async for chunk in resp.content.iter_chunked(65536):
        buf += chunk
        if len(buf) > limit:
            raise DownloadTooLarge(f"more than {limit} bytes")
    return bytes(buf)

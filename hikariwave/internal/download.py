"""Downloads audio from the web, picking up where it left off if the connection drops."""

from __future__ import annotations

from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Mapping,
)
import aiohttp
import asyncio
import logging
import re

from hikariwave.internal.dev import log_exception

__all__ = ()


logger: logging.Logger = logging.getLogger("wave.download")

CHUNK_SIZE: int = 65536
MAX_FAILURES: int = 5
RANGE_SIZE: int = 10 * 1024 * 1024
RETRY_DELAY: float = 0.5
TIMEOUT: float = 15.0

CONTENT_RANGE: re.Pattern[str] = re.compile(r"bytes (\d+)-\d+/(\d+)")

class DownloadError(Exception):
    """Raised when a download can't start or continue."""

class DownloadRefusedError(DownloadError):
    """Raised when the server refuses the link, like when it has expired."""

def _get_headers(headers: Mapping[str, str] | None) -> dict[str, str]:
    result: dict[str, str] = {
        key: value for key, value in (headers or {}).items() if key.lower() not in ("accept-encoding", "range")
    }
    result["Accept-Encoding"] = "identity"
    return result

def _get_size(response: aiohttp.ClientResponse, offset: int) -> int:
    if response.status == 206:
        match: re.Match[str] | None = CONTENT_RANGE.fullmatch(response.headers.get("Content-Range", ""))

        if match and int(match[1]) == offset:
            return int(match[2])
    elif response.status == 200 and not offset and response.content_length:
        return response.content_length

    error: str = f"Server can't provide this download (status {response.status})"

    if response.status in (401, 403, 404, 410):
        raise DownloadRefusedError(error)

    raise DownloadError(error)

async def download(
    url: str,
    headers: Mapping[str, str] | None = None,
    renew: Callable[[], Awaitable[tuple[str, Mapping[str, str] | None]]] | None = None,
) -> AsyncIterator[bytes]:
    """
    Download a file in parts, resuming it if the connection drops.

    Parameters
    ----------
    url : str
        The URL to download.
    headers : Mapping[str, str] | None
        If provided, the HTTP headers to send.
    renew : Callable[[], Awaitable[tuple[str, Mapping[str, str] | None]]] | None
        If provided, gets a new URL and headers for the same file, in case the server stops accepting this one partway.

    Yields
    ------
    bytes
        The next part of the file.

    Raises
    ------
    DownloadError
        - If the file isn't available, or its size is unknown (like livestreams).
        - If the connection drops and the download can't be resumed.
    """

    headers: dict[str, str] = _get_headers(headers)

    failures: int = 0
    offset: int = 0
    renewed_at: int = 0
    resumable: bool = False
    size: int | None = None

    timeout: aiohttp.ClientTimeout = aiohttp.ClientTimeout(total=None, sock_connect=TIMEOUT, sock_read=TIMEOUT)

    async with aiohttp.ClientSession(timeout=timeout, trust_env=True) as session:
        while size is None or offset < size:
            headers["Range"] = f"bytes={offset}-{offset + RANGE_SIZE - 1}"

            try:
                async with session.get(url, headers=headers) as response:
                    if resumable and response.status in (429, 500, 502, 503, 504):
                        response.raise_for_status()

                    new_size: int = _get_size(response, offset)
                    if size not in (None, new_size):
                        error: str = "The new link leads to a different file"
                        raise DownloadError(error)

                    size = new_size
                    resumable = response.status == 206

                    async for chunk in response.content.iter_chunked(CHUNK_SIZE):
                        failures = 0
                        offset += len(chunk)
                        yield chunk
            except DownloadRefusedError as e:
                log_exception(e)

                if not renew or offset == renewed_at:
                    raise

                logger.debug(f"Link refused; continuing with a new one at {offset} of {size} bytes")
                renewed_at = offset

                try:
                    url, new_headers = await renew()
                except Exception as error:
                    message: str = f"Couldn't get a new link ({type(error).__name__})"
                    raise DownloadError(message) from error

                headers = _get_headers(new_headers)
            except (aiohttp.ClientError, TimeoutError) as e:
                log_exception(e)
                failures += 1

                if not resumable or failures > MAX_FAILURES:
                    error: str = f"Download failed ({type(e).__name__})"
                    raise DownloadError(error) from e

                logger.debug(f"Download dropped; resuming at {offset} of {size} bytes (attempt {failures} / {MAX_FAILURES})")
                await asyncio.sleep(RETRY_DELAY * failures)

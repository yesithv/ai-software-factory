"""Issue images for the coding agent (best effort, GET only, no credentials).

Only `https://github.com/user-attachments/...` and `https://*.githubusercontent.com/...` URLs are accepted, also
for every redirect hop. At most 3 images of at most 5 MB each, with a raster image content type, are stored in the
run directory and attached to the agent's prompt. A failed download is a warning, never a failed run.
"""

from __future__ import annotations

import html
import re
import ssl
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urljoin, urlparse

import httpx

from ...domain.errors import ReadOnlyViolation
from ...logging_setup import get_logger

log = get_logger("development.images")

MAX_IMAGES = 3
MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_REDIRECTS = 3
CONTENT_TYPES = {"image/png": ".png", "image/jpeg": ".jpg", "image/gif": ".gif", "image/webp": ".webp"}

IMG_TAG_RE = re.compile(r"<img\b[^>]*?\bsrc\s*=\s*([\"'])(.*?)\1[^>]*>", re.IGNORECASE | re.DOTALL)
MARKDOWN_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)")
BARE_ATTACHMENT_RE = re.compile(r"(?<![\"'(<])\bhttps://github\.com/user-attachments/assets/[A-Za-z0-9-]+")


def is_allowed_image_url(url: str) -> bool:
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.username or parsed.password or parsed.port not in (None, 443):
        return False
    host = (parsed.hostname or "").lower()
    if host == "github.com":
        return parsed.path.startswith("/user-attachments/")
    return host.endswith(".githubusercontent.com")


def extract_image_urls(body: str) -> list[str]:
    """Image URLs in an Issue body (HTML <img> tags, Markdown images and bare attachment links), in order."""
    found: list[tuple[int, str]] = []
    for match in IMG_TAG_RE.finditer(body or ""):
        found.append((match.start(), html.unescape(match.group(2)).strip()))
    for match in MARKDOWN_IMAGE_RE.finditer(body or ""):
        found.append((match.start(), match.group(2).strip()))
    for match in BARE_ATTACHMENT_RE.finditer(body or ""):
        found.append((match.start(), match.group(0)))
    urls: list[str] = []
    for _, url in sorted(found):
        if url and url not in urls:
            urls.append(url)
    return urls


def _enforce_get(request: httpx.Request) -> None:
    if request.method.upper() != "GET":
        raise ReadOnlyViolation(f"Blocked {request.method} request: image downloads are GET only.")


@dataclass
class DownloadResult:
    images: list[Path] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


class ImageDownloader:
    def __init__(self, *, verify: ssl.SSLContext | bool = True, timeout_s: float = 20.0,
                 transport: httpx.BaseTransport | None = None, max_images: int = MAX_IMAGES,
                 max_bytes: int = MAX_IMAGE_BYTES) -> None:
        self._max_images = max_images
        self._max_bytes = max_bytes
        self._client = httpx.Client(timeout=timeout_s, transport=transport, verify=verify, follow_redirects=False,
                                    headers={"User-Agent": "ai-software-factory/0.4 (read-only)", "Accept": "image/*"},
                                    event_hooks={"request": [_enforce_get]})

    def close(self) -> None:
        self._client.close()

    def download(self, urls: list[str], folder: Path) -> DownloadResult:
        result = DownloadResult()
        allowed = []
        for url in urls:
            if is_allowed_image_url(url):
                allowed.append(url)
            else:
                result.warnings.append(f"Image not downloaded (only GitHub attachment URLs are allowed): {url[:200]}")
        if len(allowed) > self._max_images:
            result.warnings.append(f"Only the first {self._max_images} of {len(allowed)} Issue images were attached.")
        for index, url in enumerate(allowed[: self._max_images], start=1):
            try:
                result.images.append(self._fetch(url, folder, f"image-{index}"))
            except ImageError as exc:
                result.warnings.append(f"Image {index} not attached: {exc}")
            except httpx.HTTPError as exc:
                result.warnings.append(f"Image {index} not attached: download failed ({exc.__class__.__name__}).")
        return result

    def _fetch(self, url: str, folder: Path, stem: str) -> Path:
        current = url
        for _ in range(MAX_REDIRECTS + 1):
            with self._client.stream("GET", current) as response:
                if response.is_redirect:
                    target = urljoin(current, response.headers.get("location", ""))
                    if not is_allowed_image_url(target):
                        # Only the host: the path and query string of signed URLs can hold access tokens.
                        host = (urlparse(target).hostname or "an unknown host")[:100]
                        raise ImageError(f"it redirects to a host that is not allowed ({host}).")
                    current = target
                    continue
                if response.status_code != 200:
                    raise ImageError(f"GitHub answered HTTP {response.status_code}.")
                content_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
                if content_type not in CONTENT_TYPES:
                    raise ImageError(f"the content type {content_type or 'unknown'} is not a supported image.")
                length = response.headers.get("content-length")
                if length and length.isdigit() and int(length) > self._max_bytes:
                    raise ImageError(f"it is larger than {self._max_bytes // (1024 * 1024)} MB.")
                data = bytearray()
                for chunk in response.iter_bytes():
                    data.extend(chunk)
                    if len(data) > self._max_bytes:
                        raise ImageError(f"it is larger than {self._max_bytes // (1024 * 1024)} MB.")
                folder.mkdir(parents=True, exist_ok=True)
                target_file = folder / f"{stem}{CONTENT_TYPES[content_type]}"
                target_file.write_bytes(bytes(data))
                return target_file
        raise ImageError("too many redirects.")


class ImageError(Exception):
    pass

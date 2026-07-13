"""
Abstract collector base class.

Subclasses implement source-specific list fetching. File download / archive /
content-hash logic is shared here so cninfo and future EDGAR stay consistent.
"""

from __future__ import annotations

import hashlib
import logging
import re
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional, Sequence
from urllib.parse import urljoin, urlparse

import requests

logger = logging.getLogger(__name__)

PDF_MAGIC = b"%PDF"


@dataclass
class AnnouncementListItem:
    """Normalized announcement row produced by a source collector before DB write."""

    source_announcement_id: str
    title: str
    publish_date: date
    original_url: str
    file_relative_url: Optional[str] = None
    file_type_hint: Optional[str] = None  # e.g. PDF / HTML from source field
    source_type_code: Optional[str] = None  # may contain "||"-joined codes
    report_period: Optional[str] = None
    is_correction: bool = False
    sec_code: Optional[str] = None
    org_id: Optional[str] = None
    sec_name: Optional[str] = None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class DownloadResult:
    """Result of download_and_archive()."""

    file_path: str  # relative path under archive_root
    file_format: str  # pdf / html / htm / bin
    content_hash: str  # sha256 hex
    byte_size: int
    absolute_path: Path


@dataclass
class CollectorRunStats:
    fetched: int = 0
    new: int = 0
    updated: int = 0
    skipped: int = 0
    failed: int = 0
    errors: list[str] = field(default_factory=list)


class BaseCollector(ABC):
    """
    Source collector contract.

    Required overrides:
      - source_name
      - fetch_list(...)
      - run(...)  (usually orchestrates sync manager + download)

    Shared helper:
      - download_and_archive(...)
    """

    source_name: str = "base"

    def __init__(
        self,
        *,
        archive_root: Path | str,
        session: Optional[requests.Session] = None,
        user_agent: str = (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/150.0.0.0 Safari/537.36"
        ),
        referer: Optional[str] = "https://www.cninfo.com.cn/",
        send_referer: bool = True,
        timeout_seconds: float = 30.0,
        max_retries: int = 3,
        retry_backoff_seconds: float = 1.5,
        request_interval_seconds: float = 0.8,
    ) -> None:
        self.archive_root = Path(archive_root)
        self.session = session or requests.Session()
        self.user_agent = user_agent
        self.referer = referer
        self.send_referer = send_referer
        self.timeout_seconds = timeout_seconds
        self.max_retries = max_retries
        self.retry_backoff_seconds = retry_backoff_seconds
        self.request_interval_seconds = request_interval_seconds
        self._last_request_at: float = 0.0

    # ----- abstract API -------------------------------------------------

    @abstractmethod
    def fetch_list(
        self,
        *,
        code: str,
        org_id: str,
        date_from: Optional[date] = None,
        date_to: Optional[date] = None,
        page_size: int = 30,
        **kwargs: Any,
    ) -> Iterable[AnnouncementListItem]:
        """Yield normalized announcement list items for one company."""

    @abstractmethod
    def run(
        self,
        companies: Sequence[Mapping[str, Any]],
        **kwargs: Any,
    ) -> CollectorRunStats:
        """
        End-to-end: fetch → sync/incremental compare → download → persist.
        Concrete collectors wire this to sync.manager.
        """

    # ----- HTTP helpers -------------------------------------------------

    def _throttle(self) -> None:
        elapsed = time.monotonic() - self._last_request_at
        wait = self.request_interval_seconds - elapsed
        if wait > 0:
            time.sleep(wait)

    def _default_headers(self) -> dict[str, str]:
        headers = {"User-Agent": self.user_agent}
        if self.send_referer and self.referer:
            headers["Referer"] = self.referer
        return headers

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Optional[Mapping[str, str]] = None,
        **kwargs: Any,
    ) -> requests.Response:
        """HTTP request with interval + retry. No auth cookies/tokens."""
        merged = dict(self._default_headers())
        if headers:
            merged.update(headers)

        last_exc: Optional[BaseException] = None
        for attempt in range(1, self.max_retries + 1):
            self._throttle()
            try:
                resp = self.session.request(
                    method,
                    url,
                    headers=merged,
                    timeout=self.timeout_seconds,
                    **kwargs,
                )
                self._last_request_at = time.monotonic()
                if resp.status_code in (429, 500, 502, 503, 504):
                    raise requests.HTTPError(
                        f"retryable status {resp.status_code}",
                        response=resp,
                    )
                return resp
            except (requests.RequestException, requests.HTTPError) as exc:
                last_exc = exc
                sleep_for = self.retry_backoff_seconds * attempt
                logger.warning(
                    "%s request failed (%s/%s) %s %s: %s; sleep %.1fs",
                    self.source_name,
                    attempt,
                    self.max_retries,
                    method,
                    url,
                    exc,
                    sleep_for,
                )
                time.sleep(sleep_for)
        assert last_exc is not None
        raise last_exc

    # ----- download & archive -------------------------------------------

    def download_and_archive(
        self,
        *,
        file_url: str,
        market: str,
        code: str,
        publish_date: date,
        source_announcement_id: str,
        version_no: int = 1,
        file_type_hint: Optional[str] = None,
        relative_url: Optional[str] = None,
    ) -> DownloadResult:
        """
        Download announcement body and write under::

            {archive_root}/{source}/{market}/{code}/{yyyy}/{id}_v{version}.{ext}

        Extension / format priority (verified for cninfo):
          1. ``file_type_hint`` (e.g. adjunctType=PDF)
          2. URL path suffix
          3. Content magic bytes (``%PDF`` → pdf; else html/bin)

        Does **not** read Content-Disposition (absent on cninfo CDN).
        Referer is optional polite header only — CDN has no Referer check.
        """
        resp = self.request("GET", file_url, stream=True)
        resp.raise_for_status()
        content = resp.content

        ext, file_format = self.resolve_file_format(
            file_type_hint=file_type_hint,
            url=file_url,
            relative_url=relative_url,
            content=content,
            content_type=resp.headers.get("Content-Type"),
        )

        year = f"{publish_date.year:04d}"
        filename = f"{source_announcement_id}_v{version_no}.{ext}"
        rel_path = Path(self.source_name) / market / code / year / filename
        abs_path = self.archive_root / rel_path
        abs_path.parent.mkdir(parents=True, exist_ok=True)
        abs_path.write_bytes(content)

        digest = hashlib.sha256(content).hexdigest()
        logger.info(
            "archived %s (%s bytes, sha256=%s…)",
            rel_path.as_posix(),
            len(content),
            digest[:12],
        )
        return DownloadResult(
            file_path=rel_path.as_posix(),
            file_format=file_format,
            content_hash=digest,
            byte_size=len(content),
            absolute_path=abs_path,
        )

    @staticmethod
    def resolve_file_format(
        *,
        file_type_hint: Optional[str],
        url: str,
        relative_url: Optional[str],
        content: bytes,
        content_type: Optional[str] = None,
    ) -> tuple[str, str]:
        """
        Return ``(extension, file_format)``.

        Priority: adjunctType hint → URL suffix → magic / content-type.
        """
        hint = (file_type_hint or "").strip().lower()
        if hint in {"pdf", "application/pdf"}:
            return "pdf", "pdf"
        if hint in {"html", "htm", "text/html"}:
            return ("htm" if hint == "htm" else "html"), (
                hint if hint in {"html", "htm"} else "html"
            )

        for candidate in (relative_url, url):
            if not candidate:
                continue
            path = urlparse(candidate).path
            m = re.search(r"\.([A-Za-z0-9]{2,5})$", path)
            if m:
                ext = m.group(1).lower()
                if ext == "pdf":
                    return "pdf", "pdf"
                if ext in {"html", "htm"}:
                    return ext, ext

        if content.startswith(PDF_MAGIC):
            return "pdf", "pdf"

        ct = (content_type or "").split(";")[0].strip().lower()
        if ct == "application/pdf":
            return "pdf", "pdf"
        if ct in {"text/html", "application/xhtml+xml"}:
            return "html", "html"
        if content.lstrip().startswith(b"<"):
            return "html", "html"

        return "bin", "bin"

    @staticmethod
    def build_static_url(static_base: str, relative_url: str) -> str:
        """Join CDN base with adjunctUrl (leading slashes tolerated)."""
        return urljoin(
            static_base if static_base.endswith("/") else static_base + "/",
            relative_url.lstrip("/"),
        )

    @staticmethod
    def utcnow() -> datetime:
        return datetime.now(timezone.utc)

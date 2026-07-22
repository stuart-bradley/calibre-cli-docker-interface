"""Provider-neutral metadata result + fetch orchestration.

Refresh looks up a book via Google Books first (best coverage + covers) and falls
back to Open Library (keyless, reliable) when Google fails or has no match.
"""

from __future__ import annotations

import logging
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class BookMetadata:
    title: str | None = None
    authors: list[str] = field(default_factory=list)
    comments: str | None = None
    publisher: str | None = None
    pubdate: str | None = None
    tags: list[str] = field(default_factory=list)
    isbn: str | None = None
    cover_url: str | None = None


def _title_variants(title: str | None) -> list[str]:
    """Query variants, most specific first. Calibre titles often carry a series
    subtitle ("The Dungeon Anarchist's Cookbook: Dungeon Crawler Carl Book 3")
    that over-constrains a search; the pre-colon main title matches far better."""
    if not title:
        return []
    variants = [title]
    main = title.split(":", 1)[0].strip()
    if main and main != title:
        variants.append(main)
    return variants


def fetch(
    *,
    title: str | None,
    authors: list[str],
    isbn: str | None,
    google_api_key: str | None,
    country: str | None = None,
    timeout: float = 30,
) -> BookMetadata | None:
    """Look up a book, most-reliable signal first: ISBN, then the full title, then
    the main title with any subtitle stripped. Each pass tries Google Books then
    Open Library (keyless fallback). Returns None only when every pass misses."""
    from app.services import google_books, open_library

    def _providers(query_title: str | None, query_isbn: str | None) -> BookMetadata | None:
        result = google_books.fetch(
            title=query_title,
            authors=authors,
            isbn=query_isbn,
            api_key=google_api_key,
            country=country,
            timeout=timeout,
        )
        if result is not None:
            return result
        log.info("google books miss; trying open library")
        return open_library.fetch(
            title=query_title, authors=authors, isbn=query_isbn, timeout=timeout
        )

    if isbn:
        result = _providers(title, isbn)
        if result is not None:
            return result

    for variant in _title_variants(title):
        result = _providers(variant, None)
        if result is not None:
            return result
    return None


def download_cover(url: str, dest: Path, *, timeout: float = 30) -> bool:
    """Download a cover image to dest. Returns True on success."""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "calibre-web-cli"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = resp.read()
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        log.warning("cover download failed: %s", e)
        return False
    if not data:
        return False
    dest.write_bytes(data)
    return True

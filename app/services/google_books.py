"""Google Books API v1 client for metadata lookup.

Field mapping follows the documented `Volumes` resource `volumeInfo` schema
(https://developers.google.com/books/docs/v1/reference/volumes), not sampled
responses. Only the fields the refresh flow writes are extracted.
"""

from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request

from app.services.book_metadata import BookMetadata

log = logging.getLogger(__name__)

_API_URL = "https://www.googleapis.com/books/v1/volumes"
# Google's backend intermittently 503s ("backendFailed"); 429 is quota. Retry these.
_RETRY_STATUS = frozenset({429, 500, 502, 503})
# imageLinks keys from largest to smallest (documented set).
_IMAGE_PREFERENCE = ("extraLarge", "large", "medium", "small", "thumbnail", "smallThumbnail")


# One retry only: catches a lone transient 503 without stalling. During a sustained
# 503 spell more retries just waste time — the Open Library fallback handles it.
def _request(params: dict[str, object], *, timeout: float, retries: int = 1) -> dict | None:
    url = _API_URL + "?" + urllib.parse.urlencode(params)
    delay = 1.0
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "calibre-web-cli"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as e:
            if e.code in _RETRY_STATUS and attempt < retries:
                log.warning("google books HTTP %s (attempt %s), retrying", e.code, attempt + 1)
                time.sleep(delay)
                delay *= 2
                continue
            log.warning("google books HTTP %s: %s", e.code, e.reason)
            return None
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            if attempt < retries:
                time.sleep(delay)
                delay *= 2
                continue
            log.warning("google books request failed: %s", e)
            return None
    return None


def _build_query(title: str | None, authors: list[str], isbn: str | None) -> str | None:
    # ISBN is exact; prefer it. Otherwise combine title + first author.
    if isbn:
        return f"isbn:{isbn}"
    parts = []
    if title:
        parts.append(f"intitle:{title}")
    if authors:
        parts.append(f"inauthor:{authors[0]}")
    return " ".join(parts) if parts else None


def _isbns(volume_info: dict) -> dict[str, str]:
    out: dict[str, str] = {}
    for ident in volume_info.get("industryIdentifiers", []) or []:
        t, v = ident.get("type"), (ident.get("identifier") or "").strip()
        if t and v:
            out[t] = v
    return out


def _select_volume(items: list[dict], isbn: str | None) -> dict | None:
    """Pick the best volumeInfo. With an ISBN, prefer the item whose identifiers
    contain it; otherwise the first result (Google orders by relevance)."""
    if not items:
        return None
    if isbn:
        want = isbn.replace("-", "").strip()
        for it in items:
            vi = it.get("volumeInfo", {})
            if want in {v.replace("-", "") for v in _isbns(vi).values()}:
                return vi
    return items[0].get("volumeInfo", {})


def _best_cover_url(volume_info: dict) -> str | None:
    links = volume_info.get("imageLinks") or {}
    for key in _IMAGE_PREFERENCE:
        url = links.get(key)
        if url:
            # Prefer https and drop the page-curl overlay Google adds by default.
            return url.replace("http://", "https://").replace("&edge=curl", "")
    return None


def _to_book(volume_info: dict) -> BookMetadata:
    title = (volume_info.get("title") or "").strip() or None
    subtitle = (volume_info.get("subtitle") or "").strip()
    if title and subtitle:
        title = f"{title}: {subtitle}"
    isbns = _isbns(volume_info)
    isbn = isbns.get("ISBN_13") or isbns.get("ISBN_10")
    return BookMetadata(
        title=title,
        authors=[a.strip() for a in volume_info.get("authors", []) or [] if a.strip()],
        comments=(volume_info.get("description") or "").strip() or None,
        publisher=(volume_info.get("publisher") or "").strip() or None,
        pubdate=(volume_info.get("publishedDate") or "").strip() or None,
        tags=[c.strip() for c in volume_info.get("categories", []) or [] if c.strip()],
        isbn=isbn,
        cover_url=_best_cover_url(volume_info),
    )


def fetch(
    *,
    title: str | None,
    authors: list[str],
    isbn: str | None,
    api_key: str | None,
    country: str | None = None,
    timeout: float = 30,
) -> BookMetadata | None:
    """Look up a single best-match volume. Returns None when the query can't be
    built, the request fails, or nothing matches."""
    query = _build_query(title, authors, isbn)
    if not query:
        return None
    params: dict[str, object] = {"q": query, "maxResults": 5, "printType": "books"}
    if api_key:
        params["key"] = api_key
    if country:
        params["country"] = country

    data = _request(params, timeout=timeout)
    if not data:
        return None
    volume_info = _select_volume(data.get("items", []) or [], isbn)
    if not volume_info:
        return None
    return _to_book(volume_info)

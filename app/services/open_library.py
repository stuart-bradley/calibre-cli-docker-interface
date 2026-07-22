"""Open Library metadata provider (keyless fallback for Google Books).

Uses the documented read APIs:
  - by ISBN:  /api/books?bibkeys=ISBN:<n>&format=json&jscmd=data
  - by search: /search.json?title=<t>&author=<a>
Covers come from covers.openlibrary.org. Descriptions require an extra Works
call and are not fetched here — Open Library is the fallback, so title/authors/
publisher/subjects/cover are the goal.
"""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.parse
import urllib.request

from app.services.book_metadata import BookMetadata

log = logging.getLogger(__name__)

_BASE = "https://openlibrary.org"
_COVER = "https://covers.openlibrary.org/b/id/{cover_id}-L.jpg"
_MAX_TAGS = 8


def _get_json(url: str, *, timeout: float) -> dict | list | None:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "calibre-web-cli"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.load(resp)
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as e:
        log.warning("open library request failed: %s", e)
        return None


def _from_isbn(isbn: str, *, timeout: float) -> BookMetadata | None:
    key = f"ISBN:{isbn}"
    url = f"{_BASE}/api/books?" + urllib.parse.urlencode(
        {"bibkeys": key, "format": "json", "jscmd": "data"}
    )
    data = _get_json(url, timeout=timeout)
    if not isinstance(data, dict) or key not in data:
        return None
    rec = data[key]
    publishers = rec.get("publishers") or []
    cover = rec.get("cover") or {}
    return BookMetadata(
        title=(rec.get("title") or "").strip() or None,
        authors=[a["name"].strip() for a in rec.get("authors", []) if a.get("name")],
        publisher=(publishers[0].get("name") if publishers else None),
        pubdate=(rec.get("publish_date") or "").strip() or None,
        tags=[s["name"].strip() for s in (rec.get("subjects") or []) if s.get("name")][:_MAX_TAGS],
        isbn=isbn,
        cover_url=cover.get("large") or cover.get("medium") or None,
    )


def _from_search(title: str | None, authors: list[str], *, timeout: float) -> BookMetadata | None:
    params = {"limit": 1}
    if title:
        params["title"] = title
    if authors:
        params["author"] = authors[0]
    if "title" not in params and "author" not in params:
        return None
    url = f"{_BASE}/search.json?" + urllib.parse.urlencode(params)
    data = _get_json(url, timeout=timeout)
    if not isinstance(data, dict) or not data.get("docs"):
        return None
    doc = data["docs"][0]
    isbns = doc.get("isbn") or []
    cover_id = doc.get("cover_i")
    publishers = doc.get("publisher") or []
    year = doc.get("first_publish_year")
    return BookMetadata(
        title=(doc.get("title") or "").strip() or None,
        authors=[a.strip() for a in doc.get("author_name", []) if a.strip()],
        publisher=(publishers[0] if publishers else None),
        pubdate=str(year) if year else None,
        tags=[s.strip() for s in (doc.get("subject") or []) if s.strip()][:_MAX_TAGS],
        isbn=(isbns[0] if isbns else None),
        cover_url=_COVER.format(cover_id=cover_id) if cover_id else None,
    )


def fetch(
    *,
    title: str | None,
    authors: list[str],
    isbn: str | None,
    timeout: float = 30,
) -> BookMetadata | None:
    """ISBN lookup first (exact), then title/author search."""
    if isbn:
        result = _from_isbn(isbn, timeout=timeout)
        if result is not None:
            return result
    return _from_search(title, authors, timeout=timeout)

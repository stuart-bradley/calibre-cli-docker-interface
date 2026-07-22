from __future__ import annotations

from app.services import book_metadata, google_books, open_library
from app.services.book_metadata import BookMetadata

_GOOGLE = BookMetadata(title="From Google", authors=["G Author"])
_OPENLIB = BookMetadata(title="From OpenLibrary", authors=["O Author"])


def test_fetch_prefers_google(monkeypatch):
    monkeypatch.setattr(google_books, "fetch", lambda **k: _GOOGLE)
    called = {"ol": False}

    def _ol(**k):
        called["ol"] = True
        return _OPENLIB

    monkeypatch.setattr(open_library, "fetch", _ol)

    result = book_metadata.fetch(title="t", authors=["a"], isbn=None, google_api_key="k")

    assert result is _GOOGLE
    assert called["ol"] is False  # OpenLibrary not consulted when Google hits


def test_fetch_falls_back_to_openlibrary(monkeypatch):
    monkeypatch.setattr(google_books, "fetch", lambda **k: None)
    monkeypatch.setattr(open_library, "fetch", lambda **k: _OPENLIB)

    result = book_metadata.fetch(title="t", authors=["a"], isbn="123", google_api_key="k")

    assert result is _OPENLIB


def test_fetch_none_when_both_miss(monkeypatch):
    monkeypatch.setattr(google_books, "fetch", lambda **k: None)
    monkeypatch.setattr(open_library, "fetch", lambda **k: None)

    assert book_metadata.fetch(title="t", authors=[], isbn=None, google_api_key=None) is None


def test_fetch_retries_with_main_title_when_full_title_misses(monkeypatch):
    # Full calibre title over-constrains; the pre-colon main title matches.
    monkeypatch.setattr(google_books, "fetch", lambda **k: None)

    def _ol(*, title, authors, isbn, timeout=30):
        return BookMetadata(title="Matched") if title == "The Real Title" else None

    monkeypatch.setattr(open_library, "fetch", _ol)

    result = book_metadata.fetch(
        title="The Real Title: A Series, Book 3", authors=[], isbn=None, google_api_key=None
    )

    assert result is not None
    assert result.title == "Matched"

from __future__ import annotations

from app.services import open_library

# Shaped per the documented /api/books?jscmd=data response.
_ISBN_DATA = {
    "ISBN:9780593135204": {
        "title": "Project Hail Mary",
        "authors": [{"name": "Andy Weir"}],
        "publishers": [{"name": "Ballantine Books"}],
        "publish_date": "2021",
        "subjects": [{"name": "Science fiction"}, {"name": "Space"}],
        "cover": {
            "small": "https://covers.openlibrary.org/b/id/1-S.jpg",
            "large": "https://covers.openlibrary.org/b/id/1-L.jpg",
        },
    }
}

# Shaped per the documented /search.json response.
_SEARCH_DATA = {
    "numFound": 1,
    "docs": [
        {
            "title": "Dungeon Crawler Carl",
            "author_name": ["Matt Dinniman"],
            "publisher": ["Ace"],
            "first_publish_year": 2020,
            "subject": ["LitRPG", "Adventure"],
            "isbn": ["9781234567897"],
            "cover_i": 15143022,
        }
    ],
}


def test_from_isbn_maps_fields(monkeypatch):
    monkeypatch.setattr(open_library, "_get_json", lambda url, *, timeout: _ISBN_DATA)

    book = open_library.fetch(title=None, authors=[], isbn="9780593135204")

    assert book.title == "Project Hail Mary"
    assert book.authors == ["Andy Weir"]
    assert book.publisher == "Ballantine Books"
    assert book.pubdate == "2021"
    assert book.tags == ["Science fiction", "Space"]
    assert book.isbn == "9780593135204"
    assert book.cover_url == "https://covers.openlibrary.org/b/id/1-L.jpg"  # prefers large


def test_search_maps_fields_and_builds_cover(monkeypatch):
    monkeypatch.setattr(open_library, "_get_json", lambda url, *, timeout: _SEARCH_DATA)

    book = open_library.fetch(title="Dungeon Crawler Carl", authors=["Matt Dinniman"], isbn=None)

    assert book.title == "Dungeon Crawler Carl"
    assert book.authors == ["Matt Dinniman"]
    assert book.publisher == "Ace"
    assert book.pubdate == "2020"
    assert book.tags == ["LitRPG", "Adventure"]
    assert book.cover_url == "https://covers.openlibrary.org/b/id/15143022-L.jpg"


def test_isbn_falls_back_to_search_when_isbn_missing(monkeypatch):
    # /api/books returns an empty object for an unknown ISBN → fall through to search.
    def fake_get(url, *, timeout):
        return {} if "api/books" in url else _SEARCH_DATA

    monkeypatch.setattr(open_library, "_get_json", fake_get)

    book = open_library.fetch(title="Dungeon Crawler Carl", authors=["Matt Dinniman"], isbn="000")

    assert book is not None
    assert book.title == "Dungeon Crawler Carl"


def test_returns_none_without_hints(monkeypatch):
    monkeypatch.setattr(open_library, "_get_json", lambda url, *, timeout: None)
    assert open_library.fetch(title=None, authors=[], isbn=None) is None

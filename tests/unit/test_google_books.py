from __future__ import annotations

from app.services import google_books

# A volumeInfo shaped per the documented Google Books Volumes resource.
_VOLUME_INFO = {
    "title": "Project Hail Mary",
    "subtitle": "A Novel",
    "authors": ["Andy Weir"],
    "publisher": "Ballantine Books",
    "publishedDate": "2021-05-04",
    "description": "A lone astronaut must save the earth.",
    "industryIdentifiers": [
        {"type": "ISBN_10", "identifier": "0593135202"},
        {"type": "ISBN_13", "identifier": "9780593135204"},
    ],
    "categories": ["Fiction / Science Fiction", "Fiction / Thrillers"],
    "imageLinks": {
        "smallThumbnail": "http://books.google.com/books/content?id=x&img=1&zoom=5&edge=curl",
        "thumbnail": "http://books.google.com/books/content?id=x&img=1&zoom=1&edge=curl",
        "large": "http://books.google.com/books/content?id=x&img=1&zoom=3&edge=curl",
    },
    "language": "en",
}


def test_to_book_maps_documented_fields():
    book = google_books._to_book(_VOLUME_INFO)
    assert book.title == "Project Hail Mary: A Novel"  # title + subtitle
    assert book.authors == ["Andy Weir"]
    assert book.comments == "A lone astronaut must save the earth."
    assert book.publisher == "Ballantine Books"
    assert book.pubdate == "2021-05-04"
    assert book.tags == ["Fiction / Science Fiction", "Fiction / Thrillers"]
    assert book.isbn == "9780593135204"  # prefers ISBN_13


def test_best_cover_prefers_largest_and_cleans_url():
    # "large" beats "thumbnail"/"smallThumbnail"; http->https and &edge=curl dropped.
    assert google_books._best_cover_url(_VOLUME_INFO) == (
        "https://books.google.com/books/content?id=x&img=1&zoom=3"
    )


def test_best_cover_none_when_no_images():
    assert google_books._best_cover_url({"title": "x"}) is None


def test_isbn10_fallback_when_no_isbn13():
    vi = {"title": "t", "industryIdentifiers": [{"type": "ISBN_10", "identifier": "0593135202"}]}
    assert google_books._to_book(vi).isbn == "0593135202"


def test_build_query_prefers_isbn():
    assert google_books._build_query("Some Title", ["An Author"], "9780593135204") == (
        "isbn:9780593135204"
    )


def test_build_query_title_and_author():
    assert google_books._build_query("Hail Mary", ["Andy Weir"], None) == (
        "intitle:Hail Mary inauthor:Andy Weir"
    )


def test_build_query_none_without_hints():
    assert google_books._build_query(None, [], None) is None


def test_select_volume_matches_isbn_over_order():
    items = [
        {
            "volumeInfo": {
                "title": "Wrong",
                "industryIdentifiers": [{"type": "ISBN_13", "identifier": "9990000000000"}],
            }
        },
        {
            "volumeInfo": {
                "title": "Right",
                "industryIdentifiers": [{"type": "ISBN_13", "identifier": "9780593135204"}],
            }
        },
    ]
    vi = google_books._select_volume(items, "9780593135204")
    assert vi["title"] == "Right"


def test_select_volume_first_when_no_isbn():
    items = [{"volumeInfo": {"title": "First"}}, {"volumeInfo": {"title": "Second"}}]
    assert google_books._select_volume(items, None)["title"] == "First"

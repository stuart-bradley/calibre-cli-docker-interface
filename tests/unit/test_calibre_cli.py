from __future__ import annotations

import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services import book_metadata, calibre_cli, db
from app.services.book_metadata import BookMetadata

LIB = Path("/tmp/fake-library")

# Minimum bytes that satisfy sniff_ebook for an .epub source — the local-file
# header a real zip opens with. Conversion refuses to run on anything else.
EPUB_BYTES = b"PK\x03\x04" + b"\x00" * 32


@pytest.fixture
def run_calls():
    return []


@pytest.fixture
def stub_run(monkeypatch, run_calls):
    """Replace _run with a stub returning queued CompletedProcess objects."""

    queue: list[subprocess.CompletedProcess] = []

    def enqueue(*procs: subprocess.CompletedProcess) -> None:
        queue.extend(procs)

    def fake_run(argv, *, input=None):
        run_calls.append(argv)
        if not queue:
            return subprocess.CompletedProcess(argv, 0, "", "")
        return queue.pop(0)

    monkeypatch.setattr(calibre_cli, "_run", fake_run)
    return enqueue


def _cp(stdout: str = "", stderr: str = "", returncode: int = 0) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


def _argv_after(argv: list[str], flag: str) -> list[str]:
    return [argv[i + 1] for i, a in enumerate(argv) if a == flag and i + 1 < len(argv)]


# --- add_book -----------------------------------------------------------------


def test_add_book_success(stub_run, run_calls):
    stub_run(_cp(stdout="Added book ids: 42\n"))

    result = calibre_cli.add_book(LIB, Path("/tmp/x.epub"))

    assert result.added is True
    assert result.duplicate is False
    assert result.book_id == 42
    assert run_calls[0][:2] == ["calibredb", "add"]
    assert "/tmp/x.epub" in run_calls[0]


def test_add_book_duplicate_via_stdout_not_exit_code(stub_run):
    # Critical: Calibre returns exit 0 for dupes and signals via stdout.
    stub_run(_cp(stdout=calibre_cli.DUPLICATE_MARKER + "\nfoo.epub\n", returncode=0))

    result = calibre_cli.add_book(LIB, Path("/tmp/foo.epub"))

    assert result.duplicate is True
    assert result.added is False
    assert result.book_id is None


def test_add_book_failure(stub_run):
    stub_run(_cp(stderr="No such file", returncode=1))

    result = calibre_cli.add_book(LIB, Path("/tmp/missing.epub"))

    assert result.added is False
    assert result.duplicate is False
    assert "No such file" in result.message


# --- show_metadata_opf --------------------------------------------------------


def test_show_metadata_opf_strips_trailing_warning(stub_run):
    # calibredb (as the unprivileged user) may append a config warning after the
    # OPF; it must be stripped so the XML parses.
    opf = (
        "<?xml version='1.0'?>\n<package><metadata>"
        "<dc:title xmlns:dc='http://purl.org/dc/elements/1.1/'>T</dc:title>"
        "</metadata></package>\n"
        "No write access to /home/appuser/.config/calibre using a temporary dir instead\n"
    )
    stub_run(_cp(stdout=opf))

    result = calibre_cli.show_metadata_opf(LIB, 7)

    assert result.endswith("</package>")
    assert "No write access" not in result


# --- refresh_metadata ---------------------------------------------------------


_OPF_WITH_TITLE_AND_AUTHOR = """<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:opf="http://www.idpf.org/2007/opf">
    <dc:title>Existing Title</dc:title>
    <dc:creator>Existing Author</dc:creator>
  </metadata>
</package>
"""

_OPF_EMPTY = """<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:opf="http://www.idpf.org/2007/opf">
    <dc:title></dc:title>
  </metadata>
</package>
"""

_GB = BookMetadata(
    title="Fetched Title",
    authors=["Fetched Author"],
    comments="A great book.",
    publisher="Tor",
    tags=["sci-fi"],
    isbn="9780000000001",
    cover_url="https://covers.example/1.jpg",
)


def _stub_refresh(
    monkeypatch,
    run_calls,
    *,
    existing_opf=_OPF_WITH_TITLE_AND_AUTHOR,
    gb=_GB,
    existing_cover: Path | None = None,
    db_book=None,
    cover_ok=True,
    capture: dict | None = None,
):
    """Stub the Google Books fetch/cover download + calibredb read/write for a
    refresh. `capture` receives the kwargs passed to google_books.fetch."""

    def fake_run(argv, *, input=None):
        run_calls.append(argv)
        if argv[:2] == ["calibredb", "show_metadata"]:
            return _cp(stdout=existing_opf)
        return _cp(returncode=0)  # set_metadata (fields and/or cover)

    monkeypatch.setattr(calibre_cli, "_run", fake_run)

    def fake_fetch(**kwargs):
        if capture is not None:
            capture.update(kwargs)
        return gb

    def fake_download(url, dest, *, timeout=30):
        if cover_ok:
            Path(dest).write_bytes(b"\xff\xd8\xff\xe0fake")
        return cover_ok

    monkeypatch.setattr(book_metadata, "fetch", fake_fetch)
    monkeypatch.setattr(book_metadata, "download_cover", fake_download)
    monkeypatch.setattr(db, "get_book", lambda lp, bid: db_book)
    monkeypatch.setattr(db, "get_cover_path", lambda lp, bid: existing_cover)


def _set_field_names(run_calls) -> list[str]:
    argv = next(a for a in run_calls if a[:2] == ["calibredb", "set_metadata"])
    return [f.split(":", 1)[0] for f in _argv_after(argv, "--field")]


def test_refresh_fill_blanks_skips_present_fields(monkeypatch, run_calls):
    _stub_refresh(monkeypatch, run_calls)

    result = calibre_cli.refresh_metadata(
        LIB, 7, mode="fill_blanks", api_key="k", fetch_covers=False
    )

    assert result.state == "fetched"
    names = _set_field_names(run_calls)
    assert "title" not in names  # present in existing → skip
    assert "authors" not in names  # present in existing → skip
    assert "comments" in names  # absent in existing → apply
    assert "publisher" in names
    assert "tags" in names


def test_refresh_overwrite_passes_all_fields(monkeypatch, run_calls):
    _stub_refresh(monkeypatch, run_calls)

    result = calibre_cli.refresh_metadata(LIB, 7, mode="overwrite", api_key="k", fetch_covers=False)

    assert result.state == "fetched"
    assert {"title", "authors", "comments", "publisher", "tags"} <= set(_set_field_names(run_calls))


def test_refresh_no_match_when_google_returns_nothing(monkeypatch, run_calls):
    _stub_refresh(monkeypatch, run_calls, existing_opf=_OPF_EMPTY, gb=None)

    result = calibre_cli.refresh_metadata(LIB, 7, mode="fill_blanks", api_key="k")

    assert result.state == "no_match"


def _did_set_cover(run_calls) -> bool:
    # A cover is applied via a set_metadata `cover:<path>` field (calibredb has
    # no set_cover command).
    return any(
        a[:2] == ["calibredb", "set_metadata"]
        and any(f.startswith("cover:") for f in _argv_after(a, "--field"))
        for a in run_calls
    )


def test_refresh_fetch_covers_false_omits_cover(monkeypatch, run_calls):
    _stub_refresh(monkeypatch, run_calls, existing_cover=None)

    calibre_cli.refresh_metadata(LIB, 7, mode="fill_blanks", api_key="k", fetch_covers=False)

    assert not _did_set_cover(run_calls)


def test_refresh_fill_blanks_applies_cover_when_missing(monkeypatch, run_calls):
    _stub_refresh(monkeypatch, run_calls, existing_cover=None)

    result = calibre_cli.refresh_metadata(
        LIB, 7, mode="fill_blanks", api_key="k", fetch_covers=True
    )

    assert _did_set_cover(run_calls)
    assert "cover applied" in result.message


def test_refresh_fill_blanks_skips_cover_when_present(monkeypatch, run_calls, tmp_path):
    _stub_refresh(monkeypatch, run_calls, existing_cover=tmp_path / "existing.jpg")

    calibre_cli.refresh_metadata(LIB, 7, mode="fill_blanks", api_key="k", fetch_covers=True)

    assert not _did_set_cover(run_calls)


def test_refresh_overwrite_always_applies_cover(monkeypatch, run_calls, tmp_path):
    _stub_refresh(monkeypatch, run_calls, existing_cover=tmp_path / "existing.jpg")

    result = calibre_cli.refresh_metadata(LIB, 7, mode="overwrite", api_key="k", fetch_covers=True)

    assert _did_set_cover(run_calls)
    assert "cover applied" in result.message


def test_refresh_queries_google_with_isbn_and_key(monkeypatch, run_calls):
    cap: dict = {}
    _stub_refresh(
        monkeypatch,
        run_calls,
        db_book=SimpleNamespace(title="Existing Title", identifiers={"isbn": "9780008498269"}),
        capture=cap,
    )

    calibre_cli.refresh_metadata(
        LIB, 7, mode="overwrite", api_key="KEY", country="GB", fetch_covers=False
    )

    assert cap["isbn"] == "9780008498269"
    assert cap["google_api_key"] == "KEY"
    assert cap["country"] == "GB"


def test_refresh_recovers_annas_archive_for_query(monkeypatch, run_calls):
    junk = (
        "The Full English  A Journey in Search of a Country and its "
        "-- Stuart Maconie -- S l, 2023 -- HarperCollins Publishers Ltd "
        "-- isbn13 9780008498269 -- 091fabaf27040392e5ea47bc0dbbaee8 -- Anna’s Archive"
    )
    junk_opf = _OPF_WITH_TITLE_AND_AUTHOR.replace("Existing Title", junk).replace(
        "Existing Author", "Unknown"
    )
    cap: dict = {}
    _stub_refresh(
        monkeypatch,
        run_calls,
        existing_opf=junk_opf,
        db_book=SimpleNamespace(title=junk, identifiers={}),
        capture=cap,
    )

    calibre_cli.refresh_metadata(LIB, 7, mode="overwrite", api_key="k", fetch_covers=False)

    assert cap["title"] == "The Full English A Journey in Search of a Country and its"
    assert cap["authors"] == ["Stuart Maconie"]
    assert cap["isbn"] == "9780008498269"


def test_recover_annas_archive_metadata_parses_fields():
    junk = (
        "The Full English  A Journey in Search of a Country and its "
        "-- Stuart Maconie -- S l, 2023 -- HarperCollins Publishers Ltd "
        "-- isbn13 9780008498269 -- 091fabaf27040392e5ea47bc0dbbaee8 -- Anna’s Archive"
    )
    title, author, isbn = calibre_cli._recover_annas_archive_metadata(junk)
    assert title == "The Full English A Journey in Search of a Country and its"
    assert author == "Stuart Maconie"
    assert isbn == "9780008498269"


def test_recover_annas_archive_metadata_ignores_normal_titles():
    assert calibre_cli._recover_annas_archive_metadata(
        "Carl's Doomsday Scenario: Dungeon Crawler Carl Book 2"
    ) == (None, None, None)
    assert calibre_cli._recover_annas_archive_metadata(None) == (None, None, None)


def test_refresh_uses_isbn10_shaped_asin_when_no_isbn(monkeypatch, run_calls):
    cap: dict = {}
    _stub_refresh(
        monkeypatch,
        run_calls,
        db_book=SimpleNamespace(title="Existing Title", identifiers={"amazon": "0135398576"}),
        capture=cap,
    )
    calibre_cli.refresh_metadata(LIB, 7, mode="overwrite", api_key="k", fetch_covers=False)
    assert cap["isbn"] == "0135398576"


def test_refresh_ignores_kindle_asin_for_lookup(monkeypatch, run_calls):
    cap: dict = {}
    _stub_refresh(
        monkeypatch,
        run_calls,
        db_book=SimpleNamespace(title="Existing Title", identifiers={"mobi-asin": "B08FHBV4ZX"}),
        capture=cap,
    )
    calibre_cli.refresh_metadata(LIB, 7, mode="overwrite", api_key="k", fetch_covers=False)
    assert cap["isbn"] is None


# --- edit metadata ------------------------------------------------------------


def test_merge_identifiers_updates_and_preserves():
    val = calibre_cli.merge_identifiers(
        {"mobi-asin": "B08X", "isbn": "old"},
        {"isbn": "9780135398579", "amazon": "B08FHBV4ZX"},
    )
    parts = dict(p.split(":", 1) for p in val.split(","))
    assert parts["isbn"] == "9780135398579"
    assert parts["amazon"] == "B08FHBV4ZX"
    assert parts["mobi-asin"] == "B08X"  # untouched


def test_merge_identifiers_blank_removes():
    val = calibre_cli.merge_identifiers({"mobi-asin": "B08X", "isbn": "old"}, {"isbn": ""})
    assert val == "mobi-asin:B08X"


def test_looks_like_isbn10():
    assert calibre_cli.looks_like_isbn10("0135398576")
    assert calibre_cli.looks_like_isbn10("080442957X")
    assert not calibre_cli.looks_like_isbn10("B08FHBV4ZX")  # Kindle ASIN
    assert not calibre_cli.looks_like_isbn10("9780135398579")  # 13 digits


def test_set_book_metadata_argv_and_success(stub_run, run_calls):
    stub_run(_cp(returncode=0))
    ok, msg = calibre_cli.set_book_metadata(LIB, 7, {"title": "New", "tags": "a,b"})
    assert ok is True
    argv = run_calls[-1]
    assert argv[:2] == ["calibredb", "set_metadata"]
    assert "title:New" in _argv_after(argv, "--field")
    assert "tags:a,b" in _argv_after(argv, "--field")


def test_set_book_metadata_reports_failure(stub_run):
    stub_run(_cp(stderr="boom", returncode=1))
    ok, msg = calibre_cli.set_book_metadata(LIB, 7, {"title": "New"})
    assert ok is False
    assert "boom" in msg


def test_set_book_metadata_detects_concurrent_calibre(stub_run):
    # calibredb exits 0 but silently aborts when another calibre process holds
    # the library — must be reported as a failure, not a false success.
    stub_run(_cp(stdout="Another calibre program such as calibre-server is running", returncode=0))
    ok, msg = calibre_cli.set_book_metadata(LIB, 7, {"title": "New"})
    assert ok is False
    assert "another calibre process" in msg.lower()


# --- convert_book -------------------------------------------------------------


def test_convert_argv_shape(stub_run, run_calls, tmp_path, monkeypatch):
    src = tmp_path / "in.epub"
    src.write_bytes(EPUB_BYTES)

    def resolver(book_id, fmt):
        assert (book_id, fmt) == (7, "EPUB")
        return src

    # The conversion produces a file under a temp dir; stub _run to create it.
    def fake_run(argv, *, input=None):
        run_calls.append(argv)
        if argv[0] == "ebook-convert":
            Path(argv[2]).write_bytes(b"converted")
        return subprocess.CompletedProcess(argv, 0, "ok", "")

    monkeypatch.setattr(calibre_cli, "_run", fake_run)

    result = calibre_cli.convert_book(
        LIB, 7, "AZW3", available_formats=["EPUB"], source_path_resolver=resolver
    )

    assert result.state == "done"
    convert_argv = next(a for a in run_calls if a[0] == "ebook-convert")
    assert convert_argv[1] == str(src)
    assert convert_argv[2].endswith(".azw3")
    add_format_argv = next(a for a in run_calls if a[:2] == ["calibredb", "add_format"])
    assert "7" in add_format_argv


def test_convert_no_source_format():
    def resolver(*_args):
        return None

    result = calibre_cli.convert_book(
        LIB, 7, "EPUB", available_formats=["EPUB"], source_path_resolver=resolver
    )

    assert result.state == "no_source"


def test_convert_rejects_empty_source_without_running_calibre(tmp_path, run_calls, monkeypatch):
    """A 0-byte source only yields an opaque BadZipfile traceback from
    ebook-convert. Fail early with a message that names the real problem."""
    src = tmp_path / "in.epub"
    src.touch()

    monkeypatch.setattr(calibre_cli, "_run", lambda argv, *, input=None: run_calls.append(argv))

    result = calibre_cli.convert_book(
        LIB, 7, "AZW3", available_formats=["EPUB"], source_path_resolver=lambda *_: src
    )

    assert result.state == "error"
    assert "0 bytes" in result.message
    assert run_calls == []  # never spawned ebook-convert


def test_convert_rejects_mislabelled_source(tmp_path, run_calls, monkeypatch):
    src = tmp_path / "in.epub"
    src.write_bytes(b"<html>404 Not Found</html>")

    monkeypatch.setattr(calibre_cli, "_run", lambda argv, *, input=None: run_calls.append(argv))

    result = calibre_cli.convert_book(
        LIB, 7, "AZW3", available_formats=["EPUB"], source_path_resolver=lambda *_: src
    )

    assert result.state == "error"
    assert "zip header" in result.message
    assert run_calls == []


def test_convert_treats_empty_output_as_failure(tmp_path, monkeypatch, run_calls):
    """Exit 0 with a 0-byte output must not reach add_format — that would just
    plant the next broken source file in the library."""
    src = tmp_path / "in.epub"
    src.write_bytes(EPUB_BYTES)

    def fake_run(argv, *, input=None):
        run_calls.append(argv)
        if argv[0] == "ebook-convert":
            Path(argv[2]).touch()
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(calibre_cli, "_run", fake_run)

    result = calibre_cli.convert_book(
        LIB, 7, "AZW3", available_formats=["EPUB"], source_path_resolver=lambda *_: src
    )

    assert result.state == "error"
    assert not any(a[:2] == ["calibredb", "add_format"] for a in run_calls)


# --- sniff_ebook --------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "content"),
    [
        ("book.epub", b"PK\x03\x04rest"),
        ("book.kepub", b"PK\x03\x04rest"),
        ("book.cbz", b"PK\x03\x04rest"),
        ("book.mobi", b"\x00" * 60 + b"BOOKMOBI" + b"\x00" * 40),
        ("book.azw3", b"\x00" * 60 + b"BOOKMOBI" + b"\x00" * 40),
        ("book.pdf", b"%PDF-1.7\nrest"),
        ("book.cbr", b"Rar!\x1a\x07\x00rest"),
        ("book.lit", b"ITOLITLSrest"),
        ("book.fb2", b"\xef\xbb\xbf<?xml version='1.0'?><FictionBook>"),
        # Not in the magic table — non-empty is all we can honestly assert.
        ("book.weird", b"anything at all"),
    ],
)
def test_sniff_ebook_accepts_valid_containers(tmp_path, name, content):
    path = tmp_path / name
    path.write_bytes(content)
    assert calibre_cli.sniff_ebook(path) is None


@pytest.mark.parametrize(
    "name",
    ["book.epub", "book.mobi", "book.azw3", "book.pdf", "book.cbz", "book.fb2", "book.weird"],
)
def test_sniff_ebook_rejects_empty_file_whatever_the_extension(tmp_path, name):
    path = tmp_path / name
    path.touch()
    assert calibre_cli.sniff_ebook(path) == "empty file (0 bytes)"


@pytest.mark.parametrize(
    ("name", "content", "expected"),
    [
        # The actual shape of the bug: an HTML error page saved as .epub.
        ("book.epub", b"<html>404 Not Found</html>", "zip header"),
        ("book.mobi", b"\x00" * 200, "BOOKMOBI"),
        ("book.azw3", b"PK\x03\x04not-a-mobi", "BOOKMOBI"),
        ("book.pdf", b"just some text, no header", "%PDF"),
        ("book.cbr", b"PK\x03\x04zip-not-rar", "rar"),
        ("book.lit", b"nope", "ITOLITLS"),
        ("book.fb2", b"\x89PNG\r\n\x1a\n", "XML"),
    ],
)
def test_sniff_ebook_rejects_content_not_matching_extension(tmp_path, name, content, expected):
    path = tmp_path / name
    path.write_bytes(content)
    reason = calibre_cli.sniff_ebook(path)
    assert reason is not None
    assert expected in reason


def test_sniff_ebook_reports_missing_file_rather_than_raising(tmp_path):
    assert calibre_cli.sniff_ebook(tmp_path / "nope.epub") is not None


# --- delete_book --------------------------------------------------------------


def test_delete_book_argv_shape(stub_run, run_calls):
    ok, msg = calibre_cli.delete_book(LIB, 650)

    assert ok is True
    assert "650" in msg
    argv = run_calls[0]
    assert argv[:2] == ["calibredb", "remove"]
    # --permanent is deliberate: Calibre's Recycle Bin relies on a desktop trash
    # service that isn't present in the container.
    assert "--permanent" in argv
    assert _argv_after(argv, "--library-path") == [str(LIB)]
    assert argv[-1] == "650"


def test_delete_book_reports_failure(stub_run):
    stub_run(_cp(stderr="no such book", returncode=1))

    ok, msg = calibre_cli.delete_book(LIB, 650)

    assert ok is False
    assert "no such book" in msg


def test_delete_book_detects_concurrent_calibre(stub_run):
    # Same exit-0-but-aborted trap as set_book_metadata.
    stub_run(_cp(stdout="Another calibre program such as calibre-server is running", returncode=0))

    ok, msg = calibre_cli.delete_book(LIB, 650)

    assert ok is False
    assert "another calibre process" in msg.lower()


# --- convert_to_temp_file -----------------------------------------------------


def test_convert_to_temp_file_returns_path_with_preserved_stem(tmp_path, monkeypatch, run_calls):
    src = tmp_path / "Some Book - An Author.epub"
    src.write_bytes(EPUB_BYTES)

    def fake_run(argv, *, input=None):
        run_calls.append(argv)
        if argv[0] == "ebook-convert":
            # Simulate a successful conversion by creating the output file.
            Path(argv[2]).write_bytes(b"azw3 bytes")
        return subprocess.CompletedProcess(argv, 0, "ok", "")

    monkeypatch.setattr(calibre_cli, "_run", fake_run)

    out = calibre_cli.convert_to_temp_file(src, "AZW3")

    assert out is not None
    assert out.exists()
    # Same stem as the source, AZW3 extension, in a fresh temp dir.
    assert out.name == "Some Book - An Author.azw3"
    assert out.parent != src.parent
    assert tempfile.gettempdir() in str(out)
    convert_argv = run_calls[0]
    assert convert_argv[0] == "ebook-convert"
    assert convert_argv[1] == str(src)
    assert convert_argv[2] == str(out)


def test_convert_to_temp_file_passes_sibling_cover(tmp_path, monkeypatch, run_calls):
    """Calibre stores ``cover.jpg`` next to the book file in each library
    directory. The converter must pass it through ``--cover=`` so the
    Kindle library tile renders the right artwork instead of a placeholder."""
    src = tmp_path / "Book - Author.epub"
    src.write_bytes(EPUB_BYTES)
    cover = tmp_path / "cover.jpg"
    cover.write_bytes(b"\xff\xd8\xff\xe0fake-jpeg")

    def fake_run(argv, *, input=None):
        run_calls.append(argv)
        if argv[0] == "ebook-convert":
            Path(argv[2]).write_bytes(b"azw3")
        return subprocess.CompletedProcess(argv, 0, "ok", "")

    monkeypatch.setattr(calibre_cli, "_run", fake_run)

    out = calibre_cli.convert_to_temp_file(src, "AZW3")

    assert out is not None
    convert_argv = run_calls[0]
    assert f"--cover={cover}" in convert_argv


def test_convert_to_temp_file_omits_cover_when_missing(tmp_path, monkeypatch, run_calls):
    src = tmp_path / "Book - Author.epub"
    src.write_bytes(EPUB_BYTES)

    def fake_run(argv, *, input=None):
        run_calls.append(argv)
        if argv[0] == "ebook-convert":
            Path(argv[2]).write_bytes(b"azw3")
        return subprocess.CompletedProcess(argv, 0, "ok", "")

    monkeypatch.setattr(calibre_cli, "_run", fake_run)

    out = calibre_cli.convert_to_temp_file(src, "AZW3")

    assert out is not None
    convert_argv = run_calls[0]
    assert not any(a.startswith("--cover=") for a in convert_argv)


def test_convert_to_temp_file_returns_none_on_nonzero_exit(tmp_path, monkeypatch, run_calls):
    src = tmp_path / "Book.epub"
    src.write_bytes(EPUB_BYTES)

    def fake_run(argv, *, input=None):
        run_calls.append(argv)
        return subprocess.CompletedProcess(argv, 1, "", "boom")

    monkeypatch.setattr(calibre_cli, "_run", fake_run)

    assert calibre_cli.convert_to_temp_file(src, "AZW3") is None


def test_convert_to_temp_file_returns_none_on_empty_output(tmp_path, monkeypatch, run_calls):
    """ebook-convert can exit 0 but leave an empty file when the source is
    malformed in a way the converter mishandles silently. Treat zero-byte
    output as failure so the caller doesn't ship junk to the device."""
    src = tmp_path / "Book.epub"
    src.write_bytes(EPUB_BYTES)

    def fake_run(argv, *, input=None):
        run_calls.append(argv)
        if argv[0] == "ebook-convert":
            Path(argv[2]).touch()
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(calibre_cli, "_run", fake_run)

    assert calibre_cli.convert_to_temp_file(src, "AZW3") is None


def test_convert_to_temp_file_cleans_up_failed_tmpdir(tmp_path, monkeypatch, run_calls):
    """No partial tmp directory should be left behind on failure."""
    src = tmp_path / "Book.epub"
    src.write_bytes(EPUB_BYTES)

    seen_tmpdirs: list[Path] = []

    real_mkdtemp = tempfile.mkdtemp

    def tracking_mkdtemp(*a, **k):
        d = real_mkdtemp(*a, **k)
        seen_tmpdirs.append(Path(d))
        return d

    monkeypatch.setattr(calibre_cli.tempfile, "mkdtemp", tracking_mkdtemp)
    monkeypatch.setattr(
        calibre_cli,
        "_run",
        lambda argv, *, input=None: subprocess.CompletedProcess(argv, 1, "", "boom"),
    )

    assert calibre_cli.convert_to_temp_file(src, "AZW3") is None
    assert seen_tmpdirs, "test setup: mkdtemp should have been called"
    for d in seen_tmpdirs:
        assert not d.exists()


# --- logging ------------------------------------------------------------------


def test_run_logs_argv(caplog, monkeypatch):
    # Replace subprocess.run so the real one isn't invoked.
    monkeypatch.setattr(
        calibre_cli.subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(a[0], 0, "", ""),
    )

    with caplog.at_level("INFO", logger=calibre_cli.log.name):
        calibre_cli._run(["calibredb", "add", "x.epub"])

    assert any("calibredb add x.epub" in r.message for r in caplog.records)


# --- Kindle sidecar thumbnail helpers -----------------------------------------


from tests.fakes.books import make_minimal_mobi as _make_minimal_mobi  # noqa: E402


def test_read_mobi_identity_extracts_uuid_and_cdetype(tmp_path):
    f = tmp_path / "fake.mobi"
    f.write_bytes(_make_minimal_mobi("test-uuid-1234", "EBOK"))
    assert calibre_cli.read_mobi_identity(f) == ("test-uuid-1234", "EBOK")


def test_read_mobi_identity_missing_cdetype_returns_none(tmp_path):
    f = tmp_path / "fake.mobi"
    f.write_bytes(_make_minimal_mobi("only-uuid", None))
    assert calibre_cli.read_mobi_identity(f) == ("only-uuid", None)


def test_read_mobi_identity_non_mobi_returns_none(tmp_path):
    f = tmp_path / "garbage.epub"
    f.write_bytes(b"PK\x03\x04" + b"\x00" * 200)
    assert calibre_cli.read_mobi_identity(f) == (None, None)


def test_read_mobi_identity_missing_file_returns_none(tmp_path):
    assert calibre_cli.read_mobi_identity(tmp_path / "nope.mobi") == (None, None)


def test_kindle_thumbnail_name_format():
    assert (
        calibre_cli.kindle_thumbnail_name("abc-123", "EBOK")
        == "thumbnail_abc-123_EBOK_portrait.jpg"
    )


def test_make_kindle_thumbnail_writes_jpeg(tmp_path):
    PIL = pytest.importorskip("PIL.Image")
    src = tmp_path / "cover.jpg"
    img = PIL.new("RGB", (200, 300), color=(64, 128, 255))
    img.save(src, "JPEG")
    dst = tmp_path / "thumb.jpg"
    assert calibre_cli.make_kindle_thumbnail(src, dst, size=(100, 142)) is True
    assert dst.is_file()
    out = PIL.open(dst)
    assert out.format == "JPEG"
    assert out.size == (100, 142)


def test_make_kindle_thumbnail_returns_false_on_bad_source(tmp_path):
    src = tmp_path / "not-an-image.jpg"
    src.write_bytes(b"definitely not jpeg")
    dst = tmp_path / "thumb.jpg"
    assert calibre_cli.make_kindle_thumbnail(src, dst) is False
    assert not dst.exists()

from __future__ import annotations

import logging
import re
import shutil
import struct
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from xml.etree import ElementTree as ET

log = logging.getLogger(__name__)

# Exact substring Calibre emits to stdout (exit code 0) when a book matches an
# existing record by title+authors. Source: calibre/gui2/add.py and
# calibre/db/cli/cmd_add.py — stable across recent releases.
DUPLICATE_MARKER = "The following books were not added as they already exist in the database"

_ADDED_RE = re.compile(r"Added book ids?:\s*([\d,\s]+)", re.IGNORECASE)

# Anna's Archive dumps name files as "<title> -- <author> -- <place, year> --
# <publisher> -- isbn13 <isbn> -- <hash> -- Anna's Archive" and Calibre imports
# that whole string as the title (author "Unknown", no ISBN identifier). These
# recover real query hints from that shape. The apostrophe in "Anna's" may be
# straight (') or curly (’).
_ANNAS_MARKER_RE = re.compile(r"Anna['’]s Archive\s*$", re.IGNORECASE)
_ANNAS_ISBN_LABEL_RE = re.compile(
    r"isbn(?:13|10)?\s*[:\-]?\s*([0-9][0-9Xx\-\s]{8,18}[0-9Xx])", re.IGNORECASE
)
_ISBN13_RE = re.compile(r"\b(97[89]\d{10})\b")


RefreshMode = Literal["fill_blanks", "overwrite"]
ConvertTarget = Literal["EPUB", "AZW3", "MOBI"]


@dataclass(frozen=True)
class AddResult:
    added: bool
    duplicate: bool
    book_id: int | None
    message: str


@dataclass(frozen=True)
class RefreshResult:
    book_id: int
    state: Literal["fetched", "no_match", "error"]
    message: str


@dataclass(frozen=True)
class ConvertResult:
    book_id: int
    state: Literal["done", "no_source", "error"]
    message: str


def _run(argv: list[str], *, input: str | None = None) -> subprocess.CompletedProcess:
    log.info("calibre: %s", " ".join(argv))
    return subprocess.run(argv, capture_output=True, text=True, input=input, check=False)


def add_book(library_path: Path, file_path: Path) -> AddResult:
    proc = _run(
        [
            "calibredb",
            "add",
            "--library-path",
            str(library_path),
            str(file_path),
        ]
    )

    out = proc.stdout or ""
    err = proc.stderr or ""
    combined = out + err

    if DUPLICATE_MARKER in combined:
        return AddResult(added=False, duplicate=True, book_id=None, message=combined.strip())

    match = _ADDED_RE.search(combined)
    if match:
        first_id = int(match.group(1).split(",")[0].strip())
        return AddResult(
            added=True,
            duplicate=False,
            book_id=first_id,
            message=f"Added book id {first_id}",
        )

    msg = combined.strip()
    if proc.returncode != 0:
        return AddResult(
            added=False,
            duplicate=False,
            book_id=None,
            message=msg or f"calibredb add exit {proc.returncode}",
        )

    return AddResult(
        added=False,
        duplicate=False,
        book_id=None,
        message=msg or "no book id returned",
    )


def add_format(library_path: Path, book_id: int, file_path: Path) -> bool:
    proc = _run(
        [
            "calibredb",
            "add_format",
            "--library-path",
            str(library_path),
            str(book_id),
            str(file_path),
        ]
    )
    return proc.returncode == 0


def show_metadata_opf(library_path: Path, book_id: int) -> str:
    proc = _run(
        [
            "calibredb",
            "show_metadata",
            "--library-path",
            str(library_path),
            "--as-opf",
            str(book_id),
        ]
    )
    out = proc.stdout or ""
    # calibredb can append warnings after the OPF (e.g. "No write access to
    # .../.config/calibre ...") which break XML parsing. Truncate at the root
    # close tag so downstream ET.fromstring stays robust.
    end = out.rfind("</package>")
    return out[: end + len("</package>")] if end != -1 else out


# OPF fields we care about for fill-blanks decisions. Mapped to calibredb
# set_metadata --field names.
_OPF_FIELDS = {
    "title": ".//{http://purl.org/dc/elements/1.1/}title",
    "authors": ".//{http://purl.org/dc/elements/1.1/}creator",
    "comments": ".//{http://purl.org/dc/elements/1.1/}description",
    "series": ".//{http://www.idpf.org/2007/opf}meta[@name='calibre:series']",
    "publisher": ".//{http://purl.org/dc/elements/1.1/}publisher",
    "tags": ".//{http://purl.org/dc/elements/1.1/}subject",
}


def _present_fields_from_opf(opf_xml: str) -> set[str]:
    present: set[str] = set()
    if not opf_xml.strip():
        return present
    try:
        root = ET.fromstring(opf_xml)
    except ET.ParseError:
        return present
    for field, xpath in _OPF_FIELDS.items():
        node = root.find(xpath)
        if node is None:
            continue
        if field == "series":
            if node.get("content"):
                present.add(field)
        elif (node.text or "").strip():
            present.add(field)
    return present


def _title_and_authors_from_opf(opf_xml: str) -> tuple[str | None, list[str]]:
    if not opf_xml.strip():
        return None, []
    try:
        root = ET.fromstring(opf_xml)
    except ET.ParseError:
        return None, []
    title_node = root.find(".//{http://purl.org/dc/elements/1.1/}title")
    title = (title_node.text or "").strip() if title_node is not None else None
    authors = [
        (n.text or "").strip()
        for n in root.findall(".//{http://purl.org/dc/elements/1.1/}creator")
        if (n.text or "").strip()
    ]
    return title, authors


def _extract_isbn(text: str) -> str | None:
    """Pull an ISBN-10/13 out of free text, preferring an explicit isbn label."""
    m = _ANNAS_ISBN_LABEL_RE.search(text)
    if m:
        digits = re.sub(r"[^0-9Xx]", "", m.group(1)).upper()
        if len(digits) in (10, 13):
            return digits
    m = _ISBN13_RE.search(text)
    return m.group(1) if m else None


def _recover_annas_archive_metadata(
    title: str | None,
) -> tuple[str | None, str | None, str | None]:
    """Recover (title, author, isbn) from an Anna's Archive dump filename used
    verbatim as a Calibre title. Returns (None, None, None) when the title is not
    in that shape, so callers can safely apply it to every book.
    """
    if not title or not _ANNAS_MARKER_RE.search(title):
        return None, None, None
    parts = [p.strip() for p in title.split(" -- ")]
    rec_title = re.sub(r"\s{2,}", " ", parts[0]).strip() or None
    rec_author = None
    if len(parts) > 1:
        cand = parts[1]
        # The author segment is a plain name — skip the isbn / hash / marker fields.
        if cand and not cand.lower().startswith("isbn") and not _ANNAS_MARKER_RE.search(cand):
            rec_author = cand
    return rec_title, rec_author, _extract_isbn(title)


_ISBN10_RE = re.compile(r"^\d{9}[\dXx]$")


def looks_like_isbn10(value: str) -> bool:
    """True if value is ISBN-10 shaped (9 digits + digit/X). Kindle ASINs start
    with a letter (B0…) so they never match — only print-book ASINs, which are
    typically the ISBN-10, do."""
    return bool(_ISBN10_RE.match((value or "").strip()))


def merge_identifiers(existing: dict[str, str], updates: dict[str, str | None]) -> str:
    """Build the calibredb ``identifiers`` field value, applying updates onto the
    existing set (a blank/None value removes that type). calibredb replaces the
    whole set, so the full merged list must be passed. Format
    ``isbn:XXXX,amazon:YYYY``; returns "" to clear all.
    """
    merged = dict(existing)
    for typ, val in updates.items():
        val = (val or "").strip()
        if val:
            merged[typ] = val
        else:
            merged.pop(typ, None)
    return ",".join(f"{k}:{v}" for k, v in merged.items())


def set_book_metadata(library_path: Path, book_id: int, fields: dict[str, str]) -> tuple[bool, str]:
    """Write arbitrary calibredb fields for one book. Returns (ok, message)."""
    if not fields:
        return True, "no changes"
    proc = _run(_set_metadata_argv(library_path, book_id, fields))
    combined = (proc.stdout or "") + (proc.stderr or "")
    # calibredb aborts the write but still exits 0 when it detects a concurrent
    # calibre process — surface that instead of falsely reporting success.
    if "Another calibre program" in combined:
        return False, "library is in use by another calibre process; try again"
    if proc.returncode != 0:
        return False, (proc.stderr or proc.stdout or "set_metadata failed").strip()
    return True, f"updated {len(fields)} fields"


def _set_metadata_argv(library_path: Path, book_id: int, fields: dict[str, str]) -> list[str]:
    argv = [
        "calibredb",
        "set_metadata",
        "--library-path",
        str(library_path),
        str(book_id),
    ]
    for name, value in fields.items():
        argv.extend(["--field", f"{name}:{value}"])
    return argv


def delete_book(library_path: Path, book_id: int) -> tuple[bool, str]:
    """Permanently remove a book (record + format files + cover) from the library.

    ``--permanent`` bypasses Calibre's Recycle Bin, which relies on a desktop
    trash service that isn't reliably present in a container — without it the
    behaviour is unpredictable. The safety nets are the pre-job metadata.db
    snapshot and the confirmation dialog, not an undo.

    Returns (ok, message). ``calibredb remove`` prints nothing and exits 0 even
    for ids that don't exist, so callers must confirm the record is actually
    gone rather than trusting the exit code alone.
    """
    proc = _run(
        [
            "calibredb",
            "remove",
            "--library-path",
            str(library_path),
            "--permanent",
            str(book_id),
        ]
    )
    combined = (proc.stdout or "") + (proc.stderr or "")
    # Same failure mode as set_book_metadata: calibredb aborts the write but
    # still exits 0 when it detects a concurrent calibre process.
    if "Another calibre program" in combined:
        return False, "library is in use by another calibre process; try again"
    if proc.returncode != 0:
        return False, (proc.stderr or proc.stdout or "calibredb remove failed").strip()
    return True, f"deleted book {book_id}"


def refresh_metadata(
    library_path: Path,
    book_id: int,
    *,
    mode: RefreshMode,
    api_key: str | None,
    country: str | None = None,
    fetch_covers: bool = True,
) -> RefreshResult:
    from app.services import book_metadata
    from app.services import db as _db

    existing_opf = show_metadata_opf(library_path, book_id)
    title, authors = _title_and_authors_from_opf(existing_opf)

    # Identifiers (ISBN) come from the reliable read-only SQLite layer, not the
    # OPF. A failed read (e.g. missing DB in tests) falls back to OPF hints.
    try:
        book = _db.get_book(library_path, book_id)
    except Exception:  # noqa: BLE001 - defensive; proceed with OPF-only hints
        book = None
    identifiers = dict(book.identifiers) if book is not None else {}

    # Books imported from Anna's Archive carry the whole dump filename as their
    # title (author "Unknown", no ISBN). Recover real hints so lookups can match.
    rec_title, rec_author, rec_isbn = _recover_annas_archive_metadata(
        title or (book.title if book else None)
    )
    if rec_title:
        title = rec_title
    if rec_author and (not authors or authors == ["Unknown"]):
        authors = [rec_author]
    if rec_isbn:
        identifiers.setdefault("isbn", rec_isbn)

    # Fall back to an ASIN only when it's actually an ISBN-10 (print-book ASINs);
    # Kindle B0… ASINs aren't looked up by Google Books / Open Library.
    isbn = identifiers.get("isbn")
    if not isbn:
        for key in ("amazon", "asin", "mobi-asin"):
            candidate = identifiers.get(key)
            if candidate and looks_like_isbn10(candidate):
                isbn = candidate
                break

    fetched = book_metadata.fetch(
        title=title,
        authors=authors,
        isbn=isbn,
        google_api_key=api_key,
        country=country,
    )
    if fetched is None:
        return RefreshResult(book_id=book_id, state="no_match", message="no metadata match")

    fetched_fields: dict[str, str] = {}
    if fetched.title:
        fetched_fields["title"] = fetched.title
    if fetched.authors:
        fetched_fields["authors"] = " & ".join(fetched.authors)
    if fetched.comments:
        fetched_fields["comments"] = fetched.comments
    if fetched.publisher:
        fetched_fields["publisher"] = fetched.publisher
    if fetched.tags:
        fetched_fields["tags"] = ", ".join(fetched.tags)

    if mode == "fill_blanks":
        present = _present_fields_from_opf(existing_opf)
        to_apply = {k: v for k, v in fetched_fields.items() if k not in present}
    else:
        to_apply = fetched_fields

    with tempfile.TemporaryDirectory() as tmp:
        cover_applied = False
        if fetch_covers and fetched.cover_url:
            # In fill_blanks only set a cover if the book has none; overwrite replaces.
            should_apply = mode == "overwrite" or _db.get_cover_path(library_path, book_id) is None
            if should_apply:
                cover_dest = Path(tmp) / f"{book_id}-cover.jpg"
                if book_metadata.download_cover(fetched.cover_url, cover_dest):
                    # calibredb has no set_cover command; a cover is applied via a
                    # set_metadata `cover` field pointing at the downloaded image.
                    to_apply["cover"] = str(cover_dest)
                    cover_applied = True

        if not to_apply:
            return RefreshResult(book_id=book_id, state="fetched", message="no new fields to apply")

        ok, message = set_book_metadata(library_path, book_id, to_apply)
        if not ok:
            return RefreshResult(book_id=book_id, state="error", message=message)

    field_count = len(to_apply) - (1 if cover_applied else 0)
    parts = []
    if field_count:
        parts.append(f"updated {field_count} fields")
    if cover_applied:
        parts.append("cover applied")
    return RefreshResult(
        book_id=book_id,
        state="fetched",
        message="; ".join(parts) or "nothing to do",
    )


def _sibling_cover(src: Path) -> Path | None:
    """Calibre stores each book in its own directory with a ``cover.jpg`` next
    to the format files. Return that path if it exists, else ``None`` — used
    to feed ``ebook-convert --cover=...`` so the converted output carries the
    cover into its metadata (and onto the Kindle library tile)."""
    candidate = src.parent / "cover.jpg"
    return candidate if candidate.is_file() else None


# EXTH record types we read for Kindle sidecar thumbnails. 113 is the
# book UUID, 501 is the CDE content type (typically "EBOK" for ebooks).
# The Kindle firmware combines them into the on-device thumbnail filename.
_EXTH_TYPE_UUID = 113
_EXTH_TYPE_CDETYPE = 501

# Kindle library-tile thumbnail dimensions. Matches Calibre Desktop's
# KINDLE driver default and keeps file size comfortably under the
# ~70KB working examples already on the device.
KINDLE_THUMB_SIZE = (330, 470)


# PalmDB type+creator, sitting at a fixed offset in every MOBI-family file.
# Doubles as the container signature for .mobi/.azw3 uploads.
_MOBI_MAGIC = b"BOOKMOBI"
_MOBI_MAGIC_OFFSET = 60

# Container signature per accepted extension: (offset, magic, rejection reason).
# A format missing from this table gets the empty-file check only — we don't
# claim to know every container Calibre can read.
_CONTAINER_MAGIC: dict[str, tuple[int, bytes, str]] = {
    ".epub": (0, b"PK\x03\x04", "not an EPUB (missing zip header)"),
    ".kepub": (0, b"PK\x03\x04", "not a KEPUB (missing zip header)"),
    ".cbz": (0, b"PK\x03\x04", "not a CBZ (missing zip header)"),
    ".mobi": (_MOBI_MAGIC_OFFSET, _MOBI_MAGIC, "not a MOBI (missing BOOKMOBI header)"),
    ".azw3": (_MOBI_MAGIC_OFFSET, _MOBI_MAGIC, "not an AZW3 (missing BOOKMOBI header)"),
    ".cbr": (0, b"Rar!\x1a\x07", "not a CBR (missing rar header)"),
    ".lit": (0, b"ITOLITLS", "not a LIT (missing ITOLITLS header)"),
}

_SNIFF_BYTES = 1024


def sniff_ebook(path: Path) -> str | None:
    """Return a human-readable rejection reason, or ``None`` if the file looks
    like a valid container for its extension.

    A cheap structural check, not a full validation: it reads the first KB and
    compares against the signature implied by the extension. That is enough to
    catch the two failure modes that actually reach us — a 0-byte upload, and a
    file whose contents don't match its name (an HTML error page saved as
    ``.epub``). Both import cleanly via ``calibredb add``, which takes its
    metadata from the filename, and only blow up much later inside
    ``ebook-convert`` as an unreadable ``BadZipfile`` traceback.
    """
    try:
        size = path.stat().st_size
    except OSError as exc:
        return f"unreadable ({exc.strerror or exc})"
    if size == 0:
        return "empty file (0 bytes)"

    suffix = path.suffix.lower()
    if suffix not in _CONTAINER_MAGIC and suffix not in (".pdf", ".fb2"):
        return None

    try:
        with open(path, "rb") as fh:
            head = fh.read(_SNIFF_BYTES)
    except OSError as exc:
        return f"unreadable ({exc.strerror or exc})"

    if suffix == ".pdf":
        # Some PDFs carry junk ahead of %PDF-; Calibre tolerates that, so do we.
        return None if b"%PDF" in head else "not a PDF (missing %PDF header)"
    if suffix == ".fb2":
        # FB2 is bare XML, not a container. Strip any BOM, leading whitespace and
        # the NUL padding of UTF-16, then expect a tag to open.
        stripped = head.lstrip(b"\xef\xbb\xbf\xff\xfe\x00 \t\r\n")
        return None if stripped.startswith(b"<") else "not an FB2 (does not open with XML)"

    offset, magic, reason = _CONTAINER_MAGIC[suffix]
    return None if head[offset : offset + len(magic)] == magic else reason


def read_mobi_identity(path: Path) -> tuple[str | None, str | None]:
    """Read the UUID (EXTH 113) and CDE content type (EXTH 501) from a
    MOBI or AZW3 file. Returns ``(None, None)`` for non-MOBI files or any
    parse error — callers should treat that as "no sidecar possible" and
    skip thumbnail upload rather than fail the send.

    AZW3 is a MOBI variant (KF8) and uses the same PalmDB/EXTH layout, so
    one parser handles both.
    """
    try:
        with open(path, "rb") as fh:
            data = fh.read()
    except OSError:
        return None, None
    end = _MOBI_MAGIC_OFFSET + len(_MOBI_MAGIC)
    if len(data) < 82 or data[_MOBI_MAGIC_OFFSET:end] != _MOBI_MAGIC:
        return None, None
    rec0 = struct.unpack(">I", data[78:82])[0]
    # Record 0 starts with a 16-byte PalmDOC text header, then the MOBI
    # header beginning with the ``MOBI`` signature.
    mobi_off = rec0 + 16
    if data[mobi_off : mobi_off + 4] != b"MOBI":
        return None, None
    mobi_header_len = struct.unpack(">I", data[mobi_off + 4 : mobi_off + 8])[0]
    exth_flag = struct.unpack(">I", data[mobi_off + 0x70 : mobi_off + 0x74])[0]
    if not (exth_flag & 0x40):
        return None, None
    exth_off = mobi_off + mobi_header_len
    if data[exth_off : exth_off + 4] != b"EXTH":
        return None, None
    count = struct.unpack(">I", data[exth_off + 8 : exth_off + 12])[0]
    p = exth_off + 12
    uuid = cdetype = None
    for _ in range(count):
        if p + 8 > len(data):
            break
        rtype, rlen = struct.unpack(">II", data[p : p + 8])
        if rlen < 8 or p + rlen > len(data):
            break
        body = data[p + 8 : p + rlen]
        if rtype == _EXTH_TYPE_UUID:
            uuid = body.decode(errors="replace").strip("\x00").strip() or None
        elif rtype == _EXTH_TYPE_CDETYPE:
            cdetype = body.decode(errors="replace").strip("\x00").strip() or None
        p += rlen
    return uuid, cdetype


def kindle_thumbnail_name(uuid: str, cdetype: str) -> str:
    """The sidecar filename the Kindle firmware looks for in
    ``system/thumbnails/`` to render a book's library tile cover."""
    return f"thumbnail_{uuid}_{cdetype}_portrait.jpg"


def make_kindle_thumbnail(
    cover_src: Path, dest_path: Path, *, size: tuple[int, int] = KINDLE_THUMB_SIZE
) -> bool:
    """Resize ``cover_src`` to ``size`` and write a JPEG to ``dest_path``.

    Returns ``True`` on success. Failures (missing source, bad image data,
    encode error) are logged at warning level and return ``False`` — the
    caller's job is too important to fail just because a tile cover can't
    be generated.
    """
    try:
        from PIL import Image, UnidentifiedImageError
    except ImportError:
        log.warning("Pillow not installed; cannot generate Kindle sidecar thumbnail")
        return False
    try:
        with Image.open(cover_src) as im:
            im.load()
            im = im.convert("RGB")
            im = im.resize(size, Image.LANCZOS)
            im.save(dest_path, "JPEG", quality=85)
    except (OSError, UnidentifiedImageError, ValueError) as exc:
        log.warning("thumbnail generation failed for %s: %s", cover_src, exc)
        return False
    return True


def convert_to_temp_file(src: Path, target_fmt: str) -> Path | None:
    """Convert ``src`` to ``target_fmt`` in a fresh temp directory and return
    the converted file's path. Caller owns cleanup of the returned path's
    parent directory (use ``shutil.rmtree(result.parent, ignore_errors=True)``).
    Returns ``None`` if ebook-convert fails or produces an empty file.

    Used by handle_send to convert EPUB → AZW3 on the fly when the Kindle
    library indexer would otherwise skip the EPUB (see [[kindle-mtp-only-firmware]]).
    """
    reason = sniff_ebook(src)
    if reason is not None:
        log.warning("refusing to convert %s -> %s: %s", src, target_fmt, reason)
        return None

    tmpdir = Path(tempfile.mkdtemp(prefix="cwc-conv-"))
    dst = tmpdir / f"{src.stem}.{target_fmt.lower()}"
    argv = ["ebook-convert", str(src), str(dst)]
    cover = _sibling_cover(src)
    if cover is not None:
        argv.append(f"--cover={cover}")
    proc = _run(argv)
    if proc.returncode != 0 or not dst.exists() or dst.stat().st_size == 0:
        log.warning(
            "ebook-convert %s -> %s failed (rc=%s): %s",
            src,
            target_fmt,
            proc.returncode,
            (proc.stderr or proc.stdout or "")[:200],
        )
        # No partial output worth keeping; clean up immediately.
        shutil.rmtree(tmpdir, ignore_errors=True)
        return None
    return dst


def _pick_source_format(formats: list[str], target: ConvertTarget) -> str | None:
    preferred_order = ["EPUB", "AZW3", "MOBI", "PDF"]
    for fmt in preferred_order:
        if fmt != target and fmt in formats:
            return fmt
    return None


def convert_book(
    library_path: Path,
    book_id: int,
    target: ConvertTarget,
    *,
    available_formats: list[str],
    source_path_resolver,
) -> ConvertResult:
    source_fmt = _pick_source_format([f.upper() for f in available_formats], target)
    if source_fmt is None:
        return ConvertResult(
            book_id=book_id,
            state="no_source",
            message="no convertible source format",
        )

    src = source_path_resolver(book_id, source_fmt)
    if src is None or not Path(src).exists():
        return ConvertResult(
            book_id=book_id,
            state="error",
            message=f"source {source_fmt} file missing on disk",
        )

    # Bail before spawning ebook-convert: a truncated or empty source only
    # yields an opaque BadZipfile traceback, which tells the user nothing.
    reason = sniff_ebook(Path(src))
    if reason is not None:
        return ConvertResult(
            book_id=book_id,
            state="error",
            message=f"source {source_fmt} unusable: {reason}",
        )

    with tempfile.TemporaryDirectory() as tmp:
        dst = Path(tmp) / f"{book_id}.{target.lower()}"
        argv = ["ebook-convert", str(src), str(dst)]
        cover = _sibling_cover(Path(src))
        if cover is not None:
            argv.append(f"--cover={cover}")
        proc = _run(argv)
        # An empty output is a failure even at exit 0 — never let a truncated
        # conversion reach add_format and become the next broken source file.
        if proc.returncode != 0 or not dst.exists() or dst.stat().st_size == 0:
            return ConvertResult(
                book_id=book_id,
                state="error",
                message=(proc.stderr or proc.stdout or "ebook-convert failed").strip(),
            )

        if not add_format(library_path, book_id, dst):
            return ConvertResult(book_id=book_id, state="error", message="add_format failed")

    return ConvertResult(
        book_id=book_id,
        state="done",
        message=f"converted {source_fmt} → {target}",
    )

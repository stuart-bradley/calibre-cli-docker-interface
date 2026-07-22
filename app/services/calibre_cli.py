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
    return proc.stdout or ""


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


def _identifier_args(identifiers: dict[str, str]) -> list[str]:
    """Map Calibre identifier types to fetch-ebook-metadata query flags.

    ISBN goes through the dedicated ``--isbn`` flag; ASIN variants (Kindle books
    store ``mobi-asin``) become ``--identifier amazon:<asin>`` so the Amazon.com
    plugin can do an exact lookup; anything else is passed through verbatim.
    """
    args: list[str] = []
    for typ, val in identifiers.items():
        val = (val or "").strip()
        if not val:
            continue
        t = typ.lower()
        if t == "isbn":
            args.extend(["--isbn", val])
        elif t in ("mobi-asin", "asin", "amazon"):
            args.extend(["--identifier", f"amazon:{val}"])
        else:
            args.extend(["--identifier", f"{t}:{val}"])
    return args


def _fetch_metadata_opf(
    sources: list[str],
    *,
    title: str | None,
    authors: list[str],
    identifiers: dict[str, str],
    cover_dest: Path | None = None,
) -> tuple[str | None, str]:
    args = ["fetch-ebook-metadata", "--opf"]
    if cover_dest is not None:
        args.append(f"--cover={cover_dest}")
    for src in sources:
        args.extend(["--allowed-plugin", src])

    # fetch-ebook-metadata needs query hints. Identifiers (ISBN/ASIN) give the
    # strongest, most reliable match; title + authors are the fallback.
    if title:
        args.extend(["--title", title])
    if authors:
        args.extend(["--authors", " & ".join(authors)])
    args.extend(_identifier_args(identifiers))

    proc = _run(args)
    if proc.returncode != 0 or not (proc.stdout or "").strip():
        return None, (proc.stderr or proc.stdout or "no metadata returned").strip()
    return proc.stdout, "fetched"


def set_cover(library_path: Path, book_id: int, cover_path: Path) -> bool:
    proc = _run(
        [
            "calibredb",
            "set_cover",
            "--library-path",
            str(library_path),
            str(book_id),
            str(cover_path),
        ]
    )
    return proc.returncode == 0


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


def refresh_metadata(
    library_path: Path,
    book_id: int,
    *,
    mode: RefreshMode,
    sources: list[str],
    fetch_covers: bool = True,
) -> RefreshResult:
    existing_opf = show_metadata_opf(library_path, book_id)
    title, authors = _title_and_authors_from_opf(existing_opf)

    # Identifiers (ASIN/ISBN) come from the reliable read-only SQLite layer, not
    # the OPF. A failed read (e.g. missing DB in tests) falls back to OPF hints.
    identifiers: dict[str, str] = {}
    try:
        from app.services import db as _db

        book = _db.get_book(library_path, book_id)
    except Exception:  # noqa: BLE001 - defensive; proceed with OPF-only hints
        book = None
    if book is not None:
        identifiers = dict(book.identifiers)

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

    with tempfile.TemporaryDirectory() as tmp:
        cover_dest = Path(tmp) / f"{book_id}-cover.jpg" if fetch_covers else None
        fetched_opf, fetch_message = _fetch_metadata_opf(
            sources,
            title=title,
            authors=authors,
            identifiers=identifiers,
            cover_dest=cover_dest,
        )
        if fetched_opf is None:
            lower = fetch_message.lower()
            no_match = "no results" in lower or "no metadata" in lower
            state = "no_match" if no_match else "error"
            return RefreshResult(book_id=book_id, state=state, message=fetch_message)

        fetched_title, fetched_authors = _title_and_authors_from_opf(fetched_opf)
        fetched_fields: dict[str, str] = {}
        if fetched_title:
            fetched_fields["title"] = fetched_title
        if fetched_authors:
            fetched_fields["authors"] = " & ".join(fetched_authors)

        try:
            root = ET.fromstring(fetched_opf)
            desc = root.find(".//{http://purl.org/dc/elements/1.1/}description")
            if desc is not None and (desc.text or "").strip():
                fetched_fields["comments"] = (desc.text or "").strip()
            publisher = root.find(".//{http://purl.org/dc/elements/1.1/}publisher")
            if publisher is not None and (publisher.text or "").strip():
                fetched_fields["publisher"] = (publisher.text or "").strip()
            series = root.find(".//{http://www.idpf.org/2007/opf}meta[@name='calibre:series']")
            if series is not None and series.get("content"):
                fetched_fields["series"] = series.get("content", "")
            subjects = [
                (s.text or "").strip()
                for s in root.findall(".//{http://purl.org/dc/elements/1.1/}subject")
                if (s.text or "").strip()
            ]
            if subjects:
                fetched_fields["tags"] = ", ".join(subjects)
        except ET.ParseError:
            pass

        if mode == "fill_blanks":
            present = _present_fields_from_opf(existing_opf)
            to_apply = {k: v for k, v in fetched_fields.items() if k not in present}
        else:
            to_apply = fetched_fields

        cover_applied = False
        if fetch_covers and cover_dest is not None and cover_dest.exists():
            # In fill_blanks: only set cover if the book has none.
            # In overwrite: always replace.
            from app.services import db as _db

            should_apply = mode == "overwrite" or _db.get_cover_path(library_path, book_id) is None
            if should_apply:
                cover_applied = set_cover(library_path, book_id, cover_dest)

        if not to_apply and not cover_applied:
            return RefreshResult(
                book_id=book_id,
                state="fetched",
                message="no new fields to apply",
            )

        if to_apply:
            argv = _set_metadata_argv(library_path, book_id, to_apply)
            proc = _run(argv)
            if proc.returncode != 0:
                msg = (proc.stderr or proc.stdout).strip()
                return RefreshResult(book_id=book_id, state="error", message=msg)

        parts = []
        if to_apply:
            parts.append(f"updated {len(to_apply)} fields")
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
    if len(data) < 82 or data[60:68] != b"BOOKMOBI":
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

    with tempfile.TemporaryDirectory() as tmp:
        dst = Path(tmp) / f"{book_id}.{target.lower()}"
        argv = ["ebook-convert", str(src), str(dst)]
        cover = _sibling_cover(Path(src))
        if cover is not None:
            argv.append(f"--cover={cover}")
        proc = _run(argv)
        if proc.returncode != 0 or not dst.exists():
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

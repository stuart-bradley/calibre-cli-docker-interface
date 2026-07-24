from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

from app.services import calibre_cli

# Uploads are now content-checked, so payloads must open with the container
# signature their extension implies (see calibre_cli.sniff_ebook).
ZIP = b"PK\x03\x04"


async def _wait_for_job(client, kind: str, timeout: float = 2.0) -> dict:
    worker = client.app.state.worker
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        for job in worker.list_jobs(100):
            if job.kind == kind and job.state in ("done", "failed"):
                return job
        await asyncio.sleep(0.02)
    raise AssertionError(f"no {kind} job completed within {timeout}s")


def test_upload_creates_a_single_job(client, monkeypatch):
    def fake_run(argv, *, input=None):
        return subprocess.CompletedProcess(argv, 0, "Added book ids: 42\n", "")

    monkeypatch.setattr(calibre_cli, "_run", fake_run)

    resp = client.post(
        "/upload",
        files=[
            ("files", ("a.epub", ZIP + b"epub-bytes-a", "application/epub+zip")),
            ("files", ("b.epub", ZIP + b"epub-bytes-b", "application/epub+zip")),
            ("files", ("c.epub", ZIP + b"epub-bytes-c", "application/epub+zip")),
        ],
    )

    assert resp.status_code == 200  # followed redirect to /jobs
    jobs = client.app.state.worker.list_jobs(100)
    upload_jobs = [j for j in jobs if j.kind == "upload"]
    assert len(upload_jobs) == 1
    assert len(upload_jobs[0].params["files"]) == 3


def test_upload_reports_duplicates_in_summary(client, monkeypatch):
    """Duplicates are signalled via stdout at exit 0 — must NOT branch on exit code."""

    call_count = {"n": 0}

    def fake_run(argv, *, input=None):
        call_count["n"] += 1
        if call_count["n"] == 1:
            return subprocess.CompletedProcess(argv, 0, "Added book ids: 42\n", "")
        return subprocess.CompletedProcess(
            argv,
            0,
            f"{calibre_cli.DUPLICATE_MARKER}\n/tmp/dup.epub\n",
            "",
        )

    monkeypatch.setattr(calibre_cli, "_run", fake_run)

    client.post(
        "/upload",
        files=[
            ("files", ("a.epub", ZIP + b"a", "application/epub+zip")),
            ("files", ("dup.epub", ZIP + b"dup", "application/epub+zip")),
        ],
    )

    # Poll the worker until the upload job finishes.
    import time

    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        jobs = [j for j in client.app.state.worker.list_jobs(100) if j.kind == "upload"]
        if jobs and jobs[0].state in ("done", "failed"):
            job = jobs[0]
            assert job.state == "done"
            assert "duplicates 1" in (job.summary or "")
            return
        time.sleep(0.02)
    raise AssertionError("upload job did not complete in time")


def _upload_job(client):
    jobs = [j for j in client.app.state.worker.list_jobs(100) if j.kind == "upload"]
    assert len(jobs) == 1
    return jobs[0]


def test_upload_rejects_empty_file(client, monkeypatch):
    """The bug this guard exists for: a 0-byte EPUB is added by calibredb (which
    takes metadata from the filename) and then fails every later conversion with
    an unreadable BadZipfile traceback."""

    def fake_run(argv, *, input=None):
        return subprocess.CompletedProcess(argv, 0, "Added book ids: 42\n", "")

    monkeypatch.setattr(calibre_cli, "_run", fake_run)

    resp = client.post(
        "/upload",
        files=[
            ("files", ("good.epub", ZIP + b"real", "application/epub+zip")),
            ("files", ("empty.epub", b"", "application/epub+zip")),
        ],
    )

    assert resp.status_code == 200
    job = _upload_job(client)
    assert [Path(p).name for p in job.params["files"]] == ["good.epub"]
    assert any("empty.epub" in s and "0 bytes" in s for s in job.params["skipped"])


def test_upload_rejects_content_not_matching_extension(client, monkeypatch):
    def fake_run(argv, *, input=None):
        return subprocess.CompletedProcess(argv, 0, "Added book ids: 42\n", "")

    monkeypatch.setattr(calibre_cli, "_run", fake_run)

    resp = client.post(
        "/upload",
        files=[("files", ("page.epub", b"<html>404 Not Found</html>", "application/epub+zip"))],
    )

    # Nothing acceptable left → no job is enqueued at all.
    assert resp.status_code == 200
    assert [j for j in client.app.state.worker.list_jobs(100) if j.kind == "upload"] == []


def test_upload_rejection_does_not_leave_the_file_on_disk(client, monkeypatch):
    def fake_run(argv, *, input=None):
        return subprocess.CompletedProcess(argv, 0, "Added book ids: 42\n", "")

    monkeypatch.setattr(calibre_cli, "_run", fake_run)

    client.post(
        "/upload",
        files=[
            ("files", ("good.epub", ZIP + b"real", "application/epub+zip")),
            ("files", ("empty.epub", b"", "application/epub+zip")),
        ],
    )

    spool = Path(_upload_job(client).params["spool_dir"])
    assert not (spool / "empty.epub").exists()

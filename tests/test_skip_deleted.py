"""Batches skip videos deleted from the archive unless include_deleted is set."""

from __future__ import annotations

import time
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio

from app.database import ArchiveDB
from app.jobs import BatchStore, JobStore
from app.main import app

KEPT, GONE, NEW = "aaaaaaaaaaa", "bbbbbbbbbbb", "ccccccccccc"


def url(vid: str) -> str:
    return f"https://www.youtube.com/watch?v={vid}"


async def archive(db: ArchiveDB, vid: str) -> int:
    return await db.save_transcript(
        video_id=vid, title=f"Video {vid}", duration=60.0, youtube_url=url(vid),
        full_text="hello", segments_json="[]", created_at=time.time(),
    )


@pytest_asyncio.fixture
async def ctx():
    """A test client over an in-memory archive holding KEPT, with GONE archived then deleted."""
    from httpx import ASGITransport, AsyncClient

    import app.main as main_mod

    db = ArchiveDB(":memory:")
    await db.init()
    await archive(db, KEPT)
    await db.delete_transcripts([await archive(db, GONE)])

    saved = (main_mod.archive_db, main_mod.store, main_mod.batch_store, main_mod.runner)
    main_mod.archive_db, main_mod.store, main_mod.batch_store = db, JobStore(), BatchStore()
    main_mod.runner = MagicMock()
    main_mod.runner.submit = AsyncMock()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client, db, main_mod.runner
    await db.close()
    main_mod.archive_db, main_mod.store, main_mod.batch_store, main_mod.runner = saved


def submitted(runner) -> list[str]:
    return [call.args[0].video_id for call in runner.submit.await_args_list]


@pytest.mark.asyncio
async def test_deleted_videos_are_skipped_by_default(ctx):
    client, _, runner = ctx
    resp = await client.post("/api/batches", json={"urls": [url(KEPT), url(GONE), url(NEW)]})
    assert resp.status_code == 202
    data = resp.json()
    assert (data["skipped"], data["skipped_deleted"], len(data["job_ids"])) == (1, 1, 1)
    assert submitted(runner) == [NEW]

    status = (await client.get(f"/api/batches/{data['batch_id']}")).json()
    assert (status["skipped"], status["skipped_deleted"]) == (1, 1)


@pytest.mark.asyncio
async def test_include_deleted_reimports_them(ctx):
    client, _, runner = ctx
    resp = await client.post("/api/batches", json={"urls": [url(GONE), url(NEW)], "include_deleted": True})
    data = resp.json()
    assert (data["skipped"], data["skipped_deleted"]) == (0, 0)
    assert submitted(runner) == [GONE, NEW]


@pytest.mark.asyncio
async def test_reimported_video_counts_as_archived_not_deleted(ctx):
    client, db, runner = ctx
    await archive(db, GONE)  # deleted once, since re-imported: in both tables
    data = (await client.post("/api/batches", json={"urls": [url(GONE)]})).json()
    assert (data["skipped"], data["skipped_deleted"], data["job_ids"]) == (1, 0, [])
    runner.submit.assert_not_awaited()


@pytest.mark.asyncio
async def test_archive_check_reports_deleted(ctx):
    client, _, _ = ctx
    resp = await client.post("/api/archive/check", json={"video_ids": [KEPT, GONE, NEW]})
    assert resp.json() == {"archived": [KEPT], "deleted": [GONE]}
    assert (await client.post("/api/archive/check", json={"video_ids": []})).json() == {"archived": [], "deleted": []}

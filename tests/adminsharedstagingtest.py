"""Admin staging shared between workers, and the outcome left after the redirect."""

from __future__ import annotations

import asyncio
import html as html_mod
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from examples.admin_vouchers_import import (
    build_voucher_import_app,
    init_and_seed_vouchers_db,
)
from hinoki import Hinoki
from hinoki.admin.outcomes import ActionOutcome, OutcomeStore, RowIssue
from hinoki.admin.staging import SharedActionStageStore
from hinoki.http import UploadedFile
from hinoki.testing import ASGIClient
from tests.adminpagestest import SECRET
from tests.adminpreviewconfirmtest import (
    _fetch_counts,
    csrf_session,
    hidden_fields,
    post_form,
    post_multipart,
)

RUN = "/admin/vouchers-import/run"
BACK = "/admin/vouchers?status=active&page=2"
CSV = (
    b"code,discount_cents,note\n"
    b"VCH-SH-01,800,First\n"
    b"VCH-SH-01,800,Same code twice\n"
    b"VCH-ACT-001,500,Already in the database\n"
    b"VCH-BAD-01,-5,Negative\n"
    b",500,No code\n"
    b"VCH-SH-02,1500,\n"
)


@pytest.fixture
async def vouchers_db(tmp_path: Path) -> str:
    url = f"sqlite://{tmp_path / 'shared.sqlite3'}"
    await init_and_seed_vouchers_db(url)
    return url


def two_workers(db: str, stage: Path) -> tuple[Hinoki, Hinoki]:
    return (
        build_voucher_import_app(db, secret=SECRET, stage_dir=str(stage)),
        build_voucher_import_app(db, secret=SECRET, stage_dir=str(stage)),
    )


async def preview(
    client: ASGIClient, headers: dict[str, str], csrf: str
) -> dict[str, str]:
    shown = await post_multipart(
        client,
        RUN,
        {
            "csrf": csrf,
            "_form": "Preview import",
            "campaign": "Shared Batch",
            "note": "Fallback",
            "return_to": BACK,
        },
        [("file", "v.csv", CSV)],
        headers,
    )
    assert shown.status == 200, shown.raw
    return hidden_fields(shown.raw.decode(), RUN)


def confirm_pairs(csrf: str, fields: dict[str, str]) -> list[tuple[str, str]]:
    return [
        ("csrf", csrf),
        ("_stage", fields["_stage"]),
        ("_confirmed", fields["_confirmed"]),
        ("return_to", fields["return_to"]),
    ]


async def test_preview_on_one_worker_confirm_on_another(
    vouchers_db: str, tmp_path: Path
) -> None:
    stage = tmp_path / "stage"
    first, second = two_workers(vouchers_db, stage)
    async with ASGIClient(first) as one, ASGIClient(second) as two:
        csrf, headers = await csrf_session(one, "/admin/vouchers-import")
        fields = await preview(one, headers, csrf)
        assert await _fetch_counts(vouchers_db) == (12, 0)

        done = await post_form(two, RUN, confirm_pairs(csrf, fields), headers)
        assert done.status == 303, done.raw
        location = dict(done.headers)["location"]
        assert location.startswith("/admin/vouchers?")
        assert "status=active" in location and "page=2" in location
        assert "done=outcome" in location

        # The result survives the redirect and is shown by a third request.
        landing = await one.get(
            location.split("?")[0], query=location.split("?")[1], headers=headers
        )
        page = html_mod.unescape(landing.raw.decode())
        assert "Imported 2 vouchers for Shared Batch." in page
        assert "Imported: <strong>2</strong>" in page
        assert "Duplicates: <strong>2</strong>" in page
        assert "VCH-BAD-01: Discount must be positive" in page
        assert "(empty): Missing voucher code" in page

        stranger = {**headers, "x-user": "mallory"}
        other = await one.get(
            location.split("?")[0], query=location.split("?")[1], headers=stranger
        )
        assert "Imported 2 vouchers" not in other.raw.decode()

    assert await _fetch_counts(vouchers_db) == (14, 1)
    assert list(stage.glob("stage-*")) == []
    assert list(stage.glob("claimed-*")) == []


async def test_cancel_on_another_worker_discards_the_stage(
    vouchers_db: str, tmp_path: Path
) -> None:
    stage = tmp_path / "stage"
    first, second = two_workers(vouchers_db, stage)
    async with ASGIClient(first) as one, ASGIClient(second) as two:
        csrf, headers = await csrf_session(one, "/admin/vouchers-import")
        fields = await preview(one, headers, csrf)
        assert len(list(stage.glob("stage-*"))) == 1
        pairs = [*confirm_pairs(csrf, fields), ("_cancel", "1")]
        cancelled = await post_form(two, RUN, pairs, headers)
        assert cancelled.status == 303
        assert dict(cancelled.headers)["location"] == BACK
        again = await post_form(one, RUN, confirm_pairs(csrf, fields), headers)
        assert again.status == 409

    assert list(stage.glob("stage-*")) == []
    assert await _fetch_counts(vouchers_db) == (12, 0)


async def test_double_submit_across_workers_runs_once(
    vouchers_db: str, tmp_path: Path
) -> None:
    stage = tmp_path / "stage"
    first, second = two_workers(vouchers_db, stage)
    async with ASGIClient(first) as one, ASGIClient(second) as two:
        csrf, headers = await csrf_session(one, "/admin/vouchers-import")
        fields = await preview(one, headers, csrf)
        pairs = confirm_pairs(csrf, fields)
        answers = await asyncio.gather(
            post_form(one, RUN, pairs, headers), post_form(two, RUN, pairs, headers)
        )

    assert sorted(a.status for a in answers) == [303, 409]
    assert await _fetch_counts(vouchers_db) == (14, 1)


async def test_another_account_cannot_claim_the_stage(
    vouchers_db: str, tmp_path: Path
) -> None:
    stage = tmp_path / "stage"
    first, second = two_workers(vouchers_db, stage)
    async with ASGIClient(first) as one, ASGIClient(second) as two:
        csrf, headers = await csrf_session(one, "/admin/vouchers-import")
        fields = await preview(one, headers, csrf)
        pairs = confirm_pairs(csrf, fields)

        mallory = await post_form(two, RUN, pairs, {**headers, "x-user": "mallory"})
        assert mallory.status in {403, 409}
        assert len(list(stage.glob("stage-*"))) == 1

        no_permission = {**headers, "x-perms": "vouchers:view"}
        denied = await post_form(two, RUN, pairs, no_permission)
        assert denied.status in {403, 404}
        assert len(list(stage.glob("stage-*"))) == 1

        done = await post_form(two, RUN, pairs, headers)
        assert done.status == 303
    assert await _fetch_counts(vouchers_db) == (14, 1)


def upload(content: bytes) -> dict[str, UploadedFile | None]:
    return {"file": UploadedFile("file", "a.csv", "text/csv", content)}


def claim_args(stage_id: str, **changes: str) -> dict[str, Any]:
    return {
        "stage_id": stage_id,
        "subject": "alice",
        "action_key": "run",
        "concrete_path": "/admin/run",
        **changes,
    }


def test_files_and_form_text_round_trip_and_cleanup(tmp_path: Path) -> None:
    store = SharedActionStageStore(tmp_path / "s")
    entry = store.stage(
        "alice",
        "run",
        "/admin/run",
        None,
        upload(b"a,b\n1,2\n"),
        form_text={"n": ["3"]},
    )
    assert store.pending_count == 1 and store.pending_bytes == 8
    other = SharedActionStageStore(tmp_path / "s")
    claimed = other.consume(**claim_args(entry.stage_id))
    assert claimed is not None
    assert claimed.form_text == {"n": ["3"]}
    restored = claimed.restore_files()["file"]
    assert restored is not None and restored.content == b"a,b\n1,2\n"
    assert other.consume(**claim_args(entry.stage_id)) is None
    claimed.cleanup()
    assert list((tmp_path / "s").iterdir()) == []


def test_bindings_and_hostile_ids_never_claim(tmp_path: Path) -> None:
    store = SharedActionStageStore(tmp_path / "s")
    entry = store.stage("alice", "run", "/admin/run", None, {})
    for changes in (
        {"subject": "bob"},
        {"action_key": "other"},
        {"concrete_path": "/admin/other"},
    ):
        assert store.consume(**claim_args(entry.stage_id, **changes)) is None
    for hostile in ("../s", "", "a/b", "x" * 200, "stage-" + entry.stage_id):
        assert store.consume(**claim_args(hostile)) is None
        assert store.discard(hostile) is False
    assert store.discard(entry.stage_id, subject="bob") is False
    assert store.consume(**claim_args(entry.stage_id)) is not None


def test_expiry_and_sweep_remove_files(tmp_path: Path) -> None:
    store = SharedActionStageStore(tmp_path / "s")
    now = time.time()
    entry = store.stage(
        "alice", "run", "/admin/run", None, upload(b"x"), ttl=10, now=now
    )
    assert store.consume(**claim_args(entry.stage_id), now=now + 11) is None
    assert store.sweep(now + 11) == 1
    assert list((tmp_path / "s").iterdir()) == []


def test_limits_evict_the_oldest(tmp_path: Path) -> None:
    store = SharedActionStageStore(tmp_path / "s", max_entries=2, max_total_bytes=10)
    now = time.time()
    ids = [
        store.stage(
            "alice", "run", "/admin/run", None, upload(b"abcd"), now=now + step
        ).stage_id
        for step in range(3)
    ]
    assert store.pending_count == 2
    assert store.consume(**claim_args(ids[0])) is None
    assert store.consume(**claim_args(ids[2])) is not None
    with pytest.raises(Exception, match="Too many pending uploads"):
        store.stage("alice", "run", "/admin/run", None, upload(b"x" * 11))


CLAIM_SCRIPT = """
import sys
from hinoki.admin.staging import SharedActionStageStore

root, stage_id = sys.argv[1:3]
claimed = SharedActionStageStore(root).consume(
    stage_id=stage_id,
    subject="alice",
    action_key="run",
    concrete_path="/admin/run",
)
print(claimed is not None)
"""


def test_separate_processes_claim_a_stage_once(tmp_path: Path) -> None:
    root = str(tmp_path / "s")
    store = SharedActionStageStore(root)
    for _ in range(5):
        entry = store.stage("alice", "run", "/admin/run", None, upload(b"data"))
        procs = [
            subprocess.Popen(
                [sys.executable, "-c", CLAIM_SCRIPT, root, entry.stage_id],
                stdout=subprocess.PIPE,
                text=True,
            )
            for _ in range(4)
        ]
        wins = [proc.communicate(timeout=60)[0].strip() for proc in procs]
        assert wins.count("True") == 1


def test_outcome_store_is_bound_to_the_account_and_expires(tmp_path: Path) -> None:
    now = time.time()
    outcome = ActionOutcome("Done.", {"Imported": 2}, (RowIssue(3, "bad"),))
    for directory in (None, tmp_path / "o"):
        store = OutcomeStore(directory, ttl=10)
        key = store.put("alice", outcome, now)
        assert store.get(key, "alice", now + 1) == outcome
        assert store.get(key, "bob", now + 1) is None
        assert store.get(key, "alice", now + 11) is None
        assert store.get("../x", "alice", now) is None


def test_outcome_is_bounded_and_validated() -> None:
    many = tuple(RowIssue(n, "bad") for n in range(500))
    kept = ActionOutcome("Done.", {}, many)
    assert len(kept.issues) == 200 and kept.omitted == 300
    with pytest.raises(ValueError, match="summary"):
        ActionOutcome("")
    with pytest.raises(ValueError, match="negative"):
        ActionOutcome("x", {"a": -1})
    store = OutcomeStore(max_entries=2)
    keys = [store.put("a", kept) for _ in range(3)]
    assert store.get(keys[0], "a") is None and store.get(keys[2], "a") is not None

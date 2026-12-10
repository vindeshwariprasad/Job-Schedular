"""Cursor (keyset) pagination: codec, page walking, and correctness under concurrent writes.

The key property OFFSET pagination lacks: rows inserted or deleted between
page requests must not cause items to be skipped or shown twice.
"""

import base64
import json

import pytest
from db.models.audit_log import AuditLog
from fastapi import HTTPException
from sqlalchemy import delete, select, text
from utils.pagination import (
    MAX_CURSOR_LENGTH,
    CursorParams,
    Direction,
    InvalidCursorError,
    decode_cursor,
    encode_cursor,
    paginate,
)

RESOURCE = "audit-log"


def raw_cursor(payload) -> str:
    return base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=").decode()


def params(cursor=None, direction=Direction.NEXT, size=3) -> CursorParams:
    return CursorParams(cursor=cursor, direction=direction, size=size)


async def seed(db, n: int, action: str = "CREATE_JOB") -> list[int]:
    rows = [AuditLog(user_id=1, action=action, resource_type="job") for _ in range(n)]
    db.add_all(rows)
    await db.commit()
    return [r.id for r in rows]


async def page_of(db, p: CursorParams, *filters):
    stmt = select(AuditLog).where(*filters)
    return await paginate(db, stmt, AuditLog.id, resource=RESOURCE, params=p)


def ids(page) -> list[int]:
    return [r.id for r in page.items]


# ─── Codec ────────────────────────────────────────────


class TestCursorCodec:
    def test_round_trip(self):
        token = encode_cursor("jobs", 12345)
        assert decode_cursor(token, "jobs") == 12345
        assert "=" not in token  # url-safe, unpadded

    def test_is_opaque_but_not_secret(self):
        # Base64 JSON: clients must not rely on it, but it holds no secrets.
        token = encode_cursor("jobs", 7)
        padded = token + "=" * (-len(token) % 4)
        assert json.loads(base64.urlsafe_b64decode(padded)) == {"v": 1, "r": "jobs", "id": 7}

    @pytest.mark.parametrize(
        ("token", "reason"),
        [
            ("", "empty"),
            ("x" * (MAX_CURSOR_LENGTH + 1), "too long"),
            ("not base64 !!!", "not valid"),
            ("é", "not valid"),
            (raw_cursor([1, 2]), "version"),
            (raw_cursor("string"), "version"),
            (raw_cursor({"v": 2, "r": "jobs", "id": 1}), "version"),
            (raw_cursor({"v": 1, "r": "executions", "id": 1}), "different list"),
            (raw_cursor({"v": 1, "r": "jobs"}), "position"),
            (raw_cursor({"v": 1, "r": "jobs", "id": "1"}), "position"),
            (raw_cursor({"v": 1, "r": "jobs", "id": 1.0}), "position"),
            (raw_cursor({"v": 1, "r": "jobs", "id": True}), "position"),
            (raw_cursor({"v": 1, "r": "jobs", "id": 0}), "position"),
            (raw_cursor({"v": 1, "r": "jobs", "id": -5}), "position"),
            (raw_cursor({"v": 1, "r": "jobs", "id": 2**63}), "position"),
            (raw_cursor({"v": 1, "r": "jobs", "id": None}), "position"),
            (base64.urlsafe_b64encode(b"\xff\xfe\x00").decode(), "not valid"),
        ],
    )
    def test_rejects_invalid(self, token, reason):
        with pytest.raises(InvalidCursorError, match=reason):
            decode_cursor(token, "jobs")


# ─── Page walking ─────────────────────────────────────


class TestPaginate:
    async def test_first_page(self, async_db):
        all_ids = await seed(async_db, 7)
        page = await page_of(async_db, params(size=3))
        assert ids(page) == sorted(all_ids, reverse=True)[:3]
        assert page.has_more is True
        assert page.prev_cursor is None
        assert page.next_cursor is not None

    async def test_walk_forward_visits_every_row_once(self, async_db):
        all_ids = await seed(async_db, 7)
        seen, cursor, pages = [], None, 0
        while True:
            page = await page_of(async_db, params(cursor=cursor, size=3))
            seen += ids(page)
            pages += 1
            if not page.next_cursor:
                break
            cursor = page.next_cursor
        assert seen == sorted(all_ids, reverse=True)
        assert pages == 3
        assert page.has_more is False

    async def test_exact_multiple_of_page_size(self, async_db):
        await seed(async_db, 6)
        first = await page_of(async_db, params(size=3))
        second = await page_of(async_db, params(cursor=first.next_cursor, size=3))
        assert len(second.items) == 3
        assert second.has_more is False  # no phantom empty third page
        assert second.next_cursor is None

    async def test_walk_back_returns_previous_page(self, async_db):
        await seed(async_db, 9)
        p1 = await page_of(async_db, params(size=3))
        p2 = await page_of(async_db, params(cursor=p1.next_cursor, size=3))
        p3 = await page_of(async_db, params(cursor=p2.next_cursor, size=3))

        back2 = await page_of(async_db, params(cursor=p3.prev_cursor, direction=Direction.PREV, size=3))
        assert ids(back2) == ids(p2)  # same items, newest first
        assert back2.has_more is True and back2.next_cursor is not None

        back1 = await page_of(async_db, params(cursor=back2.prev_cursor, direction=Direction.PREV, size=3))
        assert ids(back1) == ids(p1)
        assert back1.prev_cursor is None  # reached the top

    async def test_prev_without_cursor_is_first_page(self, async_db):
        await seed(async_db, 4)
        first = await page_of(async_db, params(size=2))
        prev = await page_of(async_db, params(direction=Direction.PREV, size=2))
        assert ids(prev) == ids(first)

    async def test_empty(self, async_db):
        page = await page_of(async_db, params())
        assert page.items == []
        assert (page.next_cursor, page.prev_cursor, page.has_more) == (None, None, False)

    async def test_filters_apply_on_every_page(self, async_db):
        await seed(async_db, 4, action="CREATE_JOB")
        await seed(async_db, 4, action="DELETE_JOB")
        seen, cursor = [], None
        while True:
            page = await page_of(async_db, params(cursor=cursor, size=3), AuditLog.action == "DELETE_JOB")
            seen += [r.action for r in page.items]
            if not page.next_cursor:
                break
            cursor = page.next_cursor
        assert seen == ["DELETE_JOB"] * 4

    async def test_to_dict_shape(self, async_db):
        await seed(async_db, 2)
        page = await page_of(async_db, params(size=5))
        body = page.to_dict(["a", "b"])
        assert body == {"items": ["a", "b"], "next_cursor": None, "prev_cursor": None, "has_more": False}


class TestConcurrentWrites:
    """The reason for keyset pagination: concurrent writes must not skip or repeat rows."""

    async def test_inserts_while_paging_do_not_duplicate(self, async_db):
        original = await seed(async_db, 9)
        p1 = await page_of(async_db, params(size=3))
        await seed(async_db, 5)  # new rows arrive at the top while the user reads page 1
        p2 = await page_of(async_db, params(cursor=p1.next_cursor, size=3))
        p3 = await page_of(async_db, params(cursor=p2.next_cursor, size=3))
        seen = ids(p1) + ids(p2) + ids(p3)
        # OFFSET would now return rows from page 1 again on page 2.
        assert seen == sorted(original, reverse=True)
        assert len(set(seen)) == len(seen)

    async def test_deletes_while_paging_do_not_skip(self, async_db):
        original = await seed(async_db, 9)
        newest_first = sorted(original, reverse=True)
        p1 = await page_of(async_db, params(size=3))
        # Two rows from page 1 are deleted while the user reads it.
        await async_db.execute(delete(AuditLog).where(AuditLog.id.in_(newest_first[:2])))
        await async_db.commit()
        p2 = await page_of(async_db, params(cursor=p1.next_cursor, size=3))
        # OFFSET would now skip 2 rows (newest_first[3:5]).
        assert ids(p2) == newest_first[3:6]

    async def test_cursor_row_itself_deleted(self, async_db):
        original = await seed(async_db, 6)
        newest_first = sorted(original, reverse=True)
        p1 = await page_of(async_db, params(size=3))
        await async_db.execute(delete(AuditLog).where(AuditLog.id == newest_first[2]))  # last row of p1
        await async_db.commit()
        p2 = await page_of(async_db, params(cursor=p1.next_cursor, size=3))
        assert ids(p2) == newest_first[3:6]


class TestInvalidCursorHttp:
    @pytest.mark.parametrize("token", ["garbage", raw_cursor({"v": 1, "r": "jobs", "id": 5})])
    async def test_maps_to_400_invalid_cursor(self, async_db, token):
        with pytest.raises(HTTPException) as exc:
            await page_of(async_db, params(cursor=token))
        assert exc.value.status_code == 400
        assert exc.value.detail["error_code"] == "INVALID_CURSOR"


# ─── Real Postgres ────────────────────────────────────


@pytest.mark.integration
class TestPaginationPostgres:
    async def test_walk_and_concurrent_insert(self, pg_async_db):
        original = await seed(pg_async_db, 25)
        seen, cursor = [], None
        first = True
        while True:
            page = await page_of(pg_async_db, params(cursor=cursor, size=10))
            seen += ids(page)
            if first:
                await seed(pg_async_db, 3)  # concurrent inserts mid-walk
                first = False
            if not page.next_cursor:
                break
            cursor = page.next_cursor
        assert seen == sorted(original, reverse=True)

    async def test_page_query_uses_composite_index(self, pg_async_db):
        # Proves the planner can serve "WHERE user_id = ? AND id < ? ORDER BY id DESC
        # LIMIT n" from ix_jobs_user_id_id (seq scan disabled to force the choice on
        # a tiny table, where a seq scan would otherwise be cheaper).
        await pg_async_db.execute(text("SET LOCAL enable_seqscan = off"))
        plan = (await pg_async_db.execute(text(
            "EXPLAIN SELECT * FROM jobs WHERE user_id = 1 AND id < 1000 ORDER BY id DESC LIMIT 21"
        ))).scalars().all()
        assert any("ix_jobs_user_id_id" in line for line in plan), plan
        assert not any("Sort" in line for line in plan), plan  # index order, no sort step

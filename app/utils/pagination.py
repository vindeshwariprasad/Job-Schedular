"""Keyset (cursor) pagination shared by every list endpoint.

Why not OFFSET: ``OFFSET n`` makes the database read and discard n rows, so
deep pages get slower as tables grow, and rows inserted or deleted between
requests shift every later page (items are skipped or shown twice).
Keyset pagination remembers *where the last page ended* (the last row's id)
and asks for rows past it, which uses an index seek and is unaffected by
concurrent inserts.

Ordering is always ``id DESC`` (newest first). Every paginated table only
ever gets new rows, and ids come from a sequence, so id order is
creation order, unique (no ties) and served by the primary key or a
``(filter_column, id)`` composite index.

Cursors are opaque base64url JSON: ``{"v": 1, "r": "<resource>", "id": 123}``.
They are not signed: they contain no secrets, and every query still applies
the caller's own filters (e.g. ``user_id``), so a forged cursor can only
move the position inside data the caller may already see. Anything
malformed, oversized, from another resource or another version is rejected
with 400 INVALID_CURSOR.
"""

from __future__ import annotations

import base64
import binascii
import json
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from errors import ErrorCode, api_error
from fastapi import Query
from sqlalchemy import Select
from sqlalchemy.ext.asyncio import AsyncSession

CURSOR_VERSION = 1
MAX_CURSOR_LENGTH = 256
MAX_PAGE_SIZE = 100


class Direction(StrEnum):
    NEXT = "next"  # older items (continue down the list)
    PREV = "prev"  # newer items (go back up the list)


class InvalidCursorError(ValueError):
    pass


# ─── Cursor encoding ──────────────────────────────────


def encode_cursor(resource: str, last_id: int) -> str:
    raw = json.dumps({"v": CURSOR_VERSION, "r": resource, "id": last_id}, separators=(",", ":"))
    return base64.urlsafe_b64encode(raw.encode()).rstrip(b"=").decode()


def decode_cursor(token: str, resource: str) -> int:
    """Return the row id stored in *token*, or raise InvalidCursorError."""
    if not token or len(token) > MAX_CURSOR_LENGTH:
        raise InvalidCursorError("cursor is empty or too long")
    try:
        padded = token + "=" * (-len(token) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")))
    except (ValueError, UnicodeError, binascii.Error):
        raise InvalidCursorError("cursor is not valid") from None
    if not isinstance(data, dict) or data.get("v") != CURSOR_VERSION:
        raise InvalidCursorError("cursor version is not supported")
    if data.get("r") != resource:
        raise InvalidCursorError("cursor belongs to a different list")
    last_id = data.get("id")
    # bool is a subclass of int in Python; reject it explicitly.
    if not isinstance(last_id, int) or isinstance(last_id, bool) or not 0 < last_id < 2**63:
        raise InvalidCursorError("cursor position is not valid")
    return last_id


# ─── Request params ───────────────────────────────────


@dataclass(frozen=True)
class CursorParams:
    cursor: str | None
    direction: Direction
    size: int


def cursor_params(default_size: int = 20):
    """FastAPI dependency factory for ?cursor=&direction=&size= ."""

    def dependency(
        cursor: str | None = Query(
            None, max_length=MAX_CURSOR_LENGTH,
            description="Opaque cursor from a previous response's next_cursor / prev_cursor",
        ),
        direction: Direction = Query(
            Direction.NEXT, description="next = older items, prev = newer items (use with prev_cursor)",
        ),
        size: int = Query(default_size, ge=1, le=MAX_PAGE_SIZE),
    ) -> CursorParams:
        return CursorParams(cursor=cursor, direction=direction, size=size)

    return dependency


# ─── Pagination ───────────────────────────────────────


@dataclass
class CursorPage:
    items: list[Any]
    next_cursor: str | None
    prev_cursor: str | None
    has_more: bool

    def to_dict(self, items: list[Any] | None = None) -> dict:
        return {
            "items": self.items if items is None else items,
            "next_cursor": self.next_cursor,
            "prev_cursor": self.prev_cursor,
            "has_more": self.has_more,
        }


async def paginate(
    db: AsyncSession,
    stmt: Select,
    id_column,
    *,
    resource: str,
    params: CursorParams,
) -> CursorPage:
    """Run *stmt* (already filtered, NOT ordered or limited) one page at a time.

    ``next`` returns rows with id < cursor (older), ``prev`` returns rows with
    id > cursor (newer). Items are always returned newest first.
    """
    after_id: int | None = None
    if params.cursor is not None:
        try:
            after_id = decode_cursor(params.cursor, resource)
        except InvalidCursorError as e:
            raise api_error(ErrorCode.INVALID_CURSOR, status_code=400, message=f"Invalid cursor: {e}") from None

    going_back = params.direction == Direction.PREV
    if going_back and after_id is None:
        going_back = False  # "prev" without a cursor is simply the first page

    if after_id is not None:
        stmt = stmt.where(id_column > after_id if going_back else id_column < after_id)
    # Walk towards the cursor's far side, fetching one extra row to learn
    # whether more rows exist in that direction.
    stmt = stmt.order_by(id_column.asc() if going_back else id_column.desc()).limit(params.size + 1)

    rows = list((await db.execute(stmt)).scalars().all())
    more_in_walk_direction = len(rows) > params.size
    rows = rows[: params.size]
    if going_back:
        rows.reverse()  # present newest first

    if going_back:
        has_newer, has_older = more_in_walk_direction, True
    else:
        has_newer, has_older = after_id is not None, more_in_walk_direction

    first_id = getattr(rows[0], id_column.key) if rows else None
    last_id = getattr(rows[-1], id_column.key) if rows else None
    return CursorPage(
        items=rows,
        next_cursor=encode_cursor(resource, last_id) if has_older and rows else None,
        prev_cursor=encode_cursor(resource, first_id) if has_newer and rows else None,
        has_more=bool(has_older and rows),
    )

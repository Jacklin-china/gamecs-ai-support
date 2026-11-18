"""Opaque, deterministic keyset pagination for ticket lists."""
import base64
import json
from datetime import datetime

from sqlalchemy import tuple_
from sqlalchemy.orm import Session

from app.models import Ticket


class InvalidCursor(ValueError):
    """Raised when a cursor is malformed or outside the supported contract."""


def encode_cursor(created_at: datetime, ticket_id: int) -> str:
    payload = json.dumps(
        {"created_at": created_at.isoformat(timespec="microseconds"), "id": ticket_id},
        separators=(",", ":"),
    ).encode()
    return base64.urlsafe_b64encode(payload).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[datetime, int]:
    if not cursor or len(cursor) > 512:
        raise InvalidCursor("无效的游标")
    try:
        raw = base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True)
        payload = json.loads(raw)
        if set(payload) != {"created_at", "id"}:
            raise InvalidCursor("无效的游标")
        created_at = datetime.fromisoformat(payload["created_at"])
        ticket_id = payload["id"]
        if created_at.tzinfo is not None or type(ticket_id) is not int or ticket_id <= 0:
            raise InvalidCursor("无效的游标")
        return created_at, ticket_id
    except InvalidCursor:
        raise
    except (ValueError, TypeError, KeyError, UnicodeDecodeError, json.JSONDecodeError):
        raise InvalidCursor("无效的游标") from None


def ticket_cursor_page(
    db: Session,
    statement,
    *,
    limit: int,
    cursor: str | None,
) -> dict:
    if cursor:
        created_at, ticket_id = decode_cursor(cursor)
        statement = statement.where(
            tuple_(Ticket.created_at, Ticket.id) < tuple_(created_at, ticket_id)
        )
    rows = db.scalars(
        statement.order_by(Ticket.created_at.desc(), Ticket.id.desc()).limit(limit + 1)
    ).all()
    has_more = len(rows) > limit
    items = rows[:limit]
    next_cursor = (
        encode_cursor(items[-1].created_at, items[-1].id) if has_more and items else None
    )
    return {
        "items": [
            {column.name: getattr(ticket, column.name) for column in Ticket.__table__.columns}
            for ticket in items
        ],
        "limit": limit,
        "next_cursor": next_cursor,
        "has_more": has_more,
    }

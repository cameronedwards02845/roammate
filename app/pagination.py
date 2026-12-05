"""CursorPaginator: keyset pagination on (created_at, id), FR-AD-006.

The design's CursorPaginator. A page is the rows strictly after the last one
the client already has, in newest-first order, so an activity created while
someone is scrolling sorts above their position and cannot push a row they
have not seen yet onto a page they have (no duplicates), nor skip one (no
gaps) -- which OFFSET pagination does both of. id breaks created_at ties so
the order is total.

The cursor is opaque to the client: urlsafe base64 of "<iso created_at>|<id>".
"""

import base64
import binascii
from datetime import datetime

from . import db


class InvalidCursor(ValueError):
    pass


class CursorPaginator:

    @staticmethod
    def encode(row):
        raw = f"{row.created_at.isoformat()}|{row.id}"
        return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")

    @staticmethod
    def decode(cursor):
        """(created_at, id) from a cursor. Raises InvalidCursor."""
        try:
            raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
            created_at, row_id = raw.split("|", 1)
            return datetime.fromisoformat(created_at), row_id
        except (binascii.Error, UnicodeDecodeError, ValueError) as error:
            raise InvalidCursor(cursor) from error

    @classmethod
    def page(cls, query, model, cursor=None, size=20):
        """One page of `query` (a select of `model`), newest first.

        Returns (rows, next_cursor); next_cursor is None on the last page.
        Raises InvalidCursor for a cursor this class did not make.
        """
        if cursor:
            created_at, row_id = cls.decode(cursor)
            query = query.where(db.or_(
                model.created_at < created_at,
                db.and_(model.created_at == created_at, model.id < row_id)))
        rows = db.session.execute(
            query.order_by(model.created_at.desc(), model.id.desc()).limit(size + 1)
        ).scalars().all()
        if len(rows) > size:
            return rows[:size], cls.encode(rows[size - 1])
        return rows, None

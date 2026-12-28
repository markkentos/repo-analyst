"""Opaque, per-session cursors bound to all filters and to the stable sort order."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from collections.abc import Sequence
from typing import Annotated, Any

from fastapi import Depends, Query

from repomind.api.security import Reader
from repomind.errors import Problem
from repomind.search.corpus import Data


class Paging:
    def __init__(self, owner: str, cursor: str | None, limit: int):
        self.owner = owner
        self.cursor = cursor
        self.limit = limit

    def _encode(self, offset: int, selection: tuple[Any, ...]) -> str:
        number = offset.to_bytes(8)
        query = json.dumps(selection, sort_keys=True, ensure_ascii=False, default=str).encode()
        key = bytes.fromhex(self.owner)
        signature = hmac.new(key, b"page-v1" + number + query, hashlib.sha256).digest()[:16]
        return base64.urlsafe_b64encode(number + signature).decode()

    def start(self, *selection: Any) -> int:
        if not self.cursor:
            return 0
        if self.cursor.isascii() and len(self.cursor) == 32:
            try:
                offset = int.from_bytes(
                    base64.b64decode(self.cursor, altchars=b"-_", validate=True)[:8]
                )
                if offset <= 100_000_000 and hmac.compare_digest(
                    self._encode(offset, selection), self.cursor
                ):
                    return offset
            except ValueError:
                pass
        raise Problem(
            "INVALID_CURSOR", "Получите новую страницу для выбранных фильтров.", field="cursor"
        )

    def page(self, items: Sequence[Any], *selection: Any) -> Data:
        offset = self.start(*selection)
        return self.window(items[offset : offset + self.limit + 1], offset, *selection)

    def window(self, window: Sequence[Any], offset: int, *selection: Any) -> Data:
        more = len(window) > self.limit
        return {
            "items": window[: self.limit],
            "next_cursor": self._encode(offset + self.limit, selection) if more else None,
        }


def pagination(
    ctx: Reader,
    cursor: Annotated[str | None, Query(max_length=128)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> Paging:
    return Paging(ctx.owner, cursor, limit)


Pages = Annotated[Paging, Depends(pagination)]

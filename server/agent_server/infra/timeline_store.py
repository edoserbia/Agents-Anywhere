from __future__ import annotations

import json
from typing import Any

from sqlalchemy import and_, delete, insert, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from agent_server.core.models import TimelineItem
from agent_server.core.timeline import (
    client_message_hide_key,
    content_hide_key,
    optimistic_client_message_id,
)
from agent_server.core.utc import utc_now
from agent_server.infra.db import (
    sessions as sessions_t,
)
from agent_server.infra.db import (
    timeline_item_hides,
    timeline_items,
    timeline_thread_hides,
)
from agent_server.infra.db.engine import SQLITE_BACKEND


def _json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class SqlTimelineStore:
    def __init__(self, engine: AsyncEngine, *, backend: str = SQLITE_BACKEND) -> None:
        self._engine = engine
        self._backend = backend

    async def read(self, session_id: str) -> list[TimelineItem]:
        async with self._engine.connect() as conn:
            rows = (
                await conn.execute(
                    timeline_items.select()
                    .where(timeline_items.c.session_id == session_id)
                    .order_by(
                        timeline_items.c.order_seq,
                        timeline_items.c.updated_seq,
                        timeline_items.c.id,
                    )
                )
            ).mappings().all()
        return [TimelineItem.model_validate_json(row["payload_json"]) for row in rows]

    async def recovery_items(
        self, session_id: str, *, limit: int = 100,
    ) -> tuple[list[TimelineItem], bool]:
        """Probe IDs first; caller holds the session revision fence."""
        async with self._engine.connect() as conn:
            ids = (await conn.execute(
                select(timeline_items.c.id)
                .where(timeline_items.c.session_id == session_id)
                .limit(limit + 1)
            )).scalars().all()
        if len(ids) > limit:
            return [], True
        items = await self.read_many(session_id, set(ids))
        hidden_ids = await self.hidden_item_ids(session_id)
        items = [item for item in items if item.id not in hidden_ids]
        items.sort(key=lambda item: (item.orderSeq, item.updatedSeq, item.id))
        return items, False

    async def replace(self, session_id: str, items: list[TimelineItem]) -> None:
        async with self._engine.begin() as conn:
            await self.replace_all(conn, session_id, items)

    async def delete_items(
        self,
        conn: AsyncConnection,
        session_id: str,
        item_ids: set[str],
    ) -> None:
        """Delete the given stable IDs inside the caller's transaction."""

        ids = list(item_ids)
        for offset in range(0, len(ids), 500):
            await conn.execute(
                delete(timeline_items).where(
                    timeline_items.c.session_id == session_id,
                    timeline_items.c.id.in_(ids[offset : offset + 500]),
                    # A hidden row carries the reader's deletion. Keeping it lets
                    # the same content stay deleted when the runtime re-projects
                    # the message under a new item id.
                    timeline_items.c.hidden_at.is_(None),
                )
            )

    async def replace_all(
        self,
        conn: AsyncConnection,
        session_id: str,
        items: list[TimelineItem],
    ) -> None:
        """Replace one complete timeline inside the caller's transaction."""

        await conn.execute(
            delete(timeline_items).where(timeline_items.c.session_id == session_id)
        )
        if not items:
            return
        sorted_items = sorted(
            items,
            key=lambda value: (value.orderSeq, value.updatedSeq, value.id),
        )
        await conn.execute(
            insert(timeline_items),
            [self._row_values(item) for item in sorted_items],
        )

    async def latest_item(self, session_id: str) -> TimelineItem | None:
        async with self._engine.connect() as conn:
            row = (
                await conn.execute(
                    timeline_items.select()
                    .where(timeline_items.c.session_id == session_id)
                    .order_by(
                        timeline_items.c.item_time.desc(),
                        timeline_items.c.order_seq.desc(),
                        timeline_items.c.updated_seq.desc(),
                    )
                    .limit(1)
                )
            ).mappings().first()
        return TimelineItem.model_validate_json(row["payload_json"]) if row is not None else None

    async def upsert_one(self, conn: AsyncConnection, item: TimelineItem) -> None:
        """Insert-or-update a single row by composite PK (session_id, id).

        Hot path: called per streaming Codex delta. Avoids the O(N) DELETE-all
        + INSERT-all pattern that `replace()` does. The dialect-specific
        upsert keeps it to one row mutation.
        """
        await self.upsert_many(conn, [item])

    async def upsert_many(
        self,
        conn: AsyncConnection,
        items: list[TimelineItem],
    ) -> None:
        """Insert or update one Runtime timeline batch by stable IDs."""

        if not items:
            return
        values = [self._row_values(item) for item in items]
        hidden_ids = set(
            (
                await conn.execute(
                    select(timeline_item_hides.c.item_id).where(
                        timeline_item_hides.c.session_id == items[0].sessionId,
                        timeline_item_hides.c.item_id.in_({item.id for item in items}),
                    )
                )
            ).scalars()
        )
        # A local tombstone must never be cleared by a Runtime upsert. The
        # row itself remains useful for reconciliation, but stays hidden.
        if hidden_ids:
            values = [
                value
                for value in values
                if value["id"] not in hidden_ids
            ]
        if not values:
            return
        if self._backend == SQLITE_BACKEND:
            stmt = sqlite_insert(timeline_items)
            update_cols = {
                key: stmt.excluded[key]
                for key in values[0]
                if key not in ("session_id", "id")
            }
            stmt = stmt.on_conflict_do_update(
                index_elements=["session_id", "id"],
                set_=update_cols,
                where=stmt.excluded.updated_seq >= timeline_items.c.updated_seq,
            )
        else:
            stmt = pg_insert(timeline_items)
            update_cols = {
                key: stmt.excluded[key]
                for key in values[0]
                if key not in ("session_id", "id")
            }
            stmt = stmt.on_conflict_do_update(
                index_elements=["session_id", "id"],
                set_=update_cols,
                where=stmt.excluded.updated_seq >= timeline_items.c.updated_seq,
            )
        await conn.execute(stmt, values)

    async def read_one(
        self, session_id: str, item_id: str
    ) -> TimelineItem | None:
        async with self._engine.connect() as conn:
            row = (
                await conn.execute(
                    timeline_items.select().where(
                        timeline_items.c.session_id == session_id,
                        timeline_items.c.id == item_id,
                    )
                )
            ).mappings().first()
        return TimelineItem.model_validate_json(row["payload_json"]) if row is not None else None

    async def read_many(
        self,
        session_id: str,
        item_ids: set[str],
    ) -> list[TimelineItem]:
        """Read only the rows touched by one incremental Runtime sync."""

        if not item_ids:
            return []
        rows = []
        item_id_list = list(item_ids)
        async with self._engine.connect() as conn:
            for offset in range(0, len(item_id_list), 500):
                chunk = item_id_list[offset : offset + 500]
                rows.extend(
                    (
                        await conn.execute(
                            timeline_items.select().where(
                                timeline_items.c.session_id == session_id,
                                timeline_items.c.id.in_(chunk),
                            )
                        )
                    ).mappings().all()
                )
        return [TimelineItem.model_validate_json(row["payload_json"]) for row in rows]

    async def list_since(
        self, session_id: str, *, after_seq: int, limit: int
    ) -> tuple[list[TimelineItem], bool]:
        async with self._engine.connect() as conn:
            rows = (
                await conn.execute(
                    timeline_items.select()
                    .where(
                        timeline_items.c.hidden_at.is_(None),
                        timeline_items.c.id.not_in(
                            _thread_hidden_ids_select(session_id)
                        ),
                        timeline_items.c.session_id == session_id,
                        timeline_items.c.updated_seq > after_seq,
                    )
                    .order_by(timeline_items.c.updated_seq)
                    .limit(limit + 1)
                )
            ).mappings().all()
        has_more = len(rows) > limit
        items = [TimelineItem.model_validate_json(row["payload_json"]) for row in rows[:limit]]
        return items, has_more

    async def list_latest(self, session_id: str, *, limit: int) -> tuple[list[TimelineItem], bool]:
        async with self._engine.connect() as conn:
            rows = (
                await conn.execute(
                    timeline_items.select()
                    .where(timeline_items.c.hidden_at.is_(None))
                    .where(
                        timeline_items.c.id.not_in(
                            _thread_hidden_ids_select(session_id)
                        )
                    )
                    .where(timeline_items.c.session_id == session_id)
                    .order_by(
                        timeline_items.c.order_seq.desc(),
                        timeline_items.c.updated_seq.desc(),
                        timeline_items.c.id.desc(),
                    )
                    .limit(limit + 1)
                )
            ).mappings().all()
        has_more = len(rows) > limit
        items = [TimelineItem.model_validate_json(row["payload_json"]) for row in rows[:limit]]
        items.reverse()
        return items, has_more

    async def list_before_order_seq(
        self, session_id: str, *, before_order_seq: int, limit: int
    ) -> tuple[list[TimelineItem], bool]:
        async with self._engine.connect() as conn:
            rows = (
                await conn.execute(
                    timeline_items.select()
                    .where(timeline_items.c.hidden_at.is_(None))
                    .where(
                        timeline_items.c.id.not_in(
                            _thread_hidden_ids_select(session_id)
                        )
                    )
                    .where(
                        timeline_items.c.session_id == session_id,
                        timeline_items.c.order_seq < before_order_seq,
                    )
                    .order_by(
                        timeline_items.c.order_seq.desc(),
                        timeline_items.c.updated_seq.desc(),
                        timeline_items.c.id.desc(),
                    )
                    .limit(limit + 1)
                )
            ).mappings().all()
        has_more = len(rows) > limit
        items = [TimelineItem.model_validate_json(row["payload_json"]) for row in rows[:limit]]
        items.reverse()
        return items, has_more

    async def set_hidden(
        self, session_id: str, item_id: str, *, hidden: bool
    ) -> TimelineItem | None:
        """Mark an item hidden, or visible again.

        Deletion is a local mark rather than a row removal: the runtime keeps
        reporting the item, so a removed row would simply reappear on the next
        sync. The mark is therefore stored in its own column, outside the set the
        runtime write path sets, and survives later updates to the item.

        Alongside the item id this records thread-scoped identity keys
        (``client-message:`` and ``content:``) for the message. A later snapshot
        can re-project the same message under a new item id, and an optimistic
        bubble is deleted before the runtime reports the real item id at all;
        both cases are caught by those keys instead of the id.

        Returns the item as the reader will now see it, or None when the item
        does not exist in this session.
        """
        async with self._engine.begin() as conn:
            thread = (
                await conn.execute(
                    select(
                        sessions_t.c.connector_id,
                        sessions_t.c.runtime,
                        sessions_t.c.external_session_id,
                    ).where(sessions_t.c.id == session_id)
                )
            ).first()
            target_payload = (
                await conn.execute(
                    select(timeline_items.c.payload_json).where(
                        timeline_items.c.session_id == session_id,
                        timeline_items.c.id == item_id,
                    )
                )
            ).scalar()
            result = await conn.execute(
                update(timeline_items)
                .where(
                    timeline_items.c.session_id == session_id,
                    timeline_items.c.id == item_id,
                )
                .values(hidden_at=utc_now() if hidden else None)
            )
            # The same runtime thread can be opened through another AA session —
            # a derived scan id versus the id a client created it with — so the
            # mark follows the thread instead of one session row.
            if thread is not None and thread.external_session_id:
                await _write_thread_hide(
                    conn,
                    backend=self._backend,
                    connector_id=thread.connector_id,
                    runtime=thread.runtime,
                    external_session_id=thread.external_session_id,
                    item_id=item_id,
                    hidden=hidden,
                )
                for key in _deletion_keys_for_payload(item_id, target_payload):
                    if key == item_id:
                        continue
                    await _write_thread_hide(
                        conn,
                        backend=self._backend,
                        connector_id=thread.connector_id,
                        runtime=thread.runtime,
                        external_session_id=thread.external_session_id,
                        item_id=key,
                        hidden=hidden,
                    )
            if hidden:
                if self._backend == SQLITE_BACKEND:
                    statement = sqlite_insert(timeline_item_hides).values(
                        session_id=session_id,
                        item_id=item_id,
                        hidden_at=utc_now(),
                    ).prefix_with("OR IGNORE")
                else:
                    statement = pg_insert(timeline_item_hides).values(
                        session_id=session_id,
                        item_id=item_id,
                        hidden_at=utc_now(),
                    ).on_conflict_do_nothing(
                        index_elements=["session_id", "item_id"]
                    )
                await conn.execute(statement)
            elif result.rowcount != 1:
                await conn.execute(
                    delete(timeline_item_hides).where(
                        timeline_item_hides.c.session_id == session_id,
                        timeline_item_hides.c.item_id == item_id,
                    )
                )
                return None
            if not hidden:
                await conn.execute(
                    delete(timeline_item_hides).where(
                        timeline_item_hides.c.session_id == session_id,
                        timeline_item_hides.c.item_id == item_id,
                    )
                )
        return await self.read_one(session_id, item_id)

    async def thread_session_ids(self, session_id: str) -> list[str]:
        """Every AA session that projects the runtime thread of ``session_id``."""

        async with self._engine.connect() as conn:
            rows = (
                await conn.execute(
                    select(sessions_t.c.id)
                    .where(sessions_t.c.id.in_(_thread_session_ids_select(session_id)))
                    .order_by(sessions_t.c.created_at)
                )
            ).all()
        return [row[0] for row in rows]

    async def matching_item_ids(
        self,
        session_id: str,
        *,
        item_id: str,
        client_message_id: str | None = None,
        role: str | None = None,
        content_hash: str | None = None,
    ) -> set[str]:
        """Rows in one session that are the same message as the deleted one.

        Matching by item id alone misses the optimistic case (the runtime item
        gets a different id) and a re-projected id. ``clientMessageId`` is the
        precise bridge; role + content hash covers the remaining historical
        copies in the same thread.
        """

        clauses = [timeline_items.c.id == item_id]
        if client_message_id:
            clauses.append(
                timeline_items.c.payload_json.like(
                    f'%"clientMessageId":"{_like_escape(client_message_id)}"%',
                    escape="\\",
                )
            )
        if content_hash:
            clauses.append(
                timeline_items.c.payload_json.like(
                    f'%"contentHash":"{_like_escape(content_hash)}"%',
                    escape="\\",
                )
            )
        async with self._engine.connect() as conn:
            rows = (
                await conn.execute(
                    select(timeline_items.c.id, timeline_items.c.payload_json).where(
                        timeline_items.c.session_id == session_id,
                        or_(*clauses),
                    )
                )
            ).all()
        matched: set[str] = set()
        for row_id, payload_json in rows:
            if row_id == item_id:
                matched.add(row_id)
                continue
            payload = _payload_object(payload_json)
            if payload is None:
                continue
            source = payload.get("source")
            source = source if isinstance(source, dict) else {}
            if (
                client_message_id
                and source.get("clientMessageId") == client_message_id
            ):
                matched.add(row_id)
                continue
            if (
                content_hash
                and role
                and payload.get("contentHash") == content_hash
                and payload.get("role") == role
            ):
                matched.add(row_id)
        return matched

    async def hidden_deletion_keys(self, session_id: str) -> set[str]:
        """Every thread-scoped key that means "this message was deleted".

        Includes raw item ids, optimistic-client-message keys written by older
        Server versions (``optimistic-message:``), and the content fingerprints
        of rows that are already hidden in any session of the same thread. A
        write path compares an incoming item's
        :func:`timeline_item_deletion_keys` against this set.
        """

        keys = await self.hidden_item_ids(session_id)
        for key in tuple(keys):
            client_message_id = optimistic_client_message_id(key)
            if client_message_id:
                keys.add(client_message_hide_key(client_message_id))
        async with self._engine.connect() as conn:
            rows = (
                await conn.execute(
                    select(timeline_items.c.payload_json).where(
                        timeline_items.c.session_id.in_(
                            _thread_session_ids_select(session_id)
                        ),
                        timeline_items.c.hidden_at.is_not(None),
                    )
                )
            ).all()
        for row in rows:
            keys.update(_deletion_keys_for_payload(None, row[0]))
        return keys

    async def hidden_item_ids(self, session_id: str) -> set[str]:
        """Ids the reader has deleted, so a re-sync can avoid resurrecting them."""
        async with self._engine.connect() as conn:
            rows = (
                await conn.execute(
                    select(timeline_items.c.id).where(
                        timeline_items.c.session_id == session_id,
                        timeline_items.c.hidden_at.is_not(None),
                    )
                )
            ).all()
            tombstones = (
                await conn.execute(
                    select(timeline_item_hides.c.item_id).where(
                        timeline_item_hides.c.session_id == session_id,
                    )
                )
            ).all()
        async with self._engine.connect() as conn:
            thread_hides = (
                await conn.execute(_thread_hidden_ids_select(session_id))
            ).all()
        return (
            {row[0] for row in rows}
            | {row[0] for row in tombstones}
            | {row[0] for row in thread_hides}
        )

    def _row_values(self, item: TimelineItem) -> dict[str, Any]:
        return {
            "session_id": item.sessionId,
            "id": item.id,
            "type": item.type,
            "status": item.status,
            "role": item.role,
            "order_seq": item.orderSeq,
            "updated_seq": item.updatedSeq,
            "item_time": _item_time(item),
            "payload_json": _json_dumps(item.model_dump(exclude_none=True)),
        }


def _item_time(item: TimelineItem) -> str | None:
    values = [value for value in (item.createdAt, item.completedAt, item.updatedAt) if value]
    return max(values) if values else None


def _like_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _payload_object(payload_json: str | None) -> dict[str, Any] | None:
    if not payload_json:
        return None
    try:
        value = json.loads(payload_json)
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _deletion_keys_for_payload(
    item_id: str | None,
    payload_json: str | None,
) -> set[str]:
    """Identity keys for a stored row or an optimistic tombstone id."""

    keys: set[str] = set()
    if item_id:
        keys.add(item_id)
    client_message_id = (
        optimistic_client_message_id(item_id) if item_id else None
    )
    payload = _payload_object(payload_json)
    if payload is not None:
        source = payload.get("source")
        source = source if isinstance(source, dict) else {}
        stored_client_message_id = source.get("clientMessageId")
        if isinstance(stored_client_message_id, str) and stored_client_message_id:
            client_message_id = stored_client_message_id
        role = payload.get("role")
        content_hash = payload.get("contentHash")
        created_at = payload.get("createdAt")
        if isinstance(role, str) and isinstance(content_hash, str) and content_hash:
            if isinstance(created_at, str) and created_at:
                keys.add(content_hide_key(role, content_hash, created_at))
            if role != "user":
                keys.add(content_hide_key(role, content_hash))
    if client_message_id:
        keys.add(client_message_hide_key(client_message_id))
    return keys


def _thread_identity_subquery(session_id: str):
    return (
        select(
            sessions_t.c.connector_id.label("connector_id"),
            sessions_t.c.runtime.label("runtime"),
            sessions_t.c.external_session_id.label("external_session_id"),
        )
        .where(sessions_t.c.id == session_id)
        .subquery()
    )


def _thread_session_ids_select(session_id: str):
    identity = _thread_identity_subquery(session_id)
    return (
        select(sessions_t.c.id)
        .select_from(
            sessions_t.join(
                identity,
                and_(
                    sessions_t.c.connector_id == identity.c.connector_id,
                    sessions_t.c.runtime == identity.c.runtime,
                    sessions_t.c.external_session_id
                    == identity.c.external_session_id,
                ),
            )
        )
    )


def _thread_hidden_ids_select(session_id: str):
    """Item ids hidden for the runtime thread this session belongs to."""

    identity = _thread_identity_subquery(session_id)
    return (
        select(timeline_thread_hides.c.item_id)
        .select_from(
            timeline_thread_hides.join(
                identity,
                and_(
                    timeline_thread_hides.c.connector_id == identity.c.connector_id,
                    timeline_thread_hides.c.runtime == identity.c.runtime,
                    timeline_thread_hides.c.external_session_id
                    == identity.c.external_session_id,
                ),
            )
        )
    )


async def _write_thread_hide(
    conn: AsyncConnection,
    *,
    backend: str,
    connector_id: str,
    runtime: str,
    external_session_id: str,
    item_id: str,
    hidden: bool,
) -> None:
    if not hidden:
        await conn.execute(
            delete(timeline_thread_hides).where(
                timeline_thread_hides.c.connector_id == connector_id,
                timeline_thread_hides.c.runtime == runtime,
                timeline_thread_hides.c.external_session_id == external_session_id,
                timeline_thread_hides.c.item_id == item_id,
            )
        )
        return
    values = {
        "connector_id": connector_id,
        "runtime": runtime,
        "external_session_id": external_session_id,
        "item_id": item_id,
        "hidden_at": utc_now(),
    }
    if backend == SQLITE_BACKEND:
        statement = sqlite_insert(timeline_thread_hides).values(**values)
        statement = statement.prefix_with("OR IGNORE")
    else:
        statement = pg_insert(timeline_thread_hides).values(**values)
        statement = statement.on_conflict_do_nothing(
            index_elements=[
                "connector_id",
                "runtime",
                "external_session_id",
                "item_id",
            ]
        )
    await conn.execute(statement)

from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from sqlalchemy import case, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncConnection

from agent_server.core.models import SessionView, TimelineItem, TimelineItemIn
from agent_server.core.protocol import PROTOCOL_MAX_REVISION
from agent_server.core.timeline import (
    TimelineBatchWriteResult,
    TimelineItemWriteResult,
    latest_timeline_items_by_id,
    next_timeline_item_revision,
    optimistic_client_message_id,
    timeline_item_deletion_keys,
    timeline_item_from_runtime_input,
    timeline_item_from_snapshot,
    timeline_item_state_is_unchanged,
    timeline_snapshot_is_unchanged,
)
from agent_server.core.utc import utc_now
from agent_server.infra.db import sessions as sessions_t
from agent_server.infra.db import timeline_items as timeline_items_t
from agent_server.infra.db.engine import SQLITE_BACKEND
from agent_server.infra.repositories.store_support import session_revision_fenced


class TimelineRepositoryMixin:
    async def reserve_timeline_sequence(
        self,
        *,
        session_id: str,
        mark_read_on_change: bool = False,
    ) -> int:
        """Reserve one session revision without writing a timeline row.

        The realtime ingest path uses this small atomic update before it pushes an
        item.  The comparatively expensive timeline row write can then be
        coalesced without changing the sequence already observed by clients.
        """

        async with self._timeline_lock(session_id), self._engine.begin() as conn:
            return await self._bump_session(
                conn,
                session_id,
                mark_read=mark_read_on_change,
            )

    async def lease_session_revision_range(
        self,
        *,
        session_id: str,
        count: int,
    ) -> tuple[int, int]:
        """Durably lease revisions for a low-latency Redis live counter.

        Leasing advances only the internal allocation high-water mark. The
        public ``sessions.seq`` cursor advances later, in the same transaction
        that materializes the buffered timeline projection.
        """

        if count <= 0:
            raise ValueError("session revision lease count must be positive")
        async with self._timeline_lock(session_id), self._engine.begin() as conn:
            allocated_floor = case(
                (
                    sessions_t.c.seq_allocated_high < sessions_t.c.seq,
                    sessions_t.c.seq,
                ),
                else_=sessions_t.c.seq_allocated_high,
            )
            leased_high = allocated_floor + count
            row = (
                await conn.execute(
                    update(sessions_t)
                    .where(
                        sessions_t.c.id == session_id,
                        allocated_floor <= PROTOCOL_MAX_REVISION - count,
                    )
                    .values(seq_allocated_high=leased_high)
                    .returning(sessions_t.c.seq_allocated_high)
                )
            ).first()
            if row is None:
                exists = (
                    await conn.execute(
                        select(sessions_t.c.id).where(sessions_t.c.id == session_id)
                    )
                ).first()
                if exists is None:
                    raise KeyError(session_id)
                raise OverflowError("session revision lease exceeds protocol limit")
        end = int(row.seq_allocated_high)
        return end - count + 1, end

    async def get_max_timeline_order_seq(self, session_id: str) -> int:
        async with self._timeline_lock(session_id), self._engine.connect() as conn:
            return await self._max_timeline_order_seq(conn, session_id)

    async def persist_buffered_timeline_items(
        self,
        *,
        session_id: str,
        items: list[TimelineItem],
        source_observed_at: str | None = None,
        mark_read_on_change: bool = False,
    ) -> TimelineBatchWriteResult:
        """Persist pre-sequenced realtime items without allocating new revisions.

        A complete snapshot is a reset fence.  Buffered items accepted before
        that fence must not be able to reintroduce rows removed by the snapshot.
        Older delayed writes are also ignored when a newer value for the same ID
        is already durable (for example after two server instances race to
        flush the same shared buffer).
        """

        incoming_by_id = {
            item.id: item for item in sorted(items, key=lambda value: value.updatedSeq)
        }
        async with self._timeline_lock(session_id):
            hidden_keys = await self.timeline.hidden_deletion_keys(session_id)
            current_items = await self.timeline.read_many(
                session_id,
                set(incoming_by_id),
            )
            current_by_id = {item.id: item for item in current_items}
            async with self._engine.begin() as conn:
                row = (
                    await conn.execute(
                        select(
                            sessions_t.c.timeline_reset_seq,
                            sessions_t.c.seq,
                            sessions_t.c.last_read_seq,
                            sessions_t.c.latest_turn_end_seq,
                        ).where(sessions_t.c.id == session_id)
                    )
                ).first()
                if row is None:
                    raise KeyError(session_id)
                timeline_reset_seq = int(row.timeline_reset_seq or 0)
                persistable_items = [
                    item
                    for item in incoming_by_id.values()
                    if not (timeline_item_deletion_keys(item) & hidden_keys)
                    if item.updatedSeq > timeline_reset_seq
                    and (
                        (existing := current_by_id.get(item.id)) is None
                        or item.updatedSeq >= existing.updatedSeq
                    )
                ]
                changed_items = [
                    item
                    for item in persistable_items
                    if (
                        (existing := current_by_id.get(item.id)) is None
                        or item.updatedSeq > existing.updatedSeq
                        or (
                            item.updatedSeq == existing.updatedSeq
                            and item.model_dump() != existing.model_dump()
                        )
                    )
                ]
                await update_source_observed_at(
                    conn,
                    session_id=session_id,
                    source_observed_at=source_observed_at,
                )
                await self.timeline.upsert_many(conn, changed_items)
                accepted_watermark = max(
                    [int(row.seq)]
                    + [item.updatedSeq for item in incoming_by_id.values()]
                )
                if accepted_watermark > int(row.seq):
                    session_values: dict[str, Any] = {
                        "seq": accepted_watermark,
                        "updated_seq": accepted_watermark,
                        "updated_at": utc_now(),
                    }
                    if mark_read_on_change and int(row.latest_turn_end_seq or 0) <= int(
                        row.last_read_seq or 0
                    ):
                        session_values["last_read_seq"] = accepted_watermark
                    await conn.execute(
                        update(sessions_t)
                        .where(sessions_t.c.id == session_id)
                        .values(**session_values)
                    )
        return TimelineBatchWriteResult(
            items=tuple(persistable_items),
            changed=bool(changed_items),
        )

    @session_revision_fenced
    async def sync_timeline_items(
        self,
        *,
        session_id: str,
        items: list[TimelineItemIn],
        source_observed_at: str | None = None,
        mark_read_on_change: bool = False,
    ) -> TimelineBatchWriteResult:
        """Apply a Runtime-owned incremental timeline batch by stable item ID.

        Side effects:
        - updates source observation time when supplied
        - inserts or updates only IDs present in this batch
        - reserves one consecutive session revision per changed item
        """

        incoming_by_id = latest_timeline_items_by_id(items)
        async with self._timeline_lock(session_id):
            hidden_keys = await self.timeline.hidden_deletion_keys(session_id)
            current_items = await self.timeline.read_many(
                session_id,
                set(incoming_by_id),
            )
            current_by_id = {item.id: item for item in current_items}
            changed_inputs = [
                item
                for item_id, item in incoming_by_id.items()
                if not (timeline_item_deletion_keys(item) & hidden_keys)
                if (existing := current_by_id.get(item_id)) is None
                or not timeline_item_state_is_unchanged(existing, item)
            ]
            if not changed_inputs:
                await self._update_source_observed_at(
                    session_id=session_id,
                    source_observed_at=source_observed_at,
                )
                return TimelineBatchWriteResult(items=(), changed=False)

            now = utc_now()
            changed_items: list[TimelineItem] = []
            async with self._engine.begin() as conn:
                await update_source_observed_at(
                    conn,
                    session_id=session_id,
                    source_observed_at=source_observed_at,
                )
                max_order_seq = await self._max_timeline_order_seq(conn, session_id)
                first_updated_seq = await self._reserve_session_revisions(
                    conn,
                    session_id,
                    count=len(changed_inputs),
                    mark_read=mark_read_on_change,
                )
                for index, item in enumerate(changed_inputs):
                    existing = current_by_id.get(item.id)
                    if existing is not None:
                        order_seq = existing.orderSeq
                    elif item.orderSeq > max_order_seq:
                        order_seq = item.orderSeq
                    else:
                        order_seq = max_order_seq + 1
                    max_order_seq = max(max_order_seq, order_seq)
                    normalized = timeline_item_from_runtime_input(
                        item,
                        updated_seq=first_updated_seq + index,
                        now=now,
                        existing=existing,
                        order_seq=order_seq,
                        revision=next_timeline_item_revision(item, existing),
                    )
                    changed_items.append(normalized)
                await self.timeline.upsert_many(conn, changed_items)
        return TimelineBatchWriteResult(
            items=tuple(changed_items),
            changed=True,
        )

    @session_revision_fenced
    async def replace_timeline_snapshot(
        self,
        *,
        session_id: str,
        items: list[TimelineItemIn],
        source_observed_at: str | None = None,
        mark_read_on_change: bool = False,
    ) -> TimelineBatchWriteResult:
        """Replace a timeline from a complete Runtime-owned snapshot."""

        incoming_by_id = latest_timeline_items_by_id(items)
        async with self._timeline_lock(session_id):
            hidden_keys = await self.timeline.hidden_deletion_keys(session_id)
            current_items = await self.timeline.read(session_id)
            current_by_id = {item.id: item for item in current_items}
            if timeline_snapshot_is_unchanged(current_by_id, incoming_by_id):
                await self._update_source_observed_at(
                    session_id=session_id,
                    source_observed_at=source_observed_at,
                )
                return TimelineBatchWriteResult(
                    items=tuple(current_items),
                    changed=False,
                )

            now = utc_now()
            # A projection that re-derives ids would otherwise insert the same
            # assistant/system message again for every snapshot. Reuse the row
            # that is already visible instead of storing a second copy.
            reusable = {
                (item.role, item.contentHash): item
                for item in current_items
                if item.id not in hidden_keys
                and item.role in ("assistant", "system")
                and item.contentHash
            }
            async with self._engine.begin() as conn:
                await update_source_observed_at(
                    conn,
                    session_id=session_id,
                    source_observed_at=source_observed_at,
                )
                updated_seq = await self._bump_session(
                    conn,
                    session_id,
                    mark_read=mark_read_on_change,
                )
                await conn.execute(
                    update(sessions_t)
                    .where(sessions_t.c.id == session_id)
                    .values(timeline_reset_seq=updated_seq)
                )
                normalized = [
                    timeline_item_from_snapshot(
                        item=item,
                        existing=current_by_id.get(item.id),
                        updated_seq=updated_seq,
                        now=now,
                    )
                    for item in incoming_by_id.values()
                ]
                normalized = [
                    item
                    for item in normalized
                    if not (timeline_item_deletion_keys(item) & hidden_keys)
                    and not (
                        item.role in ("assistant", "system")
                        and (item.role, item.contentHash) in reusable
                        and reusable[(item.role, item.contentHash)].id != item.id
                    )
                ]
                # ``timeline_item_from_snapshot`` returns the stored row itself
                # for unchanged items, so only rebuilt rows need a write.
                # Rewriting the whole session (delete-all + insert-all) turned
                # every reconnect into a full table rewrite and left the table
                # heavily bloated.
                await self.timeline.upsert_many(
                    conn,
                    [
                        item
                        for item in normalized
                        if current_by_id.get(item.id) is not item
                    ],
                )
                # Rows reused for a coalesced copy must survive: their content is
                # kept under the old id while the re-derived id is dropped.
                reused_ids = {
                    reusable[(item.role, item.contentHash)].id
                    for item in normalized
                    if item.role in ("assistant", "system")
                    and (item.role, item.contentHash) in reusable
                }
                await self.timeline.delete_items(
                    conn,
                    session_id,
                    set(current_by_id) - set(incoming_by_id) - reused_ids,
                )
        return TimelineBatchWriteResult(
            items=tuple(normalized),
            changed=True,
        )

    @session_revision_fenced
    async def upsert_timeline_item(
        self,
        *,
        session_id: str,
        item: TimelineItemIn,
        source_observed_at: str | None = None,
        mark_read_on_change: bool = False,
    ) -> TimelineItemWriteResult:
        """Apply one Runtime-owned item by stable ID without scanning history."""

        async with self._timeline_lock(session_id):
            now = utc_now()
            existing = await self.timeline.read_one(session_id, item.id)
            hidden_keys = await self.timeline.hidden_deletion_keys(session_id)
            if timeline_item_deletion_keys(item) & hidden_keys:
                if existing is not None:
                    return TimelineItemWriteResult(item=existing, changed=False)
                return TimelineItemWriteResult(
                    item=timeline_item_from_runtime_input(
                        item,
                        updated_seq=0,
                        now=now,
                        order_seq=item.orderSeq,
                    ),
                    changed=False,
                )
            unchanged = existing is not None and timeline_item_state_is_unchanged(
                existing, item
            )
            if unchanged and source_observed_at is None:
                return TimelineItemWriteResult(item=existing, changed=False)
            async with self._engine.begin() as conn:
                await update_source_observed_at(
                    conn,
                    session_id=session_id,
                    source_observed_at=source_observed_at,
                )
                if unchanged:
                    result = existing
                else:
                    updated_seq = await self._bump_session(
                        conn,
                        session_id,
                        mark_read=mark_read_on_change,
                    )
                    order_seq = await self._live_order_seq_for_upsert(
                        conn,
                        session_id,
                        existing,
                    )
                    result = timeline_item_from_runtime_input(
                        item,
                        updated_seq=updated_seq,
                        now=now,
                        existing=existing,
                        order_seq=order_seq,
                        revision=next_timeline_item_revision(item, existing),
                    )
                    await self.timeline.upsert_one(conn, result)
        return TimelineItemWriteResult(item=result, changed=not unchanged)

    async def hide_timeline_item(
        self,
        *,
        session_id: str,
        item_id: str,
    ) -> tuple[TimelineItem | None, tuple[str, ...]]:
        """Delete one item and every copy of it from the reader's view.

        The runtime owns the timeline and has no delete, so this records a local
        mark instead of removing the row: a removed row would be re-inserted by
        the next sync, since the runtime still reports the item.

        One message can be stored more than once. A client that retries a send
        the Server did not answer — a gateway timeout is the common case here —
        mints a new ``clientMessageId``, so the retry arrives as a different
        timeline item with the same role and content hash. An optimistic bubble
        can also be deleted before the runtime reports the real item id, and a
        full snapshot can re-project an old message under a fresh id. Hiding only
        the item the reader tapped left the copy on screen, which reads as
        "deleting does nothing". Every copy in every session of the runtime
        thread is therefore hidden together, and the returned id list lets the
        API tell every open client to drop them.
        """
        async with self._timeline_lock(session_id):
            return await self._set_timeline_item_hidden(
                session_id=session_id,
                item_id=item_id,
                hidden=True,
            )

    async def unhide_timeline_item(
        self,
        *,
        session_id: str,
        item_id: str,
    ) -> TimelineItem | None:
        """Restore an item the reader previously deleted."""

        async with self._timeline_lock(session_id):
            target, _ = await self._set_timeline_item_hidden(
                session_id=session_id,
                item_id=item_id,
                hidden=False,
            )
            return target

    async def _set_timeline_item_hidden(
        self,
        *,
        session_id: str,
        item_id: str,
        hidden: bool,
    ) -> tuple[TimelineItem | None, tuple[str, ...]]:
        target = await self.timeline.read_one(session_id, item_id)
        client_message_id = (
            target.source.clientMessageId if target is not None else None
        ) or optimistic_client_message_id(item_id)
        role = target.role if target is not None else None
        content_hash = target.contentHash if target is not None else None
        session_ids = await self.timeline.thread_session_ids(session_id)
        if session_id not in session_ids:
            session_ids.append(session_id)
        pairs: set[tuple[str, str]] = {(session_id, item_id)}
        for candidate_session in session_ids:
            pairs.update(
                (candidate_session, matched_id)
                for matched_id in await self.timeline.matching_item_ids(
                    candidate_session,
                    item_id=item_id,
                    client_message_id=client_message_id,
                    role=role,
                    content_hash=content_hash,
                )
            )
        removed: list[str] = []
        for candidate_session, matched_id in sorted(pairs):
            await self.timeline.set_hidden(
                candidate_session,
                matched_id,
                hidden=hidden,
            )
            if matched_id not in removed:
                removed.append(matched_id)
        return (
            await self.timeline.read_one(session_id, item_id),
            tuple(removed),
        )

    async def list_timeline_since(
        self,
        *,
        session_id: str,
        after_seq: int,
        limit: int,
    ) -> tuple[list[TimelineItem], bool]:
        return await self.timeline.list_since(
            session_id,
            after_seq=after_seq,
            limit=limit,
        )

    async def get_timeline_reset_seq(self, session_id: str) -> int:
        async with self._engine.connect() as conn:
            row = (
                await conn.execute(
                    select(sessions_t.c.timeline_reset_seq).where(
                        sessions_t.c.id == session_id
                    )
                )
            ).first()
        if row is None:
            raise KeyError(session_id)
        return int(row.timeline_reset_seq or 0)

    async def list_timeline_latest(
        self,
        *,
        session_id: str,
        limit: int,
    ) -> tuple[list[TimelineItem], bool]:
        return await self.timeline.list_latest(session_id, limit=limit)

    async def list_timeline_before_order_seq(
        self,
        *,
        session_id: str,
        before_order_seq: int,
        limit: int,
    ) -> tuple[list[TimelineItem], bool]:
        return await self.timeline.list_before_order_seq(
            session_id,
            before_order_seq=before_order_seq,
            limit=limit,
        )

    @session_revision_fenced
    async def record_session_turn_end(
        self,
        *,
        session_id: str,
        source_observed_at: str | None = None,
        mark_read_on_change: bool = False,
    ) -> SessionView:
        async with self._timeline_lock(session_id):
            async with self._engine.begin() as conn:
                await update_source_observed_at(
                    conn,
                    session_id=session_id,
                    source_observed_at=source_observed_at,
                )
                updated_seq = await self._bump_session(
                    conn,
                    session_id,
                    mark_read=mark_read_on_change,
                )
                await conn.execute(
                    update(sessions_t)
                    .where(sessions_t.c.id == session_id)
                    .values(latest_turn_end_seq=updated_seq)
                )
        return await self.get_session(session_id)

    @asynccontextmanager
    async def timeline_writer_lock(self, session_id: str) -> AsyncIterator[None]:
        async with self._timeline_lock(session_id):
            yield

    async def _update_source_observed_at(
        self,
        *,
        session_id: str,
        source_observed_at: str | None,
    ) -> None:
        if source_observed_at is None:
            return
        async with self._engine.begin() as conn:
            await update_source_observed_at(
                conn,
                session_id=session_id,
                source_observed_at=source_observed_at,
            )

    async def _bump_session(
        self,
        conn: AsyncConnection,
        session_id: str,
        *,
        mark_read: bool = False,
    ) -> int:
        return await self._reserve_session_revisions(
            conn,
            session_id,
            count=1,
            mark_read=mark_read,
        )

    async def _reserve_session_revisions(
        self,
        conn: AsyncConnection,
        session_id: str,
        *,
        count: int,
        mark_read: bool = False,
    ) -> int:
        """Reserve a consecutive revision range with one session update."""

        if count <= 0:
            raise ValueError("timeline revision count must be positive")
        current = (
            await conn.execute(
                select(
                    sessions_t.c.seq,
                    sessions_t.c.seq_allocated_high,
                )
                .where(sessions_t.c.id == session_id)
                .with_for_update()
            )
        ).first()
        if current is None:
            raise KeyError(session_id)
        current_seq = int(current.seq)
        expected_high = int(current.seq_allocated_high)
        allocated_floor = max(current_seq, expected_high)
        if allocated_floor > PROTOCOL_MAX_REVISION - count:
            raise OverflowError("session revision exceeds the protocol limit")

        # Retire the active Redis lease only after this transaction owns the
        # session row. If the Redis lock is replaced before sealing, the guard
        # fails and this transaction cannot publish a stale durable revision.
        # If replacement happens after sealing, the next allocator must wait on
        # this row before it can lease a higher range.
        await self.seal_session_revision_range(session_id, allocated_floor)
        next_seq = allocated_floor + count
        values: dict[str, Any] = {
            "seq": next_seq,
            "updated_seq": next_seq,
            "updated_at": utc_now(),
            "seq_allocated_high": next_seq,
        }
        if mark_read:
            values["last_read_seq"] = case(
                (
                    sessions_t.c.latest_turn_end_seq <= sessions_t.c.last_read_seq,
                    next_seq,
                ),
                else_=sessions_t.c.last_read_seq,
            )
        row = (
            await conn.execute(
                update(sessions_t)
                .where(
                    sessions_t.c.id == session_id,
                    sessions_t.c.seq_allocated_high == expected_high,
                )
                .values(**values)
                .returning(sessions_t.c.seq)
            )
        ).first()
        if row is None:
            raise RuntimeError("session revision allocation fence changed")
        return int(row.seq) - count + 1

    async def _max_timeline_order_seq(
        self,
        conn: AsyncConnection,
        session_id: str,
    ) -> int:
        row = (
            await conn.execute(
                select(func.max(timeline_items_t.c.order_seq)).where(
                    timeline_items_t.c.session_id == session_id
                )
            )
        ).first()
        return int(row[0] or 0) if row is not None else 0

    async def _live_order_seq_for_upsert(
        self,
        conn: AsyncConnection,
        session_id: str,
        existing: TimelineItem | None,
    ) -> int:
        if existing is not None:
            return existing.orderSeq
        return await self._max_timeline_order_seq(conn, session_id) + 1

    @asynccontextmanager
    async def _timeline_lock(self, session_id: str) -> AsyncIterator[None]:
        """Serialize concurrent writers for one session timeline."""

        if self.backend == SQLITE_BACKEND:
            lock = await self.timeline_lock(session_id)
            async with lock:
                yield
            return

        lock_key = session_timeline_lock_key(session_id)
        async with self._engine.connect() as conn:
            await conn.execute(text("SELECT pg_advisory_lock(:k)"), {"k": lock_key})
            try:
                yield
            finally:
                try:
                    await conn.execute(
                        text("SELECT pg_advisory_unlock(:k)"),
                        {"k": lock_key},
                    )
                except Exception:  # noqa: BLE001, S110
                    pass


async def update_source_observed_at(
    conn: AsyncConnection,
    *,
    session_id: str,
    source_observed_at: str | None,
) -> None:
    if source_observed_at is None:
        return
    await conn.execute(
        update(sessions_t)
        .where(sessions_t.c.id == session_id)
        .values(source_observed_at=source_observed_at)
    )


def session_timeline_lock_key(session_id: str) -> int:
    """Hash a session ID into a signed 64-bit PostgreSQL advisory lock key."""

    digest = hashlib.sha256(session_id.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big", signed=True)

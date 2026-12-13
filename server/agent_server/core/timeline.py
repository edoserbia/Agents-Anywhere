from __future__ import annotations

from dataclasses import dataclass

from agent_server.core.models import TimelineItem, TimelineItemIn

# Deleting an optimistic bubble happens before the runtime has projected the
# message, so the only identity the Server has is the client-generated message
# id carried by ``optimistic-message:<id>`` and, once the runtime reports it, by
# ``TimelineSource.clientMessageId``. The same message can also be re-projected
# under a fresh item id by a later snapshot. Deletions therefore remember more
# than the item id: a client-message key and a content fingerprint, both scoped
# to the runtime thread. They live in ``timeline_thread_hides.item_id`` as
# synthetic keys, so no schema change is needed.
OPTIMISTIC_ITEM_PREFIX = "optimistic-message:"
CLIENT_MESSAGE_HIDE_PREFIX = "client-message:"
CONTENT_HIDE_PREFIX = "content:"


def optimistic_client_message_id(item_id: str) -> str | None:
    """Return the client message id behind an optimistic timeline item id."""

    if not item_id.startswith(OPTIMISTIC_ITEM_PREFIX):
        return None
    value = item_id[len(OPTIMISTIC_ITEM_PREFIX) :].strip()
    return value or None


def client_message_hide_key(client_message_id: str) -> str:
    return f"{CLIENT_MESSAGE_HIDE_PREFIX}{client_message_id}"


def content_hide_key(
    role: str,
    content_hash: str,
    created_at: str | None = None,
) -> str:
    """Fingerprint one message, optionally pinned to its creation time.

    The pinned key distinguishes a re-projection of the deleted message from a
    later, legitimately repeated message with identical text. The unpinned key
    is only used for non-user messages, where the current projection does not
    preserve a stable timestamp.
    """

    if created_at:
        return f"{CONTENT_HIDE_PREFIX}{role}:{content_hash}:{created_at}"
    return f"{CONTENT_HIDE_PREFIX}{role}:{content_hash}"


def timeline_item_deletion_keys(item: TimelineItem | TimelineItemIn) -> set[str]:
    """Every key that identifies this message for deletion purposes."""

    keys = {item.id}
    client_message_id = item.source.clientMessageId or optimistic_client_message_id(
        item.id
    )
    if client_message_id:
        keys.add(client_message_hide_key(client_message_id))
    if item.role and item.contentHash:
        if item.createdAt:
            keys.add(
                content_hide_key(item.role, item.contentHash, item.createdAt)
            )
        if item.role != "user":
            keys.add(content_hide_key(item.role, item.contentHash))
    return keys


@dataclass(frozen=True, slots=True)
class TimelineItemWriteResult:
    item: TimelineItem
    changed: bool


@dataclass(frozen=True, slots=True)
class TimelineBatchWriteResult:
    items: tuple[TimelineItem, ...]
    changed: bool


def timeline_item_state_is_unchanged(
    existing: TimelineItem,
    incoming: TimelineItemIn,
) -> bool:
    """Compare the Runtime-owned state identity for one stable item ID."""

    return existing.contentHash == incoming.contentHash


def timeline_item_from_runtime_input(
    item: TimelineItemIn,
    *,
    updated_seq: int,
    now: str,
    existing: TimelineItem | None = None,
    order_seq: int | None = None,
    revision: int | None = None,
) -> TimelineItem:
    # ``dict(item)`` is a shallow field copy, so the (potentially large)
    # ``content`` payload is carried by reference.  ``model_dump()`` deep-copies
    # it, which made this normalization one of the most expensive steps of the
    # streaming hot path.
    data = dict(item)
    data["updatedSeq"] = updated_seq
    if order_seq is not None:
        data["orderSeq"] = order_seq
    if revision is not None:
        data["revision"] = revision
    data["createdAt"] = item.createdAt or (existing.createdAt if existing else now)
    data["updatedAt"] = item.updatedAt or now
    return TimelineItem.model_validate(data)


def latest_timeline_items_by_id(
    items: list[TimelineItemIn],
) -> dict[str, TimelineItemIn]:
    """Keep the last Runtime value when one batch repeats an item ID."""

    return {item.id: item for item in items}


def timeline_snapshot_is_unchanged(
    current_by_id: dict[str, TimelineItem],
    incoming_by_id: dict[str, TimelineItemIn],
) -> bool:
    if set(current_by_id) != set(incoming_by_id):
        return False
    return all(
        timeline_item_state_is_unchanged(current_by_id[item_id], incoming)
        and current_by_id[item_id].orderSeq == incoming.orderSeq
        for item_id, incoming in incoming_by_id.items()
    )


def timeline_item_from_snapshot(
    *,
    item: TimelineItemIn,
    existing: TimelineItem | None,
    updated_seq: int,
    now: str,
) -> TimelineItem:
    if (
        existing is not None
        and timeline_item_state_is_unchanged(existing, item)
        and existing.orderSeq == item.orderSeq
    ):
        return existing
    return timeline_item_from_runtime_input(
        item,
        updated_seq=updated_seq,
        now=now,
        existing=existing,
        revision=next_timeline_item_revision(item, existing),
    )


def next_timeline_item_revision(
    item: TimelineItemIn,
    existing: TimelineItem | None,
) -> int:
    if existing is None:
        return item.revision
    return max(item.revision, existing.revision + 1)

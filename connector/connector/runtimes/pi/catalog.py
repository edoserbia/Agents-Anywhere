from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from connector.runtime_protocol import RuntimeModelItem, RuntimeReasoningItem
from connector.server.protocol import protocol_selection_id

LEVELS = ("off", "minimal", "low", "medium", "high", "xhigh", "max")


def model_key(model: Mapping[str, Any]) -> tuple[str, str] | None:
    provider, model_id = model.get("provider"), model.get("id")
    if (
        isinstance(provider, str)
        and provider
        and isinstance(model_id, str)
        and model_id
    ):
        return provider, model_id
    return None


def selection_id(key: tuple[str, str], level: str | None = None) -> str:
    return protocol_selection_id(
        "pi", "model", {"provider": key[0], "model": key[1], "level": level}
    )


def catalog_item(
    model: Mapping[str, Any], default: tuple[str, str] | None
) -> RuntimeModelItem | None:
    key = model_key(model)
    if key is None:
        return None
    provider, model_id = key
    mapping = model.get("thinkingLevelMap")
    mapping = mapping if isinstance(mapping, dict) else {}
    levels = (
        level
        for level in LEVELS
        if model.get("reasoning") is True
        and (
            isinstance(mapping.get(level), str)
            or (level not in mapping and level not in {"xhigh", "max"})
        )
    )
    return RuntimeModelItem(
        id=f"{provider}/{model_id}",
        title=f"{model.get('name') or model_id} · {provider}",
        selection_id=selection_id(key),
        reasoning_items=tuple(
            RuntimeReasoningItem(
                id=level,
                title=level.capitalize(),
                selection_id=selection_id(key, level),
            )
            for level in levels
        ),
        metadata={
            "providerID": provider,
            "providerName": provider,
            "modelID": model_id,
            "isDefault": key == default,
        },
    )


def resolve_selection(
    models: list[Any],
    selected: str,
) -> tuple[tuple[str, str], str | None] | None:
    for model in models:
        if not isinstance(model, dict) or (key := model_key(model)) is None:
            continue
        if selection_id(key) == selected:
            return key, None
        if model.get("reasoning") is True:
            for level in LEVELS:
                if selection_id(key, level) == selected:
                    return key, level
    return None

"""Small strict JSON decoding primitives for public artifacts and model output."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import cast


def decode_json(text: str) -> object:
    """Reject duplicate keys and non-finite values before typed validation."""

    def pairs(items: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in items:
            if key in result:
                raise ValueError("Duplicate JSON key")
            result[key] = value
        return result

    def constant(value: str) -> object:
        raise ValueError("Non-finite JSON number")

    value: object = json.loads(text, object_pairs_hook=pairs, parse_constant=constant)
    return value


def json_object(label: str, value: object) -> Mapping[str, object]:
    if not isinstance(value, Mapping) or not all(isinstance(key, str) for key in value):
        raise TypeError(f"{label} must be an object with string keys")
    return cast(Mapping[str, object], value)


def json_array(label: str, value: object) -> list[object]:
    if not isinstance(value, list):
        raise TypeError(f"{label} must be an array")
    return value


def json_string(label: str, value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise TypeError(f"{label} must be a non-empty string")
    return value


def json_strings(label: str, value: object) -> tuple[str, ...]:
    return tuple(json_string(label, item) for item in json_array(label, value))


def require_exact_keys(
    label: str,
    payload: Mapping[str, object],
    required: set[str],
) -> None:
    missing = sorted(required - set(payload))
    unknown = sorted(set(payload) - required)
    if missing or unknown:
        details = []
        if missing:
            details.append(f"missing {', '.join(missing)}")
        if unknown:
            details.append(f"unknown {', '.join(unknown)}")
        raise ValueError(f"Invalid {label} keys: {'; '.join(details)}")


__all__ = [
    "decode_json",
    "json_array",
    "json_object",
    "json_string",
    "json_strings",
    "require_exact_keys",
]

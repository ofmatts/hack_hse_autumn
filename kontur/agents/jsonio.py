"""Strict model JSON: no duplicate fields, nonfinite numbers or surrounding prose."""

import json

from kontur.contracts import DomainError


def invalid(path: str = "/") -> None:
    raise DomainError("INVALID_OUTPUT", "Invalid structured model output", path)


def _pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            invalid()
        result[key] = value
    return result


def _constant(value):
    invalid()


def load_object(raw: str, *, max_bytes: int = 2_000_000) -> dict:
    if not isinstance(raw, str):
        invalid()
    try:
        if len(raw.encode("utf-8")) > max_bytes:
            raise DomainError("OUTPUT_LIMIT", "Model response exceeds the byte limit")
        value = json.loads(raw, object_pairs_hook=_pairs, parse_constant=_constant)
    except ValueError, RecursionError, UnicodeError:
        invalid()
    if type(value) is not dict:
        invalid()
    return value


def fields(value: object, required: set[str], *, optional: set[str] = frozenset(), path="/"):
    if (
        type(value) is not dict
        or not required <= value.keys()
        or value.keys() - required - optional
    ):
        invalid(path)


def text(value: object, *, limit: int, path="/") -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        invalid(path)
    try:
        value.encode("utf-8")
    except UnicodeError:
        invalid(path)
    if "\x00" in value:
        invalid(path)
    return value.strip()


def array(value: object, *, minimum=0, maximum=1024, path="/") -> list:
    if type(value) is not list or not minimum <= len(value) <= maximum:
        invalid(path)
    return value


def input_size(payload: dict, system: str, maximum: int) -> int:
    try:
        size = len(system) + len(json.dumps(payload, ensure_ascii=False, allow_nan=False))
    except TypeError, ValueError, UnicodeError:
        raise DomainError("INVALID_INPUT", "Invalid model input") from None
    if size > maximum:
        raise DomainError("CONTEXT_LIMIT", "Model input exceeds the character budget")
    return size

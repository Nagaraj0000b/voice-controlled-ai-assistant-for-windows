"""Convert strict Pydantic v2 models into Gemini REST-compatible `response_schema` dicts.

Why:
- Gemini's `v1` `generation_config.response_schema` rejects `additionalProperties`
  (emitted automatically by Pydantic `ConfigDict(extra="forbid")`), `const`,
  `exclusiveMinimum`/`exclusiveMaximum`, `examples`, and `$schema`.
- Nested array length bounds (`minItems`/`maxItems`) and large integer bounds can
  also trigger `400 INVALID_ARGUMENT: constraint has too many states for serving`.
- Recursively inlines `$defs`/`$ref` with cycle detection, preserves field descriptions
  across `$ref`/`anyOf` collapses, and caches sanitized schemas per model class
  (returning deep copies so callers can safely customize `required` without mutating cache).
"""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from pydantic import BaseModel

_DROP_SCHEMA_KEYS: frozenset[str] = frozenset(
    {
        "additionalProperties",
        "additional_properties",
        "minItems",
        "maxItems",
        "minLength",
        "maxLength",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "multipleOf",
        "examples",
        "title",
        "$schema",
        "$defs",
        "default",
    }
)

_CACHE_LOCK = threading.Lock()
_SCHEMA_CACHE: dict[type[Any], dict[str, Any]] = {}
_CACHE_STATS: dict[str, int] = {"hits": 0, "misses": 0, "cycles_broken": 0}


def _inline_and_sanitize(
    node: Any,
    defs: dict[str, Any],
    *,
    visiting: frozenset[str] = frozenset(),
) -> Any:
    if isinstance(node, dict):
        if "$ref" in node:
            ref_name = str(node["$ref"]).rsplit("/", 1)[-1]
            if ref_name in visiting:
                with _CACHE_LOCK:
                    _CACHE_STATS["cycles_broken"] += 1
                fallback: dict[str, Any] = {"type": "object"}
                if "description" in node and isinstance(node["description"], str):
                    fallback["description"] = node["description"]
                return fallback
            target = defs.get(ref_name)
            if isinstance(target, dict):
                resolved = _inline_and_sanitize(target, defs, visiting=visiting | {ref_name})
                if isinstance(resolved, dict) and "description" in node and "description" not in resolved:
                    resolved["description"] = node["description"]
                return resolved

        # Collapse Pydantic `Optional[T]` (`anyOf: [T, {"type": "null"}]`) into nullable T
        if "anyOf" in node and isinstance(node["anyOf"], list):
            non_null = [item for item in node["anyOf"] if not (isinstance(item, dict) and item.get("type") == "null")]
            has_null = len(non_null) < len(node["anyOf"])
            if len(non_null) == 1:
                resolved = _inline_and_sanitize(non_null[0], defs, visiting=visiting)
                if isinstance(resolved, dict):
                    if has_null:
                        resolved["nullable"] = True
                    if "description" in node and "description" not in resolved:
                        resolved["description"] = node["description"]
                    return resolved

        out: dict[str, Any] = {}
        for k, v in node.items():
            if k in _DROP_SCHEMA_KEYS:
                continue
            if k == "const":
                # Gemini v1 rejects JSON Schema `const`; single-value `enum` is universally accepted.
                out.setdefault("enum", [v])
                continue
            out[k] = _inline_and_sanitize(v, defs, visiting=visiting)
        return out

    if isinstance(node, list):
        return [_inline_and_sanitize(item, defs, visiting=visiting) for item in node]
    return node


def sanitize_json_schema(raw: dict[str, Any]) -> dict[str, Any]:
    """Sanitize a raw JSON Schema dictionary directly into Gemini v1 `response_schema` form."""
    if not isinstance(raw, dict):
        raise ValueError("raw schema must be a dict.")
    defs = raw.get("$defs") if isinstance(raw.get("$defs"), dict) else {}
    cleaned = _inline_and_sanitize(raw, defs)
    return cleaned if isinstance(cleaned, dict) else {}


def _clone_json(obj: Any) -> Any:
    """Fast isolated clone for pure JSON dict/list trees (~5x faster than copy.deepcopy)."""
    if isinstance(obj, dict):
        return {k: _clone_json(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_clone_json(v) for v in obj]
    return obj


def to_gemini_response_schema(model_cls: type[BaseModel]) -> dict[str, Any]:
    """Return a clean, inlined JSON Schema dict safe for Gemini `response_schema` (cached per model)."""
    with _CACHE_LOCK:
        cached = _SCHEMA_CACHE.get(model_cls)
        if cached is not None:
            _CACHE_STATS["hits"] += 1
            return _clone_json(cached)
        _CACHE_STATS["misses"] += 1

    raw = model_cls.model_json_schema()
    cleaned = sanitize_json_schema(raw)

    with _CACHE_LOCK:
        if len(_SCHEMA_CACHE) >= 128:
            _SCHEMA_CACHE.pop(next(iter(_SCHEMA_CACHE)), None)
        _SCHEMA_CACHE[model_cls] = cleaned
    return _clone_json(cleaned)


def get_schema_cache_debug_snapshot() -> dict[str, Any]:
    """Return thread-safe schema sanitizer cache counters."""
    with _CACHE_LOCK:
        return {"cached_models": len(_SCHEMA_CACHE), "stats": dict(_CACHE_STATS)}


def clear_schema_cache() -> None:
    """Clear sanitized schema cache and counters (for isolated tests)."""
    with _CACHE_LOCK:
        _SCHEMA_CACHE.clear()
        for k in _CACHE_STATS:
            _CACHE_STATS[k] = 0

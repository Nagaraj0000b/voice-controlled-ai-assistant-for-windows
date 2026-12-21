"""Convert strict Pydantic v2 models into Gemini REST-compatible `response_schema` dicts.

Why:
- Gemini's `v1` `generation_config.response_schema` rejects `additionalProperties`
  (emitted automatically by Pydantic `ConfigDict(extra="forbid")`).
- Nested array length bounds (`minItems`/`maxItems`) and large integer bounds can
  also trigger `400 INVALID_ARGUMENT: constraint has too many states for serving`.
- This helper recursively inlines `$defs`/`$ref` and strips unsupported/state-heavy
  keys while callers keep full strict `model_cls.model_validate(...)` validation
  client-side on every response.
"""

from __future__ import annotations

from typing import Any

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
        "title",
        "$defs",
        "default",
    }
)


def _inline_and_sanitize(node: Any, defs: dict[str, Any]) -> Any:
    if isinstance(node, dict):
        if "$ref" in node:
            ref_name = str(node["$ref"]).rsplit("/", 1)[-1]
            target = defs.get(ref_name)
            if isinstance(target, dict):
                return _inline_and_sanitize(target, defs)
        # Collapse Pydantic `Optional[T]` (`anyOf: [T, {"type": "null"}]`) into nullable T
        if "anyOf" in node and isinstance(node["anyOf"], list):
            non_null = [item for item in node["anyOf"] if not (isinstance(item, dict) and item.get("type") == "null")]
            has_null = len(non_null) < len(node["anyOf"])
            if len(non_null) == 1:
                resolved = _inline_and_sanitize(non_null[0], defs)
                if isinstance(resolved, dict):
                    if has_null:
                        resolved["nullable"] = True
                    return resolved
        return {
            k: _inline_and_sanitize(v, defs)
            for k, v in node.items()
            if k not in _DROP_SCHEMA_KEYS
        }
    if isinstance(node, list):
        return [_inline_and_sanitize(item, defs) for item in node]
    return node


def to_gemini_response_schema(model_cls: type[BaseModel]) -> dict[str, Any]:
    """Return a clean, inlined JSON Schema dict safe for Gemini `response_schema`."""
    raw = model_cls.model_json_schema()
    defs = raw.get("$defs") if isinstance(raw.get("$defs"), dict) else {}
    cleaned = _inline_and_sanitize(raw, defs)
    return cleaned if isinstance(cleaned, dict) else {}

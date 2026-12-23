"""Paging and size rules for generated reads: refuse oversized limits, slice unpaged lists locally, say how to get the rest."""
import json
from typing import Any

from . import generated
from .generated_ops import MAX_LIMIT


def _has_marker(o: Any) -> bool:
    """True when the rendered reply was cut: an omitted-items marker anywhere, or the size-cap wrapper."""
    if isinstance(o, dict):
        if o.get("truncated") is True and "partial" in o:
            return True
        return "_truncated" in o or any(_has_marker(v) for v in o.values())
    if isinstance(o, list):
        return any(_has_marker(v) for v in o)
    return False


def _rows(data: Any) -> tuple[Any, str | None, list | None]:
    """The list of a reply: the reply itself, or the only list value of an object."""
    if isinstance(data, list):
        return None, None, data
    if isinstance(data, dict):
        lists = [k for k, v in data.items() if isinstance(v, list)]
        if len(lists) == 1:
            return data, lists[0], data[lists[0]]
    return None, None, None


async def guard(op: dict, kw: dict, client: Any) -> str | None:
    """Runs before any vendor call: a limit outside 1..MAX_LIMIT is refused, never passed upstream."""
    v = kw.get("limit")
    if v is not None and not 1 <= v <= MAX_LIMIT:
        return generated.error_envelope("invalid_argument", f"limit must be between 1 and {MAX_LIMIT}; nothing was requested.")
    off = kw.get("offset")
    if off is not None and off < 0:
        return generated.error_envelope("invalid_argument", "offset must be 0 or more; nothing was requested.")
    return None


def shape(op: dict, kw: dict, data: Any) -> str | None:
    """Vendor paging hook for generated.register(shape=...): None keeps the default rendering."""
    if op["name"] in generated.SECRET_TOOLS:
        return None  # rendered whole by the default path
    local = {p["py"] for p in op["params"] if p.get("local")}
    note = ""
    skip = 0
    if {"limit", "offset"} <= local:
        holder, key, rows = _rows(data)
        if rows is not None:
            skip = max(int(kw.get("offset") or 0), 0)
            n = min(min(max(int(kw.get("limit") or MAX_LIMIT), 1), MAX_LIMIT), max(len(rows) - skip, 0))
            while True:
                part = rows[skip:skip + n]
                view = part if holder is None else {**holder, key: part}
                text = generated.render(view)
                if not _has_marker(json.loads(text)) or n <= 1:
                    break
                n = max(n // 2, 1)
            if skip + n < len(rows):
                note = f"{len(rows) - skip - n} more items remain: call again with offset={skip + n} (same other arguments)."
            data = view
    text = generated.render(data)
    parsed = json.loads(text)
    hints = [note] if note else []
    if _has_marker(parsed) and not note:
        hints.append("This output was cut to fit the size cap; narrow it with the filters this tool offers.")
    if not hints:
        return text if skip else None
    hint = " ".join(hints)
    if isinstance(parsed, dict) and parsed.get("truncated") is True and "partial" in parsed:
        return json.dumps({**parsed, "next_page": hint}, ensure_ascii=False)
    body = {**parsed, "next_page": hint} if isinstance(parsed, dict) else {"data": parsed, "next_page": hint}
    return json.dumps(body, ensure_ascii=False, separators=(",", ":"))

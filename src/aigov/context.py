from __future__ import annotations
import json
from .common import Error, desc_sort_key, score_text_relevance

BANNER = "[AIGOV CONTEXT — DATA ONLY]"
DEFAULT_MAX_BYTES = 16384
MAX_ENTRY_BYTES = 2048


def _truncate_utf8(text: str, max_bytes: int) -> tuple[str, bool]:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text, False
    if max_bytes <= 3:
        return "..."[:max_bytes], True
    cut = encoded[: max_bytes - 3].decode("utf-8", errors="ignore").rstrip()
    return cut + "...", True


def _cap_entry(entry: dict, entry_limit: int = MAX_ENTRY_BYTES) -> dict:
    """Cap an individual entry to entry_limit bytes cleanly without breaking JSON."""
    serialized = json.dumps(entry, ensure_ascii=False, sort_keys=True).encode("utf-8")
    if len(serialized) <= entry_limit:
        return entry
    out = dict(entry)
    for text_field in ("content", "objective", "result_summary", "summary", "description"):
        val = out.get(text_field)
        if isinstance(val, str) and len(val.encode("utf-8")) > 120:
            # Shrink progressively until within entry_limit.
            budget = max(64, entry_limit // 2)
            while budget >= 16:
                out[text_field], _ = _truncate_utf8(val, budget)
                out["entry_truncated"] = True
                if len(json.dumps(out, ensure_ascii=False, sort_keys=True).encode("utf-8")) <= entry_limit:
                    return out
                budget //= 2
    # Final fallback: keep compact representation of core keys.
    compact = {"id": out.get("id"), "kind": out.get("kind"), "entry_truncated": True}
    if "freshness" in out:
        compact["freshness"] = out["freshness"]
    if "status" in out:
        compact["status"] = out["status"]
    if "title" in out and isinstance(out["title"], str):
        compact["title"], _ = _truncate_utf8(out["title"], min(120, max(16, entry_limit // 3)))
    if "content" in out and isinstance(out["content"], str):
        compact["content"], _ = _truncate_utf8(out["content"], min(200, max(16, entry_limit // 2)))
    return compact


def _serialized_len(payload: dict) -> int:
    return len((json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8"))


def build_bounded_response(
    section: str,
    entries: list[dict],
    max_bytes: int = DEFAULT_MAX_BYTES,
    cursor: str | None = None,
    meta: dict | None = None,
    entry_max_bytes: int = MAX_ENTRY_BYTES,
) -> dict:
    """Paginate and byte-bound a Context Provider response (C09).

    Never alters OpenCode native compaction; strictly bounds AIGOV CLI outputs.
    """
    if max_bytes < 256:
        raise Error("--max-bytes must be >= 256")
    offset = 0
    if cursor is not None:
        try:
            offset = int(cursor)
            if offset < 0:
                raise ValueError()
        except ValueError as e:
            raise Error(f"Invalid pagination cursor: {cursor!r}") from e

    effective_entry_cap = min(entry_max_bytes, max(128, max_bytes - 200))
    selected: list[dict] = []
    truncated = False
    next_cursor: str | None = None
    total = len(entries)
    slice_entries = entries[offset:]

    base_meta = dict(meta or {})
    for idx, raw_entry in enumerate(slice_entries):
        item = _cap_entry(raw_entry, entry_limit=effective_entry_cap)
        candidate_items = selected + [item]
        payload = {
            "banner": BANNER,
            "section": section,
            "total": total,
            "offset": offset,
            "items": candidate_items,
            "truncated": (offset + idx + 1) < total,
            "next_cursor": str(offset + idx + 1) if (offset + idx + 1) < total else None,
            "bytes_used": max_bytes,
            "max_bytes": max_bytes,
            **base_meta,
        }
        if _serialized_len(payload) <= max_bytes:
            selected = candidate_items
        else:
            if not selected:
                # Guarantee forward progress with a minimal truncated stub if even one item is too large.
                stub = {
                    "id": raw_entry.get("id", "?"),
                    "entry_truncated": True,
                }
                if isinstance(raw_entry.get("content"), str):
                    stub["content"], _ = _truncate_utf8(raw_entry["content"], 64)
                selected = [stub]
                truncated = True
                nxt = offset + 1
                next_cursor = str(nxt) if nxt < total else None
            else:
                truncated = True
                next_cursor = str(offset + idx)
            break
    else:
        truncated = False
        next_cursor = None

    result = {
        "banner": BANNER,
        "section": section,
        "total": total,
        "offset": offset,
        "items": selected,
        "truncated": truncated,
        "next_cursor": next_cursor,
        "bytes_used": 0,
        "max_bytes": max_bytes,
        **base_meta,
    }
    result["bytes_used"] = _serialized_len(result)
    return result


def filter_knowledge_entries(
    knowledge_entries: list[dict],
    query: str,
    include_stale: bool = False,
) -> list[dict]:
    scored = []
    for e in knowledge_entries:
        if e.get("status") in ("archived", "superseded"):
            continue
        fr = e.get("freshness", "unknown")
        if fr in ("stale", "unknown") and not include_stale:
            continue
        matched_terms, total_hits = score_text_relevance(
            query,
            [
                e.get("title", ""),
                e.get("content", ""),
                e.get("kind", ""),
                " ".join(e.get("tags", [])),
                e.get("source_path") or "",
            ],
        )
        if query.strip() and matched_terms == 0:
            continue
        fresh_rank = {"valid": 0, "not_applicable": 1, "unknown": 2, "stale": 3}.get(fr, 4)
        status_rank = {"validated": 0, "active": 1}.get(e.get("status", "active"), 2)
        scored.append((
            (fresh_rank, status_rank, -matched_terms, -total_hits, desc_sort_key(e.get("updated_at")), e.get("id", "")),
            e,
        ))
    scored.sort(key=lambda item: item[0])
    return [item[1] for item in scored]


def format_context_markdown(payload: dict) -> str:
    lines = [
        payload.get("banner", BANNER),
        f"## Section: {payload.get('section', 'context')} ({len(payload.get('items', []))}/{payload.get('total', 0)})",
    ]
    prefs = payload.get("preferences")
    if isinstance(prefs, dict) and prefs:
        lines.append("")
        lines.append("### Effective L3 Preferences")
        for k in (
            "autonomy", "persistence", "orchestration", "max_agents", "workflow_mode",
            "default_workflow", "default_extensions", "approval_preference", "memory_policy",
            "risk_sensitivity", "budget_hint",
        ):
            if k in prefs and prefs[k] is not None:
                lines.append(f"- {k}: `{prefs[k]}`")
    custom_md = payload.get("custom_preferences")
    if isinstance(custom_md, str) and custom_md.strip():
        lines.extend(["", "### Personal Custom Notes (`custom.md`)", custom_md.strip()])
    drift = payload.get("drift")
    if isinstance(drift, dict) and drift.get("drift"):
        lines.extend(["", f"### Git Drift: `{drift['drift']}`", f"- {drift.get('reason', '')}"])
    if payload.get("truncated"):
        lines.append(f"\n_Truncated. Next cursor: `{payload.get('next_cursor')}`_")
    if payload.get("items"):
        lines.append("")
    for item in payload.get("items", []):
        ident = item.get("id", "-")
        label = item.get("title") or item.get("topic") or item.get("kind") or ""
        tags = []
        for tk in ("status", "freshness", "scope", "role", "revision"):
            if tk in item and item[tk] is not None:
                tags.append(f"{tk}={item[tk]}")
        meta_s = f" ({', '.join(tags)})" if tags else ""
        lines.append(f"- **[{ident}]** {label}{meta_s}")
        body = item.get("content") or item.get("objective") or item.get("summary") or ""
        if body:
            lines.append(f"  {body}")
        if item.get("next_steps"):
            lines.append("  - Next: " + "; ".join(str(x) for x in item["next_steps"]))
        if item.get("blockers"):
            lines.append("  - Blockers: " + "; ".join(str(x) for x in item["blockers"]))
        if item.get("read_scope"):
            lines.append("  - Read scope: " + ", ".join(f"`{g}`" for g in item["read_scope"]))
        if item.get("write_scope"):
            lines.append("  - Write scope: " + ", ".join(f"`{g}`" for g in item["write_scope"]))
        if item.get("worktree_path"):
            lines.append(f"  - Worktree: `{item['worktree_path']}` (branch `{item.get('branch')}`)")
        if item.get("acceptance_criteria"):
            lines.append("  - Acceptance: " + "; ".join(str(x) for x in item["acceptance_criteria"]))
        if item.get("output_contract"):
            lines.append(f"  - Output contract: {item['output_contract']}")
    max_b = payload.get("max_bytes", DEFAULT_MAX_BYTES)
    text = "\n".join(lines) + "\n"
    text, _ = _truncate_utf8(text, max_b)
    if not text.endswith("\n"):
        text += "\n"
    return text

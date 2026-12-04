"""Skill memory — the self-accelerating flywheel. Records what failed in each
run and the fix, so future runs inject accumulated lessons into agent context.
This is the 'skill learns from past refinements' mechanism, made concrete and
LLM-free: lessons are structured, deduped, and promotable to constraints."""
from __future__ import annotations
import json, datetime, re
from pathlib import Path
from .run_store import RunStore, _atomic_write

LESSONS = "skills/lessons.jsonl"

def record_lesson(root: Path, *, phase: str, failure_code: str, fix: str, feature: str):
    root = Path(root); lp = root/LESSONS
    lp.parent.mkdir(parents=True, exist_ok=True)
    # dedupe by (phase, failure_code, fix)
    existing = []
    if lp.exists():
        existing = [json.loads(l) for l in lp.read_text().splitlines() if l.strip()]
    key = (phase, failure_code, fix)
    for e in existing:
        if (e["phase"], e["failure_code"], e["fix"]) == key:
            e["count"] += 1; e["last_seen"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
            e["features"] = sorted(set(e.get("features", [e["feature"]])) | {feature})
            _atomic_write(lp, ("\n".join(json.dumps(x) for x in existing) + "\n").encode())
            return e
    entry = {"phase": phase, "failure_code": failure_code, "fix": fix, "feature": feature,
             "count": 1, "last_seen": datetime.datetime.now(datetime.timezone.utc).isoformat()}
    existing.append(entry)
    _atomic_write(lp, ("\n".join(json.dumps(x) for x in existing) + "\n").encode())
    return entry

def lessons_for(root: Path, phase: str, min_count: int = 1) -> list[dict]:
    lp = Path(root)/LESSONS
    if not lp.exists(): return []
    rows = [json.loads(l) for l in lp.read_text().splitlines() if l.strip()]
    return sorted([r for r in rows if r["phase"] == phase and r["count"] >= min_count],
                  key=lambda r: -r["count"])

def _review_snapshot(row: dict) -> tuple | None:
    inputs = row.get("review_inputs") or {}
    hashes = tuple(inputs.get(key) for key in ("contract", "source"))
    if all(isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) for value in hashes):
        return hashes
    return None


def _review_repairs(root: Path, feature: str) -> list[tuple[dict, dict]]:
    store = RunStore(root, feature, create=False)
    if not store.receipts.resolve().is_relative_to(root.resolve()):
        return []
    reviews = [row for row in store.receipt_history(strict=True) if row.get("phase") == "review"]
    return [(before, after) for before, after in zip(reviews, reviews[1:])
            if before.get("passed") is False and after.get("passed") is True
            and after.get("findings") == []]


def verified_repairs(root: Path, lesson: dict, cache: dict) -> list[dict]:
    """Count distinct source changes under the same approved review contract."""
    proofs = {}
    for feature in sorted(set(lesson.get("features", [lesson.get("feature")]))):
        try:
            if feature not in cache:
                cache[feature] = _review_repairs(root, feature)
        except (OSError, TypeError, ValueError):
            cache[feature] = []
        for before, after in cache[feature]:
            if lesson["fix"] not in before.get("findings", []):
                continue
            start, end = _review_snapshot(before), _review_snapshot(after)
            if start and end and start[0] == end[0] and start[1] != end[1]:
                proofs.setdefault((start[1], end[1]), {
                    "feature": feature, "failed_review": before["h"], "passed_review": after["h"],
                    "contract_sha256": start[0], "before_sha256": start[1], "after_sha256": end[1],
                })
    return list(proofs.values())


def promotable_constraints(root: Path, threshold: int = 3) -> list[dict]:
    """Only independently repaired and verified failures can become constraints."""
    lp = Path(root)/LESSONS
    if not lp.exists(): return []
    rows = [json.loads(l) for l in lp.read_text().splitlines() if l.strip()]
    cache = {}
    return [{**row, "repair_evidence": proofs} for row in rows
            if len(proofs := verified_repairs(root, row, cache)) >= max(1, threshold)]

def inject_lessons_block(root: Path, phase: str) -> str:
    """Text block injected into an agent's task context for this phase."""
    ls = lessons_for(root, phase)
    if not ls: return ""
    lines = [f"## Lessons from past runs (phase: {phase})"]
    for l in ls[:8]:
        lines.append(f"- [{l['failure_code']} ×{l['count']}] {l['fix']}")
    return "\n".join(lines)

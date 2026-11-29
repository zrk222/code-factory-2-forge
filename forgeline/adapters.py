"""Wire ForgeLine as the ENTRY-POINT skill for an agent harness. The agent's
whole loop becomes: read the skill contract, run `forge status`, do the one
phase it names, run the gate command, repeat. This is the 'skill as the entire
entry point (claw.md-style executable contract)' pattern."""
from __future__ import annotations
from pathlib import Path

SKILL_CONTRACT = """# FORGE SKILL — executable contract (read first, every session)

You are operating inside a ForgeLine factory. Do NOT free-code. Follow the
state machine:

1. Run `forge status <feature>` — it tells you the current state and the ONE
   next action.
2. Do exactly that action:
   - EXPANDED gate: draft use cases into the spec; STOP for human signoff.
   - ARCHITECTED gate: write/refine the SSAT (architecture as code); STOP for signoff.
   - SCAFFOLDED: run `forge architect <feature> <ssat.yaml>` (generates signatures).
   - FILLED: implement ONLY function bodies; never change signatures; write tests.
   - REVIEWED: run `forge review <feature> <ssat.yaml>`. If it fails, read the
     `lessons_for_next` block it prints and fix — do not argue with the adversary.
   - ARCH_GATED: run `forge verify-tests <feature> <ssat.yaml>`.
   - TESTS_VERIFIED: run `forge smoke <feature>`.
   - SMOKED: run `forge ship <feature>`.
   Once bodies are filled, `forge advance <feature>` runs the gate commands that
   status names, in order, and stops at the first human gate or failure.
   Other commands status may name: `forge new <feature>` (starter SSAT + smoke
   manifest), `forge expand <feature>`, `forge gate architected <feature> <ssat>`
   (human approval), `forge fill <feature> <ssat>`, `forge arch-gate <feature> <ssat>`.
3. Between phases your context resets. The disk + `forge status` are the truth.
4. Decision logic (ordered business rules) is NEVER coded inline — it routes to
   the Harness Software Factory via the spec's decision table.

The grumpy adversary assumes your code is broken. Prove it isn't with tests
and architectural completeness. That's the job.
"""

# where each agent harness looks for its project contract file
AGENT_TARGETS = {
    "claude":   ["CLAUDE.md", ".claude/skills/forge.md"],
    "codex":    ["AGENTS.md"],
    "opencode": ["AGENTS.md", ".opencode/forge.md"],
    "cursor":   [".cursorrules", ".cursor/rules/forge.md"],
    "aider":    ["CONVENTIONS.md"],
    "gemini":   ["GEMINI.md"],
    "windsurf": [".windsurfrules"],
    "generic":  ["AGENT.md"],
}

BLOCK_START, BLOCK_END = "<!-- forge-skill:start -->", "<!-- forge-skill:end -->"


def _wire(dst: Path) -> None:
    """Keep the user's file: replace only ForgeLine's marked block, or append it when absent."""
    block = f"{BLOCK_START}\n{SKILL_CONTRACT}{BLOCK_END}\n"
    if not dst.exists():
        dst.write_text(block, encoding="utf-8")
        return
    text = dst.read_text(encoding="utf-8")
    start, end = text.find(BLOCK_START), text.find(BLOCK_END)
    if start != -1 and end > start:
        text = text[:start] + block + text[end + len(BLOCK_END):].lstrip("\n")
    elif text.strip() == SKILL_CONTRACT.strip():  # written whole by an older ForgeLine
        text = block
    else:
        text = text.rstrip("\n") + "\n\n" + block
    dst.write_text(text, encoding="utf-8")


def wire_agent(root: Path, agent: str) -> list[Path]:
    """Add the entry-point skill contract wherever the named agent reads it, never overwriting other content.
    Unknown agents fall back to AGENTS.md (the emerging cross-tool default)."""
    root = Path(root); created = []
    key = {"claude-code": "claude", "claude code": "claude"}.get(agent, agent)
    targets = AGENT_TARGETS.get(key, ["AGENTS.md"])
    for rel in targets:
        dst = root/rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        _wire(dst)
        created.append(dst)
    return created

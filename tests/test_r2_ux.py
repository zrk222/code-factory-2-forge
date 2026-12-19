"""R2 review fixes: attribution failures name the function, advance has no predictable failing step, agent files
are kept, handoff matches SpecLine and HSF, the demo works from a wheel, scoped QA cannot pass on missing modules."""
from __future__ import annotations

import json
import random
import re
import string
from pathlib import Path

import pytest

from conftest import ROOT, fill_good
from forgeline.cli import main


def _cli(capsys, *argv):
    code = 0
    try:
        main(list(argv))
    except SystemExit as exit_:
        code = exit_.code if isinstance(exit_.code, int) else 1
    captured = capsys.readouterr()
    return code, json.loads(captured.out), captured.err


def test_agent_wiring_keeps_user_content_and_is_idempotent(proj):
    from forgeline.adapters import BLOCK_START, wire_agent
    (proj / "CLAUDE.md").write_text("# Rules\nNever delete prod data.\n", encoding="utf-8")
    wire_agent(proj, "claude")
    wire_agent(proj, "claude")
    text = (proj / "CLAUDE.md").read_text(encoding="utf-8")
    assert "Never delete prod data." in text and text.count(BLOCK_START) == 1


def test_contract_names_every_command_status_can_print():
    from forgeline.adapters import SKILL_CONTRACT
    from forgeline.states import _NEXT_ACTION
    commands = {action.split(" (", 1)[0].split()[1] for action in _NEXT_ACTION.values() if action.startswith("forge ")}
    assert commands and all(f"forge {command}" in SKILL_CONTRACT for command in commands), commands


def test_attribution_failures_name_the_untested_function(tmp_path):
    from forgeline.gates.qa_audit import qa_audit
    code = tmp_path / "slices" / "invoice" / "core.py"
    code.parent.mkdir(parents=True)
    code.write_text('def settle_invoice(x):\n    """Settle."""\n    return x\n', encoding="utf-8")
    report = qa_audit(tmp_path, source_paths=[code])
    assert report.untested == ["QA_UNTESTED slices/invoice/core.py:settle_invoice - no test file mentions this name"]


def test_token_lookup_matches_the_word_boundary_regex():
    from forgeline.gates.qa_audit import _mentioned
    rng = random.Random(7)
    alphabet = string.ascii_letters + string.digits + "_ .(),:\n$é"
    text = "".join(rng.choice(alphabet) for _ in range(20000))
    names = {m for m in re.findall(r"\w+", text)} | {"".join(rng.choice("ab_") for _ in range(3)) for _ in range(200)}
    names |= {"é", "a$b", "$x", "settle_invoice"}
    for name in names:
        assert _mentioned(name, text) == bool(re.search(rf"\b{re.escape(name)}\b", text)), name


def test_scoped_qa_fails_when_a_declared_module_is_missing(tmp_path):
    from forgeline.gates.qa_audit import qa_audit
    report = qa_audit(tmp_path, source_paths=[tmp_path / "slices" / "ghost" / "core.py"])
    assert not report.passed and any("declared module missing" in path for path in report.skipped_paths)


def test_starter_names_its_function_after_the_feature(tmp_path):
    from forgeline.starter import new_feature
    new_feature(tmp_path, "billing")
    ssat = (tmp_path / "billing.ssat.yaml").read_text(encoding="utf-8")
    assert "name: run_billing" in ssat and "symbol: run_billing" in ssat
    assert "import run_billing" in (tmp_path / "smoke" / "billing.json").read_text(encoding="utf-8")


def test_advance_stops_cleanly_after_fresh_scaffolding(proj, capsys):
    from forgeline.orchestrator import Orchestrator
    from forgeline.states import State
    o = Orchestrator(proj, "notifier")
    o.store.set_state(State.EXPANDED)
    assert o.approve_architecture()["approved"]
    code, result, _ = _cli(capsys, "advance", "notifier", "--root", str(proj))
    assert code == 0 and [step["argv"][1] for step in result["steps"]] == ["architect"]
    assert "implement the bodies" in result["next_human"]


def test_a_failed_gate_prints_one_line_on_stderr(proj, capsys):
    code, result, err = _cli(capsys, "qa", "notifier", "--root", str(proj))
    assert code == 2  # missing --ssat stays a usage error with JSON on stdout
    from forgeline.cli import _failure_line
    line = _failure_line({"state": "blocked", "error": {"code": "E_X", "message": "boom", "next": "forge status x"}})
    assert line == "forge: blocked: boom | next: forge status x"


def test_qa_defaults_to_the_approved_ssat(proj, capsys):
    from forgeline.orchestrator import Orchestrator
    from forgeline.states import State
    o = Orchestrator(proj, "notifier")
    o.store.set_state(State.EXPANDED)
    assert o.approve_architecture()["approved"]
    o.architect(proj / "notifier.ssat.yaml")
    fill_good(proj)
    code, result, _ = _cli(capsys, "qa", "notifier", "--root", str(proj))
    assert "failures" in result and result["grade"] in "ABCDF"


def test_demo_asset_is_packaged():
    from importlib import resources
    assert resources.files("forgeline").joinpath("demo_assets/notifier.ssat.yaml").is_file()
    assert 'forgeline = ["demo_assets/*.yaml"]' in (ROOT / "pyproject.toml").read_text(encoding="utf-8")


SPEC = """# Spec: pay-out
Status: draft

## MUST — Functional core
### Requirements (EARS)
- When `urgent` is true, the system shall return `Page now`.

## Decision logic (factory candidates)
| # | if | then |
|---|----|------|
| 1 | urgent == true | APPROVED: Page now |
| 2 | else | DENIED: Later |
"""


def test_handoff_uses_the_slugged_goldens_directory(proj):
    pytest.importorskip("specline.handoff")
    from forgeline.orchestrator import Orchestrator
    (proj / "specs").mkdir()
    (proj / "specs" / "pay-out.md").write_text(SPEC, encoding="utf-8")
    result = Orchestrator(proj, "pay-out").handoff_decisions(Path("specs/pay-out.md"))
    assert result["state"] == "needs_goldens"
    assert Path(result["goldens"]) == proj / "goldens" / "pay_out_decisions" / "cases.jsonl"
    assert result["next_argv"][:2] == ["hsf", "goldens-draft"]
    golden = proj / "goldens" / "pay_out_decisions" / "cases.jsonl"
    golden.parent.mkdir(parents=True)
    golden.write_text("{}\n", encoding="utf-8")
    ready = Orchestrator(proj, "pay-out").handoff_decisions(Path("specs/pay-out.md"))
    assert ready["state"] == "ready_to_compile" and ready["next_argv"][:2] == ["hsf", "compile"]


def test_handoff_blocks_when_specline_cannot_name_the_hsf_workflow(proj, monkeypatch):
    specline_handoff = pytest.importorskip("specline.handoff")
    from forgeline.orchestrator import Orchestrator
    monkeypatch.delattr(specline_handoff, "workflow_id", raising=False)  # SpecLine < 0.6.0
    (proj / "specs").mkdir()
    (proj / "specs" / "pay-out.md").write_text(SPEC, encoding="utf-8")
    result = Orchestrator(proj, "pay-out").handoff_decisions(Path("specs/pay-out.md"))
    assert result["state"] == "blocked"
    assert result["error"]["code"] == "E_SPECLINE_TOO_OLD"
    assert "0.6.0" in result["error"]["message"]
    assert not (proj / "handoff").exists()


def test_factory_extra_pins_bricks_that_agree_on_the_goldens_directory():
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert 'factory = ["code-factory-1-spec>=0.6.0", "code-factory-3-compile>=0.6.1"]' in text


def test_handoff_compile_refuses_an_ungated_spec(proj, capsys):
    pytest.importorskip("specline.gates")
    (proj / "specs").mkdir()
    (proj / "specs" / "notifier.md").write_text(SPEC.replace("pay-out", "notifier"), encoding="utf-8")
    golden = proj / "goldens" / "notifier_decisions" / "cases.jsonl"
    golden.parent.mkdir(parents=True)
    golden.write_text("{}\n", encoding="utf-8")
    code, result, err = _cli(capsys, "handoff", "notifier", "specs/notifier.md", "--compile", "--root", str(proj))
    if result.get("spec_gated") is None:
        pytest.skip("installed SpecLine cannot report the spec gate")
    assert code == 1 and result["error"]["code"] == "E_HANDOFF_UNGATED" and "specline gate spec" in err


def test_a_changed_shipped_feature_names_the_change_and_a_working_next_run(proj, capsys):
    from conftest import write_smoke_manifest
    from forgeline.orchestrator import Orchestrator
    from forgeline.states import State
    o = Orchestrator(proj, "notifier")
    o.store.set_state(State.EXPANDED)
    assert o.approve_architecture()["approved"]
    o.architect(proj / "notifier.ssat.yaml")
    fill_good(proj)
    assert o.fill(proj / "notifier.ssat.yaml")["filled"]
    write_smoke_manifest(proj)
    code, shipped, _ = _cli(capsys, "advance", "notifier", "--root", str(proj))
    assert code == 0 and shipped["state"] == "shipped"
    source = proj / "slices" / "notifier" / "formatter.py"
    source.write_text(source.read_text(encoding="utf-8") + "# changed\n", encoding="utf-8")
    code, stale, _ = _cli(capsys, "verify-tests", "notifier", "notifier.ssat.yaml", "--root", str(proj))
    assert code == 1 and stale["changed"] and "notifier_v2" in stale["next"]
    (proj / "smoke" / "notifier_v2.json").write_text((proj / "smoke" / "notifier.json").read_text())
    for argv in (["expand", "notifier_v2"], ["gate", "architected", "notifier_v2", "notifier.ssat.yaml"],
                 ["architect", "notifier_v2", "notifier.ssat.yaml", "--adopt-existing"]):
        code, out, err = _cli(capsys, *argv, "--root", str(proj))
        assert code == 0, (argv, out, err)
    assert Orchestrator(proj, "notifier_v2").store.state == State.SCAFFOLDED

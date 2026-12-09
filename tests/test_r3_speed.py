"""R3: the per-file QA cache and the batched JS/TS parse change speed only, never a report."""
from __future__ import annotations

import dataclasses
import json
import shutil

import pytest

from forgeline import source_scope
from forgeline.gates.qa_audit import _cached_contribution, _file_contribution, qa_audit

TS = 'export function settleInvoice(x: number): number {\n  return x > 0 ? x : -x;\n}\n'
JS = 'export function formatEvent(e) {\n  return e && e.kind ? e.kind : "event";\n}\n'
PY = 'def settle(x):\n    """Settle."""\n    return eval(x) if x else 0\n'


def _repo(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "invoice.ts").write_text(TS, encoding="utf-8")
    (tmp_path / "src" / "events.js").write_text(JS, encoding="utf-8")
    (tmp_path / "src" / "settle.py").write_text(PY, encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_settle.py").write_text("def test_settle():\n    assert settle\n", encoding="utf-8")
    return tmp_path


def _report(root):
    """The report as printed: key order counts, so compare serialized text, not dict equality."""
    source_scope._SCRIPT_ANALYSES.clear()
    return json.dumps(dataclasses.asdict(qa_audit(root)))


def test_cold_and_warm_reports_are_identical(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    monkeypatch.setenv("FORGE_QA_CACHE", "0")
    cold = _report(root)
    assert not (root / ".forge" / "qa-cache").exists()
    monkeypatch.setenv("FORGE_QA_CACHE", "1")
    first, second, third = _report(root), _report(root), _report(root)
    assert cold == first == second == third
    assert list((root / ".forge" / "qa-cache").glob("*.json"))


def test_a_changed_file_or_test_is_never_served_stale(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    monkeypatch.setenv("FORGE_QA_CACHE", "1")
    _report(root)
    (root / "src" / "settle.py").write_text(PY.replace("eval(x)", "int(x)"), encoding="utf-8")
    (root / "tests" / "test_more.py").write_text("def test_other():\n    assert settleInvoice\n", encoding="utf-8")
    warm = _report(root)
    monkeypatch.setenv("FORGE_QA_CACHE", "0")
    assert warm == _report(root)


def test_cached_contribution_equals_a_fresh_one(tmp_path):
    root = _repo(tmp_path)
    path = root / "src" / "settle.py"
    fresh = _file_contribution(path, root)
    cache = root / ".forge" / "qa-cache"
    assert _cached_contribution(path, root, cache) == fresh
    assert json.dumps(_cached_contribution(path, root, cache)) == json.dumps(fresh)


@pytest.mark.skipif(shutil.which("node") is None, reason="node is unavailable")
@pytest.mark.parametrize("version", [None, "7.0.2"])
def test_tsx_without_supported_compiler_explains_setup(tmp_path, monkeypatch, version):
    monkeypatch.delenv("NODE_PATH", raising=False)
    if version:
        compiler = tmp_path / "node_modules" / "typescript"
        compiler.mkdir(parents=True)
        (compiler / "index.js").write_text(
            f"module.exports = {{version: '{version}', createSourceFile() {{}}}};",
            encoding="utf-8",
        )
    page = tmp_path / "page.tsx"
    page.write_text("export const Page = () => <main />;\n", encoding="utf-8")
    result = source_scope.analyze_source(page, tmp_path)
    assert result["status"] == "parser_unsupported"
    assert "npm install -D typescript@5" in result["reason"]


@pytest.mark.skipif(shutil.which("node") is None, reason="node is unavailable")
def test_batched_parse_matches_per_file_parse(tmp_path):
    root = _repo(tmp_path)
    paths = [root / "src" / "invoice.ts", root / "src" / "events.js"]
    if source_scope._typescript_module_path(shutil.which("node"), root) is None:
        pytest.skip("TypeScript compiler is not installed")
    source_scope._SCRIPT_ANALYSES.clear()
    per_file = [source_scope.analyze_source(path, root) for path in paths]
    source_scope._SCRIPT_ANALYSES.clear()
    source_scope.prime_script_analyses(paths, root)
    assert len(source_scope._SCRIPT_ANALYSES) == 2
    assert [source_scope.analyze_source(path, root) for path in paths] == per_file
    assert source_scope.script_parser_identity(paths[0], root)[1]

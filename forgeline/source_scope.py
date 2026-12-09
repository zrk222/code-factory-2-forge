"""Safe, language-aware source inventory shared by ForgeLine gates."""
from __future__ import annotations

import ast
import atexit
import copy
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path
from functools import lru_cache
from typing import Iterable


IGNORED_DIRECTORIES = frozenset({
    ".git", ".pnpm", "node_modules", ".next", ".nuxt", ".forge", ".factory",
    "ignored.factory", ".venv",
    "venv", "dist", "build", "coverage", ".cache", "cache", "out", "output",
    "target", "vendor", "__pycache__",
})
SOURCE_SUFFIXES = frozenset({".py", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts"})


def language_for(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix == ".py":
        return "python"
    if suffix in {".js", ".jsx", ".mjs", ".cjs"}:
        return "javascript"
    if suffix in {".ts", ".tsx", ".mts", ".cts"}:
        return "typescript"
    try:
        first = path.read_text(encoding="utf-8", errors="ignore").splitlines()[0]
    except (FileNotFoundError, NotADirectoryError, OSError, IndexError):
        return "unsupported"
    return "javascript" if first.startswith("#!") and "node" in first else "unsupported"


def read_text(path: Path, skipped: list[str]) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="ignore")
    except (FileNotFoundError, NotADirectoryError, OSError) as error:
        skipped.append(f"{path}: {type(error).__name__}")
        return None


def iter_source_files(
    root: Path,
    *,
    suffixes: Iterable[str] | None = None,
    paths: Iterable[Path] | None = None,
    skipped: list[str] | None = None,
) -> list[Path]:
    """Return a stable, pruned source inventory without following dependency trees."""
    root = Path(root).resolve()
    wanted = {suffix.lower() for suffix in (suffixes or SOURCE_SUFFIXES)}
    skipped = skipped if skipped is not None else []
    if paths is not None:
        result = []
        for path in paths:
            candidate = (root / path).resolve() if not Path(path).is_absolute() else Path(path).resolve()
            _append_source_candidate(candidate, root, wanted, result, skipped)
        return sorted(set(result))

    result: list[Path] = []

    def on_error(error: OSError) -> None:
        skipped.append(f"{getattr(error, 'filename', root)}: {type(error).__name__}")

    for current, dirs, names in os.walk(root, topdown=True, onerror=on_error, followlinks=False):
        try:
            dirs[:] = sorted(name for name in dirs if name not in IGNORED_DIRECTORIES)
        except (FileNotFoundError, NotADirectoryError, OSError) as error:
            skipped.append(f"{current}: {type(error).__name__}")
            continue
        for name in sorted(names):
            _append_source_candidate(Path(current) / name, root, wanted, result, skipped)
    return result


def _append_source_candidate(path: Path, root: Path, wanted: set[str], result: list[Path], skipped: list[str]) -> None:
    try:
        path.relative_to(root)
        if path.is_file() and path.suffix.lower() in wanted:
            result.append(path)
    except (FileNotFoundError, NotADirectoryError, OSError, ValueError) as error:
        skipped.append(f"{path}: {type(error).__name__}")


def declared_paths(root: Path, ssat: dict) -> list[Path]:
    """Resolve only reviewed SSAT module paths, refusing scope escape."""
    root = Path(root).resolve()
    paths: list[Path] = []
    for module in ssat.get("modules", []):
        candidate = (root / module["path"]).resolve()
        try:
            candidate.relative_to(root)
        except ValueError:
            continue
        paths.append(candidate)
    return paths


def unresolved_paths(paths: list[Path], suffixes) -> list[str]:
    """Declared modules that are missing or not a supported source file; scoped QA must not grade them as clean."""
    wanted = {suffix.lower() for suffix in suffixes}
    return [f"{path}: declared module missing or unsupported" for path in paths
            if not path.is_file() or path.suffix.lower() not in wanted]


_NODE_TYPESCRIPT_AST = r"""
const fs = require('fs');
const crypto = require('crypto');
const ts = require(process.env.FORGELINE_TYPESCRIPT_PATH || 'typescript');
const argOffset = process.argv[1] && process.argv[1].endsWith('.cjs') ? 2 : 1;
const file = process.argv[argOffset];
const mode = process.argv[argOffset + 1];
const source = fs.readFileSync(file, 'utf8');
const kind = mode === 'typescript'
  ? (file.endsWith('.tsx') ? ts.ScriptKind.TSX : ts.ScriptKind.TS)
  : (file.endsWith('.jsx') ? ts.ScriptKind.JSX : ts.ScriptKind.JS);
const tree = ts.createSourceFile(file, source, ts.ScriptTarget.Latest, true, kind);
const errors = tree.parseDiagnostics.map(d => ts.flattenDiagnosticMessageText(d.messageText, '\\n'));
const branches = new Set([
  ts.SyntaxKind.IfStatement, ts.SyntaxKind.ForStatement, ts.SyntaxKind.ForInStatement,
  ts.SyntaxKind.ForOfStatement, ts.SyntaxKind.WhileStatement, ts.SyntaxKind.DoStatement,
  ts.SyntaxKind.CaseClause, ts.SyntaxKind.CatchClause, ts.SyntaxKind.ConditionalExpression,
]);
function nameOf(node) {
  if (node.name && node.name.text) return node.name.text;
  if (node.parent && ts.isVariableDeclaration(node.parent) && node.parent.name) return node.parent.name.getText(tree);
  return '<anonymous@' + tree.getLineAndCharacterOfPosition(node.pos).line + '>';
}
function hasModifier(node, kind) {
  return Boolean(node.modifiers && node.modifiers.some(modifier => modifier.kind === kind));
}
function exportedVariable(node) {
  let current = node.parent;
  while (current && !ts.isVariableStatement(current) && current !== tree) current = current.parent;
  return Boolean(current && ts.isVariableStatement(current) && hasModifier(current, ts.SyntaxKind.ExportKeyword));
}
const exportedLocals = new Set();
for (const statement of tree.statements) {
  if (ts.isExportDeclaration(statement) && !statement.moduleSpecifier && statement.exportClause && ts.isNamedExports(statement.exportClause)) {
    for (const element of statement.exportClause.elements) exportedLocals.add((element.propertyName || element.name).text);
  }
  if (ts.isExportAssignment(statement) && !statement.isExportEquals && ts.isIdentifier(statement.expression)) {
    exportedLocals.add(statement.expression.text);
  }
}
function publicSurface(node) {
  if (ts.isFunctionDeclaration(node)) return hasModifier(node, ts.SyntaxKind.ExportKeyword) || (node.parent === tree && exportedLocals.has(nameOf(node)));
  if (ts.isArrowFunction(node) || ts.isFunctionExpression(node)) {
    const declaration = node.parent;
    const variableList = declaration && ts.isVariableDeclaration(declaration) ? declaration.parent : null;
    const statement = variableList && ts.isVariableDeclarationList(variableList) ? variableList.parent : null;
    const exportedBinding = statement && ts.isVariableStatement(statement) && statement.parent === tree
      && exportedLocals.has(declaration.name.getText(tree));
    return exportedVariable(node) || Boolean(exportedBinding);
  }
  if (ts.isMethodDeclaration(node)) {
    const owner = node.parent;
    const ownerExported = Boolean(owner && ts.isClassDeclaration(owner) && (hasModifier(owner, ts.SyntaxKind.ExportKeyword) || (owner.parent === tree && exportedLocals.has(nameOf(owner)))));
    const hidden = hasModifier(node, ts.SyntaxKind.PrivateKeyword) || hasModifier(node, ts.SyntaxKind.ProtectedKeyword);
    return ownerExported && !hidden;
  }
  return false;
}
function complexity(node) {
  let total = 1;
  function walk(n, nested) {
    if (nested && (ts.isFunctionDeclaration(n) || ts.isMethodDeclaration(n) || ts.isArrowFunction(n) || ts.isFunctionExpression(n))) return;
    if (branches.has(n.kind)) total += 1;
    if (ts.isBinaryExpression(n) && (n.operatorToken.kind === ts.SyntaxKind.AmpersandAmpersandToken || n.operatorToken.kind === ts.SyntaxKind.BarBarToken)) total += 1;
    ts.forEachChild(n, child => walk(child, true));
  }
  ts.forEachChild(node, child => walk(child, true));
  return total;
}
const functions = [];
function visit(node) {
  if (ts.isFunctionDeclaration(node) || ts.isMethodDeclaration(node) || ts.isArrowFunction(node) || ts.isFunctionExpression(node)) {
    const comments = ts.getLeadingCommentRanges(source, node.getFullStart()) || [];
    functions.push({name: nameOf(node), complexity: complexity(node), documented: comments.some(c => source.slice(c.pos, c.end).startsWith('/**')), public: publicSurface(node)});
  }
  ts.forEachChild(node, visit);
}
visit(tree);

// Only an imported Cloudflare DurableObject subclass can establish the
// receiver identity needed for the narrow native-SQLite exec exception.
function bindingContains(pattern, name) {
  if (ts.isIdentifier(pattern)) return pattern.text === name;
  if (ts.isObjectBindingPattern(pattern) || ts.isArrayBindingPattern(pattern)) {
    return pattern.elements.some(element => bindingContains(element.name, name));
  }
  return false;
}
function containsDestructuringTarget(node) {
  if (ts.isArrayLiteralExpression(node)) return true;
  if (ts.isObjectLiteralExpression(node)) return true;
  if (ts.isBinaryExpression(node) && node.operatorToken.kind === ts.SyntaxKind.EqualsToken) {
    return containsDestructuringTarget(node.left);
  }
  return false;
}
function isThisRooted(node) {
  let current = node;
  while (current && (ts.isPropertyAccessExpression(current) || ts.isElementAccessExpression(current))) {
    current = current.expression;
  }
  return Boolean(current && current.kind === ts.SyntaxKind.ThisKeyword);
}
function isClassCtxMember(member) {
  const name = member.name;
  return Boolean(name && (ts.isIdentifier(name) || ts.isStringLiteral(name)
    || ts.isNoSubstitutionTemplateLiteral(name)) && name.text === 'ctx');
}
function classHasCtxMember(classNode) {
  for (const member of classNode.members) if (isClassCtxMember(member)) return true;
  return false;
}
function isComputedClassMember(node) {
  return (ts.isPropertyDeclaration(node) || ts.isMethodDeclaration(node)
    || ts.isGetAccessorDeclaration(node) || ts.isSetAccessorDeclaration(node))
    && ts.isComputedPropertyName(node.name);
}
function isThisAssignment(node) {
  return ts.isBinaryExpression(node) && assignmentOperator(node)
    && (containsDestructuringTarget(node.left)
      || ((ts.isElementAccessExpression(node.left) || ts.isPropertyAccessExpression(node.left))
        && isThisRooted(node.left)));
}
function isMutationHelperCall(node) {
  if (!ts.isCallExpression(node)) return false;
  const methods = new Set(['defineProperty', 'defineProperties', 'setPrototypeOf', 'assign']);
  const callee = node.expression;
  return (ts.isIdentifier(callee) && methods.has(callee.text))
    || (ts.isPropertyAccessExpression(callee) && methods.has(callee.name.text));
}
function hasMutationTargetArgument(node) {
  return node.arguments.some(argument => isThisRooted(argument)
    || (ts.isIdentifier(argument) && argument.text === 'ctx'));
}
function isContextMutation(node) {
  return isComputedClassMember(node) || isThisAssignment(node)
    || (isMutationHelperCall(node) && hasMutationTargetArgument(node));
}
function computedThisWriteOrDestructure(node) {
  const pending = [node];
  while (pending.length) {
    const current = pending.pop();
    if (isContextMutation(current)) return true;
    ts.forEachChild(current, child => { pending.push(child); });
  }
  return false;
}
function topLevelBinds(name) {
  return tree.statements.some(statement => {
    if (ts.isImportDeclaration(statement)) return false;
    if (statement.name && bindingContains(statement.name, name)) return true;
    if (ts.isVariableStatement(statement)) return statement.declarationList.declarations.some(declaration =>
      bindingContains(declaration.name, name));
    return false;
  });
}
const durableObjectImports = new Set();
for (const statement of tree.statements) {
  if (!ts.isImportDeclaration(statement) || !ts.isStringLiteral(statement.moduleSpecifier)
      || statement.moduleSpecifier.text !== 'cloudflare:workers') continue;
  const clause = statement.importClause;
  const bindings = clause && clause.namedBindings;
  if (!clause || clause.isTypeOnly || !bindings || !ts.isNamedImports(bindings)) continue;
  for (const element of bindings.elements) {
    if (!element.isTypeOnly && (element.propertyName || element.name).text === 'DurableObject'
        && !topLevelBinds(element.name.text)) durableObjectImports.add(element.name.text);
  }
}
function assignmentOperator(node) {
  return node.operatorToken.kind >= ts.SyntaxKind.FirstAssignment
    && node.operatorToken.kind <= ts.SyntaxKind.LastAssignment;
}
function classHasUnprovenContextMutation(classNode) {
  return classHasCtxMember(classNode) || computedThisWriteOrDestructure(classNode);
}
function isCloudflareDurableObject(classNode) {
  // Keep imported-binding resolution simple and sound: nested declarations can
  // inherit a function parameter or local named like the imported base.
  if (classNode.parent !== tree) return false;
  const clause = classNode.heritageClauses && classNode.heritageClauses.find(item => item.token === ts.SyntaxKind.ExtendsKeyword);
  if (!clause || clause.types.length !== 1) return false;
  const base = clause.types[0].expression;
  return ts.isIdentifier(base) && durableObjectImports.has(base.text) && !classHasUnprovenContextMutation(classNode);
}
function exactSqlReceiver(node) {
  if (!ts.isPropertyAccessExpression(node) || node.name.text !== 'sql'
      || !ts.isPropertyAccessExpression(node.expression) || node.expression.name.text !== 'storage') return null;
  const base = node.expression.expression;
  return ts.isPropertyAccessExpression(base) && base.name.text === 'ctx'
    && base.expression.kind === ts.SyntaxKind.ThisKeyword ? 'this' : null;
}
function isStaticSqlMember(node) {
  if (!(ts.isMethodDeclaration(node) || ts.isPropertyDeclaration(node)
      || ts.isGetAccessorDeclaration(node) || ts.isSetAccessorDeclaration(node))) return false;
  return Boolean(node.modifiers && node.modifiers.some(modifier => modifier.kind === ts.SyntaxKind.StaticKeyword));
}
function isUnsafeSqlEnclosure(node) {
  if (ts.isFunctionDeclaration(node) || ts.isFunctionExpression(node)
      || (ts.isMethodDeclaration(node) && !ts.isClassDeclaration(node.parent))) return true;
  if (node.kind === ts.SyntaxKind.ClassStaticBlockDeclaration) return true;
  return isStaticSqlMember(node);
}
function enclosingDurableObject(call) {
  for (let current = call.parent; current; current = current.parent) {
    if (isUnsafeSqlEnclosure(current)) return null;
    if (ts.isClassDeclaration(current)) {
      if (!isCloudflareDurableObject(current)) return null;
      const receiverKind = call.expression && ts.isPropertyAccessExpression(call.expression)
        ? exactSqlReceiver(call.expression.expression) : null;
      return receiverKind === 'this' ? current : null;
    }
  }
  return null;
}
const regexpBindings = new Map();
const identifierCounts = new Map();
for (const statement of tree.statements) {
  if (!ts.isVariableStatement(statement) || statement.modifiers?.length
      || !(statement.declarationList.flags & ts.NodeFlags.Const)) continue;
  for (const declaration of statement.declarationList.declarations) {
    if (ts.isIdentifier(declaration.name) && declaration.initializer
        && declaration.initializer.kind === ts.SyntaxKind.RegularExpressionLiteral) {
      regexpBindings.set(declaration.name.text, declaration);
    }
  }
}
function countIdentifiers(node) {
  if (ts.isIdentifier(node) && regexpBindings.has(node.text)) {
    identifierCounts.set(node.text, (identifierCounts.get(node.text) ?? 0) + 1);
  }
  ts.forEachChild(node, countIdentifiers);
}
if (regexpBindings.size) countIdentifiers(tree);
const safeRegexpExecSpans = [];
function identifierSpan(node) {
  const start = tree.getLineAndCharacterOfPosition(node.getStart(tree));
  const end = tree.getLineAndCharacterOfPosition(node.end);
  return [start.line, start.character, end.line, end.character];
}
const safeSqlExecSpans = [];
const unknownSqlExecs = [];
function inspectCalls(node) {
  if (ts.isCallExpression(node) && ts.isPropertyAccessExpression(node.expression)
      && node.expression.name.text === 'exec' && ts.isIdentifier(node.expression.expression)) {
    const receiver = node.expression.expression;
    const binding = regexpBindings.get(receiver.text);
    // Require an unexported literal binding used only by this call.
    if (binding && identifierCounts.get(receiver.text) === 2 && binding.end < receiver.pos) {
      safeRegexpExecSpans.push(identifierSpan(node.expression.name));
    }
  }
  if (ts.isCallExpression(node) && ts.isPropertyAccessExpression(node.expression)
      && node.expression.name.text === 'exec' && exactSqlReceiver(node.expression.expression)
      && enclosingDurableObject(node)) {
    const query = node.arguments[0];
    const staticQuery = Boolean(query && (ts.isStringLiteral(query)
      || query.kind === ts.SyntaxKind.NoSubstitutionTemplateLiteral)
      && !node.arguments.some(argument => ts.isSpreadElement(argument)));
    const line = tree.getLineAndCharacterOfPosition(node.expression.name.getStart(tree)).line + 1;
    if (staticQuery) {
      const start = tree.getLineAndCharacterOfPosition(node.expression.name.getStart(tree));
      const end = tree.getLineAndCharacterOfPosition(node.expression.name.end);
      safeSqlExecSpans.push([start.line, start.character, end.line, end.character]);
    }
    else unknownSqlExecs.push({line, callee: node.expression.getText(tree)});
  }
  ts.forEachChild(node, inspectCalls);
}
inspectCalls(tree);
const normalizedSource = source.replace(/\r\n?/g, '\n');
const sourceSha256 = crypto.createHash('sha256').update(normalizedSource, 'utf8').digest('hex');
console.log(JSON.stringify({errors, functions, safe_sql_exec_spans: safeSqlExecSpans,
  safe_regexp_exec_spans: safeRegexpExecSpans, unknown_sql_execs: unknownSqlExecs, source_sha256: sourceSha256}));
"""


@lru_cache(maxsize=32)
def _typescript_module_path(node: str, root: Path) -> str | None:
    """Resolve a project's TypeScript compiler from the project in one Node call."""
    resolved = Path(root).resolve()
    candidates = [str(resolved), *(str(parent) for parent in resolved.parents)]
    resolver = (
        "const paths = JSON.parse(process.argv[1]); "
        "for (const p of paths) { "
        "try { process.stdout.write(require.resolve('typescript', { paths: [p] })); process.exit(0); } "
        "catch (_) {} } process.exit(1);"
    )
    try:
        completed = subprocess.run(
            [node, "-e", resolver, json.dumps(candidates)],
            cwd=resolved,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if completed.returncode == 0 and completed.stdout.strip():
        return completed.stdout.strip()
    return None


_TS_WORKER_LOCK = threading.Lock()
_TS_WORKERS: dict[tuple[str, str], "_TypeScriptAstWorker"] = {}
_TS_PARSE_CACHE: dict[tuple[str, int, int, str, str], dict] = {}
_TS_PARSE_CACHE_MAX = 256
_COMPLEXITY_RE = re.compile(r"\b(?:if|for|while|case|catch)\b|&&|\|\||\?")
_JSDOC_RE = re.compile(r"/\*\*[^*]*(?:\*(?!/)[^*]*)*\*/\s*$", re.DOTALL)


def _node_worker_script() -> str:
    # Wrap _NODE_TYPESCRIPT_AST body into a reusable line-protocol worker.
    body = _NODE_TYPESCRIPT_AST.replace(
        "const fs = require('fs');\nconst crypto = require('crypto');\nconst ts = require(process.env.FORGELINE_TYPESCRIPT_PATH || 'typescript');\n",
        "",
    ).replace(
        "const argOffset = process.argv[1] && process.argv[1].endsWith('.cjs') ? 2 : 1;\n"
        "const file = process.argv[argOffset];\n"
        "const mode = process.argv[argOffset + 1];",
        "",
    ).replace(
        "console.log(JSON.stringify({errors, functions, safe_sql_exec_spans: safeSqlExecSpans,\n"
        "  safe_regexp_exec_spans: safeRegexpExecSpans, unknown_sql_execs: unknownSqlExecs, source_sha256: sourceSha256}));",
        "return {errors, functions, safe_sql_exec_spans: safeSqlExecSpans, "
        "safe_regexp_exec_spans: safeRegexpExecSpans, unknown_sql_execs: unknownSqlExecs, source_sha256: sourceSha256};",
    )
    return (
        "const fs = require('fs');\n"
        "const crypto = require('crypto');\n"
        "const readline = require('readline');\n"
        "const ts = require(process.env.FORGELINE_TYPESCRIPT_PATH || 'typescript');\n"
        "function analyzeOne(file, mode) {\n"
        f"{body}\n"
        "}\n"
        "const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });\n"
        "rl.on('line', (line) => {\n"
        "  if (!line.trim()) return;\n"
        "  try {\n"
        "    const req = JSON.parse(line);\n"
        "    const data = analyzeOne(req.file, req.mode);\n"
        "    process.stdout.write(JSON.stringify({ ok: true, data }) + '\\n');\n"
        "  } catch (err) {\n"
        "    process.stdout.write(JSON.stringify({ ok: false, error: String(err) }) + '\\n');\n"
        "  }\n"
        "});\n"
    )


class _TypeScriptAstWorker:
    """Persistent Node process that amortizes TypeScript compiler startup across files."""

    def __init__(self, node: str, compiler: str):
        self.node = node
        self.compiler = compiler
        self._lock = threading.Lock()
        self._script: Path | None = None
        self._proc: subprocess.Popen[str] | None = None

    def _start(self) -> bool:
        if self._proc is not None and self._proc.poll() is None:
            return True
        self.close()
        handle = tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".cjs", delete=False)
        try:
            with handle:
                handle.write(_node_worker_script())
            self._script = Path(handle.name)
            self._proc = subprocess.Popen(
                [self.node, str(self._script)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                env={**os.environ, "FORGELINE_TYPESCRIPT_PATH": self.compiler},
            )
            return True
        except OSError:
            self.close()
            return False

    def parse(self, path: Path, language: str) -> dict | None:
        with self._lock:
            if not self._start() or self._proc is None or self._proc.stdin is None or self._proc.stdout is None:
                return None
            try:
                self._proc.stdin.write(json.dumps({"file": str(path), "mode": language}) + "\n")
                self._proc.stdin.flush()
                line = self._proc.stdout.readline()
                if not line:
                    self.close()
                    return None
                payload = json.loads(line)
                return payload.get("data") if payload.get("ok") else None
            except (OSError, ValueError):
                self.close()
                return None

    def close(self) -> None:
        if self._proc is not None:
            try:
                if self._proc.stdin:
                    self._proc.stdin.close()
                self._proc.terminate()
                self._proc.wait(timeout=2)
            except (OSError, subprocess.SubprocessError):
                try:
                    self._proc.kill()
                except OSError:
                    pass
            self._proc = None
        if self._script is not None:
            self._script.unlink(missing_ok=True)
            self._script = None


def _close_ts_workers() -> None:
    with _TS_WORKER_LOCK:
        for worker in _TS_WORKERS.values():
            worker.close()
        _TS_WORKERS.clear()


atexit.register(_close_ts_workers)


def _get_ts_worker(node: str, compiler: str) -> _TypeScriptAstWorker:
    key = (node, compiler)
    with _TS_WORKER_LOCK:
        worker = _TS_WORKERS.get(key)
        if worker is None:
            worker = _TypeScriptAstWorker(node, compiler)
            _TS_WORKERS[key] = worker
        return worker


def _typescript_compiler_parse(node: str, path: Path, root: Path, *, language: str = "typescript") -> dict | None:
    """Use the nearest project compiler via a persistent worker with stat-keyed caching."""
    compiler = _typescript_module_path(node, root)
    if compiler is None:
        return None
    cache_key: tuple[str, int, int, str, str] | None = None
    try:
        st = path.stat()
        cache_key = (str(path.resolve()), st.st_mtime_ns, st.st_size, language, compiler)
        cached = _TS_PARSE_CACHE.get(cache_key)
        if cached is not None:
            return copy.deepcopy(cached)
    except OSError:
        cache_key = None

    worker = _get_ts_worker(node, compiler)
    result = worker.parse(path, language)
    if result is None:
        handle = tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".cjs", delete=False)
        try:
            with handle:
                handle.write(_NODE_TYPESCRIPT_AST)
            completed = subprocess.run(
                [node, handle.name, str(path), language], cwd=root,
                env={**os.environ, "FORGELINE_TYPESCRIPT_PATH": compiler},
                capture_output=True, text=True, timeout=10, check=False,
            )
            if completed.returncode == 0:
                result = json.loads(completed.stdout)
        except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
            result = None
        finally:
            Path(handle.name).unlink(missing_ok=True)

    if result is not None and cache_key is not None:
        if len(_TS_PARSE_CACHE) >= _TS_PARSE_CACHE_MAX:
            _TS_PARSE_CACHE.clear()
        _TS_PARSE_CACHE[cache_key] = copy.deepcopy(result)
    return result


@lru_cache(maxsize=8)
def _node_parser_responds(node: str) -> bool:
    """Require a real JavaScript rejection before trusting check-only success."""
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".mjs", delete=False) as handle:
        handle.write("export function broken( {\n")
        target = Path(handle.name)
    try:
        result = subprocess.run([node, "--check", str(target)], capture_output=True,
                                text=True, timeout=10, check=False)
        return result.returncode != 0 and "SyntaxError" in result.stderr
    finally:
        target.unlink(missing_ok=True)


def _node_syntax_check(node: str, path: Path, root: Path, *, typescript: bool = False) -> subprocess.CompletedProcess[str]:
    if not _node_parser_responds(node):
        raise OSError("Node parser did not reject its malformed canary; select a working native runtime")
    if not typescript:
        return subprocess.run([node, "--check", str(path)], cwd=root, capture_output=True,
                              text=True, timeout=10, check=False)
    # Node --check plus type stripping can accept an unfinished TS function.
    # Erase types explicitly, then validate the resulting JS with the real parser.
    with tempfile.TemporaryDirectory(prefix="forge-ts-parse-") as temporary:
        directory = Path(temporary)
        script = directory / "strip.cjs"
        output = directory / "source.mjs"
        script.write_text("const fs = require('fs'); const {stripTypeScriptTypes} = require('node:module');\n"
                          "fs.writeFileSync(process.argv[3], stripTypeScriptTypes(fs.readFileSync(process.argv[2], 'utf8')));\n", encoding="utf-8")
        stripped = subprocess.run([node, str(script), str(path), str(output)], cwd=root,
                                  capture_output=True, text=True, timeout=10, check=False)
        if stripped.returncode != 0:
            return stripped
        if not output.is_file():
            raise OSError("TypeScript erasure produced no artifact")
        return subprocess.run([node, "--check", str(output)], cwd=root, capture_output=True,
                              text=True, timeout=10, check=False)


def _nearest_existing_directory(path: Path) -> Path:
    current = path.resolve()
    while not current.exists() and current != current.parent:
        current = current.parent
    return current


def _functions_from_patterns(source: str, patterns: tuple[re.Pattern[str], ...]) -> list[dict]:
    functions: list[dict] = []
    seen: set[str] = set()
    for pattern in patterns:
        for match in pattern.finditer(source):
            name = match.group("name")
            if name in seen:
                continue
            seen.add(name)
            start = match.start()
            brace = source.find("{", match.end() - 1)
            end = len(source)
            if brace >= 0:
                depth = 0
                for index in range(brace, len(source)):
                    if source[index] == "{":
                        depth += 1
                    elif source[index] == "}":
                        depth -= 1
                        if depth == 0:
                            end = index + 1
                            break
            body = source[start:end]
            complexity = 1 + len(_COMPLEXITY_RE.findall(body))
            prefix = source[max(0, start - 400):start]
            functions.append({
                "name": name,
                "complexity": complexity,
                "documented": bool(_JSDOC_RE.search(prefix)),
                "public": bool(match.groupdict().get("exported")),
            })
    return functions


def _typescript_functions(source: str) -> list[dict]:
    """Inventory conservative TS symbols after Node has validated syntax.

    This is intentionally not a parser. The compiler API remains the preferred
    source of rich symbols; the scanner keeps clean Node 22 environments from
    collapsing to a false zero-symbol result when ``typescript`` is absent.
    """
    patterns = (
        re.compile(r"(?:^|\n)\s*(?P<exported>export\s+)?(?:default\s+)?(?:async\s+)?function\s+(?P<name>[A-Za-z_$][\w$]*)\s*\([^)]*\)[^{]*\{", re.MULTILINE),
        re.compile(r"(?:^|\n)\s*(?P<exported>export\s+)?(?:const|let|var)\s+(?P<name>[A-Za-z_$][\w$]*)(?:\s*:\s*[^=;\n]+)?\s*=\s*(?:async\s*)?(?:\([^)]*\)|[A-Za-z_$][\w$]*)(?:\s*:\s*[^=;\n]+)?\s*=>", re.MULTILINE),
    )
    return _functions_from_patterns(source, patterns)


def _validate_temporary_script(node: str, temporary: Path, target: Path, root: Path, language: str) -> str:
    if language == "javascript":
        checked = _node_syntax_check(node, temporary, root)
        if checked.returncode != 0:
            raise ValueError(checked.stderr.strip() or f"generated invalid JavaScript for {target}")
        return "node-check"
    compiler = _typescript_compiler_parse(node, temporary, root)
    if compiler is not None:
        if compiler["errors"]:
            raise ValueError("; ".join(compiler["errors"]))
        return "typescript-compiler"
    if target.suffix.lower() == ".tsx":
        raise ValueError(f"TypeScript compiler is required to validate generated TSX for {target}")
    checked = _node_syntax_check(node, temporary, root, typescript=True)
    if checked.returncode == 0:
        return "node-strip-types"
    message = checked.stderr.strip()
    if "bad option" in message or "unknown option" in message:
        raise ValueError(f"Node 22+ or the TypeScript compiler is required to validate generated TypeScript for {target}")
    raise ValueError(message or f"generated invalid TypeScript for {target}")


def validate_generated_script(source: str, target: Path) -> str:
    """Validate generated JS/TS before the scaffold transaction changes files."""
    target = Path(target)
    language = language_for(target)
    if language not in {"javascript", "typescript"}:
        raise ValueError(f"no script validator for {target}")
    if re.search(r"^\s*def\s+", source, flags=re.MULTILINE):
        raise ValueError(f"generated invalid {language} structure for {target}")
    node = shutil.which("node")
    if node is None:
        raise ValueError(f"Node.js is required to validate generated {language} for {target}")
    root = _nearest_existing_directory(target.parent)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=target.suffix, delete=False) as handle:
        handle.write(source)
        temporary = Path(handle.name)
    try:
        return _validate_temporary_script(node, temporary, target, root, language)
    except OSError as exc:
        raise ValueError(f"script parser unavailable: {exc}") from exc
    finally:
        temporary.unlink(missing_ok=True)


def _analyze_javascript(path: Path, root: Path, text: str, node: str, compiler=False) -> dict:
    if compiler is False:
        compiler = _typescript_compiler_parse(node, path, root, language="javascript")
    if compiler is not None:
        if compiler.get("source_sha256") != hashlib.sha256(text.encode("utf-8")).hexdigest():
            return {"status": "parser_unsupported", "language": "javascript", "text": text,
                    "reason": "source changed during TypeScript AST analysis"}
        if compiler["errors"]:
            return {"status": "syntax_error", "language": "javascript", "text": text,
                    "error": "; ".join(compiler["errors"])}
        return {"status": "ok", "language": "javascript", "text": text, "functions": compiler["functions"],
                "safe_sql_exec_spans": compiler.get("safe_sql_exec_spans", []),
                "safe_regexp_exec_spans": compiler.get("safe_regexp_exec_spans", []),
                "unknown_sql_execs": compiler.get("unknown_sql_execs", []),
                "parser": "typescript-compiler", "function_metrics_status": "exact"}
    try:
        checked = _node_syntax_check(node, path, root)
    except (OSError, subprocess.TimeoutExpired) as error:
        return {"status": "parser_unsupported", "language": "javascript", "text": text, "reason": type(error).__name__}
    if checked.returncode != 0:
        return {"status": "syntax_error", "language": "javascript", "text": text, "error": checked.stderr.strip()}
    functions = _javascript_functions(text)
    return {"status": "ok", "language": "javascript", "text": text, "functions": functions,
            "advisory_functions": functions, "parser": "node-check", "function_metrics_status": "advisory"}


def _analyze_typescript(path: Path, root: Path, text: str, node: str, compiler=False) -> dict:
    if compiler is False:
        compiler = _typescript_compiler_parse(node, path, root)
    if compiler is not None:
        if compiler.get("source_sha256") != hashlib.sha256(text.encode("utf-8")).hexdigest():
            return {"status": "parser_unsupported", "language": "typescript", "text": text,
                    "reason": "source changed during TypeScript AST analysis"}
        if compiler["errors"]:
            return {"status": "syntax_error", "language": "typescript", "text": text,
                    "error": "; ".join(compiler["errors"])}
        return {"status": "ok", "language": "typescript", "text": text, "functions": compiler["functions"],
                "safe_sql_exec_spans": compiler.get("safe_sql_exec_spans", []),
                "safe_regexp_exec_spans": compiler.get("safe_regexp_exec_spans", []),
                "unknown_sql_execs": compiler.get("unknown_sql_execs", []),
                "parser": "typescript-compiler", "function_metrics_status": "exact"}
    if path.suffix.lower() == ".tsx":
        return {"status": "parser_unsupported", "language": "typescript", "text": text,
                "reason": "TypeScript compiler is required for TSX"}
    try:
        checked = _node_syntax_check(node, path, root, typescript=True)
    except (OSError, subprocess.TimeoutExpired) as error:
        return {"status": "parser_unsupported", "language": "typescript", "text": text, "reason": type(error).__name__}
    if checked.returncode == 0:
        functions = _typescript_functions(text)
        return {"status": "ok", "language": "typescript", "text": text, "functions": functions,
                "advisory_functions": functions, "parser": "node-strip-types", "function_metrics_status": "advisory"}
    message = checked.stderr.strip()
    if "bad option" in message or "unknown option" in message:
        return {"status": "parser_unsupported", "language": "typescript", "text": text,
                "reason": "Node 22+ or the TypeScript compiler is required"}
    return {"status": "syntax_error", "language": "typescript", "text": text,
            "error": message or "invalid TypeScript syntax"}


def analyze_source(path: Path, root: Path) -> dict:
    """Parse one file; syntax success and exact symbol metrics stay distinct."""
    path = Path(path)
    language = language_for(path)
    skipped: list[str] = []
    text = read_text(path, skipped)
    if text is None:
        return {"status": "parser_unsupported", "language": language, "text": "",
                "reason": "source read failed", "read_error": skipped[0] if skipped else f"{path}: unreadable"}
    if language == "python":
        try:
            return {"status": "ok", "language": language, "tree": ast.parse(text), "text": text,
                    "function_metrics_status": "exact", "parser": "python-ast"}
        except SyntaxError as error:
            return {"status": "syntax_error", "language": language, "error": str(error), "text": text}
    if language not in {"javascript", "typescript"}:
        return {"status": "parser_unsupported", "language": language, "text": text}
    node = shutil.which("node")
    if node is None:
        return {"status": "parser_unsupported", "language": language, "text": text, "reason": "node is unavailable"}
    # review runs judge, adversary and QA over the same files: parse each exact text once per process
    key = (str(path.resolve()), str(Path(root).resolve()), node, hashlib.sha256(text.encode("utf-8")).hexdigest())
    if key not in _SCRIPT_ANALYSES:
        parser = _analyze_javascript if language == "javascript" else _analyze_typescript
        _SCRIPT_ANALYSES[key] = parser(path, Path(root), text, node)
    return copy.deepcopy(_SCRIPT_ANALYSES[key])


_SCRIPT_ANALYSES: dict[tuple[str, str, str, str], dict] = {}


def script_parser_identity(path: Path, root: Path) -> list:
    """What decides a JS/TS parse besides the file: the Node binary and the project's TypeScript compiler."""
    if language_for(Path(path)) not in {"javascript", "typescript"}:
        return []
    node = shutil.which("node")
    compiler = _typescript_module_path(node, Path(root)) if node else None
    stamp = None
    if compiler:
        try:
            info = Path(compiler).stat()
            stamp = [info.st_size, info.st_mtime_ns]
        except OSError:
            stamp = None
    return [node, compiler, stamp]


_NODE_BATCH = r"""
const fs = require('fs'); const vm = require('vm');
const body = fs.readFileSync(process.argv[2], 'utf8');
const jobs = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));
const out = {};
for (const [file, mode] of jobs) {
  let printed = null;
  const sandbox = {require, console: {log: text => { printed = text; }},
                   process: {argv: ['node', 'forge-ts-ast.cjs', file, mode], env: process.env}};
  try { vm.runInNewContext(body, sandbox, {filename: 'forge-ts-ast.cjs'}); out[file] = printed === null ? null : JSON.parse(printed); }
  catch (error) { out[file] = null; }
}
process.stdout.write(JSON.stringify(out));
"""


def _batch_compiler_parse(node: str, compiler: str, jobs: list[list[str]], root: Path) -> dict:
    """Run the per-file AST script for many files in one Node process (the compiler loads once)."""
    with tempfile.TemporaryDirectory(prefix="forge-ts-batch-") as temporary:
        directory = Path(temporary)
        (directory / "ast.cjs").write_text(_NODE_TYPESCRIPT_AST, encoding="utf-8")
        (directory / "jobs.json").write_text(json.dumps(jobs), encoding="utf-8")
        (directory / "batch.cjs").write_text(_NODE_BATCH, encoding="utf-8")
        try:
            completed = subprocess.run(
                [node, str(directory / "batch.cjs"), str(directory / "ast.cjs"), str(directory / "jobs.json")],
                cwd=root, env={**os.environ, "FORGELINE_TYPESCRIPT_PATH": compiler},
                capture_output=True, text=True, timeout=10 + 2 * len(jobs), check=False)
            return json.loads(completed.stdout) if completed.returncode == 0 else {}
        except (OSError, subprocess.TimeoutExpired, ValueError):
            return {}


def prime_script_analyses(paths, root: Path) -> None:
    """Fill the per-process parse cache for every JS/TS file at once; any file the batch misses is parsed
    later exactly as before, so the batch can only save time."""
    root = Path(root)
    node = shutil.which("node")
    compiler = _typescript_module_path(node, root) if node else None
    pending = {}
    for path in map(Path, paths):
        language = language_for(path)
        text = read_text(path, []) if language in {"javascript", "typescript"} else None
        if text is None:
            continue
        key = (str(path.resolve()), str(root.resolve()), node, hashlib.sha256(text.encode("utf-8")).hexdigest())
        if key not in _SCRIPT_ANALYSES:
            pending[str(path)] = (path, language, text, key)
    if not compiler or len(pending) < 2:
        return
    results = _batch_compiler_parse(node, compiler, [[name, item[1]] for name, item in pending.items()], root)
    for name, (path, language, text, key) in pending.items():
        if isinstance(results.get(name), dict):
            parser = _analyze_javascript if language == "javascript" else _analyze_typescript
            _SCRIPT_ANALYSES[key] = parser(path, root, text, node, compiler=results[name])


def _javascript_functions(source: str) -> list[dict]:
    """Extract named ESM/local functions after Node has validated the source.

    This is intentionally an inventory, not a second syntax parser. Node owns
    syntax validity; the conservative scanner supplies stable symbols and
    branch counts for feature-scoped QA without requiring an npm dependency.
    """
    patterns = (
        re.compile(r"(?:^|\n)\s*(?P<exported>export\s+)?(?:default\s+)?(?:async\s+)?function\s+(?P<name>[A-Za-z_$][\w$]*)\s*\([^)]*\)[^{]*\{", re.MULTILINE),
        re.compile(r"(?:^|\n)\s*(?P<exported>export\s+)?(?:const|let|var)\s+(?P<name>[A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*=>", re.MULTILINE),
    )
    return _functions_from_patterns(source, patterns)

from __future__ import annotations
import ast, codecs, contextlib, json, re, tempfile
from collections import Counter
from pathlib import Path, PurePosixPath
from .common import (
    Error,
    SECRET,
    SENSITIVE,
    digest,
    list_of,
    matches,
    parse,
    require_dict,
    run,
    safe_rel,
    string,
    text_clean,
    within,
)
from .repository import classify_agent_surface

# Re-exported for backwards compatibility with v0.1.0 imports.
__all__ = [
    "ID",
    "RULE_ID",
    "SURFACE_KINDS",
    "SKILL_RESOURCE_DIRS",
    "EXEC_SKILL_EXT",
    "text_clean",
    "matches",
    "validate_policy",
    "rule_id",
    "load_team",
    "merge",
    "enforce_previous",
    "violation",
    "call_name",
    "ast_grep_version_qualified",
    "check_all",
    "counts",
    "validate_baseline",
    "new_violations",
]

ID = re.compile(r"^[a-z][a-z0-9-]{0,62}$")
RULE_ID = re.compile(r"^L[12]-[A-Z0-9][A-Z0-9-]{0,62}$")
SURFACE_KINDS = frozenset({"instructions", "config", "command", "agent", "skill", "plugin"})
SKILL_RESOURCE_DIRS = frozenset({"references", "templates", "examples"})
EXEC_SKILL_EXT = frozenset({
    ".sh", ".bash", ".zsh", ".py", ".js", ".mjs", ".cjs", ".ts",
    ".rb", ".pl", ".php", ".ps1", ".bat", ".cmd", ".exe",
})
_AST_GREP_EXT = {
    "Python": {".py"},
    "JavaScript": {".js", ".jsx", ".mjs", ".cjs"},
    "TypeScript": {".ts"},
    "Tsx": {".tsx"},
    "Java": {".java"},
    "Go": {".go"},
    "Rust": {".rs"},
    "CSharp": {".cs"},
    "Ruby": {".rb"},
    "Cpp": {".cpp", ".hpp", ".cc"},
    "C": {".c", ".h"},
    "Kotlin": {".kt"},
    "Php": {".php"},
    "Swift": {".swift"},
}
_GLOB_CHARS = re.compile(r"[*?\[\]{}]")
_SMALL_FILE_MAX_BYTES = 2_000_000
_AST_MAX_BYTES = 20_000_000


def _validate_approved_surfaces(items, level: str) -> None:
    if level != "L2":
        raise Error("approved_agent_surfaces is only allowed in L2 project policy")
    seen_paths: set[str] = set()
    for item in list_of(items, "approved_agent_surfaces", 200):
        require_dict(item, "approved_agent_surface", ["path", "kind", "sha256"])
        path = item.get("path")
        safe_rel(path)
        if _GLOB_CHARS.search(path):
            raise Error(f"approved_agent_surfaces path must be exact (no glob): {path}")
        if path in seen_paths:
            raise Error(f"Duplicate approved_agent_surfaces path: {path}")
        seen_paths.add(path)
        kind = item.get("kind")
        if kind not in SURFACE_KINDS:
            raise Error(f"Invalid approved_agent_surfaces kind: {kind}")
        expected_kind = classify_agent_surface(path)
        if expected_kind is None:
            raise Error(f"Path is not an alternate agent surface: {path}")
        if kind != expected_kind:
            raise Error(f"Surface kind mismatch for {path}: declared {kind}, expected {expected_kind}")
        sha = item.get("sha256")
        if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha):
            raise Error(f"Invalid sha256 for approved_agent_surfaces entry {path}")


def validate_policy(data, level: str):
    if level == "L1":
        allowed_keys = [
            "schema", "version", "guides", "checks", "skills", "facts", "source_sha",
            "require_share_disabled", "allow_executable_plugins", "allowed_providers",
        ]
    else:
        allowed_keys = [
            "schema", "version", "guides", "checks", "skills", "facts", "source_sha",
            "approved_agent_surfaces",
        ]
    require_dict(data, "policy", allowed_keys)
    if data.get("schema") != 1:
        raise Error("Unsupported policy schema")
    string(data.get("version"), "version", 80)
    if "source_sha" in data and not re.fullmatch(r"[a-f0-9]{40,64}", str(data["source_sha"])):
        raise Error("Invalid source SHA")
    if level == "L1":
        if "require_share_disabled" in data and type(data["require_share_disabled"]) is not bool:
            raise Error("require_share_disabled must be a boolean")
        if "allow_executable_plugins" in data and type(data["allow_executable_plugins"]) is not bool:
            raise Error("allow_executable_plugins must be a boolean")
        if "allowed_providers" in data:
            for prov in list_of(data["allowed_providers"], "allowed_providers", 100):
                text_clean(prov, "allowed_providers", 120)
    else:
        if "approved_agent_surfaces" in data:
            _validate_approved_surfaces(data["approved_agent_surfaces"], level)
    seen: set[str] = set()
    for g in list_of(data.get("guides"), "guides", 200):
        require_dict(g, "guide", ["id", "text", "evidence", "reason", "retire_when"])
        rule_id(g, level, seen)
        text_clean(g.get("text"), "guide", 2000)
        for k in ("reason", "retire_when"):
            if k in g:
                text_clean(g[k], k, 1000)
        if "evidence" in g:
            for e in list_of(g["evidence"], "evidence", 30):
                require_dict(e, "evidence", ["path", "line", "sha", "excerpt"])
                safe_rel(e.get("path"))
                if not isinstance(e.get("line"), int) or isinstance(e.get("line"), bool) or e["line"] < 1:
                    raise Error("Invalid line")
                if not re.fullmatch(r"[a-f0-9]{40,64}", str(e.get("sha"))):
                    raise Error("Invalid evidence SHA")
                if "excerpt" in e:
                    text_clean(e["excerpt"], "excerpt", 400)
    for c in list_of(data.get("checks"), "checks", 200):
        require_dict(c, "check", ["id", "kind", "scope", "exclude", "value", "message", "language", "argv", "cwd", "timeout"])
        rule_id(c, level, seen)
        text_clean(c.get("message"), "message", 1000)
        for g in list_of(c.get("scope"), "scope", 30):
            string(g, "glob", 200)
        if not c["scope"]:
            raise Error("Empty scope")
        if "exclude" in c:
            for g in list_of(c.get("exclude"), "exclude", 30):
                string(g, "glob", 200)
        kind = c.get("kind")
        if kind not in ("forbidden-path", "python-no-call", "python-no-import", "ast-grep", "secret-scan", "command"):
            raise Error(f"Unsupported check type: {kind}")
        if kind == "command":
            if level != "L1":
                raise Error("Executable commands must reside in trusted central L1")
            args = list_of(c.get("argv"), "argv", 40)
            if not args:
                raise Error("Empty command")
            for arg in args:
                text_clean(arg, "argv", 500)
            if c.get("cwd", ".") != ".":
                safe_rel(c["cwd"])
            if type(c.get("timeout", 300)) is not int or not 1 <= c.get("timeout", 300) <= 1800:
                raise Error("Invalid command timeout")
            if c.get("value") is not True:
                raise Error("command value must be true")
        elif kind == "secret-scan":
            if c.get("value") is not True:
                raise Error("secret-scan value must be true")
        else:
            string(c.get("value"), "check value", 1000)
        if kind == "ast-grep" and c.get("language") not in _AST_GREP_EXT:
            raise Error("Unsupported ast-grep language")
    skill_ids: set[str] = set()
    for s in list_of(data.get("skills"), "skills", 100):
        require_dict(
            s,
            "skill",
            ["id", "kind", "description", "steps", "references", "resources", "when_to_use", "when_not_to_use"],
        )
        if not ID.fullmatch(str(s.get("id"))) or s["id"] in skill_ids:
            raise Error("Invalid or duplicate skill ID")
        skill_ids.add(s["id"])
        skind = s.get("kind", "inline")
        if skind not in ("inline", "markdown"):
            raise Error(f"Invalid skill kind for {s['id']}: {skind!r}")
        text_clean(s.get("description"), "description", 500)
        for opt_k in ("when_to_use", "when_not_to_use"):
            if opt_k in s and s[opt_k] is not None:
                text_clean(s[opt_k], f"skill.{opt_k}", 500)
        if skind == "inline":
            if not s.get("steps"):
                raise Error("Missing skill steps")
            for t in list_of(s["steps"], "steps", 30):
                text_clean(t, "step", 1000)
            if s.get("resources"):
                raise Error(f"Inline skill {s['id']} cannot declare companion resources; use kind='markdown'")
        else:
            if s.get("steps"):
                raise Error(f"Markdown skill {s['id']} should author steps in .agents/skills/{s['id']}/SKILL.md, not inline")
            seen_res: set[str] = set()
            for r in list_of(s.get("resources", []), "resources", 30):
                safe_rel(r)
                parts = PurePosixPath(r).parts
                if len(parts) < 2 or parts[0] not in SKILL_RESOURCE_DIRS:
                    raise Error(
                        f"Skill resource '{r}' must reside under references/, templates/, or examples/"
                    )
                if r in seen_res:
                    raise Error(f"Duplicate skill resource: {r}")
                seen_res.add(r)
        for p in list_of(s.get("references", []), "references", 30):
            safe_rel(p)
    facts = data.get("facts", {})
    require_dict(facts, "facts", ["languages", "commands", "modules"])
    for k in ("languages", "commands", "modules"):
        for t in list_of(facts.get(k, []), k, 500):
            text_clean(t, k, 500)
    return data


def rule_id(r, level: str, seen: set[str]) -> None:
    i = r.get("id")
    if not RULE_ID.fullmatch(str(i)) or not i.startswith(level + "-") or i in seen:
        raise Error(f"Invalid/duplicate {level} rule ID: {i}")
    seen.add(i)


def load_team(path):
    path = Path(path).resolve()
    if path.is_dir():
        path = path / "policy.json"
    try:
        return validate_policy(parse(path.read_bytes(), str(path)), "L1")
    except OSError as e:
        raise Error(f"Cannot read trusted team policy: {e}") from e


def merge(team, project):
    validate_policy(team, "L1")
    validate_policy(project, "L2")
    ids = {s["id"] for s in team["skills"]}
    if any(s["id"] in ids for s in project["skills"]):
        raise Error("L2 cannot shadow a team skill")
    allow_plugins = bool(team.get("allow_executable_plugins", False))
    for surf in project.get("approved_agent_surfaces", []):
        if surf["kind"] == "plugin" and not allow_plugins:
            raise Error(
                f"Executable plugin surface refused by default (L1 allow_executable_plugins is not true): {surf['path']}"
            )
    for s in project.get("skills", []):
        if s.get("kind") == "markdown" and not allow_plugins:
            for r in s.get("resources", []):
                if PurePosixPath(r).suffix.lower() in EXEC_SKILL_EXT:
                    raise Error(
                        f"Executable skill resource refused by default (L1 allow_executable_plugins is not true): {s['id']}/{r}"
                    )
    return {k: team[k] + project[k] for k in ("guides", "checks", "skills")}


def enforce_previous(old, new) -> None:
    for category in ("guides", "checks", "skills"):
        current = {i["id"]: i for i in new[category]}
        for item in old[category]:
            if item["id"] not in current or current[item["id"]] != item:
                raise Error(
                    f"Protected L2 {category} item changed/removed: {item['id']} (requires governance approval)"
                )
    old_surf = {s["path"]: s for s in old.get("approved_agent_surfaces", [])}
    new_surf = {s["path"]: s for s in new.get("approved_agent_surfaces", [])}
    if old_surf != new_surf:
        raise Error("approved_agent_surfaces changed (requires governance approval)")


def violation(rule, path: str, line: int, identity: str) -> dict:
    return {
        "rule": rule["id"],
        "path": path,
        "line": line,
        "message": rule["message"],
        "fingerprint": digest([rule["id"], path, identity]),
    }


def call_name(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = call_name(node.value)
        return f"{base}.{node.attr}" if base else None
    return None


def _ast_grep_unit(snapshot, rule, files: list[str], ast_grep: str) -> list[dict]:
    ext = _AST_GREP_EXT[rule["language"]]
    out: list[dict] = []
    for p in files:
        if PurePosixPath(p).suffix not in ext:
            continue
        with tempfile.TemporaryDirectory() as td:
            q = Path(td) / ("source" + PurePosixPath(p).suffix)
            q.write_bytes(snapshot.read(p, _AST_MAX_BYTES))
            spec = {
                "id": rule["id"],
                "language": rule["language"],
                "severity": "error",
                "message": rule["message"],
                "rule": {"pattern": rule["value"]},
            }
            res = run(
                [ast_grep, "scan", "--inline-rules", json.dumps(spec), "--json=compact", str(q)],
                cwd=td,
                check=False,
            )
            if res.returncode not in (0, 1):
                raise Error(f"ast-grep failed for {p}: {res.stderr.decode(errors='replace')[-500:]}")
            if not res.stdout.strip():
                raise Error("ast-grep did not return JSON")
            rows = parse(res.stdout, "ast-grep output")
            if not isinstance(rows, list):
                raise Error("Unexpected ast-grep result")
            for row in rows:
                out.append(violation(rule, p, row["range"]["start"]["line"] + 1, row["text"]))
    return out


def _ast_grep_batch(snapshot, rule, files: list[str], ast_grep: str) -> list[dict]:
    ext = _AST_GREP_EXT[rule["language"]]
    targets = [p for p in sorted(files) if PurePosixPath(p).suffix in ext]
    if not targets:
        return []
    out: list[dict] = []
    with tempfile.TemporaryDirectory(prefix="aigov-sg-") as td:
        root = Path(td)
        mapping: dict[str, str] = {}
        for idx, p in enumerate(targets):
            name = f"f{idx:06d}{PurePosixPath(p).suffix}"
            mapping[name] = p
            (root / name).write_bytes(snapshot.read(p, _AST_MAX_BYTES))
        spec = {
            "id": rule["id"],
            "language": rule["language"],
            "severity": "error",
            "message": rule["message"],
            "rule": {"pattern": rule["value"]},
        }
        cmd = [
            ast_grep,
            "scan",
            "--inline-rules",
            json.dumps(spec),
            "--json=compact",
            "--no-ignore", "hidden",
            "--no-ignore", "dot",
            "--no-ignore", "vcs",
            "--no-ignore", "parent",
            "--no-ignore", "exclude",
            "--no-ignore", "global",
            ".",
        ]
        res = run(cmd, cwd=root, check=False)
        if res.returncode not in (0, 1):
            raise Error(f"ast-grep batch failed: {res.stderr.decode(errors='replace')[-500:]}")
        if not res.stdout.strip():
            raise Error("ast-grep batch did not return JSON")
        rows = parse(res.stdout, "ast-grep batch output")
        if not isinstance(rows, list):
            raise Error("Unexpected ast-grep batch result")
        for row in rows:
            rel = PurePosixPath(str(row.get("file", "")).replace("\\", "/")).name
            orig = mapping.get(rel)
            if orig is None:
                raise Error(f"ast-grep batch returned unmapped file: {row.get('file')}")
            out.append(violation(rule, orig, row["range"]["start"]["line"] + 1, row["text"]))
    out.sort(key=lambda v: (v["path"], v["line"], v["fingerprint"]))
    return out


def ast_grep_version_qualified(binary: str = "ast-grep") -> bool:
    """Return True if ast-grep is >= 0.51.4 (qualified in Gate 0 G0-11 for exact batch equivalence)."""
    try:
        res = run([binary, "--version"], check=False, timeout=10)
    except Error:
        return False
    if res.returncode != 0:
        return False
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", res.stdout.decode("utf-8", errors="replace"))
    if not m:
        return False
    ver = tuple(int(g) for g in m.groups())
    return ver >= (0, 51, 4)


def _scan_secrets_stream(
    snapshot,
    rule,
    path: str,
    chunk_size: int = 1_048_576,
    overlap: int = 4096,
) -> list[dict]:
    """Stream-scan a large file for secrets in bounded O(chunk_size) memory.

    Preserves exact line numbers and match digests across chunk boundaries,
    and aborts immediately on NUL bytes or non-UTF-8 binary content.
    """
    decoder = codecs.getincrementaldecoder("utf-8")("strict")
    violations: list[dict] = []
    tail = ""
    base_line = 1
    min_start = 0

    def _scan_window(window: str, final: bool) -> str:
        nonlocal base_line, min_start
        if not window:
            return ""
        if final:
            for m in SECRET.finditer(window):
                if m.start() < min_start:
                    continue
                line = base_line + window.count("\n", 0, m.start())
                violations.append(violation(rule, path, line, digest(m.group().encode())))
            base_line += window.count("\n")
            min_start = 0
            return ""

        cut = max(min_start, len(window) - overlap)
        if cut <= min_start:
            return window
        next_start = cut
        for m in SECRET.finditer(window):
            if m.start() < min_start:
                continue
            if m.end() <= cut:
                line = base_line + window.count("\n", 0, m.start())
                violations.append(violation(rule, path, line, digest(m.group().encode())))
            else:
                if m.start() < next_start:
                    next_start = m.start()
                break
        max_tail = max(overlap * 4, 65536)
        if len(window) - next_start > max_tail:
            forced_cut = len(window) - overlap
            for m in SECRET.finditer(window, next_start):
                if m.start() < forced_cut:
                    line = base_line + window.count("\n", 0, m.start())
                    violations.append(violation(rule, path, line, digest(m.group().encode())))
            next_start = forced_cut
        # Keep 1 preceding char as word-boundary context for regex \b in the next window.
        keep_from = next_start - 1 if next_start > 0 else 0
        min_start = next_start - keep_from
        base_line += window.count("\n", 0, keep_from)
        return window[keep_from:]

    with contextlib.closing(snapshot.iter_chunks(path, chunk_size=chunk_size)) as chunks:
        for raw in chunks:
            if b"\0" in raw:
                return []
            try:
                text = decoder.decode(raw, final=False)
            except UnicodeDecodeError:
                return []
            if text:
                tail = _scan_window(tail + text, final=False)
        try:
            end_text = decoder.decode(b"", final=True)
        except UnicodeDecodeError:
            return []
        _scan_window(tail + end_text, final=True)
    return violations


def check_all(
    snapshot,
    checks,
    ast_grep: str = "ast-grep",
    execute_commands: bool = False,
    skip_commands: bool = False,
    ast_grep_batch: bool = False,
):
    violations = []
    text_cache: dict[str, str | None] = {}
    ast_cache: dict[str, ast.AST] = {}

    def _cached_text(p: str, max_bytes: int, ignore_binary: bool = False) -> str | None:
        if p in text_cache:
            cached = text_cache[p]
            if cached is None and not ignore_binary:
                raise Error(f"Non UTF-8/binary: {p}")
            return cached
        try:
            t = snapshot.text(p, max_bytes)
        except Error as err:
            if ignore_binary and str(err).startswith("Non UTF-8/binary:"):
                text_cache[p] = None
                return None
            raise
        text_cache[p] = t
        return t

    for rule in checks:
        kind = rule["kind"]
        value = rule.get("value")
        if kind == "command":
            if skip_commands:
                continue
            if not execute_commands:
                raise Error(f"{rule['id']}: command check requires --execute-checks in an isolated CI runner")
            with tempfile.TemporaryDirectory(prefix="aigov-check-") as directory:
                dest = Path(directory)
                for p, e in snapshot.entries.items():
                    if e.mode not in ("100644", "100755"):
                        raise Error(f"Command check refuses nonregular tracked file: {p}")
                    q = within(dest, p)
                    q.parent.mkdir(parents=True, exist_ok=True)
                    q.write_bytes(snapshot.read(p, _AST_MAX_BYTES))
                    if e.mode == "100755":
                        q.chmod(0o755)
                cwd = dest if rule.get("cwd", ".") == "." else within(dest, rule["cwd"])
                result = run(rule["argv"], cwd=cwd, timeout=rule.get("timeout", 300), check=False)
                if result.returncode:
                    violations.append(violation(rule, "<command>", 1, "exit:" + str(result.returncode)))
            continue
        excludes = rule.get("exclude") or ()
        files = sorted(
            p for p in snapshot.entries
            if matches(p, rule["scope"]) and not (excludes and matches(p, excludes))
        )
        if kind == "ast-grep":
            for p in files:
                if snapshot.entries[p].mode not in ("100644", "100755"):
                    raise Error(f"{rule['id']}: cannot inspect nonregular {p}")
            if ast_grep_batch:
                violations.extend(_ast_grep_batch(snapshot, rule, files, ast_grep))
            else:
                violations.extend(_ast_grep_unit(snapshot, rule, files, ast_grep))
            continue
        for p in files:
            if kind == "forbidden-path":
                if matches(p, [value]):
                    violations.append(violation(rule, p, 1, p))
                continue
            e = snapshot.entries[p]
            if e.mode not in ("100644", "100755"):
                if kind == "secret-scan":
                    continue
                raise Error(f"{rule['id']}: cannot inspect nonregular {p}")
            if kind == "secret-scan":
                if SENSITIVE.search(p):
                    violations.append(violation(rule, p, 1, "sensitive filename"))
                    continue
                if e.size > _SMALL_FILE_MAX_BYTES:
                    violations.extend(_scan_secrets_stream(snapshot, rule, p))
                    continue
                try:
                    t = _cached_text(p, _SMALL_FILE_MAX_BYTES, ignore_binary=True)
                except Error as err:
                    if str(err).startswith("File too large"):
                        violations.extend(_scan_secrets_stream(snapshot, rule, p))
                        continue
                    raise
                if t is None:
                    continue
                for m in SECRET.finditer(t):
                    violations.append(violation(rule, p, t.count("\n", 0, m.start()) + 1, digest(m.group().encode())))
                continue
            if kind.startswith("python-"):
                if not p.endswith(".py"):
                    continue
                tree = ast_cache.get(p)
                if tree is None:
                    t = _cached_text(p, _AST_MAX_BYTES, ignore_binary=False)
                    try:
                        tree = ast.parse(t or "", filename=p)
                    except SyntaxError as err:
                        raise Error(f"Cannot parse {p}: {err}") from err
                    ast_cache[p] = tree
                for node in ast.walk(tree):
                    if kind == "python-no-call" and isinstance(node, ast.Call) and call_name(node.func) == value:
                        violations.append(violation(rule, p, node.lineno, ast.dump(node, include_attributes=False)))
                    if kind == "python-no-import":
                        names = (
                            [a.name for a in node.names]
                            if isinstance(node, ast.Import)
                            else ([node.module or ""] if isinstance(node, ast.ImportFrom) else [])
                        )
                        for n in names:
                            if n == value or n.startswith(value + "."):
                                violations.append(violation(rule, p, node.lineno, n))
    return violations


def counts(violations) -> dict[str, int]:
    return dict(sorted(Counter(v["fingerprint"] for v in violations).items()))


def validate_baseline(obj):
    require_dict(obj, "baseline", ["schema", "counts"])
    if obj.get("schema") != 1:
        raise Error("Invalid baseline schema")
    c = require_dict(obj.get("counts"), "baseline counts")
    for k, v in c.items():
        if not re.fullmatch(r"[0-9a-f]{64}", k) or type(v) is not int or v < 1:
            raise Error("Invalid baseline entry")
    return obj


def new_violations(violations, baseline: dict[str, int]) -> list[dict]:
    seen: Counter = Counter()
    bad = []
    for v in violations:
        key = v["fingerprint"]
        seen[key] += 1
        if seen[key] > baseline.get(key, 0):
            bad.append(v)
    return bad

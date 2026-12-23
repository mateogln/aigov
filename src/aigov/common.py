from __future__ import annotations
import datetime, fnmatch, hashlib, json, os, re, subprocess, tempfile, unicodedata
from functools import lru_cache
from pathlib import Path, PurePosixPath

SENSITIVE = re.compile(
    r"(?i)(^|/)(\.env(?:\..*)?|id_(?:rsa|ed25519)|credentials(?:\.[^/]*)?|secrets?(?:\.[^/]*)?|.*\.(?:pem|p12|pfx|key))$"
)
SECRET = re.compile(
    r"(?im)(-----BEGIN [A-Z ]*PRIVATE KEY-----"
    r"|\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"
    r"|\b(?:ghp_|github_pat_|sk-[A-Za-z0-9])[A-Za-z0-9_-]{16,}"
    r"|(?:password|passwd|secret|api[_-]?key|token)\s*[:=]\s*['\"][^'\"]{8,}['\"])"
)
_PATH_KEYS = frozenset({"path", "source_path", "worktree_path", "evidence", "references", "read_scope", "write_scope"})
_LINE_SUFFIX = re.compile(r":\d+(?:-\d+)?$")


class Error(Exception):
    exit_code: int = 2


class ConflictError(Error):
    exit_code: int = 1

    def __init__(self, entity_id: str, expected: int, current: int | None, message: str | None = None):
        self.entity_id = entity_id
        self.expected = expected
        self.current = current
        super().__init__(message or f"Revision conflict on {entity_id}: expected {expected}, current {current}")

    def to_dict(self) -> dict:
        return {
            "error": "revision_conflict",
            "entity": self.entity_id,
            "expected": self.expected,
            "current": self.current,
        }


def canonical(obj) -> bytes:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def digest(data) -> str:
    return hashlib.sha256(data if isinstance(data, bytes) else canonical(data)).hexdigest()


def pretty(obj) -> bytes:
    return (json.dumps(obj, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode()


def parse(data, label: str = "JSON"):
    def pairs(xs):
        result = {}
        for k, v in xs:
            if k in result:
                raise ValueError(f"duplicate key: {k}")
            result[k] = v
        return result

    try:
        return json.loads(
            data,
            object_pairs_hook=pairs,
            parse_constant=lambda x: (_ for _ in ()).throw(ValueError(x)),
        )
    except (ValueError, UnicodeError) as e:
        raise Error(f"{label}: invalid JSON ({e})") from e


def safe_rel(p: str) -> str:
    if not isinstance(p, str) or not p or "\\" in p or any(ord(c) < 32 for c in p):
        raise Error(f"Invalid relative path: {p!r}")
    q = PurePosixPath(p)
    if q.is_absolute() or any(x in (".", "..", ".git") for x in p.split("/")) or str(q) != p:
        raise Error(f"Invalid relative path: {p!r}")
    return p


def within(root, rel: str) -> Path:
    safe_rel(rel)
    root_p = Path(root).resolve()
    p = root_p
    for part in PurePosixPath(rel).parts:
        p = p / part
        if p.is_symlink():
            raise Error(f"Symlink refused: {rel}")
    return p


def write_atomic(path, data: bytes, mode: int = 0o644) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".aigov-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.chmod(name, mode)
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def run(argv, cwd=None, timeout: int = 60, env=None, input=None, check: bool = True):
    try:
        p = subprocess.run(
            argv,
            cwd=cwd,
            env=env,
            input=input,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise Error(f"Cannot execute {argv[0]}: {e}") from e
    if check and p.returncode:
        raise Error(f"{argv[0]} failed ({p.returncode}): {p.stderr.decode(errors='replace')[-1000:]}")
    return p


def git(root, *args: str, check: bool = True) -> bytes:
    return run(["git", "-C", str(root), *args], check=check).stdout


def repo_root(path) -> Path:
    return Path(os.fsdecode(git(path, "rev-parse", "--show-toplevel").strip())).resolve()


def xdg(var: str, default: str) -> Path:
    return Path(os.environ.get(var) or str(Path.home() / default)).expanduser().resolve()


def xdg_config_home() -> Path:
    return xdg("XDG_CONFIG_HOME", ".config")


def xdg_data_home() -> Path:
    return xdg("XDG_DATA_HOME", ".local/share")


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def require_dict(obj, label: str, keys=None) -> dict:
    if not isinstance(obj, dict):
        raise Error(f"{label}: expected object")
    if keys is not None and set(obj) - set(keys):
        raise Error(f"{label}: unknown keys {set(obj) - set(keys)}")
    return obj


def string(value, label: str, maximum: int = 4000) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > maximum or any(ord(c) < 32 and c not in "\n\t" for c in value):
        raise Error(f"{label}: invalid text")
    return value


def list_of(value, label: str, maxlen: int = 1000) -> list:
    if not isinstance(value, list) or len(value) > maxlen:
        raise Error(f"{label}: invalid list")
    return value


def has_hidden_unicode(value: str) -> bool:
    for c in value:
        o = ord(c)
        if (
            0x200B <= o <= 0x200F
            or 0x202A <= o <= 0x202E
            or 0x2060 <= o <= 0x206F
            or o == 0xFEFF
            or o == 0x061C
            or 0xE0000 <= o <= 0xE007F
        ):
            return True
    return False


def text_clean(v, label: str, maxlen: int = 4000) -> str:
    v = string(v, label, maxlen)
    if "<!--" in v or has_hidden_unicode(v):
        raise Error(f"{label}: hidden instructions forbidden")
    return v


def _check_sensitive_path(value: str, label: str) -> None:
    candidate = _LINE_SUFFIX.sub("", value.strip())
    if SENSITIVE.search(candidate):
        raise Error(f"{label}: sensitive path forbidden")


def assert_no_secret_recursive(obj, label: str = "data", check_paths: bool = False) -> None:
    if obj is None or isinstance(obj, (bool, int, float)):
        return
    if isinstance(obj, str):
        if "<!--" in obj or has_hidden_unicode(obj):
            raise Error(f"{label}: hidden instructions or invisible Unicode forbidden")
        if SECRET.search(obj):
            raise Error(f"{label}: possible secret detected (value redacted)")
        if check_paths:
            _check_sensitive_path(obj, label)
        return
    if isinstance(obj, bytes):
        raise Error(f"{label}: unexpected raw bytes")
    if isinstance(obj, (list, tuple)):
        for i, item in enumerate(obj):
            assert_no_secret_recursive(item, f"{label}[{i}]", check_paths=check_paths)
        return
    if isinstance(obj, dict):
        for k, v in obj.items():
            if not isinstance(k, str):
                raise Error(f"{label}: non-string key")
            assert_no_secret_recursive(k, f"{label}.<key>", check_paths=False)
            assert_no_secret_recursive(v, f"{label}.{k}", check_paths=check_paths or (k in _PATH_KEYS))
        return
    raise Error(f"{label}: unsupported value type {type(obj).__name__}")


def matches(path: str, patterns) -> bool:
    parts = path.split("/")

    def glob(pattern: str) -> bool:
        pat = pattern.split("/")

        @lru_cache(None)
        def walk(i: int, j: int) -> bool:
            if j == len(pat):
                return i == len(parts)
            if pat[j] == "**":
                return walk(i, j + 1) or (i < len(parts) and walk(i + 1, j))
            return i < len(parts) and fnmatch.fnmatchcase(parts[i], pat[j]) and walk(i + 1, j + 1)

        return walk(0, 0)

    return any(glob(p) for p in patterns)


def deep_merge(base: dict, override: dict, concat_lists: bool = False) -> dict:
    result = {}
    for k, v in base.items():
        if isinstance(v, dict):
            result[k] = deep_merge(v, {}, concat_lists=concat_lists)
        elif isinstance(v, list):
            result[k] = list(v)
        else:
            result[k] = v
    for k, v in override.items():
        if k in result and isinstance(result[k], dict) and isinstance(v, dict):
            result[k] = deep_merge(result[k], v, concat_lists=concat_lists)
        elif concat_lists and k in result and isinstance(result[k], list) and isinstance(v, list):
            merged = list(result[k])
            for item in v:
                if item not in merged:
                    merged.append(item)
            result[k] = merged
        elif isinstance(v, dict):
            result[k] = deep_merge(v, {}, concat_lists=concat_lists)
        elif isinstance(v, list):
            result[k] = list(v)
        else:
            result[k] = v
    return result


def strip_accents(text: str) -> str:
    """Fold Unicode accents/diacritics to ASCII-like base characters for FR/EN search."""
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def tokenize_search(text: str) -> list[str]:
    """Return accent-folded lowercase word tokens."""
    return re.findall(r"[a-z0-9_]+", strip_accents(text).lower())


def score_text_relevance(query: str, fields: list[str]) -> tuple[int, int]:
    """Compute (distinct_matched_terms, total_term_hits) with accent folding and word boundaries."""
    q_terms = list(dict.fromkeys(tokenize_search(query)))
    if not q_terms:
        return (1, 1)
    hay_norm = strip_accents(" ".join(f for f in fields if f)).lower()
    hay_tokens = tokenize_search(hay_norm)
    token_counts: dict[str, int] = {}
    for tok in hay_tokens:
        token_counts[tok] = token_counts.get(tok, 0) + 1
    matched_terms = 0
    total_hits = 0
    for term in q_terms:
        exact = token_counts.get(term, 0)
        if exact > 0:
            matched_terms += 1
            total_hits += exact * 2
        elif len(term) >= 4:
            # Prefix match on longer terms (e.g. 'securit' matches 'securite')
            pref_hits = sum(cnt for tok, cnt in token_counts.items() if tok.startswith(term))
            if pref_hits > 0:
                matched_terms += 1
                total_hits += pref_hits
    return (matched_terms, total_hits)


def desc_sort_key(iso_ts: str | None) -> tuple[int, ...]:
    """Invert an ISO-8601 timestamp string for descending lexicographical ordering."""
    s = iso_ts or ""
    return tuple(-ord(c) for c in s)

"""Utility condivise dai server MCP di OpenCode.

Nessuna dipendenza esterna oltre alla stdlib: i server devono partire anche se
il venv non e' stato creato o se un tool di sistema manca.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

# tool_output.max_bytes in opencode.json e' 40960: restiamo sotto.
MAX_RESPONSE_BYTES = 36000

PROJECT_MARKERS = (".git", ".opencode", ".hg", ".svn")

EXCLUDED_DIRS = {
    ".git",
    ".hg",
    ".svn",
    ".opencode",
    "node_modules",
    "vendor",
    "target",
    "dist",
    "build",
    ".venv",
    "venv",
    "__pycache__",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".tox",
    ".idea",
    ".vscode",
    ".next",
    ".nuxt",
    ".svelte-kit",
    ".cache",
    ".gradle",
    ".terraform",
    "coverage",
    "site-packages",
}

EXCLUDED_FILE_GLOBS = (
    ".env",
    ".env.*",
    "*.key",
    "*.pem",
    "*.p12",
    "*.pfx",
    "*.jks",
    "*.keystore",
    "id_rsa*",
    "id_ed25519*",
    "id_ecdsa*",
    ".netrc",
    ".pgpass",
    "credentials",
    "*.age",
    "*.gpg",
)

MANIFESTS = (
    "package.json",
    "pyproject.toml",
    "setup.py",
    "Cargo.toml",
    "go.mod",
    "composer.json",
    "Gemfile",
    "pom.xml",
    "build.gradle",
    "build.gradle.kts",
    "mix.exs",
    "deno.json",
    "bun.lockb",
)


def log(msg: str) -> None:
    """Log su stderr: stdout e' riservato al protocollo JSON-RPC."""
    print(f"[opencode-mcp] {msg}", file=sys.stderr, flush=True)


def is_excluded_file(name: str) -> bool:
    from fnmatch import fnmatch

    return any(fnmatch(name, pat) for pat in EXCLUDED_FILE_GLOBS)


def find_project_root(start: Path | None = None) -> Path | None:
    """Risale dal workspace fino alla radice del progetto.

    La home non e' mai una radice valida a meno che non contenga un vero `.git`:
    evita di creare `~/.opencode` per sbaglio quando la sessione e' aperta in $HOME.
    """
    home = Path.home().resolve()
    cur = (start or Path.cwd()).resolve()
    for candidate in (cur, *cur.parents):
        if any((candidate / m).exists() for m in PROJECT_MARKERS):
            if candidate == home and not (home / ".git").exists():
                return None
            return candidate
    return None


def resolve_workspace_path(raw: str, root: Path) -> Path:
    """Risolve un path relativo al workspace e verifica che resti dentro la radice."""
    p = Path(raw).expanduser()
    if not p.is_absolute():
        p = root / p
    resolved = p.resolve()
    if not is_relative_to(resolved, root):
        raise ValueError(f"path fuori dal progetto: {raw}")
    return resolved


def is_relative_to(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def iter_files(root: Path, limit: int | None = None):
    """Elenca i file del progetto saltando directory e file esclusi."""
    count = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in EXCLUDED_DIRS and not d.startswith(".stversions"))
        for name in sorted(filenames):
            if is_excluded_file(name):
                continue
            yield Path(dirpath) / name
            count += 1
            if limit is not None and count >= limit:
                return


def count_files(root: Path, limit: int = 200000) -> int:
    n = 0
    for _ in iter_files(root, limit=limit):
        n += 1
    return n


def package_roots(root: Path, max_depth: int = 6) -> list[str]:
    """Directory che contengono un manifest di progetto."""
    found: list[str] = []
    base_depth = len(root.parts)
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in EXCLUDED_DIRS]
        depth = len(Path(dirpath).parts) - base_depth
        if depth > max_depth:
            dirnames[:] = []
            continue
        if any(m in filenames for m in MANIFESTS):
            rel = os.path.relpath(dirpath, root)
            found.append("." if rel == "." else rel)
    return found


def which_any(*names: str) -> str | None:
    for name in names:
        found = shutil.which(name)
        if found:
            return found
    return None


def find_ctags() -> str | None:
    """Preferisce universal-ctags di Homebrew su macOS rispetto al BSD di sistema."""
    candidates = ["/opt/homebrew/bin/ctags", "/usr/local/bin/ctags", "/usr/bin/ctags"]
    for c in candidates:
        if os.path.isfile(c) and os.access(c, os.X_OK):
            out = run([c, "--version"], timeout=10)
            if "Universal Ctags" in (out[1] or ""):
                return c
    found = shutil.which("ctags")
    if found:
        out = run([found, "--version"], timeout=10)
        if "Universal Ctags" in (out[1] or ""):
            return found
    return None


def find_ast_grep() -> str | None:
    """`sg` su Linux e' setgroups: accettarlo solo se e' davvero ast-grep."""
    for name in ("ast-grep", "sg"):
        found = shutil.which(name)
        if not found:
            continue
        rc, out, err = run([found, "--version"], timeout=10)
        if "ast-grep" in (out or "").lower() or "ast-grep" in (err or "").lower():
            return found
    return None


def run(args: list[str], cwd: Path | str | None = None, timeout: int = 30, input_text: str | None = None):
    try:
        proc = subprocess.run(
            args,
            cwd=str(cwd) if cwd else None,
            input=input_text,
            capture_output=True,
            text=True,
            timeout=timeout,
            errors="replace",
        )
        return proc.returncode, proc.stdout, proc.stderr
    except FileNotFoundError:
        return 127, "", f"comando non trovato: {args[0]}"
    except subprocess.TimeoutExpired:
        return 124, "", f"timeout dopo {timeout}s: {' '.join(args[:3])}"


def _shrink(data):
    """Dimezza iterativamente la lista piu' lunga finche' il payload sta nel limite."""
    while True:
        text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        if len(text.encode("utf-8")) <= MAX_RESPONSE_BYTES:
            return data
        target = None
        target_len = 1
        stack = [data]
        while stack:
            node = stack.pop()
            if isinstance(node, dict):
                for value in node.values():
                    if isinstance(value, list) and len(value) > target_len:
                        target, target_len = value, len(value)
                    stack.append(value)
            elif isinstance(node, list):
                for value in node:
                    stack.append(value)
        if target is None:
            # Nessuna lista da tagliare: tronca la stringa piu' lunga.
            return _truncate_strings(data)
        del target[max(1, len(target) // 2):]
        if isinstance(data, dict):
            data.setdefault("truncated", True)


def _truncate_strings(data):
    limit = 2000
    if isinstance(data, dict):
        return {k: _truncate_strings(v) for k, v in data.items()}
    if isinstance(data, list):
        return [_truncate_strings(v) for v in data]
    if isinstance(data, str) and len(data) > limit:
        return data[:limit] + "\n...[troncato]"
    return data


def respond(data) -> str:
    """Serializza la risposta rispettando il limite di byte."""
    return json.dumps(_shrink(data), ensure_ascii=False, separators=(",", ":"))


def error(message: str) -> str:
    return respond({"error": message})


def snippet(text: str, max_lines: int = 5, max_chars: int = 400) -> str:
    lines = text.splitlines()[:max_lines]
    out = "\n".join(lines)
    if len(out) > max_chars:
        out = out[:max_chars] + " ..."
    return out


def fingerprint_file(path: Path) -> str:
    try:
        st = path.stat()
        return f"{st.st_size}:{int(st.st_mtime)}"
    except OSError:
        return "missing"


def git_info(root: Path) -> dict:
    if not (root / ".git").exists():
        return {}
    rc, out, _ = run(["git", "-C", str(root), "rev-parse", "--short", "HEAD"], timeout=10)
    if rc != 0:
        return {}
    info = {"commit": out.strip()}
    rc, out, _ = run(["git", "-C", str(root), "branch", "--show-current"], timeout=10)
    if rc == 0:
        info["branch"] = out.strip()
    rc, out, _ = run(["git", "-C", str(root), "status", "--porcelain"], timeout=20)
    if rc == 0:
        info["dirty_files"] = len([line for line in out.splitlines() if line.strip()])
    return info


def safe_json_load(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def atomic_write(path: Path, text: str, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    if mode is not None:
        os.chmod(tmp, mode)
    os.replace(tmp, path)


def normalize(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()

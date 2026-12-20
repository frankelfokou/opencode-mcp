#!/usr/bin/env python3
"""Server MCP `codebase`: scoperta strutturale del repository per OpenCode.

Separazione netta tra:
  - live   -> `search`, `references`, `structural` (rg / ast-grep a ogni chiamata)
  - cached -> `symbols`, `map` (indice ctags + manifest, invalidato per commit/mtime)

Le soglie del profilo S/M/L vivono qui, non nel prompt degli agenti.
"""

from __future__ import annotations

import json
import hashlib
import os
import re
import sys
import time
from fnmatch import fnmatch
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from common import (  # noqa: E402
    EXCLUDED_DIRS,
    EXCLUDED_FILE_GLOBS,
    MANIFESTS,
    count_files,
    error,
    find_ast_grep,
    find_ctags,
    find_project_root,
    git_info,
    is_relative_to,
    iter_files,
    log,
    package_roots,
    resolve_workspace_path,
    respond,
    run,
    safe_json_load,
    snippet,
    which_any,
)

from mcp.server.mcpserver import MCPServer  # noqa: E402

SERVER_NAME = "codebase"

# Soglie del profilo: unico posto in cui vivono.
PROFILE_LIMITS = {
    "S": {"files": 500, "packages": 2},
    "M": {"files": 5000, "packages": 10},
}
CACHE_TTL_SECONDS = 900
MAX_INDEXABLE_FILES = 20000


def project_root() -> Path:
    root = find_project_root()
    if root is None:
        raise RuntimeError(
            "nessuna radice di progetto trovata (manca .git o .opencode): "
            "apri la sessione dentro un repository"
        )
    return root


def cache_dir(root: Path) -> Path:
    """Cache fuori dal progetto: e' per macchina e rigenerabile.

    Dentro `.opencode/` finirebbe in git e, nei repo sotto Syncthing, verrebbe
    sincronizzata tra le macchine: due invalidazioni in conflitto per un file
    che si puo' ricostruire in millisecondi.
    """
    raw = os.environ.get("CODEBASE_CACHE")
    if raw:
        p = Path(raw).expanduser()
        if not p.is_absolute():
            p = root / p
        p = p.resolve()
        if not is_relative_to(p, root):
            raise RuntimeError(f"CODEBASE_CACHE fuori dal progetto: {p}")
        return p
    base = Path(os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache"))
    digest = hashlib.sha256(str(root).encode()).hexdigest()[:12]
    return base / "opencode" / "codebase" / digest


def profile_for(files: int, packages: int) -> str:
    if files <= PROFILE_LIMITS["S"]["files"] and packages <= PROFILE_LIMITS["S"]["packages"]:
        return "S"
    if files <= PROFILE_LIMITS["M"]["files"] and packages <= PROFILE_LIMITS["M"]["packages"]:
        return "M"
    return "L"


def rg_excludes() -> list[str]:
    args: list[str] = []
    for d in sorted(EXCLUDED_DIRS):
        args += ["--glob", f"!**/{d}/**"]
    for pat in EXCLUDED_FILE_GLOBS:
        args += ["--glob", f"!**/{pat}"]
    return args


def parse_rg_json(stdout: str, root: Path, limit: int) -> list[dict]:
    hits: list[dict] = []
    for line in stdout.splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if obj.get("type") != "match":
            continue
        data = obj.get("data", {})
        path = data.get("path", {}).get("text", "")
        text = (data.get("lines", {}) or {}).get("text", "")
        hits.append(
            {
                "path": os.path.relpath(path, root) if os.path.isabs(path) else path,
                "line": data.get("line_number"),
                "text": snippet(text, max_lines=3),
            }
        )
        if len(hits) >= limit:
            break
    return hits


def python_search(root: Path, pattern: str, limit: int, fixed: bool, globs: list[str] | None = None) -> list[dict]:
    """Fallback quando ripgrep non e' installato."""
    rx = None
    if not fixed:
        try:
            rx = re.compile(pattern)
        except re.error as exc:
            raise RuntimeError(f"regex non valida: {exc}") from exc
    hits: list[dict] = []
    for path in iter_files(root):
        if globs and not any(path.match(g) for g in globs):
            continue
        try:
            if path.stat().st_size > 2_000_000:
                continue
            content = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for lineno, line in enumerate(content.splitlines(), 1):
            matched = (pattern in line) if fixed else bool(rx and rx.search(line))
            if matched:
                hits.append(
                    {
                        "path": str(path.relative_to(root)),
                        "line": lineno,
                        "text": snippet(line, max_lines=1),
                    }
                )
                if len(hits) >= limit:
                    return hits
    return hits


def rg_search(root: Path, pattern: str, limit: int, fixed: bool, word: bool = False,
              globs: list[str] | None = None) -> list[dict]:
    rg = which_any("rg")
    if not rg:
        return python_search(root, pattern, limit, fixed, globs)
    args = [rg, "--json", "--color", "never", "--no-messages", "--max-count", str(max(limit, 10))]
    if fixed:
        args.append("--fixed-strings")
    if word:
        args.append("--word-regexp")
    args += rg_excludes()
    for g in globs or []:
        args += ["--glob", g]
    args += ["-e", pattern, "."]
    rc, out, err = run(args, cwd=root, timeout=45)
    if rc not in (0, 1) and not out:
        raise RuntimeError(err.strip() or f"rg ha fallito con codice {rc}")
    return parse_rg_json(out, root, limit)


# --------------------------------------------------------------------------- #
# Indice ctags (cache)
# --------------------------------------------------------------------------- #

def index_fingerprint(root: Path) -> dict:
    info = git_info(root)
    return {
        "commit": info.get("commit", ""),
        "dirty": info.get("dirty_files", 0),
        "branch": info.get("branch", ""),
    }


def build_index(root: Path, fingerprint: dict | None = None) -> dict:
    cdir = cache_dir(root)
    cdir.mkdir(parents=True, exist_ok=True)
    ctags = find_ctags()
    started = time.time()
    tags: list[dict] = []
    if fingerprint is None:
        fingerprint = index_fingerprint(root)
    if ctags:
        args = [
            ctags,
            "-R",
            "--output-format=json",
            "--fields=+nK",
            "--extras=+q",
            "-f",
            "-",
        ]
        for d in sorted(EXCLUDED_DIRS):
            args.append(f"--exclude={d}")
        for pat in EXCLUDED_FILE_GLOBS:
            args.append(f"--exclude={pat}")
        # Senza un path esplicito `ctags -R` non scende nell'albero.
        args.append(".")
        rc, out, err = run(args, cwd=root, timeout=120)
        if rc not in (0, 1):
            log(f"ctags: codice {rc}: {err.strip()[:200]}")
        for line in out.splitlines():
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if obj.get("_type") != "tag":
                continue
            tags.append(
                {
                    "name": obj.get("name", ""),
                    "name_l": (obj.get("name") or "").lower(),
                    "kind": obj.get("kind", ""),
                    "kind_l": (obj.get("kind") or "").lower(),
                    "path": obj.get("path", ""),
                    "path_l": (obj.get("path") or "").lower(),
                    "line": obj.get("line"),
                    "scope": obj.get("scope", ""),
                }
            )
    files = [str(p.relative_to(root)) for p in iter_files(root, limit=MAX_INDEXABLE_FILES)]
    index = {
        "v": 2,
        "built_at": int(time.time()),
        "duration_ms": int((time.time() - started) * 1000),
        "fingerprint": fingerprint,
        "ctags": ctags or "",
        "file_count": len(files),
        "tags": tags,
    }
    (cdir / "index.json").write_text(json.dumps(index), encoding="utf-8")
    return index


def load_index(root: Path, auto_refresh: bool = True) -> dict:
    cdir = cache_dir(root)
    path = cdir / "index.json"
    index = safe_json_load(path, None)
    if index is None:
        return build_index(root)
    if index.get("v") != 2:
        return build_index(root)
    if not auto_refresh:
        return index
    fp = index_fingerprint(root)
    stale = int(time.time()) - int(index.get("built_at", 0)) > CACHE_TTL_SECONDS
    if not stale:
        stale = index.get("fingerprint", {}).get("commit") != fp.get("commit")
    if stale and index.get("file_count", 0) <= MAX_INDEXABLE_FILES:
        return build_index(root, fingerprint=fp)
    return index


server = MCPServer(SERVER_NAME)


@server.tool()
def status() -> str:
    """Classifica il repository (profilo S/M/L) e riporta i tool disponibili.

    Chiamalo una volta per progetto prima di scegliere la strategia.
    """
    try:
        root = project_root()
        cdir = cache_dir(root)
        gi = git_info(root)
        fp = {"commit": gi.get("commit"), "dirty": gi.get("dirty_files")}
        status_cache_path = cdir / "status.json"
        cached = safe_json_load(status_cache_path, None)
        if cached and cached.get("fingerprint") == fp and cached.get("files") is not None:
            files = cached["files"]
            pkgs = cached.get("package_roots", [])
        else:
            files = count_files(root, limit=MAX_INDEXABLE_FILES + 1)
            pkgs = package_roots(root)
            cdir.mkdir(parents=True, exist_ok=True)
            status_cache_path.write_text(
                json.dumps({"fingerprint": fp, "files": files, "package_roots": pkgs}),
                encoding="utf-8",
            )
        index = safe_json_load(cdir / "index.json", None) or {}
        return respond(
            {
                "project": str(root),
                "profile": profile_for(files, len(pkgs)),
                "thresholds": PROFILE_LIMITS,
                "files": files,
                "files_capped": files > MAX_INDEXABLE_FILES,
                "package_roots": pkgs[:20],
                "package_root_count": len(pkgs),
                "git": gi,
                "tools": {
                    "rg": which_any("rg") or "",
                    "ctags": find_ctags() or "",
                    "ast_grep": find_ast_grep() or "",
                },
                "cache": {
                    "dir": str(cdir),
                    "index_age_s": (int(time.time()) - int(index["built_at"])) if index.get("built_at") else None,
                    "tag_count": len(index.get("tags", [])),
                },
            }
        )
    except Exception as exc:  # noqa: BLE001
        return error(str(exc))


@server.tool(name="map")
def map_tree(depth: int = 2, max_entries: int = 200) -> str:
    """Mappa le directory del progetto con il numero di file, senza leggere il codice."""
    try:
        root = project_root()
        depth = max(1, min(int(depth), 6))
        max_entries = max(10, min(int(max_entries), 500))
        base_depth = len(root.parts)
        entries = []
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames if d not in EXCLUDED_DIRS)
            current = Path(dirpath)
            level = len(current.parts) - base_depth
            if level >= depth:
                dirnames[:] = []
            rel = "." if current == root else str(current.relative_to(root))
            visible = [f for f in filenames if not any(fnmatch(f, p) for p in EXCLUDED_FILE_GLOBS)]
            if rel == "." or visible or dirnames:
                entries.append({"path": rel, "depth": level, "files": len(visible)})
            if len(entries) >= max_entries:
                break
        return respond({"project": str(root), "depth": depth, "entries": entries})
    except Exception as exc:  # noqa: BLE001
        return error(str(exc))


@server.tool()
def symbols(name: str = "", path: str = "", kind: str = "", limit: int = 200) -> str:
    """Cerca definizioni di simboli nell'indice ctags (cache).

    Args:
        name: sottostringa del nome (case-insensitive); vuoto = tutti.
        path: filtro sul path relativo.
        kind: filtro sul tipo ctags (function, class, variable, ...).
        limit: massimo numero di risultati.
    """
    try:
        root = project_root()
        limit = max(1, min(int(limit), 500))
        index = load_index(root)
        tags = index.get("tags", [])
        if not name and not path and not kind:
            hits = tags[:limit]
        else:
            needle = name.lower()
            path_needle = path.lower()
            kind_needle = kind.lower()
            hits = []
            for tag in tags:
                if needle and needle not in tag.get("name_l", tag.get("name", "").lower()):
                    continue
                if path_needle and path_needle not in tag.get("path_l", tag.get("path", "").lower()):
                    continue
                if kind_needle and kind_needle != tag.get("kind_l", (tag.get("kind") or "").lower()):
                    continue
                hits.append(tag)
                if len(hits) >= limit:
                    break
        return respond(
            {
                "project": str(root),
                "source": "ctags" if index.get("ctags") else "nessun ctags universal",
                "built_at": index.get("built_at"),
                "total_tags": len(index.get("tags", [])),
                "count": len(hits),
                "symbols": hits,
            }
        )
    except Exception as exc:  # noqa: BLE001
        return error(str(exc))


@server.tool()
def references(symbol: str, glob: str = "", limit: int = 200) -> str:
    """Occorrenze testuali di un simbolo (live, rg). Non e' un grafo semantico."""
    try:
        root = project_root()
        limit = max(1, min(int(limit), 500))
        globs = [glob] if glob else []
        if glob and ".." in glob:
            return error("glob non valido")
        hits = rg_search(root, symbol, limit, fixed=True, word=True, globs=globs)
        return respond(
            {
                "project": str(root),
                "symbol": symbol,
                "kind": "testuale",
                "count": len(hits),
                "references": hits,
            }
        )
    except Exception as exc:  # noqa: BLE001
        return error(str(exc))


@server.tool()
def search(query: str, glob: str = "", limit: int = 100, regex: bool = False) -> str:
    """Ricerca testuale live (rg) su tutto il progetto."""
    try:
        root = project_root()
        limit = max(1, min(int(limit), 300))
        globs = [glob] if glob else []
        if glob and ".." in glob:
            return error("glob non valido")
        hits = rg_search(root, query, limit, fixed=not regex, globs=globs)
        return respond({"project": str(root), "query": query, "regex": regex, "count": len(hits), "matches": hits})
    except Exception as exc:  # noqa: BLE001
        return error(str(exc))


@server.tool()
def structural(pattern: str, lang: str = "", limit: int = 100, path: str = ".") -> str:
    """Ricerca strutturale con ast-grep (live). Richiede il binario ast-grep."""
    try:
        root = project_root()
        limit = max(1, min(int(limit), 300))
        binary = find_ast_grep()
        if not binary:
            return error(
                "ast-grep non installato: `cargo install ast-grep --locked` (Linux) "
                "oppure `brew install ast-grep` (macOS)"
            )
        target = resolve_workspace_path(path, root)
        args = [binary, "run", "--pattern", pattern, "--json", "--color", "never"]
        if lang:
            args += ["--lang", lang]
        args.append(str(target))
        rc, out, err = run(args, cwd=root, timeout=60)
        if rc not in (0, 1) and not out:
            return error(err.strip() or f"ast-grep ha fallito con codice {rc}")
        matches = []
        text = out.strip()
        objects = []
        if text.startswith("["):
            try:
                objects = json.loads(text)
            except ValueError:
                objects = []
        else:
            for line in text.splitlines():
                try:
                    objects.append(json.loads(line))
                except ValueError:
                    continue
        for obj in objects[:limit]:
            rng = obj.get("range", {}).get("start", {})
            matches.append(
                {
                    "path": os.path.relpath(obj.get("file", ""), root) if obj.get("file") else "",
                    "line": (rng.get("line", 0) or 0) + 1,
                    "text": snippet(obj.get("text", ""), max_lines=4),
                }
            )
        return respond({"project": str(root), "pattern": pattern, "count": len(matches), "matches": matches})
    except Exception as exc:  # noqa: BLE001
        return error(str(exc))


@server.tool()
def dependencies() -> str:
    """Dipendenze dichiarate nei manifest del progetto (non un call graph)."""
    try:
        root = project_root()
        out = []
        for rel in package_roots(root)[:15]:
            base = root if rel == "." else root / rel
            for manifest in MANIFESTS:
                path = base / manifest
                if not path.is_file():
                    continue
                out.append({"manifest": str(path.relative_to(root)), **_parse_manifest(path)})
        return respond({"project": str(root), "count": len(out), "manifests": out})
    except Exception as exc:  # noqa: BLE001
        return error(str(exc))


def _parse_manifest(path: Path) -> dict:
    name = path.name
    try:
        if name.endswith(".json"):
            data = json.loads(path.read_text(encoding="utf-8"))
            deps = data.get("dependencies") or {}
            dev = data.get("devDependencies") or {}
            return {
                "name": data.get("name", ""),
                "dependencies": sorted(deps)[:40],
                "dev_dependencies_count": len(dev),
            }
        if name.endswith(".toml"):
            import tomllib

            data = tomllib.loads(path.read_text(encoding="utf-8"))
            project = data.get("project", {}) or data.get("package", {}) or {}
            deps = data.get("dependencies", {}) or {}
            return {
                "name": project.get("name", ""),
                "dependencies": sorted(deps)[:40],
            }
        if name == "go.mod":
            text = path.read_text(encoding="utf-8", errors="replace")
            mod = re.search(r"^module\s+(\S+)", text, re.M)
            reqs = re.findall(r"^\s*([\w./-]+)\s+v[\w.\-+]+", text, re.M)
            return {"name": mod.group(1) if mod else "", "dependencies": reqs[:40]}
        if name == "requirements.txt":
            lines = [l.strip() for l in path.read_text(encoding="utf-8", errors="replace").splitlines()]
            return {"dependencies": [l for l in lines if l and not l.startswith("#")][:40]}
    except Exception as exc:  # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {exc}"}
    return {}


@server.tool()
def reindex() -> str:
    """Ricostruisce l'indice ctags e la mappa dei file (forza l'invalidazione)."""
    try:
        root = project_root()
        index = build_index(root)
        return respond(
            {
                "project": str(root),
                "built_at": index["built_at"],
                "duration_ms": index["duration_ms"],
                "file_count": index["file_count"],
                "tag_count": len(index["tags"]),
                "ctags": index["ctags"],
                "cache_dir": str(cache_dir(root)),
            }
        )
    except Exception as exc:  # noqa: BLE001
        return error(str(exc))


def selftest() -> int:
    import tempfile

    with tempfile.TemporaryDirectory(prefix="codebase-selftest-") as tmp:
        root = Path(tmp).resolve()
        (root / ".git").mkdir()
        (root / "src").mkdir()
        (root / "src" / "main.py").write_text(
            "def hello(name):\n    return f'hi {name}'\n\n\nclass Greeter:\n    pass\n"
        )
        (root / "package.json").write_text('{"name":"demo","dependencies":{"left-pad":"1.0.0"}}')
        original = os.getcwd()
        os.chdir(root)
        try:
            st = json.loads(status())
            assert st["profile"] == "S", st
            assert st["files"] >= 2, st
            mp = json.loads(map_tree())
            assert any(e["path"] == "src" for e in mp["entries"]), mp
            refs = json.loads(references("hello"))
            assert any(r["line"] == 1 for r in refs["references"]), refs
            found = json.loads(search("Greeter"))
            assert found["count"] >= 1, found
            deps = json.loads(dependencies())
            assert deps["count"] >= 1, deps
            sym = json.loads(symbols())
            assert "symbols" in sym, sym
            print("codebase selftest: OK")
            return 0
        except Exception as exc:  # noqa: BLE001
            print(f"codebase selftest: FAIL {exc}", file=sys.stderr)
            return 1
        finally:
            os.chdir(original)


def main() -> None:
    if "--selftest" in sys.argv:
        sys.exit(selftest())
    log(f"avvio server {SERVER_NAME} (cwd={os.getcwd()})")
    server.run("stdio")


if __name__ == "__main__":
    main()

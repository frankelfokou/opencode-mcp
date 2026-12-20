#!/usr/bin/env python3
"""Server MCP `memory`: memoria a due livelli e due scope.

L1 = MEMORY.md markdown, iniettato in ogni prompt tramite `instructions`.
L2 = memory.db SQLite/FTS5, interrogato con `memory_search`.

Scope:
  global   ~/.agents/memory/{MEMORY.md,global.db}   (uno per macchina/utente)
  project  <root>/.agents/memory/{MEMORY.md,memory.db}

La radice di progetto si trova risalendo dal cwd fino a una
`.agents/memory/MEMORY.md` gia' inizializzata (override: MEMORY_PROJECT_ROOT).
Senza progetto si lavora in solo scope globale.

`memory_promote` e' l'unico ponte L2 -> L1.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from common import (  # noqa: E402
    atomic_write,
    error,
    is_relative_to,
    log,
    normalize,
    respond,
)

from mcp.server.mcpserver import MCPServer  # noqa: E402

SERVER_NAME = "memory"
KINDS = ("decision", "finding", "convention", "gotcha", "reference", "task", "note")
DEFAULT_SECTION = "Decisioni"
MEMORY_SUBDIR = Path(".agents") / "memory"
PROJECT_MARKER = MEMORY_SUBDIR / "MEMORY.md"

NO_PROJECT_MSG = (
    "nessuna memoria di progetto attiva qui: manca `.agents/memory/MEMORY.md` "
    "e la directory non contiene `.agents/` né `openspec/`. Usa scope=global "
    "oppure esegui `memory_init`"
)

_L1_CACHE: dict[str, tuple[float, list[str]]] = {}

SCHEMA = """
CREATE TABLE IF NOT EXISTS facts (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  uid          TEXT NOT NULL UNIQUE,
  kind         TEXT NOT NULL DEFAULT 'note',
  title        TEXT NOT NULL,
  body         TEXT NOT NULL,
  tags         TEXT NOT NULL DEFAULT '',
  source       TEXT NOT NULL DEFAULT '',
  project      TEXT NOT NULL DEFAULT '',
  hash         TEXT NOT NULL,
  created_at   TEXT NOT NULL,
  updated_at   TEXT NOT NULL,
  deleted_at   TEXT,
  superseded_by TEXT
);
CREATE INDEX IF NOT EXISTS facts_hash_idx ON facts(hash);
CREATE INDEX IF NOT EXISTS facts_kind_idx ON facts(kind);
CREATE TABLE IF NOT EXISTS links (
  from_uid  TEXT NOT NULL,
  to_uid    TEXT NOT NULL,
  relation  TEXT NOT NULL DEFAULT 'related',
  created_at TEXT NOT NULL,
  PRIMARY KEY (from_uid, to_uid, relation)
);
CREATE TABLE IF NOT EXISTS meta (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
CREATE VIRTUAL TABLE IF NOT EXISTS facts_fts USING fts5(
  title, body, tags,
  content='facts',
  content_rowid='id',
  tokenize='unicode61 remove_diacritics 2'
);
CREATE TRIGGER IF NOT EXISTS facts_ai AFTER INSERT ON facts BEGIN
  INSERT INTO facts_fts(rowid, title, body, tags)
  VALUES (new.id, new.title, new.body, new.tags);
END;
CREATE TRIGGER IF NOT EXISTS facts_ad AFTER DELETE ON facts BEGIN
  INSERT INTO facts_fts(facts_fts, rowid, title, body, tags)
  VALUES ('delete', old.id, old.title, old.body, old.tags);
END;
CREATE TRIGGER IF NOT EXISTS facts_au AFTER UPDATE ON facts BEGIN
  INSERT INTO facts_fts(facts_fts, rowid, title, body, tags)
  VALUES ('delete', old.id, old.title, old.body, old.tags);
  INSERT INTO facts_fts(rowid, title, body, tags)
  VALUES (new.id, new.title, new.body, new.tags);
END;
"""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --------------------------------------------------------------------------
# Path e scope
# --------------------------------------------------------------------------


def home() -> Path:
    """Home risolta a ogni chiamata: rende il selftest isolabile."""
    return Path.home()


def global_dir() -> Path:
    return home() / MEMORY_SUBDIR


def project_memory_dir(root: Path) -> Path:
    return root / MEMORY_SUBDIR


def scope_dir(scope: str, root: Path | None = None) -> Path:
    if scope == "global":
        return global_dir()
    if scope == "project":
        if root is None:
            raise RuntimeError(NO_PROJECT_MSG)
        return project_memory_dir(root)
    raise RuntimeError(f"scope sconosciuto: {scope}")


def agents_dir_is_global_link(root: Path) -> bool:
    """`.agents` è un symlink (tipicamente a ~/.agents): non è un progetto."""
    return (root / ".agents").is_symlink()


def project_root(start: Path | None = None) -> Path | None:
    """Radice della memoria di progetto, oppure None.

    Un antenato (mai la home) è un progetto se ha almeno uno di questi segnali:
      - `.agents/memory/MEMORY.md` (memoria già inizializzata)
      - `.agents/` (directory reale, non symlink)
      - `openspec/`
    Override esplicito: MEMORY_PROJECT_ROOT.
    """
    home_dir = home().resolve()
    override = os.environ.get("MEMORY_PROJECT_ROOT")
    if override:
        p = Path(override).expanduser().resolve()
        if not p.is_dir():
            raise RuntimeError(f"MEMORY_PROJECT_ROOT non e' una directory: {p}")
        if p == home_dir:
            raise RuntimeError(
                "MEMORY_PROJECT_ROOT non puo' essere la home: ~/.agents/memory e' "
                "lo scope globale"
            )
        if agents_dir_is_global_link(p):
            raise RuntimeError(
                f"MEMORY_PROJECT_ROOT={p} ha .agents symlink: la memoria di "
                "progetto colliderebbe con quella globale"
            )
        return p

    try:
        cur = (start or Path.cwd()).resolve()
    except OSError:
        # cwd cancellata mentre la sessione era aperta: nessun progetto.
        return None
    for candidate in (cur, *cur.parents):
        if candidate == home_dir or agents_dir_is_global_link(candidate):
            continue
        if (candidate / PROJECT_MARKER).is_file():
            return candidate
        if (candidate / ".agents").is_dir():
            return candidate
        if (candidate / "openspec").is_dir():
            return candidate
    return None


def project_initialized(root: Path | None) -> bool:
    """La memoria di progetto esiste davvero (L1 creata da memory_init)."""
    return root is not None and (root / PROJECT_MARKER).is_file()


def _legacy_path(raw: str, allowed: Path, name: str) -> Path:
    p = Path(raw).expanduser()
    if not p.is_absolute():
        p = Path.cwd() / p
    p = p.resolve()
    if not is_relative_to(p, allowed.resolve()):
        raise RuntimeError(
            f"{name}={raw} e' fuori dalla directory dello scope ({allowed}): "
            "rimuovi la variabile o punta dentro lo scope"
        )
    return p


def db_path(scope: str, root: Path | None = None) -> Path:
    d = scope_dir(scope, root)
    raw = os.environ.get("MEMORY_DB")
    if raw:
        return _legacy_path(raw, d, "MEMORY_DB")
    return d / ("global.db" if scope == "global" else "memory.db")


def memory_md_path(scope: str, root: Path | None = None) -> Path:
    d = scope_dir(scope, root)
    raw = os.environ.get("MEMORY_MD")
    if raw:
        return _legacy_path(raw, d, "MEMORY_MD")
    return d / "MEMORY.md"


def memory_header() -> str:
    template = Path(__file__).resolve().parent.parent / "templates" / "MEMORY.md"
    try:
        return template.read_text(encoding="utf-8")
    except OSError:
        return MEMORY_HEADER


def connect(scope: str, root: Path | None = None) -> sqlite3.Connection:
    path = db_path(scope, root)
    path.parent.mkdir(parents=True, exist_ok=True)
    fresh = not path.exists()
    conn = sqlite3.connect(str(path), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=10000")
    if fresh:
        conn.executescript(SCHEMA)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute(
            "INSERT INTO meta(key, value) VALUES('schema', '1') ON CONFLICT(key) DO NOTHING"
        )
        conn.commit()
        ensure_gitignore(path.parent)
    for suffix in ("", "-wal", "-shm"):
        try:
            os.chmod(str(path) + suffix, 0o600)
        except OSError:
            pass
    return conn


def ensure_gitignore(directory: Path) -> None:
    gi = directory / ".gitignore"
    if gi.exists():
        return
    atomic_write(gi, "# memoria L2: locale alla macchina, mai committata\n*.db\n*.db-wal\n*.db-shm\n")


def init_scope(scope: str, path: str | Path = ".") -> dict:
    """Crea (idempotente) la memoria L1 e l'impalcatura L2 di uno scope."""
    if scope == "global":
        d = global_dir()
        l2 = db_path("global")
    elif scope == "project":
        base = Path(path).expanduser().resolve()
        if agents_dir_is_global_link(base):
            raise RuntimeError(
                f"{base / '.agents'} e' un symlink: la memoria di progetto non "
                "puo' viverci (scriverebbe in quella globale). Rendi .agents "
                "una directory reale."
            )
        d = project_memory_dir(base)
        l2 = db_path("project", base)
    else:
        raise RuntimeError(f"scope sconosciuto: {scope}")

    l1 = d / "MEMORY.md"
    created = not l1.exists()
    d.mkdir(parents=True, exist_ok=True)
    if created:
        atomic_write(l1, memory_header())
    ensure_gitignore(d)
    return {
        "status": "created" if created else "already_initialized",
        "scope": scope,
        "l1": str(l1),
        "l2": str(l2),
    }


def ensure_global() -> dict:
    """Il globale deve sempre esistere: L1, .gitignore e DB con schema."""
    result = init_scope("global")
    conn = connect("global")
    conn.close()
    return result


# --------------------------------------------------------------------------
# Ricerca
# --------------------------------------------------------------------------


def make_uid(kind: str, title: str, body: str) -> str:
    digest = hashlib.sha256(f"{kind}|{normalize(title)}|{normalize(body)}".encode()).hexdigest()
    return digest[:16]


def fts_query(query: str) -> str | None:
    tokens = re.findall(r"[\w./+-]+", query, re.UNICODE)
    tokens = [t for t in tokens if len(t) > 1]
    if not tokens:
        return None
    return " OR ".join('"' + t.replace('"', "") + '"' for t in tokens)


def row_to_dict(row: sqlite3.Row, full: bool = False) -> dict:
    data = {
        "uid": row["uid"],
        "kind": row["kind"],
        "title": row["title"],
        "tags": row["tags"],
        "source": row["source"],
        "updated_at": row["updated_at"],
    }
    if full:
        data["body"] = row["body"]
        data["created_at"] = row["created_at"]
        data["superseded_by"] = row["superseded_by"]
        data["deleted_at"] = row["deleted_at"]
        data["project"] = row["project"]
    else:
        data["excerpt"] = row["body"][:240]
    return data


def search_l1(scope: str, root: Path | None, tokens: list[str], limit: int) -> list[dict]:
    path = memory_md_path(scope, root)
    if not path.exists():
        return []
    key = str(path)
    try:
        mtime = path.stat().st_mtime
    except OSError:
        mtime = 0
    cached = _L1_CACHE.get(key)
    if cached and cached[0] == mtime:
        lines = cached[1]
    else:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        _L1_CACHE[key] = (mtime, lines)
    hits = []
    for lineno, line in enumerate(lines, 1):
        low = line.lower()
        score = sum(1 for t in tokens if t.lower() in low)
        if score:
            hits.append(
                {
                    "level": "L1",
                    "scope": scope,
                    "path": str(path),
                    "line": lineno,
                    "score": score,
                    "text": line.strip()[:400],
                }
            )
    hits.sort(key=lambda h: -h["score"])
    return hits[:limit]


def read_section(text: str, section: str) -> tuple[int, int] | None:
    """Restituisce (inizio, fine) del corpo della sezione `## section`."""
    lines = text.splitlines(keepends=True)
    start = None
    offset = 0
    begin = end = 0
    for line in lines:
        if line.startswith("## "):
            title = line[3:].strip().lower()
            if start is not None:
                end = offset
                return begin, end
            if title == section.strip().lower():
                start = offset
                begin = offset + len(line)
        offset += len(line)
    if start is None:
        return None
    return begin, len(text)


MEMORY_HEADER = """# Memoria

<!-- L1: fatti stabili. Le voci promosse da memory_promote portano un
     marcatore "mem:<uid>" e non vanno riscritte a mano. -->

## Decisioni

## Convenzioni

## Trappole note

## Riferimenti
"""


def promote_to_md(
    scope: str, root: Path | None, uid: str, title: str, body: str, section: str
) -> dict:
    path = memory_md_path(scope, root)
    text = path.read_text(encoding="utf-8") if path.exists() else MEMORY_HEADER
    marker = f"<!-- mem:{uid} -->"
    if marker in text:
        return {"status": "already_present", "path": str(path), "uid": uid}

    one_line = normalize(body)
    # `summary` e' il corpo della riga: se il chiamante ci ha gia' messo il
    # titolo in grassetto (errore ricorrente), lo si toglie invece di
    # duplicarlo nell'L1.
    title_clean = normalize(title)
    for prefix in (f"**{title_clean}** —", f"**{title_clean}** -", f"{title_clean} —"):
        if one_line.startswith(prefix):
            one_line = one_line[len(prefix):].strip()
            break
    if len(one_line) > 400:
        one_line = one_line[:400] + " ..."
    bullet = f"- **{title_clean}** — {one_line} {marker}\n"

    span = read_section(text, section)
    if span is None or span[1] == len(text):
        # Sezione assente o ultima: appenda in coda senza riscrivere tutto il file.
        if not path.exists():
            atomic_write(path, MEMORY_HEADER + f"\n## {section}\n\n{bullet}")
        else:
            needs_nl = False
            if path.stat().st_size > 0:
                with open(path, "rb") as fh:
                    fh.seek(-1, os.SEEK_END)
                    needs_nl = fh.read(1) != b"\n"
            with open(path, "a", encoding="utf-8") as fh:
                if needs_nl:
                    fh.write("\n")
                if span is None:
                    fh.write(f"\n## {section}\n\n{bullet}")
                else:
                    fh.write(bullet)
        return {"status": "promoted", "path": str(path), "uid": uid, "section": section}

    begin, end = span
    # Inserisce in fondo alla sezione, prima della riga vuota finale.
    chunk = text[begin:end]
    stripped = chunk.rstrip("\n")
    tail_newlines = chunk[len(stripped):]
    if not stripped.strip():
        new_chunk = "\n" + bullet + "\n"
    else:
        new_chunk = stripped + "\n" + bullet + tail_newlines
    text = text[:begin] + new_chunk + text[end:]

    atomic_write(path, text)
    return {"status": "promoted", "path": str(path), "uid": uid, "section": section}


# --------------------------------------------------------------------------
# Risoluzione degli scope
# --------------------------------------------------------------------------


def parse_scope(raw: str, allow_all: bool = False) -> str:
    s = (raw or ("all" if allow_all else "auto")).strip().lower()
    valid = {"auto", "global", "project"}
    if allow_all:
        valid.add("all")
    if s not in valid:
        raise RuntimeError(
            f"scope non valido: {raw} (usa {'all|' if allow_all else ''}auto|global|project)"
        )
    return s


def write_scope(raw: str) -> tuple[str, Path | None]:
    s = parse_scope(raw)
    root = project_root()
    if s == "auto":
        return ("project", root) if root is not None else ("global", None)
    if s == "project":
        if root is None:
            raise RuntimeError(NO_PROJECT_MSG)
        return ("project", root)
    return ("global", None)


def read_scopes(raw: str) -> list[tuple[str, Path | None]]:
    """Scope interrogabili. Non crea nulla: il progetto entra solo se inizializzato."""
    s = parse_scope(raw, allow_all=True)
    root = project_root()
    initialized = project_initialized(root)
    if s == "project":
        if not initialized:
            raise RuntimeError(NO_PROJECT_MSG)
        return [("project", root)]
    if s == "global":
        return [("global", None)]
    scopes: list[tuple[str, Path | None]] = []
    if initialized:
        scopes.append(("project", root))
    scopes.append(("global", None))
    return scopes


def find_fact(uid: str, scopes: list[tuple[str, Path | None]]):
    for scope, root in scopes:
        conn = connect(scope, root)
        try:
            row = conn.execute(
                "SELECT * FROM facts WHERE uid = ? OR CAST(id AS TEXT) = ?", (uid, uid)
            ).fetchone()
        finally:
            conn.close()
        if row is not None:
            return scope, root, row
    return None


server = MCPServer(SERVER_NAME)


# --------------------------------------------------------------------------
# Tool
# --------------------------------------------------------------------------


@server.tool()
def init(scope: str = "project", path: str = ".") -> str:
    """Inizializza la memoria di uno scope (idempotente).

    Args:
        scope: "project" (default) crea <path>/.agents/memory/, "global" crea
            o verifica ~/.agents/memory/. Il globale esiste comunque sempre.
        path: directory del progetto, usata solo con scope=project.
    """
    try:
        return respond(init_scope(scope, path))
    except Exception as exc:  # noqa: BLE001
        return error(str(exc))


@server.tool()
def search(query: str = "", kind: str = "", limit: int = 20, scope: str = "all") -> str:
    """Cerca nella memoria del progetto e in quella globale.

    Args:
        query: testo libero; vuoto restituisce i fatti piu' recenti.
        kind: filtra per tipo (decision, finding, convention, gotcha, reference, task, note).
        limit: numero massimo di risultati per livello e per scope.
        scope: "all" (default) interroga globale e progetto, "global" solo
            globale, "project" solo progetto.
    """
    try:
        limit = max(1, min(int(limit), 100))
        scopes = read_scopes(scope)
        results: list[dict] = []
        for sc, root in scopes:
            if query:
                tokens = re.findall(r"[\w./+-]+", query)
                if tokens:
                    results.extend(search_l1(sc, root, tokens, limit))
        for sc, root in scopes:
            conn = connect(sc, root)
            try:
                params: list = []
                if query:
                    match = fts_query(query)
                    if match is None:
                        continue
                    sql = (
                        "SELECT f.*, bm25(facts_fts) AS score FROM facts_fts "
                        "JOIN facts f ON f.id = facts_fts.rowid "
                        "WHERE facts_fts MATCH ? AND f.deleted_at IS NULL "
                        "AND f.superseded_by IS NULL"
                    )
                    params.append(match)
                    if kind:
                        sql += " AND f.kind = ?"
                        params.append(kind)
                    sql += " ORDER BY score LIMIT ?"
                    params.append(limit)
                    rows = conn.execute(sql, params).fetchall()
                else:
                    sql = "SELECT * FROM facts WHERE deleted_at IS NULL AND superseded_by IS NULL"
                    if kind:
                        sql += " AND kind = ?"
                        params.append(kind)
                    sql += " ORDER BY updated_at DESC LIMIT ?"
                    params.append(limit)
                    rows = conn.execute(sql, params).fetchall()
                for row in rows:
                    item = row_to_dict(row)
                    item["level"] = "L2"
                    item["scope"] = sc
                    results.append(item)
            finally:
                conn.close()
        root = project_root()
        return respond(
            {
                "project": {
                    "root": str(root) if root else None,
                    "initialized": project_initialized(root),
                },
                "scopes": [sc for sc, _ in scopes],
                "count": len(results),
                "results": results,
            }
        )
    except Exception as exc:  # noqa: BLE001
        return error(str(exc))


@server.tool()
def get(uid: str, scope: str = "auto") -> str:
    """Restituisce un fatto completo, con link, scope di provenienza e voce L1."""
    try:
        found = find_fact(uid, read_scopes(scope))
        if found is None:
            return error(f"fatto non trovato: {uid}")
        sc, root, row = found
        data = row_to_dict(row, full=True)
        data["scope"] = sc
        conn = connect(sc, root)
        try:
            data["links"] = [
                dict(r)
                for r in conn.execute(
                    "SELECT to_uid, relation, created_at FROM links WHERE from_uid = ? "
                    "UNION ALL SELECT from_uid, relation, created_at FROM links WHERE to_uid = ?",
                    (row["uid"], row["uid"]),
                ).fetchall()
            ]
            data["supersedes"] = [
                r["uid"]
                for r in conn.execute(
                    "SELECT uid FROM facts WHERE superseded_by = ?", (row["uid"],)
                ).fetchall()
            ]
        finally:
            conn.close()
        path = memory_md_path(sc, root)
        if path.exists():
            marker = f"<!-- mem:{row['uid']} -->"
            for lineno, line in enumerate(
                path.read_text(encoding="utf-8", errors="replace").splitlines(), 1
            ):
                if marker in line:
                    data["promoted_at"] = {
                        "path": str(path),
                        "line": lineno,
                        "text": line.strip(),
                    }
                    break
        return respond(data)
    except Exception as exc:  # noqa: BLE001
        return error(str(exc))


@server.tool()
def write(
    kind: str,
    title: str,
    body: str,
    tags: str = "",
    source: str = "",
    supersedes: str = "",
    scope: str = "auto",
) -> str:
    """Scrive un fatto in memoria L2 (deduplicato per contenuto).

    Args:
        kind: decision, finding, convention, gotcha, reference, task o note.
        title: titolo breve e specifico.
        body: il fatto, con il perche' e i riferimenti a file/righe.
        tags: tag separati da virgola.
        source: da dove viene il fatto (file, comando, URL).
        supersedes: uid di un fatto precedente che questo sostituisce.
        scope: "auto" (default) = progetto se inizializzato, altrimenti
            globale; "global" = guideline valide ovunque; "project" = solo qui.
    """
    try:
        kind = (kind or "note").strip().lower()
        if kind not in KINDS:
            kind = "note"
        title = normalize(title)
        body = (body or "").strip()
        if not title or not body:
            return error("title e body sono obbligatori")
        sc, root = write_scope(scope)
        bootstrapped = False
        if sc == "project" and not project_initialized(root):
            # trigger: `.agents/` o `openspec/` rendono il progetto eleggibile,
            # la memoria nasce alla prima scrittura.
            init_scope("project", root)
            bootstrapped = True
        uid = make_uid(kind, title, body)
        conn = connect(sc, root)
        try:
            existing = conn.execute(
                "SELECT uid, deleted_at, superseded_by FROM facts WHERE hash = ?", (uid,)
            ).fetchone()
            if existing:
                if existing["deleted_at"] is None:
                    return respond({"status": "duplicate", "uid": existing["uid"], "scope": sc})
                if existing["superseded_by"]:
                    return error(
                        f"il fatto con questo contenuto e' stato sostituito da "
                        f"{existing['superseded_by']}: scrivi un contenuto nuovo"
                    )
                conn.execute(
                    "UPDATE facts SET deleted_at = NULL, updated_at = ? WHERE uid = ?",
                    (now(), uid),
                )
                conn.commit()
                return respond({"status": "restored", "uid": uid, "scope": sc})
            if supersedes:
                target = conn.execute(
                    "SELECT uid FROM facts WHERE uid = ?", (supersedes,)
                ).fetchone()
                if target is None:
                    return error(
                        f"supersedes={supersedes} non esiste nello scope {sc}"
                    )
            ts = now()
            if supersedes:
                conn.execute(
                    "UPDATE facts SET superseded_by = ?, updated_at = ? WHERE uid = ?",
                    (uid, ts, supersedes),
                )
            conn.execute(
                "INSERT INTO facts(uid, kind, title, body, tags, source, project, hash, "
                "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    uid,
                    kind,
                    title,
                    body,
                    tags,
                    source,
                    "" if sc == "global" else str(root),
                    uid,
                    ts,
                    ts,
                ),
            )
            conn.commit()
        finally:
            conn.close()
        payload = {
            "status": "written",
            "uid": uid,
            "kind": kind,
            "title": title,
            "scope": sc,
        }
        if bootstrapped:
            payload["bootstrapped"] = True
        return respond(payload)
    except Exception as exc:  # noqa: BLE001
        return error(str(exc))


@server.tool()
def link(from_uid: str, to_uid: str, relation: str = "related", scope: str = "auto") -> str:
    """Collega due fatti (relation: related, depends_on, contradicts, replaces)."""
    try:
        if relation not in ("related", "depends_on", "contradicts", "replaces"):
            return error(
                f"relation non valida: {relation} (usa related, depends_on, "
                "contradicts, replaces)"
            )
        scopes = read_scopes(scope)
        src = find_fact(from_uid, scopes)
        dst = find_fact(to_uid, scopes)
        if src is None:
            return error(f"fatto inesistente: {from_uid}")
        if dst is None:
            return error(f"fatto inesistente: {to_uid}")
        if src[0] != dst[0]:
            return error(
                f"i fatti stanno in scope diversi ({src[0]} e {dst[0]}): "
                "i link vivono dentro un solo scope"
            )
        conn = connect(src[0], src[1])
        try:
            conn.execute(
                "INSERT INTO links(from_uid, to_uid, relation, created_at) VALUES (?,?,?,?) "
                "ON CONFLICT DO NOTHING",
                (src[2]["uid"], dst[2]["uid"], relation, now()),
            )
            conn.commit()
        finally:
            conn.close()
        return respond(
            {
                "status": "linked",
                "from": src[2]["uid"],
                "to": dst[2]["uid"],
                "relation": relation,
                "scope": src[0],
            }
        )
    except Exception as exc:  # noqa: BLE001
        return error(str(exc))


@server.tool()
def delete(uid: str, hard: bool = False, scope: str = "auto") -> str:
    """Elimina un fatto. Default soft-delete; hard=True lo rimuove davvero."""
    try:
        found = find_fact(uid, read_scopes(scope))
        if found is None:
            return error(f"fatto non trovato: {uid}")
        sc, root, row = found
        conn = connect(sc, root)
        try:
            if hard:
                conn.execute("DELETE FROM facts WHERE uid = ?", (row["uid"],))
                conn.execute(
                    "DELETE FROM links WHERE from_uid = ? OR to_uid = ?", (row["uid"], row["uid"])
                )
            else:
                conn.execute(
                    "UPDATE facts SET deleted_at = ?, updated_at = ? WHERE uid = ?",
                    (now(), now(), row["uid"]),
                )
            conn.commit()
        finally:
            conn.close()
        return respond(
            {"status": "deleted", "uid": row["uid"], "hard": hard, "title": row["title"], "scope": sc}
        )
    except Exception as exc:  # noqa: BLE001
        return error(str(exc))


@server.tool()
def promote(
    uid: str, section: str = DEFAULT_SECTION, summary: str = "", scope: str = "auto"
) -> str:
    """Promuove un fatto L2 in MEMORY.md (L1), sotto la sezione indicata.

    E' l'unico modo per rendere un fatto stabile e condiviso. La promozione
    verso la L1 globale richiede scope=global esplicito.

    Args:
        uid: fatto da promuovere.
        section: sezione del MEMORY.md (default "Decisioni").
        summary: testo alternativo al body; se vuoto usa il body.
        scope: "auto" (default) usa lo scope in cui vive il fatto, ma per un
            fatto globale serve "global" esplicito.
    """
    try:
        requested = parse_scope(scope)
        found = find_fact(uid, read_scopes("all"))
        if found is None:
            return error(f"fatto non trovato: {uid}")
        fact_scope, root, row = found
        if row["deleted_at"]:
            return error(f"fatto eliminato: non promovibile ({row['uid']})")
        if requested == "auto":
            if fact_scope == "global":
                return error(
                    "il fatto e' nello scope globale: la L1 globale e' condivisa "
                    "tra le macchine, quindi la promozione richiede scope=global "
                    "esplicito"
                )
        elif requested != fact_scope:
            return error(
                f"il fatto vive nello scope {fact_scope}, non {requested}: "
                "usa scope=auto o lo scope corretto"
            )
        result = promote_to_md(
            fact_scope, root, row["uid"], row["title"], summary or row["body"], section
        )
        result["level"] = "L1"
        result["scope"] = fact_scope
        return respond(result)
    except Exception as exc:  # noqa: BLE001
        return error(str(exc))


# --------------------------------------------------------------------------
# Selftest
# --------------------------------------------------------------------------


def selftest() -> int:
    """Ciclo completo su HOME e progetti temporanei, senza toccare i dati reali."""
    from unittest import mock

    saved_env = {
        k: os.environ.pop(k)
        for k in ("MEMORY_PROJECT_ROOT", "MEMORY_DB", "MEMORY_MD")
        if k in os.environ
    }
    original_cwd = os.getcwd()
    with tempfile.TemporaryDirectory(prefix="memory-selftest-") as tmp:
        tmp_path = Path(tmp).resolve()
        fake_home = tmp_path / "home"
        fake_home.mkdir()
        project = tmp_path / "proj"
        (project / "src" / "deep").mkdir(parents=True)
        scratch = tmp_path / "scratch"
        scratch.mkdir()
        with mock.patch("pathlib.Path.home", return_value=fake_home):
            try:
                # 1. fuori da ogni progetto: solo globale, creato al volo
                _L1_CACHE.clear()
                os.chdir(scratch)
                assert project_root() is None
                ensure_global()
                gdir = fake_home / ".agents" / "memory"
                assert (gdir / "MEMORY.md").is_file(), "L1 globale mancante"
                assert (gdir / ".gitignore").is_file(), ".gitignore globale mancante"
                db = gdir / "global.db"
                assert db.is_file(), "DB globale mancante"
                for suffix in ("", "-wal", "-shm"):
                    fdb = Path(str(db) + suffix)
                    if fdb.exists():
                        assert (fdb.stat().st_mode & 0o777) == 0o600, (
                            fdb,
                            oct(fdb.stat().st_mode & 0o777),
                        )

                w = json.loads(write("convention", "Regola globale", "tokencondiviso ovunque"))
                assert w["status"] == "written" and w["scope"] == "global", w
                g_uid = w["uid"]
                s = json.loads(search("ovunque"))
                hit = [r for r in s["results"] if r.get("uid") == g_uid]
                assert hit and hit[0]["scope"] == "global" and hit[0]["level"] == "L2", s

                # 2. scrittura di progetto senza init: errore, nessun file
                os.chdir(project)
                bad = json.loads(write("note", "Senza init", "deve fallire", scope="project"))
                assert "memory_init" in bad.get("error", ""), bad
                assert not (project / ".agents").exists(), "init implicito non ammesso"

                # 3. init idempotente, DB non creato prima del primo write
                i1 = json.loads(init("project", "."))
                assert i1["status"] == "created" and i1["scope"] == "project", i1
                assert not (project / ".agents" / "memory" / "memory.db").exists()
                i2 = json.loads(init("project", "."))
                assert i2["status"] == "already_initialized", i2

                # 4. due scope: scrittura auto -> progetto, esplicita -> globale
                wp = json.loads(write("decision", "Scelta locale", "tokencondiviso solo qui"))
                assert wp["scope"] == "project", wp
                wg = json.loads(
                    write("convention", "Regola due", "tokencondiviso globale", scope="global")
                )
                assert wg["scope"] == "global", wg
                both = json.loads(search("tokencondiviso", scope="all"))
                scopes = {r["scope"] for r in both["results"] if r["level"] == "L2"}
                assert scopes == {"global", "project"}, both
                only_g = json.loads(search("tokencondiviso", scope="global"))
                assert {r["scope"] for r in only_g["results"]} == {"global"}, only_g

                # 5. trigger di progetto: `.agents/`, `openspec/`, sottocartella
                os.chdir(project / "src" / "deep")
                assert project_root() == project, project_root()
                finto = tmp_path / "finto"
                (finto / ".agents").mkdir(parents=True)
                os.chdir(finto)
                assert project_root() == finto, "`.agents/` non rilevata come progetto"
                assert not project_initialized(finto), "`.agents/` vuota non e' init"
                s_no = json.loads(search("tokencondiviso"))
                assert s_no["project"] == {"root": str(finto), "initialized": False}, s_no
                assert {r["scope"] for r in s_no["results"]} == {"global"}, s_no
                wf = json.loads(write("note", "Marker agents", "bootstrap da .agents"))
                assert wf["scope"] == "project" and wf.get("bootstrapped"), wf
                assert (finto / ".agents" / "memory" / "MEMORY.md").is_file()
                osp = tmp_path / "osp"
                (osp / "openspec").mkdir(parents=True)
                os.chdir(osp)
                assert project_root() == osp, "`openspec/` non rilevata come progetto"
                wo = json.loads(write("decision", "Marker openspec", "bootstrap da openspec"))
                assert wo["scope"] == "project" and wo.get("bootstrapped"), wo
                assert (osp / ".agents" / "memory" / "MEMORY.md").is_file()
                # senza marker e senza init: si resta nel globale
                solo = tmp_path / "solo"
                solo.mkdir()
                os.chdir(solo)
                assert project_root() is None
                ws = json.loads(write("note", "Senza marker", "resta globale"))
                assert ws["scope"] == "global", ws

                # 5b. una lettura non crea nulla, anche con marker presenti
                lett = tmp_path / "lett"
                (lett / "openspec").mkdir(parents=True)
                os.chdir(lett)
                sr = json.loads(search("qualsiasi"))
                assert sr["project"] == {"root": str(lett), "initialized": False}, sr
                json.loads(get("0000000000000000"))
                json.loads(search("x", scope="project"))
                assert not (lett / ".agents").exists(), "una lettura ha creato file"

                # 5c. due progetti: isolamento
                altro = tmp_path / "altro"
                (altro / "openspec").mkdir(parents=True)
                os.chdir(altro)
                w2 = json.loads(write("note", "Vicino", "token isolato"))
                assert w2["scope"] == "project" and w2.get("bootstrapped"), w2
                s2 = json.loads(search("tokencondiviso"))
                assert all(r["scope"] == "global" for r in s2["results"]), s2

                # 6. la home non e' mai un progetto
                os.chdir(fake_home)
                assert project_root() is None

                # 6b. `.agents` symlink non e' un progetto e init lo rifiuta
                linked = tmp_path / "linked"
                linked.mkdir()
                (linked / ".agents").symlink_to(
                    fake_home / ".agents", target_is_directory=True
                )
                os.chdir(linked)
                assert project_root() is None, "symlink .agents trattato come progetto"
                bad_init = json.loads(init("project", str(linked)))
                assert "symlink" in bad_init.get("error", ""), bad_init

                # 6c. MEMORY_PROJECT_ROOT non puo' puntare alla home
                os.environ["MEMORY_PROJECT_ROOT"] = str(fake_home)
                try:
                    bad_root = json.loads(search("x"))
                    assert "non puo' essere la home" in bad_root.get("error", ""), bad_root
                finally:
                    os.environ.pop("MEMORY_PROJECT_ROOT", None)

                # 7. promozione
                os.chdir(project)
                p1 = json.loads(promote(wp["uid"]))
                assert p1["status"] == "promoted" and p1["scope"] == "project", p1
                p2 = json.loads(promote(wp["uid"]))
                assert p2["status"] == "already_present", p2
                gp = json.loads(promote(g_uid))
                assert "scope=global" in gp.get("error", ""), gp
                before = (gdir / "MEMORY.md").read_text()
                gp2 = json.loads(promote(g_uid, scope="global"))
                assert gp2["status"] == "promoted" and gp2["scope"] == "global", gp2
                assert (gdir / "MEMORY.md").read_text() != before
                l1 = json.loads(search("tokencondiviso", scope="global"))
                assert any(r["level"] == "L1" for r in l1["results"]), l1

                # 8. duplicate, get con marker, delete, link
                dup = json.loads(write("decision", "Scelta locale", "tokencondiviso solo qui"))
                assert dup["status"] == "duplicate", dup
                got = json.loads(get(wp["uid"]))
                assert got["scope"] == "project" and "promoted_at" in got, got
                wk = json.loads(write("finding", "Fatto collegato", "dettaglio collegato"))
                lk = json.loads(link(wp["uid"], wk["uid"]))
                assert lk["status"] == "linked" and lk["scope"] == "project", lk
                cross = json.loads(link(wp["uid"], g_uid))
                assert "scope diversi" in cross.get("error", ""), cross
                dl = json.loads(delete(wk["uid"]))
                assert dl["status"] == "deleted", dl
                assert json.loads(get(wk["uid"])).get("deleted_at"), "soft delete non attivo"
                rs = json.loads(write("finding", "Fatto collegato", "dettaglio collegato"))
                assert rs["status"] == "restored" and rs["uid"] == wk["uid"], rs
                assert not json.loads(get(wk["uid"])).get("deleted_at"), "restore non attivo"

                # 9. MEMORY_DB fuori dallo scope e' un errore esplicito
                os.environ["MEMORY_DB"] = str(tmp_path / "evil.db")
                try:
                    bad = json.loads(write("note", "Env fuori scope", "deve fallire"))
                    assert "fuori dalla directory dello scope" in bad.get("error", ""), bad
                finally:
                    os.environ.pop("MEMORY_DB", None)
                assert not (tmp_path / "evil.db").exists()

                # .gitignore non deve nascondere la L1 del progetto
                gi = (project / ".agents" / "memory" / ".gitignore").read_text()
                assert "MEMORY.md" not in gi, gi
                assert not (project / ".agents" / "memory" / "memory.db").exists() or (
                    (project / ".agents" / "memory" / "memory.db").stat().st_mode & 0o777
                ) == 0o600

                print("memory selftest: OK")
                return 0
            except Exception as exc:  # noqa: BLE001
                print(f"memory selftest: FAIL {exc}", file=sys.stderr)
                return 1
            finally:
                os.chdir(original_cwd)
                _L1_CACHE.clear()
                os.environ.update(saved_env)


def cli_init(argv: list[str]) -> int:
    scope = "project"
    path = "."
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--global":
            scope = "global"
        elif arg == "--project":
            scope = "project"
        elif arg in ("--path", "-p"):
            i += 1
            if i >= len(argv):
                print("init: --path richiede un valore", file=sys.stderr)
                return 2
            path = argv[i]
        else:
            print(f"init: argomento sconosciuto: {arg}", file=sys.stderr)
            return 2
        i += 1
    try:
        print(json.dumps(init_scope(scope, path), ensure_ascii=False))
        return 0
    except Exception as exc:  # noqa: BLE001
        print(f"init: {exc}", file=sys.stderr)
        return 1


def main() -> None:
    argv = sys.argv[1:]
    if "--selftest" in argv:
        sys.exit(selftest())
    if argv and argv[0] == "init":
        sys.exit(cli_init(argv[1:]))
    try:
        ensure_global()
    except Exception as exc:  # noqa: BLE001
        print(f"memory: memoria globale non disponibile: {exc}", file=sys.stderr)
        sys.exit(1)
    log(f"avvio server {SERVER_NAME} (cwd={os.getcwd()})")
    server.run("stdio")


if __name__ == "__main__":
    main()

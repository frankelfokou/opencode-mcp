#!/usr/bin/env python3
"""Server MCP `obsidian`: ponte verso la CLI ufficiale di Obsidian.

La CLI (`obsidian`, Obsidian >= 1.15) parla con l'app aperta tramite il socket
`~/.obsidian-cli.sock`: la sintassi e' `obsidian <comando> chiave=valore ...`,
i valori con spazi restano un solo argomento perché qui passiamo un argv, non
una shell.

Due trappole della CLI, gestite qui:

- esce con codice 0 anche sugli errori, che stampano `Error: ...` su stdout;
- senza l'app risponde `The CLI is unable to find Obsidian...` su stderr.

Variabili d'ambiente:
  OBSIDIAN_CLI          percorso del binario (default: `obsidian` nel PATH)
  OBSIDIAN_VAULT        nome del vault da usare (default: vault attivo)
  OBSIDIAN_CLI_TIMEOUT  secondi per comando (default 90)

I tool restituiscono il testo della CLI (TSV o JSON come richiesto), troncato
sotto `tool_output.max_bytes`; gli errori tornano come {"error": "..."}.
Le operazioni distruttive richiedono `confirm=True`.
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from common import MAX_RESPONSE_BYTES, error, log, run  # noqa: E402

from mcp.server.mcpserver import MCPServer  # noqa: E402

SERVER_NAME = "obsidian"

CLI_ENV = "OBSIDIAN_CLI"
VAULT_ENV = "OBSIDIAN_VAULT"
DEFAULT_TIMEOUT = 90

CLI_CANDIDATES = (
    "/usr/local/bin/obsidian",
    "/opt/homebrew/bin/obsidian",
    "/Applications/Obsidian.app/Contents/MacOS/obsidian",
    str(Path.home() / "Applications/Obsidian.app/Contents/MacOS/obsidian"),
)

# Comandi che modificano la configurazione o la struttura del vault: via `cli`
# richiedono confirm=True, come i tool dedicati.
DESTRUCTIVE = {
    "command",
    "delete",
    "history:restore",
    "move",
    "plugin:disable",
    "plugin:install",
    "plugin:uninstall",
    "reload",
    "rename",
    "restart",
    "template:insert",
    "theme:install",
    "theme:set",
    "theme:uninstall",
    "workspace:delete",
    "workspace:load",
}

NO_APP_HINT = (
    "The CLI is unable to find Obsidian. Please make sure Obsidian is running "
    "and try again."
)


class ObsidianError(Exception):
    """Errore della CLI o dell'ambiente, riportato come {"error": ...}."""


def ensure_runtime_env() -> None:
    """Completa l'ambiente quando il client MCP parte con un env ridotto.

    La CLI cerca il socket in `$XDG_RUNTIME_DIR` (`…/.flatpak/<id>/xdg-run/
    .obsidian-cli.sock` con Obsidian in flatpak). I client MCP che usano
    `get_default_environment()` non passano quella variabile: senza, ogni
    comando risponde "The CLI is unable to find Obsidian".
    """
    if os.environ.get("XDG_RUNTIME_DIR") or sys.platform == "darwin":
        return
    candidate = Path(f"/run/user/{os.getuid()}")
    if not candidate.is_dir():
        return
    if any(candidate.glob("*/.obsidian-cli.sock")) or any(
        candidate.glob("*/*/*/.obsidian-cli.sock")
    ):
        os.environ["XDG_RUNTIME_DIR"] = str(candidate)


def timeout_seconds() -> int:
    raw = os.environ.get("OBSIDIAN_CLI_TIMEOUT", "")
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT
    return value if value > 0 else DEFAULT_TIMEOUT


def cli_path() -> str:
    """Percorso della CLI: env, PATH, poi i percorsi tipici delle due macchine."""
    explicit = os.environ.get(CLI_ENV, "").strip()
    if explicit:
        if not (os.path.isfile(explicit) and os.access(explicit, os.X_OK)):
            raise ObsidianError(f"{CLI_ENV}={explicit} non eseguibile")
        return explicit
    found = shutil.which("obsidian")
    if found:
        return found
    for candidate in CLI_CANDIDATES:
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    raise ObsidianError(
        "CLI `obsidian` non trovata: serve Obsidian >= 1.15 con la CLI attiva. "
        f"Imposta {CLI_ENV} con il percorso del binario."
    )


def call(args: list[str]) -> str:
    """Esegue un comando della CLI e restituisce l'output testuale."""
    if not args:
        raise ObsidianError("comando CLI vuoto")
    ensure_runtime_env()
    argv = [cli_path()]
    vault = os.environ.get(VAULT_ENV, "").strip()
    if vault:
        argv.append(f"vault={vault}")
    argv.extend(args)
    code, out, err = run(argv, timeout=timeout_seconds())
    text = (out or "").strip()
    stderr = (err or "").strip()
    if code == 127:
        raise ObsidianError(stderr or f"comando non trovato: {argv[0]}")
    if code != 0:
        raise ObsidianError(stderr or text or f"la CLI e' uscita con codice {code}")
    if NO_APP_HINT in text or NO_APP_HINT in stderr:
        raise ObsidianError(
            "Obsidian non raggiungibile: l'app deve essere aperta (e la CLI attiva)"
        )
    if text.startswith("Error:"):
        raise ObsidianError(text[len("Error:") :].strip() or "errore della CLI")
    if stderr.startswith("Error:"):
        raise ObsidianError(stderr[len("Error:") :].strip() or "errore della CLI")
    if not text and stderr:
        raise ObsidianError(stderr)
    return text


def truncate(text: str) -> str:
    if len(text) > MAX_RESPONSE_BYTES:
        return (
            text[:MAX_RESPONSE_BYTES]
            + f"\n... [troncato: {len(text)} byte totali; restringi la richiesta]"
        )
    return text


def target_args(target: str, *, create: bool = False) -> list[str]:
    """`folder/nota.md` -> path=..., nome semplice -> file=... (o name= in create)."""
    value = (target or "").strip()
    if not value:
        raise ObsidianError(
            "target mancante: path relativo al vault (`folder/nota.md`) o nome della nota"
        )
    if "/" in value:
        return [f"path={value}"]
    return [f"name={value}" if create else f"file={value}"]


def opt(key: str, value) -> list[str]:
    """Argomento facoltativo: `chiave=valore` solo se il valore c'e'."""
    if value is None or value == "" or value is False:
        return []
    if value is True:
        return [key]
    return [f"{key}={value}"]


def one_of(value: str, allowed: tuple[str, ...], label: str) -> str:
    value = (value or "").strip().lower()
    if value not in allowed:
        raise ObsidianError(f"{label}: valori ammessi {', '.join(allowed)}")
    return value


server = MCPServer(SERVER_NAME)


# --------------------------------------------------------------------------
# Vault in sola lettura
# --------------------------------------------------------------------------


@server.tool()
def vault_info(info: str = "") -> str:
    """Info sul vault: nome, path, numero file e cartelle, dimensione.

    Args:
        info: "name", "path", "files", "folders" o "size" per un solo valore;
            vuoto restituisce tutto.
    """
    try:
        return truncate(call(["vault", *opt("info", info)]))
    except Exception as exc:  # noqa: BLE001
        return error(str(exc))


@server.tool()
def list_files(folder: str = "", ext: str = "", total: bool = False) -> str:
    """Elenca i file del vault (path relativi), eventualmente filtrati.

    Args:
        folder: limita a una cartella (path relativo al vault).
        ext: estensione, per esempio "md" o ".base".
        total: restituisce solo il numero di file.
    """
    try:
        args = ["files", *opt("folder", folder), *opt("ext", ext), *opt("total", total)]
        return truncate(call(args))
    except Exception as exc:  # noqa: BLE001
        return error(str(exc))


@server.tool()
def folders(folder: str = "", total: bool = False) -> str:
    """Elenca le cartelle del vault.

    Args:
        folder: limita alle sottocartelle di questo path.
        total: restituisce solo il numero di cartelle.
    """
    try:
        return truncate(call(["folders", *opt("folder", folder), *opt("total", total)]))
    except Exception as exc:  # noqa: BLE001
        return error(str(exc))


@server.tool()
def search(
    query: str,
    folder: str = "",
    limit: int = 20,
    context: bool = False,
    case_sensitive: bool = False,
) -> str:
    """Cerca testo nel vault con l'indice di Obsidian (JSON).

    Args:
        query: testo da cercare.
        folder: limita la ricerca a una cartella.
        limit: numero massimo di file restituiti (default 20).
        context: True restituisce anche le righe che corrispondono.
        case_sensitive: True per ricerca sensibile al maiuscolo.
    """
    try:
        args = [("search:context" if context else "search"), f"query={query}"]
        args += opt("path", folder)
        args += opt("limit", max(1, min(int(limit), 500)))
        args += opt("case", case_sensitive)
        args += ["format=json"]
        return truncate(call(args))
    except Exception as exc:  # noqa: BLE001
        return error(str(exc))


@server.tool()
def list_tags(target: str = "", counts: bool = False, sort: str = "name", total: bool = False) -> str:
    """Tag del vault o di una nota.

    Args:
        target: nota singola (path o nome); vuoto = tutto il vault.
        counts: include il numero di occorrenze.
        sort: "name" (default) o "count".
        total: restituisce solo il numero di tag.
    """
    try:
        args = ["tags"]
        if target:
            args += target_args(target)
        args += opt("counts", counts) + opt("sort", sort) + opt("total", total)
        return truncate(call(args))
    except Exception as exc:  # noqa: BLE001
        return error(str(exc))


@server.tool()
def list_properties(target: str = "", name: str = "", counts: bool = False) -> str:
    """Proprietà (frontmatter) del vault o di una nota, in YAML.

    Args:
        target: nota singola (path o nome); vuoto = tutte le proprietà del vault.
        name: conta le occorrenze di una sola proprietà.
        counts: include il numero di occorrenze.
    """
    try:
        args = ["properties"]
        if target:
            args += target_args(target)
        args += opt("name", name) + opt("counts", counts) + ["format=yaml"]
        return truncate(call(args))
    except Exception as exc:  # noqa: BLE001
        return error(str(exc))


@server.tool()
def list_tasks(target: str = "", status: str = "", verbose: bool = False) -> str:
    """Task delle checkbox (`- [ ]`) del vault o di una nota (JSON).

    Args:
        target: nota o cartella (path o nome); vuoto = tutto il vault.
        status: "todo" o "done" per filtrare.
        verbose: raggruppa per file con i numeri di riga.
    """
    try:
        args = ["tasks"]
        if target:
            args += target_args(target)
        flag = (status or "").strip().lower()
        if flag in ("todo", "done"):
            args.append(flag)
        elif flag:
            args.append(f"status={flag}")
        args += opt("verbose", verbose) + ["format=json"]
        return truncate(call(args))
    except Exception as exc:  # noqa: BLE001
        return error(str(exc))


@server.tool()
def list_bases() -> str:
    """Elenca i file `.base` del vault."""
    try:
        return truncate(call(["bases"]))
    except Exception as exc:  # noqa: BLE001
        return error(str(exc))


@server.tool()
def query_base(target: str, view: str = "", format: str = "json") -> str:
    """Esegue una view di un file `.base` e ne restituisce i risultati.

    Args:
        target: path del file `.base`.
        view: nome della view; vuoto = prima view del file.
        format: "json" (default), "csv", "tsv", "md" o "paths".
    """
    try:
        fmt = one_of(format, ("json", "csv", "tsv", "md", "paths"), "format")
        args = ["base:query", *target_args(target), *opt("view", view), f"format={fmt}"]
        return truncate(call(args))
    except Exception as exc:  # noqa: BLE001
        return error(str(exc))


# --------------------------------------------------------------------------
# Nota
# --------------------------------------------------------------------------


@server.tool()
def read_note(target: str) -> str:
    """Legge il contenuto di una nota.

    Args:
        target: path relativo al vault (`folder/nota.md`) o nome della nota.
    """
    try:
        return truncate(call(["read", *target_args(target)]))
    except Exception as exc:  # noqa: BLE001
        return error(str(exc))


@server.tool()
def note_outline(target: str, format: str = "tree") -> str:
    """Titoli della nota, per orientarsi prima di modificarla.

    Args:
        target: path o nome della nota.
        format: "tree" (default), "md" o "json".
    """
    try:
        fmt = one_of(format, ("tree", "md", "json"), "format")
        return truncate(call(["outline", *target_args(target), f"format={fmt}"]))
    except Exception as exc:  # noqa: BLE001
        return error(str(exc))


@server.tool()
def note_links(target: str, direction: str = "outgoing", counts: bool = False) -> str:
    """Link in uscita o backlink di una nota (JSON).

    Args:
        target: path o nome della nota.
        direction: "outgoing" (default) o "incoming".
        counts: include il numero di link.
    """
    try:
        way = one_of(direction, ("outgoing", "incoming"), "direction")
        command = "links" if way == "outgoing" else "backlinks"
        args = [command, *target_args(target)]
        args += opt("counts", counts) + ["format=json"]
        return truncate(call(args))
    except Exception as exc:  # noqa: BLE001
        return error(str(exc))


# --------------------------------------------------------------------------
# Scrittura
# --------------------------------------------------------------------------


@server.tool()
def create_note(
    target: str,
    content: str = "",
    template: str = "",
    overwrite: bool = False,
    open: bool = False,
) -> str:
    """Crea una nota (o la riscrive con overwrite=True).

    Il file viene scritto da Obsidian: il linter del vault puo' riformattare il
    frontmatter subito dopo, e `obsidian-git` lo committa entro un minuto.

    Args:
        target: path relativo al vault (`folder/nota.md`) o nome del nuovo file.
        content: contenuto iniziale; `\\n` per gli a capo, `\\t` per le tab.
        template: nome di un template del vault da applicare.
        overwrite: True sovrascrive un file esistente.
        open: True apre la nota nell'interfaccia.
    """
    try:
        args = ["create", *target_args(target, create=True)]
        args += opt("template", template)
        if content:
            args.append(f"content={content}")
        args += opt("overwrite", overwrite) + opt("open", open)
        return truncate(call(args))
    except Exception as exc:  # noqa: BLE001
        return error(str(exc))


@server.tool()
def update_note(
    target: str,
    content: str,
    position: str = "append",
    heading: str = "",
    inline: bool = False,
) -> str:
    """Aggiunge testo a una nota esistente, in coda o in testa.

    Args:
        target: path o nome della nota.
        content: testo da aggiungere; `\\n` per gli a capo.
        position: "append" (default) o "prepend".
        heading: sezione (titolo) in cui inserire, invece che in fondo al file.
        inline: True aggiunge senza andare a capo.
    """
    try:
        way = one_of(position, ("append", "prepend"), "position")
        args = [way, *target_args(target), f"content={content}"]
        args += opt("heading", heading) + opt("inline", inline)
        return truncate(call(args))
    except Exception as exc:  # noqa: BLE001
        return error(str(exc))


@server.tool()
def set_property(
    target: str,
    name: str,
    value: str = "",
    type: str = "text",
    remove: bool = False,
) -> str:
    """Imposta o rimuove una proprietà del frontmatter di una nota.

    Il tipo della proprietà nuova finisce in `.obsidian/types.json` (file
    versionato del vault): e' un effetto atteso, non un errore.

    Args:
        target: path o nome della nota.
        name: nome della proprietà, come compare nel frontmatter.
        value: valore; per `type=list` usa una lista JSON, es. `["a","b"]`.
        type: "text" (default), "list", "number", "checkbox", "date", "datetime".
        remove: True rimuove la proprietà invece di impostarla.
    """
    try:
        if remove:
            args = ["property:remove", f"name={name}", *target_args(target)]
        else:
            kind = one_of(
                type, ("text", "list", "number", "checkbox", "date", "datetime"), "type"
            )
            args = ["property:set", f"name={name}", f"value={value}", f"type={kind}"]
            args += target_args(target)
        return truncate(call(args))
    except Exception as exc:  # noqa: BLE001
        return error(str(exc))


@server.tool()
def update_task(target: str, line: int = 0, status: str = "done", ref: str = "") -> str:
    """Cambia lo stato di un task: `done`, `todo`, `toggle` o un carattere.

    Args:
        target: path o nome della nota (ignorato se passi `ref`).
        line: riga del task nella nota (1-based), come riportata da `list_tasks`.
        status: "done" (default), "todo", "toggle" oppure un carattere di stato.
        ref: riferimento diretto `path/nota.md:riga` al posto di target+line.
    """
    try:
        args = ["task"]
        if ref:
            args.append(f"ref={ref}")
        else:
            args += target_args(target)
            if int(line) > 0:
                args.append(f"line={int(line)}")
        flag = (status or "").strip().lower()
        if flag in ("done", "todo", "toggle"):
            args.append(flag)
        elif len(flag) == 1:
            args.append(f"status={flag}")
        else:
            raise ObsidianError("status: usa done, todo, toggle o un singolo carattere")
        return truncate(call(args))
    except Exception as exc:  # noqa: BLE001
        return error(str(exc))


@server.tool()
def move_note(target: str, to: str, confirm: bool = False) -> str:
    """Sposta o rinomina una nota; Obsidian aggiorna i wikilink che la citano.

    Args:
        target: path o nome della nota.
        to: cartella di destinazione o nuovo path completo.
        confirm: deve essere True: cambia path e link del vault.
    """
    try:
        if not confirm:
            raise ObsidianError("operazione che cambia path e link: ripeti con confirm=True")
        return truncate(call(["move", *target_args(target), f"to={to}"]))
    except Exception as exc:  # noqa: BLE001
        return error(str(exc))


@server.tool()
def delete_note(target: str, permanent: bool = False, confirm: bool = False) -> str:
    """Cancella una nota.

    Args:
        target: path o nome della nota.
        permanent: True salta il cestino del vault e cancella davvero.
        confirm: deve essere True.
    """
    try:
        if not confirm:
            raise ObsidianError("cancellazione: ripeti con confirm=True")
        args = ["delete", *target_args(target)] + opt("permanent", permanent)
        return truncate(call(args))
    except Exception as exc:  # noqa: BLE001
        return error(str(exc))


@server.tool()
def cli(args: list[str], confirm: bool = False) -> str:
    """Esegue un comando qualsiasi della CLI, per quello che i tool non coprono.

    Esempi: `["commands"]`, `["history", "path=nota.md"]`, `["open",
    "path=nota.md"]`, `["plugin:list"]`, `["templates"]`, `["workspace"]`.

    Args:
        args: argv del comando, es. `["search", "query=foo", "format=json"]`.
        confirm: obbligatorio per i comandi che modificano il vault o la config
            (delete, move, rename, command, restart, plugin:*, theme:*, ...).
    """
    try:
        argv = [str(a) for a in (args or []) if str(a).strip()]
        if not argv:
            raise ObsidianError("argv vuoto: passa il comando come lista, es. ['vault']")
        verb = argv[0].strip()
        if verb in DESTRUCTIVE and not confirm:
            raise ObsidianError(f"`{verb}` modifica il vault: ripeti con confirm=True")
        return truncate(call(argv))
    except Exception as exc:  # noqa: BLE001
        return error(str(exc))


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------


def selftest() -> int:
    """`--selftest`: verifica CLI, vault e un comando in sola lettura."""
    try:
        exe = cli_path()
    except Exception as exc:  # noqa: BLE001
        print(f"obsidian selftest: FAIL {exc}", file=sys.stderr)
        return 1
    print(f"cli: {exe}")
    try:
        print("vault:", call(["vault", "info=name"]))
        print("files:", call(["vault", "info=files"]))
        print("read help:", call(["help", "read"]).splitlines()[0])
    except Exception as exc:  # noqa: BLE001
        print(f"obsidian selftest: FAIL {exc}", file=sys.stderr)
        return 1
    print("obsidian selftest: OK")
    return 0


def main() -> None:
    if "--selftest" in sys.argv[1:]:
        sys.exit(selftest())
    log(f"avvio server {SERVER_NAME} (cwd={os.getcwd()})")
    server.run("stdio")


if __name__ == "__main__":
    main()

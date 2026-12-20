# AGENTS.md — opencode-mcp (server MCP custom per OpenCode)

<!-- spec:2026-12-16 -->

Documentazione ingegneristica dei tre server MCP scritti a mano per OpenCode:
`memory`, `codebase`, `obsidian`. La guida utente è in `README.md`.

Ultimo aggiornamento: 2026-12-20.

## 1. Scopo e perimetro

| Dentro il perimetro | Fuori dal perimetro |
| --- | --- |
| codice dei tre server MCP (`memory_server.py`, `codebase_server.py`, `obsidian_server.py`, `common.py`) | configurazione delle macchine e deploy: sta nel repo privato `chezmoi` (symlink, wrapper, `opencode.json`) |
| test di fumo (handshake + `tools/list`) | dipendenze MCP: `requirements.txt` + venv per macchina `~/.local/share/opencode-mcp/venv` |
| documentazione e storia del progetto | server MCP di terzi (`github`, `datadog`, `browse`, `promptfoo`, `context7`) |

## 2. Architettura

```mermaid
flowchart LR
  OC[opencode] -->|"stdio JSON-RPC"| W["~/.local/bin/opencode-*-server"]
  W -->|"exec"| PY["venv/bin/python ~/.config/opencode/mcp/<s>.py"]
  PY -.->|"symlink"| REPO["~/Documents/opencode-mcp/<s>.py"]
  MEM[memory: SQLite+MD] --- PY
  RG["rg / ctags / ast-grep"] --- PY
  OBS["obsidian CLI via socket"] --- PY
```

Chezmoi applica il **symlink** `~/.config/opencode/mcp/<file>` verso
`~/Documents/opencode-mcp/<file>` (template in
`dot_config/opencode/mcp/symlink_*.tmpl`), i wrapper e la voce `mcp.servers`.
Il repo `opencode-mcp` non contiene configurazione di macchina.

### 2.0 Albero

```
opencode-mcp/
  common.py              utility condivise (stdlib; log, respond, path, rg/ctags)
  memory_server.py       MCP `memory`: L1 markdown + L2 SQLite/FTS5, scope global/project
  codebase_server.py     MCP `codebase`: live (rg/ast-grep) + cached (ctags/map/S/M/L)
  obsidian_server.py     MCP `obsidian`: ponte argv verso la CLI ufficiale dell'app
  requirements.txt       mcp>=2.3,<3 (venv per macchina, non versionato)
  test/run_tests.sh      suite unica: sintassi, venv, handshake 3 server
  test/smoke.py          harness initialize + tools/list su stdio
  README.md / AGENTS.md  guida utente + questo file
```

| File | Responsabilità | Punto di ingresso |
| --- | --- | --- |
| `memory_server.py` | memoria a due livelli e due scope | `main()` → `MCPServer("memory")` |
| `codebase_server.py` | scoperta strutturale del repo per agenti | `main()` → tool `status`/`map`/… |
| `obsidian_server.py` | CRUD note via CLI Obsidian | `main()` → `MCPServer("obsidian")` |
| `common.py` | utility senza dipendenze oltre stdlib | import dai tre server |

## 3. Contratto dei dati

| Voce | Formato / valore | Invariante |
| --- | --- | --- |
| Trasporto | JSON-RPC 2.0 su stdio, **una riga JSON per messaggio** | stdout solo JSON; log su stderr con prefisso `[opencode-mcp]` |
| Errori | `{"jsonrpc":"2.0","id":N,"error":{...}}` per protocollo; `{"error":"testo"}` nel risultato per errore applicativo | mai traceback su stdout |
| Risposta massima | `MAX_RESPONSE_BYTES = 36000` in `common.py` | sotto `tool_output.max_bytes` (40960) di `opencode.json` |
| Scope memory | `global` → `~/.agents/memory/{MEMORY.md,global.db}`; `project` → `<root>/.agents/memory/{MEMORY.md,memory.db}` | root trovata risalendo dal cwd, override `MEMORY_PROJECT_ROOT`; `promote` è l'unico ponte L2→L1 |
| Env obsidian | `OBSIDIAN_CLI`, `OBSIDIAN_VAULT`, `OBSIDIAN_CLI_TIMEOUT` (default 90 s) | la CLI esce 0 anche sugli errori: il server legge `Error:` su stdout e `unable to find Obsidian` su stderr |
| codebase live | `search`, `references`, `structural` | nessuna cache, rg/ast-grep a ogni chiamata |
| codebase cached | `symbols`, `map` (ctags + manifest) | invalidazione su commit/mtime; degrade pulito se ctags/ast-grep mancano |
| Venv | `~/.local/share/opencode-mcp/venv` | per macchina, escluso da git; creato da `run_onchange_after_opencode-mcp.sh.tmpl` in chezmoi con guard hash su `requirements.txt` |

Non garantito: disponibilità dell'app Obsidian (i tool falliscono con errore
esplicito se chiusa); `ast-grep`/`ctags` presenti su tutte le macchine; ordine
dei risultati di ricerca (dipendono da rg/fs); stabilità dell'API
`mcp.server.mcpserver` tra versioni major del pacchetto `mcp`.

## 4. Decisioni e motivazioni

| # | Decisione | Motivazione | Alternativa scartata |
| --- | --- | --- | --- |
| D1 | Progetto a sé (`frankelfokou/opencode-mcp`, privato); chezmoi applica symlink | il codice ha storia e test propri; la configurazione resta in chezmoi, senza doppioni (un solo file per server) | copia doppia chezmoi+repo (drift) |
| D2 | Venv per macchina, non versionato | binari per OS/arch; `requirements.txt` è l'unica fonte di verità e l'hash decide se ricrearlo | venv in git (inutile, enorme) |
| D3 | `common.py` solo stdlib | i server partono anche senza venv per i tool di sistema; solo `mcp` è esterno | utility con `click`/`pyyaml` |
| D4 | Protocollo a righe JSON su stdio | è quello che OpenCode si aspetta dai server locali; testabile a mano con `mcp-call` | framing Content-Length (LSP-style) |
| D5 | Test di fumo via stdio reale, non unit sui moduli | prova il contratto che conta (handshake + `tools/list`); il venv è esplicitamente richiesto | mock del server |
| D6 | Trasporto dell'output limitato a ~36 KB | sotto il taglio di `tool_output` di OpenCode; evita risposte enormi in contesto | nessun limite (overflow silenzioso) |

## 5. Rischi e limiti noti

| # | Rischio | Impatto | Mitigazione |
| --- | --- | --- | --- |
| R1 | Symlink che punta a clone assente | wrapper esce 127, server non parte | bootstrap: clone in `~/Documents/opencode-mcp` + `chezmoi apply`; il `run_onchange` di chezmoi clona se manca |
| R2 | `mcp` aggiornato con API rotta | import/`tools/list` falliscono | pin `mcp>=2.3,<3`; `test/run_tests.sh` rosso subito |
| R3 | CLI Obsidian assente/app chiusa | tool `obsidian` in errore | messaggio esplicito `{"error":...}`; env `OBSIDIAN_CLI` |
| R4 | `ctags`/`ast-grep` mancanti | `symbols`/`map`/`structural` degradano | errori espliciti per tool; `search`/`references` restano verificati su rg |
| R5 | `__pycache__` dentro il clone | rumore in git | `.gitignore` nel repo; in chezmoi `**/__pycache__/**` è ignorato |
| R6 | Due macchine che modificano il server insieme | conflitto git | `git-sync-rs` con ramo `git-sync/*`; raro (i server si toccano a mano) |

## 6. Comandi

```sh
bash ~/Documents/opencode-mcp/test/run_tests.sh     # suite unica
~/Documents/opencode-mcp/test/run_tests.sh          # idem (exec)
~/.local/bin/mcp-call list memory                   # tool di un server
~/.local/bin/mcp-call call memory search '{"query":"chezmoi"}'
printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"t","version":"0"}}}' \
  | ~/.local/bin/opencode-memory-server              # handshake a mano
tail -f ~/.local/share/opencode/log/*.log | grep -i mcp   # (opencode) log MCP
```

## 7. Test e verifica

- **Unico comando**: `bash test/run_tests.sh`. Controlla sintassi `ast.parse`
  di tutti i `.py`, esistenza del venv, handshake `initialize` + `tools/list`
  di `memory` (7 tool), `codebase` (8), `obsidian` (19). Baseline 2026-12-20:
  `pass=11 fail=0`; sul Mac via ssh lo stesso (con percorsi macOS).
- **Fuori**: comportamento dei singoli tool (search, write, CRUD note) — si
  verificano con `mcp-call`; l'accesso vero all'app Obsidian richiede l'app aperta.
- Prima di dichiarare finito un cambio: suite verde su **entrambe** le macchine
  e `opencode api GET /api/mcp` con i tre server `connected`.

## 8. Convenzioni

1. I file vivono qui; chezmoi applica symlink e wrapper: non copiare il codice
   nel sorgente chezmoi.
2. Aggiungere un test in `test/run_tests.sh` per ogni nuovo server o tool che
   rompe il contratto (forma JSON, `tools/list`).
3. `requirements.txt` è l'unica dichiarazione di dipendenze; aggiornarlo cambia
   l'hash e fa ricreare il venv al prossimo `chezmoi apply`.
4. Niente segreti nei file: il server `obsidian` chiama la CLI, `memory` legge
   solo file sotto `$HOME`.
5. `common.py` resta stdlib-only (tranne `mcp` nei server).

## 9. Routing per gli agenti

- Progetto con codice, piccolo e lineare: niente `explore`/`planner`, si legge
  qui. Decisioni di deploy (symlink, venv, wrapper) in `chezmoi`:
  `dot_config/opencode/mcp/symlink_*.tmpl`, `run_onchange_after_opencode-mcp.sh.tmpl`.
- Mappa storica: il codice nasce in `chezmoi` (2026-11/12) e viene estratto in
  questo repo il 2026-12-20, lasciando un symlink per file.
- Per usare un server MCP da riga di comando: `~/.local/bin/mcp-call` (nel repo
  `chezmoi`), non serve OpenCode.

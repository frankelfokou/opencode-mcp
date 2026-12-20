# opencode-mcp — server MCP custom per OpenCode

Tre server MCP scritti a mano — `memory`, `codebase`, `obsidian` — che danno
agli agenti OpenCode la memoria a due livelli, la scoperta strutturale del
repository e il ponte verso la CLI di Obsidian. Per l'architettura e le
decisioni tecniche vedi `AGENTS.md`.

## 1. Cosa serve

| Requisito | Dettaglio |
| --- | --- |
| Python | 3.11+ con venv; dipendenze in `requirements.txt` (`mcp>=2.3,<3`) |
| OpenCode | `opencode.json` con i server in `mcp.servers` (gestito da chezmoi) |
| `memory` | `~/.agents/memory/` (globale) o `<progetto>/.agents/memory/` |
| `codebase` | `rg` (ripgrep); `ctags` e `ast-grep` se presenti (degrado pulito) |
| `obsidian` | app Obsidian >= 1.15 aperta e CLI `obsidian` nel PATH |

Il venv è per macchina e non si versiona: lo crea un `run_onchange` di chezmoi
leggendo `requirements.txt`.

## 2. Installazione

Il repo si clona in `~/Documents/opencode-mcp`; chezmoi (repo `chezmoi`,
privato) applica i symlink `~/.config/opencode/mcp/<server>.py` verso i file
del clone, i wrapper `~/.local/bin/opencode-<server>-server` e la voce in
`opencode.json`.

```sh
git clone https://github.com/frankelfokou/opencode-mcp.git ~/Documents/opencode-mcp
chezmoi apply                     # crea venv (se manca), symlink, wrapper, config
bash ~/Documents/opencode-mcp/test/run_tests.sh
```

Prova dei server sciolti, senza OpenCode:

```sh
~/.local/bin/mcp-call list memory          # elenco tool
~/.local/bin/mcp-call call memory search '{"query":"chezmoi"}'
```

## 3. Uso

| Server | Tool |
| --- | --- |
| `memory` | `init`, `search`, `get`, `write`, `link`, `delete`, `promote` |
| `codebase` | `status`, `map`, `symbols`, `references`, `search`, `structural`, `dependencies`, `reindex` |
| `obsidian` | `vault_info`, `list_files`, `folders`, `search`, `list_tags`, `list_properties`, `list_tasks`, `list_bases`, `query_base`, `read_note`, `note_outline`, `note_links`, `create_note`, `update_note`, `set_property`, `update_task`, `move_note`, `delete_note`, `cli` |

Variabili d'ambiente:

| Variabile | Server | Significato |
| --- | --- | --- |
| `MEMORY_PROJECT_ROOT` | memory | radice di progetto esplicita (default: risalendo dal cwd) |
| `OBSIDIAN_CLI` | obsidian | percorso del binario (default `obsidian` nel PATH) |
| `OBSIDIAN_VAULT` | obsidian | nome del vault (default: vault attivo) |
| `OBSIDIAN_CLI_TIMEOUT` | obsidian | secondi per comando (default 90) |

## 4. Come si legge l'output

I server parlano JSON-RPC 2.0 su stdio, una riga JSON per messaggio (è il
formato che OpenCode usa per i server MCP locali). Le righe di log vanno su
stderr con il prefisso `[opencode-mcp]`; non inquinano il canale stdio.

| Output | Significato |
| --- | --- |
| `{"jsonrpc":"2.0","id":N,"result":{...}}` | risposta al messaggio `N` |
| `{"jsonrpc":"2.0","id":N,"error":{"code":...,"message":"..."}}` | errore di protocollo |
| `{"error":"<testo>"}` dentro il risultato di un tool | errore applicativo (file mancante, CLI assente, …) |
| testo troncato a ~36 000 byte | taglio di sicurezza sotto `tool_output.max_bytes` (40960) |

## 5. Se qualcosa non funziona

| Messaggio / sintomo | Causa | Rimedio |
| --- | --- | --- |
| `opencode-memory-server: venv mancante in ...` | deploy incompleto: manca `~/.local/share/opencode-mcp/venv` | `chezmoi apply` (lo crea il `run_onchange`), poi `bash test/run_tests.sh` |
| `script mancante: .../memory_server.py` | repo non clonato o symlink da aplicare | `git clone … ~/Documents/opencode-mcp` e `chezmoi apply` |
| `no such file or directory` sul symlink | clone assente | stesso rimedio; il wrapper esce 127 |
| obsidian: `The CLI is unable to find Obsidian` | app Obsidian chiusa o CLI non nel PATH | apri l'app; `OBSIDIAN_CLI=/percorso/obsidian` |
| obsidian: risposta `Error: ...` con exit 0 | la CLI esce 0 sugli errori | il server la riconosce e la restituisce come `{"error": ...}` |
| codebase: niente `symbols`/`map` | `ctags` assente | installa universal-ctags; gli altri tool restano live |
| `ast-grep` assente | opzionale | `structural` risponde con errore esplicito; usa `search`/`references` |
| `tools/list` vuoto o initialize rotto | pacchetto `mcp` aggiornato con API cambiata | `bash test/run_tests.sh`; se rosso, venv da ricreare con `chezmoi apply` |
| `ImportError: mcp.server.mcpserver` | venv con `mcp` fuori range | controlla `requirements.txt` (`mcp>=2.3,<3`) |

## 6. Domande frequenti

**Perché il codice non sta dentro il repo chezmoi?** Chezmoi gestisce la
*configurazione* delle macchine; il codice dei server è un progetto a sé, con
storia, test e README propri. Chezmoi ne applica solo i symlink, quindi il
deploy resta uno solo (`chezmoi apply`).

**Modifico un server: dove?** Nel clone `~/Documents/opencode-mcp`; chezmoi non
copia il contenuto, punta lì con il symlink, quindi la modifica è subito attiva
per il server. Poi commit/push (`git-sync-rs` lo fa da solo).

**E se clono il repo e il venv non c'è?** `chezmoi apply`: il `run_onchange`
confronta l'hash di `requirements.txt` e ricrea il venv solo se serve.

**Posso usare i server senza OpenCode?** Sì: `~/.local/bin/mcp-call` (client
`mcp-call` del repo chezmoi) li avvia e risponde con gli stessi JSON-RPC.

## 7. Licenza

Uso personale — nessuna licenza pubblica.

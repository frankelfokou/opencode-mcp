#!/usr/bin/env python3
"""Smoke test di un server MCP: handshake initialize + tools/list su stdio.

Uso: smoke.py <server.py>
Exit 0 se il server risponde a initialize e dichiara almeno un tool.
Va eseguito con il Python del venv (ha il pacchetto `mcp`).
"""

from __future__ import annotations

import json
import pathlib
import subprocess
import sys
import threading


def main() -> int:
    script = pathlib.Path(sys.argv[1]).resolve()
    proc = subprocess.Popen(
        [sys.executable, str(script)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        cwd=str(script.parent),
        text=True,
        encoding="utf-8",
    )

    killer = threading.Timer(15, proc.kill)
    killer.start()

    def send(obj: dict) -> None:
        assert proc.stdin is not None
        proc.stdin.write(json.dumps(obj) + "\n")
        proc.stdin.flush()

    def read_id(want: int) -> dict:
        assert proc.stdout is not None
        while True:
            line = proc.stdout.readline()
            if not line:
                raise RuntimeError("stream chiuso prima della risposta")
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue  # riga di log sul canale sbagliato: ignora
            if msg.get("id") == want:
                return msg

    try:
        send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "smoke", "version": "0"},
                },
            }
        )
        init = read_id(1)
        if "error" in init:
            raise RuntimeError(f"initialize: {init['error']}")
        info = init.get("result", {}).get("serverInfo", {})
        if not info.get("name"):
            raise RuntimeError("serverInfo.name assente")

        send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        listed = read_id(2)
        if "error" in listed:
            raise RuntimeError(f"tools/list: {listed['error']}")
        tools = listed.get("result", {}).get("tools") or []
        if not tools:
            raise RuntimeError("tools/list vuoto")
        print(f"{info['name']}: init ok, tools={len(tools)}")
        return 0
    except Exception as exc:  # noqa: BLE001 — un test fallisce con il motivo
        print(f"FAIL {script.name}: {exc}", file=sys.stderr)
        return 1
    finally:
        killer.cancel()
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:  # noqa: BLE001
            proc.kill()


if __name__ == "__main__":
    raise SystemExit(main())

"""Smoke test: boot the stdio MCP server and verify the protocol handshake + tool
surface. Does NOT call `claude` (no API key / no Claude Code needed in CI) -- the
MCP `initialize` and `tools/list` exchanges do not shell out.

Run: uv run tests/smoke.py   (exit 0 = pass, 1 = fail)
"""
import json
import pathlib
import subprocess
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent


def main():
    proc = subprocess.Popen(
        ["uv", "run", "--script", "server.py"], cwd=str(ROOT),
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, bufsize=1)

    def send(obj):
        proc.stdin.write(json.dumps(obj) + "\n")
        proc.stdin.flush()

    def read_id(want, timeout=60):
        end = time.time() + timeout
        while time.time() < end:
            line = proc.stdout.readline()
            if not line:
                break
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if msg.get("id") == want:
                return msg
        raise TimeoutError(f"no response id={want}")

    failures = []
    try:
        send({"jsonrpc": "2.0", "id": 1, "method": "initialize",
              "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                         "clientInfo": {"name": "smoke", "version": "0"}}})
        init = read_id(1)
        name = (init.get("result") or {}).get("serverInfo", {}).get("name")
        if name != "codebase-bridge":
            failures.append(f"serverInfo.name = {name!r}, expected 'codebase-bridge'")

        send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tools = {t["name"]: t for t in (read_id(2).get("result") or {}).get("tools", [])}

        for expected in ("ask_codebase", "bridge_cost", "bridge_forget"):
            if expected not in tools:
                failures.append(f"missing tool: {expected}")

        if "ask_codebase" in tools:
            props = set((tools["ask_codebase"].get("inputSchema") or {})
                        .get("properties", {}).keys())
            for p in ("question", "thread", "model", "effort", "show_steps"):
                if p not in props:
                    failures.append(f"ask_codebase missing param: {p}")
    finally:
        try:
            proc.stdin.close()
        except Exception:
            pass
        proc.terminate()

    if failures:
        print("SMOKE FAIL:")
        for f in failures:
            print("  -", f)
        return 1
    print("SMOKE PASS: handshake ok, tools = ask_codebase + bridge_cost + "
          "bridge_forget, params = question/thread/model/effort/show_steps")
    return 0


if __name__ == "__main__":
    sys.exit(main())

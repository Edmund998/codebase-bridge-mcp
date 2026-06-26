# codebase-bridge-mcp

A read-only [MCP](https://modelcontextprotocol.io) server that lets a Claude client
(Claude Desktop, Claude Code, or claude.ai) **ask questions about — and steer
exploration of — a local repository without attaching files.**

`ask_codebase` runs headless Claude Code (`claude -p`) inside your repo with a
**read-only** tool whitelist (`Read Grep Glob` — no Edit, Write, or Bash), so a
disposable agent explores the code and returns a synthesized, `file:line` answer. The
client never touches your filesystem directly.

```
Claude client  --MCP-->  codebase-bridge  -->  claude -p (Read/Grep/Glob only)
                                                └─ explores /path/to/your/repo
```

## Why

- **No file-shuffling.** Ask "how does auth work?" instead of hunting for and pasting
  files into chat.
- **Turn-based steering.** Reuse a `thread` to keep one session alive and redirect it
  ("no, the token check is in `middleware.py` — look there"). Follow-ups stay in
  context and hit the prompt cache.
- **See its work.** `show_steps` returns the exploration trail (what it read/grepped).
- **Know the cost.** Every answer footers the call cost + cache-hit rate, read from
  Claude's own usage data; `bridge_cost` reports the running total.

## Requirements

- [Claude Code](https://claude.com/claude-code) (`claude`) installed and authenticated.
- [`uv`](https://docs.astral.sh/uv/) (runs the server with zero install — deps are
  declared inline in `server.py`).
- For the optional `http` transport: [`cloudflared`](https://github.com/cloudflare/cloudflared)
  or any HTTPS tunnel.

## Tools

| Tool | What it does |
| ---- | ------------ |
| `ask_codebase(question, thread="", model="", effort="", show_steps=False)` | Explore the repo read-only and answer. |
| `bridge_cost()` | Return the per-thread + grand-total cost ledger for this server process. |
| `bridge_forget(thread="")` | Drop a thread's session (or all threads) so the next call starts fresh. |

`ask_codebase` parameters:

- **`thread`** — a friendly name (e.g. `"auth-investigation"`). Reuse the **same name**
  to keep one Claude Code session alive — **turn-based steering**: each follow-up keeps
  prior context, so you redirect it and it stays cheap (prompt-cache hits, measured
  45% → 95% → 99% cache-read across turns). Omit for a one-off fresh session.
- **`model`** — e.g. `"sonnet"` / `"opus"`. **Binds** to a thread on its first call; a
  *different* model on an existing thread is **refused with a note**, because switching
  models forces a full-context reprocess. Start a new thread for a different model.
- **`effort`** — reasoning effort: `low`, `medium`, `high`, `xhigh`, `max`. Per-call
  (safe to vary within a thread — unlike `model` it doesn't invalidate the cache).
  Lower = cheaper/faster; raise it for hard cross-file reasoning. Unknown values are
  ignored with a note.
- **`show_steps`** — append the exploration trail so you see *how* it reached the
  answer and can steer the next turn.

Example answer:

```
Auth is enforced in app/middleware.py:42 (verify_token), called from the
@requires_auth decorator in app/security.py:18.

[bridge] explored via 2 step(s):
  1. grep 'verify_token'
  2. read app/middleware.py
--
[bridge] model=opus-4-8 | call=$0.0383 | cache 58k read / 19 fresh (100% cached)
[bridge] thread 'auth' total=$0.81 over 3 call(s) -- reuse this thread for cheap follow-ups
```

## Install / run

### stdio (recommended — Claude Desktop & Claude Code)

stdio is launched as a local subprocess by the client: no URL, no tunnel, no token.

**Claude Code:**

```sh
claude mcp add codebase-bridge -- uv run --script /ABS/PATH/server.py --repo /ABS/PATH/your-repo
```

**Claude Desktop:** edit `~/Library/Application Support/Claude/claude_desktop_config.json`
(macOS) — see [`examples/claude_desktop_config.json`](examples/claude_desktop_config.json):

```json
{
  "mcpServers": {
    "codebase-bridge": {
      "command": "/opt/homebrew/bin/uv",
      "args": ["run", "--script", "/ABS/PATH/server.py", "--repo", "/ABS/PATH/your-repo"]
    }
  }
}
```

Use the **absolute path to `uv`** (`which uv`) — Claude Desktop doesn't inherit your
shell `PATH`. Restart Desktop after editing. Then ask:
*"Use ask_codebase on thread 'auth', show_steps: how does login work?"*

### http (only for claude.ai web)

claude.ai reaches servers from Anthropic's cloud, so it needs a public URL + token:

```sh
export BRIDGE_TOKEN=$(openssl rand -hex 16); echo "token: $BRIDGE_TOKEN"
uv run --script server.py --transport http --repo /ABS/PATH/your-repo   # 127.0.0.1:8765
cloudflared tunnel --url http://localhost:8765                  # new terminal
```

http transport **refuses to start without `BRIDGE_TOKEN`** (pass `--insecure-no-auth`
to deliberately run an open server, e.g. when you front it with your own auth). It
binds **`127.0.0.1`** by default — the tunnel connects to localhost; set `--host
0.0.0.0` only if you really need other interfaces. The token check is constant-time.

Add `https://<tunnel>.trycloudflare.com/mcp` (no trailing slash) as a custom connector
in claude.ai with the bearer token.

## Configuration

All knobs have CLI flags and/or env vars:

| Env | CLI | Default | Meaning |
| --- | --- | ------- | ------- |
| `BRIDGE_REPO` | `--repo` | current dir | repo Claude Code explores |
| `BRIDGE_TRANSPORT` | `--transport` | `stdio` | `stdio` or `http` |
| `BRIDGE_TOKEN` | — | unset | http bearer token (http refuses to start unless set or `--insecure-no-auth`) |
| `BRIDGE_HOST` | `--host` | `127.0.0.1` | http bind address |
| `BRIDGE_PORT` | — | `8765` | http listen port |
| `BRIDGE_TIMEOUT` | — | `240` | per-call wall-clock cap (seconds) |
| `BRIDGE_MODEL` | — | Claude Code default | default model for new threads / ephemeral calls |
| `BRIDGE_MAX_CONCURRENT` | — | `4` | cap on concurrent `claude` subprocesses (DoS/cost guard) |
| `BRIDGE_THREAD_TTL` | — | `1800` | idle seconds before a thread session is dropped (`0` = never) |
| `BRIDGE_MAX_THREADS` | — | `256` | live-thread cap before LRU eviction |
| — | `--insecure-no-auth` | off | allow http without a token (explicit opt-in; refused on non-loopback host) |

## Security

This project has **not been independently security-audited.** Read this section
before pointing it at anything sensitive.

- **Read-only protects integrity, not confidentiality.** The `--allowedTools
  "Read Grep Glob"` whitelist disables Edit / Write / Bash, so the spawned agent
  cannot modify files or run shell commands. It **can still read** any file your user
  account can — including secrets like `.env`, `~/.ssh/id_rsa`, `~/.aws/credentials`,
  and tokens — and return their contents to the MCP client. "Read-only" is about *not
  changing* your repo, **not** about keeping data private.
- **`--repo` is a working directory, not a sandbox.** Claude Code's `Read` accepts
  absolute paths and `../`, so reads are **not confined** to the target repo. Treat the
  tool as able to read anything the host user can. For real confinement, run it under an
  OS sandbox / container / low-privilege user with only the intended repo mounted.
- **Prompt injection.** Untrusted instructions living *inside* repo files could try to
  steer the agent toward reading unrelated local files. Don't run it against untrusted
  repositories with secrets present on the same machine.
- **Argument-injection hardened.** The question and options are passed as a subprocess
  argv list after a `--` end-of-options separator, so a question or value starting with
  `-` cannot be reinterpreted as a `claude` flag (no shell is ever invoked).
- **The server's own secrets aren't inherited.** `BRIDGE_*` env vars (including
  `BRIDGE_TOKEN`) are stripped from the `claude` child's environment, so the agent
  can't read them back (e.g. via `/proc/self/environ`) and leak the token that gates
  the endpoint. Other host env vars are still inherited (claude needs them) and remain
  readable — consistent with the integrity-not-confidentiality boundary above.
- **http transport.** Refuses to start without `BRIDGE_TOKEN` (override with
  `--insecure-no-auth`, itself refused on a non-loopback host), binds `127.0.0.1` by
  default, and compares the bearer token in constant time. Concurrent `claude`
  subprocesses are capped (`BRIDGE_MAX_CONCURRENT`) to bound CPU/cost. For stronger
  setups, front the tunnel with Cloudflare Access.

## Known limitations

- **State is in-memory and per-process.** Thread sessions and the cost ledger reset on
  restart; there is no cross-restart persistence (by design for now). Idle threads are
  dropped after `BRIDGE_THREAD_TTL` and evicted by LRU past `BRIDGE_MAX_THREADS`.
- **No mid-flight cancellation.** Cancelling the MCP request does not kill the running
  `claude` subprocess; it finishes (bounded by `BRIDGE_TIMEOUT`).
- **Depends on the `claude` CLI's output schema.** It parses `--output-format
  stream-json`; a future CLI change could require an update (the smoke test guards the
  tool surface, not the parser).
- **Not independently security-audited.** Reviewed adversarially (incl. by separate AI
  reviewers) but not professionally audited.

## Cost model

Each `ask_codebase` call spins up a fresh headless Claude Code agent, so dollar cost
varies with how much it explores. The win from `thread` reuse shows as a climbing
**cache-hit rate** and cheap short follow-ups — not a strictly lower price every call.
State is in-memory per server process; restarting resets threads and the ledger.

## Development

```sh
uv run tests/smoke.py   # MCP handshake + tool-surface check (no API key needed)
uv build                # build wheel + sdist
```

CI runs both on every push/PR (`.github/workflows/ci.yml`).

## License

MIT — see [LICENSE](LICENSE).

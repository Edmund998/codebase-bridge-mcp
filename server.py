#!/usr/bin/env -S uv run --quiet
# /// script
# requires-python = ">=3.10"
# dependencies = ["fastmcp==3.4.2", "uvicorn>=0.30,<1"]
# ///
"""
codebase-bridge: a read-only MCP server that lets a Claude client ask questions about
a local repository -- and steer the exploration -- without attaching files.

`ask_codebase` shells out to headless Claude Code (`claude -p`) running in the target
repo with a READ-ONLY tool whitelist (Read/Grep/Glob -- no Edit, Write, or Bash). It
explores, scopes the question down, and returns a synthesized, file:line answer. The
client never touches your filesystem directly. A `thread` name keeps one Claude Code
session alive for cheap, in-context follow-ups (turn-based steering; model binds per
thread, switching is refused); every answer carries a cost footer, and `bridge_cost`
reports the running total.

Two transports, same tools:
  stdio (DEFAULT) -- launched as a subprocess by Claude Desktop / Claude Code via a
                     JSON config entry. No URL, no tunnel, no token.
  http            -- Streamable HTTP for claude.ai (web), which reaches the server
                     from Anthropic's cloud and therefore needs a public URL (e.g.
                     a Cloudflare tunnel) + a bearer token.

Run (stdio):  uv run server.py --repo /path/to/your/repo
Run (http):   BRIDGE_TOKEN=$(openssl rand -hex 16) \
                uv run server.py --transport http --repo /path/to/your/repo
              cloudflared tunnel --url http://localhost:8765
              -> add the printed https URL (with /mcp appended) as a custom connector.

Requires the `claude` CLI (Claude Code) installed and authenticated.

Env knobs (CLI flags take precedence where both exist):
  BRIDGE_REPO       repo dir Claude Code explores (default: current directory; --repo)
  BRIDGE_TRANSPORT  stdio (default) | http  (--transport)
  BRIDGE_TOKEN      http bearer token; http REFUSES to start unless set (or
                    --insecure-no-auth). Compared in constant time.
  BRIDGE_HOST       http bind address (default 127.0.0.1; --host)
  BRIDGE_PORT       http listen port (default 8765)
  BRIDGE_TIMEOUT    per-call wall-clock cap, seconds (default 240)
  BRIDGE_MODEL      default model for new threads / ephemeral calls (per-call `model`
                    arg overrides it; e.g. "sonnet" to make exploration cheaper)
  BRIDGE_MAX_CONCURRENT  cap on concurrent `claude` subprocesses (default 4)
  BRIDGE_THREAD_TTL      idle seconds before a thread session is dropped (default
                         1800; 0 disables idle expiry)
  BRIDGE_MAX_THREADS     live-thread cap before LRU eviction (default 256)
  BRIDGE_CONFINE_READS   1 (default) = PreToolUse hook confines reads to --repo;
                         0 = allow reads anywhere (trusted local cross-repo use)

Tools: ask_codebase (explore + steer), bridge_cost (ledger), bridge_forget (reset
a thread). SECURITY (enforced at claude's tool-dispatch layer; see README): --tools
makes the built-in set EXCLUSIVELY Read/Grep/Glob (no Bash/Edit/Write/agents), and a
PreToolUse hook confines those reads to --repo. Strong + deterministic, but not a
kernel sandbox -- for untrusted/remote exposure, also wrap in an OS sandbox.
"""
import json
import os
import shlex
import sys
from pathlib import Path

# --- PreToolUse hook fast-path -------------------------------------------------
# `claude` runs this script once per tool call (registered via --settings) to gate
# every tool BEFORE it executes. It enforces, deterministically and host-side (the
# model cannot reason around it): (1) deny-by-default -- only Read/Grep/Glob; and
# (2) reads confined to the target repo. We short-circuit here, before importing
# fastmcp/uvicorn, so each hook invocation stays cheap (stdlib only).
_ALLOWED_HOOK_TOOLS = ("Read", "Grep", "Glob")


def _run_hook(repo):
    repo = Path(repo).resolve()
    try:
        ev = json.loads(sys.stdin.read() or "{}")
    except Exception:
        ev = {}
    name = ev.get("tool_name") or ev.get("toolName") or ""
    inp = ev.get("tool_input") or ev.get("toolInput") or {}

    def emit(decision, reason=""):
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": decision,
            "permissionDecisionReason": reason}}))
        raise SystemExit(0)

    if name not in _ALLOWED_HOOK_TOOLS:
        emit("deny", f"{name or 'this tool'} is disabled (read-only bridge).")
    target = inp.get("file_path") or inp.get("path")
    if target:
        tp = Path(target)
        if not tp.is_absolute():
            tp = repo / tp
        try:
            tp.resolve().relative_to(repo)
        except ValueError:
            emit("deny", f"path '{target}' is outside the target repo.")
    emit("allow")


if "--hook" in sys.argv:
    _i = sys.argv.index("--hook")
    _run_hook(sys.argv[_i + 1] if _i + 1 < len(sys.argv) else os.getcwd())
    raise SystemExit(0)

import hmac          # noqa: E402  (heavy imports deferred past the hook fast-path)
import subprocess    # noqa: E402
import threading     # noqa: E402
import time          # noqa: E402

from fastmcp import FastMCP          # noqa: E402
from starlette.responses import JSONResponse  # noqa: E402

TOKEN = os.environ.get("BRIDGE_TOKEN", "").strip()
REPO = Path(os.environ.get("BRIDGE_REPO", os.getcwd())).resolve()
PORT = int(os.environ.get("BRIDGE_PORT", "8765"))
MODEL = os.environ.get("BRIDGE_MODEL", "").strip()

# Read-only enforcement (verified empirically; see README "Security"):
#   --tools is the EXCLUSIVE built-in tool set (unlike the ADDITIVE --allowedTools,
#     which lets unlisted tools still run). "Read Grep Glob" => no Bash/Edit/Write/
#     agents/etc. exist at all.
#   --strict-mcp-config drops any host-configured MCP tools.
#   The PreToolUse hook (BRIDGE_CONFINE_READS, default on) then denies any non-
#     Read/Grep/Glob tool AND any read whose path escapes the target repo -- the one
#     thing no claude flag does (Read accepts absolute paths by design).
READ_ONLY_TOOLS = "Read Grep Glob"
_THIS_FILE = str(Path(__file__).resolve())
CONFINE_READS = os.environ.get("BRIDGE_CONFINE_READS", "1") != "0"
TIMEOUT_S = int(os.environ.get("BRIDGE_TIMEOUT", "240"))  # per-call wall-clock cap
_EFFORTS = {"low", "medium", "high", "xhigh", "max"}  # claude --effort levels
MAX_THREADS = int(os.environ.get("BRIDGE_MAX_THREADS", "256"))   # LRU-evict beyond
MAX_THREAD_NAME = 128         # reject absurd thread names
MAX_QUESTION_CHARS = 100_000  # guard ARG_MAX / runaway cost
MAX_MODEL_CHARS = 128
THREAD_TTL_S = int(os.environ.get("BRIDGE_THREAD_TTL", "1800"))   # idle expiry; 0=off
MAX_CONCURRENT = max(1, int(os.environ.get("BRIDGE_MAX_CONCURRENT", "4")))

mcp = FastMCP(name="codebase-bridge")

# --- session + cost state (in-memory, per server process) ---------------------
# A "thread" is a friendly name the caller reuses to keep ONE Claude Code session
# alive across questions: cheaper (prompt-cache hits) and contextual (no re-explore).
# One unified record per thread carries its own lock, so lock + state share a
# lifecycle (evicted/forgotten together -- no orphaned locks, no split-state races).
_state_lock = threading.Lock()  # guards the _threads dict structure (quick mutations)
_threads = {}  # name -> {lock, session_id, model, model_actual, cost, calls,
#                          last_used, in_flight}
_EPHEMERAL = {"cost": 0.0, "calls": 0}  # no-thread one-off calls
# Global cap on concurrent `claude` subprocesses (CPU / memory / $ DoS guard).
_invoke_sem = threading.BoundedSemaphore(MAX_CONCURRENT)


def _sweep_locked():
    """Drop idle, not-in-flight records. Caller MUST hold _state_lock."""
    if not THREAD_TTL_S:
        return
    cutoff = time.monotonic() - THREAD_TTL_S
    for name in [n for n, r in _threads.items()
                 if not r["in_flight"] and r["last_used"] < cutoff]:
        del _threads[name]


def _sweep_and_get(thread):
    """Expire idle records, then get-or-create the record for `thread` (with its own
    lock). LRU-evicts not-in-flight records to stay under MAX_THREADS. The record's
    lock is held by the caller across the whole birth/resume + _invoke, so concurrent
    same-thread calls serialize while different threads still run concurrently."""
    with _state_lock:
        _sweep_locked()
        rec = _threads.get(thread)
        if rec is None:
            while len(_threads) >= MAX_THREADS:
                idle = [(r["last_used"], n) for n, r in _threads.items()
                        if not r["in_flight"]]
                if not idle:
                    break  # all in-flight -> allow a temporary overshoot
                del _threads[min(idle)[1]]
            rec = _threads[thread] = {
                "lock": threading.Lock(), "session_id": None, "model": "",
                "model_actual": "default", "cost": 0.0, "calls": 0,
                "last_used": time.monotonic(), "in_flight": False,
            }
        return rec


def _k(n):
    """Compact token count: 38719 -> '38k'."""
    n = int(n or 0)
    return f"{n / 1000:.0f}k" if n >= 1000 else str(n)


def _model_label(result):
    mu = result.get("modelUsage") or {}
    if mu:
        return next(iter(mu)).replace("claude-", "").replace("[1m]", "")
    return "default"


def _describe_step(block):
    """One-line description of a tool_use block: the action Claude Code took."""
    name = block.get("name", "tool")
    inp = block.get("input") or {}
    if name == "Read":
        return f"read {inp.get('file_path', '?')}"
    if name == "Grep":
        return f"grep {inp.get('pattern', '?')!r}"
    if name == "Glob":
        return f"glob {inp.get('pattern', '?')}"
    for v in inp.values():  # generic: tool name + its first scalar arg
        if isinstance(v, (str, int, float)):
            return f"{name.lower()} {str(v)[:80]}"
    return name.lower()


def _invoke(question, session_id=None, model=None, effort=None):
    """Run headless read-only `claude -p`. Returns (answer_text, result_obj, steps).

    result_obj is the final {"type":"result"} object (cost/usage/session_id), or None
    on timeout / non-zero exit / unparseable output (answer_text then holds the error).
    steps is the ordered list of tool actions Claude Code took (the exploration trail).
    Uses stream-json so the intermediate tool_use events are visible.
    """
    if not REPO.is_dir():
        return f"[bridge] target repo not found or not a directory: {REPO}", None, []
    # Flags FIRST, then a `--` end-of-options separator, then the question -- so a
    # question (or any value) starting with `-` can never be parsed as a claude flag
    # (which could otherwise inject e.g. --dangerously-skip-permissions and defeat the
    # read-only whitelist). Option VALUES use `=` form for the same reason.
    cmd = ["claude", "-p", "--output-format", "stream-json", "--verbose",
           "--tools", READ_ONLY_TOOLS,  # EXCLUSIVE built-in tool set (not additive)
           "--strict-mcp-config"]       # ignore any host-configured MCP tools
    if CONFINE_READS:
        # Register THIS script as a PreToolUse hook: deny-by-default + confine reads
        # to REPO. Passed as --settings (a JSON string) so the user's auth/config is
        # untouched. Invoked with bare python (sys.executable) -> no fastmcp import.
        hook_cmd = (f"{shlex.quote(sys.executable)} {shlex.quote(_THIS_FILE)} "
                    f"--hook {shlex.quote(str(REPO))}")
        settings = {"hooks": {"PreToolUse": [
            {"matcher": "*", "hooks": [{"type": "command", "command": hook_cmd}]}]}}
        cmd += ["--settings", json.dumps(settings)]
    if session_id:
        cmd.append(f"--resume={session_id}")
    if model:
        cmd.append(f"--model={model}")
    if effort:
        cmd.append(f"--effort={effort}")
    cmd += ["--", question]
    # Scrub our own config/secrets from the child env: the agent has Read and could
    # otherwise exfiltrate BRIDGE_TOKEN (e.g. via /proc/self/environ on Linux). claude
    # needs ANTHROPIC_*/CLAUDE_*/PATH/HOME etc., which are kept.
    child_env = {k: v for k, v in os.environ.items() if not k.startswith("BRIDGE_")}
    if not _invoke_sem.acquire(timeout=TIMEOUT_S):
        return ("[bridge] server busy (max concurrent explorations reached); "
                "retry shortly."), None, []
    try:
        proc = subprocess.run(cmd, cwd=str(REPO), env=child_env, capture_output=True,
                              text=True, timeout=TIMEOUT_S)
    except FileNotFoundError:
        return ("[bridge] `claude` CLI not found on PATH. Install Claude Code and "
                "ensure `claude` is runnable."), None, []
    except subprocess.TimeoutExpired:
        return f"[bridge] claude timed out after {TIMEOUT_S}s (raise BRIDGE_TIMEOUT).", None, []
    except OSError as e:  # e.g. E2BIG from an oversized question, permission errors
        return f"[bridge] failed to launch claude: {e}", None, []
    finally:
        _invoke_sem.release()
    # stream-json is JSONL: one event per line. Collect tool steps + final result.
    result, steps = None, []
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(ev, dict):
            continue
        if ev.get("type") == "assistant":
            for b in ev.get("message", {}).get("content", []):
                if b.get("type") == "tool_use":
                    steps.append(_describe_step(b))
        elif ev.get("type") == "result":
            result = ev
    # Surface the REAL error: claude reports model/API failures in the stdout result
    # event (is_error), not stderr. Only fall back to stderr/returncode if absent.
    if result is not None and not result.get("is_error"):
        return result.get("result", proc.stdout.strip()), result, steps
    if result is not None:  # is_error -> surface its message; no usable state
        return (result.get("result")
                or f"[bridge] claude reported an error (exit {proc.returncode})."), None, steps
    if proc.returncode != 0:
        # Raw stderr may carry host paths/secrets -> log locally, not to the client.
        print(f"[bridge] claude exited {proc.returncode}: {proc.stderr.strip()[:2000]}",
              file=sys.stderr)
        return f"[bridge] claude exited {proc.returncode} (details in server log).", None, steps
    return proc.stdout.strip(), None, steps


def _cost_footer(result, thread, thread_state):
    usage = result.get("usage") or {}
    call_cost = result.get("total_cost_usd") or 0.0
    fresh = usage.get("input_tokens") or 0
    cached = usage.get("cache_read_input_tokens") or 0
    total_in = fresh + cached
    pct = (100 * cached / total_in) if total_in else 0
    lines = [
        "--",
        f"[bridge] model={_model_label(result)} | call=${call_cost:.4f} | "
        f"cache {_k(cached)} read / {_k(fresh)} fresh ({pct:.0f}% cached)",
    ]
    if thread and thread_state:
        lines.append(
            f"[bridge] thread '{thread}' total=${thread_state['cost']:.4f} over "
            f"{thread_state['calls']} call(s) -- reuse this thread for cheap follow-ups"
        )
    return "\n".join(lines)


def _render(ans, result, thread, st, steps, show_steps, warning=""):
    """Assemble the tool reply: [warning] + answer + [steps] + cost footer."""
    out = warning + ans
    if show_steps and steps:
        listing = "\n".join(f"  {i}. {s}" for i, s in enumerate(steps, 1))
        out += f"\n\n[bridge] explored via {len(steps)} step(s):\n{listing}"
    if result is not None:
        out += "\n" + _cost_footer(result, thread, st)
    return out


@mcp.tool
def ask_codebase(question: str, thread: str = "", model: str = "",
                 effort: str = "", show_steps: bool = False) -> str:
    """Ask a natural-language question about the local codebase, with turn-based
    steering.

    Headless Claude Code explores the repo READ-ONLY (Read/Grep/Glob) and returns a
    synthesized answer with file:line references -- no need to attach or paste files.

    thread: optional name (e.g. "auth-investigation"). Reuse the SAME name across
        questions to STEER: each follow-up keeps the prior session's context, so you
        can redirect ("no, the token check is in middleware.py -- re-check there")
        and it stays cheap (prompt-cache hits). Omit for a one-off fresh session.
    model: optional model (e.g. "sonnet", "opus"). For a thread it BINDS on the first
        call; a DIFFERENT model on an existing thread is refused, because switching
        forces a full-context reprocess -- start a new thread instead. Ephemeral
        (no-thread) calls just use the given model.
    effort: optional reasoning effort -- low, medium, high, xhigh, max. Per-call (safe
        to vary within a thread; unlike model it does not invalidate the cache). Lower
        = cheaper/faster; raise it for hard cross-file reasoning.
    show_steps: when true, append the exploration trail (which files it read, what it
        grepped) so you can see HOW it reached the answer and steer the next turn.

    Each answer ends with a [bridge] cost footer (call cost + cache hit rate, plus the
    thread's running total). Call bridge_cost for the full ledger.
    """
    question = question or ""
    model = (model or "").strip()
    effort = (effort or "").strip().lower()
    thread = (thread or "").strip()
    notes = ""
    if len(question) > MAX_QUESTION_CHARS:
        return f"[bridge] question too long ({len(question)} > {MAX_QUESTION_CHARS} chars)."
    if effort and effort not in _EFFORTS:
        notes += (f"[bridge] NOTE: ignoring unknown effort '{effort}' "
                  f"(valid: {', '.join(sorted(_EFFORTS))}).\n")
        effort = ""
    if model and (model.startswith("-") or len(model) > MAX_MODEL_CHARS):
        notes += f"[bridge] NOTE: ignoring invalid model '{model[:40]}'.\n"
        model = ""
    if len(thread) > MAX_THREAD_NAME:
        return f"[bridge] thread name too long ({len(thread)} > {MAX_THREAD_NAME})."

    # Ephemeral: no thread -> fresh session, no state kept (still concurrency-capped).
    if not thread:
        ans, result, steps = _invoke(question, model=model or (MODEL or None),
                                     effort=effort or None)
        if result is not None:
            with _state_lock:
                _EPHEMERAL["cost"] += result.get("total_cost_usd") or 0.0
                _EPHEMERAL["calls"] += 1
        return _render(ans, result, "", None, steps, show_steps, notes)

    # Thread path. Hold the record's lock across the WHOLE call so concurrent
    # same-thread requests serialize (no double-birth / clobbered session/cost).
    rec = _sweep_and_get(thread)
    with rec["lock"]:
        with _state_lock:
            rec["in_flight"] = True  # exempt from sweep/evict while we run
        try:
            born = rec["session_id"] is not None
            if born:
                # Model is fixed for the session. NOTE only a REAL switch (differs from
                # both the bound alias AND the resolved id -> no false refusal).
                if (model and model != rec["model"]
                        and model not in (rec["model_actual"] or "")):
                    notes += (f"[bridge] NOTE: thread '{thread}' is bound to model "
                              f"'{rec['model'] or rec['model_actual'] or 'default'}'; "
                              f"ignoring requested '{model}'. Switching models reprocesses "
                              f"the whole session -- start a new thread instead.\n")
                ans, result, steps = _invoke(question, session_id=rec["session_id"],
                                             model=rec["model"] or None,
                                             effort=effort or None)
            else:
                bind_model = model or (MODEL or "")
                ans, result, steps = _invoke(question, model=bind_model or None,
                                             effort=effort or None)

            with _state_lock:
                # Only write if THIS record is still the current one for the name --
                # a concurrent bridge_forget() drops it from _threads, so its in-flight
                # write is discarded rather than resurrecting a forgotten session.
                current = _threads.get(thread) is rec
                if result is not None and current:
                    if not born and result.get("session_id"):
                        rec["session_id"] = result["session_id"]
                        rec["model"] = bind_model
                        rec["model_actual"] = _model_label(result)
                    elif born and result.get("session_id"):
                        rec["session_id"] = result["session_id"]  # id can rotate
                    rec["cost"] += result.get("total_cost_usd") or 0.0
                    rec["calls"] += 1
                    rec["last_used"] = time.monotonic()

            if not born and result is not None and not result.get("session_id"):
                notes += (f"[bridge] NOTE: no session id returned for thread '{thread}'; "
                          f"follow-ups can't resume yet.\n")
            st = rec if (result is not None and current) else None
            return _render(ans, result, thread, st, steps, show_steps, notes)
        finally:
            with _state_lock:
                rec["in_flight"] = False


@mcp.tool
def bridge_cost() -> str:
    """Report cumulative API cost of ask_codebase calls in this server process,
    broken down by thread plus a grand total."""
    with _state_lock:
        _sweep_locked()
        lines = ["[bridge] cost ledger (this server process):"]
        grand = _EPHEMERAL["cost"]
        for name, r in _threads.items():
            grand += r["cost"]
            lines.append(f"  thread '{name}': ${r['cost']:.4f} over "
                         f"{r['calls']} call(s) (model={r['model_actual']})")
        if _EPHEMERAL["calls"]:
            lines.append(f"  ephemeral (no thread): ${_EPHEMERAL['cost']:.4f} over "
                         f"{_EPHEMERAL['calls']} call(s)")
        lines.append(f"  TOTAL: ${grand:.4f}")
    return "\n".join(lines)


@mcp.tool
def bridge_forget(thread: str = "") -> str:
    """Drop a thread's session so the next call to that name starts fresh. Pass a
    thread name to forget just that one, or omit it to forget ALL threads. A call
    already in flight for that thread finishes but its state update is discarded."""
    thread = (thread or "").strip()
    with _state_lock:
        if thread:
            existed = _threads.pop(thread, None) is not None
            return f"[bridge] {'forgot' if existed else 'no such'} thread '{thread}'."
        n = len(_threads)
        _threads.clear()
    return f"[bridge] forgot {n} thread(s)."


class _TokenAuth:
    """Pure-ASGI bearer-token gate. Authenticates http AND websocket scopes in
    constant time; forwards lifespan scopes untouched so FastMCP's session manager
    still starts."""

    def __init__(self, app, token):
        self.app = app
        self.token = token

    async def __call__(self, scope, receive, send):
        if self.token and scope["type"] in ("http", "websocket"):
            headers = dict(scope.get("headers") or [])
            auth = headers.get(b"authorization", b"").decode()
            if not hmac.compare_digest(auth, f"Bearer {self.token}"):  # constant-time
                if scope["type"] == "websocket":
                    await send({"type": "websocket.close", "code": 1008})
                else:
                    await JSONResponse({"error": "unauthorized"}, status_code=401)(
                        scope, receive, send
                    )
                return
        await self.app(scope, receive, send)


def _run_stdio():
    # Diagnostics MUST go to stderr -- stdout is the JSON-RPC channel in stdio mode.
    print(f"[bridge] stdio | repo={REPO} | tools={READ_ONLY_TOOLS} (read-only)",
          file=sys.stderr)
    mcp.run()  # FastMCP default transport is stdio


def _run_http(host, insecure):
    import uvicorn

    loopback = {"127.0.0.1", "::1", "localhost"}
    if not TOKEN and not insecure:
        print("[bridge] ERROR: http transport requires BRIDGE_TOKEN. Set it, or pass "
              "--insecure-no-auth to run an OPEN server (only behind your own auth).",
              file=sys.stderr)
        raise SystemExit(2)
    if not TOKEN and host not in loopback:
        print(f"[bridge] ERROR: refusing --insecure-no-auth on non-loopback host "
              f"'{host}' -- that exposes an unauthenticated repo-reader to the network. "
              f"Use a token, or bind 127.0.0.1.", file=sys.stderr)
        raise SystemExit(2)
    if not TOKEN:
        print(f"[bridge] WARNING: OPEN server (no token) -- anyone who can reach "
              f"{host}:{PORT} can read your repo via this tool.", file=sys.stderr)
    print(f"[bridge] http | listen=http://{host}:{PORT}/mcp | repo={REPO} | "
          f"tools={READ_ONLY_TOOLS} (read-only)", file=sys.stderr)
    app = _TokenAuth(mcp.http_app(), TOKEN)
    uvicorn.run(app, host=host, port=PORT)


def main():
    import argparse
    import shutil

    global REPO
    parser = argparse.ArgumentParser(
        description="Read-only codebase MCP bridge (wraps headless Claude Code).")
    parser.add_argument(
        "--transport", choices=["stdio", "http"],
        default=os.environ.get("BRIDGE_TRANSPORT", "stdio"),
        help="stdio (default; local subprocess) or http (remote; needs URL + token)")
    parser.add_argument(
        "--repo", default=None,
        help="repo directory Claude Code explores (overrides BRIDGE_REPO; default cwd)")
    parser.add_argument(
        "--host", default=os.environ.get("BRIDGE_HOST", "127.0.0.1"),
        help="http bind address (default 127.0.0.1; set 0.0.0.0 only deliberately)")
    parser.add_argument(
        "--insecure-no-auth", action="store_true",
        help="allow http transport WITHOUT a token (open server -- explicit opt-in)")
    args = parser.parse_args()
    if args.repo:
        REPO = Path(args.repo).resolve()

    # Startup diagnostics (stderr only): surface misconfig before the first call.
    if not REPO.is_dir():
        print(f"[bridge] WARNING: --repo path is not a directory: {REPO}", file=sys.stderr)
    if shutil.which("claude") is None:
        print("[bridge] WARNING: `claude` not found on PATH -- ask_codebase will fail "
              "until Claude Code is installed and authenticated.", file=sys.stderr)

    if args.transport == "http":
        _run_http(args.host, args.insecure_no_auth)
    else:
        _run_stdio()


if __name__ == "__main__":
    main()

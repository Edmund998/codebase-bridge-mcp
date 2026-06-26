#!/usr/bin/env -S uv run --quiet
# /// script
# requires-python = ">=3.10"
# dependencies = ["fastmcp>=2.0", "uvicorn>=0.30"]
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

Tools: ask_codebase (explore + steer), bridge_cost (ledger), bridge_forget (reset
a thread). SECURITY: read-only disables Edit/Write/Bash but the agent can still READ
any file the user can (incl. secrets, and paths outside --repo); see README.
"""
import hmac
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

from fastmcp import FastMCP
from starlette.responses import JSONResponse

TOKEN = os.environ.get("BRIDGE_TOKEN", "").strip()
REPO = Path(os.environ.get("BRIDGE_REPO", os.getcwd())).resolve()
PORT = int(os.environ.get("BRIDGE_PORT", "8765"))
MODEL = os.environ.get("BRIDGE_MODEL", "").strip()

# Read-only whitelist. Anything outside this list is auto-denied in -p mode
# (non-interactive can't prompt), so the client cannot edit files or run shell.
READ_ONLY_TOOLS = "Read Grep Glob"
TIMEOUT_S = int(os.environ.get("BRIDGE_TIMEOUT", "240"))  # per-call wall-clock cap
_EFFORTS = {"low", "medium", "high", "xhigh", "max"}  # claude --effort levels
MAX_THREADS = 256        # FIFO-evict beyond this to bound memory
MAX_THREAD_NAME = 128    # reject absurd thread names
MAX_QUESTION_CHARS = 100_000  # guard ARG_MAX / runaway cost

mcp = FastMCP(name="codebase-bridge")

# --- session + cost state (in-memory, per server process) ---------------------
# A "thread" is a friendly name the caller reuses to keep ONE Claude Code session
# alive across questions: cheaper (prompt-cache hits) and contextual (no re-explore).
_state_lock = threading.Lock()           # guards the dicts below (quick mutations)
_THREADS = {}  # name -> {session_id, model, model_actual, cost, calls}
_EPHEMERAL = {"cost": 0.0, "calls": 0}   # no-thread one-off calls
_thread_locks = {}  # name -> Lock, held across a whole same-thread call (serialize)


def _thread_lock(thread):
    """Return the per-thread lock, creating it under the state lock. Held across the
    full birth/resume + _invoke so concurrent same-thread calls serialize (different
    threads still run concurrently)."""
    with _state_lock:
        lk = _thread_locks.get(thread)
        if lk is None:
            lk = _thread_locks[thread] = threading.Lock()
        return lk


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
           "--allowedTools", READ_ONLY_TOOLS]
    if session_id:
        cmd.append(f"--resume={session_id}")
    if model:
        cmd.append(f"--model={model}")
    if effort:
        cmd.append(f"--effort={effort}")
    cmd += ["--", question]
    try:
        proc = subprocess.run(cmd, cwd=str(REPO), capture_output=True,
                              text=True, timeout=TIMEOUT_S)
    except FileNotFoundError:
        return ("[bridge] `claude` CLI not found on PATH. Install Claude Code and "
                "ensure `claude` is runnable."), None, []
    except subprocess.TimeoutExpired:
        return f"[bridge] claude timed out after {TIMEOUT_S}s (raise BRIDGE_TIMEOUT).", None, []
    except OSError as e:  # e.g. E2BIG from an oversized question, permission errors
        return f"[bridge] failed to launch claude: {e}", None, []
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
        return f"[bridge] claude exited {proc.returncode}:\n{proc.stderr.strip()[:2000]}", None, steps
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
    if model.startswith("-"):  # belt-and-suspenders vs flag injection
        notes += f"[bridge] NOTE: ignoring invalid model '{model}' (leading '-').\n"
        model = ""
    if len(thread) > MAX_THREAD_NAME:
        return f"[bridge] thread name too long ({len(thread)} > {MAX_THREAD_NAME})."

    # Ephemeral: no thread -> fresh session, no state kept.
    if not thread:
        ans, result, steps = _invoke(question, model=model or (MODEL or None),
                                     effort=effort or None)
        if result is not None:
            with _state_lock:
                _EPHEMERAL["cost"] += result.get("total_cost_usd") or 0.0
                _EPHEMERAL["calls"] += 1
        return _render(ans, result, "", None, steps, show_steps, notes)

    # Hold the per-thread lock across the WHOLE call so concurrent same-thread
    # requests serialize (no double-birth / clobbered session/cost).
    with _thread_lock(thread):
        with _state_lock:
            st = _THREADS.get(thread)

        # Thread birth: bind the model, start a fresh session, capture its id.
        if st is None:
            bind_model = model or (MODEL or "")
            ans, result, steps = _invoke(question, model=bind_model or None,
                                         effort=effort or None)
            if result is None:
                return _render(ans, None, thread, None, steps, show_steps, notes)
            sid = result.get("session_id")
            if not sid:
                # No session id -> can't resume later. Answer as a one-off rather
                # than create broken thread state that silently never resumes.
                with _state_lock:
                    _EPHEMERAL["cost"] += result.get("total_cost_usd") or 0.0
                    _EPHEMERAL["calls"] += 1
                notes += (f"[bridge] NOTE: no session id returned; answered thread "
                          f"'{thread}' as a one-off (follow-ups won't resume).\n")
                return _render(ans, result, "", None, steps, show_steps, notes)
            with _state_lock:
                while len(_THREADS) >= MAX_THREADS:  # FIFO evict oldest
                    _THREADS.pop(next(iter(_THREADS)), None)
                st = _THREADS[thread] = {
                    "session_id": sid,
                    "model": bind_model,
                    "model_actual": _model_label(result),
                    "cost": result.get("total_cost_usd") or 0.0,
                    "calls": 1,
                }
            return _render(ans, result, thread, st, steps, show_steps, notes)

        # Thread resume: model is fixed for the session. Only NOTE a real switch
        # (requested differs from both the bound alias AND the resolved model id --
        # so re-passing the same effective model doesn't trigger a false refusal).
        if (model and model != st["model"]
                and model not in (st.get("model_actual") or "")):
            notes += (f"[bridge] NOTE: thread '{thread}' is bound to model "
                      f"'{st['model'] or st.get('model_actual') or 'default'}'; "
                      f"ignoring requested '{model}'. Switching models reprocesses the "
                      f"whole session -- start a new thread for a different model.\n")
        ans, result, steps = _invoke(question, session_id=st["session_id"],
                                     model=st["model"] or None, effort=effort or None)
        if result is not None:
            with _state_lock:
                st["cost"] += result.get("total_cost_usd") or 0.0
                st["calls"] += 1
                if result.get("session_id"):  # id can rotate on resume; keep latest
                    st["session_id"] = result["session_id"]
        return _render(ans, result, thread, st, steps, show_steps, notes)


@mcp.tool
def bridge_cost() -> str:
    """Report cumulative API cost of ask_codebase calls in this server process,
    broken down by thread plus a grand total."""
    with _state_lock:
        lines = ["[bridge] cost ledger (this server process):"]
        grand = _EPHEMERAL["cost"]
        for name, st in _THREADS.items():
            grand += st["cost"]
            lines.append(f"  thread '{name}': ${st['cost']:.4f} over "
                         f"{st['calls']} call(s) (model={st['model_actual']})")
        if _EPHEMERAL["calls"]:
            lines.append(f"  ephemeral (no thread): ${_EPHEMERAL['cost']:.4f} over "
                         f"{_EPHEMERAL['calls']} call(s)")
        lines.append(f"  TOTAL: ${grand:.4f}")
    return "\n".join(lines)


@mcp.tool
def bridge_forget(thread: str = "") -> str:
    """Drop a thread's session so the next call to that name starts fresh. Pass a
    thread name to forget just that one, or omit it to forget ALL threads. The cost
    ledger entry is cleared with it."""
    thread = (thread or "").strip()
    with _state_lock:
        if thread:
            existed = _THREADS.pop(thread, None) is not None
            _thread_locks.pop(thread, None)
            return f"[bridge] {'forgot' if existed else 'no such'} thread '{thread}'."
        n = len(_THREADS)
        _THREADS.clear()
        _thread_locks.clear()
    return f"[bridge] forgot {n} thread(s)."


class _TokenAuth:
    """Pure-ASGI bearer-token gate. Forwards lifespan/websocket scopes untouched
    so FastMCP's session manager still starts; only HTTP requests are checked."""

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

    if not TOKEN and not insecure:
        print("[bridge] ERROR: http transport requires BRIDGE_TOKEN. Set it, or pass "
              "--insecure-no-auth to run an OPEN server (only behind your own auth).",
              file=sys.stderr)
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

"""Claude on the person's own Claude subscription (Max), as a model for the
terminal amebo: `amebo --model=max`.

A subscription pays for Claude Code, not for API calls, so the call goes
through `claude -p`. Claude Code supplies the login and the model: amebo's
system prompt replaces its prompt, its own tools are off, and no settings,
CLAUDE.md, memory, skills or MCP servers of the person are loaded. It still
adds a few lines of its own that no option removes (date, OS, the account's
email, "call independent tools together").

amebo's tools reach Claude over MCP (newline-delimited JSON-RPC on stdio). The
MCP server Claude starts is max_bridge.py, a pipe to a unix socket held here,
so every tool call runs in the amebo process on its main thread: same
permissions, y/N questions, trace, citations and round limit as any other model.

The socket and files sit in a private (0700) directory: other people have
accounts on this machine and `shell` runs as the owner.
"""
from __future__ import annotations

import json
import os
import queue
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

BRIDGE = Path(__file__).with_name("max_bridge.py")
SERVER = "amebo"
DEFAULT_MODEL = "opus"  # Claude Code's alias for the newest Opus
# Tool rounds past the limit that still get "answer now" before a hard stop.
_GRACE_ROUNDS = 3

# Anything else in the environment (API keys above all: with one set, Claude
# Code bills the API instead of the subscription) stays out.
_ENV_KEEP = ("HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "PATH", "TERM", "CLAUDE_CONFIG_DIR")
_ENV_SET = {
    "ENABLE_TOOL_SEARCH": "false",            # every amebo tool visible, none deferred
    "MCP_TOOL_TIMEOUT": str(24 * 3600 * 1000),  # a y/N question waits for the person
    "MAX_MCP_OUTPUT_TOKENS": "200000",        # over this, output goes to a file it cannot read
    "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
}


class MaxError(RuntimeError):
    pass


def find_claude() -> Optional[str]:
    return shutil.which(os.getenv("AMEBO_MAX_CLAUDE", "claude"))


def as_text(messages: List[Dict]) -> str:
    """Earlier turns as text, to start a Claude session in the middle of a
    conversation (a resumed amebo session, or a switch from another model)."""
    lines = []
    for m in messages:
        content = m["content"]
        for b in [{"type": "text", "text": content}] if isinstance(content, str) else content:
            if b["type"] == "text":
                lines.append(f"{'person' if m['role'] == 'user' else 'you'}: {b['text']}")
            elif b["type"] == "tool_use":
                lines.append(f"(you ran {b['name']} {json.dumps(b['input'])})")
            elif b["type"] == "tool_result":
                lines.append(f"(result: {b['content']})")
    return "\n\n".join(lines)


class ClaudeMax:
    """One Claude Code session behind one amebo session. A new session starts
    from amebo's stored history; after that Claude Code holds the exchange,
    tool calls included, until reset() or a failed or interrupted turn."""

    def __init__(self, model: str = DEFAULT_MODEL):
        self.model = model
        self.claude = find_claude()
        self.session: Optional[str] = None
        # Claude Code files sessions by directory: a directory of its own keeps
        # these out of the person's own `claude --resume` list.
        self.home = Path(os.path.expanduser("~/.cache/amebo/max"))
        self.home.mkdir(parents=True, exist_ok=True)

    def reset(self) -> None:
        self.session = None

    def ask(self, prompt: str) -> str:
        """One question outside the conversation, no tools (thread summaries)."""
        return self._run(["--no-session-persistence"], "You summarize conversations.",
                         prompt, [], lambda name, inp: "", 0)

    def turn(self, system_prompt: str, messages: List[Dict], tools: List[Dict],
             call_tool: Callable[[str, Dict], str], max_rounds: int) -> str:
        """The answer to messages[-1]. `call_tool` runs one of `tools`."""
        prompt = messages[-1]["content"]
        if self.session:
            args = ["--resume", self.session]
        else:
            self.session = str(uuid.uuid4())
            args = ["--session-id", self.session]
            if messages[:-1]:
                prompt = (f"<conversation_so_far>\n{as_text(messages[:-1])}\n"
                          f"</conversation_so_far>\n\n{prompt}")
        try:
            return self._run(args, system_prompt, prompt, tools, call_tool, max_rounds)
        except BaseException:  # Ctrl-C too: the session holds half a turn
            self.reset()
            raise

    def _run(self, session_args: List[str], system_prompt: str, prompt: str,
             tools: List[Dict], call_tool, max_rounds: int) -> str:
        # A closed terminal unwinds like exit: Claude stopped, files removed.
        hangup = signal.signal(signal.SIGHUP, lambda *_: sys.exit(129))
        try:
            return self._run_in(session_args, system_prompt, prompt, tools,
                                call_tool, max_rounds)
        finally:
            signal.signal(signal.SIGHUP, hangup)

    def _run_in(self, session_args: List[str], system_prompt: str, prompt: str,
                tools: List[Dict], call_tool, max_rounds: int) -> str:
        with tempfile.TemporaryDirectory(prefix="amebo-max-") as tmp:  # 0700
            sock_path = os.path.join(tmp, "tools.sock")
            Path(tmp, "system.md").write_text(system_prompt)
            Path(tmp, "mcp.json").write_text(json.dumps({"mcpServers": {SERVER: {
                "command": sys.executable, "args": [str(BRIDGE), sock_path]}} if tools else {}}))
            events: queue.Queue = queue.Queue()
            with socket.socket(socket.AF_UNIX) as server:
                server.bind(sock_path)
                server.listen(1)
                proc = subprocess.Popen(
                    [self.claude, "-p", *session_args,
                     "--model", self.model,
                     "--system-prompt-file", os.path.join(tmp, "system.md"),
                     "--system-prompt-snapshot", "off",  # /mode changes the prompt mid-session
                     "--tools", "",
                     "--strict-mcp-config", "--mcp-config", os.path.join(tmp, "mcp.json"),
                     "--allowedTools", f"mcp__{SERVER}",  # amebo asks, not Claude Code
                     "--permission-mode", "dontAsk",
                     "--setting-sources", "",
                     "--disable-slash-commands",
                     "--output-format", "stream-json", "--verbose"],
                    cwd=self.home, start_new_session=True,  # Ctrl-C reaches amebo only
                    env={**{k: os.environ[k] for k in _ENV_KEEP if k in os.environ}, **_ENV_SET},
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                for work in (lambda: self._send(proc, prompt),
                             lambda: self._read_claude(proc, events),
                             lambda: self._read_tools(server, events)):
                    threading.Thread(target=work, daemon=True).start()
                try:
                    return self._loop(proc, events, tools, call_tool, max_rounds)
                finally:
                    try:
                        os.killpg(proc.pid, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                    proc.wait()

    @staticmethod
    def _send(proc, prompt: str) -> None:
        try:
            with proc.stdin as pipe:
                pipe.write(prompt.encode())
        except BrokenPipeError:  # it exited early; its output says why
            pass

    @staticmethod
    def _read_claude(proc, events: queue.Queue) -> None:
        for line in proc.stdout:
            events.put(("claude", line, None))
        events.put(("exit", b"", None))

    @staticmethod
    def _read_tools(server, events: queue.Queue) -> None:
        try:
            conn, _ = server.accept()
        except OSError:  # closed before Claude connected
            return
        for line in conn.makefile("rb"):
            events.put(("tools", line, conn))

    def _loop(self, proc, events: queue.Queue, tools: List[Dict], call_tool,
              max_rounds: int) -> str:
        """Until Claude's result: run the tools it asks for, count its rounds."""
        rounds, last_id, stray = 0, None, []
        while True:
            kind, line, conn = events.get()
            if kind == "exit":
                raise MaxError(" ".join(stray)[-300:] or f"claude exited {proc.wait()}")
            if kind == "tools":
                reply = self._answer_rpc(json.loads(line), tools, call_tool,
                                         rounds > max_rounds)
                if reply is not None:
                    conn.sendall(json.dumps(reply).encode() + b"\n")
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                stray.append(line.decode(errors="replace").strip())
                continue
            if msg.get("type") == "assistant":
                m = msg["message"]
                # One model reply arrives as several events with the same id.
                if m["id"] != last_id and any(b["type"] == "tool_use" for b in m["content"]):
                    last_id, rounds = m["id"], rounds + 1
                    if rounds > max_rounds + _GRACE_ROUNDS:
                        self.reset()
                        return (f"(stopped after {rounds - 1} rounds of tool calls — "
                                "say continue to keep going)")
            elif msg.get("type") == "result":
                if msg.get("is_error") or msg.get("subtype") != "success":
                    raise MaxError(str(msg.get("result") or msg.get("errors")
                                       or msg.get("subtype")))
                return (msg.get("result") or "").strip()

    @staticmethod
    def _answer_rpc(req: Dict[str, Any], tools: List[Dict], call_tool,
                    out_of_rounds: bool) -> Optional[Dict]:
        """MCP, the part a tools-only server needs."""
        if "id" not in req or "method" not in req:
            return None  # a notification, or a reply to nothing we sent
        method, params = req["method"], req.get("params") or {}
        reply: Dict[str, Any] = {"jsonrpc": "2.0", "id": req["id"]}
        if method == "initialize":
            reply["result"] = {"protocolVersion": params["protocolVersion"],
                               "capabilities": {"tools": {}},
                               "serverInfo": {"name": SERVER, "version": "1"}}
        elif method == "ping":
            reply["result"] = {}
        elif method == "tools/list":
            reply["result"] = {"tools": [
                {"name": t["name"], "description": t["description"],
                 "inputSchema": t["input_schema"]} for t in tools]}
        elif method == "tools/call":
            text = ("Not run: no tool rounds left for this turn. Answer now with what you have."
                    if out_of_rounds
                    else call_tool(params["name"], params.get("arguments") or {}))
            reply["result"] = {"content": [{"type": "text", "text": text}]}
        else:
            reply["error"] = {"code": -32601, "message": f"no method {method}"}
        return reply

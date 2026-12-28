"""Terminal amebo on a Claude subscription (src/personal/max_model.py), against
a stand-in `claude` that speaks stream-json and calls tools over MCP the way
Claude Code does. No network, no login."""
import json
import os
import stat
import sys

import pytest

from src.personal import max_model
from src.personal.max_model import ClaudeMax, MaxError, as_text

FAKE = '''#!{python}
import json, os, subprocess, sys
argv = sys.argv[1:]
val = lambda f: argv[argv.index(f) + 1]
prompt = sys.stdin.read()
json.dump({{"argv": argv, "prompt": prompt, "env": dict(os.environ),
           "system": open(val("--system-prompt-file")).read()}}, open({log!r}, "w"))
emit = lambda d: print(json.dumps(d), flush=True)
def done(text, **kw):
    emit({{"type": "result", "subtype": "success", "is_error": False, "result": text, **kw}})
    sys.exit()
if "FAIL" in prompt:
    done("You've hit your limit", is_error=True)
if "CRASH" in prompt:
    print("Invalid flag"); sys.exit(1)
if "TOOLS" not in prompt:
    done("plain answer")
srv = json.load(open(val("--mcp-config")))["mcpServers"]["amebo"]
p = subprocess.Popen([srv["command"], *srv["args"]], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
def rpc(i, method, **params):
    p.stdin.write(json.dumps({{"jsonrpc": "2.0", "id": i, "method": method, "params": params}}) + "\\n"); p.stdin.flush()
    return json.loads(p.stdout.readline())
rpc(0, "initialize", protocolVersion="2025-06-18")
p.stdin.write(json.dumps({{"jsonrpc": "2.0", "method": "notifications/initialized"}}) + "\\n"); p.stdin.flush()
names = [t["name"] for t in rpc(1, "tools/list")["result"]["tools"]]
got = []
for n in range(int(prompt.split("TOOLS")[1].split()[0])):
    emit({{"type": "assistant", "message": {{"id": f"m{{n}}", "content": [{{"type": "tool_use", "name": "x"}}]}}}})
    import time; time.sleep(0.05)
    got.append(rpc(2 + n, "tools/call", name=names[0], arguments={{"n": n}})["result"]["content"][0]["text"])
done(" | ".join(got))
'''

TOOLS = [{"name": "echo", "description": "d", "input_schema": {"type": "object"}}]


@pytest.fixture
def client(tmp_path, monkeypatch):
    log = tmp_path / "log.json"
    fake = tmp_path / "claude"
    fake.write_text(FAKE.format(python=sys.executable, log=str(log)))
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("AMEBO_MAX_CLAUDE", str(fake))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-would-bill-the-api")
    c = ClaudeMax()
    c.log = lambda: json.loads(log.read_text())
    return c


def ask(client, text, history=(), call=lambda n, i: f"{n}{i['n']}", rounds=16):
    return client.turn("AMEBO PROMPT", [*history, {"role": "user", "content": text}],
                       TOOLS, call, rounds)


def flag(argv, name):
    return argv[argv.index(name) + 1]


def test_only_amebos_prompt_and_tools_and_no_api_key(client):
    assert ask(client, "hi") == "plain answer"
    seen = client.log()
    assert seen["system"] == "AMEBO PROMPT"
    assert flag(seen["argv"], "--tools") == ""
    assert flag(seen["argv"], "--setting-sources") == ""
    assert "--strict-mcp-config" in seen["argv"]
    assert not [k for k in seen["env"] if k.startswith("ANTHROPIC")]


def test_tools_run_in_this_process(client):
    ran = []
    out = ask(client, "TOOLS2 ", call=lambda n, i: ran.append((n, os.getpid())) or f"r{i['n']}")
    assert out == "r0 | r1"
    assert ran == [("echo", os.getpid())] * 2


def test_second_turn_resumes_and_sends_only_the_question(client):
    ask(client, "first")
    session = flag(client.log()["argv"], "--session-id")
    ask(client, "second", history=[{"role": "user", "content": "first"}])
    assert flag(client.log()["argv"], "--resume") == session
    assert client.log()["prompt"] == "second"


def test_new_session_starts_from_the_history(client):
    ask(client, "next", history=[
        {"role": "user", "content": "budget is $768"},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "a", "name": "shell",
                                           "input": {"command": "date"}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "a",
                                      "content": "[S1] Mon"}]}])
    prompt = client.log()["prompt"]
    assert "person: budget is $768" in prompt and "[S1] Mon" in prompt
    assert prompt.endswith("next")


def test_past_the_round_limit_tools_stop_running(client):
    ran = []
    out = ask(client, "TOOLS3 ", call=lambda n, i: ran.append(i) or "ok", rounds=2)
    assert len(ran) == 2
    assert "no tool rounds left" in out


def test_never_ending_tool_calls_are_stopped(client):
    assert "stopped after" in ask(client, "TOOLS50 ", rounds=1)
    assert client.session is None


@pytest.mark.parametrize("prompt,message", [("FAIL", "hit your limit"), ("CRASH", "Invalid flag")])
def test_a_failure_shows_its_cause_and_drops_the_session(client, prompt, message):
    with pytest.raises(MaxError, match=message):
        ask(client, prompt)
    assert client.session is None


def test_interrupt_during_a_tool_drops_the_session(client):
    def call(name, inp):
        raise KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        ask(client, "TOOLS1 ", call=call)
    assert client.session is None


def test_summary_is_outside_the_conversation(client):
    ask(client, "first")
    session = client.session
    assert client.ask("summarize") == "plain answer"
    assert "--no-session-persistence" in client.log()["argv"]
    assert client.session == session


def test_model_choice(client):
    from src.personal.repl import _pick_llm
    assert _pick_llm("max")[1:] == (max_model.DEFAULT_MODEL, "max")
    assert _pick_llm("max:fable")[1:] == ("fable", "max")


def test_no_claude_installed(monkeypatch):
    from src.personal.repl import _pick_llm
    monkeypatch.setenv("AMEBO_MAX_CLAUDE", "no-such-claude")
    assert "logged in" in _pick_llm("max")


def test_as_text_plain():
    assert as_text([{"role": "assistant", "content": "hello"}]) == "you: hello"

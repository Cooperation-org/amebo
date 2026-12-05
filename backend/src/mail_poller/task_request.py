"""
A forward that asks for a task becomes a Taiga story, and the forwarder hears
about it in the project's Slack channel.

A teammate forwards a client's email to the inbox with a note on top ("put this
on a task in the alonovo board", or just "make this a task"). The note is read
by the LLM, which answers one thing: is this a task request, and for which
project. Everything a person reads afterwards is verbatim: the story title is
the email subject, the description is the email itself.

Where each fact comes from (nothing kept here):
  - projects, their Taiga board and Slack channel -> each project's MAIN.md
    header (`**Task Board:** <taiga-instance> / <slug> — <board url>`,
    `**Slack Channel:** #name`)
  - the forwarder's Slack id -> Slack itself (users.lookupByEmail)
  - Taiga credentials -> env, TAIGA_<INSTANCE>_URL/USERNAME/PASSWORD, or the
    plain TAIGA_* set when TAIGA_URL is that instance's host
"""

from __future__ import annotations

import json
import logging
import os
import re
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional

logger = logging.getLogger(__name__)

PROJECTS_ROOT = Path(os.getenv("PROJECTS_REPO_ROOT", "/opt/shared/projects"))
ACTIVE_DIR = "Active"

_BOARD_RE = re.compile(r"^\s*([a-z0-9-]+)\s*/\s*([a-z0-9-]+)\s*(?:—|-|–)?\s*(https?://\S+)?", re.I)
_SUBJECT_PREFIX_RE = re.compile(r"^(\s*(fwd?|fw|re)\s*:|\s*-)+\s*", re.I)


@dataclass(frozen=True)
class Project:
    slug: str            # Active/<slug>
    name: str
    taiga_instance: str  # e.g. linkedtrust, workersvc
    taiga_slug: str
    board_url: str       # Chiku board; a story link is board_url + ?story=N
    slack_channel: str


def sender_note(body: str) -> str:
    """The forwarder's own words: everything above the forwarded block. Empty
    when the email is not a forward (then there is no note to read)."""
    m = _MARKER_RE.search((body or "").replace("\r\n", "\n"))
    return body.replace("\r\n", "\n")[:m.start()].strip() if m else ""


# Where a message starts inside a forwarded email: a forward or "Original
# Message" marker, Gmail's "On <date>, <name> wrote:" (often wrapped over two
# lines), or Outlook's "From: ... / Sent:" block.
_MARKER_RE = re.compile(
    r"^(?P<fwd>-{2,}\s*Forwarded message.*|Begin forwarded message.*|-{2,}\s*Original Message.*)$"
    r"|^(?P<wrote>On\b[^\n]*(?:\n[^\n]*)?wrote:)\s*$"
    r"|^(?P<outlook>From:[^\n]*\n\s*(?:Sent|Date):.*)$",
    re.IGNORECASE | re.MULTILINE,
)
_HEADER_LINE_RE = re.compile(r"^\s*(From|Date|Sent|Subject|To|Cc):\s*(.*)$", re.I)


def _header_block(lines: List[str]):
    """Leading From/Date/Sent/Subject/To/Cc lines (wrapped ones joined) ->
    ("From · Date", remaining lines)."""
    hdr, last, i = {}, None, 0
    while i < len(lines) and not lines[i].strip():
        i += 1
    while i < len(lines):
        hm = _HEADER_LINE_RE.match(lines[i])
        if hm:
            last = hm.group(1).lower()
            hdr[last] = hm.group(2).strip()
        elif last and lines[i].strip():
            hdr[last] += " " + lines[i].strip()
        else:
            break
        i += 1
    who = " · ".join(x for x in (hdr.get("from"), hdr.get("date") or hdr.get("sent")) if x)
    return who, lines[i:]


def _unquote(lines: List[str]) -> List[str]:
    """Drop one level of '>' when the text is quoted."""
    filled = [ln for ln in lines if ln.strip()]
    if filled and sum(ln.lstrip().startswith(">") for ln in filled) * 2 > len(filled):
        return [re.sub(r"^\s*> ?", "", ln) for ln in lines]
    return lines


def parse_thread(body: str):
    """(note, messages) from a forwarded email, all verbatim. note: the
    forwarder's words above the forward. messages: [(who, text)], newest
    first, one per message in the thread."""
    body = (body or "").replace("\r\n", "\n").replace("﻿", "")
    note = sender_note(body)
    m = _MARKER_RE.search(body)
    if not m:
        return note, [("", body.strip())] if body.strip() else []
    rest, msgs = body[m.start():], []
    while rest:
        mk = _MARKER_RE.match(rest)
        if not mk:
            break
        after = rest[mk.end():].split("\n")[1:]
        if mk.group("wrote"):
            who = re.sub(r"^\s*On\s+|\s*wrote:\s*$", "", " ".join(mk.group("wrote").split()))
            lines = _unquote(after)
        elif mk.group("outlook"):
            who, lines = _header_block(rest.split("\n"))
        else:
            who, lines = _header_block(after)
        text = "\n".join(lines)
        nxt = _MARKER_RE.search(text)
        msg = (text[:nxt.start()] if nxt else text).strip()
        if msg:
            msgs.append((who, msg))
        rest = text[nxt.start():] if nxt else ""
    return note, msgs


def _key(text: str) -> str:
    """Same message whatever the quoting or line wrapping."""
    return re.sub(r"[^a-z0-9]", "", re.sub(r"(?m)^\s*>+", "", text.lower()))[:300]


def parse_description(description: str):
    """(notes, messages) back out of a story this module wrote."""
    notes, msgs = [], []
    parts = re.split(r"(?m)^### (.*)$", description or "")
    for line in parts[0].splitlines():
        if line.startswith("Forwarded by "):
            notes.append(line)
    for i in range(1, len(parts) - 1, 2):
        text = parts[i + 1].strip()
        if text:
            msgs.append((parts[i].strip(), text))
    return notes, msgs


def merge(notes: List[str], msgs, new_note: Optional[str], new_msgs):
    """Newest first, each forward note and each message once."""
    out_notes = ([new_note] if new_note else []) + [n for n in notes if n != new_note]
    seen, out = set(), []
    for who, text in list(new_msgs) + list(msgs):
        k = _key(text)
        if k and k not in seen:
            seen.add(k)
            out.append((who, text))
    return out_notes, out


def render(notes: List[str], msgs, limit: int = 60000) -> str:
    parts = ["\n".join(notes)] if notes else []
    for who, text in msgs:
        parts.append(f"### {who or 'Message'}\n\n{text}")
    return "\n\n".join(parts)[:limit]


def note_line(sender: str, note: str) -> str:
    return f"Forwarded by {sender}: " + " ".join((note or "").split())


def clean_subject(subject: str) -> str:
    return _SUBJECT_PREFIX_RE.sub("", subject or "").strip() or "(no subject)"


def load_projects(root: Path = PROJECTS_ROOT) -> List[Project]:
    """Projects that name both a Taiga board and a Slack channel in MAIN.md."""
    from src.services.board_service import _first_heading, _parse_header, _clean_value
    out = []
    active = root / ACTIVE_DIR
    if not active.is_dir():
        return out
    for d in sorted(active.iterdir()):
        md = d / "MAIN.md"
        if not md.is_file():
            continue
        text = md.read_text(errors="replace")
        f = _parse_header(text)
        board = _BOARD_RE.match(_clean_value(f.get("task_board", "")))
        channel = _clean_value(f.get("slack_channel", "")).split()[0:1]
        if not board or not board.group(3) or not channel or not channel[0].startswith("#"):
            continue
        out.append(Project(slug=d.name, name=_first_heading(text) or d.name,
                           taiga_instance=board.group(1).lower(), taiga_slug=board.group(2).lower(),
                           board_url=board.group(3).rstrip("/"), slack_channel=channel[0]))
    return out


# ---------------------------------------------------------------- the LLM call

_PROMPT = """A teammate forwarded an email to the team inbox and wrote a note above it.
Decide whether the note asks for a task (a task, story, ticket, card, to-do on a board).
If it does, pick the project the note names.

Note:
<<<{note}>>>

Email subject: {subject}

Projects (slug: name):
{projects}

Answer with JSON only: {{"task": true|false, "project": "<slug>"|null}}.
project is null when the note names no project in the list."""


def pick_project(note: str, subject: str, projects: List[Project],
                 llm: Optional[Callable[[str], str]] = None) -> Optional[str]:
    """Mail in the task folder is a task by where it was sent; the LLM only
    names the project the note asks for, from the list, or none."""
    return interpret(note + "\n(This is a task request.)", subject, projects, llm=llm)["project"]


def interpret(note: str, subject: str, projects: List[Project],
              llm: Optional[Callable[[str], str]] = None) -> Dict:
    prompt = _PROMPT.format(
        note=note[:3000], subject=subject,
        projects="\n".join(f"{p.slug}: {p.name}" for p in projects))
    text = (llm or _llm)(prompt)
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        raise ValueError(f"LLM gave no JSON: {text[:200]!r}")
    ans = json.loads(m.group(0))
    slugs = {p.slug for p in projects}
    project = ans.get("project")
    return {"task": bool(ans.get("task")), "project": project if project in slugs else None}


def _llm(prompt: str) -> str:
    from src.services.llm_client import first_text, get_llm_client, resolve_model
    client = get_llm_client()
    if client is None:
        raise RuntimeError("no LLM client configured")
    resp = client.messages.create(model=resolve_model("claude-sonnet-4-6"), max_tokens=200,
                                  messages=[{"role": "user", "content": prompt}])
    return first_text(resp)


# ---------------------------------------------------------------- Taiga

def taiga_client_for(instance: str):
    """amebo's Taiga service account on that instance."""
    from src.services.followup_claw import TaigaClient
    key = re.sub(r"[^A-Z0-9]", "_", instance.upper())
    url = os.getenv(f"TAIGA_{key}_URL")
    if url:
        return TaigaClient(url, os.getenv(f"TAIGA_{key}_USERNAME"), os.getenv(f"TAIGA_{key}_PASSWORD"))
    default = os.getenv("TAIGA_URL", "")
    if instance.lower() in default.lower().replace(".", ""):
        return TaigaClient()
    raise RuntimeError(f"no Taiga credentials for instance '{instance}'")


def _send(client, method: str, path: str, payload: dict):
    if not client._token:
        client._login()
    req = urllib.request.Request(client.host + path, data=json.dumps(payload).encode(),
                                 method=method,
                                 headers={"Authorization": f"Bearer {client._token}",
                                          "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read())


def _project_id(client, taiga_slug: str) -> int:
    return client._get(f"/api/v1/projects/by_slug?slug={taiga_slug}")["id"]


def open_stories(client, taiga_slug: str) -> List[Dict]:
    return client.open_stories(_project_id(client, taiga_slug))


def create_story(client, taiga_slug: str, subject: str, description: str) -> int:
    """New user story; returns its ref (the number in the board URL)."""
    return _send(client, "POST", "/api/v1/userstories",
                 {"project": _project_id(client, taiga_slug), "subject": subject,
                  "description": description})["ref"]


def update_story(client, story_id: int, note: str, new_msgs) -> int:
    """Fold a new forward into a story: newest on top, each message once."""
    story = client._get(f"/api/v1/userstories/{story_id}")
    notes, msgs = parse_description(story.get("description") or "")
    notes, msgs = merge(notes, msgs, note, new_msgs)
    return _send(client, "PATCH", f"/api/v1/userstories/{story_id}",
                 {"description": render(notes, msgs), "version": story["version"]})["ref"]


_STORY_PROMPT = """A teammate forwarded an email with this note:
<<<{note}>>>

Email subject: {subject}

Open stories on the board (ref: title):
{stories}

Does the note, or the subject, say this belongs on one of these existing stories?
Answer with JSON only: {{"story": <ref>|null}}. null means a new story."""


def find_story(stories: List[Dict], title: str, note: str,
               llm: Optional[Callable[[str], str]] = None) -> Optional[Dict]:
    """The open story this forward continues: same title, a story number in the
    note, or the one the LLM picks from the list. None means a new story."""
    by_ref = {s["ref"]: s for s in stories}
    for s in stories:
        if (s.get("subject") or "").strip().lower() == title.lower():
            return s
    m = re.search(r"(?:story|#)\s*#?(\d+)", note or "", re.I)
    if m and int(m.group(1)) in by_ref:
        return by_ref[int(m.group(1))]
    if not stories:
        return None
    text = (llm or _llm)(_STORY_PROMPT.format(
        note=(note or "")[:2000], subject=title,
        stories="\n".join(f"{s['ref']}: {s.get('subject', '')}" for s in stories[:200])))
    jm = re.search(r"\{.*\}", text or "", re.S)
    ref = json.loads(jm.group(0)).get("story") if jm else None
    try:
        return by_ref.get(int(ref)) if ref is not None else None
    except (TypeError, ValueError):
        return None


def file_story(project: "Project", sender: str, subject: str, body: str,
               llm: Optional[Callable[[str], str]] = None):
    """Create or continue the story for this forward. Returns (ref, title, updated)."""
    note, msgs = parse_thread(body)
    title = clean_subject(subject)
    line = note_line(sender, note)
    client = taiga_client_for(project.taiga_instance)
    story = find_story(open_stories(client, project.taiga_slug), title, note, llm=llm)
    if story:
        return update_story(client, story["id"], line, msgs), story.get("subject") or title, True
    return create_story(client, project.taiga_slug, title, render([line], msgs)), title, False


# ---------------------------------------------------------------- Slack

def slack_user_id(email: str) -> Optional[str]:
    import requests
    from src.services.slack_notify import _token
    r = requests.get("https://slack.com/api/users.lookupByEmail", params={"email": email},
                     headers={"Authorization": f"Bearer {_token()}"}, timeout=15).json()
    return (r.get("user") or {}).get("id") if r.get("ok") else None


def tell_slack(channel: str, forwarder: str, title: str, link: str, updated: bool = False) -> bool:
    from src.services.slack_notify import post
    uid = slack_user_id(forwarder)
    who = f"<@{uid}> " if uid else ""
    return post(channel, f"{who}{title}{' (updated)' if updated else ''}\n{link}")

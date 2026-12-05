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

_FWD_START_RE = re.compile(
    r"(-{2,}\s*Forwarded message|Begin forwarded message|-{2,}\s*Original Message"
    r"|^\s*On\b.+wrote:\s*$)",
    re.IGNORECASE | re.MULTILINE,
)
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
    m = _FWD_START_RE.search(body or "")
    return body[:m.start()].strip() if m else ""


# Where an earlier message starts inside the forwarded email: another forward
# or "Original Message" marker, Gmail's "On <date>, <name> wrote:" (often
# wrapped over two lines), Outlook's "From: ... / Sent:" block, or ">" quoting.
_EARLIER_RE = re.compile(
    r"^(-{2,}\s*Forwarded message.*|Begin forwarded message.*|-{2,}\s*Original Message.*"
    r"|On\b[^\n]*(\n[^\n]*)?wrote:\s*"
    r"|From:[^\n]*\n\s*(Sent|Date):.*"
    r"|>.*)$",
    re.IGNORECASE | re.MULTILINE,
)
_HEADER_LINE_RE = re.compile(r"^\s*(From|Date|Sent|Subject|To|Cc):\s*(.*)$", re.I)


def split_thread(body: str):
    """(note, latest_from, latest_date, latest, earlier), all verbatim.
    The forwarder's note; the newest message of the forwarded email, which is
    the task; and everything older, kept as context."""
    note = sender_note(body)
    m = _FWD_START_RE.search(body or "")
    if not m:
        return note, "", "", (body or "").strip(), ""
    lines = body[m.end():].splitlines()[1:]
    hdr, i = {}, 0
    if "wrote:" in m.group(0):
        # Inline reply: the quoted message is the newest one; drop one level of ">".
        hdr["from"] = re.sub(r"^\s*On\s+|\s*wrote:\s*$", "", m.group(0).strip())
        lines = [re.sub(r"^> ?", "", ln) for ln in lines]
    while i < len(lines) and (not lines[i].strip() and not hdr):
        i += 1
    last = None
    while i < len(lines):
        line = lines[i]
        hm = _HEADER_LINE_RE.match(line)
        if hm:
            last = hm.group(1).lower()
            hdr[last] = hm.group(2).strip()
        elif last and line.strip():
            hdr[last] += " " + line.strip()   # a header wrapped onto the next line
        else:
            break
        i += 1
    rest = "\n".join(lines[i:])
    em = _EARLIER_RE.search(rest)
    latest = (rest[:em.start()] if em else rest).strip()
    earlier = rest[em.start():].strip() if em else ""
    return note, hdr.get("from", ""), hdr.get("date") or hdr.get("sent", ""), latest, earlier


def story_description(sender: str, body: str, limit: int = 20000) -> str:
    """The story text: the forwarder's note, the newest message (the task),
    then the earlier thread as context. Nothing written here but the labels."""
    note, frm, when, latest, earlier = split_thread(body)
    parts = [f"Forwarded by {sender}: {note}"]
    who = " · ".join(x for x in (frm, when) if x)
    parts.append("## Latest message" + (f"\n{who}" if who else "") + f"\n\n{latest}")
    if earlier:
        parts.append(f"## Earlier in the thread\n\n{earlier}")
    return "\n\n".join(parts)[:limit]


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


def create_story(client, taiga_slug: str, subject: str, description: str) -> int:
    """New user story; returns its ref (the number in the board URL)."""
    project = client._get(f"/api/v1/projects/by_slug?slug={taiga_slug}")
    data = json.dumps({"project": project["id"], "subject": subject,
                       "description": description}).encode()
    if not client._token:
        client._login()
    req = urllib.request.Request(client.host + "/api/v1/userstories", data=data, method="POST",
                                 headers={"Authorization": f"Bearer {client._token}",
                                          "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read())["ref"]


# ---------------------------------------------------------------- Slack

def slack_user_id(email: str) -> Optional[str]:
    import requests
    from src.services.slack_notify import _token
    r = requests.get("https://slack.com/api/users.lookupByEmail", params={"email": email},
                     headers={"Authorization": f"Bearer {_token()}"}, timeout=15).json()
    return (r.get("user") or {}).get("id") if r.get("ok") else None


def tell_slack(channel: str, forwarder: str, title: str, link: str) -> bool:
    from src.services.slack_notify import post
    uid = slack_user_id(forwarder)
    who = f"<@{uid}> " if uid else ""
    return post(channel, f"{who}{title}\n{link}")

"""Reply guard: a Slack answer states the purpose, not the process.

Rule (prompts/amebo-for-claude.md and the instance identity_prompt): a reply is
concise, purposeful, and ends with ONE link to the thing made. Prompts alone did
not hold, so both answer paths (the backend in slack_commands, amebo-max in
max_answerer) check the reply here before posting and ask the model for one
rewrite when it fails. If the rewrite still fails, it is posted anyway and
logged: a long answer is better than silence.

Authority (prompts/authority.md) is stricter. A reply that orders a person
around, tags someone the writer did not mention, or states what nothing shows
is never posted: `overstep` catches the first two in code, and a separate model
call (prompts/reply-check.md, `check_prompt` and `verdict` here) reads the
reply against the thread and what amebo looked up. After ROUNDS tries,
UNCONFIRMED is posted instead.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, Optional

# Characters of visible text; a Slack link <url|label> counts as its label.
MAX_CHARS = 400

# Headings and openers that narrate the work instead of giving the result.
PROCESS_MARKERS = re.compile(
    r"what i did|here'?s what i did|steps i took|what i (?:read|checked|looked at)"
    r"|^\s*[*_]*(?:i (?:read|checked|searched|looked at|reviewed))\b",
    re.IGNORECASE | re.MULTILINE,
)

# Sentences about amebo itself ("I removed", "I've noted", "My mistake"): two or
# more is an account of the work, not the result.
_SELF = re.compile(r"(?:^|[.!?:]\s+|\n\s*)(?:I|I've|I'm|I'd|I'll|My)\b")
_APOLOGY = re.compile(r"my mistake|i should have|sorry|apolog", re.IGNORECASE)

_SLACK_LINK = re.compile(r"<([^|>]+)\|([^>]*)>")
_BARE_LINK = re.compile(r"<(https?://[^>]+)>")

REWRITE_INSTRUCTION = (
    "Your reply was not posted: {why}. Rewrite it for Slack. Focus on the "
    "PURPOSE, NOT THE PROCESS: the answer or what you made, in at most "
    f"{MAX_CHARS} characters, no account of what you read, checked or did, "
    "ending with ONE link to the thing made (a ticket, card, doc or other "
    "item, wherever the work lives). Reply with the rewritten message only."
)


ROUNDS = 3
UNCONFIRMED = "I could not confirm my answer to this, so I am not posting it."
CHECK_FILE = Path(__file__).resolve().parents[2] / "prompts" / "reply-check.md"
AUTHORITY_FILE = CHECK_FILE.with_name("authority.md")
# Most recent lookups kept, in characters.
MAX_EVIDENCE = 80000

_MENTION = re.compile(r"<@([A-Z0-9]+)(?:\|[^>]*)?>")
_BROADCAST = re.compile(r"<!(?:channel|here|everyone|subteam)[^>]*>")
# Someone else's words, quoted, are a fact about what they said.
_QUOTED = re.compile(r'"[^"\n]*"|\u201c[^\u201d\n]*\u201d|^\s*(?:>|&gt;).*$', re.MULTILINE)
_ORDER = re.compile(
    r"\bplease\b(?! (?:see|find)\b)"
    r"|\btreat (?:it|this|that|them|these|those) as\b"
    r"|\byou (?:should|must|need to|have to|ought to)\b"
    r"|(?:^|[.!?:;,]\s+|\n\s*|<@[A-Z0-9]+>[,:]?\s*)"
    r"(?:so )?(?:do not|don['\u2019]t|never|make sure|be sure to|remember to|hold off|wait (?:for|until))\b",
    re.IGNORECASE,
)

OVERSTEP_INSTRUCTION = (
    "Your reply was not posted: {why}. You are not authoritative. Say only what "
    "a person plainly said or a record shows, and say what you do not know. "
    "Words that can be read two ways: quote them and ask the person who wrote "
    "them, or leave them out. Give nobody instructions and tag nobody but the "
    "person who wrote to you. If you saved the same mistake anywhere, correct "
    f"it there. At most {MAX_CHARS} characters. Reply with the rewritten "
    "message only."
)


def authority_text() -> str:
    """prompts/authority.md without its header: the top of every Slack prompt."""
    return AUTHORITY_FILE.read_text().split("---\n", 2)[-1].strip()


def check_system_prompt() -> str:
    return CHECK_FILE.read_text().split("---\n", 2)[-1].strip()


def check_prompt(thread: str, evidence: str, reply: str) -> str:
    return (f"The thread:\n{thread}\n\n"
            f"What amebo looked up and did:\n{evidence[-MAX_EVIDENCE:] or '(nothing)'}\n\n"
            f"The reply to check:\n{reply}")


def verdict(text: Optional[str]) -> Dict[str, Any]:
    """The checker's JSON line. Anything unreadable does not pass."""
    m = re.search(r"\{.*\}", text or "", re.S)
    try:
        v = json.loads(m.group(0)) if m else {}
    except json.JSONDecodeError:
        v = {}
    if not isinstance(v.get("pass"), bool):
        return {"pass": False, "why": "the check gave no verdict"}
    return {"pass": v["pass"], "why": str(v.get("why") or "")}


def says_nothing(text: Optional[str]) -> bool:
    """Silence, or emoji alone: nothing to check."""
    t = (text or "").strip()
    return not t or t.lower() == "(silence)" or bool(re.fullmatch(r"(?::[\w+\-]+:\s*)+", t))


def overstep(text: str, sender: str = "", asked: str = "",
             names: Optional[Dict[str, str]] = None) -> Optional[str]:
    """Why this reply directs a person or talks to the wrong one, or None.
    `sender` wrote the message being answered, `asked` is its text, `names`
    maps Slack user ids to names."""
    if _BROADCAST.search(text):
        return "it notifies a whole channel or group"
    for uid in _MENTION.findall(text):
        first = ((names or {}).get(uid) or "").split(" ")[0]
        if uid == sender or f"<@{uid}" in asked \
                or (first and re.search(rf"\b{re.escape(first)}\b", asked, re.IGNORECASE)):
            continue
        return f"it tags <@{uid}>, who the person writing to you did not mention"
    m = _ORDER.search(_QUOTED.sub("", text))
    if m:
        return f"it tells a person what to do (\"{m.group(0).strip()}\")"
    return None


def visible_length(text: str) -> int:
    text = _SLACK_LINK.sub(lambda m: m.group(2), text)
    text = _BARE_LINK.sub("link", text)
    return len(text.strip())


def problem(text: str) -> Optional[str]:
    """Why this reply breaks the rule, or None when it is fine."""
    if not text:
        return None
    n = visible_length(text)
    if n > MAX_CHARS:
        return f"it is {n} characters, the limit is {MAX_CHARS}"
    if _APOLOGY.search(text):
        return "it apologizes; state the result only"
    n_self = len(_SELF.findall(text))
    if n_self >= 2:
        return f"it narrates what amebo did ({n_self} sentences start with I or My)"
    m = PROCESS_MARKERS.search(text)
    if m:
        return f"it narrates process (\"{m.group(0).strip()}\")"
    return None


"""Link-enrichment claw: where can we reach this person, and where do they reply?

Two closed-form passes over the CRM, both writing one field, crm.lead.x_links
(a JSON array of {url, kind, label, responds, source, date}). Elm renders it.

1. ENRICH (daily, top of Warm). Rules first, no web:
     - team notes on the card or its contact      -> source "noted by <name>"
     - the person's own emails (signature links)  -> "in their email"; and an
       email from them marks email as the channel they respond on
     - the card's notes/description               -> only profile links whose
       handle matches the person's (or org's) name
     - their org's site (one GET of the home page) -> community links (Discord,
       Telegram, Slack, forum ...) and name-matching profiles
     - a non-free-mail email domain               -> their site, if it answers
   Then, for the top N only, one targeted search per gap: a platform the notes
   mention without a link ("your Substack"), or no LinkedIn at all. A result is
   kept only when it carries the full name AND the org (or email domain);
   name-only matches go to a yes/no model check when one is available, else are
   dropped. Nothing is recorded on a miss. An existing link that looks like a
   different person is logged as a mismatch, never changed.

2. NOTES (hourly). Code finds mail.message rows newer than a watermark (no
   tokens). None: done. Some: ONE batched model call returns, per message, the
   places it names to reach the person and any follow-up date it states ("talk
   in January" -> date_deadline). A failed or capped call leaves the watermark,
   so the messages are read next hour. A small daily cap bounds calls.

Entries whose source starts with "noted by" or "added by" are ground truth:
never removed or edited. Links are written to every open card sharing the
person's email. Nothing is posted anywhere; the CRM write is the whole effect.

Run:  python -m src.services.link_enrich_claw [enrich|notes] [--dry-run]
      [--lead ID] [--limit N]
Env:  LINK_ENRICH_LIMIT (25), LINK_ENRICH_SEARCH_TOP (25), LINK_ENRICH_DAYS (14),
      LINK_ENRICH_STATE (/var/lib/amebo/link_enrich_state.json), LINK_ENRICH_BATCH (40),
      LINK_ENRICH_MODEL (claude-haiku-5-5), LINK_ENRICH_LLM_DAILY_CAP (24),
      LINK_ENRICH_LLM (amebo = amebo's SDK client and provider, the default;
      anthropic = ANTHROPIC_API_KEY directly), YDC_BIN (/opt/shared/tools/ydc).
The model is reached only through the SDK with a key from .env, never a CLI login.
"""

from __future__ import annotations

import argparse
import fcntl
import html
import json
import logging
import os
import re
import subprocess
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Callable, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

GROUND_TRUTH = ("noted by", "added by")
WARM_FIRST = ("needs touch", "needs demo")
WARM_WAITING = "waiting for client"
CLOSED_STAGES = ("closed", "cold")
FREE_MAIL = {
    "gmail.com", "googlemail.com", "yahoo.com", "hotmail.com", "outlook.com", "live.com",
    "aol.com", "icloud.com", "me.com", "mac.com", "msn.com", "proton.me", "protonmail.com",
    "comcast.net", "att.net", "verizon.net", "gmx.com", "ymail.com", "mail.com", "zoho.com",
}
TEAM_DOMAINS = {"linkedtrust.us", "cooperation.org", "workers.vc", "linkedclaims.com"}
TEAM_HANDLES = {"cooperation-org", "linkedtrust", "gvelez17", "goldavelez"}
NAME_SUFFIX = re.compile(r"\b(jr|sr|ii|iii|iv|phd|ph\.d|md|jd|j\.d|mba|esq|cpa)\b\.?", re.I)
ORG_STOP = {
    "the", "and", "for", "of", "inc", "llc", "ltd", "group", "center", "centre", "institute",
    "university", "foundation", "network", "national", "international", "company", "services",
    "program", "programs", "department", "division", "office", "bureau", "state", "college",
    "school", "association", "council", "partners", "consulting", "capital", "fund", "labs",
    "design", "media", "systems", "global", "america", "american", "united", "community",
}
PLATFORM_DOMAIN = {
    "linkedin": "linkedin.com", "substack": "substack.com", "bluesky": "bsky.app",
    "medium": "medium.com", "github": "github.com", "youtube": "youtube.com", "x": "x.com",
}
COMMUNITY_KINDS = ("discord", "telegram", "slack", "forum")
PROFILE_KINDS = ("linkedin", "substack", "x", "bluesky", "github", "medium", "youtube", "mastodon")
X_RESERVED = {"intent", "share", "home", "search", "i", "hashtag", "login", "signup", "explore", "settings"}
GH_RESERVED = {"orgs", "features", "about", "pricing", "login", "sponsors", "topics", "marketplace", "apps"}


# ------------------------------------------------------------------ URLs

URL_RE = re.compile(r"""https?://[^\s"'<>()\[\]]+""", re.I)
BARE_RE = re.compile(
    r"""(?<![\w./@])((?:[a-z]{2,3}\.)?linkedin\.com/in/[\w%-]+|[\w-]+\.substack\.com|t\.me/[\w+]+"""
    r"""|discord\.gg/[\w-]+|bsky\.app/profile/[\w.:-]+)""", re.I)


def urls_in(text: str) -> List[str]:
    text = html.unescape(text or "")
    out = [u.rstrip(".,;:!?*&>") for u in URL_RE.findall(text)]
    stripped = URL_RE.sub(" ", text)
    out += ["https://" + b.rstrip(".,;:") for b in BARE_RE.findall(stripped)]
    seen, res = set(), []
    for u in out:
        if u not in seen:
            seen.add(u)
            res.append(u)
    return res


def norm_url(u: str) -> str:
    """Comparable form: https, no www/country prefix on linkedin, no query, no
    trailing slash, lowercase host."""
    if not u:
        return ""
    if u.startswith("mailto:"):
        return u.lower()
    p = urlparse(u if "://" in u else "https://" + u)
    host = (p.netloc or "").lower()
    host = re.sub(r"^www\.", "", host)
    if host.endswith("linkedin.com"):
        host = "linkedin.com"
    if host == "twitter.com":
        host = "x.com"
    path = p.path.rstrip("/")
    return f"https://{host}{path}".lower()


def classify(u: str) -> Optional[Tuple[str, str, str]]:
    """(kind, handle, canonical url) for a reachable place, else None.
    Content links (posts, videos, docs) are not places and return None."""
    try:
        p = urlparse(u)
    except ValueError:
        return None
    host = re.sub(r"^www\.", "", (p.netloc or "").lower()).split(":")[0]
    parts = [s for s in p.path.split("/") if s]
    first = parts[0] if parts else ""
    if host.endswith("linkedin.com"):
        if len(parts) >= 2 and parts[0] == "in":
            return "linkedin", parts[1].lower(), f"https://www.linkedin.com/in/{parts[1]}"
        return None
    if host.endswith(".substack.com") and host not in ("www.substack.com", "substack.com"):
        sub = host.split(".")[0]
        if sub in ("open", "on", "support", "cdn", "substackcdn"):
            return None
        return "substack", sub, f"https://{host}"
    if host == "substack.com" and first.startswith("@"):
        return "substack", first[1:].lower(), f"https://substack.com/{first}"
    if host in ("x.com", "twitter.com", "mobile.twitter.com"):
        if len(parts) == 1 and first.lower() not in X_RESERVED and re.fullmatch(r"\w{1,15}", first):
            return "x", first.lower(), f"https://x.com/{first}"
        return None
    if host == "bsky.app" and len(parts) == 2 and parts[0] == "profile":
        return "bluesky", parts[1].lower(), f"https://bsky.app/profile/{parts[1]}"
    if host == "github.com" and len(parts) == 1 and first.lower() not in GH_RESERVED:
        return "github", first.lower(), f"https://github.com/{first}"
    if host == "medium.com" and first.startswith("@") and len(parts) == 1:
        return "medium", first[1:].lower(), f"https://medium.com/{first}"
    if host.endswith(".medium.com") and not parts:
        return "medium", host.split(".")[0], f"https://{host}"
    if host == "youtube.com" and parts and (first.startswith("@") or first in ("c", "channel", "user")):
        h = first[1:] if first.startswith("@") else (parts[1] if len(parts) > 1 else "")
        if h and (first.startswith("@") and len(parts) == 1 or len(parts) == 2):
            return "youtube", h.lower(), f"https://www.youtube.com/{'/'.join(parts)}"
        return None
    if host in ("discord.gg",) and first:
        return "discord", first, f"https://discord.gg/{first}"
    if host in ("discord.com", "discordapp.com") and len(parts) >= 2 and parts[0] == "invite":
        return "discord", parts[1], f"https://discord.gg/{parts[1]}"
    if host in ("t.me", "telegram.me") and first and first not in ("share", "iv"):
        return "telegram", first.lower(), f"https://t.me/{first}"
    if host == "join.slack.com" or (host.endswith(".slack.com") and host.split(".")[0] not in ("app", "api", "www", "status")):
        return "slack", host.split(".")[0], u.split("?")[0] if host == "join.slack.com" else f"https://{host}"
    if host == "matrix.to":
        return "other", (p.fragment or "matrix"), u
    if (host.split(".")[0] in ("forum", "community", "discourse", "discuss") and host.count(".") >= 1) \
            or host.endswith(".circle.so") or host.endswith(".mn.co") \
            or (host == "groups.google.com" and first == "g"):
        return "forum", host, f"https://{host}" + ("/" + "/".join(parts[:2]) if host == "groups.google.com" else "")
    if len(parts) == 1 and first.startswith("@") and re.fullmatch(r"@[\w.]+", first) and \
            ("mastodon" in host or host.endswith(".social") or host.startswith("social.")):
        return "mastodon", f"{first[1:].lower()}@{host}", f"https://{host}/{first}"
    return None


def is_team_url(u: str, team_names: Iterable[str] = ()) -> bool:
    host = re.sub(r"^www\.", "", urlparse(u).netloc.lower())
    if any(host == d or host.endswith("." + d) for d in TEAM_DOMAINS):
        return True
    c = classify(u)
    if not c:
        return False
    handle = c[1]
    if handle in TEAM_HANDLES:
        return True
    return any(name_matches_handle(handle, n) for n in team_names if len(name_tokens(n)) >= 2)


# ------------------------------------------------------------------ names

def name_tokens(name: str) -> List[str]:
    name = re.sub(r"\([^)]*\)", " ", name or "")
    name = NAME_SUFFIX.sub(" ", name)
    return [t for t in re.findall(r"[a-z]+", name.lower()) if t]


def org_tokens(org: str) -> List[str]:
    return [t for t in re.findall(r"[a-z0-9]+", (org or "").lower()) if len(t) >= 4 and t not in ORG_STOP]


def name_matches_handle(handle: str, name: str) -> bool:
    """Handle carries the last name and the first name (or starts with its
    initial): lanniasmall, z-weinberg, stvnrowley. A bare first name does not."""
    toks = name_tokens(name)
    if len(toks) < 2:
        return False
    h = re.sub(r"[^a-z]", "", handle.lower())
    first, last = toks[0], toks[-1]
    if len(last) < 3 or last not in h:
        return False
    return first in h or h.startswith(first[0]) or h.endswith(first)


def handle_looks_like_other_person(handle: str, name: str) -> bool:
    """A handle shaped like first-last whose parts share nothing with the
    person's name: jeanette-webster on John McMicken's card."""
    toks = name_tokens(name)
    if len(toks) < 2:
        return False
    parts = [p for p in re.split(r"[-_.]", handle.lower()) if p.isalpha() and len(p) >= 3]
    if len(parts) < 2:
        return False
    def related(p):
        return any(p == t or (len(t) >= 4 and (p.startswith(t[:4]) or t.startswith(p[:4]))) for t in toks)
    return not any(related(p) for p in parts)


def name_in_text(name: str, text: str) -> bool:
    toks = name_tokens(name)
    if len(toks) < 2:
        return False
    t = text.lower()
    last = toks[-1]
    if not re.search(rf"\b{re.escape(last)}\b", t):
        return False
    first = toks[0]
    if len(first) == 1:
        return True
    return bool(re.search(rf"\b{re.escape(first)}\b", t))


def org_in_text(org: str, text: str, email_domain: str = "") -> bool:
    t = text.lower()
    toks = org_tokens(org)
    if toks and any(re.search(rf"\b{re.escape(x)}", t) for x in toks):
        return True
    root = email_domain.split(".")[0] if email_domain and email_domain not in FREE_MAIL else ""
    return bool(root and len(root) >= 4 and root in t)


def strip_html(s: str) -> str:
    s = re.sub(r"<br\s*/?>|</p>|</div>|</li>", "\n", s or "", flags=re.I)
    return html.unescape(re.sub(r"<[^>]+>", " ", s))


def email_domain(addr: str) -> str:
    m = re.search(r"@([\w.-]+)", addr or "")
    return m.group(1).lower() if m else ""


# ------------------------------------------------------------------ x_links

def load_links(raw) -> Optional[List[dict]]:
    """Parsed x_links, [] when empty, None when it holds something we do not
    understand (left untouched)."""
    if not raw:
        return []
    try:
        v = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return v if isinstance(v, list) else None


def entry_key(e: dict) -> str:
    u = norm_url(e.get("url") or "")
    return u or f"{e.get('kind', '')}:{(e.get('label') or '').lower()}"


def merge_links(existing: List[dict], new: List[dict]) -> Tuple[List[dict], List[dict]]:
    """Existing order and entries kept; ground-truth entries never edited. A new
    entry with a known key is dropped, except that responds=true may be set on
    a non-ground-truth entry. Returns (merged, added_or_changed)."""
    merged = [dict(e) for e in existing]
    index = {entry_key(e): i for i, e in enumerate(merged)}
    changed = []
    for n in new:
        k = entry_key(n)
        if k in index:
            e = merged[index[k]]
            if n.get("responds") and not e.get("responds") and \
                    not str(e.get("source", "")).lower().startswith(GROUND_TRUTH):
                e["responds"] = True
                changed.append(e)
            continue
        index[k] = len(merged)
        merged.append(dict(n))
        changed.append(n)
    return merged, changed


def kinds_held(entries: List[dict]) -> set:
    return {e.get("kind") for e in entries}


def make_entry(kind, url, source, today, label="", responds=False) -> dict:
    return {"url": url, "kind": kind, "label": label or LABELS.get(kind, kind.title()),
            "responds": bool(responds), "source": source, "date": today}


LABELS = {"linkedin": "LinkedIn", "substack": "Substack", "x": "X", "bluesky": "Bluesky",
          "github": "GitHub", "medium": "Medium", "youtube": "YouTube", "mastodon": "Mastodon",
          "discord": "Discord", "telegram": "Telegram", "slack": "Slack", "forum": "Forum",
          "site": "Site", "email": "Email", "other": "Link"}


# ------------------------------------------------------------------ state

class State:
    """A small JSON file, read-modify-written under a lock so the 2-minute notes
    pass and the daily pass can share it."""

    def __init__(self, path: str):
        self.path = path

    def _locked(self, fn: Callable[[dict], None]) -> dict:
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        with open(self.path + ".lock", "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            try:
                with open(self.path) as f:
                    data = json.load(f)
            except (FileNotFoundError, ValueError):
                data = {}
            fn(data)
            tmp = self.path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(data, f, indent=1, sort_keys=True)
            os.replace(tmp, self.path)
            return data

    def read(self) -> dict:
        return self._locked(lambda d: None)

    def update(self, fn: Callable[[dict], None]) -> dict:
        return self._locked(fn)


class MemoryState(State):
    """Dry runs and tests: same interface, nothing on disk."""

    def __init__(self, data: Optional[dict] = None):
        self.data = data or {}

    def _locked(self, fn):
        fn(self.data)
        return self.data


# ------------------------------------------------------------------ model

class Model:
    """The small model through the SDK (amebo's llm_client by default, or
    ANTHROPIC_API_KEY directly), under a daily cap kept in State. call()
    returns parsed JSON or None (unavailable, capped, failed)."""

    def __init__(self, state: State, client=None, model: Optional[str] = None, cap: Optional[int] = None):
        self.state = state
        self.model = model or os.getenv("LINK_ENRICH_MODEL", "claude-haiku-5-5")
        self.cap = cap if cap is not None else int(os.getenv("LINK_ENRICH_LLM_DAILY_CAP", "24"))
        self.client = client
        self.calls = 0
        self.failed = False
        if client is None:
            if os.getenv("LINK_ENRICH_LLM", "amebo") == "anthropic":
                if os.getenv("ANTHROPIC_API_KEY"):
                    from anthropic import Anthropic
                    self.client = Anthropic(api_key=os.getenv("ANTHROPIC_API_KEY"))
            else:
                from src.services.llm_client import get_llm_client, resolve_model
                self.client = get_llm_client()
                self.model = resolve_model(self.model)

    def _take(self) -> bool:
        today = date.today().isoformat()
        ok = {"v": False}

        def f(d):
            c = d.get("llm") or {}
            if c.get("date") != today:
                c = {"date": today, "n": 0}
            if c["n"] < self.cap:
                c["n"] += 1
                ok["v"] = True
            d["llm"] = c
        self.state.update(f)
        return ok["v"]

    def call(self, system: str, prompt: str, max_tokens: int = 400):
        if self.client is None or self.failed:
            return None
        if not self._take():
            logger.warning("model daily cap %d reached; no call", self.cap)
            self.failed = True
            return None
        self.calls += 1
        try:
            r = self.client.messages.create(model=self.model, max_tokens=max_tokens, system=system,
                                            messages=[{"role": "user", "content": prompt}])
            text = "".join(getattr(b, "text", "") or "" for b in r.content if getattr(b, "type", "text") == "text")
        except Exception as e:
            logger.error("model call failed (%s); model off for this run", str(e)[:200])
            self.failed = True
            return None
        m = re.search(r"\{.*\}", text, re.S)
        try:
            return json.loads(m.group(0)) if m else None
        except ValueError:
            return None


# ------------------------------------------------------------------ web

def ydc_search(q: str, site: str = "") -> List[dict]:
    cmd = [os.getenv("YDC_BIN", "/opt/shared/tools/ydc"), "search", q, "--json", "-n", "8"]
    if site:
        cmd += ["--site", site]
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    try:
        res = json.loads(p.stdout).get("results", {})
    except ValueError:
        logger.warning("search failed: %s", p.stderr[:200])
        return []
    return [{"url": r.get("url", ""), "title": r.get("title", ""), "description": r.get("description", ""),
             "snippets": r.get("snippets") or []} for k in ("web", "news") for r in (res.get(k) or [])]


def http_get(url: str, limit: int = 400_000) -> Optional[str]:
    import requests
    try:
        r = requests.get(url, timeout=12, headers={"User-Agent": "Mozilla/5.0 (compatible; link-check)"},
                         stream=True, allow_redirects=True)
        if r.status_code != 200:
            return None
        body = r.raw.read(limit, decode_content=True)
        return body.decode(r.encoding or "utf-8", errors="replace")
    except Exception:
        return None


# ------------------------------------------------------------------ messages

HEADER_RE = re.compile(r"via email-poller\s*·\s*(?:forwarded by\s+\S+\s*·\s*original from\s+(\S+)|from\s+(\S+)\s*·\s*to\s+(\S+))", re.I)
QUOTE_RE = re.compile(r"\n\s*On .{5,200}?wrote:|\n-{2,}\s*Original Message|\n>|\nFrom: .*\nSent: ", re.I)
FWD_DATE_RE = re.compile(r"Date:\s*(.+)")


def email_sender(body_text: str) -> Tuple[str, str]:
    """(sender, recipient) from the poller's provenance line, lowercased."""
    m = HEADER_RE.search(body_text)
    if not m:
        return "", ""
    if m.group(1):
        return m.group(1).strip("<>").lower(), ""
    return (m.group(2) or "").strip("<>").lower(), (m.group(3) or "").strip("<>").lower()


def own_text(body_text: str) -> str:
    """The new part of an email: after a forwarded header block, before quotes."""
    t = body_text
    i = t.find("Forwarded message")
    if i >= 0:
        j = t.find("\nTo:", i)
        t = t[j + 1:] if j >= 0 else t[i:]
        t = t.split("\n", 1)[1] if "\n" in t else t
    m = QUOTE_RE.search(t)
    return t[:m.start()] if m else t


def sent_date(body_text: str, fallback: str) -> str:
    m = FWD_DATE_RE.search(body_text)
    if m:
        try:
            return parsedate_to_datetime(m.group(1).strip()).date().isoformat()
        except (TypeError, ValueError):
            pass
        try:
            return datetime.strptime(re.sub(r"\s+at\s+.*", "", m.group(1).strip()), "%a, %b %d, %Y").date().isoformat()
        except ValueError:
            pass
    return (fallback or "")[:10]


# ------------------------------------------------------------------ CRM access

class Crm:
    """Reads and writes the claw needs, over the shared OdooClient."""

    def __init__(self, odoo):
        self.o = odoo
        self._team = None

    def team(self) -> Dict[int, str]:
        """Team partner id -> person name (internal users; the service account
        excluded: its notes are research, not team notes)."""
        if self._team is None:
            rows = self.o._kw("res.users", "search_read", [[("share", "=", False)]],
                              {"fields": ["login", "name", "partner_id"]})
            self._team = {r["partner_id"][0]: r["name"] for r in rows
                          if r.get("partner_id") and "(service)" not in (r["name"] or "")
                          and not (r.get("login") or "").startswith("amebo@")}
            self._service = {r["partner_id"][0] for r in rows if r.get("partner_id")} - set(self._team)
            self._team_emails = {(r.get("login") or "").lower() for r in rows if "@" in (r.get("login") or "")}
        return self._team

    def service_partners(self) -> set:
        self.team()
        return self._service

    def team_emails(self) -> set:
        self.team()
        return self._team_emails

    def stage_ids(self) -> dict:
        return self.o._stage_ids()

    def leads(self, domain, fields=None) -> List[dict]:
        return self.o._kw("crm.lead", "search_read", [domain], {"fields": fields or LEAD_FIELDS})

    def partner(self, pid) -> dict:
        r = self.o._kw("res.partner", "read", [[pid]], {"fields": ["name", "is_company", "email", "website", "parent_id"]})
        return r[0] if r else {}

    def messages(self, lead_id, partner_id) -> List[dict]:
        dom = [("model", "=", "crm.lead"), ("res_id", "=", lead_id)]
        if partner_id:
            dom = ["|", "&", ("model", "=", "crm.lead"), ("res_id", "=", lead_id),
                   "&", ("model", "=", "res.partner"), ("res_id", "=", partner_id)]
        return self.o._kw("mail.message", "search_read", [dom + [("message_type", "in", ["comment", "email"])]],
                          {"fields": MSG_FIELDS, "order": "id asc"})

    def new_messages(self, after_id: int, limit: int = 500) -> List[dict]:
        return self.o._kw("mail.message", "search_read",
                          [[("id", ">", after_id), ("model", "in", ["crm.lead", "res.partner"]),
                            ("message_type", "in", ["comment", "email"])]],
                          {"fields": MSG_FIELDS, "order": "id asc", "limit": limit})

    def messages_by_id(self, ids) -> List[dict]:
        return self.o._kw("mail.message", "read", [list(ids)], {"fields": MSG_FIELDS}) if ids else []

    def last_id_before(self, when: str) -> int:
        r = self.o._kw("mail.message", "search_read", [[("date", "<", when)]],
                       {"fields": ["id"], "order": "id desc", "limit": 1})
        return r[0]["id"] if r else 0

    def open_cards_for(self, lead: dict) -> List[dict]:
        """This card plus every open card sharing the person's email."""
        stages = self.stage_ids()
        closed = [stages[s] for s in CLOSED_STAGES if s in stages]
        out = {lead["id"]: lead}
        em = (lead.get("email_from") or "").strip().lower()
        if em:
            dom = [("email_normalized", "=", em), ("active", "=", True)]
            if closed:
                dom.append(("stage_id", "not in", closed))
            for r in self.leads(dom, ["id", "x_links", "partner_linkedin", "name"]):
                out.setdefault(r["id"], r)
        return list(out.values())

    def write(self, lead_id: int, vals: dict) -> None:
        self.o._kw("crm.lead", "write", [[lead_id], vals])


LEAD_FIELDS = ["id", "name", "contact_name", "partner_name", "partner_id", "stage_id", "email_from",
               "website", "partner_linkedin", "description", "expected_revenue", "probability",
               "date_deadline", "function", "x_links"]
MSG_FIELDS = ["id", "model", "res_id", "body", "author_id", "date", "message_type"]


# ------------------------------------------------------------------ person

@dataclass
class Person:
    lead: dict
    name: str
    org: str
    email: str
    partner_email: str = ""
    site: str = ""

    @property
    def domain(self) -> str:
        return email_domain(self.email)


def person_of(crm: Crm, lead: dict) -> Person:
    name = (lead.get("contact_name") or "").strip()
    pemail = ""
    org = (lead.get("partner_name") or "").strip()
    if lead.get("partner_id"):
        p = crm.partner(lead["partner_id"][0])
        pemail = (p.get("email") or "").lower()
        if not name and not p.get("is_company"):
            name = p.get("name") or ""
        if not org and p.get("parent_id"):
            org = p["parent_id"][1]
    # cards named "Person — Org" (or "Person — campaign-slug") with no contact name
    head, _, tail = (lead.get("name") or "").partition(" — ")
    head, tail = head.strip(), tail.strip()
    if tail and not re.fullmatch(r"[a-z0-9-]+", tail):
        if not name and 2 <= len(head.split()) <= 3 and (not org or org.lower() == head.lower()):
            name = head
        if name and (not org or org.lower() == name.lower()):
            org = tail
    if org and name and org.lower() == name.lower():
        org = ""
    site = lead.get("website") or ""
    return Person(lead, name, org, (lead.get("email_from") or "").strip().lower(), pemail, site)


# ------------------------------------------------------------------ enrich pass

@dataclass
class Report:
    checked: int = 0
    skipped: int = 0
    by_kind: Dict[str, int] = field(default_factory=dict)
    by_route: Dict[str, int] = field(default_factory=dict)
    searches: int = 0
    mismatches: List[str] = field(default_factory=list)
    writes: List[str] = field(default_factory=list)

    def found(self, e, route):
        self.by_kind[e["kind"]] = self.by_kind.get(e["kind"], 0) + 1
        self.by_route[route] = self.by_route.get(route, 0) + 1


MENTION_RE = {
    "substack": re.compile(r"\b(?:your|his|her|their|my)\s+substack|\b(?:writes|posts|publishes|newsletter)\s+on\s+substack|'s\s+substack|\bon\s+substack\b", re.I),
    "bluesky": re.compile(r"\b(?:on|her|his|their|your)\s+(?:bluesky|bsky)\b", re.I),
    "medium": re.compile(r"\b(?:writes|posts|publishes)\s+on\s+medium\b|\b(?:your|his|her|their)\s+medium\s+(?:posts?|blog)", re.I),
    "youtube": re.compile(r"\b(?:your|his|her|their)\s+youtube(?:\s+channel)?\b", re.I),
    "github": re.compile(r"\b(?:your|his|her|their)\s+github\b", re.I),
}


def ranked_warm(crm: Crm, today: str) -> List[dict]:
    st = crm.stage_ids()
    first = [st[s] for s in WARM_FIRST if s in st]
    waiting = st.get(WARM_WAITING)
    rows = crm.leads([("stage_id", "in", first)]) if first else []
    if waiting:
        rows += crm.leads([("stage_id", "=", waiting), ("date_deadline", "!=", False), ("date_deadline", "<", today)])

    def key(r):
        grp = 0 if r["stage_id"] and r["stage_id"][0] in first else 1
        val = (r.get("expected_revenue") or 0) * (r.get("probability") or 0)
        return (grp, -val, r.get("date_deadline") or "9999")
    return sorted(rows, key=key)


class Enricher:
    def __init__(self, crm: Crm, state: State, model: Model, search=ydc_search, get=http_get,
                 today: Optional[str] = None, dry_run: bool = False):
        self.crm, self.state, self.model = crm, state, model
        self.search, self.get = search, get
        self.today = today or date.today().isoformat()
        self.dry = dry_run
        self.rep = Report()
        self.team_names = list(crm.team().values())

    # -- harvest by rule
    def harvest(self, per: Person, msgs: List[dict], held: List[dict]) -> List[Tuple[dict, str]]:
        found: List[Tuple[dict, str]] = []
        team = self.crm.team()
        service = self.crm.service_partners()
        team_emails = self.crm.team_emails()
        mine = {e for e in (per.email, per.partner_email) if e}
        outbound_urls = set()
        for m in msgs:
            t = strip_html(m["body"])
            if m["message_type"] == "email":
                snd, _ = email_sender(t)
                if snd in team_emails or snd.endswith("@linkedtrust.us"):
                    outbound_urls |= {norm_url(u) for u in urls_in(t)}

        def ok_profile(kind, handle, allow_org=True):
            if name_matches_handle(handle, per.name):
                return True
            if allow_org and kind in ("substack", "youtube", "github", "x", "medium"):
                h = re.sub(r"[^a-z0-9]", "", handle)
                return any(len(tk) >= 5 and tk in h for tk in org_tokens(per.org))
            return False

        def add(kind, url, source, route, label="", responds=False):
            found.append((make_entry(kind, url, source, self.today, label, responds), route))

        latest_reply = None
        for m in msgs:
            t = strip_html(m["body"])
            author = (m.get("author_id") or [0])[0]
            if m["message_type"] == "comment" and author in team:
                for u in urls_in(t):
                    c = classify(u)
                    if not c or is_team_url(u, self.team_names):
                        continue
                    kind, handle, canon = c
                    if kind in PROFILE_KINDS and handle_looks_like_other_person(handle, per.name):
                        logger.info("lead %s: note link %s looks like someone else; skipped", per.lead["id"], canon)
                        continue
                    add(kind, canon, f"noted by {team[author]}", "rule")
            elif m["message_type"] == "email":
                snd, _ = email_sender(t)
                if snd and snd in mine:
                    d = sent_date(t, m["date"])
                    if not latest_reply or d > latest_reply:
                        latest_reply = d
                    for u in urls_in(own_text(t)):
                        c = classify(u)
                        if not c or is_team_url(u, self.team_names) or norm_url(u) in outbound_urls:
                            continue
                        kind, handle, canon = c
                        if kind in PROFILE_KINDS and not ok_profile(kind, handle):
                            continue
                        add(kind, canon, "in their email", "rule")
            elif author in service:
                self._from_text(per, t, ok_profile, add, "in card notes")
        if latest_reply and per.email:
            add("email", f"mailto:{per.email}", "email from them", "rule", responds=True)
            found[-1][0]["date"] = latest_reply
        self._from_text(per, strip_html(per.lead.get("description") or ""), ok_profile, add, "in card notes")
        # org site and email domain
        site = per.site if per.site and not classify(per.site) else ""
        dom = per.domain
        if dom and dom not in FREE_MAIL and not any(dom == d or dom.endswith("." + d) for d in TEAM_DOMAINS):
            site_host = re.sub(r"^www\.", "", urlparse(site).netloc.lower()) if site else ""
            if not site_host or not (site_host == dom or site_host.endswith("." + dom) or dom.endswith("." + site_host)):
                cand = f"https://{dom}"
                if self.get(cand) is not None:
                    add("site", cand, "card email domain", "rule", label=dom)
                    site = site or cand
        if site:
            page = self.get(site)
            if page:
                for u in set(re.findall(r'href=["\']([^"\']+)["\']', page)):
                    if not u.startswith("http"):
                        continue
                    c = classify(html.unescape(u))
                    if not c or is_team_url(u, self.team_names):
                        continue
                    kind, handle, canon = c
                    if kind in COMMUNITY_KINDS or kind == "other":
                        label = f"{LABELS.get(kind, 'Link')} · {per.org or per.name}"[:60]
                        add(kind, canon, "linked from their site", "rule", label=label)
                    elif kind == "substack" or (kind in PROFILE_KINDS and name_matches_handle(handle, per.name)):
                        add(kind, canon, "linked from their site", "rule")
        return found

    def _from_text(self, per, text, ok_profile, add, source):
        for para in re.split(r"\n+", text):
            for u in urls_in(para):
                c = classify(u)
                if not c or is_team_url(u, self.team_names):
                    continue
                kind, handle, canon = c
                if kind in PROFILE_KINDS:
                    if ok_profile(kind, handle):
                        add(kind, canon, source, "rule")
                elif per.org and org_in_text(per.org, para) or per.name and name_in_text(per.name, para):
                    add(kind, canon, source, "rule", label=f"{LABELS.get(kind, 'Link')} · {per.org or per.name}"[:60])

    # -- mention -> find
    def gaps(self, per: Person, msgs: List[dict], have_kinds: set, card_linkedin: bool) -> List[Tuple[str, str]]:
        if len(name_tokens(per.name)) < 2:
            return []
        text = strip_html(per.lead.get("description") or "") + "\n" + "\n".join(strip_html(m["body"]) for m in msgs)
        out = []
        for kind, rx in MENTION_RE.items():
            if kind not in have_kinds and rx.search(text):
                out.append((kind, "mentioned in notes"))
        if "linkedin" not in have_kinds and not card_linkedin:
            out.append(("linkedin", "no LinkedIn on card"))
        return out[:2]

    def find(self, per: Person, kind: str) -> Optional[Tuple[dict, str]]:
        clean = " ".join(t.capitalize() for t in name_tokens(per.name))
        q = f'"{clean}" {per.org}'.strip() if per.org else f'"{clean}" {per.domain if per.domain not in FREE_MAIL else ""}'.strip()
        self.rep.searches += 1
        results = self.search(q, PLATFORM_DOMAIN.get(kind, ""))
        hits, ambiguous = {}, []
        for r in results:
            c = classify(r["url"])
            if not c or c[0] != kind:
                continue
            # the name must head the result's own title ("Lannia Small - Candid | LinkedIn"),
            # not just appear in it (a post, or someone else's profile, that mentions them)
            head = re.split(r" [-|–·] |, | on LinkedIn", r["title"])[0]
            if not (name_in_text(per.name, head) or (kind != "linkedin" and name_matches_handle(c[1], per.name))):
                continue
            text = " ".join([r["title"], r["description"]] + list(r["snippets"]))
            if org_in_text(per.org, text, per.domain):
                hits[norm_url(c[2])] = c
            elif name_matches_handle(c[1], per.name):
                ambiguous.append((c, r))
        if len(hits) == 1:
            c = next(iter(hits.values()))
            return make_entry(kind, c[2], f"search: name + {'org' if per.org else 'email domain'}", self.today), "search"
        if len(hits) > 1:
            logger.info("lead %s: %d %s profiles fit %s; none taken", per.lead["id"], len(hits), kind, per.name)
            return None
        if len(ambiguous) != 1:
            return None
        for c, r in ambiguous[:1]:
            v = self.model.call(
                "You check whether a web search result is the same person as a CRM contact. "
                "Answer only JSON {\"same\": true|false}. Say true only if the result clearly fits; if unsure, false.",
                f"Contact: {per.name}; org: {per.org or 'unknown'}; email domain: {per.domain or 'unknown'}; "
                f"title on card: {per.lead.get('function') or 'unknown'}.\n"
                f"Result: {r['url']}\n{r['title']}\n{r['description']}\n{' '.join(r['snippets'])[:800]}")
            if v and v.get("same") is True:
                return make_entry(kind, c[2], "search: name, model-checked", self.today), "llm"
        return None

    # -- one lead
    def enrich(self, lead: dict, may_search: bool) -> None:
        per = person_of(self.crm, lead)
        lid = lead["id"]
        held = load_links(lead.get("x_links"))
        if held is None:
            logger.warning("lead %s: x_links is not a JSON array; left alone", lid)
            self.rep.skipped += 1
            return
        # existing links that look like another person
        for fld in ("partner_linkedin", "website"):
            c = classify(lead.get(fld) or "")
            if c and c[0] == "linkedin" and handle_looks_like_other_person(c[1], per.name):
                msg = f"lead {lid} {lead['name']}: {fld} {lead[fld]} does not look like {per.name}"
                self.rep.mismatches.append(msg)
                logger.warning("mismatch: %s", msg)
        msgs = self.crm.messages(lid, lead["partner_id"][0] if lead.get("partner_id") else None)
        known = {norm_url(lead.get("website") or ""), norm_url(lead.get("partner_linkedin") or "")} - {""}
        card_linkedin = any((classify(lead.get(f) or "") or ("",))[0] == "linkedin" for f in ("partner_linkedin", "website"))
        new: List[Tuple[dict, str]] = []
        for e, route in self.harvest(per, msgs, held):
            if norm_url(e["url"]) in known and not e["responds"]:
                continue
            new.append((e, route))
        have = kinds_held(held) | {e["kind"] for e, _ in new}
        if may_search:
            for kind, why in self.gaps(per, msgs, have, card_linkedin):
                hit = self.find(per, kind)
                if hit:
                    new.append(hit)
                    logger.info("lead %s: %s found by %s (%s)", lid, kind, hit[1], why)
                else:
                    logger.info("lead %s: %s searched (%s), no verified match", lid, kind, why)
        entries = [e for e, _ in new]
        routes = {entry_key(e): r for e, r in new}
        merged, changed = merge_links(held, entries)
        for e in changed:
            self.rep.found(e, routes.get(entry_key(e), "rule"))
        self.rep.checked += 1
        if not changed:
            logger.info("lead %s %s: nothing new", lid, per.name or lead["name"])
        else:
            self._write_cards(lead, per, changed)
        if not self.dry:
            self.state.update(lambda d: d.setdefault("checked", {}).__setitem__(f"{self.crm.o.db}:{lid}", self.today))

    def _write_cards(self, lead, per, changed):
        li = next((e for e in changed if e["kind"] == "linkedin" and
                   (name_matches_handle(classify(e["url"])[1], per.name) or e["source"].startswith(("search", "noted by")))), None)
        for card in self.crm.open_cards_for(lead):
            held = load_links(card.get("x_links"))
            if held is None:
                logger.warning("card %s: x_links not a JSON array; left alone", card["id"])
                continue
            merged, ch = merge_links(held, changed)
            vals = {}
            if ch:
                vals["x_links"] = json.dumps(merged)
            if li and not card.get("partner_linkedin"):
                vals["partner_linkedin"] = li["url"]
            if not vals:
                continue
            line = f"card {card['id']} ({per.name or lead['name']}): " + "; ".join(
                f"{e['kind']} {e['url']} [{e['source']}{', responds' if e['responds'] else ''}]" for e in ch) + \
                (f"; partner_linkedin={vals['partner_linkedin']}" if "partner_linkedin" in vals else "")
            self.rep.writes.append(line)
            logger.info("%s %s", "WOULD WRITE" if self.dry else "write", line)
            if not self.dry:
                self.crm.write(card["id"], vals)


def run_enrich(crm: Crm, state: State, model: Model, limit: int, search_top: int, days: int,
               lead_id: Optional[int] = None, dry_run: bool = False, today: Optional[str] = None,
               search=ydc_search, get=http_get) -> Report:
    en = Enricher(crm, state, model, search, get, today, dry_run)
    today = en.today
    if lead_id:
        rows = crm.leads([("id", "=", lead_id)])
        for r in rows:
            en.enrich(r, True)
        return en.rep
    ranked = ranked_warm(crm, today)
    checked = state.read().get("checked", {})
    cutoff = (date.fromisoformat(today) - timedelta(days=days)).isoformat()
    done = 0
    for rank, r in enumerate(ranked):
        if done >= limit:
            break
        last = checked.get(f"{crm.o.db}:{r['id']}")
        if last and last > cutoff:
            logger.info("lead %s: checked %s, skipped", r["id"], last)
            en.rep.skipped += 1
            continue
        en.enrich(r, rank < search_top)
        done += 1
    return en.rep


# ------------------------------------------------------------------ notes pass

NOTE_SYSTEM = (
    "You read new CRM messages (team notes and emails), each about one contact, and return strict JSON only:\n"
    '{"messages":[{"id":int,"links":[{"url":str,"kind":str,"label":str,"responds":bool}],'
    '"follow_up_date":"YYYY-MM-DD"|null,"follow_up_reason":str|null}]}\n'
    "One entry per message id. links: only places to reach THAT contact that the message actually names (a URL, a "
    "handle, a named community such as 'the Metagov Discord'). kind is one of linkedin, substack, x, bluesky, github, "
    "medium, youtube, mastodon, discord, telegram, slack, forum, site, email, other. url may be \"\" when a place is "
    "named without a link. label is short, e.g. 'Discord · Metagov'. responds=true only when the message says this is "
    "where they reply or prefer to be reached, or the message is the contact's own reply on that channel. Never include "
    "the team's own links, signatures, or links to articles and documents.\n"
    "follow_up_date: only when the message states a time to get back in touch ('talk in January', 'after the "
    "holidays', 'back on the 20th'), resolved against the message date. Otherwise null. Never guess.")


class NotesPass:
    """Hourly. Code finds messages newer than the watermark (no tokens). None:
    done. Some: one batched model call, results written to x_links and
    date_deadline. A failed or capped call leaves the watermark where it was."""

    def __init__(self, crm: Crm, state: State, model: Model, today: Optional[str] = None,
                 dry_run: bool = False, batch: int = 40):
        self.crm, self.state, self.model = crm, state, model
        self.today = today or date.today().isoformat()
        self.dry, self.batch = dry_run, batch
        self.stats = {"new": 0, "sent": 0, "llm_calls": 0, "writes": 0}
        self.writes: List[str] = []
        self.latest: Dict[int, str] = {}

    def cards_for(self, m: dict) -> List[dict]:
        st = self.crm.stage_ids()
        closed = [st[s] for s in CLOSED_STAGES if s in st]
        dom = [("active", "=", True)] + ([("stage_id", "not in", closed)] if closed else [])
        key = "id" if m["model"] == "crm.lead" else "partner_id"
        out = {}
        for r in self.crm.leads([(key, "=", m["res_id"])] + dom):
            out[r["id"]] = r
            for c in self.crm.open_cards_for(r):
                out.setdefault(c["id"], c)
        return list(out.values())

    def run(self) -> dict:
        st = self.state.read()
        wm = st.get("notes_watermark")
        if wm is None:
            since = (datetime.now(timezone.utc) - timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
            wm = self.crm.last_id_before(since)
            logger.info("notes: first run, watermark %s (last 7 days)", wm)
        msgs = self.crm.new_messages(wm, self.batch)
        self.stats["new"] = len(msgs)
        items = []
        for m in msgs:
            text = strip_html(m.get("body") or "").strip()
            if not text or (m.get("author_id") or [0])[0] in self.crm.service_partners():
                continue
            snd = email_sender(text)[0]
            if snd and (snd in self.crm.team_emails() or snd.endswith("@linkedtrust.us")):
                continue  # our own outbound mail: nothing in it is theirs
            cards = self.cards_for(m)
            if cards:
                items.append((m, text, cards, person_of(self.crm, cards[0])))
        new_wm = max([wm] + [m["id"] for m in msgs])
        if items:
            self.stats["sent"] = len(items)
            team = self.crm.team()
            blocks = []
            for m, text, cards, per in items:
                author = (m.get("author_id") or [0, ""])
                who = f"note by team member {team[author[0]]}" if m["message_type"] == "comment" and author[0] in team \
                    else f"email ({m['message_type']})"
                blocks.append(f"--- message id {m['id']} ({who}, date {(m['date'] or '')[:10]})\n"
                              f"Contact: {per.name or cards[0].get('name')}; org: {per.org or 'unknown'}; "
                              f"email: {per.email or 'unknown'}; links on card: {cards[0].get('x_links') or '[]'}\n"
                              f"{(own_text(text) if m['message_type'] == 'email' else text)[:2500]}")
            out = self.model.call(NOTE_SYSTEM, f"Today: {self.today}.\n\n" + "\n\n".join(blocks),
                                  max_tokens=300 + 200 * len(items))
            self.stats["llm_calls"] = self.model.calls
            if out is None:
                logger.warning("notes: model unavailable; %d messages wait for the next pass", len(items))
                return self._done(wm)
            by_id = {r.get("id"): r for r in out.get("messages") or [] if isinstance(r, dict)}
            for m, text, cards, per in items:
                if m["id"] in by_id:
                    self.apply(m, text, cards, per, by_id[m["id"]])
        return self._done(new_wm)

    def _done(self, wm):
        if not self.dry:
            self.state.update(lambda d: d.__setitem__("notes_watermark", wm))
        logger.info("notes: new %d, sent %d, model calls %d, writes %d, watermark %s",
                    self.stats["new"], self.stats["sent"], self.stats["llm_calls"], self.stats["writes"], wm)
        return self.stats

    def apply(self, m, text, cards, per, res):
        team = self.crm.team()
        author = (m.get("author_id") or [0])[0]
        snd, _ = email_sender(text)
        ours = bool(snd) and (snd in self.crm.team_emails() or snd.endswith("@linkedtrust.us"))
        if m["message_type"] == "comment" and author in team:
            source = f"noted by {team[author]}"
        elif snd and snd in {per.email, per.partner_email}:
            source = "email from them"
        else:
            source = "our email" if ours else "chatter"
        mdate = (m.get("date") or self.today)[:10]
        entries = []
        for l in res.get("links") or []:
            url, kind = (l.get("url") or "").strip(), (l.get("kind") or "other").strip().lower()
            kind = kind if kind in LABELS else "other"
            if url:
                url = url if url.startswith(("http", "mailto:")) else "https://" + url.lstrip("/")
                if is_team_url(url, team.values()):
                    continue
                c = classify(url)
                if c:
                    kind, url = c[0], c[2]
            elif not l.get("label"):
                continue
            if ours:
                continue  # our own email names our links and our asks, not theirs
            if kind == "email" and source != "email from them":
                continue  # the card already has the address; it is a reply channel only when they wrote
            entries.append(make_entry(kind, url, source, mdate, (l.get("label") or "").strip()[:60], l.get("responds")))
        fd = str(res.get("follow_up_date") or "")
        follow = fd if re.fullmatch(r"\d{4}-\d{2}-\d{2}", fd) and fd > self.today and not ours else None
        for card in cards:
            # a card can appear under several messages of one batch: merge onto its latest value
            held = load_links(self.latest.get(card["id"], card.get("x_links")))
            vals = {}
            if held is not None and entries:
                merged, ch = merge_links(held, entries)
                if ch:
                    vals["x_links"] = self.latest[card["id"]] = json.dumps(merged)
            if follow:
                vals["date_deadline"] = follow
            if not vals:
                continue
            line = (f"card {card['id']} ({per.name or card.get('name')}) from message {m['id']}: "
                    + "; ".join(f"{e['kind']} {e['url'] or e['label']} [{source}]" for e in entries)
                    + (f"; follow-up {follow} ({res.get('follow_up_reason') or ''})" if follow else ""))
            self.writes.append(line)
            self.stats["writes"] += 1
            logger.info("%s %s", "WOULD WRITE" if self.dry else "write", line)
            if not self.dry:
                self.crm.write(card["id"], vals)


# ------------------------------------------------------------------ main

def main(argv: Optional[List[str]] = None) -> None:  # noqa: C901
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", nargs="?", default="enrich", choices=["enrich", "notes"])
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--lead", type=int)
    ap.add_argument("--limit", type=int, default=int(os.getenv("LINK_ENRICH_LIMIT", "25")))
    ap.add_argument("--no-model", action="store_true", help="never call the model")
    a = ap.parse_args(argv)
    from src.mail_poller.odoo_client import OdooClient
    disk = State(os.getenv("LINK_ENRICH_STATE", "/var/lib/amebo/link_enrich_state.json"))
    state = MemoryState(json.loads(json.dumps(disk.read()))) if a.dry_run else disk
    model = Model(state)
    if a.no_model:
        model.client = None
    crm = Crm(OdooClient())
    if a.mode == "notes":
        NotesPass(crm, state, model, dry_run=a.dry_run, batch=int(os.getenv("LINK_ENRICH_BATCH", "40"))).run()
        return
    rep = run_enrich(crm, state, model, a.limit, int(os.getenv("LINK_ENRICH_SEARCH_TOP", "25")),
                     int(os.getenv("LINK_ENRICH_DAYS", "14")), a.lead, a.dry_run)
    logger.info("enrich: checked %d, skipped %d, found %s, by route %s, searches %d, model calls %d, mismatches %d",
                rep.checked, rep.skipped, rep.by_kind, rep.by_route, rep.searches, model.calls, len(rep.mismatches))
    for mm in rep.mismatches:
        logger.info("MISMATCH %s", mm)


if __name__ == "__main__":
    main()

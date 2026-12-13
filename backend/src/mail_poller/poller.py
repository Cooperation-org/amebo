"""
Poller pipeline: turn one inbound email into a CRM chatter entry (MVP `+crm`).

Order (matches docs/email-poller-architecture.md):
  idempotency -> auto-reply skip -> Step 0 sender auth -> route by +tag ->
  resolve To:/Cc to a contact (create if unknown, +crm only) -> post to chatter.
Anything not filed is dead-lettered with a reason. Never a silent drop.

Collaborators (repo, odoo, authenticate) are injected so the pipeline is unit-
testable with fakes and crafted email.message objects.
"""

import hashlib
import logging
import re
import subprocess
from datetime import date
from email.message import Message
from email.utils import getaddresses, parseaddr, parsedate_to_datetime
from typing import Callable, List, Optional

from src.mail_poller.sender_auth import authenticate as _authenticate
from src.mail_poller.sender_auth import auth_results_from_message

logger = logging.getLogger(__name__)


def _sent_on(msg) -> str:
    """The day the email was sent, from its Date header; today when it has none."""
    try:
        return parsedate_to_datetime(msg.get("Date", "")).date().isoformat()
    except Exception:
        return date.today().isoformat()

# Stable service identity for this writer. Used as the provenance/trust signal so
# a poller-written record is distinguishable from a human edit. When the poller
# writes to abra, this is the binding's created_by (and needs a scope_access
# grant there). For Odoo chatter today it appears in the message stamp.
SERVICE_URI = "urn:abra:service:email-poller"


def _provenance_body(sender: str, recipient: str, body: str, forwarded: bool = False) -> str:
    """
    Plain-text chatter body with a visible provenance line, so the reader sees
    this was added by the poller and from whom (not a human edit).

    Plain text on purpose: Odoo's message_post over XML-RPC treats the body as
    plaintext (it would escape any HTML we sent), and converts it to readable
    HTML itself. Plain text also avoids any HTML-injection from the email body.
    """
    if forwarded:
        line = f"via email-poller · forwarded by {sender} · original from {recipient}"
    else:
        line = f"via email-poller · from {sender} · to {recipient}"
    return f"{line}\n\n{body or ''}"


_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_FWD_MARKER_RE = re.compile(
    r"(-{2,}\s*Forwarded message|Begin forwarded message|-{2,}\s*Original Message)",
    re.IGNORECASE,
)
_FROM_LINE_RE = re.compile(r"^\s*From:\s*(.+)$", re.IGNORECASE | re.MULTILINE)
_INLINE_WROTE_RE = re.compile(r"\bOn\b.+?<?([\w.+-]+@[\w-]+\.[\w.-]+)>?\s*wrote:", re.IGNORECASE | re.DOTALL)


_HDR_FIELD_RE = re.compile(r"^\s*([A-Za-z-]+):\s*(.*)$")


def _forwarded_headers(body: str) -> dict:
    """From/To/Cc of the first forwarded block, wrapped lines joined."""
    m = _FWD_MARKER_RE.search(body or "")
    if not m:
        return {}
    fields, cur = {}, None
    for line in body[m.end():].splitlines()[1:]:
        if not line.strip():
            if fields:
                break
            continue
        hm = _HDR_FIELD_RE.match(line)
        if hm:
            cur = hm.group(1).lower()
            fields[cur] = hm.group(2)
        elif cur:
            fields[cur] += " " + line.strip()
        else:
            break
    return fields


def forwarded_client_addresses(body: str, is_own: Callable[[str], bool]) -> List[str]:
    """
    The client(s) of a forwarded email, from the forwarded block. Used when the
    client is not in the outer To:/Cc (a plain forward).

    A forward of our own sent mail has one of us in From:, so the client is in
    that block's To:, then Cc. Otherwise the client is the From:.
    """
    if not body:
        return []
    hdrs = _forwarded_headers(body)
    if hdrs:
        frm = [a.lower() for a in _EMAIL_RE.findall(hdrs.get("from", ""))]
        if frm and not is_own(frm[0]):
            return [frm[0]]
        out = []
        for key in ("to", "cc"):
            for a in _EMAIL_RE.findall(hdrs.get(key, "")):
                a = a.lower()
                if not is_own(a) and a not in out:
                    out.append(a)
        return out
    # Inline quote: "On <date>, Name <addr> wrote:"
    im = _INLINE_WROTE_RE.search(body)
    if im and not is_own(im.group(1).lower()):
        return [im.group(1).lower()]
    return []


def forwarded_from_client(body: str, is_own: Callable[[str], bool]) -> bool:
    """A forward whose forwarded block is FROM the client: they wrote to us,
    so the next move is ours. A forward of our own sent mail is not."""
    if not body:
        return False
    hdrs = _forwarded_headers(body)
    if hdrs:
        frm = [a.lower() for a in _EMAIL_RE.findall(hdrs.get("from", ""))]
        return bool(frm) and not is_own(frm[0])
    im = _INLINE_WROTE_RE.search(body)
    return bool(im) and not is_own(im.group(1).lower())


def is_auto_reply(msg: Message) -> bool:
    if (msg.get("Auto-Submitted", "no") or "no").lower() != "no":
        return True
    if "bulk" in (msg.get("Precedence", "") or "").lower():
        return True
    _, frm = parseaddr(msg.get("From", "") or "")
    if frm.lower().startswith(("mailer-daemon@", "postmaster@")):
        return True
    return False


def extract_tag(msg: Message, base_local: str) -> str:
    """
    Find the +TAG the mail was sent to. Scans the headers that carry the
    delivery address. Defaults to 'crm' when none is visible (common for BCC,
    where Gmail may not preserve the +tag) since the inbox is the CRM inbox.
    """
    pat = re.compile(rf"\b{re.escape(base_local)}\+([a-z0-9_.-]+)@", re.IGNORECASE)
    for header in ("Delivered-To", "X-Original-To", "To", "Cc"):
        for value in msg.get_all(header, []):
            m = pat.search(value or "")
            if m:
                return m.group(1).lower()
    return "crm"


# Words that name an ACTION in the tag position. Anything else there is read as
# a team slug, which is what makes the plain `crm+vc@` form work — so these are
# reserved and cannot be team slugs.
ACTION_TAGS = ("crm", "intake", "project", "task", "rag")

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")


def parse_tag(raw: str):
    """Split a +tag into (action, team). team is None for the default CRM.

      crm.vc  -> ("crm", "vc")   explicit; works whatever the mailbox is called
      vc      -> ("crm", "vc")   a bare non-action word is a team, on the CRM inbox
      crm     -> ("crm", None)   the default database (ODOO_DB)
      intake  -> ("intake", None)

    A team that is not a valid slug comes back as ("crm", None) with the raw
    word as the action, so it dead-letters as an unrouted tag instead of being
    turned into a database name.
    """
    raw = (raw or "").strip().lower()
    if "." in raw:
        action, _, team = raw.partition(".")
        return action, (team if _SLUG_RE.match(team) else None)
    if raw in ACTION_TAGS:
        return raw, None
    if _SLUG_RE.match(raw):
        return "crm", raw
    return raw, None


def recipient_addresses(msg: Message, exclude_locals: List[str]) -> List[str]:
    """To: + Cc: addresses, lowercased, excluding our own inbox addresses."""
    pairs = getaddresses(msg.get_all("To", []) + msg.get_all("Cc", []))
    out, seen = [], set()
    for _, addr in pairs:
        a = addr.lower().strip()
        if not a or "@" not in a:
            continue
        local = a.split("@", 1)[0].split("+", 1)[0]
        if local in exclude_locals:   # our own inbox (base or +tag forms)
            continue
        if a not in seen:
            seen.add(a)
            out.append(a)
    return out


def _name_for(msg: Message, address: str) -> str:
    for name, addr in getaddresses(msg.get_all("To", []) + msg.get_all("Cc", [])):
        if addr.lower() == address and name:
            return name
    return address.split("@", 1)[0]


def body_text(msg: Message) -> str:
    """Prefer text/plain; fall back to stripped HTML."""
    if msg.is_multipart():
        plain = _first_part(msg, "text/plain")
        if plain is not None:
            return plain
        html = _first_part(msg, "text/html")
        return _strip_html(html) if html else ""
    payload = msg.get_payload(decode=True)
    text = payload.decode(msg.get_content_charset() or "utf-8", "replace") if payload else (msg.get_payload() or "")
    return _strip_html(text) if (msg.get_content_type() == "text/html") else text


def _first_part(msg: Message, ctype: str) -> Optional[str]:
    for part in msg.walk():
        if part.get_content_type() == ctype and "attachment" not in (part.get("Content-Disposition", "") or ""):
            payload = part.get_payload(decode=True)
            if payload is not None:
                return payload.decode(part.get_content_charset() or "utf-8", "replace")
    return None


def _strip_html(s: str) -> str:
    return re.sub(r"<[^>]+>", "", s or "").strip()


_URL_RE = re.compile(r"https?://[^\s>)\]]+")

# Where amebo's intake bucket lives in abra. Own scope + catcode so intake
# items never pollute golda's contacts or the linkedtrust refs.
INTAKE_SCOPE = "amebo"


def _abra_intake_sink(item: dict) -> None:
    """Default intake sink: store one intake item into the abra bucket via the
    abra CLI (abra self-configures its own DB; runs as the poller's amebo user
    with /opt/shared/tools on PATH). List args, no shell."""
    argv = [
        "abra", "store", item["name"], item["content"],
        "--qualifier", item["summary"],
        "--scope", INTAKE_SCOPE,
        "--cat", item["cat"],
        "--date", "today",
    ]
    result = subprocess.run(argv, capture_output=True, text=True, timeout=30)
    if result.returncode != 0:
        raise RuntimeError(
            f"abra store failed for intake item: {result.stderr.strip() or result.stdout.strip()}"
        )


class Poller:
    def __init__(self, config, repo, odoo, authenticate=_authenticate,
                 intake_sink: Optional[Callable[[dict], None]] = None):
        self.config = config
        self.repo = repo
        self.odoo = odoo
        self._authenticate = authenticate
        self._base_local = (config.imap_user.split("@", 1)[0] or "").lower()
        self.intake_sink = intake_sink or _abra_intake_sink
        # Task-request seams; None = the real Taiga / Slack / LLM / MAIN.md.
        self.load_projects = None
        self.llm = None
        self.file_story = None
        self.tell_slack = None

    def _own_address_test(self, sender: str, team=()) -> Callable[[str], bool]:
        """True for our side of a thread: the sender, the allowlist, trusted
        domains, the CRM's own users, and this inbox. Those are never the client."""
        own = {sender.lower(), *(a.lower() for a in self.config.allowlist), *team}
        domains = {d.lower() for d in self.config.trusted_domains}

        def is_own(addr: str) -> bool:
            addr = addr.lower()
            local, _, domain = addr.partition("@")
            return (addr in own or domain in domains
                    or local.split("+", 1)[0] == self._base_local)
        return is_own

    def _deposit_intake(self, msg: Message, mid: str, sender: str, subject: str) -> None:
        """Build a keyword-searchable intake item from an email and hand it to
        the intake sink (abra by default). Dead-letters on sink failure so an
        intake is never silently lost."""
        body = body_text(msg)
        links = _URL_RE.findall(body or "")
        today = date.today().isoformat()
        short = hashlib.sha1(mid.encode()).hexdigest()[:8]
        name = f"intake-{today}-{short}"
        summary = (f"{subject or '(no subject)'} — from {sender}")[:100]
        content_parts = [
            f"Subject: {subject}",
            f"From: {sender}",
            f"Captured: {today} (via +intake)",
        ]
        if links:
            content_parts.append("Links:\n" + "\n".join(links))
        content_parts.append("\n" + (body or "").strip()[:4000])
        item = {
            "name": name,
            "summary": summary,
            "content": "\n".join(content_parts),
            "cat": f"amebo/intake/{today[:4]}/{today[5:7]}",
        }
        try:
            self.intake_sink(item)
        except Exception as e:
            logger.warning("intake sink failed for %s: %s", mid, e)
            self.repo.dead_letter("intake_sink_failed", message_id=mid, from_addr=sender,
                                  subject=subject, tag="intake", detail=str(e)[:200])

    def _task_request(self, msg: Message, mid: str, sender: str, subject: str,
                      body: str, odoo, sent_as_task: bool = False) -> Optional[str]:
        """Taiga story on the project's board, one line to the forwarder in the
        project's Slack channel. Returns the story link.

        sent_as_task: mail sent to the +task address (Migadu files it in the
        "task" folder). It is a task by where it was sent; the note only names
        the project. Otherwise the note of a forward is asked whether it wants
        a task at all, and CRM filing happens either way."""
        from src.mail_poller import task_request as tr
        note = tr.sender_note(body) or (body.strip() if sent_as_task else "")
        if not note:
            return None
        try:
            projects = (self.load_projects or tr.load_projects)()
            if sent_as_task:
                slug = tr.pick_project(note, subject, projects, llm=self.llm)
            else:
                ans = tr.interpret(note, subject, projects, llm=self.llm)
                if not ans["task"]:
                    return None
                slug = ans["project"]
            project = next((p for p in projects if p.slug == slug), None)
            if project is None:
                self.repo.dead_letter("task_no_project", message_id=mid, from_addr=sender,
                                      subject=subject, detail=note[:200])
                return None
            ref, title, updated = (self.file_story or tr.file_story)(
                project, sender, subject, body, llm=self.llm)
            link = f"{project.board_url}?story={ref}"
            if not (self.tell_slack or tr.tell_slack)(project.slack_channel, sender, title, link,
                                                      updated):
                self.repo.dead_letter("task_slack_failed", message_id=mid, from_addr=sender,
                                      subject=subject, detail=link)
            return link
        except Exception as e:
            logger.exception("task request failed for %s", mid)
            self.repo.dead_letter("task_failed", message_id=mid, from_addr=sender,
                                  subject=subject, detail=str(e)[:200])
            return None

    def process(self, msg: Message, raw_bytes: bytes = None) -> str:
        """Process one message. Returns a short status string.

        msg: parsed email.message.Message object
        raw_bytes: raw RFC822 message bytes (for DKIM verification)
        """
        mid = (msg.get("Message-ID") or "").strip()
        subject = msg.get("Subject", "") or ""

        if not mid:
            self.repo.dead_letter("no_message_id", from_addr=parseaddr(msg.get("From", ""))[1],
                                  subject=subject)
            return "no_message_id"

        if self.repo.is_seen(mid):
            return "duplicate"

        if is_auto_reply(msg):
            self.repo.mark_seen(mid)
            return "auto_reply_skipped"

        from_hdr = msg.get("From", "") or ""
        ok, reason = self._authenticate(
            from_hdr, auth_results_from_message(msg),
            self.config.allowlist, self.config.trusted_domains,
            getattr(self.config, "trusted_authserv", ("google.com",)),
            raw_bytes,
        )
        if not ok:
            self.repo.dead_letter(reason, message_id=mid, from_addr=parseaddr(from_hdr)[1],
                                  subject=subject)
            self.repo.mark_seen(mid)
            return reason

        raw_tag = extract_tag(msg, self._base_local)
        tag, team = parse_tag(raw_tag)
        if tag == "task":
            link = self._task_request(msg, mid, parseaddr(from_hdr)[1], subject,
                                      body_text(msg), self.odoo, sent_as_task=True)
            self.repo.mark_seen(mid)
            return "task_filed" if link else "task_not_filed"
        if tag == "intake":
            # +intake → the amebo intake bucket (abra). Async drop, processed
            # later; connected to a task by keyword (either direction). Kept
            # under amebo's own scope+catcode so it never pollutes other data.
            self._deposit_intake(msg, mid, parseaddr(from_hdr)[1], subject)
            self.repo.mark_seen(mid)
            return "intake_filed"
        if tag != "crm":
            self.repo.dead_letter("unrouted_tag", message_id=mid, from_addr=parseaddr(from_hdr)[1],
                                  subject=subject, tag=raw_tag, detail=f"+{raw_tag} not handled yet")
            self.repo.mark_seen(mid)
            return "unrouted_tag"

        # Which team's CRM. Unset team = the default database, i.e. what every
        # deployment did before per-team routing existed.
        try:
            odoo = self.odoo.for_team(team) if team else self.odoo
        except Exception as e:
            self.repo.dead_letter("unknown_team", message_id=mid,
                                  from_addr=parseaddr(from_hdr)[1], subject=subject,
                                  tag=raw_tag, detail=str(e)[:200])
            self.repo.mark_seen(mid)
            return "unknown_team"

        sender = parseaddr(from_hdr)[1]
        body = body_text(msg)
        self._task_request(msg, mid, sender, subject, body, odoo)
        team_emails = getattr(odoo, "team_emails", None)
        try:
            team = team_emails() if team_emails else set()
        except Exception:
            logger.exception("could not read the CRM's users; teammates may be filed as clients")
            team = set()
        is_own = self._own_address_test(sender, team)
        recips = [a for a in recipient_addresses(msg, exclude_locals=[self._base_local])
                  if not is_own(a)]
        forwarded = False
        if not recips:
            # No client in To:/Cc — a plain forward. File under the client in
            # the forwarded block.
            recips, forwarded = forwarded_client_addresses(body, is_own), True
            if not recips:
                self.repo.dead_letter("no_recipient", message_id=mid, from_addr=sender,
                                      subject=subject, tag="crm")
                self.repo.mark_seen(mid)
                return "no_recipient"

        # Never a silent drop: a CRM that is down, or a team database that does
        # not exist, dead-letters with the reason instead of raising into the
        # runner, where the message would be marked read and lost.
        try:
            # The first client with an open CRM card gets the email on that
            # card; with no card, the first client's contact record.
            created = False
            target, lead_id = recips[0], None
            for addr in recips:
                lead_id = odoo.find_lead_by_email(addr)
                if lead_id:
                    target = addr
                    break
            skipped = [a for a in recips if a != target]
            text = _provenance_body(sender, target, body, forwarded=forwarded)
            if not lead_id:
                # No card: make one, so the email shows in the CRM front and the
                # person's status can move. A CRM without create_lead files on
                # the contact, as before.
                partner_id = odoo.find_partner_by_email(target)
                if partner_id is None:
                    partner_id = odoo.create_partner(_name_for(msg, target), target)
                    created = True
                make = getattr(odoo, "create_lead", None)
                if make:
                    try:
                        lead_id = make(partner_id, _name_for(msg, target), target)
                    except Exception:
                        logger.exception("could not make a card for %s; filing on the contact", target)
            if lead_id:
                odoo.post_on_lead(lead_id, subject, text)
            else:
                odoo.post_message(partner_id, subject, text)
            # The email is the touch: every card for this person reads as reached.
            # A failure here leaves the email filed, so it is logged, not dead-lettered.
            mark = getattr(odoo, "mark_reached", None)
            if mark:
                try:
                    their_move = forwarded and forwarded_from_client(body, is_own)
                    if their_move:
                        mark(target, _sent_on(msg), their_move=True)
                    else:
                        mark(target, _sent_on(msg))
                except Exception:
                    logger.exception("filed %s but could not mark %s reached", mid, target)
        except Exception as e:
            logger.exception("CRM write failed for %s (team=%s)", mid, team or "-")
            self.repo.dead_letter("crm_write_failed", message_id=mid, from_addr=sender,
                                  subject=subject, tag=raw_tag, detail=str(e)[:200])
            self.repo.mark_seen(mid)
            return "crm_write_failed"

        for other in skipped:
            self.repo.dead_letter("skipped_recipient", message_id=mid, to_addrs=other,
                                  subject=subject, tag=raw_tag, detail=f"filed under {target}")

        self.repo.mark_seen(mid)
        return "filed_created" if created else "filed"

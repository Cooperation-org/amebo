"""
Minimal Odoo XML-RPC client for the poller: resolve / create a contact and post
to its chatter. Structured calls (not parsing odoo-cli text output), but the same
auth pattern (ODOO_API_KEY / ODOO_USER).

This is the Writer + OdooResolver from the design, as a Python client so the
poller has no fragile shell-output parsing. The human-facing `odoo-cli log` verb
is a separate convenience; both end at the same `message_post`.

One process serves every team. A deployment where each team's CRM is its own
database names them from the team slug (ODOO_TEAM_DB_PATTERN, e.g. 'crm-{slug}',
the same variable amebo's CRM tools already use); `for_team(slug)` returns a
client bound to that database. Credentials, URL and everything else are shared,
exactly as they are for the tools.
"""

import logging
import os
import xmlrpc.client
from typing import Optional

logger = logging.getLogger(__name__)


class TeamRoutingDisabled(RuntimeError):
    """A mail addressed to a team arrived, but this deployment has no per-team
    database naming (ODOO_TEAM_DB_PATTERN unset). Refusing rather than filing it
    into whatever ODOO_DB happens to be: that would put one team's mail in
    another team's CRM."""


class OdooClient:
    def __init__(self, db: Optional[str] = None):
        self.url = os.getenv("ODOO_URL", "http://localhost:8069")
        self.db = db or os.getenv("ODOO_DB", "linkedtrust_crm")
        self.user = os.getenv("ODOO_USER", "admin")
        self.pwd = os.getenv("ODOO_API_KEY", "") or os.getenv("ODOO_PASSWORD", "")
        self.team_db_pattern = os.getenv("ODOO_TEAM_DB_PATTERN", "").strip()
        self._uid = None
        self._models = None
        self._team_clients = {}

    def for_team(self, slug: str) -> "OdooClient":
        """A client bound to that team's CRM database. Cached, so a busy inbox
        authenticates once per team rather than once per message."""
        if not slug:
            return self
        if not self.team_db_pattern:
            raise TeamRoutingDisabled(
                f"mail addressed to team '{slug}' but ODOO_TEAM_DB_PATTERN is unset"
            )
        db = self.team_db_pattern.format(slug=slug)
        if db == self.db:
            return self
        if db not in self._team_clients:
            self._team_clients[db] = OdooClient(db=db)
        return self._team_clients[db]

    def _connect(self):
        if self._uid is not None:
            return
        common = xmlrpc.client.ServerProxy(f"{self.url}/xmlrpc/2/common")
        self._uid = common.authenticate(self.db, self.user, self.pwd, {})
        if not self._uid:
            raise RuntimeError("Odoo authentication failed (check ODOO_USER / ODOO_API_KEY)")
        self._models = xmlrpc.client.ServerProxy(f"{self.url}/xmlrpc/2/object")

    def _kw(self, model, method, args, kwargs=None):
        self._connect()
        return self._models.execute_kw(self.db, self._uid, self.pwd, model, method, args, kwargs or {})

    def search_read(self, model, domain, fields=None, limit=None, order=None):
        """Generic search_read passthrough (same auth/env as the rest of this
        client). Kept public so read-only adapters (e.g. the contact-scoring
        claw's ``OdooContactReader``) can reuse this single Odoo access path
        instead of opening a second XML-RPC connection."""
        kwargs = {}
        if fields is not None:
            kwargs["fields"] = fields
        if limit is not None:
            kwargs["limit"] = limit
        if order is not None:
            kwargs["order"] = order
        return self._kw(model, "search_read", [domain], kwargs)

    def find_partner_by_email(self, email: str) -> Optional[int]:
        rows = self._kw("res.partner", "search_read",
                        [[("email", "=ilike", email)]], {"fields": ["id"], "limit": 1})
        return rows[0]["id"] if rows else None

    def team_emails(self) -> set:
        """Addresses of this CRM's internal users (the team). A teammate in a
        forwarded thread is our side, never the client. Read once per client."""
        if getattr(self, "_team_emails", None) is None:
            rows = self._kw("res.users", "search_read", [[("share", "=", False)]],
                            {"fields": ["login", "email"]})
            self._team_emails = {(r.get(k) or "").lower() for r in rows for k in ("login", "email")
                                 if "@" in (r.get(k) or "")}
        return self._team_emails

    def create_partner(self, name: str, email: str) -> int:
        pid = self._kw("res.partner", "create", [{"name": name or email, "email": email}])
        logger.info("created partner %s <%s> id=%s", name, email, pid)
        return pid

    def find_lead_by_email(self, email: str) -> Optional[int]:
        """The open CRM card (crm.lead) for this address, most recently touched."""
        rows = self._kw("crm.lead", "search_read",
                        [["|", ("email_normalized", "=", email.lower()),
                          ("partner_id.email", "=ilike", email)]],
                        {"fields": ["id"], "limit": 1, "order": "write_date desc"})
        return rows[0]["id"] if rows else None

    def create_lead(self, partner_id: int, name: str, email: str) -> int:
        """A card for a person the team emailed who had none, so the email is
        seen in the CRM front and the person's status can move."""
        lid = self._kw("crm.lead", "create", [{
            "name": name or email, "contact_name": name or "", "email_from": email,
            "partner_id": partner_id, "type": "opportunity"}])
        logger.info("created card %s for <%s>", lid, email)
        return lid

    def _stage_ids(self) -> dict:
        """Stage name (lowercase) -> id, plus the first stage and which are won."""
        if getattr(self, "_stage_map", None) is None:
            rows = self._kw("crm.stage", "search_read", [[]],
                            {"fields": ["id", "name", "is_won"], "order": "sequence, id"})
            self._stage_rows = rows
            self._stage_map = {(r["name"] or "").strip().lower(): r["id"] for r in rows}
        return self._stage_map

    def mark_reached(self, email: str, date: str, their_move: bool = False) -> list:
        """An email with this address was filed. Every card for the address (any
        campaign, any duplicate) carries the contacted date, and the status
        moves, by rule:

        - The team wrote to them: the card goes to the waiting stage
          (WARM_STAGE_WAITING, default "Waiting for client") and its follow-up
          date to the send date + WARM_FOLLOWUP_DAYS (default 7), unless a later
          follow-up date is already set.
        - They wrote to the team (``their_move``, a client's mail forwarded in):
          the card goes to the needs-touch stage (WARM_STAGE_TOUCH, default
          "Needs touch") with the follow-up date today.
        - Won cards keep their stage. A CRM without these stages keeps the old
          rule: a card in the first stage moves to the second.
        Returns the card ids written."""
        from datetime import date as _d, timedelta
        self._connect()
        if getattr(self, "_lead_fields", None) is None:
            self._lead_fields = set(self._kw("crm.lead", "fields_get", [], {"attributes": ["type"]}))
        stages = self._stage_ids()
        rows_s = self._stage_rows
        won = {r["id"] for r in rows_s if r.get("is_won")}
        waiting = stages.get(os.getenv("WARM_STAGE_WAITING", "Waiting for client").strip().lower())
        touch = stages.get(os.getenv("WARM_STAGE_TOUCH", "Needs touch").strip().lower())
        days = int(os.getenv("WARM_FOLLOWUP_DAYS", "7") or 7)
        field = "last_outreach_date" if "last_outreach_date" in self._lead_fields else (
            "x_last_contacted" if "x_last_contacted" in self._lead_fields else None)
        first = rows_s[0]["id"] if rows_s else None
        second = rows_s[1]["id"] if len(rows_s) > 1 else None
        day = date[:10]
        follow = day if their_move else (_d.fromisoformat(day) + timedelta(days=days)).isoformat()
        rows = self._kw("crm.lead", "search_read",
                        [["|", ("email_normalized", "=", email.lower()),
                          ("partner_id.email", "=ilike", email)]],
                        {"fields": ["id", "stage_id", "date_deadline"] + ([field] if field else [])})
        written = []
        for r in rows:
            vals = {}
            stage = r["stage_id"][0] if r.get("stage_id") else None
            if field and not their_move and (r.get(field) or "")[:10] < day:
                vals[field] = day
            if waiting and touch:
                if stage not in won:
                    target = touch if their_move else waiting
                    if stage != target:
                        vals["stage_id"] = target
                    cur = (r.get("date_deadline") or "")[:10]
                    if their_move or cur < follow:
                        vals["date_deadline"] = follow
            elif not their_move and first and second and stage == first:
                vals["stage_id"] = second
            if vals:
                self._kw("crm.lead", "write", [[r["id"]], vals])
                written.append(r["id"])
        return written

    def post_on_lead(self, lead_id: int, subject: str, body: str,
                     message_type: str = "email") -> int:
        return self._post("crm.lead", lead_id, subject, body, message_type)

    def post_message(self, partner_id: int, subject: str, body: str,
                     message_type: str = "email") -> int:
        return self._post("res.partner", partner_id, subject, body, message_type)

    def _post(self, model: str, res_id: int, subject: str, body: str, message_type: str) -> int:
        return self._kw(model, "message_post", [res_id], {
            "body": body,
            "subject": subject,
            "message_type": message_type,
            "subtype_xmlid": "mail.mt_comment",
        })

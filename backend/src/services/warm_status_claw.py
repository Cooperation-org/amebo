"""Warm-status claw: a closed-form daily loop, no AI.

Warm is everyone the team has already reached. Its stages are concrete:
needs demo, needs touch, waiting for client. The mail poller moves a card to
"waiting for client" when the team emails them (follow-up date = send date + 7
days unless a later one is set) and to "needs touch" when a client's reply is
forwarded in (see OdooClient.mark_reached). This loop does the one thing left:

  waiting for client, follow-up date today or past  ->  needs touch

so the card shows up in the prioritized touches list (Next, Warm). Nothing is
posted anywhere; the CRM write is the whole effect, and it is logged.

Config (env): WARM_STAGE_WAITING, WARM_STAGE_TOUCH (stage names),
WARM_DBS (comma-separated databases; default ODOO_DB). A database without both
stages is skipped.
"""

from __future__ import annotations

import logging
import os
from datetime import date
from typing import List

from src.mail_poller.odoo_client import OdooClient

logger = logging.getLogger(__name__)


def sweep(odoo: OdooClient, today: str | None = None) -> List[int]:
    today = today or date.today().isoformat()
    stages = odoo._stage_ids()
    waiting = stages.get(os.getenv("WARM_STAGE_WAITING", "Waiting for client").strip().lower())
    touch = stages.get(os.getenv("WARM_STAGE_TOUCH", "Needs touch").strip().lower())
    if not (waiting and touch):
        logger.info("db %s has no waiting/needs-touch stages; skipped", odoo.db)
        return []
    rows = odoo._kw("crm.lead", "search_read",
                    [[("stage_id", "=", waiting), ("date_deadline", "!=", False), ("date_deadline", "<=", today)]],
                    {"fields": ["id", "name", "date_deadline"]})
    ids = [r["id"] for r in rows]
    if ids:
        odoo._kw("crm.lead", "write", [ids, {"stage_id": touch}])
    for r in rows:
        logger.info("needs touch: %s %s (follow-up %s)", r["id"], r["name"], r["date_deadline"])
    return ids


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    dbs = [d.strip() for d in os.getenv("WARM_DBS", "").split(",") if d.strip()] or [None]
    for db in dbs:
        odoo = OdooClient(db)
        try:
            moved = sweep(odoo)
            logger.info("db %s: %d moved to needs touch", odoo.db, len(moved))
        except Exception:
            logger.exception("warm sweep failed on %s", odoo.db)


if __name__ == "__main__":
    main()

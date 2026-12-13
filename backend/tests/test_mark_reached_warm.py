from src.mail_poller.odoo_client import OdooClient


class Fake(OdooClient):
    def __init__(self, leads):
        self.db = "t"; self.leads = leads; self.writes = []
    def _connect(self):
        pass
    def _kw(self, model, method, args, kw=None):
        if model == "crm.lead" and method == "fields_get":
            return {"x_last_contacted": {}}
        if model == "crm.stage":
            return [{"id": 5, "name": "Fresh", "is_won": False}, {"id": 6, "name": "Waiting for client", "is_won": False},
                    {"id": 7, "name": "Needs touch", "is_won": False}, {"id": 8, "name": "Closed", "is_won": True}]
        if method == "search_read":
            return self.leads
        if method == "write":
            self.writes.append((args[0][0], args[1]))


def test_team_email_moves_to_waiting_with_followup():
    o = Fake([{"id": 1, "stage_id": [5, "Fresh"], "date_deadline": False, "x_last_contacted": False}])
    o.mark_reached("x@y.org", "2026-12-13")
    assert o.writes == [(1, {"x_last_contacted": "2026-12-13", "stage_id": 6, "date_deadline": "2026-12-20"})]


def test_later_followup_is_kept():
    o = Fake([{"id": 1, "stage_id": [6, "W"], "date_deadline": "2027-01-15", "x_last_contacted": "2026-12-01"}])
    o.mark_reached("x@y.org", "2026-12-13")
    assert o.writes == [(1, {"x_last_contacted": "2026-12-13"})]


def test_their_reply_moves_to_needs_touch():
    o = Fake([{"id": 1, "stage_id": [6, "W"], "date_deadline": "2026-12-20", "x_last_contacted": "2026-12-10"}])
    o.mark_reached("x@y.org", "2026-12-13", their_move=True)
    assert o.writes == [(1, {"stage_id": 7, "date_deadline": "2026-12-13"})]


def test_won_card_keeps_stage():
    o = Fake([{"id": 1, "stage_id": [8, "Closed"], "date_deadline": False, "x_last_contacted": "2026-12-01"}])
    o.mark_reached("x@y.org", "2026-12-13")
    assert o.writes == [(1, {"x_last_contacted": "2026-12-13"})]

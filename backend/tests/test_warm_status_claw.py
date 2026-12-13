from src.services import warm_status_claw as w


class FakeOdoo:
    db = "test"
    def __init__(self, stages, leads):
        self.stages, self.leads, self.writes = stages, leads, []
    def _stage_ids(self):
        return self.stages
    def _kw(self, model, method, args, kw=None):
        if method == "search_read":
            dom = dict((d[0], d[2]) for d in args[0] if d[1] in ("=", "<="))
            return [l for l in self.leads if l["stage_id"] == dom["stage_id"] and l["date_deadline"] and l["date_deadline"] <= dom["date_deadline"]]
        if method == "write":
            self.writes.append(args)


def test_due_waiting_moves_to_touch():
    o = FakeOdoo({"waiting for client": 6, "needs touch": 7}, [
        {"id": 1, "name": "a", "stage_id": 6, "date_deadline": "2026-12-10"},
        {"id": 2, "name": "b", "stage_id": 6, "date_deadline": "2026-12-20"},
        {"id": 3, "name": "c", "stage_id": 9, "date_deadline": "2026-12-01"},
    ])
    assert w.sweep(o, "2026-12-13") == [1]
    assert o.writes == [[[1], {"stage_id": 7}]]


def test_db_without_stages_is_skipped():
    o = FakeOdoo({"identified": 5}, [])
    assert w.sweep(o, "2026-12-13") == []
    assert o.writes == []

import json

from src.services import link_enrich_claw as le


class FakeCrm(le.Crm):
    def __init__(self, leads, msgs=(), partners=None):
        self.o = type("O", (), {"db": "test"})()
        self._leads = {l["id"]: dict(l) for l in leads}
        self._msgs = list(msgs)
        self._partners = partners or {}
        self.written = []

    def team(self):
        return {1: "Golda Velez"}

    def service_partners(self):
        return {2}

    def team_emails(self):
        return {"golda@linkedtrust.us"}

    def stage_ids(self):
        return {"needs touch": 7, "needs demo": 9, "waiting for client": 6, "closed": 8, "cold": 10}

    def leads(self, domain, fields=None):
        out = []
        for l in self._leads.values():
            ok = True
            for f, op, v in [d for d in domain if isinstance(d, tuple)]:
                lv = l.get(f)
                lv = lv[0] if isinstance(lv, list) else lv
                if op == "=" and lv != v or op == "in" and lv not in v or op == "<" and not (lv and lv < v) \
                        or op == "not in" and lv in v:
                    ok = False
            if ok:
                out.append(dict(l))
        return out

    def partner(self, pid):
        return self._partners.get(pid, {})

    def messages(self, lead_id, partner_id):
        return [m for m in self._msgs if (m["model"], m["res_id"]) in (("crm.lead", lead_id), ("res.partner", partner_id))]

    def new_messages(self, after_id, limit=500):
        return [m for m in self._msgs if m["id"] > after_id][:limit]

    def last_id_before(self, when):
        return 0

    def open_cards_for(self, lead):
        return [l for l in self._leads.values() if l["id"] == lead["id"] or
                (lead.get("email_from") and l.get("email_from") == lead.get("email_from"))]

    def write(self, lead_id, vals):
        self.written.append((lead_id, vals))
        self._leads[lead_id].update(vals)


def lead(i, **kw):
    base = {"id": i, "name": f"card {i}", "contact_name": "", "partner_name": "", "partner_id": False,
            "stage_id": [7, "Needs touch"], "email_from": "", "website": "", "partner_linkedin": "",
            "description": "", "expected_revenue": 0, "probability": 0, "date_deadline": False,
            "function": "", "x_links": False, "active": True}
    base.update(kw)
    return base


def nothing(url):
    return None


# ---------------------------------------------------------------- rules

def test_classify_places_not_content():
    assert le.classify("https://mx.linkedin.com/in/lanniasmall/")[0:2] == ("linkedin", "lanniasmall")
    assert le.classify("https://www.linkedin.com/posts/ethic_x") is None
    assert le.classify("https://name.substack.com/p/a-post")[0] == "substack"
    assert le.classify("https://t.me/metagov")[0] == "telegram"
    assert le.classify("https://discord.com/invite/abc")[2] == "https://discord.gg/abc"
    assert le.classify("https://x.com/intent/tweet") is None
    assert le.classify("https://youtu.be/xyz") is None
    assert le.classify("https://zebrasunite.mn.co")[0] == "forum"


def test_bare_links_in_text():
    assert "https://linkedin.com/in/lily-wendle-540a115a" in le.urls_in("LinkedIn linkedin.com/in/lily-wendle-540a115a;")


def test_name_and_mismatch():
    assert le.name_matches_handle("stvnrowley", "Steven Rowley J.D.")
    assert le.name_matches_handle("z-weinberg", "Zoe Weinberg")
    assert not le.name_matches_handle("thibauld", "Thibauld Favre")
    assert le.handle_looks_like_other_person("jeanette-webster-a4286913b", "John McMicken Jr.")
    assert not le.handle_looks_like_other_person("tucsonrealestateexperts", "Anne McKechnie")
    assert not le.handle_looks_like_other_person("lily-wendle-540a115a", "Lily Wendell")


def test_merge_keeps_ground_truth_and_dedupes():
    held = [{"url": "https://t.me/x", "kind": "telegram", "label": "Telegram", "responds": False,
             "source": "noted by Golda", "date": "2026-12-01"}]
    new = [le.make_entry("telegram", "https://t.me/x/", "rule", "2026-12-13", responds=True),
           le.make_entry("substack", "https://a.substack.com", "rule", "2026-12-13")]
    merged, changed = le.merge_links(held, new)
    assert merged[0] == held[0]  # noted entry untouched, even responds
    assert [e["kind"] for e in merged] == ["telegram", "substack"]
    assert len(changed) == 1


def test_bad_x_links_left_alone():
    assert le.load_links("not json") is None
    assert le.load_links("") == []


# ---------------------------------------------------------------- enrich

def test_search_accepts_only_name_headed_unique_org_match():
    crm = FakeCrm([lead(1, contact_name="Lannia Small", partner_name="Candid")])

    def search(q, site):
        return [
            {"url": "https://www.linkedin.com/in/someone-else", "title": "John Dowd - Fiduciary | LinkedIn",
             "description": "sat down with Lannia Small of Candid", "snippets": []},
            {"url": "https://www.linkedin.com/in/lanniasmall/", "title": "Lannia Small - Candid | LinkedIn",
             "description": "", "snippets": []},
        ]
    rep = le.run_enrich(crm, le.MemoryState(), le.Model(le.MemoryState(), client=None), 25, 25, 14,
                        today="2026-12-13", search=search, get=nothing)
    links = json.loads(crm._leads[1]["x_links"])
    assert links[0]["url"] == "https://www.linkedin.com/in/lanniasmall"
    assert links[0]["source"] == "search: name + org"
    assert crm._leads[1]["partner_linkedin"] == "https://www.linkedin.com/in/lanniasmall"
    assert rep.searches == 1


def test_two_fitting_profiles_means_none():
    crm = FakeCrm([lead(1, contact_name="Kevin Conlon", partner_name="Conlon Public Strategies")])

    def search(q, site):
        return [{"url": f"https://www.linkedin.com/in/kevin-conlon-{i}", "title": "Kevin Conlon - Conlon Public Strategies",
                 "description": "", "snippets": []} for i in (1, 2)]
    le.run_enrich(crm, le.MemoryState(), le.Model(le.MemoryState(), client=None), 25, 25, 14,
                  today="2026-12-13", search=search, get=nothing)
    assert crm.written == []


def test_rules_mismatch_email_reply_and_site_community():
    crm = FakeCrm(
        [lead(1, contact_name="John McMicken Jr.", partner_name="Evergreen", email_from="john@evgoh.com",
              website="https://www.evgoh.com", partner_linkedin="https://www.linkedin.com/in/jeanette-webster-a4286913b/"),
         lead(2, contact_name="John McMicken Jr.", email_from="john@evgoh.com")],
        msgs=[{"id": 10, "model": "crm.lead", "res_id": 1, "message_type": "email", "author_id": [1, "Golda"],
               "date": "2026-12-10 10:00:00",
               "body": "<p>via email-poller · from john@evgoh.com · to golda@linkedtrust.us</p><p>Thanks! "
                       "https://twitter.com/johnmcmicken</p><p>On Mon, Dec 8 Golda wrote:</p><p>https://x.com/goldavelez</p>"}])
    pages = {"https://www.evgoh.com": '<a href="https://discord.gg/evg">Join our Discord</a>'
                                      '<a href="https://twitter.com/intent/tweet">share</a>'}
    rep = le.run_enrich(crm, le.MemoryState(), le.Model(le.MemoryState(), client=None), 25, 0, 14,
                        today="2026-12-13", search=lambda q, s: [], get=pages.get)
    assert rep.mismatches and "jeanette-webster" in rep.mismatches[0]
    links = json.loads(crm._leads[1]["x_links"])
    kinds = {e["kind"]: e for e in links}
    assert kinds["email"]["responds"] and kinds["email"]["date"] == "2026-12-10"
    assert kinds["x"]["url"] == "https://x.com/johnmcmicken"
    assert kinds["discord"]["label"] == "Discord · Evergreen"
    assert "goldavelez" not in json.dumps(links)
    assert crm._leads[1]["partner_linkedin"].endswith("jeanette-webster-a4286913b/")  # never overwritten
    assert json.loads(crm._leads[2]["x_links"])  # same email, other open card


def test_recently_checked_skipped_and_dry_run_writes_nothing():
    crm = FakeCrm([lead(1, contact_name="A B", email_from="a@b.org")])
    st = le.MemoryState({"checked": {"test:1": "2026-12-10"}})
    rep = le.run_enrich(crm, st, le.Model(st, client=None), 25, 25, 14, today="2026-12-13",
                        search=lambda q, s: [], get=nothing)
    assert rep.skipped == 1 and rep.checked == 0
    rep = le.run_enrich(crm, le.MemoryState(), le.Model(st, client=None), 25, 25, 14, today="2026-12-13",
                        search=lambda q, s: [], get=lambda u: "<html></html>", dry_run=True)
    assert rep.writes and crm.written == []


# ---------------------------------------------------------------- notes

class FakeClient:
    def __init__(self, reply=None, fail=False):
        self.reply, self.fail, self.calls = reply, fail, 0
        self.messages = self

    def create(self, **kw):
        self.calls += 1
        if self.fail:
            raise RuntimeError("billing")
        return type("R", (), {"content": [type("B", (), {"type": "text", "text": json.dumps(self.reply)})()]})()


def note(i, text, author=1, res_id=1):
    return {"id": i, "model": "crm.lead", "res_id": res_id, "message_type": "comment", "author_id": [author, "x"],
            "date": "2026-12-13 09:00:00", "body": f"<p>{text}</p>"}


def test_notes_no_new_messages_no_call():
    crm = FakeCrm([lead(1, contact_name="Ana Ruiz")], msgs=[note(5, "old")])
    st = le.MemoryState({"notes_watermark": 5})
    client = FakeClient()
    stats = le.NotesPass(crm, st, le.Model(st, client=client), today="2026-12-13").run()
    assert client.calls == 0 and stats["new"] == 0


def test_notes_one_batched_call_writes_links_and_follow_up():
    crm = FakeCrm([lead(1, contact_name="Ana Ruiz", email_from="ana@x.org"), lead(3, contact_name="Ana Ruiz", email_from="ana@x.org")],
                  msgs=[note(6, "she's on Telegram t.me/ana_r, talk in January"), note(7, "research", author=2),
                        note(8, "in the Metagov Discord")])
    st = le.MemoryState({"notes_watermark": 5})
    client = FakeClient({"messages": [
        {"id": 6, "links": [{"url": "t.me/ana_r", "kind": "telegram", "label": "Telegram", "responds": True}],
         "follow_up_date": "2027-01-05", "follow_up_reason": "talk in January"},
        {"id": 8, "links": [{"url": "", "kind": "discord", "label": "Discord · Metagov", "responds": False}],
         "follow_up_date": None}]})
    le.NotesPass(crm, st, le.Model(st, client=client), today="2026-12-13").run()
    assert client.calls == 1
    links = json.loads(crm._leads[1]["x_links"])
    assert links[0]["url"] == "https://t.me/ana_r" and links[0]["responds"] and links[0]["source"] == "noted by Golda Velez"
    assert links[1]["label"] == "Discord · Metagov"
    assert crm._leads[1]["date_deadline"] == "2027-01-05"
    assert json.loads(crm._leads[3]["x_links"])  # same email, other open card
    assert st.data["notes_watermark"] == 8


def test_notes_failed_call_keeps_watermark_and_cap_holds():
    crm = FakeCrm([lead(1, contact_name="Ana Ruiz")], msgs=[note(6, "on bluesky")])
    st = le.MemoryState({"notes_watermark": 5})
    le.NotesPass(crm, st, le.Model(st, client=FakeClient(fail=True)), today="2026-12-13").run()
    assert st.data["notes_watermark"] == 5 and crm.written == []
    capped = le.MemoryState({"notes_watermark": 5, "llm": {"date": le.date.today().isoformat(), "n": 24}})
    client = FakeClient({"messages": []})
    le.NotesPass(crm, capped, le.Model(capped, client=client, cap=24), today="2026-12-13").run()
    assert client.calls == 0 and capped.data["notes_watermark"] == 5


def test_person_from_card_name_not_campaign_slug():
    crm = FakeCrm([])
    p = le.person_of(crm, lead(1, name="Jahed Momand — Cerulean Ventures", partner_name="Jahed Momand"))
    assert (p.name, p.org) == ("Jahed Momand", "Cerulean Ventures")
    p = le.person_of(crm, lead(2, name="SEED SPOT — a-accelerators", partner_name="SEED SPOT"))
    assert p.name == ""

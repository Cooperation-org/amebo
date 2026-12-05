"""A forward whose note asks for a task -> Taiga story + Slack line. Fakes only."""

import email
from types import SimpleNamespace

from src.mail_poller.poller import Poller
from src.mail_poller.task_request import Project, interpret, sender_note

DKIM = "mx.google.com; dkim=pass header.i=@gmail.com; spf=pass; dmarc=pass"
ALONOVO = Project("alonovo", "Alonovo", "linkedtrust", "alonovo",
                  "https://marten.linkedtrust.us/p/alonovo/board", "#alonovo")
OTHER = Project("civicsky", "CivicSky", "linkedtrust", "civicsky",
                "https://marten.linkedtrust.us/p/civicsky/board", "#civworks-atproto")


class Repo:
    def __init__(self):
        self.seen, self.dead = set(), []

    def is_seen(self, m):
        return m in self.seen

    def mark_seen(self, m):
        self.seen.add(m)

    def dead_letter(self, reason, **kw):
        self.dead.append({"reason": reason, **kw})


class Odoo:
    def __init__(self):
        self.posts = []

    def team_emails(self):
        return set()

    def find_lead_by_email(self, e):
        return None

    def find_partner_by_email(self, e):
        return 1

    def create_partner(self, n, e):
        return 1

    def post_message(self, *a, **k):
        self.posts.append(a)
        return 1


FWD = ("{note}\n\n---------- Forwarded message ---------\n"
       "From: Alice Client <alice@client.org>\nDate: Mon\nSubject: Data feed\n"
       "To: Peter <peter@whatscookin.us>\n\nCan you send the feed spec?\n")


def mail(note):
    raw = ("From: Peter <peter@whatscookin.us>\nTo: bcc@workers.vc\nSubject: Fwd: Data feed\n"
           f"Message-ID: <m1@x>\nAuthentication-Results: {DKIM}\n\n" + FWD.format(note=note))
    return email.message_from_string(raw)


def poller(answer):
    cfg = SimpleNamespace(imap_user="bcc@workers.vc", allowlist=["peter@whatscookin.us"],
                          trusted_domains=[], trusted_authserv=["google.com"])
    p = Poller(cfg, Repo(), Odoo(), authenticate=lambda *a: (True, "ok"))
    p.load_projects = lambda: [ALONOVO, OTHER]
    p.prompts = []
    p.llm = lambda prompt: (p.prompts.append(prompt), answer)[1]
    p.stories, p.slack = [], []

    def file_story(proj, sender, subject, body, llm=None):
        from src.mail_poller.task_request import clean_subject, note_line, parse_thread, render
        note, msgs = parse_thread(body)
        p.stories.append((proj.slug, clean_subject(subject), render([note_line(sender, note)], msgs)))
        return 42, clean_subject(subject), False
    p.file_story = file_story
    p.tell_slack = lambda ch, who, t, link, upd=False: (p.slack.append((ch, who, t, link)), True)[1]
    return p


def test_note_asking_for_task_makes_story_and_slack_line():
    p = poller('{"task": true, "project": "alonovo"}')
    assert p.process(mail("put this on a task in alonovo board")) == "filed"
    assert p.stories[0][:2] == ("alonovo", "Data feed")
    assert p.stories[0][2].startswith("Forwarded by peter@whatscookin.us: put this on a task in alonovo board\n\n### Alice Client <alice@client.org> · Mon")
    assert "Can you send the feed spec?" in p.stories[0][2]
    assert p.slack == [("#alonovo", "peter@whatscookin.us", "Data feed",
                        "https://marten.linkedtrust.us/p/alonovo/board?story=42")]


def test_note_without_task_request_makes_nothing():
    p = poller('{"task": false, "project": null}')
    assert p.process(mail("fyi")) == "filed"
    assert p.stories == [] and p.slack == []


def test_task_with_no_project_dead_letters():
    p = poller('{"task": true, "project": null}')
    p.process(mail("make this a task"))
    assert p.stories == []
    assert p.repo.dead[0]["reason"] == "task_no_project"


def test_not_a_forward_never_asks_the_llm():
    assert sender_note("just a note, no forward") == ""


def test_unknown_project_from_llm_is_dropped():
    assert interpret("x", "s", [ALONOVO], llm=lambda _: '{"task": true, "project": "nope"}') \
        == {"task": True, "project": None}


GMAIL_THREAD = """put on alonovo board

---------- Forwarded message ---------
From: Alice Client <alice@client.org>
Date: Tue, Dec 2, 2026 at 9:00 AM
Subject: Re: Data feed
To: Peter <peter@whatscookin.us>

Yes, monthly is fine. Please send the spec by Friday.

On Mon, Dec 1, 2026 at 3:00 PM Peter <
peter@whatscookin.us> wrote:

> Would a monthly feed work?
>
> On Sun, Nov 30, 2026 Alice Client <alice@client.org> wrote:
>> Can you send the feed spec?
"""


def test_thread_splits_into_messages_newest_first():
    from src.mail_poller.task_request import parse_thread
    note, msgs = parse_thread(GMAIL_THREAD)
    assert note == "put on alonovo board"
    assert msgs[0] == ("Alice Client <alice@client.org> · Tue, Dec 2, 2026 at 9:00 AM",
                       "Yes, monthly is fine. Please send the spec by Friday.")
    assert msgs[1][0] == "Mon, Dec 1, 2026 at 3:00 PM Peter < peter@whatscookin.us>"
    assert msgs[1][1] == "Would a monthly feed work?"
    assert msgs[2][1] == "Can you send the feed spec?"
    assert len(msgs) == 3


def test_inline_reply_quoted_message_is_the_task():
    from src.mail_poller.task_request import parse_thread
    body = ("put on alonovo board\n\nOn Tue, Dec 2, 2026 Alice <alice@client.org> wrote:\n"
            "> Please send the spec.\n>\n> On Mon Peter wrote:\n>> Monthly?\n")
    note, msgs = parse_thread(body)
    assert note == "put on alonovo board"
    assert [t for _, t in msgs] == ["Please send the spec.", "Monthly?"]


def test_outlook_original_message_splits():
    from src.mail_poller.task_request import parse_thread
    body = ("put on alonovo board\n\n---------- Forwarded message ---------\nFrom: A <a@c.org>\n"
            "Date: Tue\nSubject: x\n\nLatest text.\n\nFrom: Peter <p@w.us>\nSent: Monday\nTo: A\n\nOlder.\n")
    _, msgs = parse_thread(body)
    assert msgs == [("A <a@c.org> · Tue", "Latest text."), ("Peter <p@w.us> · Monday", "Older.")]


REPLY = """add this too

---------- Forwarded message ---------
From: Peter <peter@whatscookin.us>
Date: Wed, Dec 3, 2026 at 8:00 AM
Subject: Re: Data feed
To: Alice Client <alice@client.org>

Spec attached.

On Tue, Dec 2, 2026 at 9:00 AM Alice Client <alice@client.org> wrote:

> Yes, monthly is fine. Please send
> the spec by Friday.
>
> On Mon, Dec 1, 2026 at 3:00 PM Peter <peter@whatscookin.us> wrote:
>> Would a monthly feed work?
>>
>> On Sun, Nov 30, 2026 Alice Client <alice@client.org> wrote:
>>> Can you send the feed spec?
"""


def test_second_forward_goes_on_top_and_thread_appears_once():
    from src.mail_poller.task_request import (merge, note_line, parse_description,
                                              parse_thread, render)
    n1, m1 = parse_thread(GMAIL_THREAD)
    first = render([note_line("zakia@x.org", n1)], m1)
    notes, msgs = parse_description(first)
    assert msgs == m1
    n2, m2 = parse_thread(REPLY)
    notes, msgs = merge(notes, msgs, note_line("zakia@x.org", n2), m2)
    out = render(notes, msgs)
    assert out.startswith("Forwarded by zakia@x.org: add this too\nForwarded by zakia@x.org: put on alonovo board")
    assert [t for _, t in msgs][0] == "Spec attached."
    assert len(msgs) == 4
    for t in ("Spec attached.", "monthly is fine", "Would a monthly feed work?", "Can you send the feed spec?"):
        assert out.count(t) == 1
    assert out.index("Spec attached.") < out.index("monthly is fine") < out.index("Can you send")


def test_find_story_by_title_number_or_llm():
    from src.mail_poller.task_request import find_story
    stories = [{"id": 1, "ref": 38, "subject": "grades draft"}, {"id": 2, "ref": 40, "subject": "Feed"}]
    assert find_story(stories, "Grades Draft", "", llm=lambda _: 1 / 0)["ref"] == 38
    assert find_story(stories, "x", "add to story 40", llm=lambda _: 1 / 0)["ref"] == 40
    assert find_story(stories, "x", "with the feed one", llm=lambda _: '{"story": 40}')["ref"] == 40
    assert find_story(stories, "x", "new", llm=lambda _: '{"story": 99}') is None
    assert find_story(stories, "x", "new", llm=lambda _: '{"story": null}') is None

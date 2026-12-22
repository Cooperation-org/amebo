import pytest

from src.services import reply_guard as rg
from src.services.reply_guard import problem


def test_short_result_passes():
    assert problem("ClearDD removed from the partner list.\nhttps://elm.linkedtrust.us/partners?partner=642") is None


def test_too_long_fails():
    assert "characters" in problem("x" * 401)


def test_self_narration_fails():
    msg = "I removed the pitch. I added a correction. Done.\nhttps://example.org"
    assert "narrates" in problem(msg)


def test_apology_fails():
    assert "apologizes" in problem("My mistake: the doc says so.")


def test_what_i_did_fails():
    assert "process" in problem("*What I did:* read the board")


def test_link_counts_as_its_label():
    assert problem("Doc: <https://example.org/" + "a" * 500 + "|Brainstorm>") is None


NAMES = {"U1": "Ana Diaz", "U2": "Ben Okoro"}


@pytest.mark.parametrize("text", [
    "<@U2> Ana already sent it, so please don't send it again.",
    "Not sent. Treat it as unpaid until Ana says it's sent.",
    "You should move it to the other line.",
    "The page is blank. Do not copy it.",
])
def test_orders_are_caught(text):
    assert "what to do" in rg.overstep(text, "U1", "tell Ben", NAMES)


@pytest.mark.parametrize("text", [
    "The board shows 6 stories. Does \"i send\" mean sent, or will send?",
    'Ana wrote "please don\'t send it again" on Dec 4.',
    "I don't know whether it was sent.",
    "<@U1> no pending page exists in Project Money.",
])
def test_facts_and_questions_pass(text):
    assert rg.overstep(text, "U1", "is it done?", NAMES) is None


def test_tags_only_the_writer_unless_the_writer_named_someone():
    assert "tags" in rg.overstep("<@U2> it is paid.", "U1", "i send the amounts", NAMES)
    assert rg.overstep("<@U2> Ana asks: is it paid?", "U1", "ask Ben if it is paid", NAMES) is None
    assert rg.overstep("<@U2> Ana asks: is it paid?", "U1", "ask <@U2>", {}) is None
    assert "channel" in rg.overstep("<!channel> paid", "U1", "", NAMES)


def test_authority_is_the_owners_words_first():
    assert rg.authority_text().splitlines()[0].startswith('# "you are NOT NOT NOT authoritative')
    assert "YOU DO NOT DIRECT HUMANS" in rg.authority_text().splitlines()[0]


def test_silence_needs_no_check():
    assert rg.says_nothing("(silence)") and rg.says_nothing(":eyes:") and not rg.says_nothing("ok")


class _Client:
    """An LLM client that gives these texts in order."""
    def __init__(self, *texts):
        self.texts, self.messages = list(texts), self

    def create(self, **kw):
        from types import SimpleNamespace as N
        return N(content=[N(type="text", text=self.texts.pop(0))])


def _backend(monkeypatch, *texts):
    from src.services import llm_client
    monkeypatch.setattr(llm_client, "get_llm_client", lambda: _Client(*texts))
    from src.services.slack_commands import _guard_answer
    return _guard_answer


NO, YES = '{"pass": false, "why": "nothing shows it"}', '{"pass": true, "why": ""}'


def test_backend_posts_the_rewrite_that_passes(monkeypatch):
    assert _backend(monkeypatch, NO, "Not known.", YES)("It was sent.", sender="U1") == "Not known."


def test_backend_never_posts_what_fails_every_time(monkeypatch):
    assert _backend(monkeypatch, NO, "b", NO, "c", NO)("a", sender="U1") == rg.UNCONFIRMED

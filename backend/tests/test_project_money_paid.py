"""Money is marked paid only on a person's own plain past tense."""
import pytest

from src.tools import project_money_tools as pm


@pytest.mark.parametrize("text", [
    "ok i have sent directly $175 to Ana; $125 to Ben",
    "paid both today",
    "I transferred the $400",
])
def test_plain_past_tense(text):
    assert pm.says_paid(text)


@pytest.mark.parametrize("text", [
    "i send Ana's amounts but from the other account",
    "I will send it", "it will be sent tomorrow", "not sent yet", "I haven't paid Ana",
    "has it been sent?", "the meetings should be paid", "tell me when it's sent", "",
])
def test_anything_else_is_not_paid(text):
    assert not pm.says_paid(text)


def test_mark_paid_stops_before_project_money(monkeypatch):
    monkeypatch.setattr(pm, "_config", lambda c: {})
    monkeypatch.setattr(pm, "_speaker", lambda c: {"email": "a@example.org", "link": "l"})
    monkeypatch.setattr(pm, "_own_words", lambda c: "i send the amounts")
    monkeypatch.setattr(pm, "_call", lambda *a, **k: pytest.fail("must not be called"))
    assert pm.project_money_mark_paid_impl({"ids": [1]}, {}).startswith("Error")

from src.personal.repl import _answer_only, _render


def test_bold_markers_removed():
    assert _render("**Trust.** sells *recognition*; x") == "Trust. sells recognition; x"


def test_non_bold_asterisks_kept():
    for t in ("2 * 3 * 4", "a*b*c", "* list item"):
        assert _render(t) == t


def test_quiet_drops_commands_and_their_tags():
    assert _answer_only("It is 2026 [S1].\n\n[S1] shell date +%Y") == "It is 2026."
    assert _answer_only("Two [S1][S2].\n\n[S1] shell a\nb · [S2] abra_search x") == "Two."


def test_quiet_keeps_links():
    t = "Deep tech [S1]. Five users [S2].\n\n[S1] https://linkedtrust.us · [S2] shell wc -l users"
    assert _answer_only(t) == "Deep tech [S1]. Five users.\n\n[S1] https://linkedtrust.us"


def test_quiet_leaves_an_answer_without_sources():
    assert _answer_only("One.\n\nTwo.") == "One.\n\nTwo."

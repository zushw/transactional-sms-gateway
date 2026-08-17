import pytest

from sms.domain.model.inbound import Keyword, match_keyword


@pytest.mark.parametrize(
    "body", ["STOP", "stop", " Stop ", "STOPALL", "unsubscribe", "Cancel", "END", "quit"]
)
def test_stop_family_matches_case_insensitive_with_trim(body: str) -> None:
    assert match_keyword(body) is Keyword.STOP


@pytest.mark.parametrize("body", ["HELP", "help", " Info "])
def test_help_family(body: str) -> None:
    assert match_keyword(body) is Keyword.HELP


@pytest.mark.parametrize("body", ["START", "start", "UNSTOP", " yes "])
def test_start_family(body: str) -> None:
    assert match_keyword(body) is Keyword.START


@pytest.mark.parametrize(
    "body",
    [
        "please stop",  # keyword must be the whole message
        "STOP NOW",
        "STOP.",  # punctuation breaks the exact match, per standard carrier handling
        "sto p",
        "",
        "   ",
        "olá",
    ],
)
def test_non_keywords_do_not_match(body: str) -> None:
    assert match_keyword(body) is None


def test_portuguese_opt_out_words_match() -> None:
    """Opt-out words fail closed, so carrying the Portuguese ones globally is safe."""
    for body in ("SAIR", "parar", "Cancelar", "DESCADASTRAR"):
        assert match_keyword(body) is Keyword.STOP


def test_sim_is_not_an_opt_in_keyword() -> None:
    """Opt-in words fail *open*: a US recipient asking about their SIM card must not have
    consent silently restored. Keyword sets are global, not per country."""
    assert match_keyword("SIM") is None
    assert match_keyword("INICIAR") is Keyword.START

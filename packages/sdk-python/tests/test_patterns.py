"""Tests for the patterns that Veto offers for output rules."""

import re
import time

import pytest

from veto import OUTPUT_PATTERNS
from veto.rules.condition_evaluator import create_safe_regex


@pytest.mark.parametrize("name", OUTPUT_PATTERNS)
def test_veto_accepts_every_pattern(name: str) -> None:
    assert create_safe_regex(OUTPUT_PATTERNS[name], flags=re.IGNORECASE)


@pytest.mark.parametrize(
    "card",
    ["4111111111111111", "4111 1111 1111 1111", "4111-1111-1111-1111", "3782 822463 10005", "4222222222222"],
)
def test_credit_card_finds(card: str) -> None:
    assert re.findall(OUTPUT_PATTERNS["credit_card"], f"paid with {card}, thanks") == [card]


@pytest.mark.parametrize("text", ["123456789012", "12345678901234567", "2026-12-23 10:15:00"])
def test_credit_card_leaves_alone(text: str) -> None:
    assert not re.search(OUTPUT_PATTERNS["credit_card"], text)


def test_email_finds_addresses_and_is_quick_with_long_text_full_of_dashes() -> None:
    email = create_safe_regex(OUTPUT_PATTERNS["email"], flags=re.IGNORECASE)
    assert email

    assert email.sub("#", "Ann <ann.lee+x@mail.example.co.uk>, bo@example.com.") == "Ann <#>, #."
    start = time.perf_counter()
    email.sub("#", "a-" * 50_000)
    assert time.perf_counter() - start < 2

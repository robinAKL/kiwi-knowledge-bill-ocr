# -*- coding: utf-8 -*-
"""Contract tests for the classification guide reviewers follow (T-06).

The rules used to live in the cloud agent's prompt. The review page links to
`docs/classification-guide.md` instead, and these checks keep the rules that
each fixed a real mis-assessment from being edited out of it.
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GUIDE = ROOT / "docs" / "classification-guide.md"


def _guide_text() -> str:
    # The guide is hard-wrapped, so a phrase can straddle a newline.
    return " ".join(GUIDE.read_text(encoding="utf-8").split())


def test_side_business_receipts_are_not_salary_or_living():
    text = _guide_text()
    assert "salary_wages" in text
    assert "side-business gross receipts" in text
    assert "business_receipts" in text
    assert "Never `unclear`" in text.replace("**", "")
    assert "not net profit" in text
    assert "`other_income`" in text and "Never" in text
    assert "Part 1.4" in text
    assert "join-miss" in text
    assert "wholesale stock / COGS" in text.replace("`", "")
    assert "foreign currency conversion line item" in text
    assert "transaction_id" in text
    # Mapping must not send bun/egg inflows into INCOME.
    assert "Classify: `business_receipts`" in text


def test_conversion_lines_are_classified_by_their_merchant():
    """The extractor appends the merchant from the fee row, so a conversion
    line is a purchase from that merchant, not an unclear exchange rate."""
    text = _guide_text()
    assert "line IS a purchase" in text
    assert "merchant not printed" in text
    assert "OPENAI" in text.upper()


def test_cash_is_counted_as_living_and_processors_are_trade():
    """Two rules whose absence pushed the assessment the applicant's way.

    Unexplained cash left as `unclear` drops out of every total, so the file
    reads cheaper to run than it is. GoCardless drifted between business and
    unclear across runs; naming it stops the drift.
    """
    text = _guide_text()
    assert "cash withdrawal - purpose not printed, counted as living expense" in text
    assert "GoCardless" in text
    # The honest-unclear escape hatch must survive both rules.
    assert "unclear" in text


if __name__ == "__main__":
    test_side_business_receipts_are_not_salary_or_living()
    test_conversion_lines_are_classified_by_their_merchant()
    test_cash_is_counted_as_living_and_processors_are_trade()
    print("ok")

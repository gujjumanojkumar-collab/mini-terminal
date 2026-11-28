"""Builds a made-up SEBI-format results PDF and checks the extractor."""
import io

import pytest

from terminal.parsing.filing_parser import analyse_pdf, extract_highlights, pdf_text

ROWS = [
    ("Statement of Unaudited Standalone Financial Results for the quarter ended 30-Sep-2026", None),
    ("(Rs. in Lakhs)", None),
    ("Particulars  Q2FY27  Q1FY27  Q2FY26", None),
    ("1 Revenue from operations", ("1,20,000.00", "1,10,000.00", "1,00,000.00")),
    ("2 Other income", ("2,000.00", "1,500.00", "1,000.00")),
    ("3 Total income", ("1,22,000.00", "1,11,500.00", "1,01,000.00")),
    ("d) Finance costs", ("1,000.00", "1,000.00", "1,200.00")),
    ("e) Depreciation and amortisation expense", ("4,000.00", "3,900.00", "3,500.00")),
    ("Total expenses (IV)", ("1,00,000.00", "93,000.00", "86,000.00")),
    ("Profit before tax", ("22,000.00", "18,500.00", "15,000.00")),
    ("Net Profit for the period", ("16,500.00", "13,800.00", "11,000.00")),
    ("Total comprehensive income for the period", ("16,400.00", "13,700.00", "10,900.00")),
    ("Earnings per share (of Rs 10/- each) Basic", ("16.50", "13.80", "11.00")),
    ("Note: The Board has approved an interim dividend. There is an exceptional item of Rs 50 lakhs.", None),
]


def make_pdf() -> bytes:
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas

    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    y = 800
    for label, nums in ROWS:
        c.drawString(30, y, label)
        if nums:
            for i, n in enumerate(nums):
                c.drawRightString(400 + i * 80, y, n)
        y -= 22
    c.save()
    return buf.getvalue()


@pytest.fixture(scope="module")
def pdf():
    return make_pdf()


def test_extracts_current_quarter_in_crore(pdf):
    h = extract_highlights(pdf_text(pdf))
    assert h.unit == "lakh"
    assert h.consolidated is False
    m = h.metrics_cr
    assert m["revenue"] == pytest.approx(1200.0)
    assert m["pat"] == pytest.approx(165.0)  # not the comprehensive-income line
    assert m["total_exp"] == pytest.approx(1000.0)
    # EBITDA = 1200 - (1000 - 40 - 10) = 250 ; OPM = 20.83%
    assert m["ebitda"] == pytest.approx(250.0)
    assert h.opm_pct == pytest.approx(20.83, abs=0.01)
    assert h.eps == pytest.approx(16.5)  # not the "Rs 10 face value"


def test_growth_and_flags(pdf):
    h = extract_highlights(pdf_text(pdf))
    assert h.revenue_yoy_pct == pytest.approx(20.0)
    assert h.revenue_qoq_pct == pytest.approx(9.09, abs=0.01)
    assert h.pat_yoy_pct == pytest.approx(50.0)
    assert [f["flag"] for f in h.red_flags] == ["Exceptional items in P&L"]
    assert h.confidence == 1.0


def test_analyse_pdf_row(pdf):
    row = analyse_pdf(pdf)
    assert row["revenue_cr"] == pytest.approx(1200.0)
    assert row["parse_method"] == "regex"
    assert len(row["pdf_sha256"]) == 64
    assert "Rev ₹1,200 cr (+20.0% YoY)" in row["summary"]

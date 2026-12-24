"""Unit tests for the VIX term-structure reshape used by the Excel terminal."""

from __future__ import annotations

import importlib.util
from datetime import date
from pathlib import Path

import polars as pl

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "build_vix_terminal.py"


def _load_builder():
    spec = importlib.util.spec_from_file_location("build_vix_terminal", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_monthly_settlement_dates_match_cboe_calendar():
    builder = _load_builder()
    assert builder.monthly_vix_settlement_date(2024, 1) == date(2024, 1, 17)
    assert builder.monthly_vix_settlement_date(2026, 5) == date(2026, 5, 19)
    assert builder.monthly_vix_settlement_date(2026, 12) == date(2026, 12, 16)
    assert builder.monthly_vix_settlement_date(2027, 1) == date(2027, 1, 20)


def test_build_term_structure_pivots_monthly_tenors_and_joins_spot():
    builder = _load_builder()
    futures = pl.DataFrame(
        {
            "Trade Date": [
                date(2024, 1, 2),
                date(2024, 1, 2),
                date(2024, 1, 2),
                date(2024, 1, 3),
                date(2024, 1, 3),
                date(2024, 1, 3),
                date(2024, 1, 3),
            ],
            "Expiry": [
                date(2024, 1, 17),
                date(2024, 2, 14),
                date(2024, 1, 10),
                date(2024, 1, 17),
                date(2024, 2, 14),
                date(2024, 3, 20),
                date(2024, 4, 17),
            ],
            "Settle": [14.0, 15.0, 99.0, 16.0, 16.5, 17.2, 18.0],
            "Close": [14.0, 15.0, 99.0, 16.0, 16.5, 17.2, 18.0],
            "Open Interest": [100, 80, 5, 110, 90, 50, 40],
        }
    )
    cash = pl.DataFrame(
        {
            "Trade Date": [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 3)],
            "Symbol": ["VIX", "VIX", "VVIX"],
            "Close": [13.2, 14.1, 80.0],
        }
    )

    term = builder.build_term_structure(futures, cash)

    assert term.columns == builder.TERM_COLUMNS
    assert term.height == 2
    latest = term.row(0, named=True)
    assert latest["Trade Date"] == date(2024, 1, 3)
    assert latest["Spot_VIX"] == 14.1
    assert latest["VX1"] == 16.0
    assert latest["VX2"] == 16.5
    assert latest["VX4"] == 18.0
    prior = term.row(1, named=True)
    assert prior["VX1"] == 14.0
    assert prior["VX2"] == 15.0
    # Weekly settle must not leak into the monthly VX1 slot.
    assert prior["VX1"] != 99.0

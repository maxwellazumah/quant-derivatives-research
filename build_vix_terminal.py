"""Download Cboe VIX futures and cash histories and build a Quant Excel terminal.

Uses vix_utils for the Cboe feeds, Polars for the term-structure reshape, and
XlsxWriter for a three-tab workbook with native Excel signal formulas.
"""

from __future__ import annotations

import calendar as cal
import datetime as dt
from functools import lru_cache
from pathlib import Path

import pandas as pd
import pandas_market_calendars as mcal
import polars as pl
import vix_utils
import xlsxwriter

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
DATA_DIR.mkdir(exist_ok=True)
PARQUET_PATH = DATA_DIR / "vix_futures.parquet"
EXCEL_PATH = ROOT / "VIX_Quant_Terminal.xlsx"

VX_SLOTS = [f"VX{i}" for i in range(1, 10)]
TERM_COLUMNS = ["Trade Date", "Spot_VIX", *VX_SLOTS]


def _pandas_to_polars(df: pd.DataFrame) -> pl.DataFrame:
    """Convert a pandas frame to Polars, dropping a leftover RangeIndex column."""
    converted = pl.from_pandas(df.reset_index(drop=True))
    if "index" in converted.columns and converted["index"].dtype.is_integer():
        converted = converted.drop("index")
    return converted


def _require_columns(df: pl.DataFrame, required: list[str], label: str) -> None:
    missing = [name for name in required if name not in df.columns]
    if missing:
        raise KeyError(f"{label} is missing columns {missing}; got {df.columns}")


def _third_friday(year: int, month: int) -> dt.date:
    weeks = cal.Calendar(firstweekday=cal.SUNDAY).monthdatescalendar(year, month)
    fridays = [day for week in weeks for day in week if day.month == month and day.weekday() == 4]
    return fridays[2]


@lru_cache(maxsize=1)
def _cboe_index_holidays() -> frozenset[dt.date]:
    holidays = mcal.get_calendar("CBOE_Index_Options").holidays().holidays
    return frozenset(pd.to_datetime(holidays).date)


def monthly_vix_settlement_date(year: int, month: int) -> dt.date:
    """Cboe standard monthly VX final settlement date for a contract month."""
    holidays = _cboe_index_holidays()
    follow_year, follow_month = (year + 1, 1) if month == 12 else (year, month + 1)
    spx_expiry = _third_friday(follow_year, follow_month)
    while spx_expiry in holidays or spx_expiry.weekday() >= 5:
        spx_expiry -= dt.timedelta(days=1)
    settlement = spx_expiry - dt.timedelta(days=30)
    while settlement in holidays or settlement.weekday() >= 5:
        settlement -= dt.timedelta(days=1)
    return settlement


def _prior_business_day(day: dt.date) -> dt.date:
    holidays = _cboe_index_holidays()
    prior = day - dt.timedelta(days=1)
    while prior in holidays or prior.weekday() >= 5:
        prior -= dt.timedelta(days=1)
    return prior


@lru_cache(maxsize=1)
def monthly_expiry_labels() -> frozenset[dt.date]:
    """Settlement dates plus prior business days used by some Cboe archive files."""
    labels: set[dt.date] = set()
    for year in range(2004, dt.date.today().year + 3):
        for month in range(1, 13):
            settlement = monthly_vix_settlement_date(year, month)
            labels.add(settlement)
            labels.add(_prior_business_day(settlement))
    return frozenset(labels)


def fetch_and_save_data() -> tuple[pl.DataFrame, pl.DataFrame]:
    print("Downloading Cboe VIX futures and cash index histories...")
    # vix_utils caches previously downloaded Cboe files locally
    futures_pd = vix_utils.load_vix_term_structure()
    cash_pd = vix_utils.get_vix_index_histories()

    futures_pl = _pandas_to_polars(futures_pd)
    cash_pl = _pandas_to_polars(cash_pd)

    futures_pl.write_parquet(PARQUET_PATH)
    print(f"Saved raw futures to {PARQUET_PATH} ({futures_pl.height:,} rows)")
    return futures_pl, cash_pl


def build_term_structure(futures_pl: pl.DataFrame, cash_pl: pl.DataFrame) -> pl.DataFrame:
    """Pivot monthly VX tenors 1-9 into VX1-VX9 and join cash Spot VIX.

    vix_utils currently mislabels many standard monthlies as Weekly because its
    expiry calendar is one session off Cboe's settlement dates. Monthly slots
    are therefore rebuilt from Cboe settlement dates and ranked by expiry.
    """
    _require_columns(
        futures_pl,
        ["Trade Date", "Expiry", "Settle"],
        "futures history",
    )
    _require_columns(cash_pl, ["Trade Date", "Symbol", "Close"], "cash index history")

    price_expr = (
        pl.when(pl.col("Settle") > 0)
        .then(pl.col("Settle"))
        .otherwise(pl.col("Close") if "Close" in futures_pl.columns else pl.col("Settle"))
        .alias("Price")
    )
    monthly_dates = list(monthly_expiry_labels())
    monthly = (
        futures_pl.with_columns(
            pl.col("Trade Date").cast(pl.Date),
            pl.col("Expiry").cast(pl.Date),
            price_expr,
        )
        .filter(pl.col("Expiry").is_in(monthly_dates) & (pl.col("Price") > 0))
        .sort(
            ["Trade Date", "Expiry", "Open Interest"]
            if "Open Interest" in futures_pl.columns
            else ["Trade Date", "Expiry"]
        )
    )

    # Archive and current Cboe files can list the same monthly on adjacent dates.
    monthly = monthly.unique(subset=["Trade Date", "Expiry"], keep="last")
    monthly = (
        monthly.sort(["Trade Date", "Expiry"])
        .with_columns(pl.col("Expiry").shift(1).over("Trade Date").alias("Prev_Expiry"))
        .filter(
            pl.col("Prev_Expiry").is_null()
            | ((pl.col("Expiry") - pl.col("Prev_Expiry")).dt.total_days() > 3)
        )
        .drop("Prev_Expiry")
        .with_columns(
            pl.col("Expiry").rank("ordinal").over("Trade Date").alias("Tenor_Monthly")
        )
        .filter(pl.col("Tenor_Monthly").is_between(1, 9))
        .with_columns(
            (pl.lit("VX") + pl.col("Tenor_Monthly").cast(pl.Int32).cast(pl.Utf8)).alias(
                "Contract_Slot"
            )
        )
    )

    wide_vx = (
        monthly.pivot(
            index="Trade Date",
            on="Contract_Slot",
            values="Price",
            aggregate_function="first",
        )
        .sort("Trade Date")
    )

    for slot in VX_SLOTS:
        if slot not in wide_vx.columns:
            wide_vx = wide_vx.with_columns(pl.lit(None).cast(pl.Float64).alias(slot))

    vix_spot = (
        cash_pl.filter(pl.col("Symbol") == "VIX")
        .select(
            [
                pl.col("Trade Date").cast(pl.Date),
                pl.col("Close").alias("Spot_VIX"),
            ]
        )
        .unique(subset=["Trade Date"], keep="last")
    )

    return (
        wide_vx.join(vix_spot, on="Trade Date", how="left")
        .select(TERM_COLUMNS)
        .sort("Trade Date", descending=True)
    )


def export_quant_workbook(term_df: pl.DataFrame, raw_df: pl.DataFrame) -> None:
    print(f"Building {EXCEL_PATH}...")
    with xlsxwriter.Workbook(EXCEL_PATH) as wb:
        hdr_fmt = wb.add_format(
            {"bold": True, "bg_color": "#1F2937", "font_color": "#FFFFFF", "border": 1}
        )
        pct_fmt = wb.add_format({"num_format": "0.00%"})
        num_fmt = wb.add_format({"num_format": "0.00"})
        date_fmt = wb.add_format({"num_format": "yyyy-mm-dd"})

        term_df.write_excel(
            workbook=wb,
            worksheet="Term_Structure",
            table_style="Table Style Medium 2",
            table_name="TermStructure",
            float_precision=2,
            autofit=True,
            freeze_panes=(1, 1),
            column_formats={
                "Trade Date": "yyyy-mm-dd",
                "Spot_VIX": "0.00",
                **{slot: "0.00" for slot in VX_SLOTS},
            },
        )

        ws = wb.add_worksheet("Quant_Signals")
        headers = [
            "Trade Date",
            "Spot VIX",
            "VX1",
            "VX2",
            "M1-M2 Contango %",
            "M4-M7 Contango %",
            "Spot vs VX1 %",
            "Regime",
        ]
        for col, header in enumerate(headers):
            ws.write(0, col, header, hdr_fmt)

        n_rows = term_df.height
        for r in range(1, n_rows + 1):
            excel_row = r + 1
            # Term_Structure layout: A Date, B Spot, C VX1, D VX2, F VX4, I VX7
            ws.write_formula(r, 0, f"=Term_Structure!A{excel_row}", date_fmt)
            ws.write_formula(r, 1, f"=Term_Structure!B{excel_row}", num_fmt)
            ws.write_formula(r, 2, f"=Term_Structure!C{excel_row}", num_fmt)
            ws.write_formula(r, 3, f"=Term_Structure!D{excel_row}", num_fmt)
            ws.write_formula(
                r,
                4,
                f'=IFERROR((Term_Structure!D{excel_row}/Term_Structure!C{excel_row})-1,"")',
                pct_fmt,
            )
            ws.write_formula(
                r,
                5,
                f'=IFERROR((Term_Structure!I{excel_row}/Term_Structure!F{excel_row})-1,"")',
                pct_fmt,
            )
            ws.write_formula(
                r,
                6,
                f'=IFERROR((Term_Structure!C{excel_row}/Term_Structure!B{excel_row})-1,"")',
                pct_fmt,
            )
            ws.write_formula(
                r,
                7,
                f'=IF(E{excel_row}="","",IF(E{excel_row}>0,"CONTANGO","BACKWARDATION"))',
            )

        if n_rows:
            ws.conditional_format(
                1,
                4,
                n_rows,
                4,
                {
                    "type": "3_color_scale",
                    "min_color": "#F8696B",
                    "mid_color": "#FFFFFF",
                    "max_color": "#63BE7B",
                },
            )
            ws.conditional_format(
                1,
                5,
                n_rows,
                5,
                {
                    "type": "3_color_scale",
                    "min_color": "#F8696B",
                    "mid_color": "#FFFFFF",
                    "max_color": "#63BE7B",
                },
            )
            ws.conditional_format(
                1,
                7,
                n_rows,
                7,
                {
                    "type": "text",
                    "criteria": "containing",
                    "value": "CONTANGO",
                    "format": wb.add_format({"bg_color": "#D1FAE5", "font_color": "#065F46"}),
                },
            )
            ws.conditional_format(
                1,
                7,
                n_rows,
                7,
                {
                    "type": "text",
                    "criteria": "containing",
                    "value": "BACKWARDATION",
                    "format": wb.add_format({"bg_color": "#FEE2E2", "font_color": "#991B1B"}),
                },
            )

        ws.freeze_panes(1, 1)
        ws.set_column(0, 7, 18)
        ws.autofilter(0, 0, max(n_rows, 1), 7)

        raw_sorted = raw_df
        if "Trade Date" in raw_df.columns:
            raw_sorted = raw_df.sort("Trade Date", descending=True)
        raw_sorted.head(10_000).write_excel(
            workbook=wb,
            worksheet="Raw_Futures",
            table_style="Table Style Light 1",
            table_name="RawFutures",
            autofit=True,
            freeze_panes=(1, 0),
        )

    print(f"Wrote {EXCEL_PATH}")
    print("Done.")


def print_term_structure_tail(term_df: pl.DataFrame, n: int = 5) -> None:
    """Print the last n Term_Structure rows with every column visible."""
    print(f"Last {n} rows of Term_Structure:")
    with pl.Config(
        tbl_cols=-1,
        tbl_rows=n,
        tbl_width_chars=200,
        fmt_str_lengths=20,
        float_precision=2,
    ):
        print(term_df.tail(n))
        print(f"Latest {n} rows of Term_Structure:")
        print(term_df.head(n))


def main() -> None:
    raw_futures, cash_vix = fetch_and_save_data()
    term_structure = build_term_structure(raw_futures, cash_vix)
    print_term_structure_tail(term_structure, n=5)
    export_quant_workbook(term_structure, raw_futures)


if __name__ == "__main__":
    main()

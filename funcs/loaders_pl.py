import asyncio
import datetime
import json
import logging
import os
import re
import tempfile
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from functools import lru_cache
from json import JSONDecodeError
from typing import TypedDict

import polars as pl
import yfinance as yf
from bs4 import BeautifulSoup
from curl_cffi import requests
from scipy.interpolate import pchip_interpolate

logger = logging.getLogger(__name__)

CSV_REFRESH_COOLDOWN_SECONDS = 3600.0
MARKET_DATA_CACHE_TTL_SECONDS = 6 * 3600.0

_REFRESH_ERRORS = (
    requests.errors.RequestsError,
    JSONDecodeError,
    KeyError,
    ValueError,
    OSError,
    pl.exceptions.PolarsError,
)


class _CsvRefreshState(StrEnum):
    IDLE = "idle"
    REFRESHING = "refreshing"


@dataclass
class _CsvCacheEntry:
    state: _CsvRefreshState = _CsvRefreshState.IDLE
    last_attempt: float | None = None


_csv_cache_lock = threading.Lock()
_csv_cache_entries: dict[str, _CsvCacheEntry] = {}


def _write_csv_atomic(df: pl.DataFrame, path: str) -> None:
    directory = os.path.dirname(path) or "."
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp_", suffix=".csv", dir=directory)
    os.close(fd)
    try:
        df.write_csv(tmp_path)
        os.replace(tmp_path, path)
    except Exception:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise


def _try_begin_csv_refresh(
    path: str,
    df: pl.DataFrame,
    is_stale: Callable[[pl.DataFrame], bool],
    required_env_vars: tuple[str, ...],
    cooldown_seconds: float,
) -> bool:
    if any(var not in os.environ for var in required_env_vars):
        return False
    if not is_stale(df):
        return False
    now = time.monotonic()
    with _csv_cache_lock:
        entry = _csv_cache_entries.setdefault(path, _CsvCacheEntry())
        if entry.state is _CsvRefreshState.REFRESHING:
            return False
        if (
            entry.last_attempt is not None
            and (now - entry.last_attempt) < cooldown_seconds
        ):
            return False
        entry.state = _CsvRefreshState.REFRESHING
        entry.last_attempt = now
        return True


def _finish_csv_refresh(path: str) -> None:
    with _csv_cache_lock:
        entry = _csv_cache_entries.get(path)
        if entry is not None:
            entry.state = _CsvRefreshState.IDLE


def _load_or_refresh_csv(
    path: str,
    read_csv: Callable[[], pl.DataFrame],
    is_stale: Callable[[pl.DataFrame], bool],
    download: Callable[[], pl.DataFrame],
    *,
    required_env_vars: tuple[str, ...] = (),
    cooldown_seconds: float = CSV_REFRESH_COOLDOWN_SECONDS,
) -> pl.DataFrame:
    df = read_csv()
    if not _try_begin_csv_refresh(
        path, df, is_stale, required_env_vars, cooldown_seconds
    ):
        return df
    try:
        refreshed = download()
        _write_csv_atomic(refreshed, path)
        return refreshed
    except _REFRESH_ERRORS as exc:
        logger.warning("Failed to refresh %s; using cached CSV: %s", path, exc)
        return df
    finally:
        _finish_csv_refresh(path)


async def _load_or_refresh_csv_async(
    path: str,
    read_csv: Callable[[], pl.DataFrame],
    is_stale: Callable[[pl.DataFrame], bool],
    download: Callable[[], Awaitable[pl.DataFrame]],
    *,
    required_env_vars: tuple[str, ...] = (),
    cooldown_seconds: float = CSV_REFRESH_COOLDOWN_SECONDS,
) -> pl.DataFrame:
    df = read_csv()
    if not _try_begin_csv_refresh(
        path, df, is_stale, required_env_vars, cooldown_seconds
    ):
        return df
    try:
        refreshed = await download()
        _write_csv_atomic(refreshed, path)
        return refreshed
    except _REFRESH_ERRORS as exc:
        logger.warning("Failed to refresh %s; using cached CSV: %s", path, exc)
        return df
    finally:
        _finish_csv_refresh(path)


class _TTLCache[**P, R]:
    def __init__(self, func: Callable[P, R], ttl_seconds: float) -> None:
        self._func = func
        self._ttl_seconds = ttl_seconds
        self._lock = threading.Lock()
        self._store: dict[tuple[object, ...], tuple[float, R]] = {}

    def __call__(self, *args: P.args, **kwargs: P.kwargs) -> R:
        key = (*args, *sorted(kwargs.items()))
        now = time.monotonic()
        with self._lock:
            cached = self._store.get(key)
            if cached is not None and (now - cached[0]) < self._ttl_seconds:
                return cached[1]
        value = self._func(*args, **kwargs)
        with self._lock:
            self._store[key] = (time.monotonic(), value)
        return value

    def cache_clear(self) -> None:
        with self._lock:
            self._store.clear()


def _ttl_cache[**P, R](
    ttl_seconds: float,
) -> Callable[[Callable[P, R]], _TTLCache[P, R]]:
    def decorator(func: Callable[P, R]) -> _TTLCache[P, R]:
        return _TTLCache(func, ttl_seconds)

    return decorator


def fast_bday_upsample(df: pl.DataFrame) -> pl.DataFrame:
    return (
        df.sort("date")
        .upsample("date", every="1d", maintain_order=True)
        .filter(pl.col("date").dt.weekday() < 6)
        .interpolate()
    )


def fast_bday_downsample(df: pl.DataFrame) -> pl.DataFrame:
    return df.filter(pl.col("date").dt.weekday() < 6)


def pchip_daily_upsample(df: pl.DataFrame, value_col: str):
    df = df.sort("date").upsample("date", every="1d", maintain_order=True)
    return df.with_columns(
        **{
            value_col: pchip_interpolate(
                df.drop_nulls().get_column("date").to_physical(),
                df.drop_nulls().get_column(value_col),
                df.get_column("date").to_physical(),
            )
        }
    )


def add_bmonth_end(col: pl.Expr, n: int | pl.Expr = 1) -> pl.Expr:
    """
    Polars expression for pandas BMonthEnd(n).

    Parameters
    ----------
    col : pl.Expr
        The expression representing the date column.
    n : int | pl.Expr
        Number of BMonthEnd periods.
    """
    bme = (
        col.dt.add_business_days(0, roll="forward")
        .dt.month_end()
        .dt.add_business_days(0, roll="backward")
    )

    return (
        pl.when((n > 0) & (col < bme))
        .then(bme.dt.offset_by(pl.format("{}mo", n - 1)))
        .otherwise(bme.dt.offset_by(pl.format("{}mo", n)))
        .dt.month_end()
        .dt.add_business_days(0, roll="backward")
    )


def resample_bme(df: pl.DataFrame) -> pl.DataFrame:
    return (
        df.group_by(add_bmonth_end(pl.col("date"), 0).alias("bme"), maintain_order=True)
        .last()
        .select(
            pl.when(pl.int_range(pl.len()) == pl.len() - 1)
            .then(pl.col("date"))
            .otherwise(pl.col("bme"))
            .alias("date"),
            pl.col("price"),
        )
    )


def read_msci_data(filename_pattern: str):
    return pl.read_csv(
        filename_pattern,
        schema_overrides={"date": pl.Date},
        new_columns=["date", "price"],
    )


def read_ft_data(filename: str):
    df = pl.read_csv(
        f"data/FT/{filename}.csv", schema_overrides={"date": pl.Date}
    ).select(pl.col("date"), pl.col("close").alias("price"))
    if filename == "S&P 500 USD Gross":
        df = df.with_columns(
            pl.when(pl.col("date") <= pl.date(1987, 12, 31))
            .then(
                pl.col("price")
                .truediv(
                    pl.col("price").filter(pl.col("date") == pl.date(1987, 12, 31))
                )
                .mul(pl.col("price").filter(pl.col("date") == pl.date(1988, 1, 4)))
            )
            .otherwise(pl.col("price"))
            .alias("price"),
        )
    return df


def get_fred_series(series_id: str):
    res = requests.get(
        "https://api.stlouisfed.org/fred/series/observations",
        params={
            "series_id": series_id,
            "api_key": os.environ["FRED_API_KEY"],
            "file_type": "json",
        },
        impersonate="chrome",
    )
    res.raise_for_status()
    return (
        pl.read_json(res.content)["observations"]
        .explode()
        .struct.unnest()
        .select(
            pl.col("date").str.to_date(),
            pl.col("value").replace(".", None).cast(pl.Float64).alias(series_id),
        )
    )


def download_wsj_fed_funds_rate_data():
    ffr_wsj_low = get_fred_series("FFWSJLOW").rename({"FFWSJLOW": "low"})
    ffr_wsj_high = get_fred_series("FFWSJHIGH").rename({"FFWSJHIGH": "high"})
    ffr_wsj = ffr_wsj_low.join(ffr_wsj_high, on="date", how="full", coalesce=True).sort(
        "date"
    )
    ffr_wsj = ffr_wsj.with_columns(
        pl.col("low").forward_fill(),
        pl.col("high").forward_fill(),
    ).with_columns(
        pl.col("low").fill_null(pl.col("high").sub(0.125).clip(lower_bound=0)),
        pl.col("high").fill_null(pl.col("low").add(0.125)),
    )
    effr_wsj = ffr_wsj.select(
        "date",
        pl.mean_horizontal("low", "high").round(5).alias("wsj_ffr"),
    )
    return effr_wsj


def download_fed_funds_rate():
    wsj_ffr = download_wsj_fed_funds_rate_data()
    ffr = get_fred_series("DFF")
    fed_funds_rate = (
        wsj_ffr.join(ffr, on="date", how="full", coalesce=True)
        .sort("date")
        .select("date", pl.coalesce("wsj_ffr", "DFF").alias("ffr"))
    )
    return fed_funds_rate


def load_fed_funds_rate():
    fed_funds_rate = _load_or_refresh_csv(
        "data/fed_funds_rate.csv",
        read_csv=lambda: pl.read_csv(
            "data/fed_funds_rate.csv", schema_overrides={"date": pl.Date}
        ),
        is_stale=lambda df: bool(
            df.get_column("date")
            .dt.add_business_days(1, roll="forward")
            .dt.month_end()
            .dt.add_business_days(1, roll="backward")
            .dt.offset_by("1d")
            .lt(datetime.datetime.now(tz=datetime.UTC).date())
            .last()
        ),
        download=download_fed_funds_rate,
        required_env_vars=("FRED_API_KEY",),
    )

    return (
        fed_funds_rate.sort("date")
        .upsample("date", every="1d", maintain_order=True)
        .fill_null(strategy="forward")
    )


def load_fed_funds_returns():
    fed_funds_rate = load_fed_funds_rate()
    return fed_funds_rate.select(
        "date",
        price=pl.col("ffr").truediv(36000).add(1).shift().fill_null(1).cum_prod(),
    )


async def download_us_treasury_rates_async():
    durations = ["1MO", "3MO", "6MO", "1", "2", "3", "5", "7", "10", "20", "30"]
    async with requests.AsyncSession() as session:
        tasks = (
            session.get(
                "https://api.stlouisfed.org/fred/series/observations",
                params={
                    "series_id": f"DGS{duration}",
                    "api_key": os.environ["FRED_API_KEY"],
                    "file_type": "json",
                },
                impersonate="chrome",
            )
            for duration in durations
        )
        responses = await asyncio.gather(*tasks)
    for response in responses:
        response.raise_for_status()
    treasury_rates = pl.concat(
        [
            pl.DataFrame(response.json()["observations"]).select(
                pl.col("date").str.to_date(),
                pl.col("value").replace(".", None).cast(pl.Float64).alias(duration),
            )
            for duration, response in zip(durations, responses)
        ],
        how="align",
    )
    return treasury_rates


async def load_us_treasury_rates_async():
    treasury_rates = await _load_or_refresh_csv_async(
        "data/us_treasury.csv",
        read_csv=lambda: pl.read_csv(
            "data/us_treasury.csv",
            infer_schema_length=11000,
            schema_overrides={"date": pl.Date},
        ),
        is_stale=lambda df: bool(
            df.get_column("date")
            .dt.add_business_days(1, roll="forward")
            .dt.month_end()
            .dt.add_business_days(1, roll="backward")
            .dt.offset_by("1d")
            .lt(datetime.datetime.now(tz=datetime.UTC).date())
            .last()
        ),
        download=download_us_treasury_rates_async,
        required_env_vars=("FRED_API_KEY",),
    )

    treasury_rates = treasury_rates.with_columns(
        pl.col("20").fill_null(pl.col("10").add(pl.col("30")).truediv(2)),
    )

    treasury_rates = (
        treasury_rates.sort("date")
        .upsample("date", every="1d", maintain_order=True)
        .interpolate()
    )
    return treasury_rates


async def load_us_treasury_returns_async():
    treasury_rates = await load_us_treasury_rates_async()
    treasury_returns = pl.DataFrame().with_columns(treasury_rates["date"])
    duration_str_to_duration = {
        "1MO": 1,
        "3MO": 3,
        "6MO": 6,
        "1": 12,
        "2": 24,
        "3": 36,
        "5": 60,
        "7": 84,
        "10": 120,
        "20": 240,
        "30": 360,
    }
    # Formula taken from https://portfoliooptimizer.io/blog/the-mathematics-of-bonds-simulating-the-returns-of-constant-maturity-government-bond-etfs/
    for duration in treasury_rates.drop("date").columns:
        rates = treasury_rates.select(duration).with_columns(
            pl.col(duration).truediv(100)
        )
        price = rates.with_columns(
            pl.col(duration)
            .shift(1)
            .truediv(365.25)
            .add(
                pl.col(duration)
                .shift(1)
                .truediv(pl.col(duration))
                .mul(
                    pl.lit(1).sub(
                        pl.col(duration)
                        .truediv(2)
                        .add(1)
                        .pow(
                            -2 * (duration_str_to_duration[duration] / 12 - 1 / 365.25)
                        )
                    )
                )
            )
            .add(
                pl.col(duration)
                .truediv(2)
                .add(1)
                .pow(-2 * (duration_str_to_duration[duration] / 12 - 1 / 365.25))
            )
            .fill_nan(1)
            .cum_prod()
        )
        treasury_returns = treasury_returns.with_columns(price[duration])

    return treasury_returns


def read_shiller_sp500_data(tax_treatment: str):
    return (
        pl.read_excel(
            "data/ie_data.xls",
            sheet_name="Data",
            columns=["Date", "P", "D"],
            read_options={"header_row": 7},
            schema_overrides={"Date": pl.String},
        )
        .head(-1)
        .select(
            pl.col("Date")
            .str.pad_end(7, "0")
            .str.to_date("%Y.%m")
            .dt.offset_by("2w")
            .alias("date"),
            pl.col("P")
            .add(
                pl.col("D")
                .forward_fill()
                .truediv(12)
                .mul(0.7 if tax_treatment == "Net" else 1)
            )
            .truediv(pl.col("P").shift(1))
            .fill_null(1)
            .cum_prod()
            .alias("price"),
        )
    )


def download_mas_sgd_fx():
    sgd_fx_response = requests.get(
        "https://eservices.mas.gov.sg/apimg-gw/server/monthly_statistical_bulletin_non610ora/exchange_rates_end_of_period_daily/views/exchange_rates_end_of_period_daily",
        headers={"keyid": os.environ["MAS_EXCHANGE_RATE_API_KEY"]},
        timeout=20,
    )
    sgd_fx_response.raise_for_status()

    sgd_fx = (
        pl.read_json(sgd_fx_response.content)["elements"]
        .explode()
        .struct.unnest()
        .with_columns(
            pl.col("end_of_day").str.to_date(),
            pl.col(
                [
                    "eur_sgd",
                    "gbp_sgd",
                    "usd_sgd",
                    "aud_sgd",
                    "cad_sgd",
                    "chf_sgd",
                    "nzd_sgd",
                ]
            ).cast(pl.Decimal(5, 4)),
            pl.col(
                [
                    "inr_sgd_100",
                    "jpy_sgd_100",
                    "krw_sgd_100",
                    "twd_sgd_100",
                    "php_sgd_100",
                    "thb_sgd_100",
                ]
            )
            .cast(pl.Decimal(7, 5))
            .truediv(100)
            .cast(pl.Decimal(7, 6)),
            pl.col(
                [
                    "cny_sgd_100",
                    "hkd_sgd_100",
                    "myr_sgd_100",
                    "qar_sgd_100",
                    "sar_sgd_100",
                    "aed_sgd_100",
                ]
            )
            .cast(pl.Decimal(4, 2))
            .truediv(100)
            .cast(pl.Decimal(5, 4)),
            pl.col("idr_sgd_100", "vnd_sgd_100")
            .cast(pl.Decimal(9, 7))
            .truediv(100)
            .cast(pl.Decimal(9, 8)),
        )
        .select(
            pl.col("end_of_day").alias("date"),
            pl.all()
            .exclude("end_of_day", "preliminary")
            .name.map(lambda s: s.removesuffix("_100").removesuffix("_sgd").upper()),
        )
        .sort("date")
    )
    return sgd_fx


def load_mas_sgd_fx():
    return _load_or_refresh_csv(
        "data/sgd_fx.csv",
        read_csv=lambda: pl.read_csv(
            "data/sgd_fx.csv",
            infer_schema_length=3000,
            schema_overrides={"date": pl.Date},
        ),
        is_stale=lambda df: bool(
            df.get_column("date")
            .dt.add_business_days(1, roll="forward")
            .dt.month_end()
            .dt.add_business_days(0, roll="backward")
            .dt.offset_by("1d")
            .lt(datetime.datetime.now(tz=datetime.UTC).date())
            .last()
        ),
        download=download_mas_sgd_fx,
        required_env_vars=("MAS_EXCHANGE_RATE_API_KEY",),
    )


async def download_fred_usd_fx_async():
    series = {
        "1_MXN": "DEXMXUS",
        "1_INR": "DEXINUS",
        "1_BRL": "DEXBZUS",
        "AUD": "DEXUSAL",
        "1_THB": "DEXTHUS",
        "1_CHF": "DEXSZUS",
        "1_MYR": "DEXMAUS",
        "1_LKR": "DEXSLUS",
        "1_TWD": "DEXTAUS",
        "1_ZAR": "DEXSFUS",
        "1_HKD": "DEXHKUS",
        "1_SGD": "DEXSIUS",
        "EUR": "DEXUSEU",
        "1_NOK": "DEXNOUS",
        "NZD": "DEXUSNZ",  # FRED quotes USD per NZD, like AUD, EUR, and GBP.
        "1_SEK": "DEXSDUS",
        "1_DKK": "DEXDNUS",
        "1_JPY": "DEXJPUS",
        "1_CNY": "DEXCHUS",
        "1_KRW": "DEXKOUS",
        "GBP": "DEXUSUK",
        "1_CAD": "DEXCAUS",
    }
    async with requests.AsyncSession() as session:
        tasks = (
            session.get(
                "https://api.stlouisfed.org/fred/series/observations",
                params={
                    "series_id": series,
                    "api_key": os.environ["FRED_API_KEY"],
                    "file_type": "json",
                },
                impersonate="chrome",
            )
            for series in series.values()
        )
        responses = await asyncio.gather(*tasks)
    for response in responses:
        response.raise_for_status()
    usd_fx = (
        pl.concat(
            [
                pl.read_json(response.content)["observations"]
                .explode()
                .struct.unnest()
                .select(
                    pl.col("date").str.to_date(),
                    pl.col("value").replace(".", None).cast(pl.Float64).alias(currency),
                )
                for currency, response in zip(series.keys(), responses)
            ],
            how="align",
        )
        .with_columns(pl.col("^1_.*$").pow(-1).name.map(lambda s: s.removeprefix("1_")))
        .select(pl.all().exclude("^1_.*$"))
        .sort("date")
    )
    return usd_fx


async def load_fred_usd_fx_async():
    return await _load_or_refresh_csv_async(
        "data/usd_fx.csv",
        read_csv=lambda: pl.read_csv(
            "data/usd_fx.csv",
            infer_schema_length=10000,
            schema_overrides={"date": pl.Date},
        ),
        is_stale=lambda df: bool(
            df.get_column("date")
            .dt.add_business_days(1, roll="forward")
            .dt.month_end()
            .dt.add_business_days(0, roll="backward")
            .dt.offset_by(pl.format("{}d", pl.lit(9) - pl.col("date").dt.weekday()))
            .lt(datetime.datetime.now(tz=datetime.UTC).date())
            .last()
        ),
        download=download_fred_usd_fx_async,
        required_env_vars=("FRED_API_KEY",),
    )


def load_fred_usdsgd():
    usdsgd = get_fred_series("DEXSIUS").select(
        pl.col("date"), pl.col("DEXSIUS").alias("usd_sgd")
    )
    return usdsgd


def read_worldbank_usdsgd() -> pl.DataFrame:
    return (
        pl.read_csv("data/World Bank USDSGD.csv")
        .transpose(include_header=True)
        .slice(4)
        .rename({"column": "date", "column_0": "usd_sgd"})
        .with_columns(
            pl.col("date").str.slice(0, 4).str.to_date("%Y"),
            pl.col("usd_sgd").cast(pl.Float64),
        )
    )


def load_worldbank_usdsgd():
    fred_usdsgd = load_fred_usdsgd()
    return pl.concat(
        [
            read_worldbank_usdsgd()
            .with_columns(
                pl.col("date").dt.offset_by("6mo"),
            )
            .filter(pl.col("date").lt(fred_usdsgd.get_column("date").first())),
            fred_usdsgd.head(1),
        ]
    ).pipe(pchip_daily_upsample, "usd_sgd")


def download_usdsgd():
    world_bank_usdsgd = load_worldbank_usdsgd().rename({"usd_sgd": "usd_sgd_wb"})
    fred_usdsgd = load_fred_usdsgd().rename({"usd_sgd": "usd_sgd_fred"})
    mas_usdsgd = (
        load_mas_sgd_fx().select(["date", "USD"]).rename({"USD": "usd_sgd_mas"})
    )
    return pl.concat([mas_usdsgd, fred_usdsgd, world_bank_usdsgd], how="align").select(
        pl.col("date"),
        pl.col("usd_sgd_mas")
        .fill_null(pl.col("usd_sgd_fred"))
        .fill_null(pl.col("usd_sgd_wb"))
        .alias("usdsgd"),
    )


def load_usdsgd():
    return _load_or_refresh_csv(
        "data/usdsgd.csv",
        read_csv=lambda: pl.read_csv(
            "data/usdsgd.csv", schema={"date": pl.Date, "usdsgd": pl.Float64}
        ),
        is_stale=lambda df: bool(
            df.get_column("date")
            .dt.add_business_days(1, roll="forward")
            .dt.month_end()
            .dt.add_business_days(0, roll="backward")
            .dt.offset_by("1d")
            .lt(datetime.datetime.now(tz=datetime.UTC).date())
            .last()
        ),
        download=download_usdsgd,
        required_env_vars=("FRED_API_KEY", "MAS_EXCHANGE_RATE_API_KEY"),
    )


def download_mas_swap_points():
    res = requests.get(
        "https://www.mas.gov.sg/api/v1/MAS/chart/rev/swappoint",
        impersonate="firefox",
    )
    res.raise_for_status()
    return (
        pl.DataFrame(
            res.json()["elements"],
            ["dy", "month1", "month3", "month6"],
        )
        .select(
            pl.col("dy").str.to_date().alias("date"),
            pl.all().exclude("dy"),
        )
        .reverse()
    )


def load_mas_swap_points():
    return _load_or_refresh_csv(
        "data/sgd_swap_points.csv",
        read_csv=lambda: pl.read_csv(
            "data/sgd_swap_points.csv", schema_overrides={"date": pl.Date}
        ),
        is_stale=lambda df: bool(
            df.get_column("date")
            .dt.add_business_days(1, roll="forward")
            .dt.month_end()
            .dt.add_business_days(0, roll="backward")
            .dt.offset_by(pl.format("{}d", pl.lit(8) - pl.col("date").dt.weekday()))
            .lt(datetime.datetime.now(tz=datetime.UTC).date())
            .last()
        ),
        download=download_mas_swap_points,
    )


def download_sgd_neer():
    res = requests.get(
        "https://www.mas.gov.sg/api/v1/MAS/chart/rev/sneer",
        impersonate="firefox",
    )
    res.raise_for_status()
    return (
        pl.DataFrame(
            res.json()["elements"],
            ["date", "value"],
        )
        .select(
            pl.col("date").str.to_date(),
            pl.col("value").cast(pl.Float64).alias("sgd_neer"),
        )
        .reverse()
    )


def load_sgd_neer():
    return _load_or_refresh_csv(
        "data/sgd_neer.csv",
        read_csv=lambda: pl.read_csv(
            "data/sgd_neer.csv", schema_overrides={"date": pl.Date}
        ),
        is_stale=lambda df: bool(
            df.get_column("date")
            .dt.add_business_days(1, roll="forward")
            .dt.month_end()
            .dt.add_business_days(0, roll="backward")
            .dt.offset_by(pl.format("{}d", pl.lit(12) - pl.col("date").dt.weekday()))
            .lt(datetime.datetime.now(tz=datetime.UTC).date())
            .last()
        ),
        download=download_sgd_neer,
    )


def download_sgd_interest_rates():
    sgd_interest_rates_response = requests.get(
        "https://eservices.mas.gov.sg/apimg-gw/server/monthly_statistical_bulletin_non610mssql/domestic_interest_rates_daily/views/domestic_interest_rates_daily",
        params={"$select": "end_of_day,interbank_overnight,sora"},
        headers={"keyid": os.environ["MAS_INTEREST_RATE_API_KEY"]},
        timeout=20,
    )
    sgd_interest_rates_response.raise_for_status()

    df = (
        pl.read_json(
            sgd_interest_rates_response.content,
            schema={
                "elements": pl.List(
                    pl.Struct(
                        {
                            "end_of_day": pl.String,
                            "interbank_overnight": pl.Decimal(4, 2),
                            "sora": pl.Decimal(6, 4),
                        }
                    )
                )
            },
        )["elements"]
        .explode()
        .struct.unnest()
        .select(
            pl.col("end_of_day").str.to_date().alias("date"),
            pl.all().exclude("end_of_day"),
        )
        .unique(keep="first", maintain_order=True)
        .filter(
            ~(pl.col("date").is_duplicated() & pl.any_horizontal(pl.all().is_null()))
        )
        .sort("date")
    )
    return df


def load_sgd_interest_rates():
    cpf_oa_rate = (
        pl.read_csv("data/cpf_oa_rate.csv", schema_overrides={"date": pl.Date})
        .sort("date")
        .upsample("date", every="1d", maintain_order=True)
        .fill_null(strategy="forward")
        .select("date", pl.col("rate"))
    )
    mas_sgd_interest_rates = _load_or_refresh_csv(
        "data/sgd_interest_rates.csv",
        read_csv=lambda: pl.read_csv(
            "data/sgd_interest_rates.csv",
            schema={
                "date": pl.Date,
                "interbank_overnight": pl.Decimal(4, 2),
                "sora": pl.Decimal(6, 4),
            },
        ),
        is_stale=lambda df: bool(
            df.get_column("date")
            .dt.add_business_days(1, roll="forward")
            .dt.month_end()
            .dt.add_business_days(1, roll="backward")
            .lt(datetime.datetime.now(tz=datetime.UTC).date())
            .last()
        ),
        download=download_sgd_interest_rates,
        required_env_vars=("MAS_INTEREST_RATE_API_KEY",),
    )

    interbank_rates = (
        mas_sgd_interest_rates.sort("date")
        .upsample("date", every="1d", maintain_order=True)
        .select(
            "date",
            rate=pl.col("sora")
            .fill_null(pl.col("interbank_overnight"))
            .fill_null(strategy="forward")
            .cast(pl.Float64),
        )
    )
    return pl.concat([cpf_oa_rate, interbank_rates], how="vertical")


def load_sgd_interest_rates_returns():
    sgd_interest_rates = load_sgd_interest_rates()
    return sgd_interest_rates.select(
        "date",
        price=pl.col("rate").truediv(36500).add(1).shift().fill_null(1).cum_prod(),
    )


def read_sgs_data():
    with open("data/SGS - Historical Prices and Yields - Benchmark Issues.csv") as f:
        file = f.readlines()
        columns = file[4].strip("\n").split(",")
        data = [
            line.strip("\n").split(",")
            for line in file[4:]
            if ('"' not in line) and ("Average" not in line) and (line != "\n")
        ]
    sgs = pl.DataFrame(data, ["Year", "Month", "Day", *columns[3:]], orient="row")
    return (
        sgs.with_columns(
            pl.col(["Year", "Month", "Day"]).replace("", None).forward_fill(),
        )
        .insert_column(
            0,
            pl.col("Year")
            .add(pl.col("Month"))
            .add(pl.col("Day"))
            .str.to_date("%Y%b%d")
            .alias("date"),
        )
        .select(
            pl.col("date"),
            pl.all()
            .exclude("date", "Year", "Month", "Day")
            .replace("", None)
            .cast(pl.Float64)
            .name.map(
                lambda s: s.removeprefix(
                    "Average Buying Rates of Govt Securities Dealers "
                )
            ),
        )
    )


def load_sgs_rates():
    sgs = read_sgs_data()
    sgs = (
        sgs.select(
            pl.all().name.map(
                lambda s: (
                    s.removesuffix(" Yield")
                    .removesuffix(" T-Bill")
                    .removesuffix(" Bond")
                    .removesuffix("-Year")
                )
            )
        )
        .sort("date")
        .upsample("date", every="1d", maintain_order=True)
        .fill_null(strategy="forward")
    )
    return sgs


def load_sgs_returns():
    sgs_rates = load_sgs_rates()
    sgs_returns = pl.DataFrame().with_columns(sgs_rates["date"])
    # Formula taken from https://portfoliooptimizer.io/blog/the-mathematics-of-bonds-simulating-the-returns-of-constant-maturity-government-bond-etfs/
    for duration in sgs_rates.drop("date").columns:
        rates = sgs_rates.select(duration).with_columns(pl.col(duration).truediv(100))
        price = rates.with_columns(
            pl.col(duration)
            .shift(1)
            .truediv(365.25)
            .add(
                pl.col(duration)
                .shift(1)
                .truediv(pl.col(duration))
                .mul(
                    pl.lit(1).sub(
                        pl.col(duration)
                        .truediv(2)
                        .add(1)
                        .pow(-2 * (int(duration) - 1 / 365.25))
                    )
                )
            )
            .add(
                pl.col(duration)
                .truediv(2)
                .add(1)
                .pow(-2 * (int(duration) - 1 / 365.25))
            )
            .fill_nan(1)
            .cum_prod()
            .alias(duration)
        )
        # Set the row before the first valid index to 1
        price = price.with_columns(
            pl.when(
                pl.col(duration).is_not_null().shift(-1) & pl.col(duration).is_null()
            )
            .then(pl.lit(1.0))
            .otherwise(pl.col(duration))
            .alias(duration)
        )
        sgs_returns = sgs_returns.with_columns(price[duration])
    return sgs_returns


def download_sg_cpi():
    sg_cpi_response = requests.get(
        "https://tablebuilder.singstat.gov.sg/api/table/tabledata/M213751",
        params={"seriesNoORrowNo": 1},
        impersonate="firefox",
        timeout=20,
    )
    sg_cpi_response.raise_for_status()
    sg_cpi = (
        pl.read_json(sg_cpi_response.content)["Data"]
        .struct.unnest()["row"]
        .explode()
        .struct.unnest()["columns"]
        .explode()
        .struct.unnest()
        .select(
            pl.col("key")
            .str.to_date("%Y %b")
            .dt.month_end()
            .dt.add_business_days(0, roll="backward")
            .alias("date"),
            pl.col("value").cast(pl.Float64).alias("cpi"),
        )
    )
    return sg_cpi


def load_sg_cpi():
    return _load_or_refresh_csv(
        "data/sg_cpi.csv",
        read_csv=lambda: pl.read_csv(
            "data/sg_cpi.csv", schema={"date": pl.Date, "cpi": pl.Float64}
        ),
        is_stale=lambda df: bool(
            df.get_column("date")
            .dt.offset_by("1mo")
            .dt.month_end()
            .dt.offset_by("23d")
            .lt(datetime.datetime.now(tz=datetime.UTC).date())
            .last()
        ),
        download=download_sg_cpi,
    )


def download_us_cpi():
    return get_fred_series("CPIAUCNS").select(
        pl.col("date").dt.month_end().dt.add_business_days(0, roll="backward"),
        pl.col("CPIAUCNS").alias("cpi"),
    )


def load_us_cpi():
    us_cpi = _load_or_refresh_csv(
        "data/us_cpi.csv",
        read_csv=lambda: pl.read_csv(
            "data/us_cpi.csv", schema={"date": pl.Date, "cpi": pl.Float64}
        ),
        is_stale=lambda df: bool(
            df.get_column("date")
            .dt.offset_by("1mo")
            .dt.month_end()
            .dt.offset_by("15d")
            .lt(datetime.datetime.now(tz=datetime.UTC).date())
            .last()
        ),
        download=download_us_cpi,
        required_env_vars=("FRED_API_KEY",),
    )
    return us_cpi.interpolate()


def load_cpi(currency: str):
    if currency == "USD":
        return load_us_cpi()
    if currency == "SGD":
        return load_sg_cpi()
    raise ValueError(f'Invalid currency: {currency}. Valid inputs: ["USD", "SGD"]')


def read_greatlink_data(fund_name: str):
    return pl.read_csv(f"data/GreatLink/{fund_name}.csv").with_columns(
        pl.col("date").str.to_date()
    )


class Basic(TypedDict):
    symbol: str
    currency: str


class Details(TypedDict):
    issueType: str
    inceptionDate: str


class FtSymbolInfo(TypedDict):
    basic: Basic
    details: Details


@lru_cache
def get_ft_api_key():
    res = requests.get("https://markets.ft.com/research/webservices/securities/v1/docs")
    source = re.search("source=([0-9a-f]*)", res.content.decode())
    if not source:
        raise ValueError("API key not found in page")
    api_key = source.group(1)
    if not isinstance(api_key, str) or len(api_key) == 0:
        raise ValueError("API key not found in page")
    return api_key


def _get_ft_error_reason(response: requests.Response) -> str | None:
    if not (400 <= response.status_code < 500):
        return None
    try:
        payload = response.json()
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    error = payload.get("error")
    if not isinstance(error, dict):
        return None
    errors = error.get("errors")
    if isinstance(errors, list) and errors and isinstance(errors[0], dict):
        reason = errors[0].get("reason")
        return reason if isinstance(reason, str) else None
    return None


def ft_api_get(
    session: requests.Session,
    url: str,
    params: dict[str, str | int],
) -> requests.Response:
    response = session.get(url, params={"source": get_ft_api_key(), **params})
    if _get_ft_error_reason(response) == "MissingAPIKey":
        get_ft_api_key.cache_clear()
        response = session.get(url, params={"source": get_ft_api_key(), **params})
    return response


def get_ft_symbol_info(symbol: str) -> FtSymbolInfo | None:
    with requests.Session() as session:
        details_response = ft_api_get(
            session,
            "https://markets.ft.com/research/webservices/securities/v1/details",
            {"symbols": symbol},
        )
        if _get_ft_error_reason(details_response) == "InvalidParameter":
            return None
        details_response.raise_for_status()
        response = ft_api_get(
            session,
            "https://markets.ft.com/research/webservices/securities/v1/historical-series-quotes",
            {"symbols": symbol, "dayCount": 7},
        )
        response.raise_for_status()
        if (
            response.json()["data"]["items"][0]["historicalSeries"].get(
                "historicalQuoteData"
            )
            is None
        ):
            return None
        info: FtSymbolInfo = details_response.json()["data"]["items"][0]
        return info


@_ttl_cache(MARKET_DATA_CACHE_TTL_SECONDS)
def download_ft_data(symbol: str, issue_type: str, inception_date: str) -> pl.DataFrame:
    with requests.Session(timeout=120) as session:
        if issue_type == "OF":
            historical_tearsheet_response = session.get(
                "https://markets.ft.com/data/funds/tearsheet/historical",
                params={"s": symbol},
                headers={},
            )
            historical_prices_mod = BeautifulSoup(
                historical_tearsheet_response.content, "lxml"
            ).select_one(".mod-tearsheet-historical-prices")

            if historical_prices_mod is None:
                start_date = datetime.datetime.strptime(
                    inception_date, "%Y-%m-%dT00:00:00"
                ).replace(tzinfo=datetime.UTC)
            else:
                data_mod_config = historical_prices_mod["data-mod-config"]
                if isinstance(data_mod_config, str) and "inception" in data_mod_config:
                    start_date = datetime.datetime.fromisoformat(
                        json.loads(data_mod_config)["inception"]
                    )
                else:
                    start_date = datetime.datetime.strptime(
                        inception_date, "%Y-%m-%dT00:00:00"
                    ).replace(tzinfo=datetime.UTC)
        else:
            start_date = datetime.datetime.strptime(
                inception_date, "%Y-%m-%dT00:00:00"
            ).replace(tzinfo=datetime.UTC)
        day_count = (
            datetime.datetime.now(tz=datetime.UTC).date() - start_date.date()
        ).days
        response = ft_api_get(
            session,
            "https://markets.ft.com/research/webservices/securities/v1/historical-series-quotes",
            {"symbols": symbol, "dayCount": day_count},
        )
        response.raise_for_status()
        if (
            response.json()["data"]["items"][0]["historicalSeries"].get(
                "historicalQuoteData"
            )
            is None
        ):
            raise ValueError("No data for this fund or index.")

        df = (
            pl.from_dicts(
                response.json()["data"]["items"][0]["historicalSeries"][
                    "historicalQuoteData"
                ],
                schema={"date": pl.String, "close": pl.Float64},
            )
            .with_columns(date=pl.col("date").str.to_date("%Y-%m-%dT00:00:00"))
            .reverse()
            .select(pl.col("date"), pl.col("close").alias("price"))
        )

        return df


def validate_yf_ticker(
    input_ticker: str,
) -> tuple[
    str | None,
    str | None,
]:
    ticker = yf.Ticker(input_ticker)
    if len(ticker.info) < 10:
        return (None, None)

    validated_ticker = ticker.ticker
    if not validated_ticker:
        return (None, None)
    if "currency" not in ticker.history_metadata:
        currency = None
    else:
        currency: str | None = ticker.history_metadata.get("currency")

    return (validated_ticker, currency)


@_ttl_cache(MARKET_DATA_CACHE_TTL_SECONDS)
def download_yf_data(ticker_str: str) -> pl.DataFrame:
    ticker = yf.Ticker(ticker_str)
    df = (
        ticker.history(period="max", auto_adjust=False)
        .tz_localize(None)
        .reset_index()
        .assign(Date=lambda x: x["Date"].astype("datetime64[ms]").astype(int))
        .copy()
    )

    return pl.from_pandas(df).with_columns(
        pl.col("Date").cast(pl.Datetime("ms")).dt.date()
    )


__all__ = [
    "add_bmonth_end",
    "download_ft_data",
    "download_yf_data",
    "fast_bday_downsample",
    "fast_bday_upsample",
    "get_ft_api_key",
    "get_ft_symbol_info",
    "load_cpi",
    "load_fed_funds_rate",
    "load_fed_funds_returns",
    "load_fred_usd_fx_async",
    "load_mas_sgd_fx",
    "load_mas_swap_points",
    "load_sg_cpi",
    "load_sgd_interest_rates",
    "load_sgd_interest_rates_returns",
    "load_sgd_neer",
    "load_sgs_rates",
    "load_sgs_returns",
    "load_us_cpi",
    "load_us_treasury_rates_async",
    "load_us_treasury_returns_async",
    "load_usdsgd",
    "pchip_daily_upsample",
    "read_ft_data",
    "read_greatlink_data",
    "read_msci_data",
    "read_shiller_sp500_data",
    "resample_bme",
    "validate_yf_ticker",
]

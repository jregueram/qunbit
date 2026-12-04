"""Point-in-time data checks and explicitly synthetic fixtures."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import hashlib
import json

import numpy as np
import pandas as pd


def _aware_series(values, name: str, *, nullable=False) -> pd.Series:
    """Normalize explicit offsets; never reinterpret an unspecified local time as UTC."""
    from .contracts import utc
    parsed = []
    for value in values:
        if pd.isna(value):
            if not nullable:
                raise ValueError(f"{name} contains an unknown timestamp")
            parsed.append(pd.NaT)
        else:
            parsed.append(utc(value))
    return pd.Series(pd.to_datetime(parsed, utc=True), index=values.index)


@dataclass(frozen=True)
class DataProvenance:
    source: str
    kind: str
    license: str
    adjusted: bool
    universe_point_in_time: bool
    recorded_at: str

    def __post_init__(self):
        from .contracts import utc
        utc(self.recorded_at)
        if self.kind not in ("synthetic", "historical", "delayed", "live_observation"):
            raise ValueError("Explicit data kind required")
        if not self.source.strip() or not self.license.strip():
            raise ValueError("Source and usage license required")


def validate_ohlcv(frame: pd.DataFrame, require_availability: bool = False) -> dict:
    required = ("open", "high", "low", "close", "volume")
    if not isinstance(frame.index, pd.DatetimeIndex) or frame.index.tz is None:
        raise ValueError("OHLCV requires a timezone-aware DatetimeIndex")
    if len(frame) < 2 or frame.index.hasnans or not frame.index.is_monotonic_increasing or frame.index.has_duplicates:
        raise ValueError("At least two sorted, unique bar timestamps required")
    if not set(required).issubset(frame):
        raise ValueError(f"Missing OHLCV columns: {set(required) - set(frame)}")
    values = frame[list(required)].to_numpy(dtype=float)
    if not np.isfinite(values).all() or (values[:, :4] <= 0).any() or (values[:, 4] < 0).any():
        raise ValueError("Prices must be positive, volume nonnegative and all values finite")
    if (frame.high < frame[["open", "close", "low"]].max(axis=1)).any() or (frame.low > frame[["open", "close", "high"]].min(axis=1)).any():
        raise ValueError("Inconsistent OHLC bounds")
    if "available_at" in frame:
        times = _aware_series(frame.available_at, "available_at")
        if times.isna().any() or (times.to_numpy() < frame.index.to_numpy()).any():
            raise ValueError("Availability cannot precede the bar close/event timestamp")
    elif require_availability:
        raise ValueError("Point-in-time available_at column required")
    return {"valid": True, "rows": len(frame), "first": frame.index[0].isoformat(), "last": frame.index[-1].isoformat(), "availability_recorded": "available_at" in frame, "survivorship_bias_verified": False}


def read_ohlcv(path: str | Path) -> pd.DataFrame:
    frame = pd.read_csv(path)
    if "timestamp" not in frame:
        raise ValueError("CSV requires timestamp column with timezone offsets")
    # Reject implicit timezone assumptions rather than silently accepting local time.
    from .contracts import utc
    frame.index = pd.DatetimeIndex([utc(str(x)) for x in frame.pop("timestamp")], name="timestamp")
    validate_ohlcv(frame)
    return frame


def synthetic_ohlcv(periods: int = 360, seed: int = 7, start: str = "2024-01-01", initial_price: float = 100.0) -> pd.DataFrame:
    if periods < 2 or initial_price <= 0:
        raise ValueError("Invalid synthetic series parameters")
    rng = np.random.default_rng(seed)
    returns = rng.normal(0.00015, 0.009, periods)
    close = initial_price * np.exp(np.cumsum(returns))
    opening = np.r_[initial_price, close[:-1]] * np.exp(rng.normal(0, 0.001, periods))
    width = rng.uniform(0.001, 0.012, periods)
    index = pd.date_range(start, periods=periods, freq="B", tz="UTC", name="timestamp") + pd.Timedelta(hours=17)
    frame = pd.DataFrame({"open": opening, "high": np.maximum(opening, close) * (1 + width), "low": np.minimum(opening, close) * (1 - width), "close": close, "volume": rng.integers(10000, 100000, periods).astype(float), "available_at": index.astype(str)}, index=index)
    frame.attrs.update({"data_kind": "synthetic", "seed": seed, "source": "numpy seeded geometric random process; no market observations"})
    validate_ohlcv(frame)
    return frame


def as_of_join(events: pd.DataFrame, releases: pd.DataFrame, release_time: str = "available_at") -> pd.DataFrame:
    """Backward merge by *availability*, not by economic period or event date."""
    if not isinstance(events.index, pd.DatetimeIndex) or events.index.tz is None or events.index.hasnans or events.index.has_duplicates or not events.index.is_monotonic_increasing:
        raise ValueError("Events require sorted unique aware timestamps")
    if release_time not in releases:
        raise ValueError("Release availability required")
    right = releases.copy()
    right[release_time] = _aware_series(right[release_time], release_time)
    if right[release_time].isna().any():
        raise ValueError("Unknown release availability")
    left = events.copy()
    left.index = left.index.tz_convert("UTC")
    return pd.merge_asof(left.reset_index(names="decision_at"), right.sort_values(release_time, kind="stable"), left_on="decision_at", right_on=release_time, direction="backward", allow_exact_matches=True).set_index("decision_at")


def data_passport(path: str | Path, provenance: DataProvenance) -> dict:
    from dataclasses import asdict
    file = Path(path)
    return {"filename": file.name, "sha256": hashlib.sha256(file.read_bytes()).hexdigest(), "bytes": file.stat().st_size, "provenance": asdict(provenance), "license_independently_verified": False}


def adjusted_for_split(frame: pd.DataFrame, split_at: str, ratio: float) -> pd.DataFrame:
    """Adjust pre-split OHLC / ratio, volume * ratio. Apply only known splits as of analysis."""
    if not np.isfinite(ratio) or ratio <= 0:
        raise ValueError("Positive split ratio required")
    from .contracts import utc
    result = frame.copy()
    mask = result.index < utc(split_at)
    result.loc[mask, ["open", "high", "low", "close"]] /= ratio
    result.loc[mask, "volume"] *= ratio
    validate_ohlcv(result)
    return result


def point_in_time_universe(membership: pd.DataFrame, as_of: str) -> list[str]:
    """Known membership intervals, honoring revisions to the same effective start.

    Rows with the same (symbol, valid_from) are versions; the latest availability
    <=as_of wins. Intervals are [valid_from, valid_to), with nullable valid_to.
    """
    from .contracts import utc
    required = {"symbol", "valid_from", "valid_to", "available_at"}
    if not required.issubset(membership):
        raise ValueError("Universe requires symbol, validity interval and availability")
    t = pd.Timestamp(utc(as_of))
    known = membership.copy()
    known["valid_from"] = _aware_series(known.valid_from, "valid_from")
    known["valid_to"] = _aware_series(known.valid_to, "valid_to", nullable=True)
    known["available_at"] = _aware_series(known.available_at, "available_at")
    if not known.symbol.map(lambda s: isinstance(s, str) and bool(s.strip())).all():
        raise ValueError("Universe symbols must be nonempty strings")
    if ((known.valid_to <= known.valid_from) & known.valid_to.notna()).any():
        raise ValueError("Universe validity interval must have positive duration")
    known = known.loc[known.available_at <= t].sort_values("available_at", kind="stable")
    known = known.drop_duplicates(["symbol", "valid_from"], keep="last")
    return sorted(known.loc[(known.valid_from <= t) & (known.valid_to.isna() | (t < known.valid_to)), "symbol"].unique())


def export_parquet(frame: pd.DataFrame, path: str | Path) -> None:
    """Requires an installed pandas parquet engine; no silent CSV substitution."""
    frame.to_parquet(path, index=True)


def duckdb_query_parquet(path: str | Path, columns: list[str] | None = None):
    """Optional DuckDB read. Column names validated; file path passed as parameter."""
    try:
        import duckdb
    except ImportError as exc:
        raise RuntimeError("Install qunbit-extension[storage] to use DuckDB") from exc
    with duckdb.connect() as con:
        relation = con.read_parquet(str(path))
        if columns:
            if not set(columns).issubset(relation.columns):
                raise ValueError("Unknown parquet column")
            relation = relation.select(*columns)
        return relation.df()


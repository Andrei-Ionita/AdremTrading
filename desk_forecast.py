"""Publish the portfolio forecast for the trading desk's dashboard.

The dashboard compares, on the quarter-hours still open for intraday trading, the newest
production forecast with what is notified. It reads one table, `desk_forecast`: per plant and
delivery quarter-hour the forecast before and after the meter correction, in MW.

Both portfolio buttons save the base and radiation to desk_forecast_base, publish corrections
and export those very rows. Between exports the power-reader worker refreshes the same forecast
every two minutes with the latest completed quarter of readings.

A delivery quarter-hour is identified by its END as an instant, so no interval number is shared
with the dashboard. Energy per quarter-hour (MWh) is published as average power (MW = MWh x 4).
A plant whose correction cannot be made keeps its base forecast, with the reason in `note`.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from datetime import datetime, timezone
from functools import partial
from typing import Callable, Iterable
from zipfile import BadZipFile

import numpy as np
import pandas as pd

import portfolio_intraday as intraday
from forecast_time import (
    LOCAL_TIMEZONE, QUARTER, delivery_intervals, delivery_times, local_day_end, round_delivery, solcast_times, utc_strings,
)
from incuba_intraday import (
    ADREM_DAM_RESULTS_PATH, ADREM_TO_INCUBA_SCALE, ADREM_WEATHER_PATH, INCUBA_INTRADAY_RESULTS_PATH,
    INCUBA_MAX_INTERVAL_ENERGY_MWH,
)
from portfolio_intraday import PortfolioIntradayConfig, PortfolioIntradayError

LOGGER = logging.getLogger("desk_forecast")

PUBLISH_DAYS_AHEAD = 1          # published to the end of tomorrow (Bucharest day)
BASE_DAYS_AHEAD = 2             # base saved one day further, so tomorrow's runs find it
KEEP_DAYS = 7
NOTE_LENGTH = 300
PUBLISH_INTERVAL_SECONDS = 120


class DeskForecastError(RuntimeError):
    """A plant's base forecast cannot be saved for the desk."""


@dataclass(frozen=True)
class DeskPlant:
    name: str                               # the Trade workbook's member name, as the dashboard knows it
    config: PortfolioIntradayConfig


# Incuba is derived from the Adrem base forecast. Its own module applies the same rule as
# predict_portfolio_intraday with this scale and cap (tests/test_desk_forecast.py).
INCUBA_DESK_CONFIG = PortfolioIntradayConfig(
    asset_key="incuba",
    display_name="Incuba",
    dam_results_path=ADREM_DAM_RESULTS_PATH,
    weather_path=ADREM_WEATHER_PATH,
    intraday_results_path=INCUBA_INTRADAY_RESULTS_PATH,
    max_interval_energy_mwh=INCUBA_MAX_INTERVAL_ENERGY_MWH,
    baseline_scale=ADREM_TO_INCUBA_SCALE,
)

# The shared set of meter-corrected plants for the desk and Excel.
PLANTS = (
    DeskPlant("ASTRO", intraday.ASTRO_INTRADAY_CONFIG),
    DeskPlant("IMPERIAL", intraday.IMPERIAL_INTRADAY_CONFIG),
    DeskPlant("MM&MV", intraday.MM_MV_INTRADAY_CONFIG),
    DeskPlant("ELNET", intraday.ELNET_INTRADAY_CONFIG),
    DeskPlant("HORECO", intraday.HORECO_INTRADAY_CONFIG),
    DeskPlant("HNG", intraday.HNG_INTRADAY_CONFIG),
    DeskPlant("INCUBA", INCUBA_DESK_CONFIG),
    DeskPlant("ANTO", intraday.ANTO_INTRADAY_CONFIG),
    DeskPlant("FERMA", intraday.FERMA_INTRADAY_CONFIG),
    DeskPlant("NECALUXAN", intraday.NECALUXAN_INTRADAY_CONFIG),
    DeskPlant("ULMENI", intraday.ULMENI_INTRADAY_CONFIG),
    DeskPlant("START FOTOVOLTAICE", intraday.START_FOTOVOLTAICE_INTRADAY_CONFIG),
    DeskPlant("ANASUN ENERGY", intraday.ANASUN_INTRADAY_CONFIG),
    DeskPlant("RENEWABLE ENERGY HOLDING", intraday.RENEWABLE_ENERGY_HOLDING_INTRADAY_CONFIG),
    DeskPlant("NATURAL ENERGY PROD", intraday.NATURAL_ENERGY_PROD_INTRADAY_CONFIG),
)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS desk_forecast_base (
    asset VARCHAR(64) NOT NULL,
    delivery_end TIMESTAMPTZ NOT NULL,
    prediction_mwh DOUBLE PRECISION NOT NULL,
    ghi DOUBLE PRECISION,
    generated_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (asset, delivery_end)
);

CREATE TABLE IF NOT EXISTS desk_forecast (
    plant VARCHAR(64) NOT NULL,
    delivery_end TIMESTAMPTZ NOT NULL,
    baseline_mw DOUBLE PRECISION,
    corrected_mw DOUBLE PRECISION,
    meter_corrected BOOLEAN NOT NULL DEFAULT FALSE,
    run_at TIMESTAMPTZ NOT NULL,
    origin_end TIMESTAMPTZ,
    residual_mw DOUBLE PRECISION,
    base_generated_at TIMESTAMPTZ,
    note TEXT,
    PRIMARY KEY (plant, delivery_end)
);

CREATE INDEX IF NOT EXISTS desk_forecast_delivery_end_idx ON desk_forecast (delivery_end);
"""

BASE_UPSERT_SQL = """
INSERT INTO desk_forecast_base (asset, delivery_end, prediction_mwh, ghi, generated_at)
VALUES %s
ON CONFLICT (asset, delivery_end) DO UPDATE SET
    prediction_mwh = EXCLUDED.prediction_mwh,
    ghi = EXCLUDED.ghi,
    generated_at = EXCLUDED.generated_at
WHERE EXCLUDED.generated_at >= desk_forecast_base.generated_at
"""

BASE_SELECT_SQL = """
SELECT asset, delivery_end, prediction_mwh, ghi, generated_at
FROM desk_forecast_base
WHERE delivery_end >= %s AND delivery_end <= %s
"""

UPSERT_SQL = """
INSERT INTO desk_forecast (
    plant, delivery_end, baseline_mw, corrected_mw, meter_corrected, run_at,
    origin_end, residual_mw, base_generated_at, note
)
VALUES %s
ON CONFLICT (plant, delivery_end) DO UPDATE SET
    baseline_mw = EXCLUDED.baseline_mw,
    corrected_mw = EXCLUDED.corrected_mw,
    meter_corrected = EXCLUDED.meter_corrected,
    run_at = EXCLUDED.run_at,
    origin_end = EXCLUDED.origin_end,
    residual_mw = EXCLUDED.residual_mw,
    base_generated_at = EXCLUDED.base_generated_at,
    note = EXCLUDED.note
WHERE EXCLUDED.run_at >= desk_forecast.run_at
"""

BASE_COLUMNS = ["delivery_end", "prediction_mwh", "ghi", "generated_at"]


def _local(value=None) -> pd.Timestamp:
    stamp = pd.Timestamp.now(tz=LOCAL_TIMEZONE) if value is None else pd.Timestamp(value)
    return stamp.tz_localize(LOCAL_TIMEZONE) if stamp.tzinfo is None else stamp.tz_convert(LOCAL_TIMEZONE)


def _instant(value) -> datetime:
    return pd.Timestamp(value).tz_convert("UTC").to_pydatetime()


def _write_rows(cursor, sql: str, rows: list[tuple]) -> None:
    from psycopg2.extras import execute_values

    execute_values(cursor, sql, rows, page_size=1000)


# ---------------------------------------------------------------- web app: the base forecast

def base_rows(plant: DeskPlant, now=None) -> list[tuple]:
    """The plant's base forecast file as rows (asset, delivery end, MWh, radiation, made at),
    from the last completed quarter-hour to the end of the day after tomorrow."""
    config = plant.config
    try:
        frame = pd.read_excel(config.dam_results_path)
        generated = datetime.fromtimestamp(config.dam_results_path.stat().st_mtime, tz=timezone.utc)
        ends = delivery_times(frame)
        values = pd.to_numeric(frame["Prediction"], errors="raise").to_numpy(dtype=float)
        weather = pd.read_csv(config.weather_path)
        radiation = pd.Series(
            pd.to_numeric(weather["ghi"], errors="coerce").to_numpy(dtype=float),
            index=pd.DatetimeIndex(solcast_times(weather["period_end"])),
        )
    except (OSError, ValueError, KeyError, BadZipFile) as exc:
        raise DeskForecastError(f"{config.display_name} base forecast could not be read: {exc}") from exc
    if ends.has_duplicates or (ends.tz_convert("UTC") != ends.tz_convert("UTC").floor("15min")).any():
        raise DeskForecastError(f"{config.display_name} base forecast has duplicate or off-quarter timestamps.")
    if not np.isfinite(values).all() or (values < 0).any():
        raise DeskForecastError(f"{config.display_name} base forecast has missing or negative predictions.")

    run_time = _local(now)
    first = round_delivery(run_time, "floor")
    last = local_day_end(run_time) + pd.DateOffset(days=BASE_DAYS_AHEAD)
    # Freeze each reference at delivery start. A mid-quarter refresh must
    # leave the previously issued forecast for that measured quarter intact.
    wanted = (ends >= first) & (ends <= last) & (ends - QUARTER >= generated)
    ghi = radiation.reindex(ends[wanted]).to_numpy(dtype=float)
    return [
        (config.asset_key, _instant(end), float(value), None if np.isnan(light) else float(light), generated)
        for end, value, light in zip(ends[wanted], values[wanted], ghi)
    ]


def publish_base(now=None, *, connection=None, commit=True, plants: Iterable[DeskPlant] = PLANTS
                 ) -> tuple[dict[str, int], dict[str, str]]:
    """Save every plant's base forecast. -> (rows saved per plant, error per plant not saved)."""
    from power_reading.database import _connection_scope

    saved: dict[str, int] = {}
    errors: dict[str, str] = {}
    rows: list[tuple] = []
    for plant in plants:
        try:
            plant_rows = base_rows(plant, now)
        except DeskForecastError as exc:
            errors[plant.name] = str(exc)
            continue
        if not plant_rows:
            errors[plant.name] = f"{plant.config.display_name} base forecast has no coming quarter-hours."
            continue
        saved[plant.name] = len(plant_rows)
        rows.extend(plant_rows)
    with _connection_scope(connection) as conn:
        with conn.cursor() as cursor:
            cursor.execute(SCHEMA_SQL)
            if rows:
                _write_rows(cursor, BASE_UPSERT_SQL, rows)
        if commit:
            conn.commit()
    return saved, errors


@dataclass
class ForecastSnapshot:
    """One publication, indexed by plant output path and absolute delivery end."""
    run_time: pd.Timestamp
    energy: dict[Path, pd.Series] = field(default_factory=dict)
    details: dict[Path, pd.DataFrame] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    def capture(self, plant, rows, state):
        path = plant.config.intraday_results_path
        if rows:
            self.energy[path] = pd.Series(
                [(row[3] if row[4] else row[2]) / 4 for row in rows],
                index=pd.DatetimeIndex([row[1] for row in rows]).tz_convert(LOCAL_TIMEZONE),
            )
        if state["status"] == "corrected":
            self.details[path] = state["result"]
        elif state["note"]:
            self.warnings.append(f"{plant.name} kept the base forecast. {state['note']}")
        elif not rows:
            self.warnings.append(f"{plant.name} has no upcoming desk forecast.")


# ---------------------------------------------------------------- worker: the corrected forecast

def correction_inputs(base: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    """The saved base as the forecast and weather frames the correction reads from files."""
    ends = pd.DatetimeIndex(base["delivery_end"]).tz_convert(LOCAL_TIMEZONE)
    frame = pd.DataFrame({
        "Data": ends.tz_localize(None),
        "Interval": delivery_intervals(ends),
        "Prediction": base["prediction_mwh"].to_numpy(dtype=float),
        "Data_UTC": utc_strings(ends),
    })
    ghi = pd.to_numeric(base["ghi"], errors="coerce").to_numpy(dtype=float)
    known = ~np.isnan(ghi)
    weather = pd.DataFrame({"period_end": utc_strings(ends[known]), "ghi": ghi[known]})
    return frame, weather


def plant_forecast(plant: DeskPlant, base: pd.DataFrame | None, run_time, readings_getter: Callable | None
                   ) -> tuple[list[tuple], dict]:
    """Rows for `desk_forecast` and how the plant fared: "corrected", "baseline" (base forecast
    only, with the reason) or "missing" (no base forecast saved for the coming quarter-hours)."""
    run_time = _local(run_time)
    first = round_delivery(run_time, "ceil") + QUARTER          # never a delivery already in progress
    last = local_day_end(run_time) + pd.DateOffset(days=PUBLISH_DAYS_AHEAD)
    if base is None or base.empty:
        return [], {"status": "missing", "note": None}
    base = base.sort_values("delivery_end").drop_duplicates("delivery_end", keep="last").reset_index(drop=True)
    ends = pd.DatetimeIndex(base["delivery_end"]).tz_convert(LOCAL_TIMEZONE)
    ahead = (ends >= first) & (ends <= last)
    if not ahead.any():
        return [], {"status": "missing", "note": None}

    config = plant.config
    baseline = base["prediction_mwh"].to_numpy(dtype=float) * config.baseline_scale
    if config.max_interval_energy_mwh is not None:
        baseline = np.minimum(baseline, config.max_interval_energy_mwh)

    corrected: dict[pd.Timestamp, float] = {}
    origin = residual = note = None
    try:
        origin, energy = intraday.get_latest_forecast_origin(config, now=run_time, readings_getter=readings_getter)
        # Older database rows may predate the delivery-start guard in base_rows.
        reference = base.loc[ends == origin, "generated_at"]
        if not reference.empty:
            issued = reference.iloc[0]
            if pd.isna(issued) or pd.Timestamp(issued) > origin - QUARTER:
                raise PortfolioIntradayError(
                    f"No forecast issued by delivery start for the quarter ending {origin}."
                )
        frame, weather = correction_inputs(base)
        result = intraday.predict_portfolio_intraday(config, frame, weather, origin, energy, target_start=run_time)
        if len(result):
            targets = pd.to_datetime(result["Data_UTC"], utc=True)
            corrected = dict(zip(targets, result["Prediction_ID"].to_numpy(dtype=float) * 4))
            residual = float(result["Actual_minus_DAM"].iloc[0]) * 4
    except PortfolioIntradayError as exc:
        note = str(exc)[:NOTE_LENGTH]

    run_at = _instant(run_time)
    origin_end = None if origin is None else _instant(origin)
    rows = []
    for end, value, made in zip(ends[ahead], baseline[ahead], base.loc[ahead, "generated_at"]):
        after = corrected.get(end.tz_convert("UTC"))
        moved = after is not None
        rows.append((
            plant.name, _instant(end), float(value) * 4, float(after) if moved else None, moved, run_at,
            origin_end if moved else None, residual if moved else None,
            None if pd.isna(made) else pd.Timestamp(made).to_pydatetime(), note,
        ))
    return rows, {"status": "corrected" if corrected else "baseline", "note": note,
                  "result": result if corrected else None}


def load_base(connection, since, until) -> dict[str, pd.DataFrame]:
    with connection.cursor() as cursor:
        cursor.execute(BASE_SELECT_SQL, (_instant(since), _instant(until)))
        fetched = cursor.fetchall()
    frame = pd.DataFrame(fetched, columns=["asset", *BASE_COLUMNS])
    if frame.empty:
        return {}
    frame["delivery_end"] = pd.to_datetime(frame["delivery_end"], utc=True)
    return {asset: rows[BASE_COLUMNS].reset_index(drop=True) for asset, rows in frame.groupby("asset")}


def publish_corrections(now=None, *, connection=None, readings_getter: Callable | None = None,
                        plants: Iterable[DeskPlant] = PLANTS, snapshot: ForecastSnapshot | None = None) -> dict:
    """One run of the worker: correct every plant's saved base forecast and publish it."""
    from power_reading.database import _connection_scope

    summary = {"corrected": 0, "baseline": 0, "missing": 0, "rows": 0, "failed": {}}
    rows: list[tuple] = []
    with _connection_scope(connection) as conn:
        # Serialize the two publishers until commit, including the base refresh.
        with conn.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(82024151)")
        if snapshot is not None:
            plants = tuple(plants)
            _, errors = publish_base(_local(now), connection=conn, commit=False, plants=plants)
            if errors:
                snapshot.warnings.append("Base refresh failed for " + ", ".join(sorted(errors))
                                         + ". Using previously saved rows where available.")
        run_time = _local(now)
        if snapshot is not None:
            snapshot.run_time = run_time
        if readings_getter is None:
            from power_reading.database import get_interval_readings

            readings_getter = partial(get_interval_readings, connection=conn)
        base = load_base(conn, round_delivery(run_time, "floor"),
                         local_day_end(run_time) + pd.DateOffset(days=PUBLISH_DAYS_AHEAD))
        for plant in plants:
            try:
                plant_rows, state = plant_forecast(plant, base.get(plant.config.asset_key), run_time, readings_getter)
            except Exception as exc:                # one plant must never cost the desk the others
                summary["failed"][plant.name] = type(exc).__name__
                if snapshot is not None:
                    snapshot.warnings.append(f"{plant.name} was not published ({type(exc).__name__}).")
                continue
            summary[state["status"]] += 1
            rows.extend(plant_rows)
            if snapshot is not None:
                snapshot.capture(plant, plant_rows, state)
        cutoff = _instant(run_time - pd.Timedelta(days=KEEP_DAYS))
        with conn.cursor() as cursor:
            if rows:
                _write_rows(cursor, UPSERT_SQL, rows)
            cursor.execute("DELETE FROM desk_forecast WHERE delivery_end < %s", (cutoff,))
            cursor.execute("DELETE FROM desk_forecast_base WHERE delivery_end < %s", (cutoff,))
        conn.commit()
    summary["rows"] = len(rows)
    return summary


def publish_portfolio_snapshot(now=None, **options) -> ForecastSnapshot:
    """Export only committed values. Discard partial results on a database error."""
    snapshot = ForecastSnapshot(_local(now))
    try:
        publish_corrections(now, snapshot=snapshot, **options)
    except Exception as exc:
        return ForecastSnapshot(snapshot.run_time, warnings=[
            f"Desk publication failed ({type(exc).__name__}). Excel uses base forecasts only."
        ])
    return snapshot


def ensure_schema(*, connection=None) -> None:
    from power_reading.database import _connection_scope

    with _connection_scope(connection) as conn:
        with conn.cursor() as cursor:
            cursor.execute(SCHEMA_SQL)
        conn.commit()


def run_publisher(stop_event, *, interval_seconds: float = PUBLISH_INTERVAL_SECONDS,
                  publish: Callable[[], dict] = publish_corrections,
                  prepare: Callable[[], None] = ensure_schema) -> None:
    """Publish until stopped. A failed run is logged by its type and tried again next time."""
    prepared = False
    while not stop_event.is_set():
        try:
            if not prepared:
                prepare()
                prepared = True
            summary = publish()
            LOGGER.info(json.dumps({"event": "desk_forecast_published", **summary}, ensure_ascii=True))
        except Exception as exc:
            LOGGER.error("Desk forecast was not published (%s)", type(exc).__name__)
        stop_event.wait(interval_seconds)

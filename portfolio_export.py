"""Assemble both portfolio downloads from the same timestamp-aligned quarters."""
from pathlib import Path
from zipfile import BadZipFile

import numpy as np
import pandas as pd

import portfolio_intraday as intraday
from forecast_time import (
    LOCAL_TIMEZONE, QUARTER, baseline_intervals, delivery_days, delivery_intervals, delivery_times, utc_strings,
)
from incuba_intraday import ADREM_TO_INCUBA_SCALE, INCUBA_INTRADAY_RESULTS_PATH


RENEWABLE_ENERGY_HOLDING_START = pd.Timestamp("2026-10-01")
RENEWABLE_ENERGY_HOLDING_SCALE = intraday.RENEWABLE_ENERGY_HOLDING_SCALE
RENEWABLE_ENERGY_HOLDING_RESULTS_PATH = (
    Path("Renewable Energy Holding") / "Results_Production_Renewable_Energy_Holding_xgb_15min.xlsx"
)


# Column suffix, directory, production filename suffix, Solcast location.
ASSET_FILES = (
    ("Astro", "Astro", "Astro", "Luna"),
    ("Imperial", "Imperial", "Imperial", "Jucu"),
    ("Kahraman", "Kahraman", "Kahraman", "Telesti"),
    ("SolEn_Ulmeni", "Solar Energy Ulmeni", "SolarEnergy", "Oltenita"),
    ("PCSunEn", "PC SunEnergy", "SunEnergy", "Oltenita"),
    ("Elnet", "Elnet", "Elnet", "Bucsani"),
    ("Horeco", "Horeco", "Horeco", "Buzau"),
    ("Dragosel", "Dragosel", "Dragosel", "Dragosel"),
    ("GESS", "GESS", "GESS", "Brezoaia"),
    ("NRG", "NRG", "NRG", "Mihaesti"),
    ("Sun_Grow_Lucia", "Sun_Grow_Lucia", "Sun_Grow_Lucia", "Vulcan"),
    ("Photovoltaic_Energy_Project", "Photovoltaic_Energy_Project", "Photovoltaic_Energy_Project", "Racari"),
    ("MM_MV", "MM_MV", "MM_MV", "Reghin"),
    ("Rosiori", "Rosiori", "Rosiori", "Rosiori"),
    ("Necaluxan", "Necaluxan", "Necaluxan", "Salcioara"),
    ("Adrem", "Adrem", "Adrem", "Apold"),
    ("Anto", "Anto", "Anto", "Uileacu"),
    ("Ferma", "Ferma", "Ferma", "Axintele"),
    ("HNG", "HNG", "HNG", "Mures"),
    ("AnaSun", "AnaSun", "AnaSun", "Ulmi"),
    ("GCSP", "GCSP", "GCSP", "Nusfalau"),
    ("Start_Fotovoltaice", "Start Fotovoltaice", "Start_Fotovoltaice", "Borcea"),
    ("Natural_Energy_Prod", "Natural_Energy_Prod", "Natural_Energy_Prod", "Mihai_Bravu"),
)

CORRECTIONS = {
    "natural_energy_prod": ("Natural_Energy_Prod", intraday.NATURAL_ENERGY_PROD_INTRADAY_CONFIG.intraday_results_path),
    "astro": ("Astro", intraday.ASTRO_INTRADAY_CONFIG.intraday_results_path),
    "imperial": ("Imperial", intraday.IMPERIAL_INTRADAY_CONFIG.intraday_results_path),
    "mm_mv": ("MM_MV", intraday.MM_MV_INTRADAY_CONFIG.intraday_results_path),
    "elnet": ("Elnet", intraday.ELNET_INTRADAY_CONFIG.intraday_results_path),
    "horeco": ("Horeco", intraday.HORECO_INTRADAY_CONFIG.intraday_results_path),
    "hng": ("HNG", intraday.HNG_INTRADAY_CONFIG.intraday_results_path),
    "incuba": ("Incuba", INCUBA_INTRADAY_RESULTS_PATH),
    "anto": ("Anto", intraday.ANTO_INTRADAY_CONFIG.intraday_results_path),
    "ferma": ("Ferma", intraday.FERMA_INTRADAY_CONFIG.intraday_results_path),
    "necaluxan": ("Necaluxan", intraday.NECALUXAN_INTRADAY_CONFIG.intraday_results_path),
    "ulmeni": ("SolEn_Ulmeni", intraday.ULMENI_INTRADAY_CONFIG.intraday_results_path),
    "start_fotovoltaice": ("Start_Fotovoltaice", intraday.START_FOTOVOLTAICE_INTRADAY_CONFIG.intraday_results_path),
    "anasun": ("AnaSun", intraday.ANASUN_INTRADAY_CONFIG.intraday_results_path),
    "renewable_energy_holding": (
        "Renewable_Energy_Holding", intraday.RENEWABLE_ENERGY_HOLDING_INTRADAY_CONFIG.intraday_results_path),
}


def _timestamps(values):
    frame = values if isinstance(values, pd.DataFrame) else pd.DataFrame({"Data": values})
    parsed = delivery_times(frame)
    utc = parsed.tz_convert("UTC")
    if parsed.isna().any() or (utc != utc.floor("15min")).any():
        raise ValueError("Forecast timestamps must be valid 15-minute boundaries.")
    return pd.DatetimeIndex(parsed)


def _series(frame, value_column, label, *, check_intervals=False):
    stamps = _timestamps(frame)
    if stamps.duplicated().any():
        raise ValueError(f"{label} has duplicate forecast timestamps.")
    if check_intervals:
        baseline_intervals(frame, stamps, label)
    values = pd.to_numeric(frame[value_column], errors="raise").to_numpy(dtype=float)
    if not np.isfinite(values).all() or (values < 0).any():
        raise ValueError(f"{label} has missing, negative or nonfinite predictions.")
    return pd.Series(values, index=stamps).sort_index()


def _align_baseline(series, targets, weather_path, label):
    aligned = series.reindex(targets)
    missing = aligned.index[aligned.isna()]
    if len(missing):
        # Some legacy base forecasts omit UTC midnight. Only confirmed darkness
        # permits filling a missing production row with zero.
        weather = pd.read_csv(weather_path)
        stamps = pd.to_datetime(weather["period_end"], utc=True, errors="raise", format="mixed")
        stamps = stamps.dt.tz_convert("Europe/Bucharest")
        radiation = pd.Series(pd.to_numeric(weather["ghi"], errors="raise").to_numpy(), index=stamps)
        if radiation.index.duplicated().any():
            raise ValueError(f"{label} has duplicate weather timestamps.")
        dark = radiation.reindex(missing).eq(0)
        aligned.loc[missing[dark]] = 0.0
    missing = aligned.index[aligned.isna()]
    if len(missing):
        raise ValueError(f"{label} is missing forecast production for {missing[0]}.")
    return aligned


def capture_references(previous=None, now=None):
    """Keep recent uncorrected rows before a weather refresh replaces the files."""
    now = pd.Timestamp.now(tz="UTC") if now is None else now.tz_convert("UTC")
    origin = now.floor("15min")
    # Keep the current and upcoming origins in case generation crosses a boundary.
    ends = pd.date_range(origin, periods=3, freq=QUARTER)
    # Keys use absolute instants, including during the repeated local hour.
    keys = {end.value for end in ends}
    saved = {k: v for k, v in (previous or {}).items() if k[1] in keys}
    sources = {"Adrem"} | {suffix for suffix, _ in CORRECTIONS.values()}
    for suffix, directory, filename, _ in ASSET_FILES:
        if suffix not in sources:
            continue
        path = intraday.APP_ROOT / directory / f"Results_Production_{filename}_xgb_15min.xlsx"
        try:
            written = pd.Timestamp(path.stat().st_mtime_ns, unit="ns", tz="UTC")
            frame = pd.read_excel(path)
            series = _series(frame, "Prediction", suffix, check_intervals=True)
        except (OSError, ValueError, KeyError, BadZipFile):
            continue
        for end in ends:
            if written <= end - QUARTER and end in series.index:
                saved[path, end.value] = float(series.loc[end])
    return saved


def trading_view(frame):
    """Use the same Bucharest delivery day and quarter as the portfolio workbook."""
    ends = delivery_times(frame)
    view = frame.drop(columns=["Data", "Data_UTC", "Interval", "Lookup", "Forecast_origin_UTC"],
                      errors="ignore")
    if "Forecast_origin_UTC" in frame:
        origins = pd.to_datetime(frame["Forecast_origin_UTC"], utc=True, format="mixed")
        view["Forecast_origin"] = origins.dt.tz_convert(LOCAL_TIMEZONE).dt.strftime("%Y-%m-%d %H:%M %Z")
    view = view.rename(columns={"Forecast_origin": "Forecast origin (Bucharest)"})
    view.insert(0, "Delivery day", delivery_days(ends).date)
    view.insert(1, "Interval", delivery_intervals(ends))
    view.insert(2, "Delivery end", ends.strftime("%H:%M %Z"))
    return view


def _label_portfolio(result, ends, minutes):
    """Keep local and UTC ends. The Trade workbook looks up Bucharest intervals."""
    intervals = delivery_intervals(ends, minutes)
    result.insert(0, "Data", ends.tz_localize(None))
    result.insert(1, "Interval", intervals)
    result["Data_UTC"] = utc_strings(ends)
    result["Lookup"] = delivery_days(ends).strftime("%d.%m.%Y") + intervals.astype(str)
    return result.reset_index(drop=True)


def build_quarter_hourly_portfolio(enabled_corrections, *, snapshot=None):
    baselines = {}
    weather_paths = {}
    for suffix, directory, filename, location in ASSET_FILES:
        path = Path(directory) / f"Results_Production_{filename}_xgb_15min.xlsx"
        frame = pd.read_excel(path)
        series = _series(frame, "Prediction", suffix)
        if series.empty:
            raise ValueError(f"{suffix} has no base forecast rows.")
        baselines[suffix] = series
        weather_paths[suffix] = Path(directory) / "Solcast" / f"{location}_15min.csv"

    start = max(series.index.min() for series in baselines.values())
    end = min(series.index.max() for series in baselines.values())
    if start > end:
        raise ValueError("Asset forecasts have no common delivery horizon. Refresh the portfolio forecasts.")
    # Sequential weather requests can straddle one quarter boundary. Larger
    # differences indicate a stale/truncated file, not a shorter portfolio.
    if (start - min(series.index.min() for series in baselines.values()) > pd.Timedelta(minutes=15)
            or max(series.index.max() for series in baselines.values()) - end > pd.Timedelta(minutes=15)):
        raise ValueError("Asset forecasts have inconsistent delivery horizons. Refresh the portfolio forecasts.")
    targets = pd.date_range(start, end, freq="15min")
    result = pd.DataFrame(index=targets)
    for suffix, series in baselines.items():
        result[f"Prediction_{suffix}"] = _align_baseline(series, targets, weather_paths[suffix], suffix)
    # The quarter ending at the switch midnight still belongs to the prior day.
    before_switch = targets <= RENEWABLE_ENERGY_HOLDING_START.tz_localize("Europe/Bucharest")
    if (~before_switch).any():
        result["Prediction_Renewable_Energy_Holding"] = (
            result["Prediction_Elnet"] * RENEWABLE_ENERGY_HOLDING_SCALE
        ).where(~before_switch, 0.0)
    result["Prediction_Incuba"] = result["Prediction_Adrem"] * ADREM_TO_INCUBA_SCALE

    for asset, (suffix, path) in CORRECTIONS.items():
        column = f"Prediction_{suffix}"
        if column not in result:
            continue
        if snapshot is not None:
            # Even an empty publication must never pick up yesterday's correction file.
            if path not in snapshot.energy:
                continue
            values = snapshot.energy[path].reindex(targets)
        else:
            if not enabled_corrections.get(asset, False) or not path.is_file():
                continue
            corrected = pd.read_excel(path)
            if corrected.empty:
                continue
            values = _series(corrected, "Prediction_ID", suffix).reindex(targets)
        if asset == "renewable_energy_holding":
            values = values.where(~before_switch)
        result[column] = values.combine_first(result[column])

    column = "Prediction_Renewable_Energy_Holding"
    if column in result:
        values = result.pop(column)
        result.insert(result.columns.get_loc("Prediction_Anto") + 1, column, values)

    # Preserve the established order of derived/new assets before Lookup.
    for suffix in ("Incuba", "Start_Fotovoltaice", "AnaSun", "GCSP", "Natural_Energy_Prod"):
        column = f"Prediction_{suffix}"
        result[column] = result.pop(column)
    return _label_portfolio(result, targets, 15)


def write_portfolio_excel(frame, destination):
    """Export date/interval columns without exposing internal UTC timestamps."""
    exported = frame.drop(columns=["Data_UTC"], errors="ignore").copy()
    exported["Data"] = delivery_days(delivery_times(frame)).date
    exported.to_excel(destination, index=False)


def aggregate_hourly_portfolio(quarters):
    stamps = _timestamps(quarters)
    if stamps.duplicated().any():
        raise ValueError("Cannot aggregate duplicate forecast quarters.")
    columns = [column for column in quarters if column.startswith("Prediction_")]
    values = quarters[columns].apply(pd.to_numeric, errors="raise")
    if not np.isfinite(values.to_numpy(dtype=float)).all() or (values < 0).any().any():
        raise ValueError("Cannot aggregate missing or invalid forecast quarters.")
    values.index = stamps
    # Ends 12:15, 12:30, 12:45 and 13:00 form the hour ending at 13:00.
    groups = values.groupby(values.index.tz_convert("UTC").ceil("h"))
    counts = groups.size()
    # A partial leading/trailing hour is not a complete hourly energy forecast.
    result = groups.sum(min_count=4).loc[counts == 4].copy()
    hours = result.index.tz_convert("Europe/Bucharest")
    return _label_portfolio(result, hours, 60)

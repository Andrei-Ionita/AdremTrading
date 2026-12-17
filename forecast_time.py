"""Delivery-time identity shared by forecast generation, correction and export."""
import numpy as np
import pandas as pd

LOCAL_TIMEZONE = "Europe/Bucharest"
UTC_COLUMN = "Data_UTC"
QUARTER = pd.Timedelta(minutes=15)


def utc_strings(values):
    return pd.DatetimeIndex(values).tz_convert("UTC").strftime("%Y-%m-%dT%H:%M:%SZ")


def solcast_times(values):
    stamps = pd.to_datetime(values, errors="raise", utc=True, format="mixed")
    if stamps.isna().any() or stamps.duplicated().any():
        raise ValueError("Solcast timestamps must be present and unique.")
    return stamps.dt.tz_convert(LOCAL_TIMEZONE)


def delivery_times(frame):
    """Read explicit UTC identity, retaining compatibility with older local files."""
    local = pd.to_datetime(frame["Data"], errors="raise", format="mixed")
    if local.isna().any():
        raise ValueError("Forecast contains invalid Data timestamps.")
    if UTC_COLUMN in frame:
        stamps = pd.DatetimeIndex(pd.to_datetime(
            frame[UTC_COLUMN], errors="raise", utc=True, format="mixed"
        )).tz_convert(LOCAL_TIMEZONE)
        displayed = pd.DatetimeIndex(local)
        if displayed.tz is not None:
            displayed = displayed.tz_convert(LOCAL_TIMEZONE).tz_localize(None)
        if stamps.isna().any() or not stamps.tz_localize(None).equals(displayed):
            raise ValueError("Forecast Data and Data_UTC timestamps disagree.")
        return stamps
    stamps = pd.DatetimeIndex(local)
    if stamps.tz is not None:
        return stamps.tz_convert(LOCAL_TIMEZONE)
    # Only infer a repeated hour when both folds appear in chronological order.
    # An isolated ambiguous timestamp or a nonexistent spring hour still fails.
    try:
        return stamps.tz_localize(LOCAL_TIMEZONE, ambiguous="infer", nonexistent="raise")
    except Exception as exc:
        raise ValueError("Forecast contains ambiguous or nonexistent local timestamps; regenerate with Data_UTC.") from exc


def round_delivery(timestamp, method):
    return getattr(timestamp.tz_convert("UTC"), method)("15min").tz_convert(LOCAL_TIMEZONE)


def local_day_end(timestamp):
    """End of the final quarter of the delivery day, including on DST days."""
    return timestamp.normalize() + pd.DateOffset(days=1)


def delivery_days(period_ends):
    """Midnight closes the preceding delivery day. Keep each actual end intact."""
    ends = pd.DatetimeIndex(period_ends)
    return (ends - pd.Timedelta(seconds=1)).normalize()


def delivery_intervals(period_ends, minutes=15):
    """Count completed periods since local midnight in the supplied timezone."""
    ends = pd.DatetimeIndex(period_ends)
    elapsed = ends - delivery_days(ends)
    period = pd.Timedelta(minutes=minutes)
    if (elapsed % period != pd.Timedelta(0)).any():
        raise ValueError(f"Delivery ends must fall on {minutes}-minute boundaries.")
    return (elapsed // period).astype(int)


def label_site_forecast(frame, ends, model_data=None):
    """Apply delivery labels after prediction, preserving the trained clock for inference."""
    ends = pd.DatetimeIndex(ends).tz_convert(LOCAL_TIMEZONE)
    intervals = delivery_intervals(ends)
    frame["Interval"] = intervals
    frame["Lookup"] = delivery_days(ends).strftime("%d.%m.%Y") + intervals.astype(str)
    frame["Data_UTC"] = utc_strings(ends)
    if model_data is not None:
        model_data["Interval"] = intervals
        model_data["Data_UTC"] = frame["Data_UTC"].to_numpy()


def correction_ends(origin, target_start=None):
    """Internal forecasts use ends. Never correct a delivery already in progress."""
    first_start = origin
    if target_start is not None:
        first_start = max(origin, round_delivery(target_start, "ceil"))
    return pd.date_range(first_start + QUARTER, local_day_end(origin), freq=QUARTER)


def baseline_intervals(frame, ends, label):
    """Read delivery ends and support older workbooks carrying model feature numbers."""
    intervals = pd.to_numeric(frame["Interval"], errors="coerce").to_numpy(dtype=float)
    clock = ends.hour * 4 + ends.minute // 15 + 1
    if not (np.array_equal(intervals, delivery_intervals(ends)) or np.array_equal(intervals, clock) or
            (UTC_COLUMN in frame and np.array_equal(intervals, baseline_sequence(ends)))):
        raise ValueError(f"{label} Interval values do not match their timestamps.")
    return intervals.astype(int)


def correction_baseline(frame, origin, targets, *, scale, cap, label, saved_reference=None):
    """Validate one completed quarter and all eligible future ends on the same scale."""
    missing = sorted({"Data", "Interval", "Prediction"} - set(frame))
    if missing:
        raise ValueError(f"{label} is missing columns: " + ", ".join(missing))
    dates = pd.to_datetime(frame["Data"], errors="coerce", format="mixed")
    if dates.isna().any():
        raise ValueError(f"{label} contains invalid Data timestamps.")
    if dates.dt.tz is not None:
        dates = dates.dt.tz_convert(LOCAL_TIMEZONE).dt.tz_localize(None)
    # Limit legacy fold inference to the relevant day, including the midnight end.
    day = dates.between(origin.normalize().tz_localize(None), local_day_end(origin).tz_localize(None))
    selected = frame.loc[day].copy()
    selected.index = delivery_times(selected)
    needed = targets.insert(0, origin)
    selected = selected.loc[selected.index.isin(needed)]
    if selected.index.has_duplicates:
        raise ValueError(f"{label} has duplicate rows for the same interval.")
    use_saved = origin not in selected.index
    if use_saved and saved_reference is None:
        raise ValueError(f"{label} is missing the completed quarter ending {origin}.")
    expected = targets if use_saved else needed
    selected = selected.reindex(expected)
    absent = selected["Data"].isna()
    if absent.any():
        raise ValueError(f"{label} is missing {absent.sum()} required intervals, "
                         f"starting at {expected[absent][0]}.")
    baseline_intervals(selected, expected, label)
    values = pd.to_numeric(selected["Prediction"], errors="coerce").to_numpy(dtype=float)
    if use_saved:
        values = np.insert(values, 0, saved_reference)
    if not np.isfinite(values).all() or (values < 0).any():
        raise ValueError(f"{label} contains negative, NaN or infinite predictions.")
    if not np.isfinite(scale) or scale < 0:
        raise ValueError(f"{label} scale must be finite and non-negative.")
    values = values * scale
    if cap is not None:
        values = np.minimum(values, cap)
    baseline = pd.DataFrame({"Interval": delivery_intervals(targets),
                             "Prediction_DAM": values[1:]}, index=targets)
    return float(values[0]), baseline


def baseline_sequence(stamps, minutes=15):
    """Legacy sequential baseline labels. Portfolio keys use delivery_intervals."""
    stamps = pd.DatetimeIndex(stamps)
    return ((stamps - stamps.normalize()) / pd.Timedelta(minutes=minutes)).astype(int) + 1

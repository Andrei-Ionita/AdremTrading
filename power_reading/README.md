# Power reading module

This package moves the live portal readers into `AdremTrading` without coupling
them to Streamlit, Excel, or the forecast models.

```python
from power_reading import read_asset

reading = read_asset("incuba")
previous_power_mw = reading.pv_mw
```

All returned power fields are normalized to MW. Credentials and portal settings
use the same environment variable names as the original reader application.

Local smoke test:

```powershell
python -m power_reading.read_power_once incuba
```

Railway must have the corresponding credential variables configured. Browser
profiles are written below `POWER_READING_PROFILE_DIR` (default:
`.playwright_profiles`). SNK uses a private IP and requires Railway network access
to that endpoint; Windows-only SCADA window capture is not available on Railway.

## Natural Energy Prod / Sunlog

`natural_energy_prod` reads Sunlog's plant-total `plantEssentialMetrics.activePower`
in kW for plant ID `45`, `PV Uzuno`, then normalizes it to MW. It uses the
measurement's UTC timestamp, not login/collection time. Inverter bars, daily
production and power-limit setpoints are not used as live power.

Configure `NATURAL_ENERGY_PROD_USERNAME` and `NATURAL_ENERGY_PROD_PASSWORD` on
the Railway `power-reader` service. Optional plant overrides are
`NATURAL_ENERGY_PROD_PLANT_ID` and `NATURAL_ENERGY_PROD_PLANT_NAME`; both must
match the authenticated plant list. The URL must be `https://sunlog.io/`, not
an expiring OIDC authorization link. Sessions remain in memory; no browser
profile or token is persisted. Errors exclude authentication URLs and secrets.

Deploy the reader and application code together, then add `natural_energy_prod`
to the existing `POWER_READING_ASSETS` list. Staging credentials alone does not
activate collection. Allow a complete quarter of regular samples before
expecting a correction. Null/invalid power, measurements older than 7.5 minutes,
and future-dated measurements fail explicitly; fresh zero measurements are valid.

Corrections use Natural Energy Prod's own generated model forecast and the shared
completed-quarter integration, reference matching, decay and export logic.
The model's fresh weather uses coordinates `44.138603, 26.056784`. There is no
50-percent shortfall exclusion and no invented capacity cap for this plant.

## FusionSolar Session Recovery

Elnet and Horeco reuse authenticated browser state before attempting a login.
Browser state includes cookies, local storage, and tab-level session storage.
Complete snapshots reopen the authenticated plant directly; older snapshots
without tab state use the regional SSO entry point. State is saved only after
the requested plant list or overview is ready, not merely after a URL change.
State is encrypted with Fernet using an account-bound Scrypt key derived from
the existing portal credentials, and stored in `fusion_solar_sessions` in the
configured PostgreSQL database. Without a database it is stored encrypted in
the asset's ignored browser-profile directory. Password rotation invalidates
the saved state. No portal credentials or session tokens belong in Git or logs.

When FusionSolar requires CAPTCHA or a verification code, collection fails
explicitly without trying to bypass the challenge. An operator can authenticate
the Railway reader using the loopback-only, SSH-protected recovery page:

```powershell
python -B scripts/fusionsolar_reauthenticate.py --ssh-target <reader-service-instance>@ssh.railway.com
```

Add `--verify-only` to test both saved sessions in fresh browsers without
submitting credentials. This reports only power, timestamp, and safe status fields.

The helper uses existing credentials inside Railway, masks them in the page,
and requires the operator to enter the verification code. It temporarily
registers an SSH key and revokes it when finished. It does not deploy code or
write production power samples. After authentication, verify at least one full
completed quarter of regular reader samples before claiming correction is
restored. Missing samples still retain the unadjusted forecast.

## Production Collection and Correction

The `power-reader` Railway service runs `python -m power_reading.worker` and
stores live readings in PostgreSQL. Its default collection interval is 180
seconds. The web service reads the latest completed 15-minute interval from
that database when a forecast correction is requested. Missing or insufficient
samples retain the base forecast and produce a warning.

Corrections compare measured energy with the forecast for the same completed
quarter. The residual applies only to deliveries that have yet to start,
with a two-hour decay half-life. A missing reference retains the base forecast.
Elnet uses the FusionSolar plant-list Current Power in kW. The reader rejects
missing table values and the correction skips quarters containing older
overview readings. Elnet, Horeco and HNG use their generated base forecast
files. The portfolio joins quarters by delivery end. Each hourly total sums
four complete quarters after applying eligible corrections.

The source-specific interval API is also available for diagnostics:

```python
from power_reading import read_interval_energy

energy_mwh = read_interval_energy("hng", start=interval_start, end=interval_end)
```

Direct portal intervals are cached for 15 minutes. This API is separate from
the production correction path that integrates stored worker samples.

`read_asset()` remains available as a manual diagnostic for a current power
snapshot. It is not used to calculate production energy for forecast correction.

For direct interval diagnostics, ADC combines the portal's `15M AVG` and live
power; Ulmeni uses FusionSolar's historical interval API. In production, both
use stored samples from the completed interval. Stale readings are never
carried forward to replace a missing interval.

Ulmeni no longer uses WinCC, which is disconnected from its PLC. Configure
`ULMENI_FUSIONSOLAR_USERNAME`, `ULMENI_FUSIONSOLAR_PASSWORD`, and the exact
`ULMENI_FUSIONSOLAR_PLANT_NAME` (default `CEF OLTENITA 1`) in the reader's Railway variables. Optional URL
and region overrides use the same prefix. Legacy `ULMENI_URL`, login and HTTP
credentials are ignored; there is no WinCC fallback. The reader requires the
selected plant's overview Active power, converts kW to MW, and retains the `ulmeni`
database key. Missing active power is an error, not a zero-production sample.

Use `scripts/fusionsolar_reauthenticate.py --assets ulmeni --ssh-target ...`
when human verification is required, then repeat with `--verify-only` to test
the encrypted saved session. Set `ULMENI_ENABLED=true` only after live validation.
The forecast cap (4.35 MW) and correction decay are unchanged. The portfolio-wide
50% downward-gap guardrail has been removed: valid production below half the
forecast now receives the same decaying correction as other measurements.
Negative FusionSolar generation is rejected, not interpreted as grid import.

Start Fotovoltaice uses its own `rs_xgb_start_fotovoltaice_prod_15min_1026.pkl`
model and Borcea weather at latitude `44.331569`, longitude `27.746911`, not a
scaled Ulmeni forecast. Optional `START_FOTOVOLTAICE_LATITUDE` and
`START_FOTOVOLTAICE_LONGITUDE` environment variables override these coordinates. Its existing
ADC `start_fotovoltaice` readings still correct the independently generated
baseline; the 0.996 MW capacity bound and correction decay remain unchanged.

## Trading Desk Forecast

The trading dashboard compares the newest production forecast with what is notified on
the quarter-hours still open for intraday trading. It reads the table `desk_forecast`.

- "Forecast Portfolio" in the web app saves each corrected plant's base forecast and
  target radiation to `desk_forecast_base` (`desk_forecast.publish_base`). The base files
  live in the web container, which the worker cannot see.
- The worker applies the unchanged meter correction to that saved base every two
  minutes and upserts `desk_forecast` (`desk_forecast.publish_corrections`): per plant and
  delivery end, `baseline_mw` and `corrected_mw` (average MW, MWh x 4). A plant whose
  correction cannot be made keeps its base forecast, with the reason in `note`.
- Rows are keyed by the delivery end as an instant. No interval number is shared.
- `DESK_FORECAST_ENABLED=0` switches the publisher off;
  `DESK_FORECAST_INTERVAL_SECONDS` changes its cadence (default 120).
- The dashboard needs a read-only login with `SELECT` on `desk_forecast` only.

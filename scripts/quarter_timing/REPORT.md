# AdremTrading forecast quarter alignment

**Fixed locally on 15 December 2026.** Forecasts retain their delivery ends.
The app counts completed periods since midnight. Meter corrections compare the
completed quarter with its own forecast. Trained features and the trading
workbook remain unchanged. Regenerate both downloads after deployment.
Existing exports and database history retain their original labels.

## Production and replay check on 15 December

The read-only check covered the AdremTrading reader, the Power Reading
database used by bmflow, the saved web forecasts and the bmflow P&L rows.
The deployed files still showed the old behavior at 11:55 CET. The
following results distinguish those files from the local replay.

### Meter records

From 4 December through 14:45 CET on 15 December, 10,184 comparable
bmflow records for 13 metered portfolio members matched the Power Reading
database exactly. Group samples by their CET quarter, require at least
three active-power samples, average MW, floor at zero and round to four
decimals. The comparison covers stored dates with eligible samples.
It excludes workbook fallbacks and does not establish settlement accuracy.

AdremTrading separately integrates irregular MW samples to MWh and
holds the nearest in-quarter reading at each edge. Of 68,292 samples
examined from 25 November onward, none had a duplicate asset/timestamp
or nonfinite power. On 15 December, 429 of 434 site quarters from
07:00 through 14:45 CET passed coverage and validity checks. Astro missed
two and Imperial three. The two sources need not agree to the last decimal.

**Elnet** showed a persistent difference in magnitude. Across 11 complete
days from 4–14 December, the FusionSolar daily yield counter totaled
51.790 MWh. Trapezoidal integration of the desk feed gave 51.794 MWh,
or 51.782 MWh using only plant-table samples. AdremTrading's overview
field gave 74.749 MWh, 44.3% high. The local reader requires the Elnet
plant row and its Current Power field in kW. An unavailable value or a
quarter containing old overview samples leaves the baseline in place.
The portal parser was tested with local HTML. Live collection with the
changed reader still needs verification after deployment.

### Forecast and correction

* The 22 trained generators reproduced all 14,806 stored forecast values
  from the saved 15-minute weather rows. This checks reproducibility,
  not forecast accuracy.
* At 11:55 CET all 14 saved meter inputs matched the completed quarter
  ending 11:45 (Q47). The freshly generated forecasts began at 12:00
  (Q48). Production used Q48 as the reference and assigned its resulting
  value to Q49. All 616 saved correction rows carried the extra quarter.
  Without a prior Q47 forecast the local replay skipped all 14 corrections.
* For 11 successive origins Q49–Q59, replaying at each boundary and five
  minutes later gave 308 site runs. Independent checks of references,
  eligible ends, decay, darkness and caps matched all 11,550 targets.
  The arithmetic check used the recorded inputs before rejecting the
  unreliable Elnet source.
* At 12:20 CET, Q49 ended at 12:15, Q50 was underway, and Q51 ended
  at 12:45. Necaluxan's Q49 meter was 0.283664 MWh against 0.851 MWh.
  Applying the 0.9170 weight to that residual changed Q51 from 0.775
  to 0.255 MWh. A separate replay using Elnet plant-table readings at
  their collection times changed its Q51 result from 0.053 to 0.034 MWh.
  All other sites were unchanged in both downloads.

The separate bmflow asset-watch calculation at commit `331ba68` uses the
last three finished quarters. At 12:20 it used Q47–Q49 and computed
estimates starting with the already-running Q50. Its first tradable
quarter was Q55. This is separate from the AdremTrading workbook export.
The desk retains final uploads. On 15 December the stored Q49–Q52
allocations differed from the 11:55 export for all 13 compared sites,
so that file cannot establish what the desk used for those intervals.

## Delivery-end convention

On a regular winter day, 12:00–12:15 CET ends at 12:15 CET, trading
interval **49**. The same instant is 11:15 UTC and 13:15 Bucharest.
The trading workbook adds four quarters to select Bucharest key **53**.
The forecast dashboard and both portfolio exports use Bucharest time
(EET/EEST). Solcast period ends convert to Bucharest time on input.
UTC timestamps distinguish repeated local times when the clocks change.

The first quarter ends at 00:15. An end at 00:00 closes the preceding
delivery day. Count elapsed quarters in the relevant timezone to handle
92, 96 or 100 quarters on clock-change and regular days.

## Which side introduces the offset?

AdremTrading passed the end of the weather period to a start-based market
interval calculation. The trading workbook requests the correct Bucharest
delivery quarter during the day, but that key contained the previous quarter's
forecast. The P&L reader then keeps the uploaded interval.
All 21,216 metered-member rows match the same-quarter uploaded intraday
forecast adjusted for availability within 0.00005 MW. Of 6,386 comparisons
in each direction where both neighboring forecasts were positive and
differed by more than 0.001 MW, zero matched the adjacent value instead.
This rules out a reader shift on these rows. The inspected 24 November
workbook establishes the consumer convention. Later workbooks were unavailable.

## Direct export check

[The offline trace](trace_export.py) sent synthetic weather through all 22
active generators, replacing trained models with a predictor that returns
distinct energy markers. The shared export produced 24 columns including
the two derived sites. The 12:15 CET marker appeared under Bucharest quarter
53 on both the dashboard and the Excel round trip. A separate
marker ending at 12:15 Bucharest kept model feature 50 and exported under
Bucharest quarter 49, trading quarter 45.

The hourly download groups quarters by the hour they complete. The hour
ending at 13:00 includes the ends 12:15, 12:30, 12:45 and 13:00. In the synthetic
Necaluxan example this changed the noon total from 0.210 to 0.360 MWh.
All individual prediction values were identical in both runs.

The export joins forecasts and corrections by their original end time.
The local and UTC timestamps stay unchanged. The trace checks year
rollover and both clock changes. The downstream workbook's same-date lookup
across the CET/Bucharest midnight boundary remains a separate check.

An offline replay used the 22 trained generators, cached weather and the
14 archived meter totals for the quarter ending 4 December at 13:45
Bucharest. Constant-power samples reproduced each total for the reader.
At 13:45:52 the first eligible delivery ended at 14:15. All corrected
values matched their exported ends. The portfolio had 24 columns, 673
quarters and 168 complete hours. UTC keys were unique. This checks timing
without reconstructing the exact forecasts seen by the desk.

## What reproduced

The bmflow reader has 17 dates from 25 November through 14 December, missing
26 November and 5–6 December. Thirteen EA members have readings. Exclude
standalone books, the EA total, unmetered plants, and assumed production.
Sum MW over the same metered members on both sides before taking absolute
error. The panel can vary each quarter. Use 06:00–17:00 CET, including zeros.

| Stored intraday forecast | Portfolio MAE | Change | Better days |
|---|---:|---:|---:|
| Original | 2.419 MW | — | — |
| 15 min earlier | 2.097 MW | −13.3% | 15/17 |
| 30 min earlier | 2.138 MW | −11.6% | 12/17 |
| 15 min later | 3.002 MW | +24.1% | 0/17 |

The first comparison has 607 paired quarters. Its 95% paired-day bootstrap
interval is −19.1% to −7.9%. With all 13 meters present it gives −11.5%
(289 quarters), with a fixed nine-site subset −11.2%, and without Necaluxan
−13.8%. From 4 December onward it gives −12.4% on 390 quarters, winning 8/9
days. Day-ahead forecasts separately improve 9.7% across all dates.

Using the physical quarter midpoint weighted by generation, the portfolio
centers at 11:07 metered and 11:28 forecast. Forecast minus meter averages
−1.68 MW from 07:00 to 11:00 and +2.02 MW from 12:00 to 16:00 CET.
These are pooled averages. They do not establish independence from weather.

| Site | Median daily lag | Late days | MAE change after advancing 15 min |
|---|---:|---:|---:|
| Necaluxan | +20 min | 10/11 | −8.9% |
| Elnet | +35 min | 10/11 | −12.3% |
| HNG | +28 min | 9/11 | −4.3% |
| AnaSun | +16 min | 10/11 | −5.2% |
| Astro | −47 min | 0/10 | −4.0% |
| Imperial | −57 min | 0/7 | +1.2% |
| Incuba | −27 min | 1/9 | +6.7% |

Daily site centers require 28 of 36 readings from 07:00 to 16:00 and
positive total energy on both sides. MAE uses all available daylight pairs.
A center difference can also reflect outages, asymmetric shading and gaps.

## Trace of the one-quarter discrepancy

1. [Solcast](https://www.solcast.com/blog/evaluating-accuracy-satellite-irradiance)
   labels period averages by their end. AdremTrading preserves that timestamp
   in [ml.py](../../ml.py) and [portfolio_export.py](../../portfolio_export.py).
   The old lookup added one to the number of completed quarters. The fixed
   lookup uses the count directly while preserving the model clock.
2. The local 24 November ID Trade workbook, sheet Trades, uses the same date
   and CET quarter plus four in all 1,728 intraday links to Forecast_15min.
   Example C47/D47 gives quarter 45 covering 11:00–11:15 CET. I47 and CT47
   select key 49 (ending at 12:15 Bucharest), then multiply MWh by four for
   MW. The app previously assigned key **50**.
   The corrected export assigns **49**.
3. [source_key](mapping.py) reproduces the legacy file's extra quarter
   for diagnosis only. The current export uses the delivery end directly.
4. A fingerprint against the repository export on 1 December matches
   366/431 positive day-ahead cells at plus four versus six each at plus
   three and plus five (07:00–16:00, tolerance 0.00006 MW). Only 15/430
   positive intraday cells match at plus four. The repository file cannot
   authenticate the final intraday versions for those days.

At noon the Necaluxan meter and noon-end forecast both held 0.050 MWh.
Comparing with the 12:15-end forecast of 0.100 MWh created a false
−0.050 MWh residual. The trace now verifies zero residual across all 14
correction paths when forecast and meter agree.

A refresh keeps prior forecasts for matching quarter ends in the session
if the source file predates delivery. If no matching reference exists,
the app warns and keeps the uncorrected forecast for that site. Only
deliveries that have yet to start are eligible, including the final quarter
ending at the following midnight.
The bmflow ratio correction analyzed below operates downstream.

## The meter series changes on 4 December

Compare each bmflow reading with AdremTrading telemetry integrated over
the same physical quarter and its neighbors. The best match changes on
every one of the eight earlier days versus all nine later days.

| Period | Site quarters | Previous | Same | Following |
|---|---:|---:|---:|---:|
| Through 3 Dec | 2,142 | 0.216 MW | 0.130 MW | **0.045 MW** |
| From 4 Dec | 3,961 | 0.182 MW | **0.041 MW** | 0.195 MW |

This coincides with webus P&L commit `4e000f7` adding direct samples in
CET start-labelled buckets. Workbook readings remain a fallback. The table
compares two integrations, neither settlement grade. A particular row's
source cannot be recovered from the meter flag alone. Replacing the meter
series with shadow telemetry on its own available panel reduces the shift
gain to 7.5% (95% interval from 14.8% better to 1.7% worse).

## Does the additional ratio correction help?

Used bmflow `fix/data-audit` commit `331ba68`, function
`services.asset_watch.correct_forecast`, with site limits, the last three
finished quarters, at least two usable points, 0.85 decay and collapse logic.
Score each origin/target pair with at least one active metered site. Include
unchanged sites in the sum. The first open target is h=6 because its start
is 75 minutes after the last completed boundary. Negative changes are better.

| Target endpoints | Screenshot | 17 dates | From 4 Dec | Later 95% interval |
|---|---:|---:|---:|---:|
| h=2–5, closed | −8% | −19.2% | −14.3% | −25.9% to −1.9% |
| h=6–9, first open hour | +11% | −1.0% | +5.7% | −6.8% to +17.9% |
| h=10–13, second | +14% | +1.9% | +8.6% | −0.9% to +17.2% |
| h=14–21, third and fourth | +2% | −6.5% | −3.5% | −12.2% to +3.6% |

The screenshot's exact per-hour numbers and 16-day selection did not
reproduce. Earlier readings favor correction by 17.9% and 17.4% in the
first two open hours. Misaligned readings may give the correction an
artificial lead. On later dates it wins only 3/9 and 2/9 days. After moving
the forecast earlier and recomputing the correction, the additional ratio
step still increases later first- and second-hour errors by 8.6% and 11.4%.
No clear evidence supports adding the ratio to open-hour decisions.

## Accuracy limits and independent check

Use only paired baseline versions captured before the cutoff, at most
24 hours old at delivery end, with eight or more measured sites. Across
28 October–November dates, advancing the baseline worsened MAE by 3.1%
at 90 minutes before delivery (1,201 quarters, 95% interval −2.9% to
+10.2%) and 2.4% at 150 minutes. This tests a different forecast stream
and period. It rules out assuming a universal gain from relabelling.

The desk tables retain final forecasts and readings. Later workbook edits
and reading arrival times are unknown. All intervals here are exploratory
paired-day resamples with 10,000 draws, seed 20261215. For further statistical corrections,
capture the source end, booked start, issue time, first meter receipt and
fallback source. Compare unchanged, converted, and converted-plus-ratio
forecasts on identical open quarters for at least 20 fresh days. Require
a positive paired-day lower skill bound, at least 5% MAE gain and no worse
95th percentile absolute error before promoting a variant.

## Reproduction

Run `python -B scripts/quarter_timing/trace_export.py` from the repository root
with app dependencies installed. This diagnostic uses a temporary directory
and in-memory downloads. It needs no database, weather API or desk workbook.
Its assertions verify the corrected export and meter reference.

Run in this directory with Python, pandas, NumPy and openpyxl. The private
snapshots and per-quarter diagnostics are ignored. `bmflow.py` and
`capture.py` are one-time read-only exports for missing inputs, requiring
authorized Railway access and the local intraday shadow helper. The
replay checks hashes and needs the original bmflow audit worktree in the
user home directory. The mapping fingerprint uses the repository workbook.

```powershell
python -B replay.py
python -B validate.py
python -B mapping.py
python -B -m unittest discover
```

"""Read Sunlog's plant-total active power, not inverter bars or limit setpoints."""
from __future__ import annotations

import json
import math
import time
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlsplit

import requests
from playwright.sync_api import sync_playwright

from .fusionsolar_scraper import PowerSnapshot


class SunlogReadingError(RuntimeError):
    """Credential-free errors suitable for the collection log."""


def select_plant(plants, plant_name: str, plant_id: str) -> dict:
    if not isinstance(plants, list):
        raise SunlogReadingError("Sunlog did not return a plant list.")
    matches = [p for p in plants if isinstance(p, dict)
               and p.get("id") == plant_id and p.get("name") == plant_name]
    if len(matches) != 1:
        raise SunlogReadingError("Sunlog configured plant ID and name did not match uniquely.")
    return matches[0]


def snapshot_from_metrics(payload, plant_id: str, *, now=None) -> PowerSnapshot:
    metrics = payload.get("plantEssentialMetrics") if isinstance(payload, dict) else None
    if not isinstance(metrics, dict) or metrics.get("plantId") != plant_id:
        raise SunlogReadingError("Sunlog plant telemetry is missing or belongs to another plant.")
    value = metrics.get("activePower")
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise SunlogReadingError("Sunlog plant active power is missing or invalid.")
    stamp = metrics.get("timestamp")
    try:
        observed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        if observed.tzinfo is None or observed.utcoffset() is None:
            raise ValueError
        observed = observed.astimezone(timezone.utc)
    except (AttributeError, TypeError, ValueError):
        raise SunlogReadingError("Sunlog measurement timestamp is missing or not timezone-aware.") from None
    now = now or datetime.now(timezone.utc)
    age = (now - observed).total_seconds()
    if age < -120 or age > 450:
        raise SunlogReadingError("Sunlog measurement is stale or future-dated.")
    return PowerSnapshot(
        pv_kw=float(value), load_kw=None, grid_kw=None,
        timestamp_utc=observed.isoformat(), source="sunlog-active-power",
        raw_excerpt=f"plant_id={plant_id}; active_power_kw={value}; measured_at={observed.isoformat()}",
    )


def first_metrics_event(lines, *, deadline: float) -> dict:
    """Bound the initial SSE event; never accumulate a full day of telemetry."""
    parts = []
    size = 0
    for line in lines:
        if time.monotonic() > deadline:
            break
        if isinstance(line, bytes):
            line = line.decode("utf-8")
        size += len(line)
        if size > 65536:
            raise SunlogReadingError("Sunlog live telemetry exceeded the expected size.")
        if line.startswith("data:"):
            parts.append(line[5:].lstrip(" "))
        elif not line and parts:
            try:
                result = json.loads("\n".join(parts))
            except (TypeError, ValueError):
                raise SunlogReadingError("Sunlog live telemetry was not valid JSON.") from None
            if isinstance(result, dict) and "plantEssentialMetrics" in result:
                return result
            parts.clear()
    raise SunlogReadingError("Sunlog did not publish a complete plant measurement in time.")


class SunlogScraper:
    def __init__(self, *, target_url="https://sunlog.io/", username=None, password=None,
                 plant_name="PV Uzuno", plant_id="45", headless=True):
        self.target_url = target_url
        self.username = username
        self.password = password
        self.plant_name = plant_name
        self.plant_id = str(plant_id)
        self.headless = headless

    def scrape_once(self) -> PowerSnapshot:
        if not self.username or not self.password:
            raise SunlogReadingError("Sunlog credentials are missing.")
        # A fresh OIDC flow avoids replaying expiring state/nonce URLs or saving tokens to disk.
        if self.target_url.rstrip("/") != "https://sunlog.io":
            raise SunlogReadingError("Sunlog URL must be https://sunlog.io/.")
        if not self.plant_id.isdecimal():
            raise SunlogReadingError("Sunlog plant ID must be numeric.")
        stage = "login"
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=self.headless, timeout=30000)
                try:
                    page = browser.new_page()
                    page.set_default_timeout(30000)
                    plants = []
                    streams = []

                    def response_seen(response):
                        url = urlsplit(response.url)
                        if url.scheme == "https" and url.netloc == "sunlog.io" and url.path == "/api/plants":
                            if response.status == 200:
                                try:
                                    plants.append(response.json())
                                except Exception:
                                    pass

                    def request_seen(request):
                        url = urlsplit(request.url)
                        if (url.scheme == "https" and url.netloc == "sunlog.io"
                                and url.path == "/api/pv-plant-metrics" and request.method == "GET"
                                and parse_qs(url.query).get("plantId") == [self.plant_id]):
                            streams.append(request)

                    page.on("response", response_seen)
                    page.on("request", request_seen)
                    page.goto(self.target_url, wait_until="domcontentloaded", timeout=30000)
                    page.locator("#username").fill(self.username)
                    page.locator("#password").fill(self.password)
                    page.locator("#kc-login").click()
                    deadline = time.monotonic() + 30
                    while not plants and time.monotonic() < deadline:
                        page.wait_for_timeout(200)
                    if not plants:
                        raise SunlogReadingError("Sunlog login did not reach the authenticated plant list.")
                    select_plant(plants[-1], self.plant_name, self.plant_id)
                    stage = "plant selection"
                    if urlsplit(page.url).path != f"/home/{self.plant_id}/overview":
                        page.goto(f"https://sunlog.io/home/{self.plant_id}/overview",
                                  wait_until="domcontentloaded", timeout=30000)
                    deadline = time.monotonic() + 20
                    while not streams and time.monotonic() < deadline:
                        page.wait_for_timeout(200)
                    if not streams:
                        raise SunlogReadingError("Sunlog did not request the configured plant's live telemetry.")
                    request = streams[-1]
                    authorization = request.all_headers().get("authorization", "")
                    if not authorization.startswith("Bearer "):
                        raise SunlogReadingError("Sunlog did not provide an authenticated telemetry session.")
                    stage = "live telemetry"
                    with requests.get(request.url, headers={"Authorization": authorization,
                                      "Accept": "text/event-stream"}, stream=True,
                                      timeout=(10, 10), allow_redirects=False) as response:
                        if response.status_code != 200:
                            raise SunlogReadingError("Sunlog live telemetry request was rejected.")
                        if not response.headers.get("Content-Type", "").startswith("text/event-stream"):
                            raise SunlogReadingError("Sunlog live telemetry response had an unexpected format.")
                        payload = first_metrics_event(response.iter_lines(chunk_size=1),
                                                      deadline=time.monotonic() + 15)
                    return snapshot_from_metrics(payload, self.plant_id)
                finally:
                    browser.close()
        except SunlogReadingError:
            raise
        except Exception:
            # Playwright/HTTP exceptions may contain credentials, tokens or OIDC query strings.
            raise SunlogReadingError(f"Sunlog {stage} failed; retry the reader or check portal access.") from None

from datetime import date, datetime, timedelta, timezone
import threading
from unittest.mock import Mock, patch

from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.core.cache import cache
from bdh_sdk.location import Location
from django.test import TestCase, override_settings, tag
from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait

from weather.forecast import location, place_name
from weather import alerts as wa
from weather.views import build_context

# 2026-01-10 15:20 local in a UTC-8 place.
NOW = datetime(2026, 1, 10, 23, 20, tzinfo=timezone.utc)
OFFSET = -8 * 3600


def payload(aqi=42):
    days = [date(2026, 1, 9) + timedelta(days=i) for i in range(8)]  # starts yesterday: stale cache
    hours = [datetime(2026, 1, 10, 0) + timedelta(hours=i) for i in range(72)]
    return {
        "forecast": {
            "utc_offset_seconds": OFFSET,
            "current": {
                "time": "2026-01-10T15:15", "temperature_2m": 7.2, "apparent_temperature": 4.6,
                "relative_humidity_2m": 81, "is_day": 1, "weather_code": 3, "wind_speed_10m": 16.0,
                "wind_gusts_10m": 32.0, "wind_direction_10m": 200,
            },
            "hourly": {
                "time": [h.strftime("%Y-%m-%dT%H:%M") for h in hours],
                "temperature_2m": [5.0 + (i % 6) for i in range(72)],
                "weather_code": [61] * 72,
                "precipitation_probability": [10 * (i % 10) for i in range(72)],
                "is_day": [1 if 8 <= h.hour < 17 else 0 for h in hours],
            },
            "daily": {
                "time": [d.isoformat() for d in days],
                "weather_code": [3, 3, 61, 0, 71, 2, 45, 95],
                "temperature_2m_max": [9.0, 9.0, 11.0, 13.0, 4.0, 8.0, 10.0, 12.0],
                "temperature_2m_min": [2.0, 3.0, 5.0, 1.0, -2.0, 0.0, 4.0, 6.0],
                "precipitation_probability_max": [0, 35, 80, 5, 60, None, 10, 90],
                "uv_index_max": [1.0, 1.6, 0.8, 3.0, 1.0, 2.0, 2.0, 1.0],
                "sunrise": [f"{d.isoformat()}T07:55" for d in days],
                "sunset": [f"{d.isoformat()}T16:40" for d in days],
            },
        },
        "aqi": aqi,
    }


class BuildContextTests(TestCase):
    def test_metric(self):
        ctx = build_context(payload(), "metric", NOW)
        self.assertTrue(ctx["ok"])
        self.assertEqual((ctx["temp"], ctx["feels_like"], ctx["label"], ctx["wx"]), (7, 5, "Overcast", "clouds"))
        self.assertEqual(ctx["wind"], {"speed": 16, "gusts": 32, "from": "S", "rotation": 20})
        self.assertEqual(ctx["aqi"], {"value": 42, "level": "good", "label": "Good"})
        self.assertEqual((ctx["sunrise"], ctx["sunset"]), ("7:55 AM", "4:40 PM"))

    def test_hours_start_now_and_cover_a_day(self):
        hours = build_context(payload(), "metric", NOW)["hours"]
        self.assertEqual(len(hours), 24)
        self.assertEqual([h["name"] for h in hours[:3]], ["Now", "4 PM", "5 PM"])
        self.assertEqual(hours[9]["name"], "12 AM")
        self.assertEqual(hours[0]["pop"], 50)

    def test_days_drop_stale_yesterday_and_scale_bars_to_the_week(self):
        days = build_context(payload(), "metric", NOW)["days"]
        self.assertEqual([d["name"] for d in days], ["Today", "Sun", "Mon", "Tue", "Wed", "Thu", "Fri"])
        self.assertEqual(days[0]["date"], "Jan 10")
        self.assertEqual(days[4]["pop"], 0)
        # Week runs -2..13 °C: Tue (-2..4) starts at the left edge, Mon tops out at 100%.
        self.assertEqual((days[3]["left"], days[3]["width"]), ("0.0", "40.0"))
        self.assertEqual(float(days[2]["left"]) + float(days[2]["width"]), 100.0)

    def test_imperial(self):
        ctx = build_context(payload(), "imperial", NOW)
        self.assertEqual((ctx["temp"], ctx["wind"]["speed"], ctx["u"].temp, ctx["u"].speed), (45, 10, "°F", "mph"))
        self.assertEqual((ctx["days"][0]["high"], ctx["days"][0]["low"]), (48, 37))

    def test_after_sunset_shows_tomorrows_sunrise(self):
        ctx = build_context(payload(), "metric", NOW + timedelta(hours=2))
        self.assertEqual(ctx["sunrise"], "7:55 AM")
        self.assertEqual(ctx["sunset"], "4:40 PM")  # tomorrow's

    def test_aqi_levels_and_missing(self):
        for value, level in ((80, "moderate"), (120, "usg"), (180, "bad")):
            self.assertEqual(build_context(payload(value), "metric", NOW)["aqi"]["level"], level)
        self.assertIsNone(build_context(payload(None), "metric", NOW)["aqi"])

    def test_unavailable(self):
        self.assertFalse(build_context(None, "metric", NOW)["ok"])
        self.assertFalse(build_context({"forecast": None, "aqi": 10}, "metric", NOW)["ok"])


class LocationTests(TestCase):
    def at(self, where):
        return patch("weather.forecast.hub_location", return_value=where)

    @override_settings(HUB_BRAND={"subtitle": "Lodge"})
    def test_hub_location(self):
        with self.at(Location(name="Sun Peaks", latitude=50.8812345, longitude=-119.9071, timezone="America/Vancouver")):
            self.assertEqual(location(), (50.881, -119.907))
            self.assertEqual(place_name(), "Sun Peaks")

    @override_settings(HUB_BRAND={"subtitle": "Mercer Island"})
    def test_place_setting_wins(self):
        with self.at(Location(name="Seattle", latitude=47.6, longitude=-122.3)), \
                patch.dict("os.environ", {"BDH_WEATHER_PLACE": "The Lodge"}):
            self.assertEqual(place_name(), "The Lodge")

    @override_settings(HUB_BRAND={"subtitle": "Mercer Island"})
    def test_no_location(self):
        with self.at(Location(timezone="America/Los_Angeles")):
            self.assertIsNone(location())
            self.assertEqual(place_name(), "Mercer Island")
        with self.at(None):
            self.assertIsNone(location())

class ManifestTests(TestCase):
    def test_hub_api_2_manifest(self):
        from weather.plugin import spec
        m = spec.manifest()
        self.assertEqual(m["api_version"], 2)
        self.assertEqual(m["permissions"], [])
        self.assertEqual((m["network"], m["lifecycle"], m["memory_mb"]), ("outbound", "on_demand", 96))


class BrokerTests(TestCase):
    """In its container the app reads the hub's location and units from the broker."""

    def setUp(self):
        from bdh_sdk import settings
        from bdh_sdk.testing import FakeBroker

        saved = settings._store
        self.broker = FakeBroker(grants=("settings.get",), install=True)
        self.broker.start()
        self.addCleanup(settings.set_store, saved)
        self.addCleanup(self.broker.stop)

    @override_settings(HUB_BRAND={"name": "Hub", "subtitle": ""})
    def test_location_and_units_from_hub(self):
        self.broker.settings.update({
            ("hub", "location"): {"name": "Sun Peaks", "latitude": 50.88, "longitude": -119.9,
                                  "timezone": "America/Vancouver"},
            ("hub", "units"): "imperial",
        })
        from weather.views import default_units
        self.assertEqual(location(), (50.88, -119.9))
        self.assertEqual(place_name(), "Sun Peaks")
        self.assertEqual(default_units(), "imperial")

    @override_settings(HUB_BRAND={"name": "Hub", "subtitle": "Lodge"})
    def test_broker_refusal_degrades(self):
        self.broker.grants = []
        from weather.views import default_units
        self.assertIsNone(location())
        self.assertEqual(place_name(), "Lodge")
        self.assertEqual(default_units(), "metric")
        self.assertEqual(wa.get_alerts(NOW), [])


@patch("weather.views.get_alerts", return_value=[])
@patch("weather.views.utc_now", return_value=NOW)
class ViewTests(TestCase):
    def setUp(self):
        cache.clear()

    @patch("weather.views.get_weather", side_effect=lambda: payload())
    def test_page(self, *_):
        html = self.client.get("/weather/").content.decode()
        self.assertIn("Next 24 hours", html)
        self.assertIn("7-day forecast", html)
        self.assertIn('<div class="n">Now</div>', html)
        self.assertIn('class="mc-units" data-unit="metric"', html)
        self.assertIn('href="?units=imperial"', html)
        self.assertIn('data-wx="clouds"', html)

    @patch("weather.views.get_weather", side_effect=lambda: payload())
    def test_units_and_preview_override(self, *_):
        html = self.client.get("/weather/?units=imperial&wx=snow").content.decode()
        self.assertIn('class="mc-units" data-unit="imperial"', html)
        self.assertIn('href="?units=metric"', html)
        self.assertIn("45°", html)
        self.assertIn('data-wx="snow"', html)
        self.assertIn('data-wx="clouds"', self.client.get("/weather/?wx=<b>").content.decode())

    @patch.dict("os.environ", {"BDH_HUB_UNITS": "imperial"})
    @patch("weather.views.get_weather", side_effect=lambda: payload())
    def test_default_units_setting(self, *_):
        self.assertIn('data-unit="imperial"', self.client.get("/weather/").content.decode())

    @patch("weather.views.get_weather", return_value=None)
    def test_unavailable(self, *_):
        response = self.client.get("/weather/")
        self.assertEqual(response.status_code, 200)
        self.assertIn("forecast is unavailable", response.content.decode())


class HomepageHookTests(TestCase):
    def status(self, data, env=None, alerts=None):
        with patch("weather.homepage.get_weather", return_value=data), patch.dict("os.environ", env or {}), \
                patch("weather.homepage.get_alerts", return_value=alerts or []), \
                patch("weather.homepage.utc_now", return_value=NOW):
            from weather.homepage import status
            return status()

    def test_status(self):
        self.assertEqual(self.status(payload()).text, "7° · Overcast")
        self.assertEqual(self.status(payload(), {"BDH_HUB_UNITS": "imperial"}).text, "45° · Overcast")

    def test_unavailable(self):
        self.assertIsNone(self.status(None))

    def test_alert_warns(self):
        from bdh_sdk import WARN
        s = self.status(payload(), alerts=[alert("Wind warning")])
        self.assertEqual((s.text, s.level), ("⚠ Wind warning · 7° Overcast", WARN))


class ProvidesTests(TestCase):
    def test_stats(self):
        from weather.plugin import STAT_KEYS
        from weather.provides import build_stats
        stats = {s.key: s for s in build_stats(payload(), "metric", NOW)}
        self.assertEqual(set(stats), {k for k, _ in STAT_KEYS})
        self.assertEqual((stats["temp"].value, stats["feels_like"].value), ("7°C", "5°C"))
        local = timezone(timedelta(seconds=OFFSET))
        # Today's sunrise has passed, so the next one is tomorrow's; sunset is still today.
        self.assertEqual(stats["sunrise"].time, datetime(2026, 1, 11, 7, 55, tzinfo=local))
        self.assertEqual(stats["sunset"].time, datetime(2026, 1, 10, 16, 40, tzinfo=local))
        self.assertEqual((stats["sun"].label, stats["sun"].time), ("Sunset", stats["sunset"].time))

    def test_next_sun_after_sunset_is_sunrise(self):
        from weather.provides import build_stats
        local = timezone(timedelta(seconds=OFFSET))
        evening = datetime(2026, 1, 10, 20, tzinfo=local)
        sun = {s.key: s for s in build_stats(payload(), "metric", evening)}["sun"]
        self.assertEqual((sun.label, sun.time), ("Sunrise", datetime(2026, 1, 11, 7, 55, tzinfo=local)))

    def test_imperial(self):
        from weather.provides import build_stats
        stats = {s.key: s for s in build_stats(payload(), "imperial", NOW)}
        self.assertEqual(stats["temp"].value, "45°F")

    def test_unavailable(self):
        from weather.provides import build_stats
        self.assertEqual(build_stats(None, "metric", NOW), [])

    def test_spec_declares_provider(self):
        from bdh_sdk.provides import STATS
        from weather.plugin import spec
        self.assertEqual(spec.provides, {STATS: "weather.provides.stats"})
        with patch("weather.provides.get_weather", return_value=payload()):
            from weather.provides import stats
            self.assertTrue(stats())


def alert(title, severity="orange", start=None, end=NOW + timedelta(hours=3), text="What:\nStrong winds.\n"):
    return wa._alert(key=title, title=title, severity=severity, text=text, source="Environment Canada",
                     issued=NOW - timedelta(hours=1), start=start, end=end)


def alert_payload(snow=None):
    data = payload()
    data["forecast"]["hourly"].update({
        "wind_speed_10m": [20.0 + i for i in range(72)],
        "wind_gusts_10m": [40.0 + i for i in range(72)],
        "wind_direction_10m": [270] * 72,
        "snowfall": snow or [0.5] * 72,
        "precipitation": [1.0] * 72,
    })
    return data


class AlertParseTests(TestCase):
    def test_kind(self):
        self.assertEqual([wa.kind(n) for n in ("Wind warning", "Blizzard warning", "Winter storm warning",
                                               "Snowfall warning", "Rainfall warning", "Extreme cold warning",
                                               "Wind chill advisory", "Fog advisory")],
                         ["wind", "wind", "snow", "snow", "rain", None, None, None])

    def test_sections(self):
        self.assertEqual(wa.sections("* WHAT...Southwest winds 40 mph.\n\n* WHERE...The mountains.\n"),
                         [("What", "Southwest winds 40 mph."), ("Where", "The mountains.")])
        self.assertEqual(wa.sections("What:\nFog.\n\nWhen:\nTonight.\n"), [("What", "Fog."), ("When", "Tonight.")])
        self.assertEqual(wa.sections("Just  some\ntext"), [("", "Just some text")])

    def test_eccc(self):
        def feature(code, name, colour, status="active", end="2026-01-11T12:00:00Z"):
            return {"properties": {"alert_code": code, "alert_name_en": name, "risk_colour_en": colour,
                                   "status_en": status, "event_end_datetime": end,
                                   "alert_text_en": "What:\nWinds gusting to 90 km/h.\n\nWhen:\nTonight.\n",
                                   "publication_datetime": "2026-01-10T20:00:00Z"}}
        found = wa.parse_eccc({"features": [
            feature("WW", "wind warning", "yellow"),
            feature("WW", "wind warning", "orange"),  # same alert, another region
            feature("SPS", "special weather statement", None),
            feature("FG", "fog advisory", "yellow", status="ended"),
            feature("RW", "rainfall warning", "red", end="2026-01-10T20:00:00Z"),  # over
        ]}, NOW)
        by_key = {a["key"]: a for a in found}
        self.assertEqual(set(by_key), {"WW", "SPS"})
        wind = by_key["WW"]
        self.assertEqual((wind["title"], wind["severity"], wind["kind"], wind["summary"]),
                         ("Wind warning", "orange", "wind", "Winds gusting to 90 km/h."))
        self.assertEqual(wind["sections"], [("When", "Tonight.")])
        self.assertEqual(by_key["SPS"]["severity"], "yellow")  # statements are never grey

    def test_nws(self):
        def feature(event, severity, ends="2026-01-11T12:00:00Z", **extra):
            props = {"event": event, "severity": severity, "status": "Actual", "messageType": "Alert",
                     "ends": ends, "description": "* WHAT...Dense fog.", "senderName": "NWS Seattle WA"}
            props.update(extra)
            return {"properties": props}
        found = wa.parse_nws({"features": [
            feature("High Wind Warning", "Severe"),
            feature("Dense Fog Advisory", "Moderate"),
            feature("Blizzard Warning", "Extreme", ends="2026-01-10T00:00:00Z"),
            feature("Winter Storm Watch", "Severe", messageType="Cancel"),
        ]}, NOW)
        self.assertEqual([(a["title"], a["severity"], a["source"]) for a in found],
                         [("High Wind Warning", "orange", "NWS Seattle WA"),
                          ("Dense Fog Advisory", "yellow", "NWS Seattle WA")])

    @patch("weather.alerts.requests.get", side_effect=OSError("down"))
    def test_get_alerts_survives_errors(self, _):
        cache.clear()
        with patch("weather.alerts.hub_location",
                   return_value=Location(name="Sun Peaks", latitude=50.88, longitude=-119.9, country="Canada")):
            self.assertEqual(wa.get_alerts(NOW), [])

    def test_get_alerts_without_location(self):
        with patch("weather.alerts.hub_location", return_value=None):
            self.assertEqual(wa.get_alerts(NOW), [])


def together(barrier, result):
    """A stand-in fetch that only returns once all the barrier's fetches are in flight at once."""
    def fetch(*args, **kwargs):
        barrier.wait()
        return result(*args, **kwargs) if callable(result) else result
    return fetch


def meet(n=2):
    return threading.Barrier(n, timeout=5)


class ParallelFetchTests(TestCase):
    """After a wake nothing is cached, so the page's network calls must not wait on each other."""

    def setUp(self):
        cache.clear()

    def test_forecast_and_air_quality(self):
        from weather.forecast import AIR_QUALITY_URL, get_weather

        def respond(url, **_):
            body = {"current": {"us_aqi": 30}} if url == AIR_QUALITY_URL else payload()["forecast"]
            return Mock(status_code=200, raise_for_status=lambda: None, json=lambda: body)

        with patch("weather.forecast.hub_location", return_value=Location(latitude=47.6, longitude=-122.3)), \
                patch("weather.forecast.requests.get", side_effect=together(meet(), respond)):
            data = get_weather()
        self.assertEqual((data["aqi"], data["forecast"]["utc_offset_seconds"]), (30, OFFSET))

    def test_alert_sources(self):
        fetch = together(meet(), lambda lat, lon, now: [alert("Wind warning")])
        with patch("weather.alerts.hub_location", return_value=Location(latitude=49.0, longitude=-122.7)), \
                patch("weather.alerts._fetch_eccc", fetch), patch("weather.alerts._fetch_nws", fetch):
            self.assertEqual(len(wa.get_alerts(NOW)), 2)

    def test_page_and_status(self):
        from weather.homepage import status
        from weather.views import fetch_both

        for module in ("weather.views", "weather.homepage"):
            both = meet()
            with self.subTest(module), patch(f"{module}.get_weather", together(both, payload())), \
                    patch(f"{module}.get_alerts", together(both, [])), patch("weather.homepage.utc_now", return_value=NOW):
                if module == "weather.views":
                    self.assertEqual(fetch_both(NOW), (payload(), []))
                else:
                    self.assertEqual(status().text, "7° · Overcast")


class AlertStripTests(TestCase):
    def test_wind(self):
        ctx = build_context(alert_payload(), "metric", NOW, alerts=[alert("Wind warning")])
        self.assertEqual(ctx["strip"], {"kind": "wind", "severity": "orange", "chip": "Peak 38 km/h · gusts 58",
                                        "unit": "km/h"})
        hours = ctx["hours"]
        self.assertEqual([h["inwin"] for h in hours[:5]], [True, True, True, True, False])
        self.assertEqual((hours[0]["value"], hours[0]["gust"], hours[0]["wind_from"], hours[0]["rotation"]),
                         (35, 55, "W", 90))
        self.assertEqual(ctx["alerts"][0]["when"], "until 6:20 PM")

    def test_snow_total(self):
        strip = build_context(alert_payload(), "metric", NOW, alerts=[alert("Snowfall warning")])["strip"]
        self.assertEqual(strip["chip"], "Total 2 cm by 7 PM")

    def test_rain_imperial(self):
        ctx = build_context(alert_payload(), "imperial", NOW, alerts=[alert("Rainfall warning", "yellow")])
        self.assertEqual((ctx["strip"]["chip"], ctx["strip"]["unit"]), ("Total 0.16 in by 7 PM", "in"))
        self.assertEqual(ctx["hours"][0]["value"], "0.04")

    def test_alert_after_the_strip_keeps_rain_chance(self):
        later = alert("Wind warning", start=NOW + timedelta(hours=30), end=NOW + timedelta(hours=40))
        ctx = build_context(alert_payload([0] * 72), "metric", NOW, alerts=[later])
        self.assertIsNone(ctx["strip"])
        self.assertEqual(ctx["alerts"][0]["when"], "from Sun 9:20 PM until Mon 7:20 AM")

    def test_forecast_snow_without_alert(self):
        snow = [0] * 72
        snow[17:21] = [1.0] * 4  # 5 PM to 9 PM, the strip starts at 3 PM
        ctx = build_context(alert_payload(snow), "metric", NOW)
        self.assertEqual(ctx["strip"], {"kind": "snow", "severity": "forecast", "chip": "Total 4 cm by 9 PM",
                                        "unit": "cm"})
        self.assertEqual([h["inwin"] for h in ctx["hours"][:7]], [False, False, True, True, True, True, False])

    def test_light_forecast_snow_keeps_rain_chance(self):
        snow = [0] * 72
        snow[17:20] = [0.5] * 3
        self.assertIsNone(build_context(alert_payload(snow), "metric", NOW)["strip"])

    def test_old_cache_without_fields_keeps_rain_chance(self):
        ctx = build_context(payload(), "metric", NOW, alerts=[alert("Wind warning")])
        self.assertIsNone(ctx["strip"])
        self.assertEqual(len(ctx["alerts"]), 1)

    def test_fog_shows_banner_only(self):
        ctx = build_context(alert_payload([0] * 72), "metric", NOW, alerts=[alert("Fog advisory", "yellow")])
        self.assertIsNone(ctx["strip"])
        self.assertEqual((ctx["alerts"][0]["icon"], ctx["alert_sources"]), ("fas fa-smog", ["Environment Canada"]))

    @patch("weather.views.utc_now", return_value=NOW)
    @patch("weather.views.get_weather", side_effect=lambda: alert_payload())
    def test_page_shows_banner_and_strip(self, *_):
        with patch("weather.views.get_alerts", return_value=[alert("Wind warning")]):
            html = self.client.get("/weather/").content.decode()
        self.assertIn('class="wa-alert orange"', html)
        self.assertIn("Wind warning", html)
        self.assertIn("Peak 38 km/h · gusts 58", html)
        self.assertIn("wa-hour inwin", html)
        self.assertIn("alerts by Environment Canada", html)
        self.assertNotIn("fa-droplet", html.split('id="wa-hours"')[1].split("</section>")[0])


@tag("selenium")
class HourlySwipeTest(StaticLiveServerTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from tests.selenium_helpers import get_chrome_options
        cls.browser = webdriver.Chrome(options=get_chrome_options())
        cls.browser.set_window_size(1280, 900)

    @classmethod
    def tearDownClass(cls):
        cls.browser.quit()
        super().tearDownClass()

    @patch("weather.views.utc_now", return_value=NOW)
    @patch("weather.views.get_weather", side_effect=lambda: payload())
    def test_edges_follow_the_scroll(self, *_):
        self.browser.get(f"{self.live_server_url}/weather/")
        edge = lambda side: self.browser.find_element(By.ID, f"wa-edge-{side}").get_attribute("class")
        WebDriverWait(self.browser, 10).until(lambda d: d.find_element(By.ID, "wa-hours"))
        self.assertIn("hidden", edge("l"))
        self.assertNotIn("hidden", edge("r"))
        self.browser.execute_script("var s = document.getElementById('wa-hours'); s.scrollLeft = s.scrollWidth;")
        WebDriverWait(self.browser, 5).until(lambda d: "hidden" in edge("r"), "right edge should hide at the end")
        self.assertNotIn("hidden", edge("l"))


# 2026-01-10 15:20 at the lodge (UTC-7, a Saturday).
LODGE_NOW = datetime(2026, 1, 10, 22, 20, tzinfo=timezone.utc)
SNOWY = set(range(21, 28))  # 9 pm Saturday to 3 am Sunday, 1 cm an hour


def lodge_payload():
    hours = [datetime(2026, 1, 10) + timedelta(hours=i) for i in range(72)]
    return {"forecast": {
        "utc_offset_seconds": -7 * 3600,
        "current": {"time": "2026-01-10T15:15", "temperature_2m": -3.4, "apparent_temperature": -9.6,
                    "relative_humidity_2m": 74, "is_day": 1, "weather_code": 3, "wind_speed_10m": 14.0,
                    "wind_gusts_10m": 31.0, "wind_direction_10m": 230, "precipitation": 0},
        "hourly": {
            "time": [h.strftime("%Y-%m-%dT%H:%M") for h in hours],
            "temperature_2m": [-2.0 - abs(h.hour - 14) * 0.5 for h in hours],
            "apparent_temperature": [-8.0 - abs(h.hour - 14) * 0.5 for h in hours],
            "weather_code": [73 if i in SNOWY else 3 for i in range(72)],
            "precipitation_probability": [80 if i in SNOWY else 20 for i in range(72)],
            "is_day": [1 if 8 <= h.hour < 17 else 0 for h in hours],
            "wind_speed_10m": [30.0 if i == 23 else 10.0 for i in range(72)],
            "wind_gusts_10m": [55.0 if i == 23 else 20.0 for i in range(72)],
            "wind_direction_10m": [225] * 72,
            "precipitation": [1.4 if i in SNOWY else (0.5 if i == 50 else 0) for i in range(72)],
            "snowfall": [1.0 if i in SNOWY else 0 for i in range(72)],
        },
        "daily": {
            "time": ["2026-01-10", "2026-01-11", "2026-01-12"], "weather_code": [73, 71, 61],
            "temperature_2m_max": [-1.6, -3.2, 1.4], "temperature_2m_min": [-9.1, -12.4, -4.0],
            "precipitation_probability_max": [80, 85, 40], "uv_index_max": [1, 1, 1],
            "precipitation_sum": [7, 3, 1],
            "sunrise": ["2026-01-10T07:52", "2026-01-11T07:51", "2026-01-12T07:51"],
            "sunset": ["2026-01-10T16:21", "2026-01-11T16:22", "2026-01-12T16:24"],
        },
    }, "aqi": 20}


class AssistantToolTests(TestCase):
    """The assistant's weather lookups, run the way the hub runs them (FakeBroker sessions)."""

    def setUp(self):
        from bdh_sdk import Stay, settings
        from bdh_sdk.testing import FakeBroker

        saved = settings._store
        self.broker = FakeBroker(grants=("settings.get", "tools.*"), install=True, app_id="weather")
        self.broker.start()
        self.addCleanup(settings.set_store, saved)
        self.addCleanup(self.broker.stop)
        self.broker.stay = Stay(guest="Smith")  # a voice session during a stay is in guest mode
        self.data = lodge_payload()
        self.alerts = []
        for target, kwargs in (
                ("weather.assistant.fc.location", {"side_effect": lambda: self.where}),
                ("weather.assistant.fc.get_weather", {"side_effect": lambda: self.data}),
                ("weather.assistant.fc.place_name", {"return_value": "Sun Peaks"}),
                ("weather.assistant.get_alerts", {"side_effect": lambda now: self.alerts}),
                ("weather.assistant.default_units", {"return_value": "metric"}),
                ("weather.assistant.utc_now", {"return_value": LODGE_NOW})):
            patcher = patch(target, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.where = (50.88, -119.9)

    def session(self, mode="guest"):
        from bdh_sdk import tools as sdk_tools
        from weather import assistant

        self.broker.assistant_tools.clear()
        for tool in assistant.tools(mode=mode):
            self.broker.add_tool(tool, lambda args, t=tool.id: assistant.run_tool(t, args, mode=mode))
        return sdk_tools.open_session()

    def call(self, name, args=None):
        from bdh_sdk import tools as sdk_tools
        return sdk_tools.call_tool(self.session(), name, args)

    def forecast(self, **args):
        from weather.assistant import run_tool
        return run_tool("weather_forecast", args)["forecast"]

    def test_every_mode_gets_two_readonly_lookups(self):
        from bdh_sdk import ALL_MODES
        from weather import assistant
        for mode in sorted(ALL_MODES):
            with self.subTest(mode=mode):
                tools = {t.id: t for t in assistant.tools(mode=mode)}
                self.assertEqual(list(tools), ["current_weather", "weather_forecast"])
                for tool in tools.values():
                    self.assertEqual(tool.modes, ALL_MODES)
                    self.assertTrue(tool.readonly)
                    self.assertFalse(tool.confirm)
                self.assertEqual(sorted(tools["weather_forecast"].params["properties"]), ["day", "days"])

    def test_no_location_offers_nothing(self):
        from weather import assistant
        self.where = None
        self.assertEqual(assistant.tools(mode="guest"), [])
        with self.assertRaisesMessage(assistant.ToolError, assistant.NO_LOCATION):
            assistant.run_tool("current_weather", {})

    def test_hooks_serialise(self):
        from bdh_sdk import hooks
        from weather.plugin import spec
        listed = hooks.run(spec, "tools", mode="guest")
        self.assertEqual([t["id"] for t in listed], ["current_weather", "weather_forecast"])
        self.assertEqual(listed[1]["modes"], ["admin", "guest"])
        self.assertEqual(hooks.run(spec, "run_tool", tool_id="current_weather", args={}, mode="guest")["temp"],
                         "-3°C")

    def test_current_weather(self):
        self.alerts = [{"title": "Snowfall warning", "end": datetime(2026, 1, 11, 18, 0, tzinfo=timezone.utc)}]
        self.assertEqual(self.call("current_weather"), {"ok": True, "result": {
            "place": "Sun Peaks", "as_of": "3:15 pm", "condition": "Overcast", "temp": "-3°C",
            "feels_like": "-10°C", "wind": "14 km/h from the southwest, gusts 31", "humidity": "74%",
            "today_high": "-2°C", "today_low": "-9°C", "next_sun": "sunset 4:21 pm",
            "alerts": ["Snowfall warning until 11 am Sunday"],
        }})

    def test_tonight_uses_the_hours(self):
        self.assertEqual(self.forecast(day="tonight"), [{
            "when": "tonight (6 pm to 6 am)", "condition": "Snow", "high": "-4°C", "low": "-9°C",
            "feels_like_low": "-15°C", "precip_chance": "80%", "precip": "7 cm snow", "snow_starts": "9 pm",
            "wind": "30 km/h from the southwest, gusts 55",
        }])

    def test_days_default_to_three_and_stop_at_the_forecasts_end(self):
        days = self.forecast()
        self.assertEqual([d["when"] for d in days], ["today", "tomorrow", "Monday"])
        # Today: the whole day's high and low, the snow still to come and when it starts.
        self.assertEqual((days[0]["high"], days[0]["low"], days[0]["precip"], days[0]["snow_starts"]),
                         ("-2°C", "-9°C", "3 cm snow", "9 pm"))
        self.assertEqual(days[0]["condition"], "Overcast, snow at times")
        self.assertEqual(days[1], {"when": "tomorrow", "condition": "Light snow", "high": "-3°C", "low": "-12°C",
                                   "feels_like_low": "-15°C", "precip_chance": "85%", "precip": "4 cm snow",
                                   "wind": "10 km/h from the southwest, gusts 20"})
        self.assertEqual(days[2]["precip"], "under 1 mm rain")
        self.assertEqual(len(self.forecast(days=7)), 3)
        self.assertEqual([d["when"] for d in self.forecast(days=1)], ["today"])

    def test_day_words(self):
        cases = {
            "tomorrow": "tomorrow", "Sunday": "tomorrow", "sat": "today", "2026-01-12": "Monday",
            "Jan 11th": "tomorrow", "12 January": "Monday", "this afternoon": "this afternoon (3 pm to 6 pm)",
            "tomorrow night": "tomorrow night (6 pm to 6 am)", "Monday morning": "Monday morning (6 am to noon)",
            "in the evening": "this evening (6 pm to midnight)",
        }
        for day, when in cases.items():
            with self.subTest(day=day):
                self.assertEqual(self.forecast(day=day)[0]["when"], when)
        self.assertEqual([d["when"] for d in self.forecast(day="this weekend")], ["today", "tomorrow"])

    def test_days_it_cant_answer(self):
        from weather.assistant import ToolError
        for day, message in (("this morning", "This morning is already over."),
                             ("Friday", "The forecast only goes as far as Monday."),
                             ("Tuesday night", "The forecast only goes as far as Monday."),
                             ("someday", "I can't tell which day 'someday' is")):
            with self.subTest(day=day), self.assertRaisesMessage(ToolError, message):
                self.forecast(day=day)

    def test_bad_arguments_are_refused(self):
        for args in ({"days": 0}, {"days": 8}, {"day": 3}, {"where": "peak"}):
            with self.subTest(args=args):
                answer = self.call("weather_forecast", args)
                self.assertFalse(answer["ok"])
                self.assertIn("invalid arguments", answer["error"])

    def test_unavailable_and_stale_data(self):
        from weather import assistant
        self.data = None
        self.assertEqual(self.call("current_weather"), {"ok": False, "error": assistant.UNAVAILABLE})
        self.assertEqual(self.call("weather_forecast", {"day": "tonight"}),
                         {"ok": False, "error": assistant.UNAVAILABLE})
        self.data = lodge_payload()
        self.data["forecast"]["current"]["time"] = "2026-01-10T09:00"
        self.assertEqual(self.call("current_weather"), {"ok": False, "error": assistant.STALE})

    def test_imperial(self):
        from weather.assistant import run_tool
        with patch("weather.assistant.default_units", return_value="imperial"):
            now = run_tool("current_weather", {})
            (tonight,) = self.forecast(day="tonight")
        self.assertEqual((now["temp"], now["wind"]), ("26°F", "9 mph from the southwest, gusts 19"))
        self.assertEqual(tonight["precip"], "2.8 in snow")


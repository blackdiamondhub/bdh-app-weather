from concurrent.futures import ThreadPoolExecutor

from bdh_sdk import WARN, Status

from .alerts import get_alerts
from .forecast import describe, get_weather
from .views import Units, default_units, utc_now


def status():
    with ThreadPoolExecutor(1) as pool:
        pending = pool.submit(get_alerts, utc_now())  # alongside the forecast
        data = get_weather()
        alerts = pending.result()
    current = ((data or {}).get("forecast") or {}).get("current")
    if not current or current.get("temperature_2m") is None:
        return None
    temp = Units(default_units()).t(current["temperature_2m"])
    _, label = describe(current.get("weather_code"), bool(current.get("is_day", 1)))
    if alerts:
        return Status(f"⚠ {alerts[0]['title']} · {temp}° {label}", level=WARN)
    return Status(f"{temp}° · {label}")

import datetime as dt
import json
import math
import os
import re
from pathlib import Path
from zoneinfo import ZoneInfo
import requests

KALSHI_BASE = os.getenv("KALSHI_BASE", "https://api.elections.kalshi.com/trade-api/v2")
NWS_UA = os.getenv("NWS_USER_AGENT", "kalshi-prediction-data (github.com/rctrash0/kalshi-prediction-data)")
NWS_HEADERS = {
    "User-Agent": NWS_UA,
    "Accept": "application/geo+json",
}

STATIONS = {
    "KMDW": {"series": "KXHIGHCHI", "cli_loc": "MDW", "tz": "America/Chicago",  "lat": 41.7868, "lon": -87.7522},
    "KAUS": {"series": "KXHIGHAUS", "cli_loc": "AUS", "tz": "America/Chicago",  "lat": 30.1945, "lon": -97.6699},
    "KNYC": {"series": "KXHIGHNY",  "cli_loc": "NYC", "tz": "America/New_York", "lat": 40.7789, "lon": -73.9692},
}


def c_to_f(temp_c):
    if temp_c is None:
        return None
    return round(float(temp_c) * 9.0 / 5.0 + 32.0, 1)


def fetch_nws(station_code: str, cfg: dict) -> dict:
    tz = ZoneInfo(cfg["tz"])
    now_local = dt.datetime.now(tz)
    midnight_local = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
    start_iso = midnight_local.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    result = {
        "station": station_code,
        "timezone": cfg["tz"],
        "obs_latest": None,
        "obs_since_midnight": [],
        "running_max_f": None,
        "running_max_time_local": None,
        "hourly": [],
        "forecast_max_f": None,
        "forecast_max_time_local": None,
        "errors": [],
    }

    # 1. Observations since local midnight (includes latest)
    try:
        obs_resp = requests.get(
            f"https://api.weather.gov/stations/{station_code}/observations",
            params={"start": start_iso, "limit": 200},
            headers=NWS_HEADERS,
            timeout=20,
        )
        obs_resp.raise_for_status()
        features = obs_resp.json().get("features", [])

        series = []
        best_temp = None
        best_time = None
        for feat in features:
            props = feat.get("properties", {})
            ts = props.get("timestamp")
            temp_f = c_to_f((props.get("temperature") or {}).get("value"))
            if ts and temp_f is not None:
                local_dt = dt.datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(tz)
                series.append({
                    "timestamp_utc": ts,
                    "timestamp_local": local_dt.isoformat(),
                    "temp_f": temp_f,
                    "text": props.get("textDescription"),
                })
                if best_temp is None or temp_f > best_temp:
                    best_temp = temp_f
                    best_time = local_dt.strftime("%Y-%m-%d %I:%M %p %Z")

        series.sort(key=lambda x: x["timestamp_utc"])
        result["obs_since_midnight"] = series
        result["obs_latest"] = series[-1] if series else None
        result["running_max_f"] = best_temp
        result["running_max_time_local"] = best_time
    except Exception as e:
        result["errors"].append(f"obs_error: {e}")

    # 2. Full ~36h hourly forecast anchored to station coordinates
    try:
        pt_resp = requests.get(
            f"https://api.weather.gov/points/{cfg['lat']},{cfg['lon']}",
            headers=NWS_HEADERS,
            timeout=20,
        )
        pt_resp.raise_for_status()
        pt_props = pt_resp.json().get("properties", {})
        hourly_url = pt_props.get("forecastHourly")
        if hourly_url:
            hr_resp = requests.get(hourly_url, headers=NWS_HEADERS, timeout=20)
            hr_resp.raise_for_status()
            periods = hr_resp.json().get("properties", {}).get("periods", [])[:36]
            hourly_clean = [
                {
                    "start": p.get("startTime"),
                    "temp_f": p.get("temperature"),
                    "sky": p.get("shortForecast"),
                    "wind": p.get("windSpeed"),
                }
                for p in periods
            ]
            result["hourly"] = hourly_clean

            # Max over the remaining current local settlement day
            today_str = now_local.strftime("%Y-%m-%d")
            today_periods = [p for p in hourly_clean if str(p.get("start", "")).startswith(today_str)]
            pool = today_periods or hourly_clean
            if pool:
                peak = max(pool, key=lambda x: x.get("temp_f") if x.get("temp_f") is not None else -999)
                result["forecast_max_f"] = peak.get("temp_f")
                result["forecast_max_time_local"] = peak.get("start")
    except Exception as e:
        result["errors"].append(f"hourly_error: {e}")

    return result


def fetch_latest_cli(issued_by: str) -> dict:
    list_url = f"https://api.weather.gov/products/types/CLI/locations/{issued_by}"
    try:
        r = requests.get(list_url, headers=NWS_HEADERS, timeout=20)
        r.raise_for_status()
        products = r.json().get("@graph", [])
        if not products:
            return {"issued_by": issued_by, "error": "no CLI products found"}

        latest_id = products[0]["id"]
        prod_url = f"https://api.weather.gov/products/{latest_id}"
        p = requests.get(prod_url, headers=NWS_HEADERS, timeout=20)
        p.raise_for_status()
        data = p.json()
        text = data.get("productText", "")

        max_match = re.search(
            r"^\s*MAXIMUM\s+(-?\d+)[A-Z]?\s+([0-9:]+\s*[AP]M|MM)",
            text,
            re.MULTILINE,
        )
        summary_match = re.search(r"CLIMATE SUMMARY FOR\s+([A-Z]+\s+\d+\s+\d{4})", text)
        return {
            "issued_by": issued_by,
            "issuance_time": data.get("issuanceTime"),
            "summary_date": summary_match.group(1) if summary_match else None,
            "max_temp_f": int(max_match.group(1)) if max_match else None,
            "max_time_local": max_match.group(2).strip() if (max_match and max_match.group(2)) else None,
            "product_url": prod_url,
            "is_preliminary": "VALID AS OF" in text.upper(),
        }
    except Exception as e:
        return {"issued_by": issued_by, "error": str(e)}


def best_prices(ob_data: dict) -> dict:
    ob = ob_data.get("orderbook_fp") or ob_data.get("orderbook") or {}
    yes_bids = ob.get("yes_dollars") or ob.get("yes") or []
    no_bids = ob.get("no_dollars") or ob.get("no") or []

    def top(levels):
        if not levels:
            return None, 0.0
        # Kalshi orderbook arrays are sorted ascending; last entry is best bid
        price_raw, size_raw = levels[-1]
        price = float(price_raw)
        if price > 1.0:
            price = price / 100.0
        return round(price, 4), float(size_raw)

    best_yes_bid, yes_bid_sz = top(yes_bids)
    best_no_bid, no_bid_sz = top(no_bids)

    yes_ask = round(1.0 - best_no_bid, 4) if best_no_bid is not None else None
    no_ask = round(1.0 - best_yes_bid, 4) if best_yes_bid is not None else None
    yes_spread = (
        round(yes_ask - best_yes_bid, 4)
        if (yes_ask is not None and best_yes_bid is not None)
        else None
    )

    return {
        "yes_bid": best_yes_bid,
        "yes_bid_sz": yes_bid_sz,
        "yes_ask": yes_ask,
        "no_bid_sz_at_ask": no_bid_sz,
        "yes_spread": yes_spread,
        "no_bid": best_no_bid,
        "no_ask": no_ask,
    }


def fetch_kalshi_series(series_ticker: str) -> list:
    r = requests.get(
        f"{KALSHI_BASE}/markets",
        params={"series_ticker": series_ticker, "status": "open"},
        timeout=20,
    )
    r.raise_for_status()
    markets = r.json().get("markets", [])
    out = []
    for m in markets:
        ticker = m.get("ticker")
        ob_resp = requests.get(
            f"{KALSHI_BASE}/markets/{ticker}/orderbook",
            params={"depth": 5},
            timeout=20,
        )
        ob_resp.raise_for_status()
        ob = ob_resp.json()
        out.append({
            "ticker": ticker,
            "title": m.get("yes_sub_title") or m.get("subtitle"),
            "last_price": m.get("last_price_dollars"),
            "book": best_prices(ob),
        })
    return out


def main():
    captured_utc = dt.datetime.now(dt.timezone.utc)
    payload = {
        "captured_utc": captured_utc.isoformat(),
        "stations": {},
        "cli_reports": {},
    }
    for code, cfg in STATIONS.items():
        payload["stations"][code] = {
            "weather": fetch_nws(code, cfg),
            "markets": fetch_kalshi_series(cfg["series"]),
        }
        payload["cli_reports"][code] = fetch_latest_cli(cfg["cli_loc"])

    Path("data").mkdir(parents=True, exist_ok=True)
    with open("data/board_snapshot.json", "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)


if __name__ == "__main__":
    main()
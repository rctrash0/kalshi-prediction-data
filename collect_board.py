import datetime as dt
import json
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

STALE_OBS_MINUTES = 90


def c_to_f(temp_c):
    if temp_c is None:
        return None
    return round(float(temp_c) * 9.0 / 5.0 + 32.0, 1)


def _extract_6h_max_f(props: dict):
    # NWS observation payloads occasionally expose 6-hour max fields depending on station/feed
    for key in ("maxTemperatureLast6Hours", "maxTemperatureLast24Hours"):
        val = (props.get(key) or {}).get("value")
        if val is not None:
            return key, c_to_f(val)
    return None, None


def fetch_nws(station_code: str, cfg: dict, captured_utc: dt.datetime) -> dict:
    tz = ZoneInfo(cfg["tz"])
    now_local = captured_utc.astimezone(tz)
    midnight_local = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
    start_iso = midnight_local.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    result = {
        "station": station_code,
        "timezone": cfg["tz"],
        "obs_latest": None,
        "obs_age_minutes": None,
        "stale_obs": True,
        "obs_since_midnight": [],
        "running_max_f": None,
        "running_max_time_local": None,
        "obs_6h_or_24h_max_source": None,
        "obs_6h_or_24h_max_f": None,
        "hourly": [],
        "forecast_max_f": None,
        "forecast_max_time_local": None,
        "errors": [],
    }

    # 1. Observations since local midnight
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
        best_6h_source = None
        best_6h_temp = None

        for feat in features:
            props = feat.get("properties", {})
            ts = props.get("timestamp")
            temp_f = c_to_f((props.get("temperature") or {}).get("value"))
            if ts and temp_f is not None:
                obs_dt = dt.datetime.fromisoformat(ts.replace("Z", "+00:00"))
                local_dt = obs_dt.astimezone(tz)
                series.append({
                    "timestamp_utc": ts,
                    "timestamp_local": local_dt.isoformat(),
                    "temp_f": temp_f,
                    "text": props.get("textDescription"),
                    "raw_metar": props.get("rawMessage"),
                })
                if best_temp is None or temp_f > best_temp:
                    best_temp = temp_f
                    best_time = local_dt.strftime("%Y-%m-%d %I:%M %p %Z")

            src, ext_f = _extract_6h_max_f(props)
            if ext_f is not None and (best_6h_temp is None or ext_f > best_6h_temp):
                best_6h_temp = ext_f
                best_6h_source = src

        series.sort(key=lambda x: x["timestamp_utc"])
        result["obs_since_midnight"] = series
        result["running_max_f"] = best_temp
        result["running_max_time_local"] = best_time
        result["obs_6h_or_24h_max_source"] = best_6h_source
        result["obs_6h_or_24h_max_f"] = best_6h_temp

        if series:
            latest = series[-1]
            result["obs_latest"] = latest
            latest_dt = dt.datetime.fromisoformat(latest["timestamp_utc"].replace("Z", "+00:00"))
            age_min = round((captured_utc - latest_dt).total_seconds() / 60.0, 1)
            result["obs_age_minutes"] = age_min
            result["stale_obs"] = age_min > STALE_OBS_MINUTES
        else:
            result["errors"].append("obs_empty_since_midnight")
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


def _is_preliminary_cli(text: str) -> bool:
    upper = text.upper()
    return any(
        marker in upper
        for marker in ("VALID TODAY AS OF", "VALID AS OF", "PRELIMINARY", "DRAFT")
    )


def fetch_cli_history(issued_by: str, limit: int = 6) -> list:
    list_url = f"https://api.weather.gov/products/types/CLI/locations/{issued_by}"
    try:
        r = requests.get(list_url, headers=NWS_HEADERS, timeout=20)
        r.raise_for_status()
        products = r.json().get("@graph", [])[:limit]
        if not products:
            return [{"issued_by": issued_by, "error": "no CLI products found"}]

        entries = []
        for prod in products:
            prod_id = prod.get("id")
            if not prod_id:
                continue
            prod_url = f"https://api.weather.gov/products/{prod_id}"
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
            is_prelim = _is_preliminary_cli(text)
            summary_date = summary_match.group(1) if summary_match else None
            entries.append({
                "key": f"{issued_by}|{summary_date}|{'PRELIM' if is_prelim else 'FINAL'}",
                "issued_by": issued_by,
                "issuance_time": data.get("issuanceTime"),
                "summary_date": summary_date,
                "max_temp_f": int(max_match.group(1)) if max_match else None,
                "max_time_local": max_match.group(2).strip() if (max_match and max_match.group(2)) else None,
                "product_url": prod_url,
                "is_preliminary": is_prelim,
            })
        return entries
    except Exception as e:
        return [{"issued_by": issued_by, "error": str(e)}]


def best_prices(ob_data: dict) -> dict:
    ob = ob_data.get("orderbook_fp") or ob_data.get("orderbook") or {}
    yes_bids = ob.get("yes_dollars") or ob.get("yes") or []
    no_bids = ob.get("no_dollars") or ob.get("no") or []

    def top(levels):
        if not levels:
            return None, 0.0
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
        "no_ask_depth": yes_bid_sz,
        "yes_ask": yes_ask,
        "no_bid_sz_at_ask": no_bid_sz,
        "yes_ask_depth": no_bid_sz,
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
            "close_time": m.get("close_time"),
            "expiration_time": m.get("expiration_time"),
            "rules_primary": m.get("rules_primary"),
            "book": best_prices(ob),
        })
    return out


def _load_existing_cli_history(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        prev = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    merged = {}
    for station, items in (prev.get("cli_history") or {}).items():
        if not isinstance(items, list):
            continue
        merged[station] = {item["key"]: item for item in items if isinstance(item, dict) and item.get("key")}
    return merged


def main():
    captured_utc = dt.datetime.now(dt.timezone.utc)
    out_path = Path("data/board_snapshot.json")
    existing_cli = _load_existing_cli_history(out_path)

    payload = {
        "captured_utc": captured_utc.isoformat(),
        "stale_obs_threshold_minutes": STALE_OBS_MINUTES,
        "stations": {},
        "cli_reports": {},
        "cli_history": {},
    }

    for code, cfg in STATIONS.items():
        weather = fetch_nws(code, cfg, captured_utc)
        payload["stations"][code] = {
            "weather": weather,
            "markets": fetch_kalshi_series(cfg["series"]),
        }

        station_map = existing_cli.setdefault(code, {})
        entries = fetch_cli_history(cfg["cli_loc"], limit=6)
        for item in entries:
            if item.get("key"):
                station_map[item["key"]] = item
        history_list = sorted(
            station_map.values(),
            key=lambda x: x.get("issuance_time") or "",
            reverse=True,
        )[:20]
        payload["cli_history"][code] = history_list
        payload["cli_reports"][code] = entries[0] if entries else {}

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
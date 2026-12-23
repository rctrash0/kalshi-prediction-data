import datetime as dt
import json
import os
import requests

KALSHI_BASE = "https://external-api.kalshi.com/trade-api/v2"
NWS_UA = os.getenv("NWS_USER_AGENT", "kalshi-paper-audit/1.0 (contact@example.com)")
NWS_HEADERS = {"User-Agent": NWS_UA, "Accept": "application/geo+json"}

STATIONS = {
    "KMDW": {"series": "KXHIGHCHI", "lat": 41.7868, "lon": -87.7522},
    "KAUS": {"series": "KXHIGHAUS",  "lat": 30.1945, "lon": -97.6699},  # verify exact series ticker
    "KNYC": {"series": "KXHIGHNY",  "lat": 40.7789, "lon": -73.9692},
}
def fetch_nws(station_code: str, lat: float, lon: float):
    try:
        obs_url = f"https://api.weather.gov/stations/{station_code}/observations/latest"
        obs = requests.get(obs_url, headers=NWS_HEADERS, timeout=15).json()
        pt = requests.get(f"https://api.weather.gov/points/{lat},{lon}", headers=NWS_HEADERS, timeout=15).json().get("properties", {})
        hourly_url = pt.get("forecastHourly")
        hourly = (
            requests.get(hourly_url, headers=NWS_HEADERS, timeout=15)
            .json()
            .get("properties", {})
            .get("periods", [])[:8]
            if hourly_url
            else []
        )
        return {"obs": obs, "hourly": hourly}
    except Exception as e:
        print(f"[fetch_nws error for {station_code}]: {e}")
        return None

import re
import requests

NWS_HEADERS = {
    "User-Agent": "kalshi-prediction-data (github.com/rctrash0/kalshi-prediction-data)"
}

def fetch_latest_cli(issued_by: str) -> dict:
    """
    Fetch the latest NWS Daily Climate Report (CLI) via api.weather.gov.
    issued_by: 'AUS' (KAUS), 'MDW' (KMDW), or 'NYC' (KNYC).
    """
    list_url = f"https://api.weather.gov/products/types/CLI/locations/{issued_by}"
    try:
        r = requests.get(list_url, headers=NWS_HEADERS, timeout=15)
        r.raise_for_status()
        products = r.json().get("@graph", [])
        if not products:
            return {"issued_by": issued_by, "error": "no CLI products found"}

        latest_id = products[0]["id"]
        prod_url = f"https://api.weather.gov/products/{latest_id}"
        p = requests.get(prod_url, headers=NWS_HEADERS, timeout=15)
        p.raise_for_status()
        data = p.json()
        text = data.get("productText", "")

        # Parse the MAXIMUM temperature line (e.g., "MAXIMUM         71   2:14 PM")
        max_match = re.search(
            r"^\s*MAXIMUM\s+(-?\d+)[A-Z]?\s+([0-9:]+\s*[AP]M|MM)",
            text,
            re.MULTILINE,
        )
        summary_match = re.search(
            r"CLIMATE SUMMARY FOR\s+([A-Z]+\s+\d+\s+\d{4})",
            text,
        )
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

    temp_c = obs.get("temperature", {}).get("value")
    temp_f = round(temp_c * 9 / 5 + 32, 1) if temp_c is not None else None
    return {
        "obs_timestamp": obs.get("timestamp"),
        "obs_temp_f": temp_f,
        "obs_text": obs.get("textDescription"),
        "hourly_next_8": [
            {
                "start": p.get("startTime"),
                "temp_f": p.get("temperature"),
                "sky": p.get("shortForecast"),
            }
            for p in hourly
        ],
    }

def best_prices(ob_data: dict) -> dict:
    ob = ob_data.get("orderbook_fp") or ob_data.get("orderbook") or {}
    yes_bids = ob.get("yes_dollars") or ob.get("yes") or []
    no_bids  = ob.get("no_dollars")  or ob.get("no")  or []

    def top(levels):
        if not levels:
            return None, 0.0
        price_raw, size_raw = levels[-1]
        price = float(price_raw) if float(price_raw) <= 1.0 else float(price_raw) / 100.0
        return price, float(size_raw)

    best_yes_bid, yes_bid_sz = top(yes_bids)
    best_no_bid,  no_bid_sz  = top(no_bids)

    yes_ask = round(1.0 - best_no_bid, 4) if best_no_bid is not None else None
    no_ask  = round(1.0 - best_yes_bid, 4) if best_yes_bid is not None else None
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
    markets = r.json().get("markets", [])
    out = []
    for m in markets:
        ticker = m.get("ticker")
        ob = requests.get(
            f"{KALSHI_BASE}/markets/{ticker}/orderbook",
            params={"depth": 5},
            timeout=20,
        ).json()
        out.append({
            "ticker": ticker,
            "title": m.get("yes_sub_title") or m.get("subtitle"),
            "last_price": m.get("last_price_dollars"),
            "book": best_prices(ob),
        })
    return out

def main():
    payload = {
        "captured_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        "stations": {},
    }
    for code, cfg in STATIONS.items():
        payload["stations"][code] = {
            "weather": fetch_nws(code, cfg["lat"], cfg["lon"]),
            "markets": fetch_kalshi_series(cfg["series"]),
        }
    payload["cli_reports"] = {
        "KAUS": fetch_latest_cli("AUS"),
        "KMDW": fetch_latest_cli("MDW"),
        "KNYC": fetch_latest_cli("NYC"),
    }
    from pathlib import Path

    Path("data").mkdir(parents=True, exist_ok=True)
    with open("data/board_snapshot.json", "w") as f:
        json.dump(payload, f, indent=2)

if __name__ == "__main__":
    main()
import json
import os
import urllib.request
from datetime import datetime, timezone

SNAPSHOT_PATH = "data/board_snapshot.json"
WEBHOOK_URL = os.environ["SHEETS_WEBHOOK_URL"]
WEBHOOK_TOKEN = os.environ["SHEETS_WEBHOOK_TOKEN"]

with open(SNAPSHOT_PATH, "r", encoding="utf-8") as f:
    snap = json.load(f)

synced_at_utc = datetime.now(timezone.utc).isoformat()

# 1. Build CLI snapshot rows
cli_rows = []
for station, info in (snap.get("cli_reports") or {}).items():
    if not isinstance(info, dict):
        continue
    cli_rows.append({
        "key": f"{info.get('summary_date')}|{station}|{info.get('is_preliminary')}",
        "summary_date": info.get("summary_date"),
        "station": station,
        "max_temp_f": info.get("max_temp_f"),
        "max_time_local": info.get("max_time_local"),
        "is_preliminary": info.get("is_preliminary"),
        "product_url": info.get("product_url"),
    })

# 2. Build Market order-book snapshot rows
market_rows = []
stations_block = snap.get("stations") or {}
for station, st_data in stations_block.items():
    if not isinstance(st_data, dict):
        continue
    for m in st_data.get("markets") or []:
        book = m.get("book") or {}
        market_rows.append({
            "station": station,
            "ticker": m.get("ticker"),
            "title": m.get("title"),
            "last_price": m.get("last_price"),
            "yes_bid": book.get("yes_bid"),
            "yes_bid_sz": book.get("yes_bid_sz"),
            "yes_ask": book.get("yes_ask"),
            "no_bid_sz_at_ask": book.get("no_bid_sz_at_ask"),
            "yes_spread": book.get("yes_spread"),
            "no_bid": book.get("no_bid"),
            "no_ask": book.get("no_ask"),
        })

payload = json.dumps({
    "token": WEBHOOK_TOKEN,
    "synced_at_utc": synced_at_utc,
    "cli_rows": cli_rows,
    "market_rows": market_rows,
}).encode("utf-8")

req = urllib.request.Request(
    WEBHOOK_URL,
    data=payload,
    headers={"Content-Type": "application/json"},
    method="POST",
)

with urllib.request.urlopen(req, timeout=30) as resp:
    print("Sheet sync status:", resp.status, resp.read().decode("utf-8"))
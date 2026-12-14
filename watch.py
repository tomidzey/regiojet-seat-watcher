#!/usr/bin/env python3
"""Watch one RegioJet train for free Relax / Business seats and alert via ntfy.

Config comes from environment variables (set in .github/workflows/watch.yml):
  FROM_STATION, TO_STATION, DEPARTURE  e.g. 372825000, 1763018007, 2026-12-22T07:40
  WANTED_CLASSES                       comma-separated seat class keys
  NTFY_TOPIC (secret), ALERT_EMAIL (secret, optional)
  TEST_ALERT=1                          send a test notification and exit

Alerts fire when wanted seats appear (or the counts change while available);
state.json remembers what was last alerted so you don't get pinged every run.
"""
import json
import os
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

API = "https://brn-ybus-pubapi.sa.cz/restapi"
HEADERS = {"X-Currency": "CZK", "X-Lang": "cs", "User-Agent": "seat-watcher/1.0"}
STATE = Path(__file__).with_name("state.json")

FROM_ST = os.environ.get("FROM_STATION", "372825000")      # Praha hl.n.
TO_ST = os.environ.get("TO_STATION", "1763018007")          # Košice
DEPARTURE = os.environ.get("DEPARTURE", "2026-12-22T07:40")
WANTED = set(os.environ.get(
    "WANTED_CLASSES",
    "C1,C2,TRAIN_R23_RELAX,TRAIN_R23_BUSINESS,TRAIN_1ST_CLASS",
).split(","))
CLASS_NAMES = {"C1": "Relax", "TRAIN_R23_RELAX": "Relax",
               "C2": "Business", "TRAIN_R23_BUSINESS": "Business",
               "TRAIN_1ST_CLASS": "Business"}

DATE = DEPARTURE[:10]
BOOK_URL = (f"https://regiojet.cz/?departureDate={DATE}&fromLocationId={FROM_ST}"
            f"&fromLocationType=STATION&toLocationId={TO_ST}&toLocationType=STATION"
            f"&tariffs=REGULAR")


def get(path):
    req = urllib.request.Request(API + path, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def notify(title, body, priority="urgent"):
    """Phone push via ntfy, plus email via Gmail if GMAIL_APP_PASSWORD is set."""
    topic = os.environ["NTFY_TOPIC"]
    headers = {"Title": title.encode("utf-8"), "Priority": priority,
               "Tags": "train", "Click": BOOK_URL}
    req = urllib.request.Request(f"https://ntfy.sh/{topic}", data=body.encode("utf-8"),
                                 headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=30) as r:
        print("ntfy push:", r.status)
    send_email(title, body)


def send_email(title, body):
    to = os.environ.get("ALERT_EMAIL")
    password = os.environ.get("GMAIL_APP_PASSWORD")
    if not (to and password):
        print("email: skipped (no GMAIL_APP_PASSWORD secret)")
        return
    import smtplib
    from email.message import EmailMessage
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = title, to, to
    msg.set_content(body)
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as s:
            s.login(to, password)
            s.send_message(msg)
        print("email: sent")
    except Exception as e:  # the push already went out; don't fail the run
        print("email failed:", e, file=sys.stderr)


def find_route():
    q = (f"/routes/search/simple?tariffs=REGULAR&fromLocationType=STATION"
         f"&fromLocationId={FROM_ST}&toLocationType=STATION&toLocationId={TO_ST}"
         f"&departureDate={DATE}")
    for r in get(q).get("routes", []):
        if r["departureTime"].startswith(DEPARTURE):
            return r
    return None


def main():
    if os.environ.get("TEST_ALERT") == "1":
        notify("RegioJet watcher: test",
               f"Test alert. Watching {DEPARTURE} Praha → Košice for Relax/Business.",
               priority="default")
        return

    if datetime.now(timezone.utc) > datetime.fromisoformat(DEPARTURE + ":00+01:00"):
        print("Train has departed; nothing to watch.")
        return

    route = find_route()
    if not route:
        print("Route not found in search results.")
        return
    detail = get(f"/routes/{route['id']}/simple?fromStationId={FROM_ST}"
                 f"&toStationId={TO_ST}&tariffs=REGULAR")

    free = {}
    for p in detail.get("priceClasses", []):
        key = p.get("seatClassKey")
        if key in WANTED and p.get("bookable") and (p.get("freeSeatsCount") or 0) > 0:
            name = CLASS_NAMES.get(key, key)
            free[name] = {"seats": p["freeSeatsCount"], "price": p.get("price")}
    print("Wanted classes free:", free or "none")

    last = json.loads(STATE.read_text()) if STATE.exists() else {}
    if free == last.get("free", {}):
        return  # nothing changed since the last alert

    if free:
        lines = [f"{n}: {v['seats']} seat(s), {v['price']} CZK" for n, v in free.items()]
        notify("Seat free: RegioJet 7:40 Praha → Košice",
               "\n".join(lines) + f"\n\nBook now: {BOOK_URL}")
    elif last.get("free"):
        notify("RegioJet 7:40: gone again",
               "The Relax/Business seats were taken. Still watching.", priority="low")
    STATE.write_text(json.dumps({"free": free,
                                 "at": datetime.now(timezone.utc).isoformat()}) + "\n")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # keep the schedule alive; show the error in the log
        detail = e.read().decode(errors="replace") if hasattr(e, "read") else ""
        print("Error:", e, detail, file=sys.stderr)
        sys.exit(1)

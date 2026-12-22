#!/usr/bin/env python3
"""Watch one RegioJet train for free Relax / Business seats and alert via ntfy.

Config comes from environment variables (set in .github/workflows/watch.yml):
  FROM_STATION, TO_STATION, DEPARTURE  e.g. 372825000, 1763018007, 2026-12-23T07:40
  WANTED_CLASSES                       comma-separated seat class keys
  NTFY_TOPIC (secret), ALERT_EMAIL (secret, optional)
  TEST_ALERT=1                          send a test notification and exit

Each GitHub run loops for LOOP_MINUTES, checking every INTERVAL seconds.
Alerts fire when a wanted class appears (or sells out again); state.json
remembers what was last alerted so you don't get pinged repeatedly.
"""
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

API = "https://brn-ybus-pubapi.sa.cz/restapi"
HEADERS = {"X-Currency": "CZK", "X-Lang": "cs", "User-Agent": "seat-watcher/1.0"}
STATE = Path(__file__).with_name("state.json")

FROM_ST = os.environ.get("FROM_STATION", "372825000")      # Praha hl.n.
TO_ST = os.environ.get("TO_STATION", "1763018007")          # Košice
DEPARTURE = os.environ.get("DEPARTURE", "2026-12-23T07:40")
WANTED = set(os.environ.get(
    "WANTED_CLASSES",
    "C1,C2,TRAIN_R23_RELAX,TRAIN_R23_BUSINESS,TRAIN_1ST_CLASS",
).split(","))
CLASS_NAMES = {"C1": "Relax", "TRAIN_R23_RELAX": "Relax",
               "C2": "Business", "TRAIN_R23_BUSINESS": "Business",
               "TRAIN_1ST_CLASS": "Business"}

DATE = DEPARTURE[:10]
TRAIN = f"RegioJet {int(DATE[8:])}.{int(DATE[5:7])}. {DEPARTURE[11:]}"  # e.g. RegioJet 23.12. 07:40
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


def check_seats():
    """Return {class name: {seats, price}} for wanted classes with free seats."""
    route = find_route()
    if not route:
        print("Route not found in search results.")
        return {}
    detail = get(f"/routes/{route['id']}/simple?fromStationId={FROM_ST}"
                 f"&toStationId={TO_ST}&tariffs=REGULAR")
    free = {}
    for p in detail.get("priceClasses", []):
        key = p.get("seatClassKey")
        if key in WANTED and p.get("bookable") and (p.get("freeSeatsCount") or 0) > 0:
            name = CLASS_NAMES.get(key, key)
            free[name] = {"seats": p["freeSeatsCount"], "price": p.get("price")}
    return free


def seat_alert(free, title=f"Seat free: {TRAIN} Praha → Košice"):
    lines = [f"{n}: {v['seats']} seat(s), {v['price']} CZK" for n, v in free.items()]
    notify(title, "\n".join(lines) + f"\n\nBook now: {BOOK_URL}")


def handle(free, last_free):
    """Alert when a wanted class becomes available or sells out again."""
    if set(free) == set(last_free):
        return False  # same classes as before; ignore seat-count wiggles
    if set(free) - set(last_free):
        seat_alert(free)
    elif not free:
        notify(f"{TRAIN}: gone again",
               "The Relax/Business seats were taken. Still watching.", priority="low")
    return True


def departed():
    return datetime.now(timezone.utc) > datetime.fromisoformat(DEPARTURE + ":00+01:00")


def main():
    if os.environ.get("TEST_ALERT") == "1":  # same format and priority as a real alert
        seat_alert({"Business": {"seats": 1, "price": 1979}},
                   title=f"TEST - Seat free: {TRAIN} Praha → Košice")
        return

    # Keep checking for LOOP_MINUTES (one GitHub run), every INTERVAL seconds.
    loop_until = time.time() + 60 * float(os.environ.get("LOOP_MINUTES", "0"))
    interval = int(os.environ.get("INTERVAL", "60"))
    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    if state.get("departure") != DEPARTURE:
        state = {}  # saved for another train; would suppress the first alert
    failures = 0
    # While seats stay free, repeat the urgent alert every REPEAT_MINUTES, up to
    # REPEAT_MAX times, in case the first push didn't reach the phone.
    repeat_every = 60 * float(os.environ.get("REPEAT_MINUTES", "3"))
    repeat_max = int(os.environ.get("REPEAT_MAX", "10"))
    last_sent, repeats = 0.0, 0
    while True:
        if departed():
            print("Train has departed; nothing to watch.")
            return
        try:
            free = check_seats()
            failures = 0
            stamp = datetime.now(timezone.utc).strftime("%H:%M:%S")
            print(stamp, "Relax/Business free:", free or "none", flush=True)
            if handle(free, state.get("free", {})):
                state = {"departure": DEPARTURE, "free": free, "at": datetime.now(timezone.utc).isoformat()}
                STATE.write_text(json.dumps(state) + "\n")
                last_sent, repeats = time.time(), 0
            elif free and repeats < repeat_max and time.time() - last_sent >= repeat_every:
                repeats += 1
                seat_alert(free, title=f"Still free ({repeats}/{repeat_max}): "
                                       f"{TRAIN} Praha → Košice")
                last_sent = time.time()
        except urllib.error.HTTPError as e:
            failures += 1
            print("HTTP error:", e, e.read().decode(errors="replace")[:300],
                  file=sys.stderr, flush=True)
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            failures += 1  # RegioJet slow or unreachable; try again next round
            print("RegioJet unreachable:", e, file=sys.stderr, flush=True)
        if failures == 30:  # ~30 min of nothing: tell the user once
            try:
                notify("RegioJet watcher: can't reach RegioJet",
                       "Checks have failed for about 30 minutes. Still retrying.",
                       priority="low")
            except OSError as e:
                print("ntfy unreachable:", e, file=sys.stderr, flush=True)
        if time.time() + interval > loop_until:
            return
        time.sleep(interval)


if __name__ == "__main__":
    main()

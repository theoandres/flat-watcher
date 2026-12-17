#!/usr/bin/env python3
"""Precomputes public transport travel time from every Brno stop to the places
in config.toml, using the open IDS JMK GTFS timetable.

WHY PRECOMPUTE INSTEAD OF ASKING IDOS
-------------------------------------
IDOS has no public API and scraping it for every listing is fragile. The IDS JMK
timetable is open GTFS, and there are only a few fixed places, so it is enough
to compute "how long from this stop to the place" ONCE for every stop, and for a
listing just look at the stops within walking distance.

HOW
---
Backward Connection Scan (CSA) for a typical weekday (the next Wednesday) and a
set of arrival times (every 5 or 15 minutes inside each place's window). Travel
time = actual arrival - departure, so waiting at the destination isn't counted,
only riding, transfers and waiting for transfers. Transfers: at least 1 minute
at the same stop, walking between stops up to 400 m (straight line x 1.25 at
80 m/min), plus transfers.txt. Walking to the first stop and from the last one
is counted the same way. (Verified against IDOS: within 1-2 minutes.)

Output: transit.json (a few hundred kB). Takes ~30 s.

  python3 transit.py              recompute
  python3 transit.py --if-needed  recompute only if places changed or it's older than 7 days
"""
import csv, hashlib, io, json, math, os, sys, time, tomllib, urllib.request, unicodedata, re, zipfile
from array import array
from datetime import date, timedelta

GTFS_URL = os.environ.get("GTFS_URL", "https://kordis-jmk.cz/gtfs/gtfs.zip")
HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.environ.get("MHD_JSON", os.path.join(HERE, "..", "state", "transit.json"))
CONFIG_PATH = os.environ.get("CONFIG", os.path.join(HERE, "..", "config.toml"))
BBOX = (49.08, 16.40, 49.32, 16.82)          # Brno-město s rezervou
WALK_SPEED = 80.0                             # m/min
DETOUR = 1.25                                 # vzdušná čára → skutečná chůze
FOOT_MAX = 400                                # m mezi zastávkami při přestupu
LAST_MILE = 1200                              # m od zastávky do cíle
BOARD = 60                                    # s na zastávce před odjezdem

def _place_key(name):
    # must match watcher._place_key
    k = re.sub(r"[^a-z0-9]+", "-", unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()).strip("-")
    return k or "place"


def _times(a, b):
    """Arrival times between a and b ("08:00", "09:30"): every 5 min for windows up
    to 2 h, else every 15 min (keeps the run short for long windows)."""
    t0, t1 = (int(x.split(":")[0]) * 60 + int(x.split(":")[1]) for x in (a, b))
    if t1 < t0:
        t0, t1 = t1, t0
    step = 5 if t1 - t0 <= 120 else 15
    return [f"{t // 60}:{t % 60:02d}" for t in range(t0, t1 + 1, step)]


def load_targets():
    with open(CONFIG_PATH, "rb") as f:
        cfg = tomllib.load(f)
    out = {}
    for pl in ((cfg.get("location") or {}).get("places") or []):
        k = _place_key(pl["name"])
        while k in out:
            k += "-2"
        a, b = str(pl.get("arrive_from", "08:00")), str(pl.get("arrive_to", "09:00"))
        out[k] = {"name": pl["name"], "lat": float(pl["lat"]), "lon": float(pl["lon"]),
                  "arrive": _times(a, b), "popis": f"weekday, arriving {a}-{b}"}
    return out


TARGETS = load_targets()
TARGETS_HASH = hashlib.sha1(json.dumps(TARGETS, sort_keys=True).encode()).hexdigest()[:12]


def needed():
    try:
        m = json.load(open(OUT))
    except Exception:
        return True
    return m.get("targets_hash") != TARGETS_HASH or time.time() - m.get("generated", 0) > 7 * 86400


def hms(s):
    h, m, *sec = s.split(":")
    return int(h) * 3600 + int(m) * 60 + (int(sec[0]) if sec else 0)


def dist(la1, lo1, la2, lo2):
    x = math.radians(lo2 - lo1) * math.cos(math.radians((la1 + la2) / 2))
    y = math.radians(la2 - la1)
    return 6371000 * math.hypot(x, y)


def walk_s(m):
    return m * DETOUR / WALK_SPEED * 60


def pick_day(z):
    """Nejbližší středa, pro kterou jízdní řád platí (středa = typický den bez výluk o víkendu)."""
    d = date.today() + timedelta(days=1)
    while d.weekday() != 2:
        d += timedelta(days=1)
    return d


def main():
    t0 = time.time()
    if not TARGETS:
        print("transit: no places in config.toml, nothing to compute")
        os.makedirs(os.path.dirname(OUT) or ".", exist_ok=True)
        json.dump({"generated": int(time.time()), "targets_hash": TARGETS_HASH, "stops": [], "names": [], "targets": {}}, open(OUT, "w"))
        return
    raw = urllib.request.urlopen(urllib.request.Request(GTFS_URL, headers={"User-Agent": "flat-watcher"}), timeout=120).read()
    z = zipfile.ZipFile(io.BytesIO(raw))
    rd = lambda n: csv.DictReader(io.TextIOWrapper(z.open(n), encoding="utf-8-sig"))
    cal = list(rd("calendar.txt"))
    cdates = list(rd("calendar_dates.txt")) if "calendar_dates.txt" in z.namelist() else []
    trips = [(r["trip_id"], r["service_id"]) for r in rd("trips.txt")]
    def services(day):
        ds, wd = day.strftime("%Y%m%d"), day.strftime("%A").lower()
        active = {r["service_id"] for r in cal if r[wd] == "1" and r["start_date"] <= ds <= r["end_date"]}
        for r in cdates:
            if r["date"] == ds:
                (active.add if r["exception_type"] == "1" else active.discard)(r["service_id"])
        return active

    # Svátek / prázdniny / výluka → zkus další středu. Měříme proti nejplnější středě
    # z příštích 8 týdnů, ne proti celému feedu: ten obsahuje i víkendové a sváteční
    # spoje a jejich podíl se mění s každým novým jízdním řádem.
    first = pick_day(z)
    days = [first + timedelta(days=7 * i) for i in range(8)]
    counts = []
    for d in days:
        active = services(d)
        counts.append(sum(1 for _, sv in trips if sv in active))
    best = max(counts)
    if best == 0:
        sys.exit(f"the timetable covers none of the Wednesdays {days[0]}..{days[-1]}; the GTFS feed is probably outdated")
    day = next(d for d, c in zip(days, counts) if c >= 0.9 * best)
    active = services(day)
    trip_ok = {t for t, sv in trips if sv in active}
    print(f"transit: using {day} ({len(trip_ok)} trips; busiest Wednesday has {best})")
    del trips, cal, cdates

    sid, lat, lon, names = {}, [], [], []
    for r in rd("stops.txt"):
        if r.get("location_type", "0") not in ("", "0"):
            continue
        try:
            la, lo = float(r["stop_lat"]), float(r["stop_lon"])
        except ValueError:
            continue
        if BBOX[0] <= la <= BBOX[2] and BBOX[1] <= lo <= BBOX[3]:
            sid[r["stop_id"]] = len(lat); lat.append(la); lon.append(lo); names.append(r["stop_name"])
    N = len(lat)

    all_arr = [hms(a) for t in TARGETS.values() for a in t["arrive"]]
    lo_t, hi_t = min(all_arr) - 150 * 60, max(all_arr)

    # spoje: paralelní pole intů, ať to žije i ve 128 MB kontejneru
    cu, cv, cd, ca, ct = array("i"), array("i"), array("i"), array("i"), array("i")
    trip_idx, prev = {}, None
    for r in rd("stop_times.txt"):
        tr = r["trip_id"]
        if tr not in trip_ok:
            prev = None; continue
        s = sid.get(r["stop_id"])
        dep = hms(r["departure_time"] or r["arrival_time"]) if (r["departure_time"] or r["arrival_time"]) else None
        arr = hms(r["arrival_time"] or r["departure_time"]) if (r["arrival_time"] or r["departure_time"]) else None
        cur = (tr, s, dep, arr, r.get("pickup_type", "0"), r.get("drop_off_type", "0"))
        if prev and prev[0] == tr and prev[1] is not None and s is not None and prev[2] is not None and arr is not None:
            if lo_t <= prev[2] <= hi_t and prev[4] != "1" and cur[5] != "1":
                cu.append(prev[1]); cv.append(s); cd.append(prev[2]); ca.append(arr)
                ct.append(trip_idx.setdefault(tr, len(trip_idx)))
            elif lo_t <= prev[2] <= hi_t:
                # nelze nastoupit/vystoupit, ale vůz jede dál — spoj se zachová se zákazem (-1)
                cu.append(prev[1] if prev[4] != "1" else -1 - prev[1]); cv.append(s if cur[5] != "1" else -1 - s)
                cd.append(prev[2]); ca.append(arr); ct.append(trip_idx.setdefault(tr, len(trip_idx)))
        prev = cur
    order = sorted(range(len(cd)), key=lambda i: -cd[i])

    # pěší přestupy (mřížka ~500 m)
    grid = {}
    for i in range(N):
        grid.setdefault((int(lat[i] / 0.0045), int(lon[i] / 0.007)), []).append(i)
    foot = [[] for _ in range(N)]
    for i in range(N):
        gx, gy = int(lat[i] / 0.0045), int(lon[i] / 0.007)
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for j in grid.get((gx + dx, gy + dy), ()):
                    if j != i:
                        m = dist(lat[i], lon[i], lat[j], lon[j])
                        if m <= FOOT_MAX:
                            foot[i].append((j, int(walk_s(m)) + 60))
    if "transfers.txt" in z.namelist():
        for r in rd("transfers.txt"):
            a, b = sid.get(r["from_stop_id"]), sid.get(r["to_stop_id"])
            if a is not None and b is not None and a != b and r.get("min_transfer_time"):
                foot[a].append((b, int(r["min_transfer_time"])))

    out = {"generated": int(time.time()), "targets_hash": TARGETS_HASH, "day": day.isoformat(), "stops": [[round(lat[i], 6), round(lon[i], 6)] for i in range(N)],
           "names": names, "targets": {}}
    NEG = -10 ** 9
    for key, tg in TARGETS.items():
        near = [(i, walk_s(dist(lat[i], lon[i], tg["lat"], tg["lon"]))) for i in range(N)
                if dist(lat[i], lon[i], tg["lat"], tg["lon"]) <= LAST_MILE]
        table = {}
        for k, a_str in enumerate(tg["arrive"]):
            A = hms(a_str)
            S = [NEG] * N           # nejpozdější čas „stojím na zastávce a stihnu to"
            E = [0] * N             # skutečný příjezd do cíle při té volbě
            for i, w in near:
                S[i] = int(A - w); E[i] = -1 - int(w)   # záporné = „dojdu pěšky za |E|-1 s od příchodu"
            TS = {}                 # trip -> příjezd do cíle, když zůstanu sedět
            for idx in order:
                dep = cd[idx]
                if dep > A:
                    continue
                u, v, arr, trip = cu[idx], cv[idx], ca[idx], ct[idx]
                cand = None
                if trip in TS:
                    cand = TS[trip]
                if v >= 0 and arr <= S[v]:
                    e = arr - E[v] - 1 if E[v] < 0 else E[v]
                    cand = e if cand is None else min(cand, e)
                if cand is None:
                    continue
                TS[trip] = cand if trip not in TS else min(TS[trip], cand)
                if u < 0:
                    continue
                ready = dep - BOARD
                if ready > S[u]:
                    S[u], E[u] = ready, cand
                    for w, wt in foot[u]:
                        if ready - wt > S[w]:
                            S[w], E[w] = ready - wt, cand
            for i in range(N):
                if S[i] > NEG and E[i] >= 0:
                    table.setdefault(i, [None] * len(tg["arrive"]))[k] = round((E[i] - S[i]) / 60)
        out["targets"][key] = {k: tg[k] for k in ("name", "lat", "lon", "arrive", "popis")}
        out["targets"][key]["t"] = {str(i): v for i, v in table.items()}
    os.makedirs(os.path.dirname(OUT) or ".", exist_ok=True)
    tmp = OUT + ".tmp"
    json.dump(out, open(tmp, "w"), separators=(",", ":"), ensure_ascii=False)
    os.replace(tmp, OUT)
    print(f"transit: day {day}, stops {N}, connections {len(cd)}, "
          + ", ".join(f"{k}: {len(v['t'])} stops" for k, v in out["targets"].items())
          + f", {time.time() - t0:.0f} s")


# ---------------------------------------------------------------- dotaz
def load(path=OUT):
    try:
        return json.load(open(path))
    except Exception:
        return None


def travel(m, la, lo, key, radius=1000):
    """Průměrná doba cesty MHD (min) z bodu do cíle, nebo None."""
    tg = m["targets"][key]
    n = len(tg["arrive"])
    cands = []
    for i, (sla, slo) in enumerate(m["stops"]):
        if abs(sla - la) > 0.012 or abs(slo - lo) > 0.018:
            continue
        d = dist(la, lo, sla, slo)
        row = tg["t"].get(str(i))
        if d <= radius and row:
            cands.append((walk_s(d) / 60, row))
    direct = walk_s(dist(la, lo, tg["lat"], tg["lon"])) / 60
    per = []
    for k in range(n):
        best = min([w + r[k] for w, r in cands if r[k] is not None] + ([direct] if direct <= 35 else []), default=None)
        if best is not None:
            per.append(best)
    if len(per) < n / 2:
        return None
    return round(sum(per) / len(per))


if __name__ == "__main__":
    if len(sys.argv) > 2 and sys.argv[1] == "--query":
        m = load(os.environ.get("MHD_JSON", OUT))
        la, lo = map(float, sys.argv[2:4])
        print({k: travel(m, la, lo, k) for k in m["targets"]})
    elif "--if-needed" in sys.argv:
        if needed():
            main()
        else:
            print("transit: up to date")
    else:
        main()

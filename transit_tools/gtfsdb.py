"""GTFS static feeds in sqlite, plus a dependency-free GTFS-realtime reader.

One database holds every feed; every table carries a `feed` column so GO and
GRT rows can live side by side and be queried together.
"""
import csv, html, io, os, re, sqlite3, subprocess, sys, time, zipfile
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

DB_PATH = os.path.expanduser("~/.cache/transit/transit.db")

# Region of Waterloo's server offers a Diffie-Hellman key that modern OpenSSL
# rejects outright ("dh key too small"), so those fetches go through curl with
# the security level turned down rather than through urllib.
FEEDS = {
    "go": {
        "name": "GO Transit",
        "static": "https://assets.metrolinx.com/raw/upload/Documents/Metrolinx/Open%20Data/GO-GTFS.zip",
        "rt": {
            "tripupdates": "https://api.openmetrolinx.com/OpenDataAPI/api/V1/Gtfs.proto/Feed/TripUpdates?key={key}",
            "vehicles": "https://api.openmetrolinx.com/OpenDataAPI/api/V1/Gtfs.proto/Feed/VehiclePosition?key={key}",
        },
        "key_env": "METROLINX_API_KEY",
    },
    "grt": {
        "name": "Grand River Transit",
        "static": "https://webapps.regionofwaterloo.ca/api/grt-routes/api/staticfeeds/1",
        "rt": {
            "tripupdates": "https://webapps.regionofwaterloo.ca/api/grt-routes/api/tripupdates/1",
            "vehicles": "https://webapps.regionofwaterloo.ca/api/grt-routes/api/vehiclepositions/1",
            "alerts": "https://webapps.regionofwaterloo.ca/api/grt-routes/api/alerts",
        },
        "weak_dh": True,
    },
    # Toronto's schedules come off their CKAN open-data portal, where the
    # zip keeps one resource id and is overwritten in place; if that URL ever
    # 404s, the current one is in
    # api/3/action/package_show?id=ttc-routes-and-schedules. Realtime is
    # keyless. This is by far the biggest feed in the region -- loading it
    # roughly quintuples transit.db -- but it is what answers anything past
    # Union.
    "ttc": {
        "name": "TTC",
        "static": "https://ckan0.cf.opendata.inter.prod-toronto.ca/dataset/"
                  "7795b45e-e65a-4465-81fc-c36b9dfff169/resource/"
                  "cfb6b2b8-6191-41e3-bda1-b175c51148cb/download/"
                  "opendata_ttc_schedules.zip",
        "rt": {
            "tripupdates": "https://bustime.ttc.ca/gtfsrt/trips",
            "vehicles": "https://bustime.ttc.ca/gtfsrt/vehicles",
            "alerts": "https://bustime.ttc.ca/gtfsrt/alerts",
        },
    },
    # York Region Transit, the buses and Viva rapid routes north of Toronto
    # -- Vaughan, Markham, Richmond Hill, Newmarket. Both halves are keyless:
    # the schedules are the /google/ zip the agency publishes for Google Maps,
    # realtime is their own rtu.york.ca. North York itself is Toronto and so
    # belongs to the ttc feed, not this one.
    "yrt": {
        "name": "York Region Transit",
        "static": "https://www.yrt.ca/google/google_transit.zip",
        "rt": {
            "tripupdates": "https://rtu.york.ca/gtfsrealtime/TripUpdates",
            "vehicles": "https://rtu.york.ca/gtfsrealtime/VehiclePositions",
            "alerts": "https://rtu.york.ca/gtfsrealtime/ServiceAlerts",
        },
    },
    "ion": {
        "name": "ION light rail",
        "static": "https://webapps.regionofwaterloo.ca/api/grt-routes/api/staticfeeds/2",
        "rt": {
            "alerts": "https://webapps.regionofwaterloo.ca/api/grt-routes/api/alerts",
        },
        "weak_dh": True,
    },
}


def fetch(url, weak_dh=False, timeout=120):
    """Return the bytes at `url`, shelling out to curl when the TLS is antique."""
    if weak_dh:
        cmd = ["curl", "-sSfL", "--ciphers", "DEFAULT@SECLEVEL=0",
               "--max-time", str(timeout), url]
        return subprocess.run(cmd, capture_output=True, check=True).stdout
    import urllib.request
    req = urllib.request.Request(url, headers={"User-Agent": "gtfsdb/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


# ---------------------------------------------------------------- schema

SCHEMA = """
CREATE TABLE IF NOT EXISTS feeds (
  feed TEXT PRIMARY KEY, name TEXT, url TEXT, fetched_at INTEGER,
  start_date TEXT, end_date TEXT, version TEXT, bytes INTEGER);
CREATE TABLE IF NOT EXISTS agency (
  feed TEXT, agency_id TEXT, agency_name TEXT, agency_timezone TEXT);
CREATE TABLE IF NOT EXISTS routes (
  feed TEXT, route_id TEXT, route_short_name TEXT, route_long_name TEXT,
  route_type INTEGER, PRIMARY KEY (feed, route_id));
CREATE TABLE IF NOT EXISTS trips (
  feed TEXT, trip_id TEXT, route_id TEXT, service_id TEXT,
  trip_headsign TEXT, direction_id INTEGER, PRIMARY KEY (feed, trip_id));
CREATE TABLE IF NOT EXISTS stops (
  feed TEXT, stop_id TEXT, stop_code TEXT, stop_name TEXT,
  stop_lat REAL, stop_lon REAL, PRIMARY KEY (feed, stop_id));
CREATE TABLE IF NOT EXISTS stop_times (
  feed TEXT, trip_id TEXT, stop_id TEXT, stop_sequence INTEGER,
  arrival_s INTEGER, departure_s INTEGER, pickup_type INTEGER);
CREATE TABLE IF NOT EXISTS calendar (
  feed TEXT, service_id TEXT, monday INT, tuesday INT, wednesday INT,
  thursday INT, friday INT, saturday INT, sunday INT,
  start_date TEXT, end_date TEXT);
CREATE TABLE IF NOT EXISTS calendar_dates (
  feed TEXT, service_id TEXT, date TEXT, exception_type INTEGER);
"""

INDEXES = """
CREATE INDEX IF NOT EXISTS ix_st_stop ON stop_times (feed, stop_id, departure_s);
CREATE INDEX IF NOT EXISTS ix_st_trip ON stop_times (feed, trip_id, stop_sequence);
CREATE INDEX IF NOT EXISTS ix_cd ON calendar_dates (feed, date, service_id);
CREATE INDEX IF NOT EXISTS ix_cal ON calendar (feed, service_id);
CREATE INDEX IF NOT EXISTS ix_trips_route ON trips (feed, route_id);
CREATE INDEX IF NOT EXISTS ix_stops_name ON stops (feed, stop_name);
"""

# GTFS file -> (db table, [(csv column, db column)]).  Columns absent from a
# feed come through as NULL; columns the feed adds are dropped.
LOAD = {
    "agency.txt": ("agency", ["agency_id", "agency_name", "agency_timezone"]),
    "routes.txt": ("routes", ["route_id", "route_short_name", "route_long_name", "route_type"]),
    "trips.txt": ("trips", ["trip_id", "route_id", "service_id", "trip_headsign", "direction_id"]),
    "stops.txt": ("stops", ["stop_id", "stop_code", "stop_name", "stop_lat", "stop_lon"]),
    "stop_times.txt": ("stop_times", ["trip_id", "stop_id", "stop_sequence",
                                      "arrival_time", "departure_time", "pickup_type"]),
    "calendar.txt": ("calendar", ["service_id", "monday", "tuesday", "wednesday", "thursday",
                                  "friday", "saturday", "sunday", "start_date", "end_date"]),
    "calendar_dates.txt": ("calendar_dates", ["service_id", "date", "exception_type"]),
}
TIME_COLS = {"arrival_time", "departure_time"}


def connect(path=DB_PATH):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    return db


def hms_to_s(v):
    """GTFS times run past midnight: 25:30:00 is 1:30am the next day."""
    if not v:
        return None
    p = v.strip().split(":")
    try:
        return int(p[0]) * 3600 + int(p[1]) * 60 + int(p[2])
    except (ValueError, IndexError):
        return None


def load_feed(db, feed, verbose=True):
    spec = FEEDS[feed]
    raw = fetch(spec["static"], weak_dh=spec.get("weak_dh", False))
    z = zipfile.ZipFile(io.BytesIO(raw))
    names = set(z.namelist())

    for table in ("agency", "routes", "trips", "stops", "stop_times",
                  "calendar", "calendar_dates"):
        db.execute(f"DELETE FROM {table} WHERE feed = ?", (feed,))

    counts = {}
    for fname, (table, cols) in LOAD.items():
        if fname not in names:
            continue
        dbcols = ["arrival_s" if c == "arrival_time" else
                  "departure_s" if c == "departure_time" else c for c in cols]
        sql = (f"INSERT INTO {table} (feed,{','.join(dbcols)}) "
               f"VALUES ({','.join('?' * (len(cols) + 1))})")
        n = 0
        with z.open(fname) as fh:
            reader = csv.DictReader(io.TextIOWrapper(fh, "utf-8-sig"))
            batch = []
            for row in reader:
                vals = [feed]
                for c in cols:
                    v = row.get(c)
                    vals.append(hms_to_s(v) if c in TIME_COLS else (v or None))
                batch.append(vals)
                if len(batch) >= 20000:
                    db.executemany(sql, batch); n += len(batch); batch = []
            if batch:
                db.executemany(sql, batch); n += len(batch)
        counts[table] = n
        if verbose:
            print(f"  {fname:20} {n:>9,}", file=sys.stderr)

    start = end = version = None
    if "feed_info.txt" in names:
        info = next(csv.DictReader(io.StringIO(z.read("feed_info.txt").decode("utf-8-sig"))), {})
        start, end = info.get("feed_start_date"), info.get("feed_end_date")
        version = info.get("feed_version")
    if not start:  # GRT ships no feed_info; infer the window from the service dates
        row = db.execute("SELECT min(date) a, max(date) b FROM calendar_dates WHERE feed=?",
                         (feed,)).fetchone()
        start, end = row["a"], row["b"]

    db.execute("INSERT OR REPLACE INTO feeds VALUES (?,?,?,?,?,?,?,?)",
               (feed, spec["name"], spec["static"], int(time.time()),
                start, end, version, len(raw)))
    db.executescript(INDEXES)
    db.commit()
    return counts


# ---------------------------------------------------------------- queries

WEEKDAY = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


def services_on(db, feed, d):
    """Service ids running on date `d`, from calendar.txt and/or its exceptions."""
    ymd = d.strftime("%Y%m%d")
    ids = set()
    col = WEEKDAY[d.weekday()]
    for r in db.execute(
            f"SELECT service_id FROM calendar WHERE feed=? AND {col}='1' "
            "AND start_date<=? AND end_date>=?", (feed, ymd, ymd)):
        ids.add(r["service_id"])
    for r in db.execute("SELECT service_id, exception_type FROM calendar_dates "
                        "WHERE feed=? AND date=?", (feed, ymd)):
        if str(r["exception_type"]) == "1":
            ids.add(r["service_id"])
        else:
            ids.discard(r["service_id"])
    return ids


def find_stops(db, query, feed=None, limit=20):
    """Stops whose name contains `query`, best match first.

    An exact name beats a prefix beats a substring, and among equals the
    shorter name wins -- so "Union Station" lands on the station itself
    rather than on "Union Station Bus Terminal".
    """
    sql = ("SELECT feed, stop_id, stop_code, stop_name, stop_lat, stop_lon FROM stops "
           "WHERE stop_name LIKE ?")
    args = [f"%{query}%"]
    if feed:
        sql += " AND feed=?"; args.append(feed)
    sql += (" ORDER BY CASE WHEN lower(stop_name) = lower(?) THEN 0 "
            "WHEN lower(stop_name) LIKE lower(?) THEN 1 ELSE 2 END, "
            "length(stop_name), feed, stop_name LIMIT ?")
    args += [query, f"{query}%", limit]
    return db.execute(sql, args).fetchall()


def feed_tz(db, feed):
    """The feed's own clock.  A UTC host must still answer in Toronto time."""
    row = db.execute("SELECT agency_timezone t FROM agency WHERE feed=? AND t IS NOT NULL",
                     (feed,)).fetchone()
    return ZoneInfo(row["t"] if row else "America/Toronto")


def feed_list(db, feed):
    """One feed name, several, or every loaded feed when nothing is named.

    Stop ids are only unique within a feed -- GRT 4023 is Columbia / Sundew
    and YRT has a 4023 of its own -- so a caller that has already worked out
    which feeds a stop belongs to must be able to say so.
    """
    if not feed:
        return [r["feed"] for r in db.execute("SELECT feed FROM feeds")]
    return [feed] if isinstance(feed, str) else list(feed)


def departures(db, stop_ids, when=None, feed=None, route=None, limit=10, window_h=6):
    """Scheduled departures at or after `when` (an aware datetime, default now).

    Yesterday's services are searched too, because a trip stamped 25:30:00
    belongs to yesterday's service day but departs after midnight today.
    """
    when = when or datetime.now(timezone.utc)
    feeds = feed_list(db, feed)
    out = []
    for f in feeds:
        tz = feed_tz(db, f)
        local = when.astimezone(tz).replace(tzinfo=None)
        for back in (0, 1):
            day = (local - timedelta(days=back)).date()
            rel = (local - datetime.combine(day, datetime.min.time())).total_seconds()
            svc = services_on(db, f, day)
            if not svc:
                continue
            ph_stop = ",".join("?" * len(stop_ids))
            ph_svc = ",".join("?" * len(svc))
            sql = (f"SELECT st.departure_s, st.stop_id, s.stop_name, t.trip_id, "
                   f"t.trip_headsign, r.route_short_name, r.route_long_name, r.route_id "
                   f"FROM stop_times st "
                   f"JOIN trips t ON t.feed=st.feed AND t.trip_id=st.trip_id "
                   f"JOIN routes r ON r.feed=t.feed AND r.route_id=t.route_id "
                   f"JOIN stops s ON s.feed=st.feed AND s.stop_id=st.stop_id "
                   f"WHERE st.feed=? AND st.stop_id IN ({ph_stop}) "
                   f"AND st.departure_s >= ? AND st.departure_s < ? "
                   f"AND (st.pickup_type IS NULL OR st.pickup_type != '1') "
                   f"AND t.service_id IN ({ph_svc})")
            args = [f, *stop_ids, rel, rel + window_h * 3600, *svc]
            if route:
                sql += " AND (r.route_short_name=? OR r.route_id=?)"
                args += [route, route]
            sql += " ORDER BY st.departure_s LIMIT ?"
            args.append(limit * 3)
            midnight = datetime.combine(day, datetime.min.time(), tzinfo=tz)
            for r in db.execute(sql, args):
                out.append({
                    "feed": f,
                    "when": midnight + timedelta(seconds=r["departure_s"]),
                    "stop_id": r["stop_id"], "stop_name": r["stop_name"],
                    "trip_id": r["trip_id"], "headsign": r["trip_headsign"],
                    "route": r["route_short_name"] or r["route_id"],
                    "route_long": r["route_long_name"],
                })
    out.sort(key=lambda d: d["when"])
    return out[:limit]


def trips_between(db, from_ids, to_ids, when=None, feed=None, route=None,
                  limit=8, window_h=8):
    """Departures from one stop group that later reach another on the same trip."""
    when = when or datetime.now(timezone.utc)
    feeds = feed_list(db, feed)
    out = []
    for f in feeds:
        tz = feed_tz(db, f)
        local = when.astimezone(tz).replace(tzinfo=None)
        for back in (0, 1):
            day = (local - timedelta(days=back)).date()
            rel = (local - datetime.combine(day, datetime.min.time())).total_seconds()
            svc = services_on(db, f, day)
            if not svc:
                continue
            sql = (f"SELECT a.departure_s dep, b.arrival_s arr, a.stop_id a_stop, "
                   f"b.stop_id b_stop, t.trip_id, t.trip_headsign, "
                   f"r.route_short_name, r.route_long_name, r.route_id "
                   f"FROM stop_times a "
                   f"JOIN stop_times b ON b.feed=a.feed AND b.trip_id=a.trip_id "
                   f"  AND b.stop_sequence > a.stop_sequence "
                   f"JOIN trips t ON t.feed=a.feed AND t.trip_id=a.trip_id "
                   f"JOIN routes r ON r.feed=t.feed AND r.route_id=t.route_id "
                   f"WHERE a.feed=? AND a.stop_id IN ({','.join('?' * len(from_ids))}) "
                   f"AND b.stop_id IN ({','.join('?' * len(to_ids))}) "
                   f"AND a.departure_s >= ? AND a.departure_s < ? "
                   f"AND t.service_id IN ({','.join('?' * len(svc))})")
            args = [f, *from_ids, *to_ids, rel, rel + window_h * 3600, *svc]
            if route:
                sql += " AND (r.route_short_name=? OR r.route_id=?)"
                args += [route, route]
            sql += " ORDER BY a.departure_s LIMIT ?"
            args.append(limit * 3)
            midnight = datetime.combine(day, datetime.min.time(), tzinfo=tz)
            for r in db.execute(sql, args):
                out.append({
                    "feed": f, "trip_id": r["trip_id"],
                    "dep": midnight + timedelta(seconds=r["dep"]),
                    "arr": midnight + timedelta(seconds=r["arr"]),
                    "from_stop": r["a_stop"], "to_stop": r["b_stop"],
                    "headsign": r["trip_headsign"],
                    "route": r["route_short_name"] or r["route_id"],
                    "route_long": r["route_long_name"],
                })
    out.sort(key=lambda d: d["dep"])
    return out[:limit]


# ------------------------------------------------- GTFS-realtime, no deps
#
# Rather than pull in protobuf bindings, decode the wire format directly and
# read fields by number.  Field numbers are from the gtfs-realtime spec.

def _varint(b, i):
    r = s = 0
    while True:
        x = b[i]; i += 1
        r |= (x & 0x7F) << s
        if not x & 0x80:
            return r, i
        s += 7


def pb(b):
    """Decode one protobuf message into {field_number: [value, ...]}."""
    out, i, n = {}, 0, len(b)
    while i < n:
        k, i = _varint(b, i)
        f, w = k >> 3, k & 7
        if w == 0:
            v, i = _varint(b, i)
        elif w == 2:
            ln, i = _varint(b, i); v = b[i:i + ln]; i += ln
        elif w == 5:
            v = int.from_bytes(b[i:i + 4], "little"); i += 4
        elif w == 1:
            v = int.from_bytes(b[i:i + 8], "little"); i += 8
        else:
            break
        out.setdefault(f, []).append(v)
    return out


def _one(m, f):
    v = m.get(f)
    return v[0] if v else None


def _i32(v):
    return v - (1 << 64) if v is not None and v >= (1 << 63) else v


def _text(b):
    """TranslatedString -> the first translation's text, HTML stripped.

    GRT sends its alert bodies as HTML fragments, which read badly in a
    terminal and worse in a chat message.
    """
    tr = _one(pb(b), 1)
    if not tr:
        return None
    t = (_one(pb(tr), 1) or b"").decode("utf-8", "replace")
    t = re.sub(r"<br\s*/?>", " ", t, flags=re.I)
    t = re.sub(r"<[^>]+>", "", t)
    return re.sub(r"\s+", " ", html.unescape(t)).strip()


KEYRING_SERVICE = "openmetrolinx"


def _keyring_key(feed):
    """Optional: the API key may live in the desktop keyring instead of the env."""
    try:
        import keyring
        return keyring.get_password(KEYRING_SERVICE, os.environ.get("USER", "")) or ""
    except Exception:
        return ""


def out_of_window(db, feeds, when):
    """The loaded feeds whose service window does not contain `when`.

    Returns [(feed, start_date, end_date)]. An agency can publish a board
    that starts days from now -- Toronto routinely does -- and a query inside
    that gap comes back empty for want of data, not for want of buses. The
    difference matters to anyone reading the answer, so callers say which one
    it is rather than printing "nothing scheduled" for both.
    """
    day = when.strftime("%Y%m%d")
    gaps = []
    for feed in sorted(set(feeds)):
        row = db.execute(
            "SELECT start_date, end_date FROM feeds WHERE feed=?", (feed,)
        ).fetchone()
        if not row or not row["start_date"]:
            continue
        if day < row["start_date"] or (row["end_date"] and day > row["end_date"]):
            gaps.append((feed, row["start_date"], row["end_date"]))
    return gaps


def rt_url(feed, kind):
    spec = FEEDS[feed]
    url = spec.get("rt", {}).get(kind)
    if not url:
        return None, None
    if "{key}" in url:
        key = os.environ.get(spec.get("key_env", ""), "") or _keyring_key(feed)
        if not key:
            raise RuntimeError(
                f"{feed} realtime needs an API key -- set ${spec['key_env']}, or store "
                f"it as keyring service {KEYRING_SERVICE!r} "
                "(register free at api.openmetrolinx.com)")
        url = url.format(key=key)
    return url, spec.get("weak_dh", False)


def trip_updates(feed):
    """{(trip_id, stop_id): delay_seconds} plus {(trip_id, stop_id): epoch}."""
    url, weak = rt_url(feed, "tripupdates")
    if not url:
        return {}
    msg = pb(fetch(url, weak_dh=weak))
    updates = {}
    for ent in msg.get(2, []):
        tu = _one(pb(ent), 3)
        if not tu:
            continue
        tu = pb(tu)
        trip = pb(_one(tu, 1) or b"")
        trip_id = (_one(trip, 1) or b"").decode()
        trip_delay = _i32(_one(tu, 5))
        for stu in tu.get(2, []):
            stu = pb(stu)
            stop_id = (_one(stu, 4) or b"").decode()
            ev = pb(_one(stu, 3) or _one(stu, 2) or b"")
            delay, tstamp = _i32(_one(ev, 1)), _one(ev, 2)
            if delay is None:
                delay = trip_delay
            if trip_id and stop_id:
                updates[(trip_id, stop_id)] = {"delay": delay, "time": tstamp}
    return updates


def alerts(feed):
    url, weak = rt_url(feed, "alerts")
    if not url:
        return []
    msg = pb(fetch(url, weak_dh=weak))
    out = []
    for ent in msg.get(2, []):
        al = _one(pb(ent), 5)
        if not al:
            continue
        al = pb(al)
        routes = []
        for ie in al.get(5, []):
            ie = pb(ie)
            rid = _one(ie, 2)
            if rid:
                routes.append(rid.decode())
        out.append({
            # GRT leaves the header empty and puts everything in the body,
            # so callers should fall back to the description.
            "header": _text(_one(al, 10) or b"") or "",
            "description": _text(_one(al, 11) or b"") or "",
            "routes": routes,
            "effect": _one(al, 7),
        })
    return out

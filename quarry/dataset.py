"""Builds the demo warehouse: Brightwave Fitness, a fictional chain of six gyms.

The data is synthetic but has real patterns in it, so questions have
interesting answers:
  * sign-ups spike every January (New Year resolutions)
  * Basic and Student plans churn more; referral members churn least
  * Brightwave Harbor (Seattle) only opened in February 2025
  * early-morning classes have more no-shows
  * about 2.5% of payments are refunded and 2.5% fail

Everything is generated from a fixed seed, so every run builds the same database.
"""
from __future__ import annotations

import random
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path

ANCHOR = date(2026, 6, 30)          # "today" inside the dataset
START = date(2024, 7, 1)            # first day of the activity window

SCHEMA = """
CREATE TABLE locations (
    location_id INTEGER PRIMARY KEY,
    name        TEXT NOT NULL,
    city        TEXT NOT NULL,
    opened_on   TEXT NOT NULL,
    capacity    INTEGER NOT NULL
);
CREATE TABLE plans (
    plan_id       INTEGER PRIMARY KEY,
    name          TEXT NOT NULL,
    monthly_price REAL NOT NULL,
    includes_classes INTEGER NOT NULL
);
CREATE TABLE members (
    member_id    INTEGER PRIMARY KEY,
    full_name    TEXT NOT NULL,
    email        TEXT NOT NULL,
    phone        TEXT NOT NULL,
    gender       TEXT NOT NULL,
    birth_year   INTEGER NOT NULL,
    location_id  INTEGER NOT NULL REFERENCES locations(location_id),
    plan_id      INTEGER NOT NULL REFERENCES plans(plan_id),
    joined_on    TEXT NOT NULL,
    cancelled_on TEXT,
    acquisition_channel TEXT NOT NULL
);
CREATE TABLE trainers (
    trainer_id  INTEGER PRIMARY KEY,
    name        TEXT NOT NULL,
    location_id INTEGER NOT NULL REFERENCES locations(location_id),
    specialty   TEXT NOT NULL,
    hourly_rate REAL NOT NULL,
    hired_on    TEXT NOT NULL
);
CREATE TABLE classes (
    class_id    INTEGER PRIMARY KEY,
    location_id INTEGER NOT NULL REFERENCES locations(location_id),
    trainer_id  INTEGER NOT NULL REFERENCES trainers(trainer_id),
    class_type  TEXT NOT NULL,
    starts_at   TEXT NOT NULL,
    capacity    INTEGER NOT NULL
);
CREATE TABLE bookings (
    booking_id INTEGER PRIMARY KEY,
    class_id   INTEGER NOT NULL REFERENCES classes(class_id),
    member_id  INTEGER NOT NULL REFERENCES members(member_id),
    booked_at  TEXT NOT NULL,
    attended   INTEGER NOT NULL
);
CREATE TABLE checkins (
    checkin_id    INTEGER PRIMARY KEY,
    member_id     INTEGER NOT NULL REFERENCES members(member_id),
    location_id   INTEGER NOT NULL REFERENCES locations(location_id),
    checked_in_at TEXT NOT NULL
);
CREATE TABLE payments (
    payment_id INTEGER PRIMARY KEY,
    member_id  INTEGER NOT NULL REFERENCES members(member_id),
    paid_on    TEXT NOT NULL,
    amount     REAL NOT NULL,
    kind       TEXT NOT NULL,
    status     TEXT NOT NULL
);
CREATE INDEX ix_members_location ON members(location_id);
CREATE INDEX ix_members_plan ON members(plan_id);
CREATE INDEX ix_classes_location ON classes(location_id);
CREATE INDEX ix_classes_start ON classes(starts_at);
CREATE INDEX ix_bookings_class ON bookings(class_id);
CREATE INDEX ix_bookings_member ON bookings(member_id);
CREATE INDEX ix_checkins_member ON checkins(member_id);
CREATE INDEX ix_checkins_time ON checkins(checked_in_at);
CREATE INDEX ix_payments_member ON payments(member_id);
CREATE INDEX ix_payments_date ON payments(paid_on);
"""

LOCATIONS = [
    (1, "Brightwave Downtown", "Austin", "2019-03-01", 220),
    (2, "Brightwave Riverside", "Austin", "2021-06-01", 160),
    (3, "Brightwave Midtown", "Denver", "2020-01-15", 200),
    (4, "Brightwave Lakeside", "Chicago", "2018-09-01", 250),
    (5, "Brightwave Uptown", "Chicago", "2022-04-01", 180),
    (6, "Brightwave Harbor", "Seattle", "2025-02-01", 170),
]
# relative pull of each location for new members
LOCATION_WEIGHT = {1: 1.35, 2: 0.8, 3: 1.0, 4: 1.2, 5: 0.75, 6: 1.1}

PLANS = [
    (1, "Basic", 29.0, 0),
    (2, "Plus", 49.0, 1),
    (3, "Premium", 79.0, 1),
    (4, "Student", 19.0, 0),
]
PLAN_WEIGHT = {1: 0.34, 2: 0.33, 3: 0.18, 4: 0.15}
PLAN_MONTHLY_CHURN = {1: 0.045, 2: 0.028, 3: 0.018, 4: 0.055}

CHANNELS = {"referral": 0.18, "instagram": 0.24, "google_ads": 0.22, "walk_in": 0.21, "corporate": 0.15}
CHANNEL_CHURN_MULT = {"referral": 0.6, "instagram": 1.25, "google_ads": 1.1, "walk_in": 1.0, "corporate": 0.75}

CLASS_TYPES = ["Yoga", "HIIT", "Spin", "Pilates", "Strength", "Boxing"]
CLASS_POPULARITY = {"Yoga": 1.25, "HIIT": 1.2, "Spin": 1.0, "Pilates": 0.9, "Strength": 0.85, "Boxing": 0.75}
CLASS_SLOTS = [6, 7, 12, 17, 18, 19]          # start hours

FIRST = ["Aarav", "Maya", "Liam", "Sofia", "Noah", "Priya", "Ethan", "Zara", "Lucas", "Ava", "Arjun", "Chloe",
         "Mateo", "Isla", "Kenji", "Nia", "Omar", "Elena", "Ravi", "Grace", "Diego", "Hana", "Samuel", "Leah",
         "Yusuf", "Mila", "Theo", "Anika", "Caleb", "Rosa", "Felix", "Imani", "Jonah", "Lena", "Kofi", "Ruby"]
LAST = ["Patel", "Garcia", "Nguyen", "Kim", "Okafor", "Silva", "Chen", "Haddad", "Novak", "Reyes", "Iyer",
        "Murphy", "Sato", "Mensah", "Rossi", "Kowalski", "Ali", "Brooks", "Fischer", "Lopez", "Das", "Ward"]
TRAINER_NAMES = ["Dana Whitfield", "Marco Bellini", "Tasha Greene", "Raj Malhotra", "Ingrid Holm", "Leo Park",
                 "Carmen Ortiz", "Victor Hale", "Sunita Rao", "Ben Adler", "Keiko Mori", "Andre Lewis",
                 "Fatima Noor", "Owen Price", "Lucia Ferrer", "Gabe Turner", "Mei Lin", "Jordan Blake"]


_USED_NAMES: set[str] = set()


def _d(x: date) -> str:
    return x.isoformat()


def _ts(x: datetime) -> str:
    return x.strftime("%Y-%m-%d %H:%M:%S")


def _pick(rng: random.Random, weights: dict):
    keys = list(weights)
    return rng.choices(keys, weights=[weights[k] for k in keys])[0]


def _add_months(d: date, n: int) -> date:
    m = d.month - 1 + n
    y = d.year + m // 12
    m = m % 12 + 1
    day = min(d.day, 28)
    return date(y, m, day)


def build(db_path: str | Path, seed: int = 42) -> Path:
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()
    rng = random.Random(seed)
    _USED_NAMES.clear()
    con = sqlite3.connect(db_path)
    con.executescript(SCHEMA)
    con.executemany("INSERT INTO locations VALUES (?,?,?,?,?)", LOCATIONS)
    con.executemany("INSERT INTO plans VALUES (?,?,?,?)", PLANS)
    opened = {lid: date.fromisoformat(o) for lid, _, _, o, _ in LOCATIONS}

    # ---- trainers: three per location -------------------------------------------------
    trainers = []
    tid = 1
    for lid, *_ in LOCATIONS:
        for k in range(3):
            name = TRAINER_NAMES[tid - 1]
            spec = CLASS_TYPES[(tid * 5 + k) % len(CLASS_TYPES)]
            hired = max(opened[lid], date(2019, 1, 1)) + timedelta(days=rng.randint(0, 400))
            trainers.append((tid, name, lid, spec, float(rng.choice([32, 38, 45, 52, 60, 68])), _d(hired)))
            tid += 1
    con.executemany("INSERT INTO trainers VALUES (?,?,?,?,?,?)", trainers)
    trainers_by_loc: dict[int, list] = {}
    for t in trainers:
        trainers_by_loc.setdefault(t[2], []).append(t)

    # ---- members ----------------------------------------------------------------------
    members = []
    mid = 1
    # legacy members who joined before the activity window
    for _ in range(420):
        lid = _pick(rng, {k: v for k, v in LOCATION_WEIGHT.items() if k != 6})
        joined = date(2022, 1, 1) + timedelta(days=rng.randint(0, (START - date(2022, 1, 1)).days - 1))
        joined = max(joined, opened[lid])
        members.append(_new_member(rng, mid, lid, joined))
        mid += 1
    # members who joined during the window, with a January spike and steady growth
    day = START
    while day <= ANCHOR:
        base = 1.55 + 0.6 * ((day - START).days / 730)
        if day.month == 1:
            base *= 2.1
        elif day.month in (2, 9):
            base *= 1.3
        elif day.month in (7, 12):
            base *= 0.75
        for _ in range(_poisson(rng, base)):
            weights = {k: v for k, v in LOCATION_WEIGHT.items() if opened[k] <= day}
            if 6 in weights and day < date(2025, 5, 1):
                weights[6] = 1.8          # opening buzz
            lid = _pick(rng, weights)
            members.append(_new_member(rng, mid, lid, day))
            mid += 1
        day += timedelta(days=1)
    con.executemany("INSERT INTO members VALUES (?,?,?,?,?,?,?,?,?,?,?)", members)

    # ---- payments ---------------------------------------------------------------------
    plan_price = {p[0]: p[2] for p in PLANS}
    payments = []
    pid = 1
    for m in members:
        member_id, plan_id = m[0], m[7]
        joined = date.fromisoformat(m[8])
        end = date.fromisoformat(m[9]) if m[9] else ANCHOR
        k = 0
        while True:
            due = _add_months(joined, k)
            k += 1
            if due > end:
                break
            if due < START:
                continue
            r = rng.random()
            status = "paid" if r < 0.95 else ("refunded" if r < 0.975 else "failed")
            payments.append((pid, member_id, _d(due), plan_price[plan_id], "subscription", status))
            pid += 1
            if plan_id in (2, 3) and rng.random() < (0.22 if plan_id == 3 else 0.09):
                for _ in range(rng.randint(1, 3)):
                    pt_day = due + timedelta(days=rng.randint(1, 26))
                    if pt_day <= min(end, ANCHOR):
                        st = "paid" if rng.random() < 0.97 else "refunded"
                        payments.append((pid, member_id, _d(pt_day), float(rng.choice([60, 75, 90])),
                                         "personal_training", st))
                        pid += 1
            if rng.random() < 0.05:
                md = due + timedelta(days=rng.randint(0, 25))
                if md <= min(end, ANCHOR):
                    payments.append((pid, member_id, _d(md), float(rng.choice([18, 25, 32, 45])), "merch", "paid"))
                    pid += 1
    con.executemany("INSERT INTO payments VALUES (?,?,?,?,?,?)", payments)

    # ---- check-ins --------------------------------------------------------------------
    checkins = []
    cid = 1
    for m in members:
        member_id, lid, plan_id = m[0], m[6], m[7]
        joined = date.fromisoformat(m[8])
        end = date.fromisoformat(m[9]) if m[9] else ANCHOR
        start = max(joined, START)
        if start > end:
            continue
        weekly = rng.uniform(0.4, 2.6) * (1.15 if plan_id == 3 else 1.0)
        d = start
        while d <= end:
            # motivation fades a little with tenure, and January is busy
            tenure_months = (d - joined).days / 30
            rate = weekly / 7 * max(0.55, 1 - 0.015 * tenure_months) * (1.25 if d.month == 1 else 1.0)
            if rng.random() < rate:
                hour = rng.choices([6, 7, 8, 12, 17, 18, 19, 20], weights=[9, 11, 6, 8, 13, 16, 12, 6])[0]
                at = datetime(d.year, d.month, d.day, hour, rng.randint(0, 59), rng.randint(0, 59))
                visit_loc = lid if rng.random() < 0.9 else rng.choice([x[0] for x in LOCATIONS if opened[x[0]] <= d])
                checkins.append((cid, member_id, visit_loc, _ts(at)))
                cid += 1
            d += timedelta(days=1)
    con.executemany("INSERT INTO checkins VALUES (?,?,?,?)", checkins)

    # ---- classes and bookings -----------------------------------------------------------
    members_by_loc: dict[int, list] = {}
    for m in members:
        members_by_loc.setdefault(m[6], []).append(m)
    classes, bookings = [], []
    clid, bid = 1, 1
    d = START
    while d <= ANCHOR:
        for lid, *_ in LOCATIONS:
            if opened[lid] > d:
                continue
            for hour in rng.sample(CLASS_SLOTS, 2):
                trainer = rng.choice(trainers_by_loc[lid])
                ctype = trainer[3] if rng.random() < 0.5 else _pick(rng, CLASS_POPULARITY)
                cap = rng.choice([16, 20, 24, 30])
                starts = datetime(d.year, d.month, d.day, hour, 0, 0)
                classes.append((clid, lid, trainer[0], ctype, _ts(starts), cap))
                demand = CLASS_POPULARITY[ctype] * (1.2 if hour in (17, 18) else 1.0) * (1.2 if d.month == 1 else 1)
                n = min(cap, max(2, int(rng.gauss(cap * 0.55 * demand, 3))))
                pool = members_by_loc[lid]
                seen = set()
                tries = 0
                while len(seen) < n and tries < n * 6:
                    tries += 1
                    m = rng.choice(pool)
                    j = date.fromisoformat(m[8])
                    e = date.fromisoformat(m[9]) if m[9] else ANCHOR
                    if not (j <= d <= e) or m[0] in seen:
                        continue
                    seen.add(m[0])
                    show = 0.70 if hour in (6, 7) else 0.86
                    booked = starts - timedelta(hours=rng.randint(2, 96))
                    bookings.append((bid, clid, m[0], _ts(booked), 1 if rng.random() < show else 0))
                    bid += 1
                clid += 1
        d += timedelta(days=1)
    con.executemany("INSERT INTO classes VALUES (?,?,?,?,?,?)", classes)
    con.executemany("INSERT INTO bookings VALUES (?,?,?,?,?)", bookings)
    con.commit()
    con.close()
    return db_path


def _poisson(rng: random.Random, lam: float) -> int:
    # Knuth's method; fine for small lambda
    import math
    L, k, p = math.exp(-lam), 0, 1.0
    while True:
        p *= rng.random()
        if p <= L:
            return k
        k += 1


def _new_member(rng: random.Random, mid: int, lid: int, joined: date) -> tuple:
    first, last = rng.choice(FIRST), rng.choice(LAST)
    full = f"{first} {last}"
    letters = iter("ABCDEFGHJKLMNPRSTVW")
    while full in _USED_NAMES:            # keep names unique so grouping by name is safe
        full = f"{first} {next(letters)}. {last}"
    _USED_NAMES.add(full)
    plan = _pick(rng, PLAN_WEIGHT)
    channel = _pick(rng, CHANNELS)
    if plan == 4:
        birth = rng.randint(2000, 2007)
    else:
        birth = rng.randint(1962, 2004)
    gender = rng.choices(["F", "M", "X"], weights=[49, 48, 3])[0]
    # walk month by month and roll for cancellation
    monthly = PLAN_MONTHLY_CHURN[plan] * CHANNEL_CHURN_MULT[channel]
    cancelled = None
    k = 1
    while True:
        d = _add_months(joined, k)
        if d > ANCHOR:
            break
        if rng.random() < monthly * (1.6 if k <= 3 else 1.0):
            cancelled = d + timedelta(days=rng.randint(0, 20))
            if cancelled > ANCHOR:
                cancelled = None
            break
        k += 1
    email = f"{first}.{last}{mid}@example.com".lower()
    phone = f"555-{rng.randint(1000, 9999)}"
    return (mid, full, email, phone, gender, birth, lid, plan, _d(joined),
            _d(cancelled) if cancelled else None, channel)


if __name__ == "__main__":
    import sys
    out = build(sys.argv[1] if len(sys.argv) > 1 else "data/brightwave.db")
    print(f"built {out}")

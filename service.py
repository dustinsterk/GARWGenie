"""Service reminders for the GARW IC7: the list of service items kept on the unit, and when each is due.

The list lives on the unit as /opt/IC7/service.txt, one item per line:

    # GARW service reminders — written by GARW Genie
    format=1
    units=mi
    # item | done odo | done date | every odo | every months | warn odo | warn days
    Engine oil & filter|45200|2026-11-01|5000|12|500|30
    Brake fluid||2025-03-01||24||30

Any column may be empty. GARW Genie edits it; the IC7 firmware reads it at ignition-on and shows items due by
the odometer (done odo + every odo, warned warn odo ahead) in its warning overlay. The IC7 has no clock, so it
ignores the date columns: those rules (oil once a year even under the mileage, brake fluid every 2 years, tyre
age) are checked in GARW Genie only, against the computer's date.
"""
from __future__ import annotations

import calendar
import re
from dataclasses import dataclass, replace
from datetime import date
from typing import List, Optional, Tuple

SERVICE_FILE = "/opt/IC7/service.txt"
FORMAT = 1
KM_PER_MI = 1.609344
MAX_NAME = 32

HEADER = ("# GARW service reminders - written by GARW Genie. The IC7 warns at ignition-on when an item is due by\n"
          "# its odometer; the date columns are for GARW Genie (the IC7 has no clock).\n"
          "# item | done odo | done date | every odo | every months | warn odo | warn days   (any may be empty)\n")


@dataclass
class ServiceItem:
    name: str
    done_odo: Optional[int] = None        # odometer when last done (the file's units)
    done_date: Optional[date] = None      # when last done
    every_odo: Optional[int] = None       # distance between services
    every_months: Optional[int] = None    # calendar months between services
    warn_odo: Optional[int] = None        # warn this far before the due distance
    warn_days: Optional[int] = None       # warn this many days before the due date


#: ready-made items: (name, every miles, every months, warn miles, warn days). Generic intervals — the car's own
#: service schedule wins; every value can be changed after adding.
PRESETS: List[Tuple[str, Optional[int], Optional[int], Optional[int], Optional[int]]] = [
    ("Engine oil & filter", 5000, 12, 500, 30),
    ("Gearbox oil", 30000, 48, 1000, 60),
    ("Differential oil", 30000, 48, 1000, 60),
    ("Brake fluid", None, 24, None, 30),
    ("Clutch fluid", None, 24, None, 30),
    ("Coolant", None, 48, None, 60),
    ("Spark plugs", 30000, 48, 1000, 60),
    ("Air filter", 15000, 24, 500, 30),
    ("Cambelt / timing belt", 60000, 60, 2000, 90),
    ("Tyre rotation", 5000, None, 500, None),
    ("Tyres (fitted)", None, 72, None, 60),
    ("Brake pads (check)", 10000, 12, 500, 30),
    ("Alignment check", 12000, 12, 500, 30),
]


def preset_item(name: str, units: str) -> ServiceItem:
    """A new item from PRESETS (in `units`), or a blank one with that name."""
    for n, every_mi, months, warn_mi, warn_days in PRESETS:
        if n == name:
            conv = (lambda v: None if v is None else int(round(v * KM_PER_MI / 100.0) * 100)) if units == "km" \
                else (lambda v: v)
            return ServiceItem(name=n, every_odo=conv(every_mi), every_months=months, warn_odo=conv(warn_mi),
                               warn_days=warn_days)
    return ServiceItem(name=name)


# ---------------------------------------------------------------- the file
def _int(v: str) -> Optional[int]:
    v = v.strip().replace(",", "")
    if not v:
        return None
    try:
        return int(round(float(v)))
    except ValueError:
        return None


def _date(v: str) -> Optional[date]:
    v = v.strip()
    if not v:
        return None
    try:
        return date.fromisoformat(v[:10])
    except ValueError:
        return None


def clean_name(name: str) -> str:
    return re.sub(r"\s+", " ", (name or "").replace("|", "/")).strip()[:MAX_NAME]


def parse_service(text: str) -> Tuple[str, List[ServiceItem]]:
    """(units, items) from the file's text. Unknown key=value lines and comments are ignored; units default
    to miles."""
    units, items = "mi", []
    for raw in (text or "").replace("\r", "").split("\n"):
        line = raw.strip().rstrip("\x1e").strip()
        if not line or line.startswith("#"):
            continue
        if "|" not in line:
            k, eq, v = line.partition("=")
            if eq and k.strip().lower() == "units" and v.strip().lower() in ("mi", "km"):
                units = v.strip().lower()
            continue
        f = (line.split("|") + [""] * 7)[:7]
        name = clean_name(f[0])
        if not name:
            continue
        items.append(ServiceItem(name=name, done_odo=_int(f[1]), done_date=_date(f[2]), every_odo=_int(f[3]),
                                 every_months=_int(f[4]), warn_odo=_int(f[5]), warn_days=_int(f[6])))
    return units, items


def format_service(units: str, items: List[ServiceItem]) -> str:
    def s(v) -> str:
        if v is None:
            return ""
        return v.isoformat() if isinstance(v, date) else str(v)
    out = [HEADER, f"format={FORMAT}\n", f"units={'km' if units == 'km' else 'mi'}\n"]
    for it in items:
        out.append("|".join([clean_name(it.name), s(it.done_odo), s(it.done_date), s(it.every_odo),
                             s(it.every_months), s(it.warn_odo), s(it.warn_days)]) + "\n")
    return "".join(out)


def convert_units(items: List[ServiceItem], from_units: str, to_units: str) -> List[ServiceItem]:
    """The same distances in the other unit (rounded to whole units)."""
    if from_units == to_units:
        return list(items)
    k = KM_PER_MI if to_units == "km" else 1 / KM_PER_MI
    c = lambda v: None if v is None else int(round(v * k))  # noqa: E731
    return [replace(it, done_odo=c(it.done_odo), every_odo=c(it.every_odo), warn_odo=c(it.warn_odo)) for it in items]


# ---------------------------------------------------------------- when it is due
def add_months(d: date, months: int) -> date:
    """d plus calendar months; the day is clamped to the month's length (31 Jan + 1 month = 28/29 Feb)."""
    m = d.month - 1 + months
    y, m = d.year + m // 12, m % 12 + 1
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


@dataclass
class Due:
    state: str                         # "overdue" | "soon" | "ok" | "unknown"
    due_odo: Optional[int] = None
    due_date: Optional[date] = None
    left_odo: Optional[int] = None     # negative: overdue by that much
    left_days: Optional[int] = None
    text: str = ""                     # "overdue by 120 mi", "due in 21 days", "due at 50,200 mi or 1 Nov 2027"


def due(it: ServiceItem, odo: Optional[float], today: Optional[date], units: str = "mi") -> Due:
    """When an item is next due and how it stands: overdue when either rule has run out, due soon when either is
    within its warning, else ok; unknown when no rule can be worked out (no interval, or never done)."""
    d = Due(state="unknown")
    if it.done_odo is not None and it.every_odo:
        d.due_odo = it.done_odo + it.every_odo
        if odo is not None:
            d.left_odo = int(round(d.due_odo - odo))
    if it.done_date is not None and it.every_months:
        d.due_date = add_months(it.done_date, it.every_months)
        if today is not None:
            d.left_days = (d.due_date - today).days
    if d.due_odo is None and d.due_date is None:
        d.text = "set an interval and when it was last done" if (it.every_odo or it.every_months) else "no interval"
        return d
    over = [x for x in (d.left_odo, d.left_days) if x is not None and x <= 0]
    soon_odo = d.left_odo is not None and d.left_odo <= (it.warn_odo or 0)
    soon_days = d.left_days is not None and d.left_days <= (it.warn_days or 0)
    if over:
        d.state = "overdue"
    elif soon_odo or soon_days:
        d.state = "soon"
    elif d.left_odo is None and d.left_days is None:
        d.state = "unknown"           # due points known, but no odometer / date to compare with
    else:
        d.state = "ok"
    # the nearer rule speaks: distance vs days compared as they stand (whichever runs out first is unknowable
    # without a daily mileage, so an overdue / due-soon rule wins, else both are given)
    parts = []
    if d.left_odo is not None and d.left_odo <= 0:
        parts.append(f"overdue by {-d.left_odo:,} {units}")
    elif d.left_days is not None and d.left_days <= 0:
        parts.append(f"overdue by {-d.left_days} day{'s' if d.left_days != -1 else ''}")
    elif d.state == "soon":
        if soon_odo:
            parts.append(f"due in {d.left_odo:,} {units}")
        if soon_days:
            parts.append(f"due in {d.left_days} day{'s' if d.left_days != 1 else ''}")
        parts = [" or ".join(parts)]
    else:
        when = []
        if d.due_odo is not None:
            when.append(f"{d.due_odo:,} {units}")
        if d.due_date is not None:
            when.append(f"{d.due_date.day} {d.due_date:%b %Y}")
        parts.append("due at " + " or ".join(when))
    d.text = parts[0]
    return d

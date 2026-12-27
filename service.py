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
ignores the date columns: those rules (oil every 6 months even under the mileage, brake fluid every 2 years, tire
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
          "# item | done odo | done date | every odo | every months | warn odo | warn days | dot | details\n"
          "# (any may be empty; the IC7 reads the first seven and ignores the rest)\n")


@dataclass
class ServiceItem:
    name: str
    done_odo: Optional[int] = None        # odometer when last done (the file's units)
    done_date: Optional[date] = None      # when last done
    every_odo: Optional[int] = None       # distance between services
    every_months: Optional[int] = None    # calendar months between services
    warn_odo: Optional[int] = None        # warn this far before the due distance
    warn_days: Optional[int] = None       # warn this many days before the due date
    dot: str = ""                         # tires: the DOT date code, WWYY (week and year made) — age counts from it
    details: str = ""                     # free text: oil grade, tire brand / size / position…


def is_tire(name: str) -> bool:
    return bool(re.search(r"\bt(i|y)res?\b", name or "", re.I))


def dot_date(code: str) -> Optional[date]:
    """The Monday of the week a tire was made, from its DOT date code (the last 4 digits, WWYY: 1422 = week 14
    of 2022), or None."""
    m = re.fullmatch(r"(\d{2})(\d{2})", (code or "").strip()[-4:]) if code else None
    if not m:
        return None
    week, year = int(m.group(1)), 2000 + int(m.group(2))
    if not 1 <= week <= 53:
        return None
    try:
        return date.fromisocalendar(year, week, 1)
    except ValueError:
        return None


def clean_dot(code: str) -> str:
    return re.sub(r"\D", "", code or "")[-4:]


#: ready-made items: (name, every miles, every months, warn miles, warn days). The Lotus Elise schedule (Lotus Service
#: Notes, section OI: a service every 7,500 miles or 6 months, whichever comes first), plus a few items it leaves to
#: the owner; every value can be changed after adding.
PRESETS: List[Tuple[str, Optional[int], Optional[int], Optional[int], Optional[int]]] = [
    ("Scheduled service", 7500, 6, 500, 30),             # the full inspection: suspension, toe links, brakes, belt…
    ("Engine oil & filter", 7500, 6, 500, 30),           # Lotus: 4,000 miles / 6 months in special conditions
    ("Gearbox oil (check level)", 22500, None, 1000, None),
    ("Gearbox & differential oil", 45000, 72, 2000, 60),  # one change: the transaxle's diff shares the gearbox oil
    ("Brake & clutch fluid", None, 12, None, 30),         # one change: the clutch shares the brake fluid
    ("Coolant", None, 48, None, 60),
    ("Spark plugs", 30000, 72, 1000, 60),
    ("Air filter", 30000, None, 1000, None),
    ("Alarm fob battery", None, 12, None, 30),
    ("Cambelt (K-series)", 54000, 48, 2000, 90),          # Rover K-series cars; Toyota engines have a chain
    ("Tires (fitted)", None, 72, None, 60),
    ("Brake pads (check)", 4000, None, 500, None),        # Lotus: every service, 4,000 miles in special conditions
    ("Brake pads (replace)", 20000, None, 1000, None),
    ("Brake discs (replace)", 40000, None, 2000, None),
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
        f = (line.split("|") + [""] * 9)[:9]
        name = clean_name(f[0])
        if not name:
            continue
        items.append(ServiceItem(name=name, done_odo=_int(f[1]), done_date=_date(f[2]), every_odo=_int(f[3]),
                                 every_months=_int(f[4]), warn_odo=_int(f[5]), warn_days=_int(f[6]),
                                 dot=clean_dot(f[7]), details=clean_details(f[8])))
    return units, items


def format_service(units: str, items: List[ServiceItem]) -> str:
    def s(v) -> str:
        if v is None:
            return ""
        return v.isoformat() if isinstance(v, date) else str(v)
    out = [HEADER, f"format={FORMAT}\n", f"units={'km' if units == 'km' else 'mi'}\n"]
    for it in items:
        line = "|".join([clean_name(it.name), s(it.done_odo), s(it.done_date), s(it.every_odo),
                         s(it.every_months), s(it.warn_odo), s(it.warn_days), clean_dot(it.dot),
                         clean_details(it.details).replace("\n", "\\n")]).rstrip("|")
        out.append((line if "|" in line else line + "|") + "\n")     # a name alone still reads back as an item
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


def missing(it: ServiceItem, units: str = "") -> str:
    """What an item needs before its rules can be checked ('' when nothing): a months rule needs the date it was last
    done, a distance rule the odometer reading."""
    need = []
    if it.every_months and it.done_date is None and dot_date(it.dot) is None:
        need.append("the date")
    if it.every_odo and it.done_odo is None:
        need.append("the odometer reading")
    if not need:
        if it.every_odo or it.every_months or it.done_odo is not None or it.done_date is not None:
            return ""          # all set — or a one-off job: done, nothing to repeat
        return "set how often it's due"
    if len(need) == 2:
        return "add the date and odometer reading it was last done"
    return ("add the date it was last done" if need[0] == "the date" else
            "add the odometer reading it was last done at") + \
        (f" (every {it.every_months} months)" if need[0] == "the date" else f" (every {it.every_odo:,}{' ' + units if units else ''})")


def due(it: ServiceItem, odo: Optional[float], today: Optional[date], units: str = "mi") -> Due:
    """When an item is next due and how it stands: overdue when either rule has run out, due soon when either is
    within its warning, else ok; unknown when no rule can be worked out (no interval, or never done)."""
    d = Due(state="unknown")
    if it.done_odo is not None and it.every_odo:
        d.due_odo = it.done_odo + it.every_odo
        if odo is not None:
            d.left_odo = int(round(d.due_odo - odo))
    since = dot_date(it.dot) or it.done_date      # a tire's age counts from when it was made, if its DOT code is known
    if since is not None and it.every_months:
        d.due_date = add_months(since, it.every_months)
        if today is not None:
            d.left_days = (d.due_date - today).days
    if d.due_odo is None and d.due_date is None:
        d.text = missing(it, units) or "done — no repeat"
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


# ---------------------------------------------------------------- history
#: Every service done, never overwritten: kept beside the list as /opt/IC7/service_history.txt (the IC7 doesn't
#: read it; it's there so the record travels with the car), one line per service:
#:     date | odometer | item | note
HISTORY_FILE = "/opt/IC7/service_history.txt"
HISTORY_HEADER = ("# GARW service history - written by GARW Genie (the IC7 doesn't read it).\n"
                  "# date | odometer | item | note | checks (a scheduled service's checklist: op=remark;...)\n")


@dataclass(frozen=True)
class HistoryEntry:
    when: date
    odo: Optional[int]
    item: str
    note: str = ""
    checks: str = ""       # a scheduled service's checklist: encode_checks() of the operations done


def clean_line(text: str) -> str:
    """One line of free text for the file (item details)."""
    return re.sub(r"\s+", " ", (text or "").replace("|", "/")).strip()[:200]


NOTE_MAX = 2000


def clean_details(text: str) -> str:
    """An item's details: free text of any length, several lines allowed (kept as \\n in the file)."""
    lines = [re.sub(r"[ \t]+", " ", ln.replace("|", "/")).strip()
             for ln in (text or "").replace("\r", "").replace("\\n", "\n").split("\n")]
    while lines and not lines[-1]:
        lines.pop()
    while lines and not lines[0]:
        lines.pop(0)
    return "\n".join(lines)


def clean_note(note: str) -> str:
    """A service's note: may run to several lines (kept as \\n in the file)."""
    lines = [re.sub(r"[ \t]+", " ", ln.replace("|", "/")).strip()
             for ln in (note or "").replace("\r", "").replace("\\n", "\n").split("\n")]
    while lines and not lines[-1]:
        lines.pop()
    while lines and not lines[0]:
        lines.pop(0)
    return "\n".join(lines)[:NOTE_MAX]


def note_first_line(note: str) -> str:
    first, _, rest = (note or "").partition("\n")
    return first + (" …" if rest.strip() else "")


def parse_history(text: str) -> Tuple[str, List[HistoryEntry]]:
    """(units, entries oldest first) from a history file's text."""
    units, out = "mi", []
    for raw in (text or "").replace("\r", "").split("\n"):
        line = raw.strip().rstrip("\x1e").strip()
        if not line or line.startswith("#"):
            continue
        if "|" not in line:
            k, eq, v = line.partition("=")
            if eq and k.strip().lower() == "units" and v.strip().lower() in ("mi", "km"):
                units = v.strip().lower()
            continue
        f = (line.split("|", 4) + [""] * 5)[:5]
        when, name = _date(f[0]), clean_name(f[2])
        if when is None or not name:
            continue
        out.append(HistoryEntry(when=when, odo=_int(f[1]), item=name, note=clean_note(f[3]),
                                checks=encode_checks(decode_checks(f[4]))))
    return units, sort_history(out)


def sort_history(entries: List[HistoryEntry]) -> List[HistoryEntry]:
    return sorted(entries, key=lambda e: (e.when, e.odo if e.odo is not None else -1, e.item.lower(), e.note))


def format_history(units: str, entries: List[HistoryEntry]) -> str:
    out = [HISTORY_HEADER, f"units={'km' if units == 'km' else 'mi'}\n"]
    for e in sort_history(entries):
        out.append("|".join([e.when.isoformat(), "" if e.odo is None else str(e.odo), clean_name(e.item),
                             clean_note(e.note).replace("\n", "\\n"), e.checks]).rstrip("|") + "\n")
    return "".join(out)


def merge_history(a: List[HistoryEntry], b: List[HistoryEntry]) -> List[HistoryEntry]:
    """Both records together, each service once (nothing is ever dropped)."""
    return sort_history(list(dict.fromkeys(list(a) + list(b))))


def convert_history(entries: List[HistoryEntry], from_units: str, to_units: str) -> List[HistoryEntry]:
    if from_units == to_units:
        return list(entries)
    k = KM_PER_MI if to_units == "km" else 1 / KM_PER_MI
    return [replace(e, odo=None if e.odo is None else int(round(e.odo * k))) for e in entries]


def merge_duplicates(items: list) -> tuple:
    """One item per name (any case): the same item added twice counts the old copy as overdue forever. Keeps each
    name's latest service (highest odometer, then latest date) at its first position. (items, names merged)."""
    def newest(it):
        return (it.done_odo if it.done_odo is not None else -1, it.done_date or date.min)
    best, order = {}, []
    for it in items:
        k = it.name.casefold()
        if k not in best:
            order.append(k)
            best[k] = [it]
        else:
            best[k].append(it)
    out, merged = [], []
    for k in order:
        group = best[k]
        if len(group) > 1:
            merged.append(group[0].name)
        out.append(max(group, key=newest))
    return out, merged



# ---------------------------------------------------------------- the Lotus schedule
#: the items of the Lotus Elise schedule (Lotus Service Notes, section OI) — 'Add the Lotus schedule' adds these
LOTUS_SCHEDULE = ("Scheduled service", "Engine oil & filter", "Gearbox oil (check level)", "Gearbox & differential oil",
                  "Brake & clutch fluid", "Coolant", "Spark plugs", "Air filter", "Alarm fob battery")

#: the inspections of each scheduled service (7,500 miles or 6 months), by the Lotus operation number:
#: (op, section, what). The renewals with their own intervals (oil, plugs, filters, fluids) are items of their own.
LOTUS_CHECKS: List[Tuple[str, str, str]] = [
    ("3", "Lubrication", "Inspect engine & transmission for oil leaks"),
    ("9", "Engine", "Inspect auxiliary drive belt condition"),
    ("10", "Engine", "Inspect integrity of fuel system"),
    ("12", "Cooling", "Inspect radiator & oil cooler hoses / pipework for damage or leaks; clean the finning"),
    ("13", "Cooling", "Check coolant level"),
    ("15", "Brakes", "Inspect parking brake adjustment"),
    ("16", "Brakes", "Inspect brake pad thickness & disc condition"),
    ("17", "Brakes", "Inspect brake hoses, pipes & hydraulic units"),
    ("18", "Brakes", "Check brake fluid level"),
    ("20", "Steering & suspension", "Check front & rear suspension, incl. free articulation of rear toe-link ball joints"),
    ("21", "Steering & suspension", "Check torque of rear toe-link inboard fixing (50 Nm) — Lotus: first service"),
    ("22", "Steering & suspension", "Inspect dampers for leaks and performance"),
    ("23", "Steering & suspension", "Inspect front & rear wheel bearings for play"),
    ("24", "Steering & suspension", "Inspect condition of drive shaft gaiters"),
    ("25", "Steering & suspension", "Inspect steering ball joints & gaiters"),
    ("26", "Steering & suspension", "Inspect free play at steering wheel"),
    ("27", "Wheels & tires", "Inspect tire condition & set pressures"),
    ("28", "Electrical", "Check battery & terminals for security & condition"),
    ("29", "Electrical", "Inspect operation of all lights"),
    ("30", "Body", "Inspect adjustment of hinges and latches"),
    ("31", "Body", "Inspect operation & condition of seat belts"),
    ("32", "Body", "Lift footwell mats, clean & dry floor"),
    ("33", "Body", "Inspect wiper operation & top up washer reservoir"),
]
CHECK_TEXT = {op: what for op, _sec, what in LOTUS_CHECKS}


def is_scheduled_service(name: str) -> bool:
    """The item whose Done gets the Lotus checklist (a scheduled / annual / full service)."""
    return bool(re.search(r"\b(scheduled|annual|full|major|minor)\s+service\b|^service$", name or "", re.I))


def _clean_remark(t: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[|;=]", "/", t or "")).strip()[:120]


def encode_checks(done: dict) -> str:
    """{op: remark} of the operations done → 'op=remark;op=;…' (the history file's fifth column)."""
    return ";".join(f"{re.sub(r'[^0-9A-Za-z]', '', str(op))}={_clean_remark(r)}" for op, r in done.items()
                    if re.sub(r'[^0-9A-Za-z]', '', str(op)))


def decode_checks(text: str) -> dict:
    out = {}
    for part in (text or "").split(";"):
        op, eq, remark = part.partition("=")
        op = re.sub(r"[^0-9A-Za-z]", "", op)
        if op:
            out[op] = _clean_remark(remark)
    return out


def checks_lines(checks: str) -> List[str]:
    """The checklist as readable lines: '✓ Check brake fluid level — topped up'."""
    out = []
    for op, remark in decode_checks(checks).items():
        out.append(f"✓ {CHECK_TEXT.get(op, 'Op ' + op)}" + (f" — {remark}" if remark else ""))
    return out


#: Lotus "special conditions" (track use, competition, hard driving): these items come round sooner —
#: name → (every miles, every months). Track-use mode in Genie switches them, and back.
TRACK_INTERVALS = {"Engine oil & filter": (4000, 6), "Brake pads (check)": (4000, None)}


def track_values(name: str, units: str):
    """(every odo, every months) for `name` with track use, in `units`, or None if it has no track interval."""
    for n, (mi, months) in TRACK_INTERVALS.items():
        if n.casefold() == (name or "").casefold():
            odo = mi if units != "km" else int(round(mi * KM_PER_MI / 100.0) * 100)
            return odo, months
    return None

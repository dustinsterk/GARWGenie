"""
The LapTimer dash's live corner coach (engine/Coach.js, LapTimer v3.22), in Python.

A line-for-line port, so GARW Genie gives exactly the advice the dash gives: the same corners (found on
the reference lap with the same curvature rules), the same per-corner measurements (GPS brake point,
minimum speed, exit speed 75 m on, heading-based turn-in, approach line, power-on point, coasting, a lift),
the same targets (the best run anyone took through each corner's window — a stitched lap of real
corners), the same choice of what to say (the earliest mistake in the corner wins; consistency first)
and the same words ("Turn 3, brake later"). Keep it in step with Coach.js: a change there belongs here
too (tests/coach_parity.js runs both on the same laps and compares).

`coach_session()` replays a Genie session through it lap by lap, the way the dash runs it while driving.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence

G = 9.80665
DS = 2.0                      # m, the reference is resampled on this grid
# Genie detect_corners() / compare_corner() constants
MIN_RADIUS, PEAK_RADIUS, MIN_LENGTH, MERGE_GAP = 200.0, 130.0, 12.0, 30.0
MIN_SUSTAINED, BRAKE_LOOKBACK, EXIT_RUN = 20.0, 260.0, 75.0
DECEL_THR, REAL_DECEL, BRAKE_MERGE_GAP = -0.18, -0.30, 45.0
T_BRAKE_M, T_SPEED_KMH, T_APEX_M = 6.0, 1.5, 12.0

LEAD_S = 4.0                  # s, an instruction is spoken this long before the target brake point
CONSIST_M = 12.0              # m, brake-point scatter that needs "same brake marker"
WAIT_LAPS = 3                 # laps watched before the first word
MAX_TIPS = 5                  # tips a lap at most (advanced)
CONSIST_EVERY = 3             # laps between two "same brake marker" for one corner
MAX_APEX_KMH = 15.0           # km/h off its target: an odd lap, not coached
MAX_BRAKE_M = 60.0            # m off: an odd lap, not coached
TURNIN_RAD = 8 * math.pi / 180
T_LINE_M = 1.5
MAX_LINE_M = 8.0
T_TURNIN_M = 8.0
STOP_KMH = 3.0                # km/h: below this the car is stopped: its fixes aren't collected (v3.24)
STOP_CORNER_MS = 3000         # stopped this long inside a corner: that corner isn't measured this lap
STOP_LAP_MS = 10000           # stopped this long in all during a lap: the lap isn't learned from
MAX_SAMPLES = 1500            # fixes kept for one corner at most
T_POWER_M = 10.0
T_COAST_S = 0.4
ACC_THR, COAST_LO, COAST_HI = 0.08, -0.16, -0.04
LIFT_G, FLAT_G = -0.20, -0.12
NAN = float("nan")


def _isnan(v) -> bool:
    return isinstance(v, float) and v != v


def _finite(v) -> bool:
    return v is not None and isinstance(v, (int, float)) and math.isfinite(v)


def _round_js(v: float) -> int:
    """JavaScript Math.round: halves go up (Python's round() goes to even)."""
    return int(math.floor(v + 0.5))


def mov_avg(a: List[float], w: int) -> List[float]:
    n = len(a)
    out = [0.0] * n
    h = w // 2
    s = 0.0
    cnt = 0
    for i in range(min(n, h)):
        s += a[i]
        cnt += 1
    for i in range(n):
        add, rem = i + h, i - h - 1
        if add < n:
            s += a[add]
            cnt += 1
        if rem >= 0:
            s -= a[rem]
            cnt -= 1
        out[i] = s / cnt
    return out


# -------------------------------------------------------------- detection
def split_double_apex(absk, s, a, b):
    n = b - a + 1
    MINSUB, DIP, PEAKGAP = 35.0, 0.45, 55.0
    if n < 12 or (s[b] - s[a]) < 2 * MINSUB:
        return [[a, b]]
    best, best_score = -1, 1e9
    for i in range(a + 2, b - 1):
        if absk[i] > absk[i - 1] or absk[i] > absk[i + 1]:
            continue
        lp = rp = 0.0
        ilp, irp = a, i
        for j in range(a, i):
            if absk[j] > lp:
                lp, ilp = absk[j], j
        for j in range(i, b + 1):
            if absk[j] > rp:
                rp, irp = absk[j], j
        lower = min(lp, rp)
        if lower <= 0 or absk[i] / lower > DIP:
            continue
        if s[irp] - s[ilp] < PEAKGAP or s[i] - s[a] < MINSUB or s[b] - s[i] < MINSUB:
            continue
        sc = absk[i] / lower
        if sc < best_score:
            best_score, best = sc, i
    return [[a, b]] if best < 0 else [[a, best], [best, b]]


def detect_corners(s, k) -> List[dict]:
    n = len(k)
    thr, pthr = 1 / MIN_RADIUS, 1 / PEAK_RADIUS
    regions = []
    i = 0
    while i < n:
        if abs(k[i]) <= thr:
            i += 1
            continue
        j = i
        while j + 1 < n and abs(k[j + 1]) > thr and (k[j + 1] > 0) == (k[i] > 0):
            j += 1
        regions.append([i, j])
        i = j + 1
    merged = []
    for r in regions:
        if merged:
            p = merged[-1]
            if s[r[0]] - s[p[1]] < MERGE_GAP and (k[r[0]] > 0) == (k[p[0]] > 0):
                mp = max(abs(k[q]) for q in range(p[0], p[1] + 1))
                mr = max(abs(k[q]) for q in range(r[0], r[1] + 1))
                gmin = min(abs(k[q]) for q in range(p[1], r[0] + 1))
                if gmin >= min(mp, mr) * 0.35:
                    merged[-1] = [p[0], r[1]]
                    continue
        merged.append([r[0], r[1]])
    absk = [abs(x) for x in k]
    parts = []
    for m in merged:
        parts += split_double_apex(absk, s, m[0], m[1])
    out = []
    for a, b in parts:
        pk, ip, held = 0.0, a, 0.0
        for j in range(a, b + 1):
            if absk[j] > pk:
                pk, ip = absk[j], j
            if absk[j] >= pthr:
                held += DS
        if pk < pthr or s[b] - s[a] < MIN_LENGTH or held < MIN_SUSTAINED:
            continue
        out.append({"n": len(out) + 1, "dir": "L" if k[ip] > 0 else "R", "sStart": s[a], "sApex": s[ip],
                    "sEnd": s[b], "radius": 1 / max(pk, 1e-9),
                    "winStart": max(s[0], s[a] - BRAKE_LOOKBACK), "winEnd": min(s[n - 1], s[b] + EXIT_RUN)})
    for i in range(1, len(out)):
        pv, cu = out[i - 1], out[i]
        if pv["winEnd"] <= cu["winStart"]:
            continue
        mid = min(max(0.5 * (pv["sEnd"] + cu["sStart"]), pv["sEnd"]), cu["sStart"])
        pv["winEnd"] = min(pv["winEnd"], mid)
        cu["winStart"] = max(cu["winStart"], mid)
    return out


# -------------------------------------------------------------- metrics
def brake_point(S, A, V, i0, iv) -> Optional[dict]:
    runs = []
    i = i0
    while i <= iv:
        if not (A[i] < DECEL_THR):
            i += 1
            continue
        j = i
        while j + 1 <= iv and A[j + 1] < DECEL_THR:
            j += 1
        runs.append([i, j])
        i = j + 1
    if not runs:
        return None
    pick = -1
    i = len(runs) - 1
    while i >= 0 and pick < 0:
        mn = 0.0
        for j in range(runs[i][0], runs[i][1] + 1):
            mn = min(mn, A[j])
        if mn < REAL_DECEL:
            pick = i
        i -= 1
    if pick < 0:
        pick = len(runs) - 1
    ib = runs[pick][0]
    for i in range(pick - 1, -1, -1):
        if S[ib] - S[runs[i][1]] <= BRAKE_MERGE_GAP:
            ib = runs[i][0]
        else:
            break
    peak = 0.0
    for j in range(ib, runs[pick][1] + 1):
        peak = min(peak, A[j])
    return {"s": S[ib], "v": V[ib] * 3.6, "peakG": peak, "sEnd": S[runs[pick][1]], "iEnd": runs[pick][1]}


def headings(X, Y):
    n = len(X)
    H = [0.0] * n
    for i in range(n):
        j = i - 1
        while j > 0 and (X[i] - X[j]) ** 2 + (Y[i] - Y[j]) ** 2 < 64:
            j -= 1
        if j >= 0 and (X[i] != X[j] or Y[i] != Y[j]):
            H[i] = math.atan2(Y[i] - Y[j], X[i] - X[j])
        else:
            H[i] = H[i - 1] if i else 0.0
        if i:
            d = H[i] - H[i - 1]
            while d > math.pi:
                d -= 2 * math.pi
            while d < -math.pi:
                d += 2 * math.pi
            H[i] = H[i - 1] + d
    return H


def turn_in_of(c, S, X, Y) -> float:
    if not X or len(X) != len(S):
        return -1
    H = headings(X, Y)
    n = len(S)
    i0 = i1 = -1
    for i in range(n):
        if i0 < 0 and S[i] >= c["sStart"] - 40:
            i0 = i
        if S[i] <= c["sEnd"]:
            i1 = i
    if i0 < 0 or i1 <= i0:
        return -1
    tot = H[i1] - H[i0]
    dirn = 1 if tot >= 0 else -1
    if abs(tot) < 0.35:
        return -1
    th = max(TURNIN_RAD, 0.15 * abs(tot))
    for i in range(i0, i1 + 1):
        if dirn * (H[i] - H[i0]) >= th:
            return S[i]
    return -1


def throttle_of(c, S, T, A, THR, b, iv) -> Optional[dict]:
    n = len(S)
    thr_ok = False
    mx = 0.0
    if THR:
        for i in range(n):
            if THR[i] > mx:
                mx = THR[i]
        thr_ok = mx >= 20
    i0 = i1 = -1
    for i in range(n):
        if i0 < 0 and S[i] >= c["sStart"] - 25:
            i0 = i
        if S[i] <= c["sEnd"] + 25:
            i1 = i
    if i0 < 0 or i1 <= i0:
        return None
    frm = b["iEnd"] + 1 if b and b["iEnd"] >= i0 else i0
    pick, run, coast, minA = -1, 0, 0.0, 0.0
    for i in range(i0, i1 + 1):
        minA = min(minA, A[i])
    i = frm
    while i <= i1 and pick < 0:
        on = THR[i] >= 50 if thr_ok else A[i] >= ACC_THR
        run = run + 1 if on else 0
        if run >= 4:
            pick = i - 3
        i += 1
    end = pick if pick >= 0 else i1
    stretch = 0.0
    for i in range(frm + 1, end + 2):
        if i <= end:
            rolling = (THR[i] < 5 and A[i] > DECEL_THR) if thr_ok else (COAST_LO < A[i] < COAST_HI)
        else:
            rolling = False
        if rolling:
            stretch += (T[i] - T[i - 1]) / 1000
        else:
            if stretch >= 0.3:
                coast += stretch
            stretch = 0.0
    return {"sPower": S[pick] if pick >= 0 else -1, "coast": coast, "minA": minA, "thr": thr_ok}


def approach_of(c, S, LAT) -> float:
    if not LAT:
        return 0.0
    a = c["sTurnRef"] if c["sTurnRef"] >= 0 else c["sStart"]
    tot, n = 0.0, 0
    for i in range(len(S)):
        if a - 40 <= S[i] <= a - 5:
            tot += LAT[i]
            n += 1
    return tot / n if n >= 5 else NAN


def metrics_of(c, S, T, V, A, X, Y, THR, LAT) -> Optional[dict]:
    n = len(S)
    if n < 4:
        return None
    lo = hi = -1
    for i in range(n):
        if S[i] >= c["sStart"] - 25 and lo < 0:
            lo = i
        if S[i] <= c["sEnd"] + 25:
            hi = i
    if lo < 0 or hi < lo:
        return None
    iv = lo
    for i in range(lo, hi + 1):
        if V[i] < V[iv]:
            iv = i
    b = brake_point(S, A, V, 0, iv)
    sx = min(c["sEnd"] + EXIT_RUN, S[n - 1])
    vx = V[n - 1]
    for i in range(1, n):
        if S[i] >= sx:
            u = (sx - S[i - 1]) / max(1e-6, S[i] - S[i - 1])
            vx = V[i - 1] + u * (V[i] - V[i - 1])
            break
    th = throttle_of(c, S, T, A, THR, b, iv)
    return {"vMin": V[iv] * 3.6, "sVmin": S[iv], "brake": b, "vExit": vx * 3.6, "sTurn": turn_in_of(c, S, X, Y),
            "lat": approach_of(c, S, LAT), "sPower": th["sPower"] if th else -1, "coast": th["coast"] if th else 0.0,
            "minA": th["minA"] if th else 0.0, "thr": bool(th and th["thr"])}


def decel(T, V, span):
    n = len(V)
    A = [0.0] * n
    for i in range(n):
        a, b = max(0, i - span), min(n - 1, i + span)
        dt = (T[b] - T[a]) / 1000
        A[i] = (V[b] - V[a]) / dt / G if dt > 0 else 0.0
    return A


def _grid_t(gs, gt, s):
    i = max(0, min(len(gs) - 1, _round_js(s / DS)))
    return gt[i]


def _grid_v(gs, gv, s):
    i = max(0, min(len(gs) - 1, _round_js(s / DS)))
    return gv[i]


def _cross(ps, pt, s, t, at):
    if not (ps >= 0) or ps >= at or s <= ps:
        return t
    return pt + (at - ps) / (s - ps) * (t - pt)


def _median(vals):
    v = sorted(vals)
    n = len(v)
    return v[(n - 1) // 2] if n % 2 else (v[n // 2 - 1] + v[n // 2]) / 2


# -------------------------------------------------------------- the coach
class Coach:
    def __init__(self, min_loss_ms: float = 100, imperial: bool = False, wait_laps: int = 0):
        self.minLossMs = min_loss_ms
        #: laps watched first (WAIT_LAPS; the dash sets 1 on a point-to-point course, coachP2p: few runs a day)
        self.waitLaps = wait_laps
        self.stopMs = 0.0
        self.imperial = imperial
        self.mode = "coach"
        self.trace = None
        self.corners: List[dict] = []
        self.S = None
        self.L = 0.0
        self.laps = 0
        self.lapActive = False
        self.k = 0
        self.miss = 0
        self.prevS = -1
        self.prevT = 0
        self.cueEndS = -1
        self.off: Dict[str, bool] = {}
        self.focus: List[int] = []
        self.carried = False
        self.sessionLaps = 0
        self.cur = None
        self.lat = 0.0

    def build(self, ref: dict, count_ref: bool = False) -> int:
        self.trace = ref.get("trace") if ref else None
        self.carried = False
        self.sessionLaps = 0
        self.corners, self.S, self.L, self.laps, self.focus, self.lapActive = [], None, 0.0, 0, [], False
        tr = self.trace
        if not tr or len(tr) < 20:
            return 0
        n = len(tr)
        S = [0.0] * n
        for i in range(1, n):
            S[i] = S[i - 1] + math.sqrt((tr[i][0] - tr[i - 1][0]) ** 2 + (tr[i][1] - tr[i - 1][1]) ** 2)
        self.S, self.L = S, S[n - 1]
        if self.L < 300:
            return 0
        m = int(math.floor(self.L / DS)) + 1
        gs, gx, gy, gt = [0.0] * m, [0.0] * m, [0.0] * m, [0.0] * m
        j = 0
        for i in range(m):
            sv = i * DS
            while j < n - 2 and S[j + 1] < sv:
                j += 1
            seg = S[j + 1] - S[j]
            u = (sv - S[j]) / seg if seg > 0 else 0.0
            u = max(0.0, min(1.0, u))
            gs[i] = sv
            gx[i] = tr[j][0] + u * (tr[j + 1][0] - tr[j][0])
            gy[i] = tr[j][1] + u * (tr[j + 1][1] - tr[j][1])
            gt[i] = tr[j][2] + u * (tr[j + 1][2] - tr[j][2])
        W = 11
        sx, sy = mov_avg(gx, W), mov_avg(gy, W)
        h, k = [0.0] * m, [0.0] * m
        for i in range(m):
            a, b = max(0, i - 1), min(m - 1, i + 1)
            h[i] = math.atan2(sy[b] - sy[a], sx[b] - sx[a])
        for i in range(1, m):
            d = h[i] - h[i - 1]
            while d > math.pi:
                d -= 2 * math.pi
            while d < -math.pi:
                d += 2 * math.pi
            h[i] = h[i - 1] + d
        for i in range(m):
            a2, b2 = max(0, i - 1), min(m - 1, i + 1)
            k[i] = (h[b2] - h[a2]) / max(DS, gs[b2] - gs[a2])
        k = mov_avg(k, 5)
        self.corners = detect_corners(gs, k)
        gv = [0.0] * m
        for i in range(m):
            a3, b3 = max(0, i - 2), min(m - 1, i + 2)
            dt3 = (gt[b3] - gt[a3]) / 1000
            gv[i] = (gs[b3] - gs[a3]) / dt3 if dt3 > 0 else 0.0
        ga = decel(gt, gv, 3)
        cs = self.corners
        longest = 0.0
        for i, c in enumerate(cs):
            nxt = cs[i + 1]["sStart"] if i + 1 < len(cs) else self.L + (cs[0]["sStart"] if cs else 0)
            c["straight"] = max(0.0, nxt - c["sEnd"])
            longest = max(longest, c["straight"])
        for i, c in enumerate(cs):
            c["leverage"] = c["straight"] / longest if longest > 0 else 0.0
            i0 = max(0, int(math.floor(c["winStart"] / DS)))
            i1 = min(m - 1, int(math.ceil((c["sEnd"] + EXIT_RUN) / DS)))
            sl = slice(i0, i1 + 1)
            c["sTurnRef"] = turn_in_of(c, gs[sl], gx[sl], gy[sl])
            met = metrics_of(c, gs[sl], gt[sl], gv[sl], ga[sl], gx[sl], gy[sl], None, None)
            wt = _grid_t(gs, gt, c["winEnd"]) - _grid_t(gs, gt, c["winStart"])
            c["target"] = {"wt": wt, "m": met, "from": "reference"} if met else None
            c["hist"] = [{"wt": wt, "m": met}] if (count_ref and c["target"]) else []
            c["pending"] = None
            c["coached"] = False
            c["lastLoss"] = NAN
            c["consistAt"] = -99
            c["saidTip"] = ""
            c["saidAt"] = -1
            vb = met["brake"]["v"] / 3.6 if (met and met["brake"]) else _grid_v(gs, gv, c["sStart"])
            sb = met["brake"]["s"] if (met and met["brake"]) else c["sStart"]
            prev_end = cs[i - 1]["sEnd"] + 10 if i > 0 else 0
            c["sSay"] = max(prev_end, sb - vb * LEAD_S)
        if count_ref and cs:
            self.laps = 1
        return len(cs)

    def place(self, x, y) -> float:
        tr = self.trace
        n = len(tr)
        best, bd, bu = -1, 1e18, 0.0
        lo, hi = max(0, self.k - 3), min(n - 2, self.k + 60)
        if self.miss >= 25:
            lo, hi = 0, n - 2
        for j in range(lo, hi + 1):
            ax, ay = tr[j][0], tr[j][1]
            dx, dy = tr[j + 1][0] - ax, tr[j + 1][1] - ay
            L2 = dx * dx + dy * dy
            u = max(0.0, min(1.0, ((x - ax) * dx + (y - ay) * dy) / L2)) if L2 > 0 else 0.0
            ex, ey = ax + u * dx - x, ay + u * dy - y
            d = ex * ex + ey * ey
            if d < bd:
                bd, best, bu = d, j, u
        if best < 0 or bd > 40 * 40:
            self.miss += 1
            return -1
        self.miss = 0
        self.k = best
        sx, sy = tr[best + 1][0] - tr[best][0], tr[best + 1][1] - tr[best][1]
        sl = math.sqrt(sx * sx + sy * sy)
        self.lat = (sx * (y - tr[best][1]) - sy * (x - tr[best][0])) / sl if sl > 0 else 0.0
        return self.S[best] + bu * (self.S[best + 1] - self.S[best])

    def start_lap(self, active: bool) -> str:
        self.lapActive = bool(active) and len(self.corners) > 0
        self.k = 0
        self.miss = 0
        self.prevS = -1
        self.prevT = 0
        self.stopMs = 0.0
        self.cur = []
        for c in self.corners:
            self.cur.append({"s": [], "t": [], "v": [], "x": [], "y": [], "thr": [], "lat": [], "t0": NAN, "t1": NAN,
                             "run": None, "stopMs": 0.0, "off": False})
            c["coached"] = False
            c["saidTip"] = ""
            c["saidAt"] = -1
        self.ci = self.sayI = self.bi = 0
        early = ""
        if self.lapActive and self.ready():
            for j, c in enumerate(self.corners):
                if not (c["sSay"] < 60):
                    break
                if c["pending"]:
                    early = c["pending"]
                    c["coached"] = True
                    c["saidTip"] = c["pending"]
                    c["saidAt"] = 0
                    c["pending"] = None
                    self.sayI = j + 1
                    self.cueEndS = c["sStart"]
                    break
        return early

    def wait(self) -> int:
        return self.waitLaps if self.waitLaps > 0 else WAIT_LAPS

    def ready(self) -> bool:
        return self.laps >= self.wait() and (not self.carried or self.sessionLaps >= 1)

    def laps_to_watch(self) -> int:
        return max(0, 1 - self.sessionLaps) if self.carried else max(0, self.wait() - self.laps)

    def update(self, x, y, lap_ms, v_kmh, thr) -> str:
        if not self.lapActive or not (v_kmh >= 0):
            return ""
        s_ref = self.place(x, y)
        if s_ref < 0:
            return ""
        if self.prevS >= 0 and s_ref + 50 < self.prevS:
            return ""
        ps, pt = self.prevS, self.prevT
        # stopped (traffic, a sign, the paddock): no fixes collected; a corner stopped in for STOP_CORNER_MS
        # isn't measured this lap, and a lap stopped STOP_LAP_MS in all isn't learned from
        stopped = v_kmh < STOP_KMH
        dt_stop = lap_ms - pt if (stopped and pt > 0 and lap_ms > pt) else 0
        self.stopMs = (self.stopMs or 0) + dt_stop
        self.prevS = max(self.prevS, s_ref)
        self.prevT = lap_ms
        out = ""
        for j in range(self.ci, len(self.corners)):
            c, q = self.corners[j], self.cur[j]
            s_cue = min(c["sEnd"] + EXIT_RUN, self.L - 1)
            if s_ref < c["winStart"]:
                break
            if _isnan(q["t0"]):
                q["t0"] = _cross(ps, pt, s_ref, lap_ms, c["winStart"])
            if _isnan(q["t1"]) and s_ref >= c["winEnd"]:
                q["t1"] = _cross(ps, pt, s_ref, lap_ms, c["winEnd"])
            if s_ref <= s_cue + 5:
                q["stopMs"] += dt_stop
                if q["stopMs"] >= STOP_CORNER_MS or len(q["s"]) >= MAX_SAMPLES:
                    q["off"] = True
            if q["off"]:
                if q["s"]:
                    for key in ("s", "t", "v", "x", "y", "thr", "lat"):
                        q[key] = []
                continue
            if stopped and q["s"]:
                continue
            if len(q["s"]) == 0 or s_ref <= s_cue + 5:
                q["s"].append(s_ref)
                q["t"].append(lap_ms)
                q["v"].append(v_kmh / 3.6)
                q["x"].append(x)
                q["y"].append(y)
                q["thr"].append(thr if thr >= 0 else 0)
                q["lat"].append(self.lat)
        while self.sayI < len(self.corners) and s_ref >= self.corners[self.sayI]["sSay"]:
            cs = self.corners[self.sayI]
            if cs["pending"] and self.ready() and not out and s_ref < cs["sStart"]:
                out = cs["pending"]
                cs["coached"] = True
                cs["saidTip"] = cs["pending"]
                cs["saidAt"] = s_ref
                self.cueEndS = cs["sStart"]
            cs["pending"] = None
            self.sayI += 1
        while self.bi < len(self.corners) and s_ref >= min(self.corners[self.bi]["winEnd"], self.L - 1):
            cb = self.corners[self.bi]
            if cb["coached"] and not out and not self.off.get("better") and not self.tip_after(self.bi):
                rb = self.run_of(self.bi)
                if rb and self.is_better(cb, rb):
                    out = f"Turn {cb['n']}, better"
            self.bi += 1
        while self.ci < len(self.corners) and s_ref >= min(self.corners[self.ci]["sEnd"] + EXIT_RUN, self.L - 1):
            self.measure(self.ci)
            self.ci += 1
        return out

    def tip_after(self, idx) -> bool:
        return any(self.corners[k]["saidAt"] >= 0 for k in range(idx + 1, len(self.corners)))

    def run_of(self, idx) -> Optional[dict]:
        c, q = self.corners[idx], self.cur[idx]
        if q.get("off") or len(q["s"]) < 8 or _isnan(q["t0"]) or _isnan(q["t1"]):
            return None
        m = metrics_of(c, q["s"], q["t"], q["v"], decel(q["t"], q["v"], 4), q["x"], q["y"], q["thr"], q["lat"])
        return {"wt": q["t1"] - q["t0"], "m": m} if m else None

    def measure(self, idx):
        c, q = self.corners[idx], self.cur[idx]
        q["run"] = self.run_of(idx)
        if not q["run"]:
            return None
        return {"loss": q["run"]["wt"] - c["target"]["wt"] if c["target"] else 0}

    def is_better(self, c, run) -> bool:
        m = run["m"]
        loss = run["wt"] - c["target"]["wt"] if c["target"] else 0
        if c["coached"] and re.search(r" same brake marker$", c["saidTip"] or ""):
            bs = sorted(h["m"]["brake"]["s"] for h in c["hist"][-4:] if h["m"] and h["m"]["brake"])
            med = _median(bs) if bs else NAN
            return bool(len(bs) >= 3 and m["brake"] and abs(m["brake"]["s"] - med) <= CONSIST_M / 2)
        ll = c["lastLoss"]
        return bool(c["coached"] and ll >= 80 and (ll - loss >= 80 or loss < 50))

    def end_lap(self, valid: bool, lap_ms: float) -> dict:
        res = {"focus": [], "notes": [], "loss": []}
        if not self.corners:
            return res
        cs = self.corners
        if self.stopMs >= STOP_LAP_MS:                     # an odd lap
            valid = False
            res["notes"].append(f"stopped {_round_js(self.stopMs / 1000)} s: not learned from")
        if valid and self.cur:
            anyrun = False
            for i, c in enumerate(cs):
                run = self.cur[i]["run"] if i < len(self.cur) else None
                if not run:
                    continue
                anyrun = True
                c["lastLoss"] = run["wt"] - c["target"]["wt"] if c["target"] else NAN
                if math.isfinite(c["lastLoss"]):
                    res["loss"].append({"n": c["n"], "ms": _round_js(c["lastLoss"])})
                c["hist"].append(run)
                if len(c["hist"]) > 6:
                    c["hist"].pop(0)
                if not c["target"] or run["wt"] < c["target"]["wt"]:
                    c["target"] = {"wt": run["wt"], "m": run["m"], "from": "lap"}
            if anyrun:
                self.laps += 1
                self.sessionLaps += 1
        self.lapActive = False
        sc = []
        for i, c in enumerate(cs):
            h = c["hist"][-3:]
            tot = sum(x["wt"] - c["target"]["wt"] for x in h)
            avg = tot / len(h) if h else 0.0
            c["avgLoss"] = avg
            c["spread"] = self.brake_spread(c)
            scat = c["spread"] > CONSIST_M and avg >= 50
            s1 = 1e3 + c["spread"] if scat else avg * (0.6 + 0.4 * c["leverage"])
            if h and avg >= 50:
                sc.append((i, s1))
        sc.sort(key=lambda t: -t[1])           # (JS sort is stable too)
        self.focus = [i for i, _ in sc[:3]]
        res["focus"] = [cs[i]["n"] for i in self.focus]
        for i, c in enumerate(cs):
            c["pending"] = None
            in_focus = i in self.focus
            if self.mode != "advanced" and not in_focus:
                continue
            c["pending"] = self.instruction(c, in_focus)
        tips = [i for i, c in enumerate(cs) if c["pending"]]
        if len(tips) > MAX_TIPS:
            def loss_of(j):
                h2 = cs[j]["hist"]
                return h2[-1]["wt"] - cs[j]["target"]["wt"] if h2 and cs[j]["target"] else 0
            tips.sort(key=lambda j: -loss_of(j))
            for j in tips[MAX_TIPS:]:
                cs[j]["pending"] = None
        for c in cs:
            if c["pending"] and re.search(r" same brake marker$", c["pending"]):
                c["consistAt"] = self.laps
        res["optimalMs"] = self.optimal(lap_ms)
        return res

    def brake_spread(self, c) -> float:
        b = [h["m"]["brake"]["s"] for h in c["hist"][-4:] if h["m"] and h["m"]["brake"]]
        if len(b) < 3:
            return 0.0
        med = _median(b)
        return sum(abs(x - med) for x in b) / len(b)

    def instruction(self, c, in_focus, run=None, any_loss=False) -> Optional[str]:
        last = run or (c["hist"][-1] if c["hist"] else None)
        t = c["target"]
        if not last or not t or not t["m"] or not last["m"]:
            return None
        adv = self.mode == "advanced"
        name = f"Turn {c['n']}, "
        off = self.off or {}
        if (not off.get("consistency") and c.get("spread", 0) > CONSIST_M and (c.get("avgLoss") or 0) >= 50
                and (any_loss or not (self.laps - c["consistAt"] < CONSIST_EVERY))):
            return name + "same brake marker"
        loss = last["wt"] - t["wt"]
        if not any_loss and loss < (50 if (in_focus and not adv) else self.minLossMs):
            return None
        cur, ref, dt = last["m"], t["m"], loss / 1000
        cands = []
        pm = c["hist"][-2]["m"] if (run is None and len(c["hist"]) >= 2) else None

        def same(f):
            return bool(any_loss or run or (pm and f(pm)))
        d_min, d_exit, d_apex = cur["vMin"] - ref["vMin"], cur["vExit"] - ref["vExit"], cur["sVmin"] - ref["sVmin"]
        odd = not any_loss and (d_min < -MAX_APEX_KMH or abs(d_exit) > MAX_APEX_KMH)
        if ref["brake"] and cur["brake"] and not odd:
            dB = cur["brake"]["s"] - ref["brake"]["s"]
            if T_BRAKE_M < abs(dB) <= MAX_BRAKE_M:
                if dB < 0:
                    cands.append({"k": "brake", "ph": 1, "cost": dt * 0.6,
                                  "text": f"brake {self.dist(-dB)} later" if adv else "brake later"})
                else:
                    cands.append({"k": "brake", "ph": 1, "cost": dt * 0.5,
                                  "text": f"brake {self.dist(dB)} earlier" if adv else "brake earlier"})
        if odd:
            return None
        if d_min < -T_SPEED_KMH:
            cands.append({"k": "apex", "ph": 4, "cost": dt * (0.5 if abs(d_exit) > T_SPEED_KMH else 0.7),
                          "text": (f"apex speed {self.spd(cur['vMin'])}, aim for {self.spd(ref['vMin'])}"
                                   + (" mph" if self.imperial else " km/h")) if adv else "more speed at the apex"})
        if _finite(cur["lat"]) and _finite(ref["lat"]):
            dL = cur["lat"] - ref["lat"]
            side = "right" if dL > 0 else "left"
            if (T_LINE_M <= abs(dL) <= MAX_LINE_M and
                    same(lambda p: _finite(p["lat"]) and (p["lat"] - ref["lat"]) * dL > 0
                         and abs(p["lat"] - ref["lat"]) >= T_LINE_M)):
                cands.append({"k": "line", "ph": 2, "cost": dt * 0.5,
                              "text": f"approach {self.across(abs(dL))} further {side}" if adv
                              else f"approach further {side}"})
        if cur["sTurn"] >= 0 and ref["sTurn"] >= 0:
            dT = cur["sTurn"] - ref["sTurn"]
            if (T_TURNIN_M < abs(dT) <= MAX_BRAKE_M and
                    same(lambda p: p["sTurn"] >= 0 and (p["sTurn"] - ref["sTurn"]) * dT > 0
                         and abs(p["sTurn"] - ref["sTurn"]) > T_TURNIN_M)):
                if dT < 0:
                    text = f"turn in {self.dist(-dT)} later" if adv else "turn in later"
                else:
                    text = f"turn in {self.dist(dT)} earlier" if adv else "turn in earlier"
                cands.append({"k": "turnin", "ph": 3, "cost": dt * 0.55, "text": text})
        if (not ref["brake"] and ref["minA"] > FLAT_G and (cur["brake"] or cur["minA"] < LIFT_G)
                and same(lambda p: p["brake"] or p["minA"] < LIFT_G)):
            cands.append({"k": "lift", "ph": 1, "cost": dt * 0.65, "text": "steady throttle through, no lift"})
        elif (cur["thr"] == ref["thr"] and cur["coast"] >= 0.6 and cur["coast"] - ref["coast"] >= T_COAST_S
              and same(lambda p: p["coast"] - ref["coast"] >= T_COAST_S)):
            cands.append({"k": "throttle", "ph": 5, "cost": dt * 0.55,
                          "text": f"coasted {cur['coast']:.1f} seconds, throttle sooner" if adv
                          else "less coasting, throttle sooner"})
        if (cur["sPower"] >= 0 and ref["sPower"] >= 0 and cur["thr"] == ref["thr"]
                and T_POWER_M < cur["sPower"] - ref["sPower"] <= MAX_BRAKE_M
                and same(lambda p: p["sPower"] - ref["sPower"] > T_POWER_M)):
            cands.append({"k": "throttle", "ph": 5, "cost": dt * 0.5,
                          "text": f"on the power {self.dist(cur['sPower'] - ref['sPower'])} earlier" if adv
                          else "earlier on the power"})
        if d_exit < -T_SPEED_KMH and not any(x["text"] == "earlier on the power" or x["text"].startswith("on the power")
                                             for x in cands):
            cands.append({"k": "throttle", "ph": 5, "cost": dt * 0.5, "text": "earlier on the power"})
        if not any(not off.get(x["k"]) for x in cands) and abs(d_apex) > T_APEX_M:
            cands.append({"k": "apexpos", "ph": 6, "cost": 0, "text": "apex earlier" if d_apex > 0 else "apex later"})
        best = None
        for x in cands:
            if off.get(x["k"]):
                continue
            if best is None or x["ph"] < best["ph"] or (x["ph"] == best["ph"] and x["cost"] > best["cost"]):
                best = x
        return name + best["text"] if best else None

    def summary(self) -> List[dict]:
        out = []
        cs = self.corners
        for fi in self.focus:
            c = cs[fi] if fi < len(cs) else None
            if not c or not c["target"]:
                continue
            h = sorted(c["hist"][-3:], key=lambda r: r["wt"])
            mid = len(h) // 2
            order = [mid] + [k for k in range(len(h) - 1, -1, -1) if k != mid]
            txt = None
            m0 = self.mode
            self.mode = "coach"
            for k in order:
                if txt:
                    break
                txt = self.instruction(c, True, h[k], True)
            self.mode = m0
            out.append({"n": c["n"], "what": re.sub(r"^Turn \d+, ", "", txt) if txt else "",
                        "lossMs": max(0, _round_js(c.get("avgLoss") or 0))})
        return out

    def optimal(self, lap_ms) -> float:
        if not (lap_ms and lap_ms > 0) or not self.cur:
            return -1
        t, n = float(lap_ms), 0
        for i, c in enumerate(self.corners):
            run = self.cur[i]["run"] if i < len(self.cur) else None
            if run and c["target"]:
                t -= max(0.0, run["wt"] - c["target"]["wt"])
                n += 1
        return t if n else -1

    def dist(self, m: float) -> str:
        if self.imperial:
            return f"{max(10, _round_js(m * 3.28084 / 10) * 10)} feet"
        return f"{max(5, _round_js(m / 5) * 5)} meters"

    def across(self, m: float) -> str:
        if self.imperial:
            return f"{max(3, _round_js(m * 3.28084))} feet"
        r = max(1, _round_js(m))
        return f"{r} meter" if r == 1 else f"{r} meters"

    def spd(self, kmh: float) -> str:
        return str(max(1, _round_js(kmh / 1.609344 if self.imperial else kmh)))


# -------------------------------------------------------------- a session, replayed
R_EARTH = 6371000.0
DEG = math.pi / 180.0
REF_MIN_DT_MS, REF_MAX_PTS = 75, 5000


def thin_trace(tr, min_dt):
    if not tr or len(tr) < 3 or not (min_dt > 0):
        return tr
    out, last = [tr[0]], tr[0][2]
    for p in tr[1:-1]:
        if p[2] - last >= min_dt:
            out.append(p)
            last = p[2]
    out.append(tr[-1])
    return out


def cap_trace(tr, max_pts):
    if not tr or not (max_pts > 2) or len(tr) <= max_pts:
        return tr
    d = sum(math.hypot(tr[i][0] - tr[i - 1][0], tr[i][1] - tr[i - 1][1]) for i in range(1, len(tr)))
    step, out, acc, last_t = d / (max_pts - 1), [tr[0]], 0.0, tr[0][2]
    for i in range(1, len(tr) - 1):
        acc += math.hypot(tr[i][0] - tr[i - 1][0], tr[i][1] - tr[i - 1][1])
        if acc >= step or tr[i][2] - last_t >= 500:
            out.append(tr[i])
            acc = 0.0
            last_t = tr[i][2]
    out.append(tr[-1])
    return out


@dataclass
class CoachLap:
    number: int
    coached: bool                    # the coach was on for this lap (not an in / out lap, after the corners existed)
    valid: bool
    said: List[tuple] = field(default_factory=list)      # (metres along the reference, sentence) as spoken
    focus: List[int] = field(default_factory=list)       # focus corners after this lap
    next_tips: Dict[int, str] = field(default_factory=dict)   # corner number -> instruction for the next lap
    losses: Dict[int, float] = field(default_factory=dict)    # corner number -> ms lost against its target
    #: corner number -> (plain, with numbers): what the coach makes of this lap's run through that corner
    #: (its instruction for it, as if it were a focus corner), for the corners where it has something to say
    verdicts: Dict[int, tuple] = field(default_factory=dict)
    optimal_ms: float = -1
    notes: List[str] = field(default_factory=list)            # the coach's own end-of-lap notes ('stopped 14 s: …')


@dataclass
class CoachReport:
    corners: List[dict]
    laps: List[CoachLap]
    summary: List[dict]              # the recap: [{n, what, lossMs}]
    best_optimal_ms: float
    ready: bool
    laps_watched: int
    reference: int                   # the lap the corners were found on
    mode: str = "coach"
    imperial: bool = False

    def lap(self, number: int) -> Optional[CoachLap]:
        return next((l for l in self.laps if l.number == number), None)

    def corner_at(self, s: float) -> Optional[dict]:
        """The coach's corner whose window holds this distance along the reference lap."""
        return next((c for c in self.corners if c["winStart"] <= s < c["winEnd"]), None)


def lap_fixes(session, lap) -> List[tuple]:
    """The GPS fixes of one lap as the dash fed them to the coach: (x, y, ms into the lap, km/h, throttle %)."""
    import numpy as np
    vbo = session.vbo
    t = np.asarray(vbo.channels["t"], dtype=float)
    lat, lon = vbo.channels["lat_deg"], vbo.channels["lon_deg"]
    spd = vbo.channels.get("speed_kmh")
    thr = vbo.channels.get("throttle")
    lapch, lapt, pre = vbo.channels.get("lap"), vbo.channels.get("laptime"), vbo.channels.get("pre")
    num = getattr(lap, "dash_number", None)
    if num is not None and lapch is not None and lapt is not None:
        # a LapTimer log: its own Lap and Lap Time columns are the lap and the time into it exactly as the
        # dash's engine had them when it fed the coach (Genie's line crossing can differ by a few ms)
        sel = (np.asarray(lapch) == num) & np.isfinite(np.asarray(lapt, dtype=float))
        if pre is not None:
            sel &= ~np.asarray(pre, dtype=bool)
        idx = np.flatnonzero(sel)
        if idx.size >= 20:
            return [(float(lat[i]), float(lon[i]), float(lapt[i]) * 1000.0,
                     float(spd[i]) if spd is not None else -1.0,
                     float(thr[i]) if thr is not None and math.isfinite(float(thr[i])) else -1.0)
                    for i in idx]
    t0, t1 = float(lap.t_start), float(lap.t_start + lap.lap_time)
    lo, hi = int(np.searchsorted(t, t0, "left")), int(np.searchsorted(t, t1, "right"))
    return [(float(lat[i]), float(lon[i]), (float(t[i]) - t0) * 1000.0,
             float(spd[i]) if spd is not None else -1.0,
             float(thr[i]) if thr is not None and math.isfinite(float(thr[i])) else -1.0)
            for i in range(lo, hi)]


def logged_coach(session) -> dict:
    """What the dash's coach wrote into the log itself ('# coach: …' notes, LapTimer 3.22+): {'lines': all
    of them, 'ref_ms': the reference lap time it built its corners on (or None), 'ref_kind': 'best' |
    'session' | 'import' | 'carried', 'imperial': spoke feet / mph, 'advanced': spoke numbers}. Empty
    when the log has none."""
    lines = [c for c in (getattr(session.vbo, "dash_comments", None) or []) if c.lower().startswith("coach")]
    out = {"lines": lines, "ref_ms": None, "ref_kind": None, "imperial": None, "advanced": None, "watching": None}
    for ln in lines:
        m = re.search(r"corners on the reference \((\d+):(\d+(?:\.\d+)?), (\w+)\)", ln)
        if m:
            out["ref_ms"] = (int(m.group(1)) * 60 + float(m.group(2))) * 1000
            out["ref_kind"] = m.group(3)
            w = re.search(r"watching (\d+) (?:laps?|runs?)\b", ln)
            out["watching"] = int(w.group(1)) if w else None
        elif "carried over" in ln:
            out["ref_kind"] = "carried"
        if re.search(r"\d+ (feet|mph)\b", ln):
            out["imperial"] = True
        elif re.search(r"\d+ (meters?|km/h)\b", ln):
            out["imperial"] = False if out["imperial"] is None else out["imperial"]
        if re.search(r"Turn \d+, (brake|turn in|on the power|approach) \d|apex speed \d|coasted \d", ln):
            out["advanced"] = True
    return out


def logged_by_lap(session) -> Dict[int, Dict[str, List[str]]]:
    """The coach's own log notes, put with the lap they were written in: {lap: {'during': [...], 'after':
    [...]}} — 'during' as the lap was driven (the tips before each corner, the one said as it began,
    'Turn 3, better'), 'after' at the line that ended it (focus, stitched best, 'ready'). Key 0: notes before the first lap. Empty when the log has no coach notes or no note times."""
    vbo = session.vbo
    notes, at = getattr(vbo, "dash_comments", None) or [], getattr(vbo, "dash_comment_at", None) or []
    out: Dict[int, Dict[str, List[str]]] = {}
    if len(at) != len(notes):
        return out
    laps = [(l.t_start, l.t_start + l.lap_time, l.number) for l in session.laps]
    for text, (tp, tn) in zip(notes, at):
        if not text.lower().startswith("coach"):
            continue
        # notes that name their lap (LapTimer 3.24+): 'coach lap 6: T1 +0.21, …; +0.21 s vs targets' and
        # 'coach: lap 6 stopped … s: not learned from' go with that lap, at its end
        m = re.match(r"^coach lap (\d+):\s*(.*)$", text, re.I) or \
            re.match(r"^coach:\s*(?:lap (\d+) )(stopped.*)$", text, re.I)
        if m:
            num = int(m.group(1))
            lap = next((l for l in session.laps if (l.dash_number or l.number) == num), None)
            body = m.group(2) if text.lower().startswith("coach lap") else f"lap {num} {m.group(2)}"
            out.setdefault(lap.number if lap else num, {"during": [], "after": []})["after"].append(
                body)
            continue
        if text.lower().startswith("coach summary"):
            out.setdefault(-1, {"during": [], "after": []})["after"].append(re.sub(r"^coach summary:\s*", "", text))
            continue
        text = re.sub(r"^coach( focus)?:\s*", lambda m: "Focus: " if m.group(1) else "", text, flags=re.I)
        key, part = 0, "after"
        if tp is not None:
            for a, b, num in laps:
                if a - 0.05 <= tp < b:
                    key, part = num, ("during" if tn is not None and tn < b else "after")
                    break
            else:
                prior = [num for a, b, num in laps if b <= tp]
                if prior and prior[-1] == laps[-1][2]:     # the last lap, not finished when the log ended
                    key, part = prior[-1] + 1, "during"
        out.setdefault(key, {"during": [], "after": []})[part].append(text)
    # a tip at the line ('Turn 1, brake earlier' right after crossing it) is the first thing said on the next
    # lap: the dash logs it before that lap's first row, so it lands among the previous lap's end notes
    for key in sorted(k for k in out if k >= 0):
        early = [t for t in out[key]["after"] if re.match(r"Turn \d+,", t)]
        if early:
            out[key]["after"] = [t for t in out[key]["after"] if t not in early]
            nxt = out.setdefault(key + 1, {"during": [], "after": []})
            nxt["during"][:0] = early
    return out


def _crossing_points(session, lap, proj) -> Optional[list]:
    """[[x, y, 0], [x, y, lap ms]]: where the lap began and ended on the line, interpolated between the fixes
    either side (from the log's own Lap Time column), or None."""
    import numpy as np
    vbo = session.vbo
    lapch, lapt, t = vbo.channels.get("lap"), vbo.channels.get("laptime"), vbo.channels.get("t")
    num = getattr(lap, "dash_number", None)
    if num is None or lapch is None or lapt is None or t is None:
        return None
    lapch = np.asarray(lapch)
    sel = lapch == num
    pre = vbo.channels.get("pre")                     # rows before the dash started timing (same lap number)
    if pre is not None:
        sel &= ~np.asarray(pre, dtype=bool)
    idx = np.flatnonzero(sel)
    if idx.size < 2 or idx[0] == 0 or idx[-1] + 1 >= len(lapch):
        return None
    lat, lon = vbo.channels["lat_deg"], vbo.channels["lon_deg"]

    def between(i0, i1, tc):
        f = (tc - t[i0]) / (t[i1] - t[i0]) if t[i1] > t[i0] else 0.0
        f = min(1.0, max(0.0, f))
        return proj(lat[i0] + f * (lat[i1] - lat[i0]), lon[i0] + f * (lon[i1] - lon[i0]))
    a = int(idx[0])
    t_start = t[a] - float(lapt[a])                     # the crossing, on the log's clock
    t_end = t_start + float(lap.lap_time)
    b = int(idx[-1])
    x0, y0 = between(a - 1, a, t_start)
    x1, y1 = between(b, b + 1, t_end)
    return [[x0, y0, 0.0], [x1, y1, float(lap.lap_time) * 1000.0]]


def _origin_from_line(session, start_xy, ref_ms):
    """Without a best file to name it, the dash's projection origin (its start / finish point) worked out from
    where the reference lap crossed the line: that crossing sits at start_xy (metres) around the origin."""
    lap = next((l for l in session.laps if abs(l.lap_time * 1000 - ref_ms) <= 10), None) or \
        (session.laps[0] if session.laps else None)
    if lap is None:
        return None
    ends = _crossing_points(session, lap, lambda la, lo: (lo, la))
    if not ends:
        return None
    lo, la = ends[0][0], ends[0][1]
    ky = DEG * R_EARTH
    lat0 = la - start_xy[1] / ky
    return (lat0, lo - start_xy[0] / (ky * math.cos(lat0 * DEG)))


def dash_time(ms: float) -> str:
    """A time as the dash writes it in its notes: m:ss.hh, truncated like a stopwatch (LapEngine.fmtTime)."""
    if ms is None or not math.isfinite(ms) or ms < 0:
        return "-:--.--"
    tot = math.floor(ms / 10 + 1e-6)
    secs = tot // 100
    return f"{secs // 60}:{secs % 60:02d}.{tot % 100:02d}"


def best_file_reference(session, ref_ms: Optional[float], carried: bool = False) -> Optional[dict]:
    """The lap the dash coached against, as it keeps it on the stick: best_<track>.txt (all-time best) or
    <log>_sbest.txt (session best) — 'BEST v1|<track>|<sf lat>,<sf lon>|<ms>|…' then 'x,y,ms' per point in
    metres around the start / finish — when one with this lap time sits beside the log (or above its sessions
    folder). The dash builds its corners from that trace, so using it reproduces its coaching exactly.
    carried: the dash carried today's corners over from an earlier session (no reference time in the log):
    then the coach's own saved state, coach_<track>.txt, holds the trace it rebuilt them from.
    {'origin': (lat, lon), 'trace': [[x, y, ms], …], 'path', 'ms'} or None."""
    import glob
    import os
    from .csvlog import find_session_best, is_best_file, log_folders, read_log_text
    path = getattr(session.vbo, "path", "") or ""
    if not path:
        return None
    # the coach's own saved state (coach_<track>.txt, kept for carrying today's targets over) holds the very
    # trace it built its corners from: exact, so it goes first when its lap time is the logged reference's
    import json
    for folder in log_folders(path):
        for fp in sorted(glob.glob(os.path.join(folder, "coach_*.txt"))):
            try:
                text, _enc = read_log_text(fp)
                text = text.replace("\x1e", "").strip()
                if text.endswith("#END"):
                    text = text[:-4].rstrip()
                st = json.loads(text) if text else None
                tr = [[float(a), float(b), float(c)] for a, b, c in (st or {}).get("trace") or []]
            except (OSError, ValueError, TypeError):
                continue
            if carried and len(tr) >= 20:
                hdr = None
                for bp in [find_session_best(path)] + sorted(glob.glob(os.path.join(folder, "best_*.txt"))):
                    if bp and is_best_file(bp):
                        try:
                            hdr = read_log_text(bp)[0].split("\n", 1)[0].split("|")
                            lat, lon = (float(v) for v in hdr[2].split(","))
                            break
                        except (OSError, ValueError, IndexError):
                            hdr = None
                origin = (lat, lon) if hdr else _origin_from_line(session, tr[0][:2], tr[-1][2])
                if origin:
                    return {"origin": origin, "trace": tr, "path": fp, "ms": tr[-1][2], "exact": True}
    if carried or ref_ms is None:
        return None
    cands = [find_session_best(path)]
    for folder in log_folders(path):
        cands += sorted(glob.glob(os.path.join(folder, "best_*.txt")))
    for fp in cands:
        if not fp or not is_best_file(fp):
            continue
        try:
            text, _enc = read_log_text(fp)
            lines = [ln.strip().rstrip("\x1e") for ln in text.replace("\r", "").split("\n")]
            head = lines[0].split("|")
            if len(head) < 4 or abs(float(head[3]) - ref_ms) > 10:   # the log shows it to 0.01 s
                continue
            lat, lon = (float(v) for v in head[2].split(","))
            tr = [[float(a), float(b), float(c)] for a, b, c in
                  (ln.split(",") for ln in lines[1:] if ln and not ln.startswith("#") and ln.count(",") == 2)]
        except (OSError, ValueError, IndexError):
            continue
        if len(tr) >= 20:
            return {"origin": (lat, lon), "trace": tr, "path": fp, "ms": float(head[3])}
    return None


def coach_session(session, reference_number: Optional[int] = None, mode: Optional[str] = None,
                  imperial: bool = False, min_loss_ms: float = 100) -> Optional[CoachReport]:
    """Replay a session through the dash's coach, lap by lap, as the dash does it while driving: the
    corners are found on the reference lap (the session's best unless another is given; it counts as the
    first watched lap), coaching starts once 3 laps are watched, and after each lap it picks its focus
    corners and what to say before each of them next time. Returns None for a session it can't coach
    (straight-line runs, point-to-point, no usable reference)."""
    if getattr(session, "mode", "laps") not in ("laps", "p2p") or not session.laps:
        return None
    # A log the dash coached says which lap it built the corners on: use that one (and coach only the laps
    # after it, as the dash did), so the replay gives the dash's own advice. Else the given / best lap.
    logged = logged_coach(session)
    from_log = None
    if logged["ref_ms"] and logged["ref_kind"] != "carried":
        from_log = next((l for l in session.laps if abs(l.lap_time * 1000 - logged["ref_ms"]) <= 10), None)
    # A reference lap driven this session is in the dash's memory as driven: the log's own fixes are it (a
    # saved copy is rounded to 0.1 m, enough to move a stitched time by a hundredth). A best from an earlier
    # session the dash loaded from its file (best_<track>.txt / <log>_sbest.txt), and carried-over corners
    # it rebuilt from coach_<track>.txt: then those files are the exact reference.
    best = None
    if from_log is None and (logged.get("ref_ms") or logged.get("ref_kind") == "carried"):
        best = best_file_reference(session, logged.get("ref_ms"), carried=logged.get("ref_kind") == "carried")
    ref_lap = from_log or (None if best else
                           session.by_number(reference_number) if reference_number else session.best_lap())
    if ref_lap is None and not best:
        return None
    fixes = {l.number: lap_fixes(session, l) for l in session.laps}
    rf = fixes.get(ref_lap.number) or [] if ref_lap else []
    if len(rf) < 20 and not best:
        return None
    lat0, lon0 = best["origin"] if best else (rf[0][0], rf[0][1])
    ky, kx = DEG * R_EARTH, DEG * R_EARTH * math.cos(lat0 * DEG)
    proj = lambda la, lo: ((lo - lon0) * kx, (la - lat0) * ky)  # noqa: E731
    trace = [list(p) for p in best["trace"]] if best else [[*proj(la, lo), ms] for la, lo, ms, _v, _t in rf]
    # the dash's lap trace starts on the line (time 0) and ends on it (the lap time): put those two
    # crossing points back, between the fixes either side of them
    ends = None if best else _crossing_points(session, ref_lap, proj)
    if ends:
        if trace[0][2] > 0:
            trace.insert(0, ends[0])
        if trace[-1][2] < ends[1][2]:
            trace.append(ends[1])
    if not (best and best.get("exact")):          # the coach's own saved trace is already what it built from
        trace = cap_trace(thin_trace(trace, REF_MIN_DT_MS), REF_MAX_PTS)
    # laps watched before it speaks: 3, or what the dash said it was waiting for (1 on a point-to-point course
    # with coachP2p). "watching N laps" is said after the reference counted as the first when it was driven here.
    wait = 0
    if getattr(session, "mode", "laps") == "p2p":
        wait = 1                                  # the dash's waitLaps on a point-to-point course
    elif logged.get("watching") is not None:
        wait = logged["watching"] + (1 if (from_log is not None or logged.get("ref_kind") == "session") else 0)
    co = Coach(min_loss_ms=min_loss_ms, imperial=imperial, wait_laps=max(0, wait))
    ref_ms = best["ms"] if best else ref_lap.lap_time * 1000
    if not co.build({"timeMs": ref_ms, "trace": trace}, True):
        return None
    if mode is None:                            # as the dash was set when it logged its notes (else plain words)
        mode = "advanced" if logged.get("advanced") else "coach"
    co.mode = "advanced" if mode == "advanced" else "coach"
    best_opt = -1.0
    out_laps: List[CoachLap] = []
    started = from_log is None
    if ref_lap is None:                         # a best from an earlier session: it was the first watched lap
        co.laps = max(co.laps, 1)
    for lap in session.laps:
        if not started:                       # before the dash had its corners: not coached
            started = lap is ref_lap
            if not started:
                out_laps.append(CoachLap(number=lap.number, coached=False, valid=bool(lap.valid)))
                continue
        if lap is ref_lap:
            # its corners are the targets the coach starts from, and it already counts as the first watched
            # lap (as on the dash, where the reference is a lap that has been driven)
            out_laps.append(CoachLap(number=lap.number, coached=False, valid=True))
            continue
        valid = bool(lap.valid and lap.comparable and not getattr(lap, "unfinished", False)
                     and lap.note not in ("in lap", "out lap"))
        active = lap.note != "out lap" and not getattr(lap, "resumed", False)
        cl = CoachLap(number=lap.number, coached=False, valid=valid)
        early = co.start_lap(active)
        cl.coached = co.lapActive
        if early:
            cl.said.append((0.0, early))
        for la, lo, ms, v, thr in fixes.get(lap.number) or []:
            x, y = proj(la, lo)
            txt = co.update(x, y, ms, v, thr)
            if txt:
                cl.said.append((co.prevS, txt))
        for i, c in enumerate(co.corners):
            run = co.cur[i]["run"] if co.cur and i < len(co.cur) else None
            if run and c["target"]:
                cl.losses[c["n"]] = run["wt"] - c["target"]["wt"]
        res = co.end_lap(valid, lap.lap_time * 1000)
        cl.focus = list(res.get("focus") or [])
        cl.optimal_ms = res.get("optimalMs", -1)
        cl.notes = list(res.get("notes") or [])
        if valid and cl.optimal_ms > 0 and (best_opt < 0 or cl.optimal_ms < best_opt):
            best_opt = cl.optimal_ms
        cl.next_tips = {c["n"]: c["pending"] for c in co.corners if c["pending"]}
        if valid and co.cur:
            m0 = co.mode
            for i, c in enumerate(co.corners):
                run = co.cur[i]["run"] if i < len(co.cur) else None
                if not run:
                    continue
                said = []
                for md in ("coach", "advanced"):
                    co.mode = md
                    txt = co.instruction(c, True, run)
                    said.append(re.sub(r"^Turn \d+, ", "", txt) if txt else "")
                if said[0]:
                    cl.verdicts[c["n"]] = tuple(said)
            co.mode = m0
        out_laps.append(cl)
    rep = CoachReport(corners=co.corners, laps=out_laps, summary=co.summary() if co.ready() else [],
                      best_optimal_ms=best_opt, ready=co.ready(), laps_watched=co.laps,
                      reference=ref_lap.number if ref_lap else 0, mode=co.mode, imperial=imperial)
    rep.logged = logged["lines"]
    rep.logged_laps = logged_by_lap(session)
    rep.reference_from_log = from_log is not None or best is not None
    rep.reference_file = best["path"] if best else ""
    rep.reference_ms = ref_ms
    return rep

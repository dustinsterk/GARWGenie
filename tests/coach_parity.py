"""Check lapanalysis/coach.py against the dash's engine/Coach.js: both run on the same replay of a session
(the same reference trace and fixes), and every sentence, focus list and stitched lap must match.
    python3 tests/coach_parity.py <path/to/Coach.js> <session log> [coach|advanced] [metric|imperial]"""
import json, math, os, subprocess, sys, tempfile
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from lapanalysis.parser import open_log
from lapanalysis.laps import build_session
from lapanalysis import coach as C

coach_js, log = sys.argv[1], sys.argv[2]
mode = sys.argv[3] if len(sys.argv) > 3 else "coach"
imperial = len(sys.argv) > 4 and sys.argv[4] == "imperial"
s = build_session(open_log(log))
ref = s.best_lap()
fixes = {l.number: C.lap_fixes(s, l) for l in s.laps}
rf = fixes[ref.number]
lat0, lon0 = rf[0][0], rf[0][1]
ky, kx = C.DEG * C.R_EARTH, C.DEG * C.R_EARTH * math.cos(lat0 * C.DEG)
proj = lambda la, lo: ((lo - lon0) * kx, (la - lat0) * ky)
trace = C.cap_trace(C.thin_trace([[*proj(a, b), ms] for a, b, ms, _v, _t in rf], C.REF_MIN_DT_MS), C.REF_MAX_PTS)
laps = []
for l in s.laps:
    valid = bool(l.valid and l.comparable and not l.unfinished and l.note not in ("in lap", "out lap"))
    active = l.note != "out lap" and not l.resumed
    laps.append({"n": l.number, "valid": valid, "active": active, "ms": l.lap_time * 1000,
                 "fixes": [[*proj(a, b), ms, v, t] for a, b, ms, v, t in fixes[l.number]]})
synth = int(os.environ.get("SYNTH_LAPS", "0"))
if synth:
    # more laps than the log has, for exercising the coach: the log's valid laps again, each driven a little
    # differently (slower / faster through stretches, a few metres across the track, throttle wobble)
    import random
    rnd = random.Random(7)
    base = [l for l in laps if l["valid"]]
    for k in range(synth):
        b = base[k % len(base)]
        f_slow = 1 + rnd.uniform(-0.04, 0.05)
        s0, s1 = rnd.uniform(0.1, 0.6), rnd.uniform(0.6, 0.95)
        side = rnd.uniform(-3.5, 3.5)
        out, t_acc, prev = [], 0.0, None
        n = len(b["fixes"])
        for i, (x, y, ms, v, t) in enumerate(b["fixes"]):
            frac = i / max(1, n - 1)
            f = f_slow if s0 <= frac <= s1 else 1.0
            if prev is not None:
                t_acc += (ms - prev) * f
            prev = ms
            dx, dy = (b["fixes"][min(i + 1, n - 1)][0] - x, b["fixes"][min(i + 1, n - 1)][1] - y)
            dl = math.hypot(dx, dy) or 1.0
            off = side if s0 <= frac <= s1 else 0.0
            out.append([x - dy / dl * off, y + dx / dl * off, t_acc, v / f, max(-1, t + rnd.uniform(-8, 8)) if t >= 0 else -1])
        laps.append({"n": 1000 + k, "valid": True, "active": True, "ms": t_acc, "fixes": out})
stops = int(os.environ.get("STOP_LAPS", "0"))
if stops:
    # laps with a stop in them (v3.24: fixes under 3 km/h aren't collected, a corner stopped in for 3 s isn't
    # measured, a lap stopped 10 s in all isn't learned from): stopped mid-lap for 2 s, 5 s and 14 s in turn
    base = [l for l in laps if l["valid"]]
    for k in range(stops):
        b = base[k % len(base)]
        hold = (2000, 5000, 14000)[k % 3]
        n = len(b["fixes"])
        at = int(n * (0.12 + 0.25 * (k % 3)))
        out = [list(f) for f in b["fixes"][:at]]
        x, y, ms, v, t = b["fixes"][at]
        for j in range(int(hold / 40)):
            out.append([x, y, ms + j * 40, 0.0, 0 if t >= 0 else -1])
        out += [[f[0], f[1], f[2] + hold, f[3], f[4]] for f in b["fixes"][at:]]
        laps.append({"n": 2000 + k, "valid": True, "active": True, "ms": b["ms"] + hold, "fixes": out})
R = {"refMs": ref.lap_time * 1000, "trace": trace, "laps": laps, "mode": mode, "imperial": imperial}
fd, path = tempfile.mkstemp(suffix=".json")
with os.fdopen(fd, "w") as fh:
    json.dump(R, fh)
js = json.loads(subprocess.run(["node", os.path.join(os.path.dirname(__file__), "coach_parity.js"), coach_js, path],
                               capture_output=True, text=True, check=True).stdout)
os.unlink(path)
# the same in Python
co = C.Coach(imperial=imperial)
co.build({"timeMs": R["refMs"], "trace": trace}, True)
co.mode = mode
py = {"corners": [[c["n"], c["dir"], round(c["sStart"], 3), round(c["sEnd"], 3), round(c["winStart"], 3),
                   round(c["winEnd"], 3), round(c["sSay"], 3)] for c in co.corners], "laps": []}
for lap in laps:
    l = {"n": lap["n"], "said": []}
    e = co.start_lap(lap["active"])
    if e:
        l["said"].append(e)
    for f in lap["fixes"]:
        t = co.update(*f)
        if t:
            l["said"].append(t)
    res = co.end_lap(lap["valid"], lap["ms"])
    l["focus"] = res["focus"]
    l["opt"] = round(res["optimalMs"], 3) if res["optimalMs"] > 0 else -1
    l["tips"] = [[c["n"], c["pending"]] for c in co.corners if c["pending"]]
    l["notes"] = res.get("notes") or []
    l["loss"] = [[x["n"], x["ms"]] for x in res.get("loss") or []]
    py["laps"].append(l)
py["summary"] = co.summary() if co.ready() else []
py["ready"], py["laps_watched"] = co.ready(), co.laps
bad = 0
for key in ("corners", "summary", "ready", "laps_watched"):
    if js[key] != py[key]:
        bad += 1
        print(f"DIFF {key}:\n  js {js[key]}\n  py {py[key]}")
for a, b in zip(js["laps"], py["laps"]):
    for key in ("said", "focus", "opt", "tips", "notes", "loss"):
        if a.get(key, []) != b.get(key, []) and not (key == "opt" and abs(a[key] - b[key]) < 0.01):
            bad += 1
            print(f"DIFF lap {a['n']} {key}:\n  js {a[key]}\n  py {b[key]}")
print(f"{len(js['corners'])} corners, {len(js['laps'])} laps, mode {mode}, {'imperial' if imperial else 'metric'}: "
      + ("IDENTICAL" if not bad else f"{bad} difference(s)"))
for l in py["laps"]:
    print(f"  lap {l['n']}: said {l['said']}  focus {l['focus']}  next {l['tips']}"
          + (f"  notes {l['notes']}" if l["notes"] else ""))
print("  summary:", py["summary"])

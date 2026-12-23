// Runs the LapTimer dash's engine/Coach.js on a replay exported by coach_parity.py and prints what it said,
// so the Python port (lapanalysis/coach.py) can be compared with it line for line.
//   node coach_parity.js <path/to/Coach.js> <replay.json>
const fs = require("fs");
const src = fs.readFileSync(process.argv[2], "utf8").replace(/^\s*\.pragma library\s*$/m, "");
const CO = new Function(src + "\nreturn { create: create };")();
const R = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));
const co = CO.create({});
co.imperial = R.imperial; co.mode = R.mode;
const n = co.build({ timeMs: R.refMs, trace: R.trace }, true);
co.mode = R.mode;
const out = { corners: co.corners.map(c => [c.n, c.dir, +c.sStart.toFixed(3), +c.sEnd.toFixed(3), +c.winStart.toFixed(3), +c.winEnd.toFixed(3), +c.sSay.toFixed(3)]), laps: [] };
for (const lap of R.laps) {
    const l = { n: lap.n, said: [] };
    const early = co.startLap(lap.active);
    if (early) l.said.push(early);
    for (const f of lap.fixes) { const t = co.update(f[0], f[1], f[2], f[3], f[4]); if (t) l.said.push(t); }
    const res = co.endLap(lap.valid, lap.ms);
    l.focus = res.focus; l.opt = res.optimalMs > 0 ? +res.optimalMs.toFixed(3) : -1;
    l.tips = co.corners.filter(c => c.pending).map(c => [c.n, c.pending]);
    l.notes = res.notes || []; l.loss = (res.loss || []).map(x => [x.n, x.ms]);
    out.laps.push(l);
}
out.summary = co.ready() ? co.summary() : [];
out.ready = co.ready(); out.laps_watched = co.laps;
console.log(JSON.stringify(out));

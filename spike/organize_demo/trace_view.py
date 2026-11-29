"""Trace viewer for the organize demo: one self-contained HTML page per run.

Throwaway demo code (spike). Run with the spike venv:

    ../.venv/bin/python trace_view.py RUN_LOG.json [--compare REFERENCE_LOG.json] [--out page.html]

The page shows, per shift: where the robot was and what it did (lane per place), the world
events (unseen ones dashed), one lane per item (green = stored by the policy, red = out of
place, amber = in the hand, a dark band while spoiled or dirty), and the failed checks with
the cause `trace_label` found. With --compare, the reference run is drawn under each lane,
so the point where the runs deviate is visible.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from trace_label import DAY, label_run

PLACES = ["dock", "main_counter", "sink", "side_counter", "fridge", "pantry", "tins", "dishes"]
PHYSICAL = {"navigate_to", "open", "close", "pick", "place", "start_process"}  # calls that move the body


def main() -> None:
    """Parse arguments and write the page."""
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("log", type=Path)
    ap.add_argument("--compare", type=Path, default=None, help="a reference run log on the same seed")
    ap.add_argument("--out", type=Path, default=None)
    args = ap.parse_args()
    out = args.out or args.log.with_suffix(".html")
    write_page(json.loads(args.log.read_text()), json.loads(args.compare.read_text()) if args.compare else None, out)
    print(f"trace view: {out}")


def write_page(log: dict, ref: dict | None, out: Path) -> None:
    """Write the HTML page for one run, optionally compared with a reference run."""
    out.write_text(page_html(log, ref))


def page_html(log: dict, ref: dict | None) -> str:
    """Return the HTML page for one run, optionally compared with a reference run."""
    data = {"run": _prepare(log), "ref": _prepare(ref) if ref else None, "places": PLACES}
    return PAGE.replace("/*DATA*/null", json.dumps(data))


def _prepare(log: dict) -> dict:
    """Return the fields the page draws: rows with a policy verdict per item, events, checks, labels."""
    policy = {c: tuple(v) for c, v in log["policy"].items()}
    changes = sorted(((e["day"] - 1) * DAY + _minutes(e["time"]), e) for e in log["events"] if e["kind"] == "policy_change")
    rows = []
    for r in log["trace"]:
        want = dict(policy)
        for t, e in changes:
            if t <= r["t_after"]:
                want[e["cls"]] = tuple(e["space"])
        items = {}
        for name, (place, shelf, cond) in r["items"].items():
            role, wshelf = want[log["items"][name]["class"]]
            ok = place == role and (wshelf is None or shelf == wshelf)
            items[name] = [place, shelf, cond, ok]
        rows.append({k: r[k] for k in ("i", "t", "t_after", "call", "name", "note", "at_before", "at_after",
                                       "held_before", "held_after", "seen")} | {"items": items})
    return {"agent": log.get("agent"), "robot": log.get("robot"), "seed": log.get("seed"), "score": log["score"],
            "effort": effort(log),
            "passed": log["passed"], "checks": log["checks"], "events": log["events"], "rows": rows,
            "labels": label_run(log), "shift": log["shift"], "items": list(log["items"])}


def effort(log: dict) -> dict:
    """Return how much the robot did: physical calls, waits, minutes on shift per day, calls per check passed."""
    rows = [r for r in log["trace"] if r["name"] != "start"]
    physical = sum(r["name"] in PHYSICAL for r in rows)
    on_shift = {}
    for r in rows:
        if r["name"] == "end_shift":
            on_shift[int(r["t"] // DAY) + 1] = round(r["t"] % DAY - log["shift"][0])
    passed = sum(c["passed"] for c in log["checks"])
    return {"physical": physical, "waits": sum(r["name"] == "wait" for r in rows),
            "looks": sum(r["name"] == "look" for r in rows), "on_shift_min": on_shift,
            "physical_per_check": round(physical / passed, 1) if passed else None}


def _minutes(hhmm: str) -> int:
    """Return HH:MM as minutes."""
    h, m = map(int, hhmm.split(":"))
    return h * 60 + m


PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Pantry Reset trace</title>
<style>
:root { --bg:#f6f7f9; --panel:#fff; --ink:#1d2330; --mute:#6b7383; --line:#e3e6eb; --ok:#2f9e5a; --bad:#d64545;
        --hand:#e0a020; --ev:#7a5af5; --ref:#9aa3b2; }
@media (prefers-color-scheme: dark) { :root { --bg:#14171c; --panel:#1c2027; --ink:#e7eaf0; --mute:#97a0b0;
        --line:#2c323c; --ref:#5d6676; } }
* { box-sizing:border-box } body { margin:0; font:13px/1.45 -apple-system, system-ui, sans-serif; background:var(--bg); color:var(--ink) }
header { padding:16px 20px; display:flex; gap:24px; align-items:baseline; flex-wrap:wrap }
h1 { font-size:18px; margin:0 } .pill { padding:2px 8px; border-radius:10px; font-weight:600 }
.pass { background:#2f9e5a22; color:var(--ok) } .fail { background:#d6454522; color:var(--bad) }
main { display:grid; grid-template-columns: 340px 1fr; gap:16px; padding:0 20px 20px }
@media (max-width: 900px) { main { grid-template-columns: 1fr } }
.card { background:var(--panel); border:1px solid var(--line); border-radius:10px; padding:12px }
.card h2 { font-size:13px; margin:0 0 8px; text-transform:uppercase; letter-spacing:.04em; color:var(--mute) }
.lab { padding:8px; border-radius:8px; margin-bottom:6px; cursor:pointer; border:1px solid var(--line) }
.lab:hover, .lab.sel { border-color:var(--bad) } .lab b { font-family:ui-monospace, monospace; font-size:11px; color:var(--bad) }
.lab .chk { color:var(--mute); font-size:11px } .chkrow { font-size:12px; padding:2px 0 }
.tabs button { font:inherit; padding:4px 12px; border:1px solid var(--line); background:var(--panel); color:var(--ink);
  border-radius:6px; cursor:pointer; margin-right:6px } .tabs button.on { background:var(--ink); color:var(--panel) }
svg text { fill:var(--ink); font-size:11px } .grid { stroke:var(--line) } .mute { fill:var(--mute) }
#tip { position:fixed; pointer-events:none; background:var(--ink); color:var(--panel); padding:6px 8px; border-radius:6px;
  font-size:12px; max-width:360px; display:none; z-index:5 }
.legend span { margin-right:14px; white-space:nowrap } .sw { display:inline-block; width:12px; height:10px; border-radius:2px; vertical-align:middle; margin-right:4px }
.scroll { overflow-x:auto }
</style></head><body>
<header><h1 id="title"></h1><span id="score"></span><span id="cmp" class="mute"></span></header>
<div id="effort" style="padding:0 20px 12px"></div>
<main>
  <section>
    <div class="card"><h2>Failure causes</h2><div id="labels"></div></div>
    <div class="card" style="margin-top:12px"><h2>Checks</h2><div id="checks"></div></div>
  </section>
  <section class="card">
    <div class="tabs" id="tabs"></div>
    <div class="tabs" style="margin-top:8px"><span class="mute" style="margin-right:6px">x axis:</span><button id="mclock" class="on">Clock time</button><button id="msteps">Step order</button></div>
    <div class="legend" style="margin:10px 0">
      <span><i class="sw" style="background:var(--ok)"></i>stored by policy</span>
      <span><i class="sw" style="background:var(--bad)"></i>out of place</span>
      <span><i class="sw" style="background:var(--hand)"></i>in hand</span>
      <span><i class="sw" style="background:#000;opacity:.55"></i>spoiled / dirty</span>
      <span><i class="sw" style="background:var(--ev)"></i>world event (dashed = unseen)</span>
      <span id="refkey"><i class="sw" style="background:var(--ref)"></i>reference run (thin bar / grey path)</span>
    </div>
    <div class="scroll"><svg id="chart"></svg></div>
  </section>
</main>
<div id="tip"></div>
<script>
const D = /*DATA*/null;
const run = D.run, ref = D.ref, P = D.places, DAY = 1440;
const W = 1100, L = 120, R = 20, ROW = 18, LANE = 15;
let day = 1, sel = null, mode = 'clock';
document.getElementById('mclock').onclick = () => { mode = 'clock'; modeBtns(); draw(); };
document.getElementById('msteps').onclick = () => { mode = 'steps'; modeBtns(); draw(); };
function modeBtns() { document.getElementById('mclock').classList.toggle('on', mode === 'clock');
  document.getElementById('msteps').classList.toggle('on', mode === 'steps'); }
const tip = document.getElementById('tip');
const hh = t => { const m = Math.floor(t) % DAY; return String(Math.floor(m/60)).padStart(2,'0') + ':' + String(m%60).padStart(2,'0'); };
const evT = e => (e.day - 1) * DAY + +e.time.slice(0,2) * 60 + +e.time.slice(3,5);
const pname = p => (p || '—').replace('_counter', ' ctr');

document.getElementById('title').textContent = `Trace · ${run.agent} · ${run.robot} · seed ${run.seed}`;
document.getElementById('score').innerHTML = `<span class="pill ${run.passed ? 'pass':'fail'}">${run.passed ? 'PASS':'FAIL'}</span> score ${run.score} · ${run.checks.filter(c=>c.passed).length}/${run.checks.length} checks · ${run.rows.length - 1} calls`;
if (ref) document.getElementById('cmp').textContent = `compared with ${ref.agent} (score ${ref.score}, ${ref.rows.length - 1} calls)`;
else document.getElementById('refkey').style.display = 'none';
const eff = r => { const e = r.effort, days = [1,2,3].map(d => e.on_shift_min[d] != null ? `${Math.floor(e.on_shift_min[d]/60)}h${String(e.on_shift_min[d]%60).padStart(2,'0')}` : '—');
  return `<b>${r.agent}</b>: ${e.physical} physical calls · ${e.waits} waits · ${e.looks} looks · on shift ${days.join(' / ')} (of 4h30) · <b>${e.physical_per_check ?? '—'}</b> physical calls per check passed`; };
document.getElementById('effort').innerHTML = `<div class="card" style="font-size:12px">${eff(run)}${ref ? '<br>' + eff(ref) : ''}</div>`;

document.getElementById('checks').innerHTML = run.checks.map(c =>
  `<div class="chkrow"><span class="pill ${c.passed?'pass':'fail'}">${c.passed?'✓':'✗'}</span> ${c.name}</div>`).join('');
document.getElementById('labels').innerHTML = run.labels.length ? run.labels.map((l, k) =>
  `<div class="lab" data-k="${k}"><b>${l.label}</b> <span class="chk">· ${l.checks.join(' · ')}</span><div>${l.evidence}</div></div>`).join('')
  : '<div class="mute">No failed checks.</div>';
document.querySelectorAll('.lab').forEach(el => el.onclick = () => {
  const l = run.labels[+el.dataset.k]; sel = l;
  document.querySelectorAll('.lab').forEach(x => x.classList.toggle('sel', x === el));
  if (l.t != null) { day = Math.floor(l.t / DAY) + 1; tabs(); } draw();
});

function tabs() {
  document.getElementById('tabs').innerHTML = [1,2,3].map(d => `<button class="${d===day?'on':''}" data-d="${d}">Day ${d}</button>`).join('');
  document.querySelectorAll('#tabs button').forEach(b => b.onclick = () => { day = +b.dataset.d; tabs(); draw(); });
}

function span(d) {  // the visible window of a shift: 07:30 to the later of 12:00 and the last call of the day
  const t0 = (d-1)*DAY + run.shift[0], base = (d-1)*DAY + run.shift[1];
  const last = Math.max(...[run, ref].filter(Boolean).flatMap(r => r.rows.filter(x => x.t >= t0 && x.t < d*DAY).map(x => x.t)), base);
  return [t0, Math.max(base, last + 5)];
}

function draw() {
  const [t0, t1] = span(day), xc = t => L + (t - t0) / (t1 - t0) * (W - L - R);
  // step mode: each call of the shown run gets equal width; times map piecewise-linearly through its calls
  const own = run.rows.filter(z => z.t >= t0 && z.t <= t1), knots = own.map(z => z.t).concat([t1]);
  const xs = t => { if (knots.length < 2) return xc(t); let k = 0; while (k < knots.length - 2 && knots[k+1] <= t) k++;
    const f = Math.min(1, Math.max(0, (t - knots[k]) / Math.max(1e-6, knots[k+1] - knots[k])));
    return L + (k + f) / (knots.length - 1) * (W - L - R); };
  const x = mode === 'steps' ? xs : xc;
  const items = run.items, H = 40 + P.length * ROW + 30 + items.length * (ref ? LANE + 6 : LANE + 2) + 20;
  const s = []; const add = v => s.push(v);
  // time grid (in step mode the clock labels are uneven: that is the point)
  for (let m = Math.ceil(t0 / 30) * 30; m <= t1; m += mode === 'steps' ? 10 : 30) {
    if (mode === 'steps' && k_last !== undefined && x(m) - k_last < 34) continue; var k_last = x(m);
    add(`<line class="grid" x1="${x(m)}" x2="${x(m)}" y1="20" y2="${H}"/>`);
    add(`<text x="${x(m)}" y="14" text-anchor="middle" class="mute">${hh(m)}</text>`);
  }
  // place lanes and robot path
  let y0 = 30;
  P.forEach((p, k) => add(`<text x="${L - 8}" y="${y0 + k*ROW + 12}" text-anchor="end">${pname(p)}</text>`));
  const py = p => y0 + P.indexOf(p) * ROW + 8;
  const path = (r, col, w, op) => {
    const pts = []; r.rows.filter(z => z.t >= t0 && z.t <= t1 && z.at_after).forEach(z => {
      if (P.includes(z.at_before || 'dock')) pts.push([x(z.t), py(z.at_before || 'dock')]);
      if (P.includes(z.at_after)) pts.push([x(Math.min(z.t_after, t1)), py(z.at_after)]); });
    if (pts.length) add(`<polyline fill="none" stroke="${col}" stroke-width="${w}" opacity="${op}" points="${pts.map(p=>p.join(',')).join(' ')}"/>`);
  };
  if (ref) path(ref, 'var(--ref)', 1.5, .8);
  path(run, 'var(--ink)', 1.6, .9);
  run.rows.filter(z => z.t >= t0 && z.t <= t1 && P.includes(z.at_after)).forEach(z => {
    const cx = x(z.t), cy = py(z.at_after), info = `${hh(z.t)} ${z.call} → ${z.note}`.replace(/"/g, "'");
    let mark = '';
    if (z.note.startsWith('error')) mark = `<text x="${cx}" y="${cy+4}" text-anchor="middle" style="fill:var(--bad);font-weight:700">!</text>`;
    else if (z.note === 'gripper closed on nothing') mark = `<text x="${cx}" y="${cy+4}" text-anchor="middle" style="fill:var(--hand);font-weight:700">✕</text>`;
    else if (z.name === 'pick') mark = `<circle cx="${cx}" cy="${cy}" r="3.5" style="fill:var(--ok)"/>`;
    else if (z.name === 'place') mark = `<rect x="${cx-3}" y="${cy-3}" width="6" height="6" style="fill:var(--ink)"/>`;
    else if (z.name === 'wait' || z.name === 'start_process') mark = `<rect x="${cx}" y="${cy-2}" width="${Math.max(2, x(Math.min(z.t_after,t1)) - cx)}" height="4" class="mute"/>`;
    else if (z.name === 'end_shift') mark = `<text x="${cx}" y="${cy+4}" text-anchor="middle">⏻</text>`;
    if (mark) add(`<g class="hov" data-tip="${info}">${mark}<circle cx="${cx}" cy="${cy}" r="7" fill="transparent"/></g>`);
  });
  // world events
  const ey0 = 20, ey1 = y0 + P.length * ROW;
  run.events.filter(e => evT(e) >= t0 && evT(e) <= t1 && e.kind !== 'condition').forEach(e => {
    const ex = x(evT(e)), unseen = e.seen === false;
    add(`<g class="hov" data-tip="${e.time} ${e.kind.replace(/_/g,' ')}${unseen ? ' (unseen by the robot)' : ''}: ${JSON.stringify(e.items || e.item || e.fixture || e.cls || '').replace(/"/g,'')}">
      <line x1="${ex}" x2="${ex}" y1="${ey0}" y2="${ey1}" stroke="var(--ev)" stroke-width="2" ${unseen ? 'stroke-dasharray="4 3"' : ''}/>
      <rect x="${ex-6}" y="${ey0}" width="12" height="${ey1-ey0}" fill="transparent"/></g>`);
  });
  // item lanes
  let y = y0 + P.length * ROW + 30;
  add(`<text x="8" y="${y - 10}" class="mute">items</text>`);
  const bars = (r, name, yy, h) => {
    const rows = r.rows, segs = [];
    for (let k = 0; k < rows.length; k++) {  // merge consecutive rows with the same state into one bar
      const a = Math.max(rows[k].t_after, t0), b = Math.min(k + 1 < rows.length ? rows[k+1].t_after : t1, t1);
      if (b <= a || a > t1) continue;
      const st = rows[k].items[name].concat([rows[k].held_after === name]), key = JSON.stringify(st), last = segs[segs.length - 1];
      if (last && last.key === key && Math.abs(last.b - a) < 1e-6) last.b = b; else segs.push({a, b, st, key});
    }
    for (const {a, b, st} of segs) {
      const [place, shelf, cond, ok, held] = st;
      if (!place && !held) continue;
      const col = held ? 'var(--hand)' : ok ? 'var(--ok)' : 'var(--bad)';
      const tipt = `${name}: ${held ? 'in hand' : pname(place) + (shelf ? ' / ' + shelf + ' shelf' : '')}${cond !== 'ok' ? ' · ' + cond : ''} (${hh(a)}–${hh(b)})`;
      add(`<rect class="hov" data-tip="${tipt}" x="${x(a)}" y="${yy}" width="${Math.max(1, x(b) - x(a))}" height="${h}" style="fill:${col}" opacity="${r === ref ? .45 : .85}"/>`);
      if (cond !== 'ok') add(`<rect x="${x(a)}" y="${yy + h*0.35}" width="${Math.max(1, x(b) - x(a))}" height="${h*0.3}" fill="#000" opacity=".55" pointer-events="none"/>`);
    }
  };
  items.forEach(name => {
    add(`<text x="${L - 8}" y="${y + 11}" text-anchor="end">${name}</text>`);
    bars(run, name, y, LANE - 3);
    if (ref) bars(ref, name, y + LANE - 1, 5);
    y += ref ? LANE + 6 : LANE + 2;
  });
  // selected failure
  if (sel && sel.t != null && sel.t >= t0 && sel.t <= t1)
    add(`<line x1="${x(sel.t)}" x2="${x(sel.t)}" y1="20" y2="${H}" stroke="var(--bad)" stroke-width="2"/>`);
  const svg = document.getElementById('chart');
  svg.setAttribute('width', W); svg.setAttribute('height', H); svg.setAttribute('viewBox', `0 0 ${W} ${H}`);
  svg.innerHTML = s.join('');
  svg.querySelectorAll('.hov').forEach(g => {
    g.onmousemove = ev => { tip.style.display = 'block'; tip.textContent = g.dataset.tip; tip.style.left = (ev.clientX + 12) + 'px'; tip.style.top = (ev.clientY + 12) + 'px'; };
    g.onmouseleave = () => tip.style.display = 'none';
  });
}
tabs(); draw();
</script></body></html>
"""


if __name__ == "__main__":
    main()

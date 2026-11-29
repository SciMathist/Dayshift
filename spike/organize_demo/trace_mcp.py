"""Read-only MCP server over Pantry Reset run folders: lets any agent answer questions about runs.

Throwaway demo code (spike); a draft of the connector for the planned `dsz.trace`. It uses
the official MCP Python SDK (`mcp` 2.3.0, installed in the spike venv) over stdio.

    ../.venv/bin/python trace_mcp.py [--runs out/runs]

Evaluator side only: run logs hold the hidden events. Never give this server to a policy.

| Tool | Returns |
|---|---|
| `list_runs` | Every run: agent, model, robot, seed, score, cost, whether it has a full trace |
| `run_summary` | Checks, effort, failure causes and world events of one run |
| `failure_causes` | Labeled causes with evidence, for one run or all runs, with counts per label |
| `item_timeline` | Where one item was, its condition, and who moved it, over the run |
| `trace_window` | The calls, world events and the robot's place in a time window |
| `agent_reasoning` | An LLM policy's own words (transcript) around a moment |
| `compare_runs` | Two runs side by side: effort per day, checks, causes, when each item was first stored |
"""

from __future__ import annotations

import argparse
import json
import re
from collections import Counter
from pathlib import Path

from mcp.server.mcpserver import MCPServer

from trace_label import DAY, label_run
from trace_view import PHYSICAL, effort

RUNS = Path(__file__).parent / "out" / "runs"


# ---- run access ---------------------------------------------------------------------------
class Runs:
    """Find and load run folders."""

    def __init__(self, root: Path) -> None:
        """Serve runs below `root`."""
        self.root = root
        self._cache: dict[str, dict] = {}

    def ids(self) -> list[str]:
        """Return run ids (folder names) that hold a run log."""
        return sorted(p.name for p in self.root.iterdir() if p.is_dir() and list(p.glob("run_log*.json")))

    def resolve(self, run: str) -> str:
        """Return the run id that matches `run` exactly, or as the only id containing it.

        Raises:
            ValueError: if no run or several runs match.
        """
        ids = self.ids()
        if run in ids:
            return run
        hits = [i for i in ids if run in i]
        if len(hits) != 1:
            raise ValueError(f"run '{run}' matches {hits or 'nothing'}; known runs: {ids}")
        return hits[0]

    def log(self, run: str) -> dict:
        """Return the run log of a run."""
        rid = self.resolve(run)
        if rid not in self._cache:
            self._cache[rid] = json.loads(next((self.root / rid).glob("run_log*.json")).read_text())
        return self._cache[rid]

    def folder(self, run: str) -> Path:
        """Return the folder of a run."""
        return self.root / self.resolve(run)


# ---- tools --------------------------------------------------------------------------------
def list_runs(runs: Runs, contains: str = "") -> dict:
    """Return every run, optionally only ids containing `contains`."""
    out = []
    for rid in runs.ids():
        if contains and contains not in rid:
            continue
        log, folder = runs.log(rid), runs.folder(rid)
        session = folder / "session.json"
        cost = json.loads(session.read_text()).get("total_cost_usd") if session.exists() else None
        out.append({"run": rid, "agent": log.get("agent"), "robot": log.get("robot", "panda"), "seed": log.get("seed"),
                    "score": log.get("score"), "passed": log.get("passed"), "checks": len(log.get("checks", [])),
                    "skill_calls": log.get("skill_calls"), "cost_usd": round(cost, 3) if cost else None,
                    "has_trace": bool(log.get("trace")), "has_transcript": (folder / "transcript.log").exists()})
    return {"runs": out}


def run_summary(runs: Runs, run: str) -> dict:
    """Return the checks, effort, failure causes and world events of one run."""
    log = runs.log(run)
    out = {"run": runs.resolve(run), "agent": log.get("agent"), "score": log["score"], "passed": log["passed"],
           "checks": log["checks"], "events": [e for e in log["events"] if e["kind"] != "condition"],
           "condition_changes": [e for e in log["events"] if e["kind"] == "condition"]}
    if log.get("trace"):
        out["effort"] = effort(log)
        out["failure_causes"] = _causes(log)
    else:
        out["note"] = "this run predates the trace writer: no effort numbers or failure causes"
    return out


def failure_causes(runs: Runs, run: str = "all") -> dict:
    """Return failure causes for one run, or for all traced runs with counts per label."""
    ids = [runs.resolve(run)] if run != "all" else [i for i in runs.ids() if runs.log(i).get("trace")]
    per_run = {i: _causes(runs.log(i)) for i in ids}
    counts = Counter(c["label"] for causes in per_run.values() for c in causes)
    return {"counts_by_label": dict(counts.most_common()), "by_run": per_run}


def item_timeline(runs: Runs, run: str, item: str) -> dict:
    """Return the item's changes of place or condition over the run, and the robot's actions on it."""
    log = _traced(runs, run)
    if item not in log["items"]:
        raise ValueError(f"unknown item '{item}'; items: {list(log['items'])}")
    out, last, prev_t = [], None, -1.0
    for r in log["trace"]:
        for e in _item_events(log, item, prev_t, r["t_after"]):  # what the world did while the robot was busy or away
            out.append({"day": e["day"], "time": e["time"], "row": None, "where": e.get("to"),
                        "condition": e.get("state"), "cause": f"world: {e['kind'].replace('_', ' ')}"
                        + (f" ({e['why']})" if e.get("why") else "")})
        prev_t = r["t_after"]
        state = r["items"][item] + [r["held_after"] == item]
        if state != last:
            place, shelf, cond, held = state
            out.append({"day": _day(r["t_after"]), "time": _hhmm(r["t_after"]), "row": r["i"],
                        "where": "hand" if held else place, "shelf": shelf, "condition": cond,
                        "cause": f"robot: {r['call']}" if item in (r["held_before"], r["held_after"]) else
                        "start" if r["i"] == 0 else "state after the world events above"})
            last = state
    seen = [{"day": _day(r["t"]), "time": _hhmm(r["t"]), "at": r["at_after"]} for r in log["trace"] if item in r["seen"]]
    return {"item": item, **log["items"][item], "changes": out, "seen_count": len(seen), "first_seen": seen[:1],
            "last_seen": seen[-1:]}


def trace_window(runs: Runs, run: str, day: int, start: str = "07:30", end: str = "12:00", limit: int = 80) -> dict:
    """Return calls and world events between two clock times of one day."""
    log = _traced(runs, run)
    t0, t1 = (day - 1) * DAY + _minutes(start), (day - 1) * DAY + _minutes(end)
    calls = [{"row": r["i"], "time": _hhmm(r["t"]), "call": r["call"], "note": r["note"], "at": r["at_after"],
              "holding": r["held_after"], "seen": r["seen"]} for r in log["trace"] if t0 <= r["t"] <= t1]
    events = [e for e in log["events"] if t0 <= _t(e) <= t1]
    return {"day": day, "from": start, "to": end, "calls": calls[:limit], "calls_total": len(calls),
            "truncated": len(calls) > limit, "events": events}


def agent_reasoning(runs: Runs, run: str, day: int, around: str = "", window_min: int = 30, limit: int = 40) -> dict:
    """Return an LLM policy's own words near a moment (all of the day if `around` is empty)."""
    path = runs.folder(run) / "transcript.log"
    if not path.exists():
        return {"note": "no transcript: this run's agent is not an LLM, or its transcript was not kept"}
    t = _minutes(around) if around else None
    out, stamp = [], None
    for line in path.read_text().splitlines():
        if m := re.search(r"Day (\d) (\d\d:\d\d)", line):
            stamp = (int(m.group(1)), m.group(2))
        if line.startswith("CLAUDE:") and stamp and stamp[0] == day:
            if t is None or abs(_minutes(stamp[1]) - t) <= window_min:
                out.append({"time": stamp[1], "said": line[len("CLAUDE: "):]})
    return {"day": day, "around": around or "whole day", "lines": out[-limit:], "total": len(out)}


def compare_runs(runs: Runs, a: str, b: str) -> dict:
    """Compare two runs: effort per day, checks that differ, causes, and when each item was first stored."""
    la, lb = _traced(runs, a), _traced(runs, b)
    diff = [{"check": ca["name"], runs.resolve(a): ca["passed"], runs.resolve(b): cb["passed"]}
            for ca, cb in zip(la["checks"], lb["checks"]) if ca["name"] == cb["name"] and ca["passed"] != cb["passed"]]
    return {"runs": [runs.resolve(a), runs.resolve(b)], "scores": [la["score"], lb["score"]],
            "effort": [effort(la), effort(lb)], "per_day_calls": [_per_day(la), _per_day(lb)],
            "checks_that_differ": diff, "causes": [_causes(la), _causes(lb)],
            "first_stored": {item: [_first_stored(la, item), _first_stored(lb, item)] for item in la["items"]}}


# ---- helpers ------------------------------------------------------------------------------
def _traced(runs: Runs, run: str) -> dict:
    """Return a run log that has a trace.

    Raises:
        ValueError: if the run predates the trace writer.
    """
    log = runs.log(run)
    if not log.get("trace"):
        raise ValueError(f"run '{runs.resolve(run)}' has no trace (it predates the trace writer)")
    return log


def _causes(log: dict) -> list[dict]:
    """Return failure causes without row numbers (agents do not need them)."""
    return [{"label": c["label"], "item": c["item"], "checks": c["checks"], "evidence": c["evidence"]}
            for c in label_run(log)]


def _per_day(log: dict) -> dict:
    """Return per-day call counts by kind."""
    out: dict[int, Counter] = {}
    for r in log["trace"]:
        if r["name"] != "start":
            out.setdefault(_day(r["t"]), Counter())[r["name"]] += 1
    return {d: {"physical": sum(v for k, v in c.items() if k in PHYSICAL), **dict(c)} for d, c in out.items()}


def _first_stored(log: dict, item: str) -> str | None:
    """Return when the robot first put the item down in a storage fixture, as 'day N HH:MM'."""
    for r in log["trace"]:
        if r["held_before"] == item and r["note"].startswith("placed in") and r["at_after"] in (
                "fridge", "pantry", "tins", "dishes"):
            return f"day {_day(r['t'])} {_hhmm(r['t'])}"
    return None


def _item_events(log: dict, item: str, after: float, until: float) -> list[dict]:
    """Return world events that touched the item in (after, until]."""
    return [e for e in log["events"] if after < _t(e) <= until and (
        e.get("item") == item or item in (e.get("items") or []))]


def _t(e: dict) -> float:
    """Return an event's time in minutes from day 1 00:00."""
    return (e["day"] - 1) * DAY + _minutes(e["time"])


def _minutes(hhmm: str) -> int:
    """Return HH:MM as minutes."""
    h, m = map(int, hhmm.split(":"))
    return h * 60 + m


def _day(t: float) -> int:
    """Return the one-based day of minute `t`."""
    return int(t // DAY) + 1


def _hhmm(t: float) -> str:
    """Return minute `t` of a day as HH:MM."""
    m = int(t) % DAY
    return f"{m // 60:02d}:{m % 60:02d}"


# ---- MCP server ---------------------------------------------------------------------------
INSTRUCTIONS = ("Read-only access to Pantry Reset robot runs (an organizing task in a simulated kitchen over three "
                "shifts). Start with list_runs. Answer from the tools' data and cite times, items and checks. "
                "Failure causes come from a rule-based labeler; say so when you rely on them.")


def build_server(runs: Runs) -> MCPServer:
    """Return the MCP server with every tool bound to `runs`."""
    server = MCPServer("dsz-trace", instructions=INSTRUCTIONS, version="0.1")

    @server.tool(name="list_runs")
    def _list_runs(contains: str = "") -> dict:
        """List every run with agent, model, robot, seed, score, cost and whether it has a full trace.

        `contains` keeps only run ids containing that text.
        """
        return list_runs(runs, contains)

    @server.tool(name="run_summary")
    def _run_summary(run: str) -> dict:
        """Checks, effort numbers, failure causes and world events of one run (id from list_runs, or a unique part)."""
        return run_summary(runs, run)

    @server.tool(name="failure_causes")
    def _failure_causes(run: str = "all") -> dict:
        """Labeled failure causes with evidence for one run, or for 'all' traced runs with counts per label."""
        return failure_causes(runs, run)

    @server.tool(name="item_timeline")
    def _item_timeline(run: str, item: str) -> dict:
        """Where one item was over a run, its condition, and what moved it (the robot or a world event)."""
        return item_timeline(runs, run, item)

    @server.tool(name="trace_window")
    def _trace_window(run: str, day: int, start: str = "07:30", end: str = "12:00", limit: int = 80) -> dict:
        """The robot's calls and the world events between two clock times (HH:MM) of one day (1-3)."""
        return trace_window(runs, run, day, start, end, limit)

    @server.tool(name="agent_reasoning")
    def _agent_reasoning(run: str, day: int, around: str = "", window_min: int = 30) -> dict:
        """An LLM policy's own words on one day (1-3), near a time HH:MM, or for the whole day if `around` is empty."""
        return agent_reasoning(runs, run, day, around, window_min)

    @server.tool(name="compare_runs")
    def _compare_runs(a: str, b: str) -> dict:
        """Compare two runs: effort per day, checks that differ, failure causes, when each item was first stored."""
        return compare_runs(runs, a, b)

    return server


def main() -> None:
    """Serve the tools over stdio."""
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--runs", type=Path, default=RUNS)
    build_server(Runs(ap.parse_args().runs)).run("stdio")


if __name__ == "__main__":
    main()

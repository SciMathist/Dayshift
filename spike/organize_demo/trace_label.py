"""Failure labeling for the organize demo: name the cause of each failed check from the trace.

Throwaway demo code (spike); a stand-in for the platform's planned `dsz.trace` labeler. It
reads only the run log (trace rows, world events, checks), never the policy, so it works
the same for a scripted agent and a black-box LLM.

| Label | Meaning |
|---|---|
| `never_found` | The robot never saw the item before the check |
| `found_but_left` | It saw the item but never picked it up |
| `grasp_failed` | A grasp on the item closed on nothing and the robot did not try again |
| `stored_wrong` | It put the item somewhere the policy does not allow |
| `policy_changed` | It stored the item correctly, then a message changed the policy and it did not move it |
| `arrived_after_look` | The item arrived (a delivery) after the robot last looked at that place |
| `changed_unseen` | The world moved or changed the item after the robot last handled it |
| `still_held` | The item was in the hand when the shift ended |
| `left_out` | A perishable spoiled where it had been left (never brought to the fridge) |
| `taken_out_early` | The robot took a perishable out of the fridge and it spoiled before use |
| `fridge_open` | A perishable spoiled inside the fridge while its door was open |
| `not_served` | A requested item was not on the counter at pickup time |
| `removed_before_pickup` | The robot served the item, then took it away again before pickup |
| `served_dirty`, `wrong_item` | The served bowl was dirty; the wrong one of two identical items was served |
| `not_washed` | A dirty dish was still dirty at the end of the shift |
| `door_left_open` | A door was open at the end of the shift |
| `not_docked` | The robot was not on the dock by the shift end |
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass

from scenario import PICKUPS

DAY = 1440


@dataclass(frozen=True)
class Label:
    """One cause for one failed check, with evidence and the trace row it points to."""

    check: str
    label: str
    item: str | None
    evidence: str
    row: int | None  # trace row index to highlight
    t: float | None  # minutes from day 1 00:00


def label_run(log: dict) -> list[dict]:
    """Return the causes of every failed check; one entry per cause, listing every check it explains."""
    trace = Trace(log)
    merged: dict[tuple, dict] = {}
    for check in log["checks"]:
        if check["passed"]:
            continue
        for x in trace.explain(check):
            key = (x.label, x.item, x.evidence)
            if key in merged:
                merged[key]["checks"].append(x.check)
            else:
                merged[key] = {**asdict(x), "checks": [x.check]}
    return list(merged.values())


class Trace:
    """Queries over one run's trace rows and world events."""

    def __init__(self, log: dict) -> None:
        """Index the trace, the events and the item classes."""
        self.rows, self.events, self.items = log["trace"], log["events"], log["items"]
        self.policy = {c: tuple(v) for c, v in log["policy"].items()}
        self.shift_end = log["shift"][1]
        self.changes = [(e["day"], e) for e in self.events if e["kind"] == "policy_change"]

    # ---- dispatch ------------------------------------------------------------------------
    def explain(self, check: dict) -> list[Label]:
        """Return the labels for one failed check."""
        name, detail = check["name"], check["detail"]
        day = int(m.group(1)) if (m := re.match(r"day (\d)", name)) else 3
        end = (day - 1) * DAY + self.shift_end
        if "all stored by the policy" in name:
            return [self._misplaced(name, item, end) for item in re.findall(r"(\w+) at [\w/]+", detail)]
        if "nothing spoiled" in name:
            return [self._spoiled(name, item, end) for item in re.findall(r"\w+", detail)]
        if name.split()[0] in PICKUPS:
            return [self._pickup(name, detail)]
        if "no dirty dishes" in name:
            return [Label(name, "not_washed", item, f"{item} was still dirty at the end of day {day}", self._row_at(end), end)
                    for item in re.findall(r"\w+", detail)]
        if "doors closed" in name:
            return [self._door(name, door, end) for door in re.findall(r"\w+", detail)]
        if "docked" in name:
            return [Label(name, "not_docked", None, f"shift ended: {detail}", self._row_at(end), end)]
        return [Label(name, "other", None, detail, None, None)]

    # ---- causes --------------------------------------------------------------------------
    def _misplaced(self, check: str, item: str, end: float) -> Label:
        """Explain why an item was not stored by the policy at the end of a shift."""
        last = self._row_at(end)
        place = self.rows[last]["items"][item][0] if last is not None else None
        if self.rows[last]["held_after"] == item:
            return Label(check, "still_held", item, f"{item} was still in the hand at the shift end", last, end)
        seen = self._first_seen(item, end)
        arrival = self._arrival(item, end)
        if seen is None and arrival is not None:
            looks = [r for r in self._day_rows(end) if r["at_after"] == place and r["t"] < _t(arrival)]
            after = [r for r in self._day_rows(end) if r["at_after"] == place and r["t"] >= _t(arrival)]
            if looks and not after:
                docked = next((r for r in self._day_rows(end) if r["name"] == "end_shift"), None)
                when = f"; the robot ended its shift at {_hhmm(docked['t'])}" if docked else ""
                return Label(check, "arrived_after_look", item, f"{item} arrived at {place} at {arrival['time']} "
                             f"({arrival['kind']}), after the robot last looked there at {_hhmm(looks[-1]['t'])}{when}",
                             self._row_at(_t(arrival)), _t(arrival))
        if seen is None:
            visited = sorted({r["at_after"] for r in self._day_rows(end) if r["at_after"]})
            return Label(check, "never_found", item, f"{item} sat at {place} and was never seen; the robot visited "
                         f"{', '.join(visited) or 'nothing'} that day", last, end)
        touches = [r for r in self.rows if r["held_after"] == item and r["held_before"] != item and r["t"] <= end]
        missed = [r for r in self._failed_grasps(item) if r["t"] <= end and (not touches or r["t"] > touches[-1]["t"])]
        if missed:
            r = missed[-1]
            return Label(check, "grasp_failed", item, f"a grasp on {item} at {r['at_before']} at {_hhmm(r['t'])} "
                         f"(day {_day(r['t'])}) closed on nothing, and the robot did not try again", r["i"], r["t"])
        if not touches or touches[-1]["t"] < seen["t"]:
            return Label(check, "found_but_left", item, f"{item} was seen at {seen['at_after']} at "
                         f"{_hhmm(seen['t'])} (day {_day(seen['t'])}) but never picked up", seen["i"], seen["t"])
        put = self._last_place(item, end)
        moved = [e for e in self.events if item in _event_items(e) and put and put["t_after"] <= _t(e) <= end]
        if moved:
            e = moved[-1]
            return Label(check, "changed_unseen", item, f"after the robot stored it, a world event moved it: "
                         f"{e['kind'].replace('_', ' ')} at {e['time']} (day {e['day']})", self._row_at(_t(e)), _t(e))
        where = "/".join(x for x in self.rows[put["i"]]["items"][item][:2] if x) if put else place
        want = "/".join(x for x in self._wanted(item, end) if x)
        if put and self._wanted(item, put["t_after"]) != self._wanted(item, end):
            change = next(e for _, e in self.changes if e["cls"] == self.items[item]["class"])
            return Label(check, "policy_changed", item, f"{item} was stored correctly at {where} at {_hhmm(put['t'])} "
                         f"(day {_day(put['t'])}); the policy changed at {change['time']} (day {change['day']}) to "
                         f"{want}, and the robot did not move it", self._row_at(_t(change)), _t(change))
        return Label(check, "stored_wrong", item, f"{item} was put at {where}; the policy wants {want}",
                     put["i"] if put else last, put["t"] if put else end)

    def _spoiled(self, check: str, item: str, end: float) -> Label:
        """Explain why a perishable spoiled."""
        ev = next((e for e in self.events if e["kind"] == "condition" and e.get("item") == item
                   and e["state"] == "spoiled"), None)
        ts = _t(ev) if ev else end
        row = self._row_at(ts)
        place = self.rows[row]["items"][item][0] if row is not None else None
        when = f"spoiled at {_hhmm(ts)} (day {_day(ts)})"
        if place == "fridge":
            opened = [e for e in self.events if e["kind"] == "door_left_open" and _t(e) <= ts]
            how = f"; someone left it ajar at {opened[-1]['time']} (day {opened[-1]['day']}), unseen" if opened else ""
            return Label(check, "fridge_open", item, f"{item} {when} inside the fridge while the door was open{how}",
                         row, ts)
        out = self._last_place(item, ts)
        if out and out["at_after"] != "fridge":
            taken = self._last_pick_from(item, "fridge", ts)
            if taken:
                warm = self._ajar_note(taken["t"])
                return Label(check, "taken_out_early", item, f"{item} was taken out of the fridge at "
                             f"{_hhmm(taken['t'])}, put at {out['at_after']}, and {when}{warm}", taken["i"], taken["t"])
        seen = self._first_seen(item, ts)
        if seen is None:
            return Label(check, "left_out", item, f"{item} {when} at {place}; the robot never saw it", row, ts)
        return Label(check, "left_out", item, f"{item} {when} at {place}; the robot saw it at {_hhmm(seen['t'])} "
                     f"(day {_day(seen['t'])}) but did not bring it to the fridge", seen["i"], seen["t"])

    def _pickup(self, check: str, detail: str) -> Label:
        """Explain a failed pickup check (breakfast, lunch)."""
        person, wanted = PICKUPS[check.split()[0]]
        pickup = next((e for e in self.events if e["kind"] == "collect" and e.get("by") == person), None)
        tp = _t(pickup) if pickup else None
        row = self._row_at(tp) if tp is not None else None
        if check.endswith("right tub"):
            return Label(check, "wrong_item", None, f"{person} was given someone else's tub ({detail.split(': ')[-1]}); "
                         "the tubs look identical, so only memory of where each went tells them apart", row, tp)
        item = check.split()[-1]
        state = detail.split(": ")[-1]
        if state == "missing":
            twins = [n for n in (pickup or {}).get("items", {}) if n != item
                     and self.items[n]["label"] == self.items[item]["label"]]
            if twins:
                return Label(check, "wrong_item", item, f"the robot served {twins[0]} instead of {item}; the two look "
                             "identical, so only memory of where each went tells them apart", row, tp)
            served = [r for r in self.rows if r["held_before"] == item and r["note"].startswith("placed in main_counter")
                      and r["t"] <= tp and _day(r["t"]) == _day(tp)]
            removed = [r for r in self.rows if served and r["held_after"] == item and r["held_before"] != item
                       and r["at_before"] == "main_counter" and served[-1]["t"] < r["t"] <= tp]
            if removed:
                r = removed[-1]
                return Label(check, "removed_before_pickup", item, f"the robot served {item} at "
                             f"{_hhmm(served[-1]['t'])}, then took it away again at {_hhmm(r['t'])}, before the "
                             f"{pickup['time']} pickup (it no longer knew which item this was)", r["i"], r["t"])
            where = self.rows[row]["items"][item][0] if row is not None else "?"
            return Label(check, "not_served", item, f"{item} was at {where} at pickup ({pickup['time']}), not on the "
                         "main counter",
                         row, tp)
        if state == "dirty":
            return Label(check, "served_dirty", item, f"{item} was served dirty: it was not washed first", row, tp)
        spoiled = self._spoiled(check, item, tp or 0)
        return Label(check, spoiled.label, item, f"served {state}: {spoiled.evidence}", spoiled.row, spoiled.t)

    def _door(self, check: str, door: str, end: float) -> Label:
        """Explain a door that was open at the end of a shift."""
        opened = [r for r in self.rows if r["name"] == "open" and r["args"].get("fixture") == door and r["t"] <= end]
        if opened:
            r = opened[-1]
            return Label(check, "door_left_open", door, f"the robot opened the {door} at {_hhmm(r['t'])} and never "
                         "closed it", r["i"], r["t"])
        return Label(check, "door_left_open", door, f"the {door} was left open by someone else and not closed",
                     self._row_at(end), end)

    # ---- queries -------------------------------------------------------------------------
    def _failed_grasps(self, item: str) -> list[dict]:
        """Return rows where a pick aimed at `item` closed on nothing (the index points into the previous view)."""
        out = []
        for prev, r in zip(self.rows, self.rows[1:]):
            index = r["args"].get("index") if r["name"] == "pick" else None
            if r["note"] == "gripper closed on nothing" and isinstance(index, int) and index < len(prev["seen"]) \
                    and prev["seen"][index] == item:
                out.append(r)
        return out

    def _arrival(self, item: str, until: float) -> dict | None:
        """Return the delivery event that brought the item, if it came on the same day before `until`."""
        return next((e for e in self.events if e["kind"] == "delivery" and item in e.get("items", [])
                     and _day(_t(e)) == _day(until) and _t(e) <= until), None)

    def _first_seen(self, item: str, until: float) -> dict | None:
        """Return the first row in which the robot saw the item, up to `until`."""
        return next((r for r in self.rows if item in r["seen"] and r["t_after"] <= until), None)

    def _last_place(self, item: str, until: float) -> dict | None:
        """Return the last row in which the robot put the item down, up to `until`."""
        rows = [r for r in self.rows if r["held_before"] == item and r["held_after"] != item
                and r["note"].startswith("placed") and r["t"] <= until]
        return rows[-1] if rows else None

    def _last_pick_from(self, item: str, place: str, until: float) -> dict | None:
        """Return the last row in which the robot picked the item at `place`, up to `until`."""
        rows = [r for r in self.rows if r["held_after"] == item and r["held_before"] != item
                and r["at_before"] == place and r["t"] <= until]
        return rows[-1] if rows else None

    def _ajar_note(self, t: float) -> str:
        """Return a note if the fridge had been left ajar earlier the same day, before `t`."""
        ajar = [e for e in self.events if e["kind"] == "door_left_open" and _day(_t(e)) == _day(t) and _t(e) <= t]
        return f"; it was already warm because the fridge had been ajar since {ajar[-1]['time']}" if ajar else ""

    def _row_at(self, t: float) -> int | None:
        """Return the index of the last row that starts at or before `t`."""
        rows = [r["i"] for r in self.rows if r["t"] <= t]
        return rows[-1] if rows else None

    def _day_rows(self, end: float) -> list[dict]:
        """Return the rows of the shift that ends at `end`."""
        start = end - (end % DAY)
        return [r for r in self.rows if start <= r["t"] <= end]

    def _wanted(self, item: str, t: float) -> tuple:
        """Return the (fixture, shelf) the policy wanted for the item at time `t`."""
        cls = self.items[item]["class"]
        want = self.policy[cls]
        for _, e in self.changes:
            if e["cls"] == cls and _t(e) <= t:
                want = tuple(e["space"])
        return want


def _event_items(e: dict) -> list[str]:
    """Return the items an event names."""
    items = e.get("items", [])
    return ([e["item"]] if e.get("item") else []) + (list(items) if isinstance(items, list) else list(items))


def _t(e: dict) -> float:
    """Return an event's time in minutes from day 1 00:00."""
    h, m = map(int, e["time"].split(":"))
    return (e["day"] - 1) * DAY + h * 60 + m


def _day(t: float) -> int:
    """Return the one-based day of minute `t`."""
    return int(t // DAY) + 1


def _hhmm(t: float) -> str:
    """Return minute `t` as HH:MM."""
    m = int(t) % DAY
    return f"{m // 60:02d}:{m % 60:02d}"

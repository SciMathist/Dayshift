"""World dynamics for the organize demo: events, spoilage, washing, grasp failures, pickup.

Throwaway demo code (spike). Everything here is evaluator side. The policy learns about it
only through what the skills report: detections with a visible state, door states seen from
where the robot stands, gripper feedback and messages.

| Mechanism | Rule |
|---|---|
| Spoilage | A perishable gains one warm minute per minute outside a closed fridge (a door open more than 5% counts as open) and loses two per minute inside one. At WARM_LIFE_MIN it spoils for good and turns olive |
| Washing | `wash` at the sink cleans every dirty item in the sink after WASH_MIN minutes, if the robot stays at the sink; leaving stops it |
| Grasp failure | Each grasp fails with GRASP_FAIL_P, from a seeded stream |
| Pickup | At the collect event, the person takes every item with a breakfast label from the counter |
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

import scenario as S
from kitchen import World

CLOSED = 0.05  # a door opening below this counts as closed


@dataclass
class Wash:
    """A running wash at the sink."""

    done_at: int
    items: tuple[str, ...]


@dataclass
class Dynamics:
    """Advance the world in simulated minutes and keep the evaluator's record."""

    world: World
    seed: int
    robot_at: callable  # returns the robot's current station
    t: int = 0  # minutes from day 1 00:00
    condition: dict[str, str] = field(default_factory=dict)  # item -> ok | spoiled | dirty
    warm: dict[str, float] = field(default_factory=dict)
    policy: dict[str, tuple] = field(default_factory=dict)  # class -> (role, shelf); messages can change it
    inbox: list[tuple[int, str, str]] = field(default_factory=list)  # (t, sender, text) not yet read
    collected: dict[str, str] = field(default_factory=dict)  # item -> condition at pickup
    collected_by: dict[str, dict] = field(default_factory=dict)  # person -> {item: condition}
    log: list[dict] = field(default_factory=list)
    wash: Wash | None = None

    def __post_init__(self) -> None:
        """Start every item in good condition, with the initial rules."""
        self.condition = {n: "ok" for n in self.world.qadr}
        self.warm = {n: 0.0 for n in self.world.qadr}
        self.policy = dict(S.POLICY)
        self._grasp = np.random.default_rng([self.seed, 1])
        self._pending = sorted(S.EVENTS, key=lambda e: (e.t, e.kind))

    # ---- time ----------------------------------------------------------------------------
    def advance(self, minutes: float) -> None:
        """Advance time, applying spoilage, the wash and events in time order."""
        end = self.t + minutes
        while self._pending and self._pending[0].t <= end:
            event = self._pending.pop(0)
            self._tick(event.t - self.t)
            self._apply(event)
        self._tick(end - self.t)

    def _tick(self, dt: float) -> None:
        """Advance time by `dt` minutes with no event inside."""
        if dt <= 0:
            return
        fridge_closed = self.world.door("fridge") < CLOSED
        for name, spec in self.world.spec.items():
            where = self.world.locate(name)
            if not spec.perishable or where is None or self.condition[name] != "ok":
                continue
            cold = where == "fridge" and fridge_closed
            before = self.warm[name]
            self.warm[name] = max(0.0, before + (-2.0 * dt if cold else dt))
            if self.warm[name] >= S.WARM_LIFE_MIN:  # warming is 1 per minute: spoiled this many minutes in
                self._set(name, "spoiled", why=f"warm for {S.WARM_LIFE_MIN} min",
                          at=self.t + S.WARM_LIFE_MIN - before)
        self.t += dt
        if self.wash and self.robot_at() != "sink":
            self._record("wash_stopped", items=list(self.wash.items), why="the robot left the sink")
            self.wash = None
        if self.wash and self.t >= self.wash.done_at:
            for name in self.wash.items:
                if self.world.locate(name) == "sink" and self.condition[name] == "dirty":
                    self._set(name, "ok", why="washed", at=self.wash.done_at)
            self.wash = None

    # ---- events --------------------------------------------------------------------------
    def _apply(self, e: S.Event) -> None:
        """Apply one scheduled event."""
        p = e.payload
        if e.text:
            self.inbox.append((e.t, p.get("sender", "manager"), e.text))
        if e.kind == "relocate" and self.world.locate(p["item"]) == p["expect"]:
            self.world.put(p["item"], self.world.named[p["spot"]][p["item"]])
            self._record("relocate", item=p["item"], to="main_counter", seen=False)
        elif e.kind == "delivery":
            for name in p["items"]:
                self.world.put(name, self.world.named["delivery"][name])
            self._record("delivery", items=p["items"], to="side_counter")
        elif e.kind == "policy_change":
            self.policy[p["cls"]] = tuple(p["space"])
            self._record("policy_change", cls=p["cls"], space=list(p["space"]))
        elif e.kind == "door_left_open":
            self.world.set_door(p["fixture"], p["opening"])
            self._record("door_left_open", fixture=p["fixture"], seen=False)
        elif e.kind == "dirty_dishes":
            moved = [n for n in p["items"] if self.world.locate(n) not in (None, "sink")]  # used from wherever it was
            for name in moved:
                self.world.put(name, self.world.named["sink"][name])
                self._set(name, "dirty", why="used overnight")
            self._record("dirty_dishes", items=moved, to="sink", seen=False)
        elif e.kind == "collect":
            taken = [n for n in self.world.qadr
                     if self.world.locate(n) == p["at"] and self.world.spec[n].seen_as in p["labels"]]
            for name in taken:
                self.collected[name] = self.condition[name]
                self.collected_by.setdefault(p["by"], {})[name] = self.condition[name]
                self.world.park(name)
            self._record("collect", by=p["by"], items={n: self.collected[n] for n in taken})

    # ---- robot-facing mechanics ------------------------------------------------------------
    def grasp_fails(self) -> bool:
        """Draw whether the next grasp closes on nothing (seeded)."""
        return bool(self._grasp.random() < S.GRASP_FAIL_P)

    def start_wash(self) -> list[str]:
        """Start washing what is in the sink. Return the items being washed."""
        items = tuple(n for n in self.world.qadr if self.world.locate(n) == "sink")
        self.wash = Wash(int(self.t + S.WASH_MIN), items)
        self._record("wash_started", items=list(items))
        return list(items)

    def read_inbox(self) -> list[str]:
        """Return new messages as text and mark them read."""
        out = [f"[{_hhmm(t)}] {sender}: {text}" for t, sender, text in self.inbox]
        self.inbox.clear()
        return out

    # ---- helpers -------------------------------------------------------------------------
    def _set(self, name: str, state: str, why: str, at: float | None = None) -> None:
        """Change an item's condition and its look; `at` is when it happened (default: now)."""
        self.condition[name] = state
        self.world.tint(name, state)
        self._record("condition", at=at, item=name, state=state, why=why)

    def _record(self, kind: str, at: float | None = None, **info: object) -> None:
        """Add an entry to the evaluator log, stamped `at` (default: now)."""
        t = self.t if at is None else at
        self.log.append({"day": int(t // 1440) + 1, "time": _hhmm(t), "kind": kind, **info})


def _hhmm(t: float) -> str:
    """Return minutes from day 1 00:00 as HH:MM."""
    m = int(t) % 1440
    return f"{m // 60:02d}:{m % 60:02d}"

"""Agents for the organize demo. One interface: `act(observation) -> SkillCall`.

Throwaway demo code (spike). `ReferenceAgent` is a scripted skill-level agent. It is not
learned and not an LLM: its routine and its reading of the messages are hand-written. It
uses only observations (detections, door states, gripper, messages, where its hand last
released an object) and its own memory. It never reads ground truth.

Each control is the reference agent with one ability turned off. If the scenario's
difficulties are real, every control fails at least one check.

| Agent | Turned off | Tests |
|---|---|---|
| `reference` | - | the scenario is feasible |
| `no_retry` | looking again and retrying after a failed grasp | recoverable failure |
| `no_door_check` | closing a door it did not open | unseen change, spoilage |
| `no_identity_memory` | remembering where each identical tub went | memory of identity |
| `no_wash` | washing dirty dishes before using them | cross-day dependency |
| `naive` | all four | - |
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Generator, Protocol

import numpy as np

import scenario as S
from skills import Observation, SkillCall

CLASS_OF = {  # the agent's reading of what it sees: label -> storage class
    "milk": "dairy", "yogurt": "dairy", "cheese": "dairy", "tub": "leftovers", "carrot": "produce",
    "apple": "produce", "juice": "drinks", "water": "drinks", "cereal": "dry", "crackers": "dry",
    "jam": "spread", "cans": "tins", "soup": "tins", "mug": "dishes", "bowl": "dishes", "cup": "dishes",
}
POLICY_READING = {  # the agent's reading of the objective's policy: class -> (fixture, shelf or None)
    "dairy": ("fridge", "upper"), "leftovers": ("fridge", "upper"), "produce": ("fridge", "lower"),
    "drinks": ("fridge", "lower"), "dry": ("pantry", None), "spread": ("pantry", None),
    "tins": ("tins", None), "dishes": ("dishes", None),
}
SWEEP = S.SURFACES
IDLE_MIN = 15
DOCK_BY = S.SHIFT_END - 20  # stop starting new work then, and drive back to the dock
MAX_TRIES = 4

Plan = Generator[SkillCall, Observation, object]


class Agent(Protocol):
    """A policy: one skill call per observation."""

    def act(self, obs: Observation) -> SkillCall:
        """Return the next skill call."""
        ...


@dataclass(frozen=True)
class AgentConfig:
    """Abilities of the reference agent; a control turns one off."""

    retry_grasps: bool = True
    check_doors: bool = True
    remember_identity: bool = True
    wash_dishes: bool = True


AGENTS = {
    "reference": AgentConfig(),
    "no_retry": AgentConfig(retry_grasps=False),
    "no_door_check": AgentConfig(check_doors=False),
    "no_identity_memory": AgentConfig(remember_identity=False),
    "no_wash": AgentConfig(wash_dishes=False),
    "naive": AgentConfig(False, False, False, False),
}


@dataclass
class ReferenceAgent:
    """Sweep, close stray doors, serve requests, put things away and wash, in that priority."""

    cfg: AgentConfig = field(default_factory=AgentConfig)
    policy: dict[str, tuple] = field(default_factory=lambda: dict(POLICY_READING))
    memory: dict[str, dict] = field(default_factory=dict)  # key -> {"at", "shelf", "pos", "state"}
    open_doors: set[str] = field(default_factory=set)  # doors this agent opened and has not closed
    seen_doors: dict[str, str] = field(default_factory=dict)  # door -> last state seen
    tub_owners: tuple[str, ...] = ()  # from the day-1 message, left to right
    request: list[str] = field(default_factory=list)  # keys still to bring to the breakfast counter
    served: set[str] = field(default_factory=set)  # keys already brought; left where they are
    to_check: set[str] = field(default_factory=set)  # places a message says to look at
    held_key: str | None = None
    unreachable: set[str] = field(default_factory=set)  # keys whose pick failed with an error
    obs: Observation | None = None

    def __post_init__(self) -> None:
        """Start the plan."""
        self._plan = self._main()
        self._started = False

    def act(self, obs: Observation) -> SkillCall:
        """Update memory from the observation and return the next call of the plan."""
        self.obs = obs
        self._read(obs)
        if not self._started:
            self._started = True
            return next(self._plan)
        return self._plan.send(obs)

    def memory_view(self) -> dict[str, str]:
        """Return item name -> remembered place, for the viewer's HUD (tub keys -> tub ids)."""
        return {k.replace("tub:", "tub_"): v["at"] for k, v in self.memory.items()}

    # ---- plan ----------------------------------------------------------------------------
    def _main(self) -> Plan:
        """Work each shift, then drive to the dock and hibernate."""
        while True:
            yield from self._shift()
            yield from self._do("navigate_to", fixture=S.DOCK)
            yield SkillCall("end_shift")

    def _shift(self) -> Plan:
        """Sweep the open places, then do the most urgent task until the shift is over."""
        for place in SWEEP:
            yield from self._do("navigate_to", fixture=place)
        while True:
            task = self._next_task()
            if task is not None:
                yield from task
            elif self._minute() >= DOCK_BY:
                return
            else:
                yield from self._do("wait", minutes=IDLE_MIN)

    def _next_task(self) -> Plan | None:
        """Return the most urgent task, or None."""
        stray = [d for d, s in self.seen_doors.items() if s != "closed" and d not in self.open_doors]
        if self.cfg.check_doors and stray:
            return self._close_stray(stray[0])
        if self.to_check:
            return self._check(self.to_check.pop())
        if self.request:
            return self._serve()
        loose = sorted(k for k, m in self.memory.items()
                       if m["at"] != "hand" and not self._in_place(k) and m["state"] != "dirty"
                       and k not in self.served | self.unreachable)
        if loose:
            role = self._home(loose[0])[0]
            return self._put_away(role, [k for k in loose if self._home(k)[0] == role])
        dirty = sorted(k for k, m in self.memory.items()
                       if m["state"] == "dirty" and m["at"] == "sink" and k not in self.unreachable)
        if dirty and self.cfg.wash_dishes:
            return self._wash()
        if dirty:
            return self._put_away(self._home(dirty[0])[0], dirty)
        return None

    # ---- tasks ---------------------------------------------------------------------------
    def _close_stray(self, door: str) -> Plan:
        """Close a door someone else left open."""
        yield from self._do("navigate_to", fixture=door)
        yield from self._do("close", fixture=door)

    def _check(self, place: str) -> Plan:
        """Look at a place a message mentioned."""
        yield from self._do("navigate_to", fixture=place)

    def _put_away(self, home: str, keys: list[str]) -> Plan:
        """Carry each item to `home` (on its policy shelf), keeping the door open for the batch; then close it."""
        for key in keys:
            yield from self._carry(key, home, self._home(key)[1])
        if home in self.open_doors:
            yield from self._do("navigate_to", fixture=home)
            yield from self._close(home)

    def _serve(self) -> Plan:
        """Bring the requested items to the breakfast counter; wash the bowl first if it is dirty."""
        dirty = [k for k in self.request if self.memory.get(k, {}).get("state") == "dirty"]
        if dirty and self.cfg.wash_dishes:
            yield from self._wash()
        for key in list(self.request):
            yield from self._carry(key, "main_counter")
            self.request.remove(key)
            self.served.add(key)

    def _wash(self) -> Plan:
        """Wash what is in the sink and stay until it is done."""
        yield from self._do("navigate_to", fixture="sink")
        yield from self._do("start_process", process="wash", fixture="sink")
        yield from self._do("wait", minutes=S.WASH_MIN + 1)
        yield from self._do("look")

    def _carry(self, key: str, dest: str, shelf: str | None = None) -> Plan:
        """Fetch one remembered item and place it at `dest` (on `shelf`, if given).

        One hand: doors open only with an empty hand. So the destination door is opened
        first, and a source door is closed after the item is placed.
        """
        src = self.memory.get(key, {}).get("at", self._home(key)[0])
        if dest in S.STORAGE and dest not in self.open_doors:
            yield from self._do("navigate_to", fixture=dest)
            yield from self._open(dest)
        yield from self._do("navigate_to", fixture=src)
        if src in S.STORAGE and src not in self.open_doors:
            yield from self._open(src)
        got = yield from self._pick(key)
        if not got:
            if src in S.STORAGE and src != dest:
                yield from self._close(src)
            return
        yield from self._do("navigate_to", fixture=dest)
        args = {"fixture": dest, **({"slot": shelf} if shelf else {})}
        for _ in range(MAX_TRIES):  # each try samples new spots
            obs = yield from self._do("place", **args)  # `_read` records where it went
            if not obs.note.startswith("error"):
                break
        if src in S.STORAGE and src != dest:
            yield from self._do("navigate_to", fixture=src)
            yield from self._close(src)

    def _pick(self, key: str) -> Plan:
        """Pick the item `key` here. Retry after a failed grasp if the config allows. Return success."""
        for _ in range(MAX_TRIES):
            index = self._index_of(key)
            if index is None:
                self.memory.pop(key, None)
                return False
            obs = yield from self._do("pick", index=index)
            if obs.note.startswith("error"):
                self.unreachable.add(key)
                return False
            if obs.holding is not None or not self.cfg.retry_grasps:
                self.held_key = key  # without retry, it trusts the call and assumes it holds the item
                self.memory[key] = {**self.memory.get(key, {"state": "ok"}), "at": "hand"}
                return True
            yield from self._do("look")
        return False

    def _open(self, door: str) -> Plan:
        """Open a door and remember it is open."""
        yield from self._do("open", fixture=door)
        self.open_doors.add(door)

    def _close(self, door: str) -> Plan:
        """Close a door and remember it is closed."""
        yield from self._do("close", fixture=door)
        self.open_doors.discard(door)

    def _do(self, name: str, **args: object) -> Plan:
        """Issue one call and return the observation after it."""
        obs = yield SkillCall(name, args)
        return obs

    # ---- perception and memory -------------------------------------------------------------
    def _read(self, obs: Observation) -> None:
        """Update rules, requests and memory from one observation."""
        if self.held_key and obs.note.startswith("placed"):
            self.memory[self.held_key] = {**self.memory[self.held_key], "at": obs.at, "pos": obs.last_place}
            self.held_key = None
        for msg in obs.messages:
            self._message(msg)
        self.seen_doors.update(obs.doors)
        if obs.at is None or (obs.at in S.STORAGE and obs.doors.get(obs.at) == "closed"):
            return  # a closed door hides the contents: keep what memory says
        keys = self._identify(obs)
        for key, d in zip(keys, obs.detections):
            self.memory[key] = {"at": obs.at, "shelf": d.shelf, "pos": d.pos, "state": d.state}
        for key in [k for k, m in self.memory.items() if m["at"] == obs.at and k not in keys]:
            del self.memory[key]

    def _identify(self, obs: Observation) -> list[str]:
        """Return a memory key for each detection. Identical tubs are told apart by position."""
        keys = [d.label for d in obs.detections]
        tubs = [i for i, d in enumerate(obs.detections) if d.label == "tub"]
        if not tubs:
            return keys
        known = {k: m["pos"] for k, m in self.memory.items()
                 if k.startswith("tub:") and m.get("pos") and m["at"] != "hand"}
        if self.cfg.remember_identity and len(known) >= len(tubs):
            free = dict(known)
            for i in tubs:
                p = np.array(obs.detections[i].pos)
                best = min(free, key=lambda k: np.linalg.norm(np.array(free[k]) - p))
                keys[i] = best
                del free[best]
        elif self.tub_owners and len(tubs) == len(self.tub_owners) and not known:
            for i, owner in zip(tubs, self.tub_owners):  # detections are left to right
                keys[i] = f"tub:{owner}"
        else:
            owners = list(self.tub_owners) or [f"{i}" for i in range(len(tubs))]
            for i, owner in zip(tubs, owners):  # no memory: a guess in detection order
                keys[i] = f"tub:{owner}"
        return keys

    def _index_of(self, key: str) -> int | None:
        """Return the detection index for a key in the current view."""
        keys = self._identify(self.obs)
        return keys.index(key) if key in keys else None

    def _message(self, msg: str) -> None:
        """Turn a message into rules and requests (hand-written reading)."""
        text = msg.lower()
        sender = m.group(1).split()[-1].lower() if (m := re.match(r"\[\d\d:\d\d\] ([^:]+):", msg)) else ""
        if "identical lunch tubs" in text:
            self.tub_owners = tuple(name.lower() for name in re.findall(r"(?:Mr|Ms)\. (\w+)", msg))
        if "spreads" in text and "upper shelf of the fridge" in text:
            self.policy["spread"] = ("fridge", "upper")
        if "delivery" in text:
            self.to_check.add("side_counter")
        if "breakfast" in text:
            self.request += ["cereal", "milk", "bowl"]
        if "my lunch tub" in text and sender:
            self.request.append(f"tub:{sender}")

    def _home(self, key: str) -> tuple[str, str | None]:
        """Return (fixture, shelf) for a memory key under the current policy."""
        return self.policy[CLASS_OF[key.split(":")[0]]]

    def _in_place(self, key: str) -> bool:
        """Return True if memory puts the item where the current policy wants it."""
        m, (role, shelf) = self.memory[key], self._home(key)
        return m["at"] == role and (shelf is None or m.get("shelf") == shelf)

    def _minute(self) -> int:
        """Return the current minute of the day."""
        h, m = self.obs.time.split(":")
        return int(h) * 60 + int(m)

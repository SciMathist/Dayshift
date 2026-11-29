"""Skill layer for the organize demo: the Day Shift Zero skill set on the kinematic robot.

Throwaway demo code (spike). `Skills.execute` runs one call, animates it, advances the
world's clock and dynamics, and returns a note. `Skills.observe` builds what a policy gets:
the clock, new messages, detections at the robot's station (label, visible state, 3-D
position; no ids), door states visible from there, and gripper feedback. Nothing else.

`place(fixture, slot)` puts the held object at a free spot that RoboCasa's sampler finds at
run time, clear of the objects already there; `slot` names a fridge shelf. `place` reports
"no space" only when the fixture (or shelf) has no free spot the robot can reach.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

import numpy as np

import scenario as S
from dynamics import Dynamics
from kitchen import World
from robot import BasePose, KinematicRobot

SECONDS = {"open": 10, "close": 10, "pick": 20, "place": 20, "look": 5, "start_process": 10}
DRIVE_S, DRIVE_S_PER_M = 20, 10
STANDOFFS = np.arange(1.10, 0.59, -0.02)  # base-to-target distances to try, farthest first
IK_TOL = 0.010
PRE = 0.14  # the base backs off this far (m) before the approach and after the retreat
FORWARD, DOWN = np.array([0.0, 1.0, 0.0]), np.array([0.0, 0.0, -1.0])  # layout 1: every fixture faces -y
PLACE_TRIES = 15  # free spots sampled per place; the nearest reachable one is used
VISIBLE_OPENING = 0.3  # contents of a storage fixture are visible above this door opening
FRAMES_PER_M, MIN_DRIVE, TURN = 26, 10, 6
ARM_FRAMES, DOOR_FRAMES, GRIP_FRAMES = 16, 14, 6


class SkillError(RuntimeError):
    """A call the robot cannot run. It takes no time and changes nothing."""


@dataclass(frozen=True)
class SkillCall:
    """One skill call from a policy."""

    name: str
    args: dict = field(default_factory=dict)

    def __str__(self) -> str:
        """Return the call as text."""
        return f"{self.name}({', '.join(f'{k}={v}' for k, v in self.args.items())})"


@dataclass(frozen=True)
class Detection:
    """One object in view: what a camera and detector give. No ids."""

    index: int
    label: str
    state: str  # "ok", or a visible condition such as "dirty" or "spoiled"
    pos: tuple[float, float, float]  # metres, world frame
    shelf: str | None = None  # the named shelf it is on, in fixtures with named shelves


@dataclass(frozen=True)
class Observation:
    """Everything the policy gets after a call."""

    day: int
    time: str
    at: str | None
    detections: tuple[Detection, ...]
    doors: dict  # door role -> "open" | "ajar" | "closed", for doors visible from here
    holding: str | None  # label of the held object, from the gripper camera
    gripper: str  # "open", "holding", "closed on nothing"
    note: str  # feedback from the last call
    messages: tuple[str, ...]  # new since the last observation
    last_place: tuple[float, float, float] | None  # where the hand released the last object


@dataclass
class Skills:
    """Run skill calls on the world. `on_frame` renders after every motion step."""

    world: World
    robot: KinematicRobot
    dyn: Dynamics
    on_frame: Callable[[], None]
    at: str | None = None
    held: str | None = None
    gripper: str = "open"
    current: str = ""
    calls: list[dict] = field(default_factory=list)
    _last_place: tuple | None = None

    # ---- entry points --------------------------------------------------------------------
    def execute(self, call: SkillCall) -> str:
        """Run one call and return its note. An invalid call returns an error note and takes no time."""
        self.current = str(call)
        record = {"day": int(self.dyn.t // 1440) + 1, "time": _hhmm(self.dyn.t), "call": str(call)}
        skill = getattr(self, f"_skill_{call.name}", None)
        try:
            if skill is None:
                raise SkillError(f"unknown skill '{call.name}'")
            note = skill(**call.args)
        except (SkillError, TypeError, ValueError) as e:
            note = f"error: {e}"
        record["note"] = note
        self.calls.append(record)
        return note

    def observe(self, note: str) -> Observation:
        """Return the policy's observation after a call."""
        t = self.dyn.t
        dets = tuple(Detection(i, self.world.spec[n].seen_as, self.dyn.condition[n],
                               tuple(round(float(v), 2) for v in self.world.pos(n)), self.world.shelf(n))
                     for i, n in enumerate(self.visible()))
        doors = {r: _door_word(self.world.door(r)) for r, frm in S.DOOR_VISIBLE_FROM.items() if self.at in frm}
        holding = self.world.spec[self.held].seen_as if self.held else None
        return Observation(int(t // 1440) + 1, _hhmm(t), self.at, dets, doors, holding, self.gripper, note,
                           tuple(self.dyn.read_inbox()), self._last_place)

    def visible(self) -> list[str]:
        """Return the items visible at the robot's station, left to right (backend side: ids)."""
        if self.at is None or (self.at in S.STORAGE and self.world.door(self.at) < VISIBLE_OPENING):
            return []
        here = [n for n in self.world.qadr if n != self.held and self.world.locate(n) == self.at]
        return sorted(here, key=lambda n: (round(float(self.world.pos(n)[0]), 3), n))

    # ---- skills --------------------------------------------------------------------------
    def _skill_navigate_to(self, fixture: str) -> str:
        """Drive to a fixture's station."""
        if fixture not in S.PLACES:
            raise SkillError(f"unknown place '{fixture}'")
        goal = self._station(fixture)
        here = self.robot.base_pose()
        self._drive(goal)
        self.at = fixture
        self._spend(DRIVE_S + DRIVE_S_PER_M * float(np.hypot(goal.x - here.x, goal.y - here.y)))
        return f"at {fixture}"

    def _skill_open(self, fixture: str) -> str:
        """Open the door of the fixture the robot stands at."""
        self._door(fixture, 1.0)
        return f"{fixture} door open"

    def _skill_close(self, fixture: str) -> str:
        """Close the door of the fixture the robot stands at."""
        self._door(fixture, 0.0)
        return f"{fixture} door closed"

    def _skill_look(self) -> str:
        """Observe again."""
        self._hold(6)
        self._spend(SECONDS["look"])
        return "looked"

    def _skill_wait(self, minutes: float) -> str:
        """Let time pass, in small steps so the clock and the world move on screen."""
        minutes = float(minutes)
        if not 0 < minutes <= 240:
            raise SkillError("minutes must be in (0, 240]")
        steps = int(min(40, 4 + minutes))
        for _ in range(steps):
            self.dyn.advance(minutes / steps)
            self.on_frame()
        return f"waited {minutes:g} min"

    def _skill_start_process(self, process: str, fixture: str) -> str:
        """Start a process on what is in a fixture. Only `wash` at the sink exists here."""
        if (process, fixture) != ("wash", "sink"):
            raise SkillError(f"cannot run {process} at {fixture}")
        if self.at != "sink":
            raise SkillError("out of reach")
        self._need_free_hand("start")
        if not any(self.world.locate(n) == "sink" for n in self.world.qadr):
            raise SkillError("nothing in the sink")
        items = self.dyn.start_wash()
        self._hold(8)
        self._spend(SECONDS["start_process"])
        return f"washing {len(items)} item(s)"

    def _skill_pick(self, index: int) -> str:
        """Grasp detection `index`. A grasp can close on nothing."""
        seen = self.visible()
        if self.held is not None:
            raise SkillError("hand is full")
        if not 0 <= int(index) < len(seen):
            raise SkillError("nothing there")
        item = seen[int(index)]
        fails = self.dyn.grasp_fails()
        self._reach(self.world.pos(item) + np.array([0.0, 0.0, 0.01]), grasp=True, item=item, slip=fails)
        self._spend(SECONDS["pick"])
        if fails:
            self.gripper = "closed on nothing"
            return "gripper closed on nothing"
        self.held, self.gripper = item, "holding"
        return f"holding {self.world.spec[item].seen_as}"

    def _skill_place(self, fixture: str, slot: str | None = None) -> str:
        """Place the held object in or on the fixture the robot stands at, on shelf `slot` if given."""
        if self.held is None:
            raise SkillError("nothing held")
        if fixture != self.at:
            raise SkillError("out of reach")
        if fixture in S.STORAGE and self.world.door(fixture) < 0.5:
            raise SkillError("door is closed")
        shelves = S.SHELVES.get(fixture, ())
        if slot is not None and slot not in shelves:
            raise SkillError(f"{fixture} has no shelf '{slot}'" + (f"; shelves: {', '.join(shelves)}" if shelves else ""))
        spot = self._reachable_spot(fixture, [slot] if slot else list(reversed(shelves)) or [None])
        if spot is None:
            raise SkillError("no space" + (f" on the {slot} shelf" if slot else ""))
        item, self.held = self.held, None
        self._reach(spot, grasp=False, item=item)
        self.gripper = "open"
        self._last_place = tuple(round(float(v), 2) for v in spot)
        self._spend(SECONDS["place"])
        where = self.world.shelf(item)
        return f"placed in {fixture}" + (f" ({where} shelf)" if where else "")

    def _need_free_hand(self, action: str) -> None:
        """Refuse a door or button action while the robot's only hand holds something. States the fact only.

        Raises:
            SkillError: if the robot has one hand and it is full.
        """
        if self.held is not None and self.robot.emb.hands == 1:
            raise SkillError(f"hand is full: can't {action}")

    def _reachable_spot(self, fixture: str, shelves: list[str | None]) -> np.ndarray | None:
        """Return the first free spot on the given shelves that the hand can reach while carrying."""
        rel = self.robot.carried[1] if self.robot.carried else None
        base = self.robot.base_pose()
        for shelf in shelves:
            spots = self.world.free_spots(self.held, fixture, shelf, tries=PLACE_TRIES)
            for spot in sorted(spots, key=lambda p: float(np.hypot(p[0] - base.x, p[1] - base.y))):
                try:
                    self._solve(spot, rel)
                except SkillError:
                    continue
                return spot
        return None

    # ---- motion --------------------------------------------------------------------------
    def _station(self, role: str) -> BasePose:
        """Return the base pose in front of a fixture's centre, or on the dock."""
        if role == S.DOCK:
            return BasePose(*S.DOCK_POSE, np.pi / 2)
        fx = self.world.fixture(role)
        return BasePose(float(fx.pos[0]), self.world.front_y(role) - self.robot.emb.clearance - 0.25, np.pi / 2)

    def _drive(self, goal: BasePose) -> None:
        """Drive the base in a straight line with the arm tucked."""
        self._move_to(self.robot.tucked(), TURN)
        here = self.robot.base_pose()
        n = max(MIN_DRIVE, int(float(np.hypot(goal.x - here.x, goal.y - here.y)) * FRAMES_PER_M))
        self._slide(goal, n)

    def _slide(self, goal: BasePose, frames: int) -> None:
        """Move the base without tucking the arm."""
        a, b = self.robot.base_joints(self.robot.base_pose()), self.robot.base_joints(goal)
        for k in range(1, frames + 1):
            s = _smooth(k / frames)
            self.robot.apply({j: a[j] + (b[j] - a[j]) * s for j in a})
            self.on_frame()

    def _reach(self, target: np.ndarray, grasp: bool, item: str, slip: bool = False) -> None:
        """Side-step to the target, approach with the base, grasp or release, and back off."""
        carried = self.robot.carried
        base, q_at, rot, grip_goal = self._solve(target, None if carried is None else carried[1])
        back = BasePose(base.x, base.y - PRE, base.yaw)
        self._drive(back)
        self._move_to({**q_at, **self.robot.fingers(1.0 if grasp else 0.0)}, ARM_FRAMES)
        self._slide(base, ARM_FRAMES - 4)
        if grasp:
            self._move_to(self.robot.fingers(0.0), GRIP_FRAMES)
            if not slip:
                self.robot.attach(self.world.qadr[item])
            lift, _ = self.robot.solve_ik(grip_goal + np.array([0.0, 0.0, 0.04]), rot, seed=q_at)
            self._move_to(lift, 8)
        else:
            self._move_to(self.robot.fingers(1.0), GRIP_FRAMES)
            self.robot.detach()
            self.world.put(item, target)
        self._slide(back, ARM_FRAMES - 4)
        self._move_to({**self.robot.tucked(), **self.robot.fingers(0.5)}, ARM_FRAMES)

    def _solve(self, target: np.ndarray, rel: np.ndarray | None) -> tuple[BasePose, dict, np.ndarray, np.ndarray]:
        """Return a base pose, arm joints, gripper rotation and gripper goal that put the hand at `target`.

        `rel` is a carried object's offset in the gripper frame. Tries a horizontal grasp,
        then a top-down one, each over a few sideways base offsets and base standoffs from far to near.

        Raises:
            SkillError: if no grasp and standoff reaches the target.
        """
        emb = self.robot.emb
        max_y = self.world.front_y(self.at) - emb.clearance
        saved = self.robot.joints()
        best = None
        tries = [(rot, dx, stand) for rot in (self.robot.grasp_frame(FORWARD), self.robot.grasp_frame(DOWN, FORWARD))
                 for dx in (emb.lateral, emb.lateral - 0.1, emb.lateral + 0.1) for stand in STANDOFFS]
        for rot, dx, stand in tries:
            goal = target - (np.zeros(3) if rel is None else rot @ rel)
            base = BasePose(float(goal[0]) + dx, min(float(goal[1]) - stand, max_y), np.pi / 2)
            self.robot.apply(self.robot.base_joints(base))
            q_at, err = self.robot.solve_ik(goal, rot, seed=self.robot.tucked())
            if best is None or err < best[0]:
                best = (err, base, q_at, rot, goal)
            if err < IK_TOL:
                break
        self.robot.apply(saved)
        if best[0] > IK_TOL:
            raise SkillError(f"out of reach (IK error {best[0] * 100:.1f} cm)")
        return best[1], best[2], best[3], best[4]

    def _door(self, fixture: str, goal: float) -> None:
        """Reach toward the door, swing it to `goal` and retract.

        Raises:
            SkillError: if the robot is not at the fixture or it has no door.
        """
        if fixture != self.at:
            raise SkillError("out of reach")
        if fixture not in S.STORAGE:
            raise SkillError("no door")
        self._need_free_hand("open" if goal > 0 else "close")
        fx = self.world.fixture(fixture)
        handle = np.array([fx.pos[0], self.world.front_y(fixture) - 0.12, min(fx.pos[2], 1.45)])
        q_handle, _ = self.robot.solve_ik(handle, self.robot.grasp_frame(FORWARD), seed=self.robot.tucked())
        self._move_to(q_handle, ARM_FRAMES - 4)
        start = self.world.door(fixture)
        for k in range(1, DOOR_FRAMES + 1):
            self.world.set_door(fixture, start + (goal - start) * _smooth(k / DOOR_FRAMES))
            self.robot.apply({})
            self.on_frame()
        self._move_to(self.robot.tucked(), ARM_FRAMES - 4)
        self._spend(SECONDS["open"])

    def _move_to(self, q: dict[str, float], frames: int) -> None:
        """Interpolate the named joints to `q` in joint space."""
        a = self.robot.joints()
        for k in range(1, frames + 1):
            s = _smooth(k / frames)
            self.robot.apply({j: a[j] + (v - a[j]) * s for j, v in q.items()})
            self.on_frame()

    def _hold(self, frames: int) -> None:
        """Render still frames."""
        for _ in range(frames):
            self.on_frame()

    def _spend(self, seconds: float) -> None:
        """Advance the world clock by a skill's duration."""
        self.dyn.advance(seconds / 60.0)


def _door_word(opening: float) -> str:
    """Return a door state as a word."""
    return "closed" if opening < 0.05 else "ajar" if opening < 0.8 else "open"


def _hhmm(t: float) -> str:
    """Return minutes from day 1 00:00 as HH:MM."""
    m = int(t) % 1440
    return f"{m // 60:02d}:{m % 60:02d}"


def _smooth(s: float) -> float:
    """Return a smoothstep easing of s in [0, 1]."""
    return s * s * (3.0 - 2.0 * s)

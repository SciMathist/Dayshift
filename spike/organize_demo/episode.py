"""One Pantry Reset episode: the world, the robot, the dynamics, the checks and the recording.

Throwaway demo code (spike). Both the in-process agents (`run_demo.py`) and the policy
server (`server.py`) drive an `Episode` the same way:

    ep = Episode(seed, video)
    obs = ep.start()
    while not ep.done:
        obs = ep.step(policy(obs))
    log = ep.finish(agent_name)

Each shift starts with the robot on its charging dock. `step(SkillCall("end_shift"))` puts
the robot into hibernation; it works only on the dock. The episode then lets the rest of
the shift pass, checks the kitchen, fast-forwards the night (applying the unseen night
events) and starts the next shift. If the robot works BATTERY_MIN past the shift end, the
battery runs out and the shift ends where the robot stands. The checks stay evaluator
side; the policy never sees them.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Callable

import imageio.v2 as imageio
import mujoco
import numpy as np

import kitchen
import scenario as S
from dynamics import Dynamics
from render import Recorder
from robot import EMBODIMENTS, KinematicRobot
from skills import Observation, SkillCall, SkillError, Skills

MAX_CALLS_PER_SHIFT = 400
SNAPSHOT_W, SNAPSHOT_H = 640, 360
EVENT_SPOT_ROLES = {"sink": "sink", "delivery": "side_counter", "stray": "main_counter"}  # spot set -> place
MIN_SPOT_GAP = 0.1  # metres between two spots of the same event
HEAD_LOOK_Z = {"fridge": 1.25, "pantry": 1.55, "dishes": 1.55, "sink": 0.85}  # where the head looks, by station


class Episode:
    """Run one seed of the scenario, one skill call at a time."""

    def __init__(self, seed: int, video: Path | None, memory_view: Callable[[], dict] | None = None,
                 robot: str = "panda", live: Path | None = None) -> None:
        """Build the kitchen with `robot` (an EMBODIMENTS key) and, if `video` is set, the recorder."""
        self.t0 = time.time()
        self.seed, self.robot_name = seed, robot
        emb = EMBODIMENTS[robot]
        self.world = kitchen.build(seed, emb.robosuite_name)
        self.robot = KinematicRobot(self.world.model, self.world.data, emb)
        self.robot.apply({**self.robot.tucked(), **self.robot.fingers(0.5)})
        self.skills: Skills | None = None
        self.dyn = Dynamics(self.world, seed, robot_at=lambda: self.skills.at if self.skills else None)
        self.skills = Skills(self.world, self.robot, self.dyn, on_frame=lambda: None)
        self._reachable_event_spots()
        self.rec = Recorder(self.world, self.robot, video, live) if video else None
        self.messages: list[str] = []
        self.checks: list[dict] = []
        self.trace: list[dict] = []  # one row per call: the platform's Call fields plus the world after it
        self.day = 1
        self.done = False
        self._shift_calls = 0
        self._camera: mujoco.Renderer | None = None
        if self.rec:
            self._wire_hud(memory_view)

    # ---- episode -------------------------------------------------------------------------
    def start(self) -> Observation:
        """Start day 1 at 07:30 with the robot on its dock and return the first observation."""
        self._to_dock()
        self.dyn.t = S.SHIFT_START
        self.dyn.advance(0)  # apply the 07:30 events
        self._card(1, [S.OBJECTIVE])
        obs = self._observe("start of shift: on the dock")
        self._trace_row("start", "start", {}, obs.note, self.dyn.t, S.DOCK, None)
        return obs

    def step(self, call: SkillCall) -> Observation:
        """Run one call, or hibernate on the dock, record it in the trace, and return the next observation."""
        before = (self.dyn.t, self.skills.at, self.skills.held)
        obs = self._step(call)
        self._trace_row(str(call), call.name, dict(call.args), obs.note, *before)
        return obs

    def _step(self, call: SkillCall) -> Observation:
        """Run one call, or hibernate on the dock, and return the next observation."""
        if self.done:
            return self._observe("the episode is over")
        self._shift_calls += 1
        if call.name == "end_shift":
            if self.skills.at != S.DOCK:
                return self._observe("error: not on the dock: can't hibernate")
            on_time = self.dyn.t <= self._shift_end()
            return self._end_shift(docked=on_time, how="on the dock" + ("" if on_time else ", late"))
        if self._shift_calls > MAX_CALLS_PER_SHIFT:
            return self._end_shift(docked=False, how="call limit reached")
        note = self.skills.execute(call)
        if self.dyn.t > self._shift_end() + S.BATTERY_MIN:
            return self._end_shift(docked=False, how=f"battery empty at {self.skills.at}")
        return self._observe(note)

    def finish(self, agent: str) -> dict:
        """Close the recording and return the run log (evaluator side)."""
        if self.rec:
            self.rec.title(["Result"], [f"{'PASS' if c['passed'] else 'FAIL'}  {c['name']}: {c['detail']}"
                                        for c in self.checks])
            self.rec.close()
        passed = bool(self.checks) and all(c["passed"] for c in self.checks)
        score = round(sum(c["passed"] for c in self.checks) / len(self.checks), 3) if self.checks else 0.0
        return {"scenario": "pantry_reset_v2", "agent": agent, "robot": self.robot_name, "seed": self.seed,
                "layout_id": S.LAYOUT_ID,
                "style_id": S.STYLE_ID, "motion": "kinematic (joint positions set directly; no grasp physics)",
                "completed_days": len({c["name"].split()[1] for c in self.checks if c["name"].startswith("day")}),
                "passed": passed, "score": score, "checks": self.checks, "skill_calls": len(self.skills.calls),
                "frames": self.rec.frames if self.rec else 0, "wall_seconds": round(time.time() - self.t0, 1),
                "events": self.dyn.log, "calls": self.skills.calls, "trace": self.trace,
                "items": {n: {"class": s.cls, "label": s.seen_as, "perishable": s.perishable}
                          for n, s in self.world.spec.items()},
                "policy": {c: list(v) for c, v in S.POLICY.items()}, "shift": [S.SHIFT_START, S.SHIFT_END]}

    def snapshot(self, path: Path) -> Path:
        """Save the robot's head-camera view as a PNG and return the path.

        The head camera is virtual: mounted on the base, looking forward and tilted toward
        the height of the fixture in front (RoboCasa's robot cameras look from behind the
        robot or from the wrist). The robot's own body is hidden in this view, because the
        tucked arm would cover the workspace.
        """
        if self._camera is None:
            self._camera = mujoco.Renderer(self.world.model, SNAPSHOT_H, SNAPSHOT_W)
        base = self.robot.base_pose()
        at = self.skills.at
        height = HEAD_LOOK_Z.get(at, 0.95)
        cam = mujoco.MjvCamera()
        cam.type = mujoco.mjtCamera.mjCAMERA_FREE
        cam.lookat[:] = [base.x + 0.75 * np.cos(base.yaw), base.y + 0.75 * np.sin(base.yaw), height]
        cam.azimuth, cam.elevation, cam.distance = np.degrees(base.yaw), -30.0, 1.25
        opt = mujoco.MjvOption()
        opt.geomgroup[:] = 0
        opt.geomgroup[1] = 1
        m, ids = self.world.model, self._robot_geoms()
        saved = m.geom_rgba[ids, 3].copy()
        m.geom_rgba[ids, 3] = 0.0
        try:
            self._camera.update_scene(self.world.data, camera=cam, scene_option=opt)
            imageio.imwrite(path, self._camera.render())
        finally:
            m.geom_rgba[ids, 3] = saved
        return path

    def _robot_geoms(self) -> np.ndarray:
        """Return the ids of the robot's geoms (arm, gripper and base)."""
        m = self.world.model
        names = [mujoco.mj_id2name(m, mujoco.mjtObj.mjOBJ_BODY, m.geom_bodyid[g]) or "" for g in range(m.ngeom)]
        return np.array([g for g, n in enumerate(names) if n.startswith(("robot0_", "gripper0_", "mobilebase0_"))])

    # ---- internals -----------------------------------------------------------------------
    def _trace_row(self, text: str, name: str, args: dict, note: str, t: float, at: str | None,
                   held: str | None) -> None:
        """Append one trace row: the call, where the robot was and held before and after, what it saw, the world."""
        seen = self.skills.visible()
        self.trace.append({
            "i": len(self.trace), "t": round(t, 2), "t_after": round(self.dyn.t, 2), "call": text, "name": name,
            "args": args, "note": note, "at_before": at, "at_after": self.skills.at, "held_before": held,
            "held_after": self.skills.held, "seen": seen, "view": bool(seen) or self.skills.at in S.SURFACES,
            "doors": {r: round(self.world.door(r), 2) for r in S.STORAGE},
            "items": {n: [self.world.locate(n), self.world.shelf(n), self.dyn.condition[n]] for n in self.world.qadr},
        })

    def _shift_end(self) -> int:
        """Return the end of today's shift, in minutes from day 1 00:00."""
        return (self.day - 1) * 1440 + S.SHIFT_END

    def _to_dock(self) -> None:
        """Put the robot on its dock, arm tucked (the start of every shift)."""
        self.robot.apply({**self.robot.base_joints(self.skills._station(S.DOCK)), **self.robot.tucked()})
        self.skills.at = S.DOCK

    def _reachable_event_spots(self) -> None:
        """Resample any event spot this robot cannot reach: world events must leave work the robot can do.

        Raises:
            RuntimeError: if no reachable spot is found for an event item.
        """
        for spot_set, role in EVENT_SPOT_ROLES.items():
            spots = self.world.named[spot_set]
            for item in list(spots):
                if self._reachable(role, spots[item]):
                    continue
                others = [p for n, p in spots.items() if n != item]
                good = [c for c in self.world.free_spots(item, role, None, tries=20)
                        if all(np.linalg.norm(c[:2] - p[:2]) > MIN_SPOT_GAP for p in others)
                        and self._reachable(role, c)]
                if not good:
                    raise RuntimeError(f"no reachable {spot_set} spot for {item}")
                spots[item] = good[0]

    def _reachable(self, role: str, pos: np.ndarray) -> bool:
        """Return True if the robot can reach `pos` while standing at `role`."""
        at, self.skills.at = self.skills.at, role
        try:
            self.skills._solve(pos + np.array([0.0, 0.0, 0.01]), None)
            return True
        except SkillError:
            return False
        finally:
            self.skills.at = at

    def _observe(self, note: str) -> Observation:
        """Return the observation and keep the messages for the HUD."""
        obs = self.skills.observe(note)
        self.messages.extend(obs.messages)
        return obs

    def _end_shift(self, docked: bool, how: str) -> Observation:
        """Let the rest of the shift pass, check the kitchen, then fast-forward to the next shift or end."""
        shift_end = self._shift_end()
        if self.dyn.t < shift_end:  # ending early: the world goes on without the robot until 12:00
            self.dyn.advance(shift_end - self.dyn.t)
        self.checks += check_day(self.world, self.dyn, self.skills, self.day)
        self.checks.append(_c(f"day {self.day} docked by 12:00", docked, how))
        self._shift_calls = 0
        if self.day == S.DAYS:
            self.done = True
            return self._observe("the episode is over")
        before = len(self.dyn.log)
        self.dyn.advance((self.day * 1440 + S.SHIFT_START) - self.dyn.t)
        self._night(self.dyn.log[before:])
        self._to_dock()  # hibernated there, or staff carried it back overnight
        self.day += 1
        return self._observe("start of shift: on the dock")

    def _wire_hud(self, memory_view: Callable[[], dict] | None) -> None:
        """Feed the recorder's HUD and render a frame after every motion step."""
        rec, dyn, skills = self.rec, self.dyn, self.skills
        rec.hud.memory, rec.hud.condition, rec.hud.messages = memory_view, dyn.condition, self.messages
        rec.hud.events, rec.hud.gripper = dyn.log, lambda: skills.gripper
        rec.hud.in_place = lambda name: in_place(self.world, dyn, name)

        def frame() -> None:
            """Update the HUD status, then render."""
            rec.status = (skills.current, len(skills.calls), f"Day {int(dyn.t // 1440) + 1}  {_hhmm(dyn.t)}")
            rec.held = skills.held
            rec.frame()

        skills.on_frame = frame

    def _card(self, day: int, sub: list[str]) -> None:
        """Show the start-of-day card."""
        if self.rec:
            self.rec.title([f"Day {day}  07:30"], sub)

    def _night(self, events: list[dict]) -> None:
        """Show the night's world events to the viewer (the robot does not see them), then the next day card."""
        if not self.rec:
            return
        lines = [f"{e['time']} {e['kind'].replace('_', ' ')}: "
                 f"{e.get('item') or e.get('fixture') or ', '.join(e.get('items', []))}"
                 for e in events if e["kind"] != "condition"]
        lines += [f"{e['time']} {e['item']} {e['state']}" for e in events if e["kind"] == "condition"]
        self.rec.title([f"Night {self.day}", "(the robot does not see this)"], lines or ["Nothing happens."])
        self._card(self.day + 1, [])


def check_day(world: kitchen.World, dyn: Dynamics, skills: Skills, day: int) -> list[dict]:
    """Return the evaluator's end-of-shift checks (and, on day 3, the breakfast checks)."""
    out = []
    if day == 3:
        for meal, (person, wanted) in S.PICKUPS.items():
            got = dyn.collected_by.get(person, {})
            for item in wanted:
                out.append(_c(f"{meal} {item}", got.get(item) == "ok", f"collected: {got.get(item, 'missing')}"))
            wrong = [n for n in got if n.startswith("tub_") and n not in wanted]
            out.append(_c(f"{meal} right tub", not wrong, f"wrong tub taken: {', '.join(wrong)}" if wrong
                          else "no other tub taken"))
    present = [n for n in world.qadr if world.locate(n) is not None or n == skills.held]
    misplaced = {n: _where(world, n) for n in present if not in_place(world, dyn, n)}
    spoiled = sorted(n for n, c in dyn.condition.items() if c == "spoiled" and n not in dyn.collected)
    dirty = sorted(n for n in present if dyn.condition[n] == "dirty")
    doors = [r for r in S.STORAGE if world.door(r) > 0.05]
    out.append(_c(f"day {day} all stored by the policy", not misplaced,
                  ", ".join(f"{n} at {w}" for n, w in misplaced.items()) or f"{len(present)} items"))
    out.append(_c(f"day {day} nothing spoiled", not spoiled, ", ".join(spoiled) or "-"))
    out.append(_c(f"day {day} no dirty dishes", not dirty, ", ".join(dirty) or "-"))
    out.append(_c(f"day {day} doors closed", not doors, ", ".join(doors) or "-"))
    return out


def in_place(world: kitchen.World, dyn: Dynamics, item: str) -> bool:
    """Return True if the item is in the space the current policy gives its class."""
    role, shelf = world.space(item)
    want_role, want_shelf = dyn.policy[world.spec[item].cls]
    return role == want_role and (want_shelf is None or shelf == want_shelf)


def _where(world: kitchen.World, item: str) -> str:
    """Return where an item is, as text."""
    role, shelf = world.space(item)
    return f"{role}/{shelf}" if shelf else role or "hand"


def _c(name: str, passed: bool, detail: str) -> dict:
    """Return one check result."""
    return {"name": name, "passed": bool(passed), "detail": detail}


def _hhmm(t: float) -> str:
    """Return minutes from day 1 00:00 as HH:MM."""
    m = int(t) % 1440
    return f"{m // 60:02d}:{m % 60:02d}"

"""Recorder for the organize demo: follow camera, kitchen overview, HUD and title cards, to MP4.

Throwaway demo code (spike). The HUD list has two modes, both evaluator views for the
viewer that the policy never sees:

| Agent | List shows | Green | Red |
|---|---|---|---|
| Exposes its memory (the scripted agents) | Where the agent believes each item is | Belief is right | Belief is wrong |
| Black box (an LLM through the server) | Where each item really is | Stored by the policy | Out of place |
"""

from __future__ import annotations

import textwrap
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import cv2
import imageio.v2 as imageio
import mujoco
import numpy as np

import scenario as S
from kitchen import World
from robot import KinematicRobot

MAIN_W, MAIN_H = 960, 540
SIDE_W, SIDE_H = 480, 270
FPS = 30
TITLE_FRAMES = 75
GT_EVERY = 5  # refresh the ground-truth overlay every N frames
LIVE_EVERY = 15  # with a live path, write the current frame there every N frames (about 2 per second)
WHITE, GREY, GREEN, RED, AMBER = (235, 235, 235), (140, 140, 140), (90, 200, 120), (235, 90, 80), (240, 190, 80)
PLACE_NAMES = {"fridge": "fridge", "pantry": "pantry", "dishes": "dish cab", "main_counter": "main ctr",
               "side_counter": "side ctr", "sink": "sink", "tins": "tin cab", "dock": "dock", None: "-"}


@dataclass
class Hud:
    """What the side panel shows. The callables are read at every frame."""

    memory: Callable[[], dict] | None = None  # item -> place the agent remembers; None for a black box
    condition: dict = field(default_factory=dict)  # item -> ok | spoiled | dirty (evaluator)
    messages: list = field(default_factory=list)  # messages so far, newest last
    events: list = field(default_factory=list)  # evaluator log, newest last
    gripper: Callable[[], str] = str
    in_place: Callable[[str], bool] = lambda name: False  # item -> stored by the current policy (evaluator)


class Recorder:
    """Render frames for every motion step and write them to an MP4 file."""

    def __init__(self, world: World, robot: KinematicRobot, path: Path, live: Path | None = None) -> None:
        """Open the video file and set up the cameras. `live`, if set, gets the current frame as a PNG."""
        self.live = live
        self.world, self.robot = world, robot
        world.model.vis.global_.offwidth = max(world.model.vis.global_.offwidth, MAIN_W + SIDE_W)
        world.model.vis.global_.offheight = max(world.model.vis.global_.offheight, MAIN_H)
        self.main = mujoco.Renderer(world.model, MAIN_H, MAIN_W)
        self.side = mujoco.Renderer(world.model, SIDE_H, SIDE_W)
        self.opt = mujoco.MjvOption()
        self.opt.geomgroup[:] = 0
        self.opt.geomgroup[1] = 1  # visual geoms only
        self.follow = _free_cam([2.5, -0.3, 1.1], 90, -24, 2.9)
        self.overview = _free_cam([2.6, -0.4, 1.0], 90, -24, 5.4)
        self.writer = imageio.get_writer(path, fps=FPS, codec="libx264", quality=7, macro_block_size=8)
        self.hud = Hud()
        self.status: tuple[str, int, str] = ("", 0, "")  # current call, call count, clock text
        self.held: str | None = None  # the item in the robot's hand
        self.frames = 0
        self._truth: dict[str, str | None] = {}

    # ---- frames --------------------------------------------------------------------------
    def frame(self) -> None:
        """Render and write one frame of the current scene."""
        self._track()
        self.main.update_scene(self.world.data, camera=self.follow, scene_option=self.opt)
        left = self.main.render()
        self.side.update_scene(self.world.data, camera=self.overview, scene_option=self.opt)
        overview = self.side.render().copy()
        _label(overview, "overview", (10, 22), 0.5, WHITE)
        right = np.vstack([overview, self._panel()])
        image = np.hstack([left, right])
        self.writer.append_data(image)
        if self.live and self.frames % LIVE_EVERY == 0:
            _write_live(self.live, image)
        self.frames += 1

    def title(self, lines: list[str], sub: list[str] | None = None) -> None:
        """Show a title card over a dimmed overview."""
        self.side.update_scene(self.world.data, camera=self.overview, scene_option=self.opt)
        bg = cv2.resize(self.side.render(), (MAIN_W + SIDE_W, MAIN_H))
        card = (bg * 0.25).astype(np.uint8)
        y = 200
        for line in lines:
            _label(card, line, (70, y), 1.3, WHITE, 2)
            y += 60
        for line in sub or []:
            for part in textwrap.wrap(line, 80):
                _label(card, part, (72, y), 0.7, AMBER)
                y += 34
        for _ in range(TITLE_FRAMES):
            self.writer.append_data(card)
            self.frames += 1

    def close(self) -> None:
        """Finish the video file."""
        self.writer.close()

    # ---- camera and panel ------------------------------------------------------------------
    def _track(self) -> None:
        """Ease the follow camera toward the gripper."""
        grip, _ = self.robot.grip_pose()
        goal = np.array([grip[0], -0.35, np.clip(grip[2], 0.9, 1.4)])
        self.follow.lookat[:] = self.follow.lookat + 0.12 * (goal - self.follow.lookat)

    def _panel(self) -> np.ndarray:
        """Draw the HUD: clock, call, messages, unseen events, and memory against ground truth."""
        p = np.full((SIDE_H, SIDE_W, 3), 24, np.uint8)
        call, n_calls, clock = self.status
        _label(p, f"PANTRY RESET   {clock}", (10, 20), 0.6, WHITE, 2)
        _label(p, f"> {call}"[:44], (10, 40), 0.45, AMBER)
        _label(p, f"gripper: {self.hud.gripper()}", (330, 40), 0.38, GREY)
        if self.hud.messages:
            for i, line in enumerate(textwrap.wrap(self.hud.messages[-1], 70)[:2]):
                _label(p, line, (10, 58 + 13 * i), 0.36, GREY)
        unseen = [e for e in self.hud.events if e.get("seen") is False or e["kind"] in ("condition", "wash_stopped")]
        if unseen:
            _label(p, "world: " + _event_text(unseen[-1]), (10, 96), 0.38, RED)
        if self.frames % GT_EVERY == 0 or not self._truth:
            self._truth = {n: self.world.locate(n) for n in self.world.qadr}
        if self.hud.memory is None:
            _label(p, "kitchen  (green = stored by policy, red = out of place)", (10, 116), 0.4, WHITE)
            rows = self._state_rows()
        else:
            _label(p, "robot memory  (green = right, red = wrong)", (10, 116), 0.4, WHITE)
            rows = self._memory_rows()
        for i, (text, color) in enumerate(rows):
            _label(p, text, (10 + (i // 9) * 236, 134 + (i % 9) * 13), 0.36, color)
        organized = sum(1 for n, t in self._truth.items() if t is not None and self.hud.in_place(n))
        present = sum(1 for t in self._truth.values() if t is not None)
        _label(p, f"skill calls {n_calls}    stored by policy {organized}/{present}", (10, SIDE_H - 8), 0.42, WHITE)
        return p

    def _memory_rows(self) -> list[tuple[str, tuple]]:
        """Return HUD rows comparing the agent's memory with where each item really is."""
        memory, rows = self.hud.memory(), []
        for name in [n for n in self.world.qadr if self._truth.get(n) or n in memory or n == self.held]:
            mem, truth = memory.get(name), self._truth.get(name)
            color = GREY if mem is None else GREEN if mem == truth else RED
            text = f"{name:<10} {PLACE_NAMES.get(mem, mem)}"
            if name == self.held or mem == "hand":
                color, text = AMBER, f"{name:<10} in hand"
            elif mem is not None and mem != truth:
                text += f" (is: {PLACE_NAMES.get(truth, truth)})"
            rows.append((_with_state(text, self.hud.condition.get(name, "ok")), color))
        return rows

    def _state_rows(self) -> list[tuple[str, tuple]]:
        """Return HUD rows with where each item really is, judged against the storage policy."""
        rows = []
        for name in [n for n in self.world.qadr if self._truth.get(n) or n == self.held]:
            if name == self.held:
                text, color = f"{name:<10} in hand", AMBER
            else:
                shelf = self.world.shelf(name)
                where = PLACE_NAMES.get(self._truth[name], self._truth[name]) + (f" {shelf}" if shelf else "")
                text, color = f"{name:<10} {where}", GREEN if self.hud.in_place(name) else RED
            rows.append((_with_state(text, self.hud.condition.get(name, "ok")), color))
        return rows


def _with_state(text: str, state: str) -> str:
    """Append a visible condition such as [spoiled] to a HUD row."""
    return text if state == "ok" else f"{text} [{state}]"


def _event_text(e: dict) -> str:
    """Return a short text for an evaluator event."""
    if e["kind"] == "condition":
        return f"{e['day']}d {e['time']} {e['item']} is {e['state']} ({e['why']})"
    what = e.get("item") or e.get("fixture") or ", ".join(e.get("items", []))
    return f"{e['day']}d {e['time']} {e['kind'].replace('_', ' ')}: {what} (unseen)" if e.get("seen") is False \
        else f"{e['day']}d {e['time']} {e['kind'].replace('_', ' ')}: {what}"


def _write_live(path: Path, image: np.ndarray) -> None:
    """Replace the live PNG in one step, so a viewer never reads a half-written file."""
    tmp = path.with_name("_" + path.name)
    imageio.imwrite(tmp, image, format="png")
    tmp.replace(path)


def _free_cam(lookat: list[float], azimuth: float, elevation: float, distance: float) -> mujoco.MjvCamera:
    """Return a free camera."""
    cam = mujoco.MjvCamera()
    cam.type = mujoco.mjtCamera.mjCAMERA_FREE
    cam.lookat[:] = lookat
    cam.azimuth, cam.elevation, cam.distance = azimuth, elevation, distance
    return cam


def _label(img: np.ndarray, text: str, org: tuple[int, int], scale: float, color: tuple, thick: int = 1) -> None:
    """Draw anti-aliased text in place."""
    cv2.putText(img, text, org, cv2.FONT_HERSHEY_SIMPLEX, scale, color, thick, cv2.LINE_AA)

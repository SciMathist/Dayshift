"""Build the pinned RoboCasa kitchen for the Pantry Reset demo and give ground-truth queries.

Throwaway demo code (spike). Object poses come from RoboCasa's own placement sampler: at
build time for the move-in clutter and the event spots (delivery drop, stray spot, sink),
and at run time for every placement the robot makes (`free_spots`), clear of the objects
already there. No physics steps run after the build, so objects stay where they are put.
"""

from __future__ import annotations

import copy
import os
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field

import mujoco
import numpy as np
import robocasa  # noqa: F401  registers kitchen envs with robosuite
import robosuite
from robocasa.environments.kitchen.kitchen import Kitchen
from robocasa.utils import env_utils as EU
from robocasa.utils import object_utils as OU
from robosuite.controllers import load_composite_controller_config

import scenario as S

PARK = np.array([40.0, 40.0, 2.0])
SAMPLER_TRIES = 30
ASSETS = os.path.join(os.path.dirname(robocasa.__file__), "models", "assets", "objects")
TINTS = {"spoiled": (0.42, 0.45, 0.20, 1.0), "dirty": (0.45, 0.32, 0.17, 1.0)}


class DszPantryReset(Kitchen):
    """Kitchen with the scenario's fixtures and the move-in items on the counters."""

    def _setup_kitchen_references(self) -> None:
        """Bind the scenario's fixture roles."""
        super()._setup_kitchen_references()
        self.roles = {role: self.get_fixture(name) for role, name in S.FIXTURES.items()}
        self.init_robot_base_ref = self.roles["main_counter"]

    def _load_model(self, *args, **kwargs) -> None:
        """Build the kitchen, then add the charging dock: a flat pad on the floor, seen but not touched."""
        super()._load_model(*args, **kwargs)
        if self.model.worldbody.find("./body[@name='dsz_dock']") is not None:
            return  # RoboCasa retried the build through this method and the pad is already there
        x, y = S.DOCK_POSE
        pad = ET.Element("body", name="dsz_dock", pos=f"{x} {y} 0.004")
        ET.SubElement(pad, "geom", name="dsz_dock_pad", type="box", size="0.32 0.32 0.004",
                      rgba="0.15 0.45 0.85 1", contype="0", conaffinity="0", group="1")
        ET.SubElement(pad, "geom", name="dsz_dock_mark", type="box", size="0.06 0.24 0.005",
                      pos="0 0 0.001", rgba="0.95 0.95 0.95 1", contype="0", conaffinity="0", group="1")
        self.model.worldbody.append(pad)

    def _get_obj_cfgs(self) -> list[dict]:
        """Put the move-in items on the counters. Build the delivery items in storage; `build` parks them."""
        cfgs = []
        for i, item in enumerate(S.MOVE_IN):
            if item.label == "tub":
                placement = dict(fixture=self.roles["main_counter"], size=(1.0, 0.5), pos=(0, -1.0), rotation=0.0,
                                 sample_region_kwargs=dict(ref=self.roles["sink"], loc="right"))
                cfgs.append(_obj_cfg(item, placement))
                continue
            counter = "side_counter" if i % 3 == 0 else "main_counter"
            cfgs.append(_obj_cfg(item, _on(self, counter)))
        cfgs += [_obj_cfg(item, _inside(self, *S.POLICY[item.cls])) for item in S.DELIVERY]
        return cfgs


def _obj_cfg(item: S.ItemSpec, placement: dict) -> dict:
    """Return a RoboCasa object config for one scenario item."""
    groups = os.path.join(ASSETS, item.category) if item.category.endswith(".xml") else item.category
    cfg = dict(name=item.name, obj_groups=groups, graspable=True, placement=placement)
    if S.POLICY[item.cls][0] == "fridge" and not item.category.endswith(".xml"):
        cfg["fridgable"] = True
    return cfg


@dataclass
class World:
    """The built kitchen: env, raw MuJoCo handles, items, fixtures and event spots."""

    env: DszPantryReset
    model: mujoco.MjModel
    data: mujoco.MjData
    qadr: dict[str, int]  # item name -> free-joint qpos address
    spec: dict[str, S.ItemSpec]
    named: dict[str, dict[str, np.ndarray]] = field(default_factory=dict)  # event spots: set -> item -> pos
    shelf_split: list[float] = field(default_factory=list)  # fridge: z boundaries between shelves, bottom up
    _geoms: dict[str, list[tuple[int, int, np.ndarray]]] = field(default_factory=dict)

    # ---- item poses ----------------------------------------------------------------------
    def pos(self, item: str) -> np.ndarray:
        """Return the item's position."""
        a = self.qadr[item]
        return self.data.qpos[a:a + 3].copy()

    def put(self, item: str, pos: np.ndarray) -> None:
        """Set the item's position directly (scene edits by the world or the backend)."""
        a = self.qadr[item]
        self.data.qpos[a:a + 3] = pos
        mujoco.mj_forward(self.model, self.data)

    def park(self, item: str) -> None:
        """Move an item out of the scene."""
        self.put(item, PARK + np.array([list(self.qadr).index(item), 0.0, 0.0]))

    def tint(self, item: str, state: str) -> None:
        """Show a visible condition ("spoiled", "dirty"), or "ok" to restore the original look."""
        for g, matid, rgba in self._geoms[item]:
            if state == "ok":
                self.model.geom_matid[g], self.model.geom_rgba[g] = matid, rgba
            else:
                self.model.geom_matid[g], self.model.geom_rgba[g] = -1, TINTS[state]

    # ---- fixtures ------------------------------------------------------------------------
    def fixture(self, role: str):
        """Return the RoboCasa fixture for a role."""
        return self.env.roles[role]

    def door(self, role: str) -> float:
        """Return how open a storage door is, from 0 (closed) to 1 (open)."""
        fx = self.fixture(role)
        return float(min(fx.get_joint_state(self.env, _door_joints(role, fx)).values()))

    def set_door(self, role: str, opening: float) -> None:
        """Set a storage door to an opening between 0 (closed) and 1 (open)."""
        fx = self.fixture(role)
        fx.set_joint_state(min=opening, max=opening, env=self.env, joint_names=_door_joints(role, fx))
        mujoco.mj_forward(self.model, self.data)

    def front_y(self, role: str) -> float:
        """Return the y coordinate of the fixture's front face (layout 1 faces -y)."""
        if role == "sink":
            return self.front_y("main_counter")
        fx = self.fixture(role)
        return float(fx.pos[1] - fx.size[1] / 2)

    # ---- placement -------------------------------------------------------------------------
    def free_spots(self, item: str, role: str, shelf: str | None, tries: int = 6) -> list[np.ndarray]:
        """Return up to `tries` sampled positions for `item` in `role` (on `shelf`), clear of other objects."""
        here = {n: (self.pos(n), self.data.qpos[self.qadr[n] + 3:self.qadr[n] + 7].copy(), self.env.objects[n])
                for n in self.qadr if n != item and self.locate(n) is not None}
        placement = _on_free(self.env, role) if role in S.COUNTERS else _in_sink(self.env) if role == "sink" \
            else _inside(self.env, role, shelf)
        out = []
        for _ in range(tries):
            try:
                cfg = [dict(type="object", name=item, placement=copy.deepcopy(placement))]
                sampler = EU._get_placement_initializer(self.env, cfg)
                out.append(np.array(sampler.sample(placed_objects={**self.env.fxtr_placements, **here})[item][0]))
            except Exception:  # noqa: BLE001  RoboCasa raises PlacementError or SamplingError when full
                continue
        return out

    def shelf(self, item: str) -> str | None:
        """Return the named shelf an item is on, or None for fixtures without named shelves."""
        role = self.locate(item)
        if role not in S.SHELVES:
            return None
        level = sum(self.pos(item)[2] > z for z in self.shelf_split)
        return S.SHELVES[role][level]

    def space(self, item: str) -> tuple[str | None, str | None]:
        """Return (role, shelf) of the item: the unit the storage policy speaks about."""
        return self.locate(item), self.shelf(item)

    # ---- ground truth (evaluator side) -----------------------------------------------------
    def locate(self, item: str) -> str | None:
        """Return the role where the item is, or None if it is parked, held or elsewhere."""
        p = self.pos(item)
        if np.linalg.norm(p - PARK) < 30:
            return None
        for role in S.STORAGE:
            if OU.obj_inside_of(self.env, item, S.FIXTURES[role], partial_check=True):
                return role
        counter = self.fixture("main_counter")
        if OU.point_in_fixture(p, self.fixture("sink"), only_2d=True) and p[2] < counter.pos[2] + counter.size[2] / 2 - 0.02:
            return "sink"
        for role in S.COUNTERS:
            fx = self.fixture(role)
            top = fx.pos[2] + fx.size[2] / 2
            if OU.point_in_fixture(p, fx, only_2d=True) and top - 0.02 <= p[2] <= top + 0.35:
                return role
        return None


def _door_joints(role: str, fx) -> list[str]:
    """Return the door joints of a storage fixture (the fridge compartment only, not the freezer)."""
    return fx._fridge_door_joint_names if role == "fridge" else fx.door_joint_names


def build(seed: int = S.SEED, robot: str = "PandaOmron") -> World:
    """Build the kitchen with a robosuite robot, sample every slot and return the world at the start of day 1."""
    env = robosuite.make(
        env_name="DszPantryReset", robots=robot,
        controller_configs=load_composite_controller_config(controller=None, robot=robot),
        has_renderer=False, has_offscreen_renderer=True, use_camera_obs=False, ignore_done=True,
        seed=seed, layout_ids=[S.LAYOUT_ID], style_ids=[S.STYLE_ID], obj_registries=("objaverse", "lightwheel"),
    )
    env.reset()
    model, data = env.sim.model._model, env.sim.data._data
    qadr = {name: int(model.jnt_qposadr[mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_JOINT, obj.joints[0])])
            for name, obj in env.objects.items()}
    world = World(env, model, data, qadr, {i.name: i for i in S.ITEMS})
    world._geoms = {n: _visual_geoms(env, model, n) for n in qadr}
    _match_message(world)
    world.shelf_split = _shelf_split(env)
    world.named["sink"] = _sample(env, [(n, _in_sink(env)) for n in S.DIRTY_DISHES])
    world.named["delivery"] = _sample(env, [(i.name, _on(env, "side_counter")) for i in S.DELIVERY])
    world.named["stray"] = _sample(env, [(S.STRAY_ITEM, _on(env, "main_counter"))])
    for i in S.DELIVERY:
        world.park(i.name)
    for role in S.STORAGE:
        world.set_door(role, 0.0)
    _hide_front_wall(model)
    mujoco.mj_forward(model, data)
    return world


def _match_message(world: World) -> None:
    """Reorder the tubs' positions so the day-1 message is true: owners in message order, left to right (x)."""
    spots = sorted((world.pos(n) for n in S.TUBS_LEFT_TO_RIGHT), key=lambda p: p[0])
    for name, spot in zip(S.TUBS_LEFT_TO_RIGHT, spots):
        world.put(name, spot)


def _inside(env: DszPantryReset, role: str, shelf: str | None = None) -> dict:
    """Return a placement inside a storage fixture, on a named shelf if given."""
    pl = dict(fixture=env.roles[role], size=(0.6, 0.4), pos=(0, -0.5), rotation=0.0)
    if role == "fridge":
        pl["sample_region_kwargs"] = dict(compartment="fridge")
        if shelf is not None:
            pl["sample_region_kwargs"]["rack_index"] = S.SHELVES["fridge"].index(shelf)
    return pl


def _shelf_split(env: DszPantryReset) -> list[float]:
    """Return the z boundaries between the fridge's shelves (midway between shelf heights)."""
    fridge = env.roles["fridge"]
    heights = sorted(fridge.pos[2] + r["offset"][2]
                     for r in fridge.get_reset_regions(env, compartment="fridge").values())
    return [(a + b) / 2 for a, b in zip(heights, heights[1:])]


def _on(env: DszPantryReset, role: str) -> dict:
    """Return a placement on a counter."""
    return dict(fixture=env.roles[role], size=(1.0, 0.5), pos=(0, -1.0), rotation=0.0)


def _on_free(env: DszPantryReset, role: str) -> dict:
    """Return a run-time placement on a counter: a central band of its depth, clear of fixtures and objects.

    RoboCasa's strict boundary check uses an object's bounding radius, which rejects every
    spot for a large bowl next to the counter's accessories. The centre band keeps the
    object's centre well inside the counter without that check.
    """
    return dict(fixture=env.roles[role], size=(1.0, 0.4), pos=(0, 0), rotation=0.0,
                ensure_object_boundary_in_range=False)


def _in_sink(env: DszPantryReset) -> dict:
    """Return a placement in the sink basin."""
    return dict(fixture=env.roles["sink"], size=(0.4, 0.4), pos=(0, 0), rotation=0.0)


def _sample(env: DszPantryReset, placements: list[tuple[str, dict]]) -> dict[str, np.ndarray]:
    """Sample non-overlapping positions for existing objects with RoboCasa's sampler.

    Raises:
        RuntimeError: if no valid placement is found in SAMPLER_TRIES attempts.
    """
    cfgs = [dict(type="object", name=n, placement=pl) for n, pl in placements]
    for _ in range(SAMPLER_TRIES):
        try:
            sampler = EU._get_placement_initializer(env, copy.deepcopy(cfgs))
            out = {n: np.array(p) for n, (p, _q, _o) in sampler.sample(placed_objects=env.fxtr_placements).items()}
        except Exception:  # noqa: BLE001  RoboCasa raises PlacementError or ValueError
            continue
        return out
    raise RuntimeError(f"could not place {[n for n, _ in placements]}")


def _visual_geoms(env: DszPantryReset, model: mujoco.MjModel, name: str) -> list[tuple[int, int, np.ndarray]]:
    """Return (geom, material, rgba) for the visual geoms of an object, to tint and restore."""
    root = env.sim.model.body_name2id(env.objects[name].root_body)
    out = []
    for g in range(model.ngeom):
        b = model.geom_bodyid[g]
        while b not in (0, root):
            b = model.body_parentid[b]
        if b == root and model.geom_group[g] == 1:
            out.append((g, int(model.geom_matid[g]), model.geom_rgba[g].copy()))
    return out


def _hide_front_wall(model: mujoco.MjModel) -> None:
    """Make the wall between the camera and the kitchen invisible."""
    for g in range(model.ngeom):
        body = mujoco.mj_id2name(model, mujoco.mjtObj.mjOBJ_BODY, model.geom_bodyid[g]) or ""
        if "wall_front" in body:
            model.geom_rgba[g, 3] = 0.0

"""Kinematic robots for the organize demo: drive the base, solve arm IK, carry objects.

Throwaway demo code (spike). Motion is kinematic, not physics: joint positions are set
directly, and a carried object follows the hand. This shows the task, not grasp physics.

One `KinematicRobot` drives any robot that an `Embodiment` profile describes:

| Profile | robosuite robot | Base | Reach joints | Hand |
|---|---|---|---|---|
| `panda` | PandaOmron | wheeled base | torso lift + 7-joint arm | parallel gripper |
| `gr1` | GR1FloatingBody | floating body (glides; the legs have no joints) | 3-joint waist + 7-joint right arm | 11-joint hand |
"""

from __future__ import annotations

from dataclasses import dataclass, field

import mujoco
import numpy as np

BASE_JOINTS = ("mobilebase0_joint_mobile_forward", "mobilebase0_joint_mobile_side", "mobilebase0_joint_mobile_yaw")
AXES = {"x": 0, "y": 1, "z": 2}


@dataclass(frozen=True)
class Embodiment:
    """What the kinematic robot needs to know about one robosuite robot."""

    name: str
    robosuite_name: str
    base_body: str
    reach: tuple[str, ...]  # joints IK may move: torso or waist first, then the arm
    grip_site: str
    approach: tuple[str, int]  # grip-site axis (and sign) that points out of the hand
    side: tuple[str, int]  # grip-site axis (and sign) that points sideways, horizontally
    hand_open: dict = field(default_factory=dict)
    hand_closed: dict = field(default_factory=dict)
    rest: dict = field(default_factory=dict)  # carry pose of reach joints; others keep their reset value
    idle: dict = field(default_factory=dict)  # joints outside `reach` (an idle arm), set once at the start
    lateral: float = 0.0  # base x offset from the target: the reaching hand is off the body's centre
    clearance: float = 0.38  # the base centre stays this far in front of a fixture face
    hands: int = 1  # with one hand, doors and buttons need an empty hand


def _gr1_hand(closed: bool) -> dict:
    """Return the GR1 right-hand joint values for an open or closed hand."""
    p = "gripper0_right_R_"
    if not closed:
        return {f"{p}{j}": 0.0 for j in ("thumb_proximal_yaw_joint", "thumb_proximal_pitch_joint", "thumb_distal_joint",
                                          "index_proximal_joint", "index_intermediate_joint", "middle_proximal_joint",
                                          "middle_intermediate_joint", "ring_proximal_joint", "ring_intermediate_joint",
                                          "pinky_proximal_joint", "pinky_intermediate_joint")}
    out = {f"{p}thumb_proximal_yaw_joint": 1.3, f"{p}thumb_proximal_pitch_joint": 0.45, f"{p}thumb_distal_joint": 0.6}
    for finger in ("index", "middle", "ring", "pinky"):
        out[f"{p}{finger}_proximal_joint"], out[f"{p}{finger}_intermediate_joint"] = 1.1, 1.2
    return out


def _gr1_arm(side: str, pitch: float, roll: float, elbow: float) -> dict:
    """Return GR1 arm joint values for one side ("r" or "l"), wrist straight."""
    p = f"robot0_{side}_"
    return {f"{p}shoulder_pitch": pitch, f"{p}shoulder_roll": roll, f"{p}shoulder_yaw": 0.0, f"{p}elbow_pitch": elbow,
            f"{p}wrist_yaw": 0.0, f"{p}wrist_roll": 0.0, f"{p}wrist_pitch": 0.0}


EMBODIMENTS = {
    "panda": Embodiment(
        "panda", "PandaOmron", "mobilebase0_base",
        reach=("mobilebase0_joint_torso_height", *(f"robot0_joint{i}" for i in range(1, 8))),
        grip_site="gripper0_right_grip_site", approach=("z", 1), side=("x", 1),
        hand_open={"gripper0_right_finger_joint1": 0.04, "gripper0_right_finger_joint2": -0.04},
        hand_closed={"gripper0_right_finger_joint1": 0.0, "gripper0_right_finger_joint2": 0.0},
        rest={"mobilebase0_joint_torso_height": 0.0}),
    "gr1": Embodiment(
        "gr1", "GR1FloatingBody", "mobilebase0_support",
        reach=("robot0_torso_waist_pitch", "robot0_torso_waist_yaw", "robot0_torso_waist_roll", "robot0_r_shoulder_pitch",
               "robot0_r_shoulder_roll", "robot0_r_shoulder_yaw", "robot0_r_elbow_pitch", "robot0_r_wrist_yaw",
               "robot0_r_wrist_roll", "robot0_r_wrist_pitch"),
        grip_site="gripper0_right_grip_site", approach=("y", -1), side=("z", 1),
        hand_open=_gr1_hand(False), hand_closed=_gr1_hand(True),
        rest={"robot0_torso_waist_pitch": 0.0, "robot0_torso_waist_yaw": 0.0, "robot0_torso_waist_roll": 0.0,
              **_gr1_arm("r", pitch=0.0, roll=-0.15, elbow=-1.3)},  # forearm forward, hand at the waist
        idle=_gr1_arm("l", pitch=0.0, roll=0.15, elbow=-0.3),  # left arm hangs relaxed
        lateral=-0.2, clearance=0.25, hands=2),
}


@dataclass
class BasePose:
    """A planar base pose in world coordinates."""

    x: float
    y: float
    yaw: float


class KinematicRobot:
    """Set the robot's joints directly. Motion methods return joint targets for the skills to animate."""

    def __init__(self, model: mujoco.MjModel, data: mujoco.MjData, emb: Embodiment) -> None:
        """Bind to a compiled model and its data, and calibrate the base joints."""
        self.m, self.d, self.emb = model, data, emb
        jid = {j: mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_JOINT, j)
               for j in (*BASE_JOINTS, *emb.reach, *emb.hand_open, *emb.idle)}
        self._qadr = {j: int(model.jnt_qposadr[i]) for j, i in jid.items()}
        self._dadr = {j: int(model.jnt_dofadr[jid[j]]) for j in emb.reach}
        self._limits = {j: model.jnt_range[jid[j]].copy() for j in emb.reach}
        self._site = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_SITE, emb.grip_site)
        self._base = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_BODY, emb.base_body)
        self._calibrate()
        self._home = {j: float(data.qpos[self._qadr[j]]) for j in emb.reach}  # carry pose and IK seed
        self._home.update(emb.rest)
        self.carried: tuple[int, np.ndarray, np.ndarray] | None = None  # (qpos addr, rel pos, rel rot)
        self.apply(emb.idle)

    # ---- joint state ---------------------------------------------------------------------
    def joints(self) -> dict[str, float]:
        """Return the current value of every controlled joint."""
        return {j: float(self.d.qpos[a]) for j, a in self._qadr.items()}

    def apply(self, q: dict[str, float]) -> None:
        """Set joints, run forward kinematics, and move any carried object with the hand."""
        for j, v in q.items():
            self.d.qpos[self._qadr[j]] = v
        self.d.qvel[:] = 0.0
        mujoco.mj_kinematics(self.m, self.d)
        if self.carried is not None:
            adr, rel_p, rel_r = self.carried
            pos, rot = self.grip_pose()
            self.d.qpos[adr:adr + 3] = pos + rot @ rel_p
            quat = np.zeros(4)
            mujoco.mju_mat2Quat(quat, (rot @ rel_r).flatten())
            self.d.qpos[adr + 3:adr + 7] = quat
        mujoco.mj_forward(self.m, self.d)

    def grip_pose(self) -> tuple[np.ndarray, np.ndarray]:
        """Return the grip site position and rotation in world coordinates."""
        return self.d.site_xpos[self._site].copy(), self.d.site_xmat[self._site].reshape(3, 3).copy()

    def grasp_frame(self, approach: np.ndarray, up: np.ndarray = np.array([0.0, 0.0, 1.0])) -> np.ndarray:
        """Return the grip-site rotation that points the hand along `approach`, kept level with `up`."""
        a = approach / np.linalg.norm(approach)
        s = np.cross(up, a)
        if np.linalg.norm(s) < 1e-6:
            s = np.cross(np.array([0.0, 1.0, 0.0]), a)
        s /= np.linalg.norm(s)
        cols: dict[int, np.ndarray] = {AXES[self.emb.approach[0]]: self.emb.approach[1] * a,
                                       AXES[self.emb.side[0]]: self.emb.side[1] * s}
        k = ({0, 1, 2} - set(cols)).pop()
        cols[k] = np.cross(cols[(k + 1) % 3], cols[(k + 2) % 3])
        return np.column_stack([cols[0], cols[1], cols[2]])

    # ---- base ----------------------------------------------------------------------------
    def _calibrate(self) -> None:
        """Fit the affine map from base joints (forward, side) to the world base position."""
        saved = self.d.qpos.copy()
        samples = []
        for f, s in ((0.0, 0.0), (1.0, 0.0), (0.0, 1.0)):
            self.d.qpos[self._qadr[BASE_JOINTS[0]]], self.d.qpos[self._qadr[BASE_JOINTS[1]]] = f, s
            self.d.qpos[self._qadr[BASE_JOINTS[2]]] = 0.0
            mujoco.mj_kinematics(self.m, self.d)
            samples.append(self.d.xpos[self._base][:2].copy())
        self._origin = samples[0]
        self._axes = np.column_stack([samples[1] - samples[0], samples[2] - samples[0]])
        xmat = self.d.xmat[self._base].reshape(3, 3)
        self._yaw0 = float(np.arctan2(xmat[1, 0], xmat[0, 0]))
        self.d.qpos[:] = saved
        mujoco.mj_forward(self.m, self.d)

    def base_joints(self, pose: BasePose) -> dict[str, float]:
        """Return the base joint values that put the base at `pose`."""
        fwd, side = np.linalg.solve(self._axes, np.array([pose.x, pose.y]) - self._origin)
        return {BASE_JOINTS[0]: float(fwd), BASE_JOINTS[1]: float(side), BASE_JOINTS[2]: pose.yaw - self._yaw0}

    def base_pose(self) -> BasePose:
        """Return the current base pose in world coordinates."""
        xmat = self.d.xmat[self._base].reshape(3, 3)
        x, y = self.d.xpos[self._base][:2]
        return BasePose(float(x), float(y), float(np.arctan2(xmat[1, 0], xmat[0, 0])))

    # ---- arm -----------------------------------------------------------------------------
    def solve_ik(self, target_pos: np.ndarray, target_rot: np.ndarray, iters: int = 200,
                 seed: dict[str, float] | None = None) -> tuple[dict[str, float], float]:
        """Return reach joints that put the grip site at the target pose, and the position error (m).

        Damped least squares on a scratch copy of the data, so the scene does not change.
        """
        d = mujoco.MjData(self.m)
        d.qpos[:] = self.d.qpos
        names = self.emb.reach
        if seed:
            for j in names:
                d.qpos[self._qadr[j]] = seed[j]
        cols = [self._dadr[j] for j in names]
        jacp, jacr = np.zeros((3, self.m.nv)), np.zeros((3, self.m.nv))
        err_p = np.inf
        for _ in range(iters):
            mujoco.mj_kinematics(self.m, d)
            mujoco.mj_comPos(self.m, d)
            pos = d.site_xpos[self._site]
            rot = d.site_xmat[self._site].reshape(3, 3)
            err_p_vec = target_pos - pos
            err_r_vec = 0.5 * sum(np.cross(rot[:, k], target_rot[:, k]) for k in range(3))
            err_p = float(np.linalg.norm(err_p_vec))
            if err_p < 2e-3 and np.linalg.norm(err_r_vec) < 2e-2:
                break
            mujoco.mj_jacSite(self.m, d, jacp, jacr, self._site)
            jac = np.vstack([jacp[:, cols], 0.5 * jacr[:, cols]])
            err = np.concatenate([err_p_vec, 0.5 * err_r_vec])
            dq = jac.T @ np.linalg.solve(jac @ jac.T + 1e-3 * np.eye(6), err)
            for k, j in enumerate(names):
                lo, hi = self._limits[j]
                a = self._qadr[j]
                d.qpos[a] = np.clip(d.qpos[a] + 0.5 * dq[k], lo, hi)
        return {j: float(d.qpos[self._qadr[j]]) for j in names}, err_p

    def tucked(self) -> dict[str, float]:
        """Return the carry pose: the reset arm pose and the resting torso."""
        return dict(self._home)

    def fingers(self, opening: float) -> dict[str, float]:
        """Return hand joint values for an opening between closed (0) and open (1)."""
        o, c = self.emb.hand_open, self.emb.hand_closed
        return {j: c[j] + (o[j] - c[j]) * opening for j in o}

    # ---- carrying ------------------------------------------------------------------------
    def attach(self, qpos_adr: int) -> None:
        """Make the object with free-joint address `qpos_adr` follow the hand."""
        pos, rot = self.grip_pose()
        opos = self.d.qpos[qpos_adr:qpos_adr + 3].copy()
        orot = np.zeros(9)
        mujoco.mju_quat2Mat(orot, self.d.qpos[qpos_adr + 3:qpos_adr + 7])
        self.carried = (qpos_adr, rot.T @ (opos - pos), rot.T @ orot.reshape(3, 3))

    def detach(self) -> None:
        """Release the carried object where it is."""
        self.carried = None

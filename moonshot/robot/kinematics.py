"""A six-axis FANUC arm's kinematics as its controller computes them, from a robot settings file.

WORLD is the controller's: on J1's axis at J2's height, mm and degrees; J3 is the forearm's angle from the horizontal,
as the pendant shows it. Moved from the sanding builder's `arm.py` (itself ported from an LR Mate 200iD solver matched
to ROBOGUIDE) with the arm's lengths and limits read from settings; the arithmetic is unchanged, so a build is byte for
byte the same.
"""
import numpy as np
from scipy.spatial.transform import Rotation

FLANGE = np.array([[0, 0, 1.0], [0, -1, 0], [1, 0, 0]])  # faceplate axes in the J6 frame (FANUC's convention)


def pose(xyzwpr):
    """4x4 from FANUC x, y, z, w, p, r (R = Rz Ry Rx)."""
    T = np.eye(4)
    T[:3, :3] = Rotation.from_euler('xyz', xyzwpr[3:], degrees=True).as_matrix()
    T[:3, 3] = xyzwpr[:3]
    return T


def xyzwpr(T):
    """FANUC x, y, z, w, p, r of a 4x4."""
    return np.r_[T[:3, 3], Rotation.from_matrix(T[:3, :3]).as_euler('xyz', degrees=True)]


def straight(a, b, step_mm, step_deg):
    """Poses (k, 4, 4) strictly between TCP frames a and b on the controller's straight move: the TCP on the line,
    at most step_mm and step_deg apart, turned both ways it may turn the tool: about one axis all the way, and (a
    GUESS fitted to two simulator runs) with its approach, the tool frame's Z, swung in the plane of the two
    approaches while the spin about it runs on its own."""
    turn = Rotation.from_matrix(a[:3, :3].T @ b[:3, :3]).as_rotvec()
    axis = np.cross(a[:3, 2], b[:3, 2])
    swing = np.arctan2(np.linalg.norm(axis), a[:3, 2] @ b[:3, 2])
    axis = axis / np.linalg.norm(axis) if np.linalg.norm(axis) > 1e-9 else np.array([1.0, 0, 0])
    swung = Rotation.from_rotvec(swing * axis).as_matrix() @ a[:3, :3]  # a with its Z on b's
    spin = np.arctan2(np.cross(swung[:, 0], b[:3, 0]) @ b[:3, 2], swung[:, 0] @ b[:3, 0])
    most = max(np.linalg.norm(turn), abs(swing) + abs(spin))
    n = int(np.ceil(max(np.linalg.norm(b[:3, 3] - a[:3, 3]) / step_mm, np.degrees(most) / step_deg, 1)))
    t = np.arange(1, n) / n
    out = np.repeat(np.eye(4)[None], 2 * len(t), 0)
    out[:len(t), :3, :3] = a[:3, :3] @ Rotation.from_rotvec(t[:, None] * turn).as_matrix()
    for i, x in enumerate(t):
        R = Rotation.from_rotvec(x * swing * axis).as_matrix() @ a[:3, :3]
        out[len(t) + i, :3, :3] = Rotation.from_rotvec(x * spin * R[:, 2]).as_matrix() @ R
    out[:, :3, 3] = np.tile(a[:3, 3] + t[:, None] * (b[:3, 3] - a[:3, 3]), (2, 1))
    return out


def config(q, up, back):
    """FANUC's configuration string of joints q (deg) on a branch with the elbow up or not, behind J1 or not."""
    return f'{"N" if q[4] < 0 else "F"} {"U" if up else "D"} {"B" if back else "T"}, 0, 0, {int(np.floor((q[5] + 180) / 360))}'


class Robot:
    """An arm with FANUC's usual geometry (J2 offset A1 from J1, upper arm A2, forearm offset A3 and length D4, wrist
    to faceplate D6) and its limits, from the `[arm]` and `[limits]` tables of a robot settings file."""

    def __init__(self, settings):
        arm, limits = settings['arm'], settings['limits']
        self.name = settings['name']
        self.A1, self.A2, self.A3, self.D4, self.D6 = (float(arm[k]) for k in ('a1_mm', 'a2_mm', 'a3_mm', 'd4_mm', 'd6_mm'))
        self.L3, self.OFF3 = float(np.hypot(self.A3, self.D4)), float(np.arctan2(self.A3, self.D4))  # J3 to the wrist centre
        self.LO = np.array(limits['joint_min_deg'], float)
        self.HI = np.array(limits['joint_max_deg'], float)
        self.J23 = tuple(float(v) for v in limits['j2_plus_j3_deg'])
        self.TOP_SPEED = np.array(limits['top_speed_deg_s'], float)
        self.J3_IK = float(limits.get('ik_j3_max_deg', self.HI[2]))  # the highest J3 `ik` returns
        envelope = settings.get('envelope', {})  # the arm's own housings as spheres, for clearance checks
        self.WRIST = envelope.get('wrist_radius_mm')
        self.FLANGE_BALL = envelope.get('flange_ball_radius_mm')
        self.FOREARM = envelope.get('forearm_radius_mm')
        self.UPPER_ARM = envelope.get('upper_arm_radius_mm')

    def fk(self, q):
        """Faceplate pose (4x4, WORLD) at joints q (deg); joints (..., 6) give poses (..., 4, 4)."""
        A1, A2, A3, D4, D6 = self.A1, self.A2, self.A3, self.D4, self.D6
        q = np.asarray(q, float)
        q1, q2, q3, q4, q5, q6 = np.moveaxis(np.radians(q), -1, 0)

        def turn(a, i, j):  # rotations by angles a about the axis other than i and j
            R = np.zeros(a.shape + (3, 3))
            R[..., 3 - i - j, 3 - i - j] = 1
            R[..., i, i] = R[..., j, j] = np.cos(a)
            R[..., i, j], R[..., j, i] = -np.sin(a), np.sin(a)
            return R
        r = A1 + A2 * np.sin(q2) + D4 * np.cos(q3) - A3 * np.sin(q3)  # wrist centre in the arm's plane
        T = np.zeros(q.shape[:-1] + (4, 4))
        T[..., 3, 3] = 1
        T[..., :3, :3] = turn(q1, 0, 1) @ turn(-q3, 2, 0) @ turn(-q4, 1, 2) @ turn(-q5, 2, 0) @ turn(-q6, 1, 2) @ FLANGE
        T[..., :3, 3] = np.stack([r * np.cos(q1), r * np.sin(q1), A2 * np.cos(q2) + D4 * np.sin(q3) + A3 * np.cos(q3)], -1)
        T[..., :3, 3] += D6 * T[..., :3, 2]
        return T

    def ik_all(self, F):
        """The eight branch solutions of faceplate poses F (..., 4, 4) in WORLD: joints (..., 8, 6) in degrees with
        every joint in (-180, 180] and no limit applied, NaN where a branch does not reach, and whether each branch's
        elbow is up (U). Branch b = 4 * back + 2 * root + wrist: back puts the wrist centre behind J1's axis (B, else
        T), root picks one of J2's two angles, wrist 1 has J5 > 0 (F, else N)."""
        A1, A2, D6, L3, OFF3 = self.A1, self.A2, self.D6, self.L3, self.OFF3
        F = np.asarray(F, float)
        w = F[..., :3, 3] - D6 * F[..., :3, 2]
        joints, up = np.full(F.shape[:-2] + (8, 6), np.nan), np.zeros(F.shape[:-2] + (8,), bool)
        wrap = lambda a: (a + np.pi) % (2 * np.pi) - np.pi  # noqa: E731
        for back in (0, 1):
            q1 = wrap(np.arctan2(w[..., 1], w[..., 0]) + np.pi * back)
            x, y = w[..., 0] * np.cos(q1) + w[..., 1] * np.sin(q1) - A1, w[..., 2]  # wrist centre from J2, in the arm's plane
            d = np.hypot(x, y)
            cos_g = (A2 ** 2 + d ** 2 - L3 ** 2) / (2 * A2 * d)
            for root, sign in enumerate((-1, 1)):
                q2 = wrap(np.arctan2(x, y) + sign * np.arccos(np.clip(cos_g, -1, 1)))
                q3 = wrap(np.arctan2(y - A2 * np.cos(q2), x - A2 * np.sin(q2)) - OFF3)
                c1, s1, c3, s3 = np.cos(q1), np.sin(q1), np.cos(q3), np.sin(q3)
                Rzy = np.stack([np.stack([c1 * c3, -s1, -c1 * s3], -1), np.stack([s1 * c3, c1, -s1 * s3], -1),
                                np.stack([s3, np.zeros_like(s3), c3], -1)], -2)  # Rz(q1) Ry(-q3)
                R = np.swapaxes(Rzy, -1, -2) @ F[..., :3, :3] @ FLANGE.T  # Rx(-q4) Ry(-q5) Rx(-q6)
                b = np.arccos(np.clip(R[..., 0, 0], -1, 1))
                for wrist, s in enumerate((1, -1)):
                    q4 = (np.pi - np.arctan2(R[..., 1, 0] * s, -R[..., 2, 0] * s)) % (2 * np.pi) - np.pi
                    q = np.degrees(np.stack([q1, q2, q3, q4, -s * b, -np.arctan2(R[..., 0, 1] * s, R[..., 0, 2] * s)], -1))
                    q[np.abs(cos_g) > 1] = np.nan
                    joints[..., 4 * back + 2 * root + wrist, :] = q
                    up[..., 4 * back + 2 * root + wrist] = x * np.cos(q2) - y * np.sin(q2) > 0
        return joints, up

    def ik(self, F):
        """Every solution (joints deg, configuration string) for faceplate pose F (4x4, WORLD) inside the joint
        limits and the J2 + J3 rule, with J4 within +/-180 (turn number 0) and J6 in each of its turns. N/F follows
        J5's sign, T/B whether the wrist centre is in front of J1's axis, U/D which side of the J2-to-wrist line the
        elbow is on."""
        LO, HI, J23 = self.LO, self.HI, self.J23
        joints, up = self.ik_all(F)
        sols = []
        for branch in range(8):
            if np.isnan(joints[branch, 0]):
                continue
            for turn3 in (-1, 0, 1):  # J3's range is wider than a turn; the J2 + J3 rule leaves one of them
                for turn6 in (-1, 0, 1):
                    q = joints[branch] + 360.0 * np.array([0, 0, turn3, 0, 0, turn6])
                    if np.all((LO <= q) & (q <= HI)) and J23[0] <= q[1] + q[2] <= J23[1] and q[2] <= self.J3_IK:
                        sols.append((q, config(q, up[branch], branch >= 4)))
        return sols

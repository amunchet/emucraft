"""The cell and what the arm carries, as the builder and the checker measure them.

The cell (from a cell settings file): a sanding machine on a shaft, each sleeve's spindle as cylinders about the shaft
(the sandpaper among them), the motor as a cylinder, and boxes for everything else (hoods, base, stand, floor, dust
hoses), all closed stand-ins so a hit is caught from any side. `gap` gives signed distances to them.

What the arm carries (from the cell's tool and hose files and the part settings file), as point sets in the faceplate
frame split into leaves so a check skips what is far:
  grip   the part model and every scanned point beside it, every 1 mm; `grip2` the same every 2 mm for far checks;
  holder the holder's stand-in and the scanned blade between the panels;
  tool   the tool stack as a column about the tool axis (its largest radius in each 2 mm of height, grown 1 mm);
  hoses  the hose stand-ins on their faces, every 2 mm;
  scan   the scanned part alone, every point as scanned.
Moved from the builder's sander.py and tool.py; the arithmetic is unchanged.
"""
import numpy as np
import trimesh
from scipy.spatial import ConvexHull, cKDTree

LEAF = 128  # points per leaf at most
SPACING = {'grip': 1.0, 'grip2': 2.0, 'holder': 1.0, 'tool': 3.0, 'hoses': 2.0, 'scan': 0.0}  # mm; 0: every point
HOLDER_SAMPLES, HOSE_SAMPLES_PER_MM2 = 60000, 2  # surface samples of the holder's stand-in and of the hoses' faces
COLUMN_BAND, COLUMN_GROW = 2.0, 1.0  # mm: the tool column's height step, and how much it is grown
DEPTH_NEAR, DEPTH_LEAST = 4.0, 5  # depth_at: matched scan points within this many mm, and the fewest that count


def thin(points, spacing):
    """One point per cube of side `spacing`: the one nearest the cube's centre."""
    cube = np.floor(points / spacing)
    order = np.argsort(np.linalg.norm(points / spacing - cube - 0.5, axis=1))
    _, keep = np.unique(cube[order].astype(np.int64), axis=0, return_index=True)
    return points[np.sort(order[keep])]


def leaves(points):
    """Split points into leaves of at most LEAF by halving along the widest axis: (list of index arrays, centres,
    radii)."""
    out, todo = [], [np.arange(len(points))]
    while todo:
        idx = todo.pop()
        if len(idx) <= LEAF:
            out.append(idx)
            continue
        p = points[idx]
        axis = np.argmax(np.ptp(p, axis=0))
        order = idx[np.argsort(p[:, axis])]
        todo += [order[:len(order) // 2], order[len(order) // 2:]]
    centres = np.array([(points[i].min(0) + points[i].max(0)) / 2 for i in out])
    radii = np.array([np.linalg.norm(points[i] - c, axis=1).max() for i, c in zip(out, centres)])
    return out, centres, radii


def gap(points, solids):
    """Signed distance (mm) from WORLD points (n, 3) to each stand-in, negative inside: an array (stand-ins, n)."""
    out = np.empty((len(solids), len(points)))
    for i, solid in enumerate(solids):
        q = (points - solid['frame'][:3, 3]) @ solid['frame'][:3, :3]
        if solid['kind'] == 'cylinder':  # about the frame's X
            q = np.c_[np.abs(q[:, 0]) - solid['half'][0], np.hypot(q[:, 1], q[:, 2]) - solid['half'][1]]
        else:
            q = np.abs(q) - solid['half']
        out[i] = np.linalg.norm(np.maximum(q, 0), axis=1) + np.minimum(q.max(1), 0)
    return out


class Scene:
    """The cell's stand-ins and the carried bodies for one robot, cell and part (settings as `settings.load` gives
    them)."""

    def __init__(self, robot, cell, part):
        self.robot = robot
        shaft = cell['shaft']
        AXIS = np.array(shaft['axis'], float)
        AXIS /= np.linalg.norm(AXIS)  # the shaft, from the first sleeve toward the second
        MIDDLE = {int(s): np.array(m, float) for s, m in shaft['middles_mm'].items()}  # sandpaper middles, on the axis
        SIDE = np.cross([0, 0, 1.0], AXIS)
        SIDE /= np.linalg.norm(SIDE)  # level, from the shaft toward the robot
        UP = np.cross(AXIS, SIDE)
        RADIUS = float(cell['drum']['radius_mm'])  # the sandpaper
        OUTWARD = {int(s): int(v) for s, v in shaft['outward'].items()}  # +1: outward is +AXIS at that sleeve
        SHAFT = np.eye(4)  # shaft frame -> WORLD: X along the shaft, Y toward the robot, Z up, between the sandpapers
        SHAFT[:3, :3], SHAFT[:3, 3] = np.c_[AXIS, SIDE, UP], (MIDDLE[min(MIDDLE)] + MIDDLE[max(MIDDLE)]) / 2
        DRUM = {}  # Moonshot's drum frame at each sleeve -> WORLD: origin on the sandpaper at mid-length on the robot's
        for sleeve, middle in MIDDLE.items():  # side, X along the shaft (-AXIS), Z level into the sleeve, Y down
            DRUM[sleeve] = np.eye(4)
            DRUM[sleeve][:3, :3], DRUM[sleeve][:3, 3] = np.c_[-AXIS, -UP, -SIDE], middle + RADIUS * SIDE
        # on each spindle: (name, from, to, radius), mm outward from the sandpaper's middle along the shaft
        SPINDLE = {int(s): tuple((p[0], float(p[1]), float(p[2]), float(p[3])) for p in parts)
                   for s, parts in cell['spindle'].items()}
        motor = cell['motor']
        BOXES = tuple((b['object'], b['name'], tuple(b['along_mm']), tuple(b['toward_robot_mm']), tuple(b['above_shaft_mm']))
                      for b in cell['boxes'])  # boxes in the shaft frame, mm
        SOLIDS = []  # every stand-in: name, object, kind, frame (-> WORLD) and half sizes
        for sleeve, parts in SPINDLE.items():
            out = OUTWARD[sleeve]
            for name, start, end, radius in parts:
                frame = SHAFT.copy()
                frame[:3, 3] = MIDDLE[sleeve] + out * (start + end) / 2 * AXIS
                SOLIDS.append({'name': f'{name} {sleeve}', 'object': f'sandpaper {sleeve}' if name == 'sandpaper' else f'spindle {sleeve}',
                               'kind': 'cylinder', 'frame': frame, 'half': np.array([(end - start) / 2, radius])})
        frame = SHAFT.copy()
        frame[:3, 3] = SHAFT[:3, 3] + (motor['along_mm'][0] + motor['along_mm'][1]) / 2 * AXIS
        SOLIDS.append({'name': 'motor body', 'object': 'motor', 'kind': 'cylinder', 'frame': frame,
                       'half': np.array([(motor['along_mm'][1] - motor['along_mm'][0]) / 2, motor['radius_mm']])})
        for obj, name, *spans in BOXES:
            frame = SHAFT.copy()
            frame[:3, 3] = (SHAFT @ np.r_[np.mean(spans, axis=1), 1])[:3]
            SOLIDS.append({'name': name, 'object': obj, 'kind': 'box', 'frame': frame, 'half': np.ptp(spans, axis=1) / 2})
        self.AXIS, self.MIDDLE, self.SIDE, self.UP, self.RADIUS, self.OUTWARD = AXIS, MIDDLE, SIDE, UP, RADIUS, OUTWARD
        self.SHAFT, self.DRUM, self.SPINDLE, self.SOLIDS = SHAFT, DRUM, SPINDLE, SOLIDS
        self.part = part
        self.BODIES = self._bodies(cell, part)
        carried = np.vstack([self.BODIES[b]['points'] for b in ('grip2', 'holder', 'tool', 'hoses')])
        self.HULL = carried[ConvexHull(carried).vertices]  # a rigid body's points move furthest at its hull's corners

    def gap(self, points, solids=None):
        """Signed distance (mm) from WORLD points (n, 3) to each stand-in (default: every one): (stand-ins, n)."""
        return gap(points, self.SOLIDS if solids is None else solids)

    @staticmethod
    def _bodies(cell, part):
        """Load and sample every carried body (see the module's docstring)."""
        files, blade = part['files'], part['blade']
        fit = np.load(files['scan_file'])
        scan = fit['scan_points'][fit['scan_state'] != 0].astype(float)  # state 0 is the holder's shank and blade
        model = trimesh.load(files['model_file'])
        model_pts = np.r_[model.vertices, model.triangles_center]
        holder = trimesh.load(files['holder_file'])
        inv = np.linalg.inv(fit['T'])  # faceplate -> the model's own frame
        m = fit['scan_points'] @ inv[:3, :3].T + inv[:3, 3]
        held = fit['scan_points'][(fit['scan_state'] == 2) & (np.abs(m[:, 1]) < blade['half_width_mm']) &
                                  (m[:, 2] < blade['below_mm'])].astype(float)
        holder_pts = np.r_[trimesh.sample.sample_surface(holder, HOLDER_SAMPLES, seed=1)[0], held]
        # the tool stack as a column: the largest radius of the scan in each band of height, grown
        stack = np.vstack([trimesh.load(f).vertices for f in cell['tool']['stack_files']])
        z = np.arange(np.floor(stack[:, 2].min()), stack[:, 2].max() + COLUMN_BAND, COLUMN_BAND)
        band = np.digitize(stack[:, 2], z)
        r = np.array([np.hypot(*stack[band == k, :2].T).max(initial=0) for k in range(1, len(z))]) + COLUMN_GROW
        column = []

        def ring(radius, height):
            a = np.linspace(0, 2 * np.pi, max(int(2 * np.pi * radius / 2), 8), endpoint=False)
            column.append(np.c_[radius * np.cos(a), radius * np.sin(a), np.full(len(a), height)])
        for k, rr in enumerate(r):  # the side, each step's ring face and the two ends, every 2 mm
            ring(rr, (z[k] + z[k + 1]) / 2)
            outer = r[k + 1] if k + 1 < len(r) else 0.0
            for radius in np.arange(min(rr, outer), max(rr, outer), 2.0):
                ring(radius, z[k + 1])
        for radius in np.arange(0, r[0], 2.0):
            ring(radius, z[0])
        # the hose stand-ins on their faces (dense, then one point every 2 mm)
        hoses = trimesh.load(cell['hoses']['mesh_file'])
        on = trimesh.sample.sample_surface(hoses, int(HOSE_SAMPLES_PER_MM2 * hoses.area), seed=1)[0]
        inside = np.zeros(len(on), bool)  # points on one capsule inside another are never the nearest: left out
        for c in cell['hoses']['capsules']:
            a, b = np.array(c['a']), np.array(c['b'])
            t = np.clip((on - a) @ (b - a) / max((b - a) @ (b - a), 1e-9), 0, 1)
            inside |= np.linalg.norm(on - a - t[:, None] * (b - a), axis=1) < c['radius'] - 0.5
        hz = [on[~inside]]
        grip_all = np.r_[model_pts, scan]
        out = {}
        for name, pts in (('grip', grip_all), ('grip2', grip_all), ('holder', holder_pts), ('tool', np.vstack(column)),
                          ('hoses', np.vstack(hz)), ('scan', scan)):
            spacing = SPACING[name]
            pts = thin(pts, spacing) if spacing else pts  # spacing 0: every point, nothing taken off
            idx, centres, radii = leaves(pts)
            out[name] = {'points': pts, 'leaves': idx, 'centres': centres, 'radii': radii, 'spacing': spacing}
        out['tool']['profile'] = np.c_[z[:-1], z[1:], r]
        return out

    def joint_path(self, q0, q1, step):
        """Joints (n, 6) of the joint move q0 -> q1 at poses no more than `step` mm apart for every point the arm
        carries (grip, holder, tool, hoses): each of 64 equal stretches is cut by how far the hull's corners move
        along it."""
        ends = np.linspace(0, 1, 65)
        F = self.robot.fk(q0 + (q1 - q0) * ends[:, None])
        moved = np.linalg.norm(np.diff(self.HULL @ F[:, :3, :3].transpose(0, 2, 1) + F[:, None, :3, 3], axis=0), axis=2).max(1)
        t = np.concatenate([np.linspace(a, b, int(np.ceil(m / step)) + 1)[:-1] for a, b, m in zip(ends[:-1], ends[1:], moved)] + [[1.0]])
        return q0 + (q1 - q0) * t[:, None]

    def least_gap(self, F, body, solids, near, deltas=(0.0,), push=None, decide=False):
        """Least signed distance (mm) of `body` to `solids` at faceplate poses F (n, 4, 4) in WORLD, each shifted by
        every one of `deltas` mm along its push direction push (n, 3): an array (n,).

        A lower bound, true for the whole body and the whole stretch of travel: a leaf's sphere is taken whole over the
        whole travel; where it comes within `near`, its points are measured at every one of `deltas` and half the
        points' spacing and half the largest step between deltas are taken off. So the result is measured on the points
        wherever it is below `near`. With decide, only the verdict matters: the nearest leaves go first and a pose
        found below `near` is not measured further, so there the result is only known to be below `near`."""
        b, F = self.BODIES[body], np.asarray(F, float)
        deltas = np.sort(np.asarray(deltas, float))
        mid, half = (deltas[0] + deltas[-1]) / 2, (deltas[-1] - deltas[0]) / 2
        step = np.diff(deltas).max(initial=0) / 2 + b['spacing'] / 2
        shift = np.zeros((len(F), 3)) if push is None else np.broadcast_to(np.asarray(push, float), (len(F), 3))
        out = np.empty(len(F))
        for a in range(0, len(F), 1000):  # the poses in chunks, to bound the memory
            Fa, sa = F[a:a + 1000], shift[a:a + 1000]
            centres = b['centres'] @ Fa[:, :3, :3].transpose(0, 2, 1) + Fa[:, None, :3, 3] + mid * sa[:, None]
            bound = gap(centres.reshape(-1, 3), solids).reshape(len(solids), len(Fa), -1) - b['radii'] - half
            hit = bound < near
            best = np.where(hit, np.inf, bound).min((0, 2))
            pairs = np.argwhere(hit.any(1))  # each stand-in and leaf some pose brings within `near`: measured
            pairs = pairs[np.argsort(np.where(hit, bound, np.inf).min(1)[tuple(pairs.T)])]
            for s, k in pairs:
                n = np.nonzero(hit[s, :, k] & (best >= near) if decide else hit[s, :, k])[0]
                if len(n) == 0:
                    continue
                pts = b['points'][b['leaves'][k]] @ Fa[n, :3, :3].transpose(0, 2, 1) + Fa[n, None, :3, 3]
                for d in deltas:
                    q = (pts + d * sa[n, None]).reshape(-1, 3)
                    best[n] = np.minimum(best[n], gap(q, [solids[s]])[0].reshape(len(n), -1).min(1) - step)
            out[a:a + 1000] = best
        return out

    def arm(self, q):
        """The wrist and forearm as spheres for joints q (n, 6): centres (n, k, 3) in WORLD and radii (k,): one round
        the wrist centre, one half way from it to the faceplate, and six along the forearm's axis from its start over
        J3 to the wrist sphere."""
        R = self.robot
        q = np.atleast_2d(np.asarray(q, float))
        q1, q2, q3 = np.radians(q[:, :3]).T
        start = np.c_[R.A1 + R.A2 * np.sin(q2) - R.A3 * np.sin(q3), R.A2 * np.cos(q2) + R.A3 * np.cos(q3)]  # (radial, up)
        along = np.c_[np.cos(q3), np.sin(q3)]
        s = np.linspace(0, R.D4 - R.WRIST, 6)
        plane = start[:, None] + s[None, :, None] * along[:, None]
        forearm = np.stack([plane[..., 0] * np.cos(q1)[:, None], plane[..., 0] * np.sin(q1)[:, None], plane[..., 1]], -1)
        F = R.fk(q)
        wrist = F[:, :3, 3] - R.D6 * F[:, :3, 2]
        centres = np.concatenate([wrist[:, None], (wrist + R.D6 / 2 * F[:, :3, 2])[:, None], forearm], 1)
        return centres, np.r_[R.WRIST, R.FLANGE_BALL, np.full(6, R.FOREARM)]

    def depth_at(self, contact):
        """The real part's offset from the model Moonshot planned on (mm, + proud of it) round contact points (n, 3)
        in the model's frame (mm): the median over the scan's matched points within DEPTH_NEAR mm; NaN where fewer
        than DEPTH_LEAST."""
        fit = np.load(self.part['files']['scan_file'])
        T_inv = np.linalg.inv(np.array(self.part['frames']['model_mm_to_faceplate_mm']))
        matched = fit['scan_state'] == 1
        near = cKDTree((fit['scan_points'] @ T_inv[:3, :3].T + T_inv[:3, 3])[matched]).query_ball_point(contact, DEPTH_NEAR)
        return np.array([np.median(fit['scan_diff'][matched][n]) if len(n) >= DEPTH_LEAST else np.nan for n in near])

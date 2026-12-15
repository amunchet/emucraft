"""Build a robot's sanding programs from Moonshot's plan: the plan's path made into FANUC LS programs that the robot can
run, checked against the robot, the cell and the part they are described by in three settings files.

Moonshot plans a part held against a drum on the sandpaper's robot-facing line (its drum frame). The sleeve is a
cylinder, so any stretch of the plan can be sanded on another line round its axis, or end for end, with the same
contact. Each run is written in a user frame on the sleeve's axis (the drum frame moved one radius in, held in a
position register) turned about its X by the run's angle; its push direction, that frame's +Z, turns with it. The
plan is split into runs that each stay inside every margin in one presentation and one configuration, at every sleeve
asked for (one program, one frame value per sleeve):
- reach: front, elbow up; each joint inside its limit by a margin, the J2+J3 rule likewise, |J5| under the tool-fold
  limit, the wrist centre inside the arm's stretch; force control's singular poses kept away (FORC-199: J5 = 0 or
  J3 + J5 = 90; FORC-201: the wrist over J1), over the push travel around the planned contact (FORC-203);
- clearances over the same push travel: part, holder and tool off the sanded spindle's parts by their gaps, with the
  sander where it is and moved along the shaft; the part off the sandpaper beyond Moonshot's drum by the brushing
  margin; part, holder, tool, wrist and forearm off the rest of the cell; the hose stand-ins off all of the sander;
- the depth rate: no stretch a run could hold over which the real part's depth under the model (from the scan)
  changes faster than the contouring loop can follow; a run the checker would still refuse is dropped whole.
Every Moonshot lift ends a run, and so do J4 or J6 crossing +-180 deg, a straight move from one contact move to the
next that breaks any of these checks between its positions (or brings the part model nearer the sleeve than its ends
by more than the digging margin), and a straight move that turns the part more than the turn limit. Of the
presentations that reach a stretch, the band goes first, then the farthest reach, then the nearest to the
robot-facing line, then the one that turns the hoses away from the sander. Runs begin and end only where every scanned
point keeps its gap off the sleeve at the stand-offs and along the set-down and lift-off, and start only within the
approach distance of contact with a first move well off the push direction. A run's last move runs on into a stop a
retreat further off along the push. Between runs: lift-off, a joint move checked every few mm of motion of anything
the arm carries, set-down; higher lift-offs, then over the top, then home, where a straight one does not clear. Every
run joins home from both of its ends, so a way between any two always exists.

Writes the contouring version (main + run programs; force lines run only at the sanding stand-off), the plain version
(no force line), a frame program per sleeve (and one from a taught frame), the gap check, and build.json + build.npz:
every run, what was lost to what, the margins met, the joint sweep, the speeds, the robustness of the frames and the
gap check's numbers.

The cache (cache.py): every expensive stage is cut into pieces, each saved under a key that hashes what it depends
on; a build computes only the pieces whose keys it has not seen, in the batches the build without a cache would.

Moved from the sanding builder's build.py (with its cache): the body below is that script's, with
its numbers read from the settings files; the algorithms, their order and their arithmetic are unchanged.
"""
import csv
import json
import os
import time

import numpy as np
from scipy.spatial import ConvexHull
from scipy.spatial.transform import Rotation

from . import settings as settings_
from .cache import Store, digest
from .kinematics import FLANGE, Robot, pose, straight, xyzwpr
from .ls import ls
from .scene import Scene
from .timing import Stages

BITS = ['reach', 'joint limit', 'J2+J3', 'FORC-199 J5', 'FORC-199 J3+J5', 'FORC-201', 'tool fold', 'wrist/forearm',
        'sander', 'stand', 'dust hoses', 'hoses', 'spindle', 'spindle moved 10 mm', 'brushing', 'depth rate',
        'B without force', 'digging']  # 18: uint32
BIT = {name: 1 << k for k, name in enumerate(BITS)}


def build(plan, robot_file, cell_file, part_file, out, sleeves=None, band=None, b_gap=None, cache=None, max_turn=None,
          plan_lines=None, argv=None):
    """Build the programs for Moonshot plan `plan` (its fanuc/program.csv) into folder `out`. sleeves, band (deg) and
    b_gap (mm) default to the cell's rules; cache: the cache folder, or False for none (default: out/../cache);
    max_turn: a number, or 'off' for no limit on a straight move's turn; plan_lines 'A-B': only those plan lines."""
    T_START = time.time()  # the clock starts before the bodies load
    ARGV = list(argv or [])
    robot, cell, part = (settings_.load(f, k) for f, k in ((robot_file, 'robot'), (cell_file, 'cell'), (part_file, 'part')))
    SETTINGS = [s['_hash'] for s in (robot, cell, part)]  # every cached piece's key holds the settings' content
    R = Robot(robot)
    A1, A2, D6, HI, J23, L3, LO, TOP_SPEED, fk, ik_all = R.A1, R.A2, R.D6, R.HI, R.J23, R.L3, R.LO, R.TOP_SPEED, R.fk, R.ik_all
    scene = Scene(R, cell, part)
    DRUM, RADIUS, SHAFT, SIDE, SOLIDS, SPINDLE, OUTWARD, gap = (scene.DRUM, scene.RADIUS, scene.SHAFT, scene.SIDE, scene.SOLIDS,
                                                                scene.SPINDLE, scene.OUTWARD, scene.gap)
    BODIES, arm, depth_at, joint_path, least_gap = scene.BODIES, scene.arm, scene.depth_at, scene.joint_path, scene.least_gap
    stage = Stages(T_START)
    stage('load: the plan, the bodies and the sander')

    PLAN = os.path.abspath(plan)
    REG, PROGRAM, RULE = cell['registers'], cell['program'], cell['rules']
    RUN_UF, PART_UT, DRUM_PR, FRAME_PR, OFFSET_PR, STANDOFF_R, PUSH_OFF_R = (
        REG[k] for k in ('run_uf', 'part_ut', 'drum_pr', 'frame_pr', 'offset_pr', 'standoff_r', 'push_off_r'))
    SCHEDULE = tuple(REG['schedule'])  # Contouring, Contouring End
    MAIN, RUN_NAME = PROGRAM['main'], PROGRAM['run_prefix']  # run programs: the prefix and two digits
    TAUGHT = cell['frames'].get('taught')  # a frame taught on the robot for one sleeve, written beside the cell's
    TS, TNAME = (TAUGHT['sleeve'], TAUGHT.get('name', 'uf5')) if TAUGHT else (None, None)
    uf5_axis = None
    MOVE_FORM = PROGRAM['move_form']
    SANDING, CEILING = RULE['sanding_mm'], RULE['ceiling_mm']  # stand-off with force control on; the most allowed
    FLOOR = part['rules']['floor_mm']  # the lowest stand-off without force (amendment B)
    HOME = np.array(cell['frames']['home_deg'], float)
    THETAS = tuple(RULE['thetas_deg'])  # turns of the run frame about the sleeve (deg; + puts contact lower)
    TRAVEL = tuple(RULE['travel_mm'])  # push travel (mm, + past the planned contact) checked
    MARGIN, SING, AXIS_MIN, J5_TOOL = RULE['margin_deg'], RULE['singular_deg'], RULE['axis_min_mm'], RULE['j5_tool_deg']
    GAPS = RULE['gaps_mm']  # mm off the sanded spindle's parts (stack = holder and tool)
    BRUSH, ENV, HOSE, SLEEVE_MOVE, SHIFT = RULE['brush_mm'], RULE['cell_mm'], RULE['hoses_mm'], RULE['sleeve_move_mm'], RULE['shift_mm']
    APPROACH, FIRST = RULE['approach_mm'], RULE['first_deg']  # FORC-263's approach; a section's first move off the push
    B_GUARD, MATCH = RULE['b_guard_mm'], RULE['match_mm']
    DRUM_HALF = cell['drum']['moonshot_length_mm'] / 2  # the planned contact stays within this of the sandpaper's middle
    LIFT, LIFT_MIN, HEIGHTS = RULE['lift_mm'], RULE['lift_min_mm'], tuple(RULE['heights_mm'])
    RETREAT, RETREAT_SPEED, END_CNT = RULE['retreat_mm'], RULE['retreat_mm_s'], RULE['end_cnt']
    TIME_FACTOR = RULE['time_factor']  # each timed move inside a run takes this many times Moonshot's time
    MIN_RUN, MIN_RUN_SHARE = RULE['min_run_mm'], RULE['min_run_share']
    DEPTH_RATE = RULE['depth_rate_mm_s']  # the top of Pushing Dir. Velocity
    UPS = tuple(RULE['ups_mm'])  # straight up from both runs' highest lifts for a joint move over the top
    STEP, STEP_DEG, DIG = RULE['step_mm'], RULE['step_deg'], RULE['dig_mm']
    MAX_TURN = RULE['max_turn_deg']  # the most a straight move inside a run may turn the part
    if max_turn is not None:  # 'off': no limit
        MAX_TURN = np.inf if max_turn == 'off' else float(max_turn)
    PATCH, GUARD = RULE['patch_mm'], RULE['guard_deg']
    CHUNK = PROGRAM['chunk']  # positions per run program
    a = cell['hoses']['side_azimuth_deg']
    HOSE_DIR = np.array([np.cos(np.radians(a)), np.sin(np.radians(a)), 0.0])  # the hoses' side (faceplate)
    DUST_OBJECTS, STAND_OBJECTS = tuple(RULE['dust_objects']), tuple(RULE['stand_objects'])  # each its own bit
    SLEEVES = tuple(int(s) for s in (sleeves or RULE['sleeves']))
    BAND = float(band) if band is not None else RULE['band_deg']
    B_GAP = float(b_gap) if b_gap is not None else RULE['b_gap_mm']
    RULES = dict(GAPS=GAPS, SLEEVES=SLEEVES, SHIFT=SHIFT, TRAVEL=TRAVEL, DRUM_HALF=DRUM_HALF, BRUSH=BRUSH, CEILING=CEILING,
                 FLOOR=FLOOR, B_GAP=B_GAP, B_GUARD=B_GUARD, BITS=BITS, THETAS=THETAS, SANDING=SANDING, ENV=ENV, HOSE=HOSE,
                 HOSE_DIR=HOSE_DIR, MARGIN=MARGIN, SING=SING, AXIS_MIN=AXIS_MIN, J5_TOOL=J5_TOOL, DEPTH_RATE=DEPTH_RATE,
                 STEP=STEP, STEP_DEG=STEP_DEG, DIG=DIG, LIFT=LIFT, PATCH=PATCH, HEIGHTS=HEIGHTS, SLEEVE_MOVE=SLEEVE_MOVE,
                 HOME=HOME, UPS=UPS)  # the rules a cached stage's key names
    CACHE = Store(os.path.join(os.path.dirname(os.path.abspath(out)), 'cache') if cache is None else cache or '', on=cache is not False)
    os.makedirs(out, exist_ok=True)
    json.dump({kind: {'file': s['_path'], 'hash': s['_hash']} for kind, s in (('robot', robot), ('cell', cell), ('part', part))},
              open(os.path.join(out, 'settings.json'), 'w'), indent=1)
    t0 = time.time()

    def log(text):
        """Progress, with the minutes since the start."""
        print(f'[{(time.time() - t0) / 60:5.1f} min] {text}', flush=True)


    def tz(d):
        """Translation by d mm along Z."""
        T = np.eye(4)
        T[2, 3] = d
        return T


    def rx(deg):
        """Rotation by deg about X."""
        T, a = np.eye(4), np.radians(deg)
        T[1:3, 1:3] = [[np.cos(a), -np.sin(a)], [np.sin(a), np.cos(a)]]
        return T


    rows = list(csv.DictReader(open(PLAN)))
    if plan_lines:  # a slice of the plan, for tests
        first_line, last_line = (int(x) for x in plan_lines.split('-'))
        rows = [r for r in rows if first_line <= int(r['line']) <= last_line]
    kind = np.array([r['kind'] for r in rows])
    contact = np.isin(kind, ('touch', 'sand', 'bridge'))
    P = np.array([pose(np.array([float(r[k]) for k in ('x_mm', 'y_mm', 'z_mm', 'w_deg', 'p_deg', 'r_deg')])) for r in rows])
    time_ms = np.array([float(r['time_ms']) for r in rows])
    UT = pose(np.array(part['frames']['part_frame_in_faceplate_xyzwpr']))
    UT_INV = np.linalg.inv(UT)
    ci = np.where(contact)[0]  # the contact moves; below, "move j" is ci[j]
    CONTACT = np.array([[float(rows[i][k]) * 25.4 for k in ('contact_x', 'contact_y', 'contact_z')] for i in ci])  # part frame, mm
    pieces = np.split(np.arange(len(ci)), np.where(np.diff(ci) > 1)[0] + 1)  # Moonshot's contact stretches
    AXIS_FRAME = {s: DRUM[s] @ tz(RADIUS) for s in DRUM}  # the drum frame on the sleeve's axis: PR[80]
    Q = {f: (np.diag([-1.0, -1, 1, 1]) if f else np.eye(4)) @ tz(-RADIUS) @ P[ci] for f in (0, 1)}  # positions in UF7
    NAMES = {s['name']: s for s in SOLIDS}
    OWN = {s: [NAMES[f'{n} {s}'] for n, *_ in SPINDLE[s]] for s in SPINDLE}
    DUST = [s for s in SOLIDS if s['object'] in DUST_OBJECTS]  # a default from photos: its own bit, to say its cost
    STAND = [s for s in SOLIDS if s['object'] in STAND_OBJECTS]  # the photos' box under the motor, and the floor: its own bit
    ENV_SOLIDS = {s: [x for x in SOLIDS if x['object'] not in (*DUST_OBJECTS, *STAND_OBJECTS, f'sandpaper {s}', f'spindle {s}')]
                  for s in SPINDLE}
    CELL = {s: ENV_SOLIDS[s] + DUST + STAND for s in SPINDLE}  # all but the sleeve's own spindle
    log(f'{len(rows)} rows, {len(ci)} contact moves in {len(pieces)} pieces; sleeves {SLEEVES}, band {BAND}, B gap {B_GAP}')
    PARTS = {  # what the cache's keys name, besides the rules and the code (cache.py)
        'tool frame': UT, **{f'sleeve {s} frame': AXIS_FRAME[s] for s in SLEEVES},
        'robot': [R.A1, R.A2, R.A3, R.D4, R.D6, R.LO, R.HI, R.J23, FLANGE, R.WRIST, R.FLANGE_BALL, R.FOREARM],
        'spindles': [SPINDLE, RADIUS], 'cell': SOLIDS, 'side': SIDE, 'shaft': SHAFT, 'hull': scene.HULL,
        **{f'body {b}': BODIES[b] for b in BODIES}}
    FRAMES = [f'sleeve {s} frame' for s in SLEEVES]
    CARRIED = ['body grip2', 'body holder', 'body tool', 'body hoses']
    SOLVE_RULES = ['MARGIN', 'SING', 'AXIS_MIN', 'J5_TOOL', 'BITS']


    def context(stage, parts, rules, code, *more):
        """The hash of a cached stage's context: the named parts it reads, the rules' values by name, the source of
        every function that computes it, the settings files' content and anything more (a sleeve)."""
        return digest(stage, [(p, PARTS[p]) for p in parts], [(r, RULES[r]) for r in rules], list(code), SETTINGS, *more)


    def uf(s, theta):
        """UF7 for sleeve s turned theta deg about the sleeve (WORLD)."""
        return AXIS_FRAME[s] @ rx(theta)


    def solve(F, margin=MARGIN):
        """Front, elbow-up joints for faceplate poses F (n, 4, 4) in WORLD, for wrist N, F and J6 turn -1, 0, 1:
        (n, 2, 3, 6), with the bits of every margin each breaks (n, 2, 3); joint limits kept `margin` deg inside."""
        J, up = ik_all(F)
        n = len(F)
        root = np.where(up[:, 0], 0, 1)
        q = np.stack([J[np.arange(n), 2 * root + w] for w in (0, 1)], 1)
        bits = np.zeros((n, 2), np.uint32)
        w = F[:, :3, 3] - D6 * F[:, :3, 2]
        out_ = np.hypot(w[:, 0], w[:, 1])
        bits |= np.where((np.isnan(q[..., 0]) | ~up[np.arange(n), 2 * root][:, None]) |
                         (np.hypot(out_ - A1, w[:, 2]) > A2 + L3 - margin)[:, None], BIT['reach'], 0).astype(np.uint32)
        q = np.nan_to_num(q)
        turned = q[..., 2] + 360  # J3's range is wider than a turn: the J2 + J3 rule leaves one
        inside = lambda q3: (LO[2] + margin <= q3) & (q3 <= HI[2] - margin) & \
            (J23[0] + margin <= q[..., 1] + q3) & (q[..., 1] + q3 <= J23[1] - margin)  # noqa: E731
        q[..., 2] = np.where(~inside(q[..., 2]) & inside(turned), turned, q[..., 2])
        bits |= np.where(((q[..., :5] < LO[:5] + margin) | (q[..., :5] > HI[:5] - margin)).any(-1), BIT['joint limit'], 0).astype(np.uint32)
        bits |= np.where(~inside(q[..., 2]), BIT['J2+J3'], 0).astype(np.uint32)
        bits |= np.where(np.abs(q[..., 4]) < SING, BIT['FORC-199 J5'], 0).astype(np.uint32)
        bits |= np.where(np.abs((q[..., 2] + q[..., 4] - 90 + 180) % 360 - 180) < SING, BIT['FORC-199 J3+J5'], 0).astype(np.uint32)
        bits |= np.where((out_ < AXIS_MIN)[:, None], BIT['FORC-201'], 0).astype(np.uint32)
        bits |= np.where(np.abs(q[..., 4]) > J5_TOOL - MARGIN, BIT['tool fold'], 0).astype(np.uint32)
        joints = np.repeat(q[:, :, None], 3, 2)
        joints[..., 5] += 360 * (np.arange(-1, 2) - np.floor((q[..., 5:6] + 180) / 360))
        bits = np.repeat(bits[:, :, None], 3, 2)
        bits |= np.where((joints[..., 5] < LO[5] + margin) | (joints[..., 5] > HI[5] - margin), BIT['joint limit'], 0).astype(np.uint32)
        return joints, bits


    def arm_gap(q):
        """Least distance (mm) of the wrist and forearm spheres to the whole sander at joints q (n, 6)."""
        c, r = arm(q)
        return (gap(c.reshape(-1, 3)).min(0).reshape(len(q), -1) - r).min(1)


    def coaxial(Qs, body, combos, lo, hi, beyond=0.0, cap=10.0):
        """Least signed distance (mm) of `body` at positions Qs (n, 4, 4; the unflipped front-line numbers, in the
        frame on the sleeve's axis) to the spindle parts, over a push travel from lo to hi mm. combos: (sleeve, flip,
        shift along the shaft, part names); returns {combo index: (parts, n)}, capped at `cap`. A point's nearest
        approach to a cylinder about the axis over a travel square to it has a closed form, so this is exact for the
        points (their spacing is taken off); only points further than `beyond` from the sandpaper's middle count."""
        b = BODIES[body]
        res = {k: np.full((len(c[3]), len(Qs)), cap) for k, c in enumerate(combos)}
        parts = {k: [next(p for p in SPINDLE[c[0]] if p[0] == name) for name in c[3]] for k, c in enumerate(combos)}
        rmax = max(p[3] for k in parts for p in parts[k]) + cap
        chunk = max(1, 3_000_000 // len(b['points']))
        for a in range(0, len(Qs), chunk):
            T = Qs[a:a + chunk] @ UT_INV
            p = b['points'] @ T[:, :3, :3].transpose(0, 2, 1) + T[:, None, :3, 3]
            r = np.hypot(p[..., 1], p[..., 2] + np.clip(-p[..., 2], lo, hi))
            n, k = np.nonzero((r < rmax) & (np.abs(p[..., 0]) > beyond))
            x, r = p[n, k, 0], r[n, k]
            for key, (s, f, shift, _) in enumerate(combos):
                xx = (-x if f else x) - shift
                for j, (_, start, end, radius) in enumerate(parts[key]):
                    lo_x, hi_x = (-end, -start) if s == 2 else (start, end)  # outward is -X at sleeve 2, +X at sleeve 1
                    dx, dr = np.maximum(lo_x - xx, xx - hi_x), r - radius
                    d = np.hypot(np.maximum(dx, 0), np.maximum(dr, 0)) + np.minimum(np.maximum(dx, dr), 0)
                    np.minimum.at(res[key][j], n + a, d)
        return {k: v - b['spacing'] / 2 for k, v in res.items()}


    def sleeve_bits(Qs):
        """What poses Qs (n, 4, 4; front-line numbers in the frame on the sleeve's axis) break at the sleeves themselves,
        per flip, at any sleeve: {flip: bits (n,)}. The spindle's parts over the push travel, the sander where it is and
        moved SHIFT either way; the model grip brushing the sandpaper beyond Moonshot's drum; amendment B at the stand-offs
        without force (check.py): the scanned grip B_GAP off the sleeve at every position from FLOOR to CEILING off the
        sandpaper, not only where a run ends. Where the grip wraps round the drum (the ridge of the top finger
        groove, beside the drum), backing off brings it toward the sandpaper's far side."""
        out = {f: np.zeros(len(Qs), np.uint32) for f in (0, 1)}
        for body, gaps, beyond in (('grip', GAPS['grip'], 60.0), ('holder', GAPS['stack'], 0.0), ('tool', GAPS['stack'], 0.0)):
            combos = [(s, f, sh, list(gaps)) for s in SLEEVES for f in (0, 1) for sh in (0.0, -SHIFT, SHIFT)]
            res = coaxial(Qs, body, combos, TRAVEL[0], TRAVEL[-1], beyond)  # the grip's parts start 75 mm out
            for k, (s, f, sh, names) in enumerate(combos):
                bad = (res[k] < np.array([gaps[n] for n in names])[:, None]).any(0)
                out[f] |= np.where(bad, BIT['spindle'] if sh == 0 else BIT['spindle moved 10 mm'], 0).astype(np.uint32)
        combos = [(s, f, 0.0, ['sandpaper', 'drum end and groove']) for s in SLEEVES for f in (0, 1)]
        for body, lo, hi, beyond, least, name in (('grip', 0.0, 0.0, DRUM_HALF, BRUSH, 'brushing'),
                                                  ('scan', -CEILING, -FLOOR, 0.0, B_GAP + B_GUARD, 'B without force')):
            res = coaxial(Qs, body, combos, lo, hi, beyond=beyond)
            for k, (s, f, *_) in enumerate(combos):
                out[f] |= np.where(res[k].min(0) < least, BIT[name], 0).astype(np.uint32)
        return out


    def sleeve_depth(Qs):
        """The model grip's least distance (mm) to the sandpaper and the drum end at the planned contact, at poses Qs (as
        sleeve_bits), the nearer sleeve: {flip: (n,)}."""
        combos = [(s, f, 0.0, ['sandpaper', 'drum end and groove']) for s in SLEEVES for f in (0, 1)]
        res = coaxial(Qs, 'grip', combos, 0.0, 0.0)
        return {f: np.min([res[k].min(0) for k, c in enumerate(combos) if c[1] == f], 0) for f in (0, 1)}



    # --- every contact move in every presentation: the bits of what it breaks ---------------------------------------
    keys = [(t, f, w, u) for t in THETAS for f in (0, 1) for w in (0, 1) for u in (-1, 0, 1)]
    bits = np.zeros((len(keys), len(ci)), np.uint32)
    bits_one = np.zeros((len(keys), len(ci)), np.uint32)  # the same with the arm's checks at the taught pose only
    kidx = {k: n for n, k in enumerate(keys)}
    stage('sleeve checks at every contact move')


    def sleeve_pieces(js):
        """Contact moves js: what each breaks at the sleeves themselves, per flip (sleeve_bits): [(2,) uint32]."""
        b = sleeve_bits(Q[0][js])
        return [np.array([b[0][i], b[1][i]], np.uint32) for i in range(len(js))]


    K_SLEEVE = context('sleeve', ['tool frame', 'spindles', 'body grip', 'body holder', 'body tool', 'body scan'],
                       ['GAPS', 'SLEEVES', 'SHIFT', 'TRAVEL', 'DRUM_HALF', 'BRUSH', 'CEILING', 'FLOOR', 'B_GAP', 'B_GUARD', 'BITS'],
                       [sleeve_pieces, sleeve_bits, coaxial])
    got = CACHE.many('sleeve', [digest(K_SLEEVE, Q[0][j]) for j in range(len(ci))], lambda idx: sleeve_pieces(np.array(idx, int)),
                     ids=range(len(ci)))
    spindle = {f: np.array([g[f] for g in got], np.uint32).reshape(len(ci)) for f in (0, 1)}
    log('sleeve checks done: ' + ', '.join(f'flip {f}: {np.count_nonzero(v)} moves break one' for f, v in spindle.items()))

    stage('arm and cell checks at every contact move, 12 angles')
    hose_score = np.zeros((len(THETAS), 2, len(ci)))
    j5 = np.full((len(keys), len(ci), len(SLEEVES), 6), np.nan, np.float32)  # joints at stand-off 1, each sleeve


    def arm_pieces(js, s):
        """Contact moves js at sleeve s, at every angle and flip (one piece per move and sleeve): what the arm
        breaks over the push travel (b) and at the taught pose (one), the joints at stand-off 1 (j5), what the cell, the
        dust hoses, the stand and the hose stand-ins break (extra), and the hoses' turn toward the sander (hose, this
        sleeve's share of hose_score)."""
        n, A = len(js), len(THETAS)
        b, one = np.zeros((n, A, 2, 2, 3), np.uint32), np.zeros((n, A, 2, 2, 3), np.uint32)
        q5 = np.full((n, A, 2, 2, 3, 6), np.nan, np.float32)
        extra, hose = np.zeros((n, A, 2), np.uint32), np.zeros((n, A, 2))
        for a, theta in enumerate(THETAS):
            for f in (0, 1):
                U, Qf = uf(s, theta), Q[f][js]
                for d in TRAVEL:
                    F = U @ tz(d) @ Qf @ UT_INV
                    q, fb = solve(F)
                    for w in (0, 1):
                        fb[:, w] |= np.where(arm_gap(q[:, w, 1]) < ENV + 1, BIT['wrist/forearm'], 0).astype(np.uint32)[:, None]
                    b[:, a, f] |= fb
                    if d == -SANDING:
                        one[:, a, f] |= fb
                        q5[:, a, f] = q
                F0 = U @ Qf @ UT_INV
                push = np.broadcast_to(U[:3, 2], (n, 3))
                env, dust, stand = (np.min([least_gap(F0, x, group, ENV, TRAVEL, push, True) for x in ('grip2', 'holder', 'tool')], 0)
                                    for group in (ENV_SOLIDS[s], DUST, STAND))
                hz = least_gap(F0, 'hoses', SOLIDS, HOSE, TRAVEL, push, True)
                extra[:, a, f] = np.where(env < ENV, BIT['sander'], 0) | np.where(dust < ENV, BIT['dust hoses'], 0) | \
                    np.where(stand < ENV, BIT['stand'], 0) | np.where(hz < HOSE, BIT['hoses'], 0)
                hose[:, a, f] = (F0[:, :3, :3] @ HOSE_DIR) @ SIDE / len(SLEEVES)
        return [{'b': b[i], 'one': one[i], 'j5': q5[i], 'extra': extra[i], 'hose': hose[i]} for i in range(n)]


    for si, s in enumerate(SLEEVES):
        K_ARM = context('arm', ['tool frame', f'sleeve {s} frame', 'robot', 'cell', 'side'] + CARRIED,
                        ['THETAS', 'TRAVEL', 'SANDING', 'ENV', 'HOSE', 'HOSE_DIR', 'SLEEVES'] + SOLVE_RULES,
                        [arm_pieces, solve, arm_gap, uf, tz, rx, ik_all, fk, arm, least_gap, gap], s)
        got = CACHE.many('arm', [digest(K_ARM, Q[0][j]) for j in range(len(ci))], lambda idx: arm_pieces(np.array(idx, int), s),
                         ids=[(j, s) for j in range(len(ci))])
        if not got:
            continue
        b, one, q5 = (np.stack([g[k] for g in got]) for k in ('b', 'one', 'j5'))
        extra, hose = np.stack([g['extra'] for g in got]), np.stack([g['hose'] for g in got])
        for a, theta in enumerate(THETAS):
            for f in (0, 1):
                hose_score[a, f] += hose[:, a, f]
                for w in (0, 1):
                    for u in (-1, 0, 1):
                        k = kidx[theta, f, w, u]
                        bits[k] |= b[:, a, f, w, u + 1] | extra[:, a, f] | spindle[f]
                        bits_one[k] |= one[:, a, f, w, u + 1] | extra[:, a, f] | spindle[f]
                        j5[k, :, si] = q5[:, a, f, w, u + 1]
    for theta in THETAS:
        log(f'angle {theta:+d}: {np.count_nonzero((bits[[kidx[theta, f, w, u] for f in (0, 1) for w in (0, 1) for u in (-1, 0, 1)]] == 0).any(0))} moves reach')
    # the depth rate, as check.py measures it in a run: every stretch a run could hold, from a move to the
    # first 5 mm of contact on, or cut short at 4.5 to 5 mm by the run's end, at Moonshot's own times; over DEPTH_RATE,
    # its moves are left out (check.py would refuse them), the rest kept
    stage('depth rate')


    def depth_piece():
        """The real grip's depth under the model at every contact move, and the moves in stretches over DEPTH_RATE
        (one piece, the whole plan)."""
        DEPTH = depth_at(CONTACT + np.array(part['frames']['moonshot_frame_in']) * 25.4)
        fast = np.zeros(len(ci), bool)
        for piece in pieces:
            s_mm = np.r_[0, np.cumsum(np.linalg.norm(np.diff(CONTACT[piece], axis=0), axis=1))]
            t_s = np.r_[0, np.cumsum(time_ms[ci[piece[1:]]] / 1000)]
            for i in range(len(piece)):
                for e in range(np.searchsorted(s_mm, s_mm[i] + 4.5), min(np.searchsorted(s_mm, s_mm[i] + 5.0), len(piece) - 1) + 1):
                    if t_s[e] > t_s[i] and abs(DEPTH[piece[e]] - DEPTH[piece[i]]) > DEPTH_RATE * (t_s[e] - t_s[i]):
                        fast[piece[i:e + 1]] = True
        return DEPTH, fast


    K_DEPTH = context('depth', [], ['DEPTH_RATE'], [depth_piece, depth_at],
                      open(part['files']['scan_file'], 'rb').read(), part['frames'])
    DEPTH, fast = CACHE.one('depth', digest(K_DEPTH, CONTACT, time_ms[ci], ci, pieces), depth_piece, id='plan')
    bits[:, fast] |= np.uint32(BIT['depth rate'])
    bits_one[:, fast] |= np.uint32(BIT['depth rate'])
    log(f'depth rate: {fast.sum()} moves lie in stretches over {DEPTH_RATE:g} mm/s at Moonshot\'s own times')
    ok = bits == 0
    # a linear move turns J4 and J6 the short way whatever turn numbers its position carries, and a joint move goes to
    # them exactly: so no run may carry J4 or J6 across the +-180 deg its positions' turn numbers bound (the joint moves
    # out of it would then turn the wrist a whole turn more than the joints they are checked at)
    crossing = np.zeros(ok.shape, bool)
    crossing[:, 1:] = (np.abs(np.diff(j5[..., [3, 5]], axis=1)) > 180).any((2, 3))

    # --- the straight moves between contact moves -------------------------------------------------------
    # The controller carries the TCP straight from one position to the next and turns the grip on the way (arm.straight:
    # both ways it may turn it). Moonshot's plan keeps the grip in contact across its 'bridge' moves, which turn it up to
    # 176 deg in one move (a grip model once hit sandpaper 2 on a 156 deg bridge,
    # ROBOGUIDE's profiler). So each step from a contact move to the next is checked at poses no more than STEP mm and
    # STEP_DEG deg apart, as its positions are, and the model grip may come no more than DIG nearer the sleeve there than
    # at its ends; a run ends before a step that fails.


    stage('straight moves between contact moves, at the sleeves')
    TURN = np.array([np.degrees(np.linalg.norm(Rotation.from_matrix(Q[0][j][:3, :3].T @ Q[0][j + 1][:3, :3]).as_rotvec()))
                     for j in range(len(ci) - 1)] + [0.0])  # each step's turn (deg), from move j to j + 1
    STEPS = [j for piece in pieces for j in piece[:-1]]  # step j: from contact move j to j + 1
    _samples = {}


    def samples(j):
        """The poses strictly between contact moves j and j + 1 on the controller's straight move, both ways it may turn
        the tool (arm.straight), worked out once per build."""
        if j not in _samples:
            _samples[j] = straight(Q[0][j], Q[0][j + 1], STEP, STEP_DEG)
        return _samples[j]


    def end_pieces(js):
        """Contact moves js: the model grip's least distance to the sandpaper at each, per flip (sleeve_depth)."""
        d = sleeve_depth(Q[0][js])
        return [np.array([d[0][i], d[1][i]]) for i in range(len(js))]


    def step_pieces(js):
        """Steps js (one piece per step): what the poses between their positions break at the sleeves, per flip,
        with the digging check against the ends' own distances, and how many poses there are."""
        inner = [samples(j) for j in js]
        own = np.concatenate([np.full(len(x), k) for k, x in enumerate(inner)]).astype(int)
        out = {f: np.zeros(len(js), np.uint32) for f in (0, 1)}
        if len(own):
            S = np.concatenate(inner)
            sample_bits, sample_depth = sleeve_bits(S), sleeve_depth(S)
            at = np.asarray(js)[own]
            for f in (0, 1):
                deeper = sample_depth[f] < np.minimum(end_depth[f][at], end_depth[f][at + 1]) - DIG
                np.bitwise_or.at(out[f], own, sample_bits[f] | np.where(deeper, BIT['digging'], 0).astype(np.uint32))
        return [(np.array([out[0][k], out[1][k]], np.uint32), len(x)) for k, x in enumerate(inner)]


    K_ENDS = context('ends', ['tool frame', 'spindles', 'body grip'], ['SLEEVES'], [end_pieces, sleeve_depth, coaxial])
    got = CACHE.many('ends', [digest(K_ENDS, Q[0][j]) for j in range(len(ci))], lambda idx: end_pieces(np.array(idx, int)),
                     ids=range(len(ci)))
    end_depth = {f: np.array([g[f] for g in got]).reshape(len(ci)) for f in (0, 1)}
    K_STEP = context('step', ['tool frame', 'spindles', 'body grip', 'body holder', 'body tool', 'body scan'],
                     ['GAPS', 'SLEEVES', 'SHIFT', 'TRAVEL', 'DRUM_HALF', 'BRUSH', 'CEILING', 'FLOOR', 'B_GAP', 'B_GUARD', 'BITS',
                      'STEP', 'STEP_DEG', 'DIG'], [step_pieces, samples, straight, sleeve_bits, sleeve_depth, coaxial], K_ENDS)
    got = CACHE.many('step', [digest(K_STEP, Q[0][j], Q[0][j + 1]) for j in STEPS], lambda idx: step_pieces([STEPS[i] for i in idx]),
                     ids=STEPS)
    step_bits = {f: np.zeros(len(ci), np.uint32) for f in (0, 1)}  # step j: from contact move j to j + 1
    for j, (b2, _) in zip(STEPS, got):
        step_bits[0][j], step_bits[1][j] = b2
    N_SAMPLES = sum(n for _, n in got)
    log(f'straight moves: {N_SAMPLES} poses between {len(STEPS)} steps; at the sleeves, '
        + ', '.join(f'flip {f}: {np.count_nonzero(v)} steps break one' for f, v in step_bits.items()))
    turned = {(c, int(j)) for c in range(len(keys)) for j in np.flatnonzero(TURN > MAX_TURN)}
    broken = set(turned)  # (key, j): the step from move j breaks a check of its presentation between its positions, or turns over MAX_TURN
    log(f'straight moves turning over {MAX_TURN:g} deg: {np.count_nonzero(TURN > MAX_TURN)} steps, a run ends before each')


    def step_ok(c, j):
        """Whether presentation c may carry a run across the step from contact move j to j + 1."""
        return step_bits[keys[c][1]][j] == 0 and (c, j) not in broken


    def along_pieces(c, js, s):
        """Steps js (ascending) of presentation c at sleeve s (one piece per step, presentation and sleeve):
        whether each breaks a check of its presentation at a pose between its positions (see along)."""
        theta, f, w, u = keys[c]
        si = SLEEVES.index(s)
        inner = [samples(j) for j in js]
        own = np.concatenate([np.full(len(x), j) for x, j in zip(inner, js)]).astype(int)
        if not len(own):  # steps short enough to have no pose between their positions
            return [False] * len(js)
        S = (np.diag([-1.0, -1, 1, 1]) if f else np.eye(4)) @ np.concatenate(inner)
        fails = np.zeros(len(own), bool)
        first = np.r_[True, own[1:] != own[:-1]]
        last = np.r_[own[1:] != own[:-1], True]
        U = uf(s, theta)
        for d in TRAVEL:
            q, b = solve(U @ tz(d) @ S @ UT_INV)
            q = q[:, w, u + 1]
            fails |= (b[:, w, u + 1] != 0) | (arm_gap(q) < ENV + 1)
            if d == -SANDING:
                before = np.where(first[:, None], j5[c, own, si], np.roll(q, 1, 0))
                fails |= (np.abs(q - before)[:, [3, 5]] > 180).any(1)
                fails |= last & (np.abs(j5[c, own + 1, si] - q)[:, [3, 5]] > 180).any(1)
        F0 = U @ S @ UT_INV
        push = np.broadcast_to(U[:3, 2], (len(S), 3))
        for group in (ENV_SOLIDS[s], DUST, STAND):
            fails |= np.min([least_gap(F0, x, group, ENV, TRAVEL, push, True) for x in ('grip2', 'holder', 'tool')], 0) < ENV
        fails |= least_gap(F0, 'hoses', SOLIDS, HOSE, TRAVEL, push, True) < HOSE
        return [bool(fails[own == j].any()) for j in js]


    def along(todo):
        """Of the steps todo [(key, j)], those that break a check of their own presentation at a pose between their
        positions, at any sleeve: reach, the limits, the singular poses, the tool fold, the wrist and forearm, the sander,
        the dust hoses, the stand and the hose stand-ins, over the push travel as at the positions, and J4 or J6 crossing
        +-180 deg on the way (each step's verdict at each sleeve a piece; the joints at its two positions, which
        the crossing check reads, are in its key)."""
        bad, by_key = set(), {}
        for c, j in todo:
            by_key.setdefault(c, []).append(j)
        for c, js in by_key.items():
            for si, s in enumerate(SLEEVES):
                got = CACHE.many('along', [digest(K_ALONG[s], keys[c], Q[0][j], Q[0][j + 1], j5[c, j, si], j5[c, j + 1, si]) for j in js],
                                 lambda idx: along_pieces(c, [js[i] for i in idx], s), ids=[(c, j, s) for j in js])
                bad |= {(c, int(j)) for j, x in zip(js, got) if x}
        return bad


    K_ALONG = {s: context('along', ['tool frame', f'sleeve {s} frame', 'robot', 'cell'] + CARRIED,
                          ['TRAVEL', 'SANDING', 'ENV', 'HOSE', 'STEP', 'STEP_DEG'] + SOLVE_RULES,
                          [along_pieces, samples, straight, solve, arm_gap, uf, tz, rx, ik_all, fk, arm, least_gap, gap], s)
               for s in SLEEVES}


    def push_to_contact(moves):
        """Travel (mm) along the push direction from stand-off 1 until the scanned grip first meets the sandpaper, at
        contact moves `moves`, the larger of the sleeves' (their sandpapers differ in length): (n,). Contouring's approach
        covers it at the start of a section (FORC-263) and the Push Dist. Limit must allow it (FORC-283). Closed form:
        a point at (x, y, z) on the frame on the sleeve's axis meets the sandpaper after -sqrt(R^2 - y^2) - z. Only points
        ahead of the axis count: a push carries those behind it away from the sandpaper, and where the grip wraps round the
        drum (the ridge at the front of the top finger groove) they read as already touching."""
        pts, out = BODIES['scan']['points'], np.full(len(moves), -np.inf)
        chunk = max(1, 2_000_000 // len(pts))
        for a in range(0, len(moves), chunk):
            T = Q[0][moves[a:a + chunk]] @ UT_INV
            p = pts @ T[:, :3, :3].transpose(0, 2, 1) + T[:, None, :3, 3]
            for s in SLEEVES:
                facing = (np.abs(p[..., 0]) <= SPINDLE[s][0][2]) & (np.abs(p[..., 1]) < RADIUS) & (p[..., 2] < 0)
                travel = np.where(facing, -np.sqrt(np.maximum(RADIUS ** 2 - p[..., 1] ** 2, 0)) - p[..., 2], np.inf).min(1)
                out[a:a + chunk] = np.maximum(out[a:a + chunk], travel + SANDING)
        return out


    # --- amendment B and the set-down path: where a run may begin or end ---------------------------------------------
    stage('where runs may begin and end: amendment B, push to contact, first moves')
    def runend_pieces(js):
        """Contact moves js: whether amendment B holds there per flip (the scanned grip B_GAP off the sleeve from stand-off
        SANDING up to LIFT), and the push from stand-off 1 to contact (mm)."""
        combos = [(s, f, 0.0, ['sandpaper', 'drum end and groove']) for f in (0, 1) for s in SLEEVES]
        scan = coaxial(Q[0][js], 'scan', combos, -LIFT, -SANDING)
        held = {f: np.all([scan[k].min(0) >= B_GAP for k, c in enumerate(combos) if c[1] == f], 0) for f in (0, 1)}
        push = push_to_contact(np.asarray(js))
        return [(np.array([held[0][i], held[1][i]]), push[i]) for i in range(len(js))]


    K_RUNENDS = context('runends', ['tool frame', 'spindles', 'body scan'], ['SLEEVES', 'LIFT', 'SANDING', 'B_GAP'],
                        [runend_pieces, push_to_contact, coaxial])
    got = CACHE.many('runends', [digest(K_RUNENDS, Q[0][j]) for j in range(len(ci))], lambda idx: runend_pieces(np.array(idx, int)),
                     ids=range(len(ci)))
    B = {f: np.array([g[0][f] for g in got], bool).reshape(len(ci)) for f in (0, 1)}
    PUSH = np.array([g[1] for g in got], float).reshape(len(ci))


    def off_push(d):
        """Angles (deg) of steps d (..., 3) off the push direction, UF7's Z."""
        return np.degrees(np.arccos(np.minimum(np.abs(d[..., 2]) / np.maximum(np.linalg.norm(d, axis=-1), 1e-9), 1)))


    # a section starts only where the scanned grip meets the sandpaper within APPROACH (FORC-263) and its first move runs
    # FIRST or more off the push (FANUC: not along the push) at the plan's contact point and at every point of the grip
    # (model and scan) within PATCH of touching first at stand-off SANDING: a line or patch contact has no one touching
    # point, and check.py judges at the nearest; GUARD keeps the written programs' rounding off the margin. The flip
    # turns about the push and the sandpaper is even about its middle, so both flips give the same angle.


    def first_angles(js):
        """Contact moves js (each with a next one; one piece per move): the step to the next one's least angle
        (deg) off the push at the plan's contact point and at the grip's points within PATCH of touching first at
        stand-off SANDING, at any sleeve. (n,)"""
        js, pts = np.asarray(js, int), BODIES['grip']['points']
        out = off_push(np.einsum('nij,nj->ni', Q[0][js + 1] - Q[0][js], np.c_[CONTACT[js], np.ones(len(js))])[:, :3])
        for a in range(0, len(js), 40):
            T = Q[0][js[a:a + 40]] @ UT_INV
            step = Q[0][js[a:a + 40] + 1] @ UT_INV - T
            p = pts @ T[:, :3, :3].transpose(0, 2, 1) + T[:, None, :3, 3] - [0, 0, SANDING]
            moved = off_push(pts @ step[:, :3, :3].transpose(0, 2, 1) + step[:, None, :3, 3])
            for s in SLEEVES:
                lo, hi, radius = next((b, e, r) for n, b, e, r in SPINDLE[s] if n == 'sandpaper')
                assert np.isclose(lo, -hi), 'the sandpaper is even about its middle'
                dx, dr = np.abs(p[..., 0]) - hi, np.hypot(p[..., 1], p[..., 2]) - radius
                d = np.hypot(np.maximum(dx, 0), np.maximum(dr, 0)) + np.minimum(np.maximum(dx, dr), 0)
                least = np.where(d <= d.min(1, keepdims=True) + PATCH, moved, 90.0).min(1)
                out[a:a + len(T)] = np.minimum(out[a:a + len(T)], least)
        return out


    K_FIRST = context('first', ['tool frame', 'spindles', 'body grip'], ['SLEEVES', 'SANDING', 'PATCH'], [first_angles, off_push])
    got = CACHE.many('first', [digest(K_FIRST, Q[0][j], Q[0][j + 1], CONTACT[j]) for j in range(len(ci) - 1)],
                     lambda idx: list(first_angles(idx)), ids=range(len(ci) - 1))
    FIRST_ANGLE = np.r_[np.array(got, float), 90.0]  # the last move: 90
    START = (PUSH <= APPROACH) & (FIRST_ANGLE >= FIRST + GUARD)
    log(f'run ends allowed (B, scan {B_GAP} mm off at stand-off {SANDING}): {B[0].sum()} / {B[1].sum()} of {len(ci)} moves; '
        f'{START.sum()} where a section may start ({(PUSH > APPROACH).sum()} over {APPROACH:g} mm from contact, FORC-263; '
        f'{(FIRST_ANGLE < FIRST + GUARD).sum()} with a first move within {FIRST + GUARD:g} deg of the push)')


    # --- runs: per piece, the presentation that reaches farthest ------------------------------------------------------
    def better(c, j, e):
        """Sort key of candidate key c for a run over moves j to e: band first, farthest, nearest the front line, the
        hoses turned furthest from the sander, then J6 nearest its middle turn."""
        theta, f, w, u = keys[c]
        return (abs(theta) > BAND, -e, abs(theta), -hose_score[THETAS.index(theta), f, j:e + 1].mean(), abs(u), w)


    def form():
        """Runs per piece, each in the presentation that reaches farthest from where it may start, and the moves lost to
        the start (B, FORC-263) or, after a straight move that fails, to that move (up to where the next run may start)."""
        runs, lost = [], {}
        for piece in pieces:
            j, last, cut_at = piece[0], piece[-1], None
            while j <= last:
                cands = [c for c in np.where(ok[:, j])[0] if B[keys[c][1]][j] and START[j]]
                if not cands:
                    if ok[:, j].any():  # reached, but not where a run may start (B, FORC-263); else no presentation reaches it
                        lost[j] = 'straight move' if cut_at is not None and j > cut_at else 'start'
                    j += 1
                    continue
                best = None
                for c in cands:
                    e = j
                    while e + 1 <= last and ok[c, e + 1] and not crossing[c, e + 1] and step_ok(c, e):
                        e += 1
                    reached = e
                    while not B[keys[c][1]][e]:
                        e -= 1
                    if best is None or better(c, j, e) < better(best[0], j, best[1]):
                        best = (c, e, reached)
                c, e, reached = best
                runs.append({'key': c, 'moves': list(range(j, e + 1))})
                cut = reached < last and ok[c, reached + 1] and not crossing[c, reached + 1] and not step_ok(c, reached)
                cut_at = reached if cut else None
                # a split inside a piece starts the next run on this one's last move, if a presentation goes on from there
                again = e < last and e > j and START[e] and any(ok[x, e] and ok[x, e + 1] and not crossing[x, e + 1] and
                                                                B[keys[x][1]][e] and step_ok(x, e) for x in range(len(keys)))
                j = e if again else e + 1
        return runs, lost


    stage('runs formed; straight moves at their presentations')
    checked = set()  # runs are formed again until every step they hold keeps its own presentation's checks between its ends
    while True:
        runs, lost = form()
        todo = sorted({(r['key'], j) for r in runs for j in r['moves'][:-1]} - checked)
        new = along(todo) if todo else set()
        checked |= set(todo)
        broken |= new
        log(f'straight moves at their presentations: {len(todo)} steps checked, {len(new)} break one')
        if not new:
            break
    log(f'{len(runs)} runs before set-downs')


    def joints_at(run, s, d, k, up=0.0):
        """Joints of run's move k (index into its moves) d mm along the push direction at sleeve s, raised `up` mm
        straight up, with its key's configuration, and the bits of what that pose breaks (0: none)."""
        theta, f, w, u = keys[run['key']]
        F = uf(s, theta) @ tz(d) @ Q[f][run['moves'][k]][None] @ UT_INV
        F[:, 2, 3] += up
        q, b = solve(F)
        return q[0, w, u + 1], int(b[0, w, u + 1]), F[0]


    def lift_height(run, k):
        """Highest of HEIGHTS (mm) the grip can be lifted to from run's move k along the push direction, every sleeve:
        the same configuration all the way, no joint jumping more than 20 deg between heights, every clearance kept,
        and amendment B's gap all along it."""
        theta, f, w, u = keys[run['key']]
        lifts = np.array([tz(-h) for h in (SANDING, *HEIGHTS)])
        reach = len(HEIGHTS)
        for s in SLEEVES:
            F = uf(s, theta) @ lifts @ Q[f][run['moves'][k]] @ UT_INV
            q, b = solve(F)
            q, b, F = q[:, w, u + 1], b[1:, w, u + 1], F[1:]
            good = (b == 0) & (np.abs(np.diff(q, axis=0)).max(1) <= 20) & (arm_gap(q[1:]) >= ENV + 1)
            good &= least_gap(F, 'hoses', SOLIDS, HOSE, decide=True) >= HOSE
            for x in ('grip2', 'holder', 'tool'):
                good &= least_gap(F, x, CELL[s], ENV, decide=True) >= ENV
            for x, gaps in (('grip', GAPS['grip']), ('holder', GAPS['stack']), ('tool', GAPS['stack'])):
                for name, g in gaps.items():
                    good &= least_gap(F, x, [NAMES[f'{name} {s}']], g, decide=True) >= g
            reach = min(reach, int(np.argmin(good)) if not good.all() else len(HEIGHTS))
        while reach:  # the path from stand-off 1 up to that height: amendment B, closed form
            combos = [(s, f, 0.0, ['sandpaper', 'drum end and groove']) for s in SLEEVES]
            h = HEIGHTS[reach - 1]
            scan = coaxial(Q[0][run['moves'][k]][None], 'scan', combos, -h, -SANDING)
            if all(scan[i].min() >= B_GAP for i in range(len(combos))):
                return float(h)
            reach -= 1
        return 0.0


    K_LIFT = context('lift', ['tool frame'] + FRAMES + ['robot', 'cell', 'spindles', 'body grip', 'body scan'] + CARRIED,
                     ['SLEEVES', 'SANDING', 'HEIGHTS', 'ENV', 'HOSE', 'GAPS', 'B_GAP'] + SOLVE_RULES,
                     [lift_height, solve, arm_gap, uf, tz, coaxial, least_gap, ik_all, fk, arm, gap])


    def lift_reach(run, k):
        """lift_height, a piece per presentation and contact move."""
        j = run['moves'][k]
        return CACHE.one('lift', digest(K_LIFT, keys[run['key']], Q[0][j]), lambda: lift_height(run, k), id=(run['key'], j))


    def trim(run, end):
        """Drop run's move at `end` (0: first, -1: last) until that end is a B-allowed move (a first move also within
        APPROACH of contact) with a lift of LIFT_MIN or more; the dropped moves are lost. False if the run is used up."""
        f = keys[run['key']][1]
        while run['moves']:
            k = 0 if end == 0 else len(run['moves']) - 1
            if B[f][run['moves'][k]] and (end != 0 or START[run['moves'][k]]):
                h = lift_reach(run, k)
                if h >= LIFT_MIN:
                    run['entry' if end == 0 else 'exit'] = h
                    return True
            lost[run['moves'][k]] = 'set-down' if end == 0 else 'lift-off'
            run['moves'].pop(k)
        return False


    stage('set-downs and lift-offs')
    runs = [r for r in runs if trim(r, 0) and trim(r, -1)]
    for r in [r for r in runs if len(r['moves']) < 2]:
        lost.update({m: 'run of one move' for m in r['moves']})
    runs = [r for r in runs if len(r['moves']) >= 2]
    log(f'{len(runs)} runs with set-downs and lift-offs')


    def path_clear(q0, q1, s, report=False):
        """Whether the joint move q0 -> q1 at sleeve s keeps D8's and D9's distances at poses no more than STEP mm of
        tool motion apart, and its least distances (sleeve, sander, hoses, wrist). It stops at the first distance that
        fails; with report it measures them all, exactly up to 30 mm past each margin, for the record."""
        qs = joint_path(q0, q1, STEP)
        F = fk(qs)
        checks = (('sleeve', SLEEVE_MOVE, lambda m: min(least_gap(F, x, OWN[s], m, decide=not report).min() for x in ('grip2', 'holder', 'tool'))),
                  ('sander', ENV, lambda m: min(least_gap(F, x, CELL[s], m, decide=not report).min() for x in ('grip2', 'holder', 'tool'))),
                  ('hoses', HOSE, lambda m: least_gap(F, 'hoses', SOLIDS, m, decide=not report).min()),
                  ('wrist', ENV + 1, lambda m: arm_gap(qs).min()))
        worst = {}
        for name, margin, measure in checks:
            worst[name] = float(measure(margin + (30.0 if report else 0.0)))
            if worst[name] < margin and not report:
                return False, worst
        return all(worst[name] >= margin for name, margin, _ in checks), worst


    def home_height_of(run, end):
        """A height (mm) from which run's first (end 0) or last (end -1) move joins home by a clear joint move at every
        sleeve: LIFT (or the run's own lift there, if lower), else that lift; None if neither clears."""
        top, k = run['entry' if end == 0 else 'exit'], 0 if end == 0 else len(run['moves']) - 1
        for h in sorted({min(LIFT, top), top}):
            if all(path_clear(joints_at(run, s, -h, k)[0], HOME, s)[0] for s in SLEEVES):
                return h
        return None


    JOINT_PARTS = ['tool frame'] + FRAMES + ['robot', 'cell', 'hull'] + CARRIED
    JOINT_RULES = ['SLEEVES', 'HOME', 'STEP', 'SLEEVE_MOVE', 'ENV', 'HOSE'] + SOLVE_RULES
    JOINT_CODE = [path_clear, joints_at, solve, uf, tz, ik_all, joint_path, fk, least_gap, arm_gap, arm, gap]
    K_HOME = context('home', JOINT_PARTS, JOINT_RULES + ['LIFT'], [home_height_of] + JOINT_CODE)


    def home_height(run, end):
        """home_height_of, a piece per presentation, contact move and lift."""
        top, j = run['entry' if end == 0 else 'exit'], run['moves'][0 if end == 0 else -1]
        return CACHE.one('home', digest(K_HOME, keys[run['key']], Q[0][j], top), lambda: home_height_of(run, end), id=(run['key'], j, end))


    stage('every run joined to home at both ends')
    for r in runs:  # every run joins home at both ends, trimmed until it does: so a way between any two always exists
        for end in (0, -1):
            h = home_height(r, end) if len(r['moves']) >= 2 else None  # trimming its start may have used the run up
            while h is None and len(r['moves']) >= 2:
                lost[r['moves'][end]] = 'joint move'
                r['moves'].pop(end)
                h = home_height(r, end) if trim(r, end) and len(r['moves']) >= 2 else None
            r['home_entry' if end == 0 else 'home_exit'] = h
    for r in [r for r in runs if len(r['moves']) < 2 or r['home_entry'] is None or r['home_exit'] is None]:
        lost.update({m: 'joint move' for m in r['moves']})
    runs = [r for r in runs if len(r['moves']) >= 2 and r['home_entry'] is not None and r['home_exit'] is not None]
    log(f'{len(runs)} runs join home at both ends')
    stage('short runs and depth-rate refusals')
    run_mm = [float(np.linalg.norm(np.diff(Q[0][r['moves']][:, :3, 3], axis=0), axis=1).sum()) for r in runs]  # TCP travel
    run_s = [float(TIME_FACTOR * time_ms[ci[r['moves'][1:]]].sum() / 1000) for r in runs]
    short = [n for n, x in enumerate(run_mm) if x < MIN_RUN]
    short_runs = {'min_run_mm': MIN_RUN, 'runs': len(short), 'moves': sum(len(runs[n]['moves']) - 1 for n in short),
                  'contact_s': sum(run_s[n] for n in short), 'of_contact_s': sum(run_s)}
    short_runs['dropped'] = short_runs['contact_s'] <= MIN_RUN_SHARE * short_runs['of_contact_s']
    if short_runs['dropped']:
        for n in short:
            lost.update({m: 'short run' for m in runs[n]['moves']})
        runs = [r for n, r in enumerate(runs) if n not in short]
    log(f'runs under {MIN_RUN:g} mm: {short_runs}')
    refused = []  # check.py's depth-rate test on each run as it stands (its own windows): a run it would refuse is dropped
    for n, r in enumerate(runs):
        j = np.array(r['moves'])
        s_mm = np.r_[0, np.cumsum(np.linalg.norm(np.diff(CONTACT[j], axis=0), axis=1))]
        t_s = np.r_[0, np.cumsum(time_ms[ci[j[1:]]] / 1000)]
        for i in range(len(j)):
            e = min(np.searchsorted(s_mm, s_mm[i] + 5.0), len(j) - 1)
            if s_mm[e] - s_mm[i] >= min(4.5, max(s_mm[-1], 2.0)) and t_s[e] > t_s[i] and \
                    abs(DEPTH[j[e]] - DEPTH[j[i]]) > DEPTH_RATE * (t_s[e] - t_s[i]):
                refused.append(n)
                lost.update({m: 'depth rate (whole run)' for m in r['moves']})
                break
    runs = [r for n, r in enumerate(runs) if n not in refused]
    log(f'{len(refused)} runs dropped whole for the depth rate')


    def lifted(theta, P, h):
        """Position P (UF7 turned theta) moved h mm straight up in WORLD (the sleeves' frames turn alike)."""
        P = P.copy()
        P[:3, 3] += uf(SLEEVES[0], theta)[:3, :3].T @ [0.0, 0.0, h]
        return P


    def route_of(a, b):
        """The joint move from run a's lift-off to run b's set-down (None: home), at every sleeve: (exit height, entry
        height, via home or not, the height over the top or 0, least distances): straight, from both at LIFT or higher,
        if one clears; else over the top, up UPS mm from both runs' highest lifts; else through home from the heights
        each run joins it at."""
        legs, top = None, 0.0
        if a and b:
            for h in sorted({LIFT, *[x for x in HEIGHTS if x > LIFT]}):
                ha, hb = min(h, a['exit']), min(h, b['entry'])
                if h > LIFT and ha < h and hb < h:
                    continue
                legs = [(joints_at(a, s, -ha, len(a['moves']) - 1)[0], joints_at(b, s, -hb, 0)[0], s) for s in SLEEVES]
                if all(path_clear(*leg)[0] for leg in legs):
                    break
                legs = None
        if legs is None and a and b:  # over the top: the air over the sander is free
            ha, hb = a['exit'], b['entry']
            for up in UPS:
                ends = [[joints_at(a, s, -ha, len(a['moves']) - 1), joints_at(a, s, -ha, len(a['moves']) - 1, up),
                         joints_at(b, s, -hb, 0, up), joints_at(b, s, -hb, 0)] for s in SLEEVES]
                if any(e[1][1] or e[2][1] for e in ends):  # a raised pose breaks a limit
                    continue
                legs = [(e[i][0], e[i + 1][0], s) for e, s in zip(ends, SLEEVES) for i in range(3)]
                if all(path_clear(*leg)[0] for leg in legs):
                    top = up
                    break
                legs = None
        via = legs is None and bool(a and b)
        if legs is None:
            ha, hb = (a['home_exit'] if a else None), (b['home_entry'] if b else None)
            legs = [(joints_at(a, s, -ha, len(a['moves']) - 1)[0], HOME, s) for s in SLEEVES if a] + \
                [(HOME, joints_at(b, s, -hb, 0)[0], s) for s in SLEEVES if b]
        worst = {}
        for leg in legs:
            worst = {k: min(v, worst.get(k, np.inf)) for k, v in path_clear(*leg, report=True)[1].items()}
        return ha, hb, via, top, worst


    K_ROUTE = context('route', JOINT_PARTS, JOINT_RULES + ['LIFT', 'HEIGHTS', 'UPS'], [route_of, lifted] + JOINT_CODE)


    def route(a, b):
        """route_of, a piece per pair of run ends: run a's presentation, last move, lift and height home, and
        run b's presentation, first move, lift and height home."""
        ends = (None if a is None else (keys[a['key']], Q[0][a['moves'][-1]], a['exit'], a['home_exit']),
                None if b is None else (keys[b['key']], Q[0][b['moves'][0]], b['entry'], b['home_entry']))
        return CACHE.one('route', digest(K_ROUTE, *ends), lambda: route_of(a, b),
                         id=(None if a is None else int(a['moves'][-1]), None if b is None else int(b['moves'][0])))


    stage('routes between runs')
    seq = [(run, route(prev, run)) for prev, run in zip([None] + runs, runs + [None])]
    log(f'{len(runs)} runs routed; {sum(w[2] for _, w in seq)} joint moves through home, {sum(w[3] > 0 for _, w in seq)} over the top')

    stage('programs and gap check')
    # --- the programs --------------------------------------------------------------------------------------------------
    cfg = lambda key: f'{"F" if keys[key][2] else "N"} U T, 0, 0, {keys[key][3]}'  # noqa: E731


    def run_frame(theta):
        """Lines that set UF7 to the drum frame turned theta deg about the sleeve, and select it."""
        return [f'  PR[{FRAME_PR}]=PR[{DRUM_PR}]'] + \
            ([f'  PR[{FRAME_PR},4]=PR[{DRUM_PR},4]{"+" if theta > 0 else "-"}{abs(theta)}'] if theta else []) + \
            [f'  UFRAME[{RUN_UF}]=PR[{FRAME_PR}]', f'  UFRAME_NUM={RUN_UF}']


    text = {}
    for version in ('force', 'plain'):
        chunks, body, points, label = [], [], [], 100
        for n, (run, (ha, hb, via, top, _)) in enumerate(seq):
            if via:
                points.append((HOME, None))
                body.append(f'J P[{len(points)}] 30% FINE')
            if top:  # straight up from the last run's lift-off, in its frame (UF7 still holds it)
                prev = seq[n - 1][0]
                points.append((lifted(keys[prev['key']][0], tz(-ha) @ Q[keys[prev['key']][1]][prev['moves'][-1]], top), cfg(prev['key'])))
                body.append(f'J P[{len(points)}] 30% FINE')
            if run is None:
                break
            theta, f, w, u = keys[run['key']]
            m = run['moves']
            if len(points) >= CHUNK:
                chunks.append((body, points))
                body, points, label = [], [], 100
            alpha = -theta
            body += [f'  !run {n + 1}: line {alpha:+d}deg{" end4end" if f else ""}'] + run_frame(theta)
            if top:
                points.append((lifted(theta, tz(-hb) @ Q[f][m[0]], top), cfg(run['key'])))
                body.append(f'J P[{len(points)}] 30% FINE')
            points.append((tz(-hb) @ Q[f][m[0]], cfg(run['key'])))
            body.append(f'J P[{len(points)}] 30% FINE')
            points.append((Q[f][m[0]], cfg(run['key'])))
            body.append(f'L P[{len(points)}] 50mm/sec FINE Offset,PR[{OFFSET_PR}]')
            if version == 'force':  # the push back on before every start: an abort in a retreat leaves R[PUSH_OFF_R] at 1
                body += [f'  IF R[{STANDOFF_R}]<>{SANDING:g},JMP LBL[{label}]', '  CALL FCNCHOFF', f'  R[{PUSH_OFF_R}]=0',
                         f'  FORCE CTRL[{SCHEDULE[0]}:] ErrorLBL[0]', f'  LBL[{label}]']
            for k in range(1, len(m)):
                points.append((Q[f][m[k]], cfg(run['key'])))
                t = TIME_FACTOR * max(int(round(time_ms[ci[m[k]]])), 1)
                if MOVE_FORM == 'msec':
                    speed = f'{t}msec'
                else:
                    speed = f'{max(np.linalg.norm(Q[f][m[k]][:3, 3] - Q[f][m[k - 1]][:3, 3]) / t * 1000, 1):.0f}mm/sec'
                body.append(f'L P[{len(points)}] {speed} CNT{END_CNT if k == len(m) - 1 else 100} Offset,PR[{OFFSET_PR}]')
            if version == 'force':
                body.append(f'  R[{PUSH_OFF_R}]=1')
            points.append((tz(-RETREAT) @ Q[f][m[-1]], cfg(run['key'])))
            body.append(f'L P[{len(points)}] {RETREAT_SPEED}mm/sec FINE Offset,PR[{OFFSET_PR}]')
            if version == 'force':
                body += [f'  IF R[{STANDOFF_R}]<>{SANDING:g},JMP LBL[{label + 1}]',
                         f'  FORCE CTRL[{SCHEDULE[1]}:] ErrorLBL[0]', f'  LBL[{label + 1}]', f'  R[{PUSH_OFF_R}]=0']
            label += 2
            exit_h = seq[n + 1][1][0] if n + 1 < len(seq) else run['exit']
            points.append((tz(-exit_h) @ Q[f][m[-1]], cfg(run['key'])))
            body.append(f'L P[{len(points)}] 100mm/sec FINE')
        chunks.append((body, points))
        names = [f'{RUN_NAME[version]}{k + 1:02d}' for k in range(len(chunks))]
        allowed = [f'  IF R[{STANDOFF_R}]>{CEILING:g},JMP LBL[99]'] + \
            ([f'  IF R[{STANDOFF_R}]={SANDING:g},JMP LBL[1]'] if version == 'force' else []) + \
            [f'  IF R[{STANDOFF_R}]<{FLOOR:g},JMP LBL[99]', '  LBL[1]']
        refuse = ['  END', '  LBL[99]', f'  MESSAGE[R{STANDOFF_R} NOT {"1 OR " if version == "force" else ""}{FLOOR:g} TO {CEILING:g} MM]']
        for name, (b, p) in zip(names, chunks):
            lines = allowed + [f'  UTOOL_NUM={PART_UT}', f'  UFRAME_NUM={RUN_UF}', f'  PR[{OFFSET_PR}]=LPOS-LPOS',
                               f'  PR[{OFFSET_PR},3]=R[{STANDOFF_R}]*(-1)'] + b + refuse
            text[name] = ls(name, f'{PROGRAM["run_comment"]}{name[-2:]}', lines, p, RUN_UF, PART_UT)
        main = [f'  !{PROGRAM["title"]}', f'  !{PROGRAM["machine"]}, {"force" if version == "force" else "no force"}',
                f'  !R[{STANDOFF_R}]: mm off the sandpaper',
                '  !1 sands, force lines on' if version == 'force' else '  !no force lines in this version',
                f'  !{FLOOR:g} to {CEILING:g}: in the air'] + \
            ([f'  !R[{PUSH_OFF_R}]: 1 = no push (retreat)'] if version == 'force' else []) + allowed + \
            [f'  UTOOL_NUM={PART_UT}', f'  UFRAME_NUM={RUN_UF}', 'J P[1] 30% FINE'] + [f'  CALL {x}' for x in names] + ['J P[1] 30% FINE'] + refuse
        text[MAIN[version]] = ls(MAIN[version], PROGRAM['main_comment'], main, [(HOME, None)], RUN_UF, PART_UT)

    if TAUGHT:  # the sleeve's frame from a frame taught on the robot, beside the one from the cell's stand-ins
        uf5_axis = pose(np.array(TAUGHT['xyzwpr'], float)) @ np.array([[1, 0, 0, TAUGHT['to_middle_mm']], [0, 1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1.0]]) @ rx(180)
    frames = {x['name']: (x['what'], uf5_axis if x.get('taught') else AXIS_FRAME[x['sleeve']]) for x in PROGRAM['frames']}
    for name, (what, T) in frames.items():
        lines = [f'  !PR[{DRUM_PR}]: {what}', '  !on the axis, X along it,', '  !Z level away from the robot',
                 f'  PR[{DRUM_PR}]=LPOS'] + [f'  PR[{DRUM_PR},{a + 1}]={v:.3f}' if v >= 0 else f'  PR[{DRUM_PR},{a + 1}]=({v:.3f})'
                                             for a, v in enumerate(xyzwpr(T))]
        lines += [f'  !UTOOL[{PART_UT}]: the grips', f'  PR[{FRAME_PR}]=LPOS'] + \
            [f'  PR[{FRAME_PR},{a + 1}]={v:.3f}' if v >= 0 else f'  PR[{FRAME_PR},{a + 1}]=({v:.3f})' for a, v in enumerate(xyzwpr(UT))] + \
            [f'  UTOOL[{PART_UT}]=PR[{FRAME_PR}]']
        text[name] = ls(name, f'{PROGRAM["frame_comment"]}{what}'[:16], lines, [], RUN_UF, PART_UT)


    # --- the gap check (step 11): stops CEILING mm off the sandpaper that show the operator where it really is ---------
    def stop_gap(F, axis):
        """The scanned grip at faceplate pose F (WORLD) against the sandpaper on the axis frame `axis` (WORLD), taken as
        a whole cylinder: its least distance (mm), and where along the axis its nearest point is (mm from the middle)."""
        T = np.linalg.inv(axis) @ F
        p = BODIES['scan']['points'] @ T[:3, :3].T + T[:3, 3]
        d = np.hypot(p[:, 1], p[:, 2]) - RADIUS
        return float(d.min()), float(p[np.argmin(d), 0])


    at = [(n, k, keys[r['key']][0], float((Q[keys[r['key']][1]][m] @ np.r_[CONTACT[m], 1])[0]))
          for n, r in enumerate(runs) for k, m in enumerate(r['moves'])]  # every position: run, move, angle, contact x
    widest = max(abs(t) for n, k, t, x in at if abs(t) <= BAND)
    order = {1: sorted((a for a in at if a[2] == 0), key=lambda a: abs(a[3])),
             2: sorted((a for a in at if abs(a[2]) == widest), key=lambda a: abs(a[3])),
             3: sorted(at, key=lambda a: a[3]), 4: sorted(at, key=lambda a: -a[3])}
    stops = []  # 1 and 2: two directions across the axis, where the scan and the model agree; 3 and 4: the ends along it
    for c, what in ((1, 'front line, middle'), (2, f'{widest} deg round, middle'), (3, 'contact end at -X'), (4, 'contact end at +X')):
        for n, k, theta, x in order[c]:
            run = runs[n]
            stop = {s: joints_at(run, s, -CEILING, k) for s in SLEEVES}
            seen = {s: stop_gap(stop[s][2], AXIS_FRAME[s]) for s in SLEEVES}
            if c <= 2 and any(abs(g - CEILING) > MATCH for g, _ in seen.values()):
                continue
            h = min(LIFT, lift_reach(run, k))  # the set-down and the joint move from home, checked as the runs' are
            if h >= LIFT_MIN and all(path_clear(joints_at(run, s, -h, k)[0], HOME, s)[0] for s in SLEEVES):
                break
        else:
            raise SystemExit(f'gap check {c}: no position qualifies')
        stops.append({'check': c, 'what': what, 'run': n + 1, 'index': k, 'plan_line': int(rows[ci[run['moves'][k]]]['line']),
                      'angle_above_level_deg': -theta, 'end_for_end': bool(keys[run['key']][1]), 'config': cfg(run['key']),
                      'contact_x_mm': round(x, 1), 'set_down_mm': h,
                      'sleeves': {s: {'scan_gap_mm': round(seen[s][0], 2), 'nearest_x_mm': round(seen[s][1], 1),
                                      'edge_mm': round(SPINDLE[s][0][2] - abs(seen[s][1]), 1),
                                      'end': 'outer' if (seen[s][1] < 0) == (OUTWARD[s] == 1) else 'motor',
                                      'push_world': np.round(uf(s, theta)[:3, 2], 4).tolist(),
                                      'joints': np.round(stop[s][0], 3).tolist()} for s in SLEEVES}})
        if TAUGHT and TS in SLEEVES:  # the same stop with the sandpaper where the taught frame puts it
            g, xn = stop_gap(stop[TS][2], uf5_axis)
            stops[-1]['sleeves'][TS][f'if_{TNAME}'] = {'scan_gap_mm': round(g, 2), 'nearest_x_mm': round(xn, 1),
                                                       'edge_mm': round(SPINDLE[TS][0][2] - abs(xn), 1)}
    correction = {}  # PR[80]'s move (WORLD X, Y, Z, mm) per mm a check measures over the sheet's number
    for s in SLEEVES:
        N = np.array([uf(s, -x['angle_above_level_deg'])[:3, 2] for x in stops[:2]]).T
        cross = N @ np.linalg.inv(N.T @ N)  # gap = model gap + push . move, for the two directions
        correction[s] = {'check 1 gap': np.round(cross[:, 0], 4).tolist(), 'check 2 gap': np.round(cross[:, 1], 4).tolist(),
                         'check 4 edge minus check 3 edge': np.round(AXIS_FRAME[s][:3, 0] / 2, 4).tolist()}
    lines, points = [f'  !{x}' for x in PROGRAM['gap_intro']] + [
                     f'  !Stops {CEILING:g} mm off the model:', '  !measure each gap (the sheet)', f'  UTOOL_NUM={PART_UT}',
                     f'  UFRAME_NUM={RUN_UF}', f'  PR[{OFFSET_PR}]=LPOS-LPOS', f'  PR[{OFFSET_PR},3]=({-CEILING:.3f})', 'J P[1] 30% FINE'], [(HOME, None)]
    for x in stops:
        run = runs[x['run'] - 1]
        m, f = run['moves'][x['index']], keys[run['key']][1]
        points += [(tz(-x['set_down_mm']) @ Q[f][m], cfg(run['key'])), (Q[f][m], cfg(run['key']))]
        lines += [f'  !Check {x["check"]}: {x["what"]}'] + run_frame(-x['angle_above_level_deg']) + \
            [f'J P[{len(points) - 1}] 30% FINE', f'L P[{len(points)}] 50mm/sec FINE Offset,PR[{OFFSET_PR}]',
             f'  MESSAGE[CHECK {x["check"]} OF {len(stops)}]', f'  MESSAGE[MODEL GAP {x["sleeves"][SLEEVES[0]]["scan_gap_mm"]:.1f}MM]',
             '  PAUSE', f'L P[{len(points) - 1}] 50mm/sec FINE', 'J P[1] 30% FINE']
    text[PROGRAM['gap']] = ls(PROGRAM['gap'], PROGRAM['gap_comment'], lines, points, RUN_UF, PART_UT)
    log('gap check: ' + '; '.join(f'{x["check"]} run {x["run"]} line {x["plan_line"]} ({x["what"]}): '
                                  + ', '.join(f'sleeve {s} gap {v["scan_gap_mm"]} edge {v["edge_mm"]}' for s, v in x['sleeves'].items())
                                  for x in stops))
    for name, t in text.items():
        open(os.path.join(out, f'{name}.LS'), 'w', newline='').write(t)
    log(f'wrote {len(text)} programs: {sorted(text)}')

    def robust(move_mm, turn_deg):
        """Contact positions (at stand-off 1, every sleeve) that no longer solve inside every limit, without margins,
        with PR[80] moved move_mm along or turned turn_deg about each of its own axes: {change: count}."""
        out = {}
        for axis in range(3):
            for sign in (1, -1):
                for what in ('move', 'turn'):
                    D = np.eye(4)
                    if what == 'move':
                        D[axis, 3] = sign * move_mm
                    else:
                        D[:3, :3] = Rotation.from_rotvec(sign * np.radians(turn_deg) * np.eye(3)[axis]).as_matrix()
                    count = 0
                    for s in SLEEVES:
                        for r in runs:
                            theta, f, w, u = keys[r['key']]
                            F = AXIS_FRAME[s] @ D @ rx(theta) @ tz(-SANDING) @ Q[f][r['moves']] @ UT_INV
                            b = solve(F, margin=0.0)[1][:, w, u + 1]
                            count += int(np.count_nonzero(b & (BIT['reach'] | BIT['joint limit'] | BIT['J2+J3'])))
                    out[f'{what} {"+" if sign > 0 else "-"}{"XYZ"[axis]}'] = count
        return out


    # --- the record ----------------------------------------------------------------------------------------------------
    # a run sands the moves after its first; the set-down to its first sands only where the plan itself comes down from
    # the air there (a 'touch' move)
    stage('the record: coverage and the program path')
    sanded_by = np.full(len(ci), -1)
    for n, r in enumerate(runs):
        sanded_by[r['moves'][1:]] = n
        if rows[ci[r['moves'][0]]]['kind'] == 'touch':
            sanded_by[r['moves'][0]] = n
        lost.setdefault(r['moves'][0], 'run start (the set-down)')
    covered = np.flatnonzero(sanded_by >= 0)
    sanded = np.bincount(sanded_by[covered], minlength=len(runs))
    lost = {j: why for j, why in lost.items() if sanded_by[j] < 0}
    reach = ok.any(0)
    assert len(covered) + len(lost) == reach.sum(), 'a reached move is neither sanded nor lost to a named reason'
    push_all = PUSH[sorted({m for r in runs for m in r['moves']})]  # every position a section passes
    push_start = PUSH[[r['moves'][0] for r in runs]]
    only = {c: int((((bits & ~np.uint32(BIT[c])) == 0).any(0) & ~reach).sum()) for c in BITS}
    path = {s: [] for s in SLEEVES}  # every position of the program in order, at stand-off 1: (pose, joints, run, kind)
    for n, (run, (ha, hb, via, top, _)) in enumerate(seq):
        if via:
            for s in SLEEVES:
                path[s].append((fk(HOME[None])[0], HOME, -1, 'home'))
        if top:
            for s in SLEEVES:
                q, _, F = joints_at(seq[n - 1][0], s, -ha, len(seq[n - 1][0]['moves']) - 1, top)
                path[s].append((F, q, n - 1, 'top'))
        if run is None:
            break
        theta, f, w, u = keys[run['key']]
        m = run['moves']
        exit_h = seq[n + 1][1][0] if n + 1 < len(seq) else run['exit']
        T = np.array(([lifted(theta, tz(-hb) @ Q[f][m[0]], top)] if top else []) + [tz(-hb) @ Q[f][m[0]]] +
                     [tz(-SANDING) @ Q[f][k] for k in m] + [tz(-SANDING - RETREAT) @ Q[f][m[-1]], tz(-exit_h) @ Q[f][m[-1]]])
        kinds = (['top'] if top else []) + ['air'] + ['contact'] * len(m) + ['retreat', 'air']
        for s in SLEEVES:
            F = uf(s, theta) @ T @ UT_INV
            q = solve(F)[0][:, w, u + 1]
            path[s] += [(F[i], q[i], n, kinds[i]) for i in range(len(T))]
    # how far behind the shaft and how high each part gets, at every position and all along every move between them, home
    # to home (measured, not boxed; the wire fence behind the sander and the overhead duct are not in the
    # scan): mm behind the sleeves' axis and above it, anywhere and over the motor (along -150 to 120, across -170 to 110)
    stage('the record: reach behind the shaft')
    to_shaft = np.linalg.inv(SHAFT)
    hulls = {name: pts[ConvexHull(pts).vertices] for name, pts in (
        ('grip', BODIES['grip2']['points']), ('holder and tool', np.vstack([BODIES['holder']['points'], BODIES['tool']['points']])),
        ('hoses', BODIES['hoses']['points']))}
    parts_named, measures = ('grip', 'holder and tool', 'hoses', 'wrist', 'forearm'), ('behind_mm', 'above_mm', 'above_over_motor_mm')


    def reach_pieces(segments):
        """Joint moves `segments` [(q0, q1)] taken as one path, every STEP mm (joint_path), in batches of 2000 poses (job
        32: one piece per joint move): each one's largest value of every measure, {(part, measure): mm}."""
        segs = [joint_path(q0, q1, STEP) for q0, q1 in segments]
        owner = np.concatenate([np.full(len(g), i) for i, g in enumerate(segs)])
        qs = np.vstack(segs)
        top = {(name, what): np.full(len(segs), -np.inf) for name in parts_named for what in measures}
        for i0 in range(0, len(qs), 2000):
            F = fk(qs[i0:i0 + 2000])
            parts = {name: (h @ F[:, :3, :3].transpose(0, 2, 1) + F[:, None, :3, 3], 0.0) for name, h in hulls.items()}
            c, r = arm(qs[i0:i0 + 2000])
            parts['wrist'], parts['forearm'] = (c[:, :2], r[:2]), (c[:, 2:], r[2:])
            for name, (p, radius) in parts.items():
                p = p @ to_shaft[:3, :3].T + to_shaft[:3, 3]
                radius = np.broadcast_to(radius, p.shape[1:2])
                over = (p[..., 0] > -150 - radius) & (p[..., 0] < 120 + radius) & (p[..., 1] > -170 - radius) & (p[..., 1] < 110 + radius)
                for what, v in (('behind_mm', -p[..., 1] + radius), ('above_mm', p[..., 2] + radius),
                                 ('above_over_motor_mm', np.where(over, p[..., 2] + radius, -np.inf))):
                    np.maximum.at(top[name, what], owner[i0:i0 + len(v)], v.max(1))
        return [{k: float(v[i]) for k, v in top.items()} for i in range(len(segs))]


    K_REACH = context('reach', ['robot', 'shaft'] + CARRIED, ['STEP'], [reach_pieces, joint_path, fk, arm])
    reach_out = {}
    for s in SLEEVES:
        waypoints = [HOME] + [x[1] for x in path[s]] + [HOME]
        named = ['home'] + [f'run {x[2] + 1}, {x[3]}' if x[2] >= 0 else 'home' for x in path[s]] + ['home']
        segments = list(zip(waypoints[:-1], waypoints[1:]))
        got = CACHE.many('reach', [digest(K_REACH, q0, q1) for q0, q1 in segments], lambda idx: reach_pieces([segments[i] for i in idx]),
                         ids=[(s, i) for i in range(len(segments))])
        best = {}  # the first joint move (in the program's order) that reaches the largest value, as the path's first pose
        for name in parts_named:
            for what in measures:
                v = np.array([g[name, what] for g in got])
                best[name, what] = (float(v.max()), named[int(np.argmax(v))]) if v.max() > -np.inf else (-np.inf, None)
        reach_out[s] = {name: {what: round(best[name, what][0], 1) if np.isfinite(best[name, what][0]) else None for what in measures}
                        | {'behind_where': best[name, 'behind_mm'][1]} for name in parts_named}
    log('reach behind the shaft (mm): ' + '; '.join(f'sleeve {s}: ' + ', '.join(f'{k} {v["behind_mm"]:.0f}' for k, v in x.items())
                                                   for s, x in reach_out.items()))
    stage('the record: joints, speeds, robustness')
    q_runs = {}  # joints at stand-off 1 of every contact position, per sleeve
    for r in runs:
        for si, s in enumerate(SLEEVES):
            q_runs.setdefault(s, []).append(j5[r['key'], r['moves'], si].astype(float))
    speed = []  # D4: joint speed each timed move asks, as a share of the top speed
    for i, r in enumerate(runs):
        dt = TIME_FACTOR * time_ms[ci[r['moves'][1:]]] / 1000
        speed += [(np.abs(np.diff(q_runs[s][i], axis=0)) / dt[:, None] / TOP_SPEED).max(1) for s in SLEEVES]
    speed = np.concatenate(speed) if speed else np.zeros(0)
    first_angle = {'touching patch': [], 'tcp': []}  # FANUC: a section's first move must not run along the push: at the
    # grip's points that touch first (what meets the sandpaper; START), and at the TCP (FANUC's words; UT8 is the part
    # frame's origin inside the grip, which swings with the grip's turn)
    for r in runs:
        f, (a, b) = keys[r['key']][1], r['moves'][:2]
        first_angle['touching patch'].append(float(FIRST_ANGLE[a]))
        first_angle['tcp'].append(float(off_push(Q[f][b][:3, 3] - Q[f][a][:3, 3])))
    alone = {}
    for j in np.where(~ok.any(0))[0]:
        singles = {int(bits[c, j]) for c in range(len(keys)) if bin(int(bits[c, j])).count('1') == 1}
        name = BITS[int(np.log2(min(singles)))] if len(singles) == 1 else ('one of several single checks' if singles else 'several checks together')
        alone[name] = alone.get(name, 0) + 1
    programmed_steps = [j for r in runs for j in r['moves'][:-1]]
    lost_counts = {}
    for j, why in lost.items():
        lost_counts[why] = lost_counts.get(why, 0) + 1
    band_of = lambda r: 'front' if keys[r['key']][0] == 0 else ('band' if abs(keys[r['key']][0]) <= BAND else 'outside')  # noqa: E731
    shares = {k: int(sum(sanded[n] for n, r in enumerate(runs) if band_of(r) == k)) for k in ('front', 'band', 'outside')}
    record = {
        'margins': {'joint_deg': MARGIN, 'singular_deg': SING, 'axis_min_mm': AXIS_MIN, 'j5_tool_deg': J5_TOOL,
                    'gaps_mm': GAPS, 'brush_mm': BRUSH, 'cell_mm': ENV, 'hoses_mm': HOSE, 'arm_mm': ENV + 1,
                    'sleeve_move_mm': SLEEVE_MOVE, 'travel_mm': TRAVEL, 'b_gap_mm': B_GAP, 'step_mm': STEP,
                    'approach_mm': APPROACH, 'first_deg': FIRST, 'step_deg': STEP_DEG, 'dig_mm': DIG,
                    'max_turn_deg': MAX_TURN},
        'register': {'standoff_r': STANDOFF_R, 'sanding': SANDING, 'floor': FLOOR, 'ceiling': CEILING, 'uf': RUN_UF,
                     'ut': PART_UT, 'schedule': SCHEDULE, 'drum_pr': DRUM_PR, 'frame_pr': FRAME_PR, 'offset_pr': OFFSET_PR,
                     'push_off_r': PUSH_OFF_R},
        'run_end': {'retreat_mm': RETREAT, 'retreat_mm_s': RETREAT_SPEED, 'last_move': f'CNT{END_CNT}'}, 'short_runs': short_runs,
        'plan': PLAN, 'sleeves': SLEEVES, 'band_deg': BAND, 'b_gap_mm': B_GAP,
        'move_form': MOVE_FORM, 'floor_mm': FLOOR, 'programs': sorted(text),
        'contact_moves': len(ci), 'contact_moves_programmed': len(covered),
        'contact_time_s': {'plan': float(time_ms[ci].sum() / 1000), 'programmed': float(TIME_FACTOR * time_ms[ci[covered]].sum() / 1000)},
        'time_factor': TIME_FACTOR,
        'runs': len(runs), 'through_home': int(sum(w[2] for _, w in seq)), 'over_the_top': int(sum(w[3] > 0 for _, w in seq)),
        'depth_rate': {'mm_s': DEPTH_RATE, 'moves_in_fast_stretches': int(fast.sum()), 'runs_dropped_whole': len(refused)},
        'reach_out': reach_out,
        'straight_moves': {'poses_between': N_SAMPLES, 'steps': len(STEPS),
                           'steps_failing_at_the_sleeves': {f'flip {f}': int(np.count_nonzero(v)) for f, v in step_bits.items()},
                           'steps_failing_at_their_presentation': len(broken - turned),
                           'steps_turning_over_max_turn': int(np.count_nonzero(TURN > MAX_TURN)),
                           'programmed_largest_turn_deg': float(TURN[programmed_steps].max(initial=0)),
                           'bridges_programmed': int(sum(rows[ci[j + 1]]['kind'] == 'bridge' for j in programmed_steps)),
                           'bridges_in_plan': int((kind == 'bridge').sum())},
        'shares_moves': shares, 'largest_angle_deg': max((abs(keys[r['key']][0]) for r in runs), default=0),
        'no_presentation_reaches': alone, 'lost_after_reach': lost_counts,
        'moves_only_this_check_takes': only,
        'push_travel_cost_moves': int(((bits_one == 0).any(0) & ~reach).sum()),
        'push_to_contact_mm': {'programmed_largest': float(push_all.max()), 'programmed_p99': float(np.percentile(push_all, 99)),
                               'run_start_largest': float(push_start.max()), 'run_starts_over_5mm': int((push_start > 5).sum()),
                               'already_touching_at_stand_off': int((push_all < 0).sum())},
        'joint_speed': {'moves': int(len(speed)), 'over_top_speed': int((speed > 1).sum()), 'largest_share': float(speed.max(initial=0))},
        'robustness': {'10 mm, 1 deg': robust(10.0, 1.0), '20 mm, 2 deg': robust(20.0, 2.0)},
        **({f'{TNAME}_against_scan': {'mm': float(np.linalg.norm(uf5_axis[:3, 3] - AXIS_FRAME[TS][:3, 3])),
                                      'deg': float(np.degrees(np.linalg.norm(Rotation.from_matrix(uf5_axis[:3, :3].T @ AXIS_FRAME[TS][:3, :3]).as_rotvec())))}}
           if TAUGHT else {}),
        'first_move_from_push_deg': {k: {'least': min(v, default=None), 'under_30': int(sum(a < 30 for a in v))} for k, v in first_angle.items()},
        'gap_check': stops, 'gap_check_correction': correction, 'gap_check_match_mm': MATCH,
        'joint_sweep_deg': {s: {f'J{a + 1}': [float(np.concatenate(v)[:, a].min()), float(np.concatenate(v)[:, a].max())]
                                for a in range(6)} for s, v in q_runs.items()},
        'run_list': [{'run': n + 1, 'angle_above_level_deg': -keys[r['key']][0], 'end_for_end': bool(keys[r['key']][1]),
                      'config': cfg(r['key']), 'first_line': int(rows[ci[r['moves'][0]]]['line']),
                      'last_line': int(rows[ci[r['moves'][-1]]]['line']), 'moves': int(sanded[n]),
                      'set_down_mm': w[1], 'via_home': w[2], 'over_the_top_mm': w[3],
                      'joint_move_least_mm': {k: round(float(v), 1) for k, v in w[4].items()}}
                     for n, (r, w) in enumerate((r, w) for r, w in seq if r is not None)],
    }
    if plan_lines:  # a slice, for the checker's tests
        record['plan_lines'] = plan_lines
    json.dump(record, open(os.path.join(out, 'build.json'), 'w'), indent=1, default=float)
    np.savez_compressed(os.path.join(out, 'build.npz'), keys=np.array(keys), ci=ci, bits=bits, bits_one=bits_one,
                        run_key=np.array([r['key'] for r in runs]), run_first=np.array([r['moves'][0] for r in runs]),
                        run_last=np.array([r['moves'][-1] for r in runs]), sanded_by=sanded_by, push_to_contact=PUSH,
                        lost_move=np.array(sorted(lost), int), lost_why=np.array([lost[j] for j in sorted(lost)]),
                        path_run=np.array([x[2] for x in path[SLEEVES[0]]]), path_kind=np.array([x[3] for x in path[SLEEVES[0]]]),
                        **{f'path_pose_{s}': np.array([x[0] for x in path[s]]) for s in SLEEVES},
                        **{f'path_joints_{s}': np.array([x[1] for x in path[s]]) for s in SLEEVES})
    log(f'{len(covered)} of {len(ci)} contact moves programmed in {len(runs)} runs; shares {shares}; '
        f'lost: {lost_counts}; no presentation: {alone}')
    pieces_used = CACHE.report()
    json.dump({'cache': CACHE.folder if CACHE.on else None, 'pieces': pieces_used, 'size': CACHE.size()},
              open(os.path.join(out, 'cache.json'), 'w'), indent=1)
    json.dump(CACHE.manifest, open(os.path.join(out, 'pieces.json'), 'w'), default=int)
    stage.write(os.path.join(out, 'timing.json'), script='build.py', args=ARGV, cache=pieces_used)

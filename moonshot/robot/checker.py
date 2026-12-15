"""Read a build's programs back and check them on their own terms, independent of the builder's bookkeeping.

The programs are run here from their text alone, as the controller would run them (a frame program sets the drum
position register and the tool frame; each run sets its user frame from that register with its W turn; Offset follows
the stand-off register), every position is solved on its own CONFIG, and these are checked:
- the text: the plain version holds no FORCE line and no FCNCH call and the same positions as the contouring
  version; every position's UF and UT are the ones in force where it is used; in the contouring version each section
  begins after a FINE move, FCNCHOFF and the push-off register = 0, with UFRAME_NUM and UTOOL_NUM equal to its
  schedule's, holds nothing but motion and that register before its end line (FORC-296), ends with its last contact
  move on CNT, the push off and a FINE stop the build's retreat back along the push, and moves first across the push
  direction; the stand-off register is refused outside the sanding stand-off (contouring version only) and the floor
  to the ceiling;
- at stand-offs 0, sanding, floor and ceiling at every sleeve: every position solves inside the limits by the
  builder's margins; inside sections, every contact position over the push travel keeps FORC-199's, FORC-201's and
  the limits' margins and, pushed past the planned contact, the clearances; for information, the same over the travel
  the proposed push distance limit allows, clearances per mm; every position keeps the clearances; the scanned part
  keeps its gap from the sleeve at each run's ends and along its set-down and lift-off, and at the stand-offs without
  force everywhere; every joint move keeps its distances every few mm of tool motion; the upper arm, which the builder
  leaves out, as a GUESS;
- the joints at the sanding stand-off against the builder's own (build.npz), and how many positions the taught frame's
  program would leave without a solution;
- the gap check as the programs are, at its own stand-off, and its stops measured again for the run sheet;
- how fast the real part's depth under the model changes along the push in the programmed moves, at the plan's speed:
  faster than FANUC's 10 mm/s of Pushing Dir. Velocity, either way, fails.
Writes check.json; returns the number of checks that fail.

The cache's pieces are each run path's measurements: for every expensive measure (clearances, gaps) the rows of one
run's path are one piece, under the hash of those rows' own inputs and of the bodies, the cell, the margins and the
code. Everything else, the verdicts included, is worked out each time.

Moved from the sanding builder's check.py (with its cache): the body below is that script's, with its
numbers read from the settings files and the build's record; the checks and their arithmetic are unchanged.
"""
import csv
import json
import os
import re
import time

import numpy as np
import trimesh
from scipy.spatial.transform import Rotation

from . import settings as settings_
from .cache import Store, digest
from .kinematics import Robot, pose, straight
from .ls import positions
from .scene import Scene
from .timing import Stages


def check(folder, robot_file, cell_file, part_file, sleeves=None, cache=None, along_only=False, argv=None):
    """Check the build in `folder` against the robot, cell and part settings: writes check.json (or along.json with
    along_only) and returns the number of checks that fail. cache: the cache folder, or False for none (default:
    folder/../cache)."""
    T_START = time.time()  # the clock starts before the bodies load
    ARGV = list(argv or [])
    robot, cell, part = (settings_.load(f, k) for f, k in ((robot_file, 'robot'), (cell_file, 'cell'), (part_file, 'part')))
    SETTINGS = [s['_hash'] for s in (robot, cell, part)]  # every cached piece's key holds the settings' content
    R = Robot(robot)
    A1, A2, D6, HI, J23, LO, fk, ik_all = R.A1, R.A2, R.D6, R.HI, R.J23, R.LO, R.fk, R.ik_all
    scene = Scene(R, cell, part)
    AXIS, MIDDLE, SOLIDS, SPINDLE, gap = scene.AXIS, scene.MIDDLE, scene.SOLIDS, scene.SPINDLE, scene.gap
    BODIES, arm, depth_at, joint_path, least_gap = scene.BODIES, scene.arm, scene.depth_at, scene.joint_path, scene.least_gap
    stage = Stages(T_START)
    stage('load: the programs and the bodies')

    PROGRAM, CHK = cell['program'], cell['check']
    MAIN, RUN_NAME, GAPP = PROGRAM['main'], PROGRAM['run_prefix'], PROGRAM['gap']
    FRAME_OF = {x['sleeve']: x['name'] for x in PROGRAM['frames'] if not x.get('taught')}  # sleeve -> its frame program
    TAUGHT = cell['frames'].get('taught')
    TS, TNAME = (TAUGHT['sleeve'], TAUGHT.get('name', 'uf5')) if TAUGHT else (None, 'taught')
    TAUGHT_PROGRAM = next((x['name'] for x in PROGRAM['frames'] if x.get('taught')), None)
    ALONG_ONLY = along_only  # only the straight moves between positions
    CACHE = Store(os.path.join(os.path.dirname(os.path.abspath(folder)), 'cache') if cache is None else cache or '', on=cache is not False)
    SLEEVES = tuple(int(s) for s in (sleeves or cell['rules']['sleeves']))
    record = json.load(open(os.path.join(folder, 'build.json')))
    M, REG, RETREAT = record['margins'], record['register'], record['run_end']['retreat_mm']
    STEP_DEG = M.get('step_deg', 1.0)  # an older record has neither: the same 1 deg, and the brushing margin
    DIG = M.get('dig_mm', M['brush_mm'])
    STANDOFFS = ((0.0, REG['sanding']), (REG['sanding'], REG['sanding']), (REG['floor'], REG['floor']),
                 (REG['ceiling'], REG['ceiling']))  # (where the positions are, what the stand-off register holds)
    RUNS = [(MAIN['force'] if r == REG['sanding'] else MAIN['plain'], x, r) for x, r in STANDOFFS] + \
        [(GAPP, REG['ceiling'], REG['ceiling'])]  # the gap check holds its own stand-off
    READING, RESEAT = CHK['reading_mm'], CHK['reseat_mm']  # GUESSES (mm): reading the gap check, the part re-seated in its holder
    FIRST_FORCE, BAG = CHK['first_force_n'], CHK['bag_n_mm']  # N: the first Contouring Force; N/mm: a sanding bag's give
    GIVE = FIRST_FORCE / BAG  # pressed into a bag, the part travels this much further for the same force
    LARGEST = record['push_to_contact_mm']['programmed_largest']  # the largest push from the taught path to the scanned part
    PUSH_LIMIT = float(np.ceil(LARGEST + GIVE + READING + RESEAT))  # mm: the proposed push distance limit (FORC-283)
    FRAME_DOUBT = record[f'{TNAME}_against_scan']['mm'] if TAUGHT else 0.0  # the taught frame against the cell's
    PUSH_LIMIT_D6 = float(np.ceil(LARGEST + FRAME_DOUBT + GIVE + READING + RESEAT))  # with that frame doubt
    UPPER_ARM = R.UPPER_ARM  # GUESS (mm): the upper arm's radius round the line from J2 to J3
    TOUCHING = CHK['touching_mm']  # mm: the part's points this near to touching first count as its touching points
    NAMES = {s['name']: s for s in SOLIDS}
    OWN = {s: [x for x in SOLIDS if x['object'] in (f'sandpaper {s}', f'spindle {s}')] for s in SLEEVES}
    CELL = {s: [x for x in SOLIDS if x not in OWN[s]] for s in SLEEVES}
    SLEEVE = {s: [NAMES[f'sandpaper {s}'], NAMES[f'drum end and groove {s}']] for s in SLEEVES}

    PROGRAMS = {}
    for file in sorted(os.listdir(folder)):
        if file.endswith('.LS'):
            text = open(os.path.join(folder, file), newline='').read()
            lines = [re.sub(r'^\s*\d+:', '', x).rstrip(' ;\r').strip()
                     for x in text.split('/MN')[1].split('/POS')[0].splitlines() if re.match(r'\s*\d+:', x)]
            frames = {int(m[1]): (int(m[2]), int(m[3])) for m in re.finditer(r'P\[(\d+)\]\{\s*GP1:\s*UF : (\d+), UT : (\d+)', text)}
            PROGRAMS[file[:-3]] = (lines, positions(text), frames, text)


    def execute(main, standoff, frame_program, at=None):
        """Run `main` at R[80] = standoff after `frame_program`, as the controller would: the motions made (dicts),
        what was printed, and every breach of the text checks met on the way. With `at`, the offset is computed from
        `at` instead of R[80] (the positions at another stand-off, the logic unchanged)."""
        reg, pr, uframe, utool = {REG['standoff_r']: float(standoff)}, {}, {0: np.eye(4)}, {}
        st = {'uf': 0, 'ut': 0, 'section': False, 'fcnchoff': False, 'prev': None, 'group': 0}
        push_off = f'R[{REG["push_off_r"]}]'
        motions, printed, breaches = [], [], []

        def go(name):
            """Run program `name` to its END or its last line."""
            lines, pos, pframes, _ = PROGRAMS[name]
            labels = {x: k for k, x in enumerate(lines) if re.fullmatch(r'LBL\[\d+\]', x)}
            k = 0
            while k < len(lines):
                line, k = lines[k], k + 1
                where = f'{name} line {k}'
                if line.startswith('!') or line in labels:
                    if g := re.match(r'!(run|Check) (\d+):', line):  # the run (or gap check stop) its motions belong to
                        st['group'] = int(g[2]) + (1000 if g[1] == 'Check' else 0)
                    continue
                if line == 'END':
                    return
                if st['section'] and not re.match(r'(J|L) P\[|IF |FORCE CTRL|' + re.escape(push_off + '='), line):
                    breaches.append(f'{where}: "{line}" inside a contouring section (FORC-296)')
                prev, st['prev'] = st['prev'], line
                if m := re.fullmatch(r'IF R\[(\d+)\](<>|>|<|=)(-?[\d.]+),JMP (LBL\[\d+\])', line):
                    v, x = reg[int(m[1])], float(m[3])
                    if {'<>': v != x, '>': v > x, '<': v < x, '=': v == x}[m[2]]:
                        k = labels[m[4]]
                elif m := re.fullmatch(r'MESSAGE\[(.*)\]', line):
                    printed.append(m[1])
                elif m := re.fullmatch(r'CALL (\w+)', line):
                    if m[1] == 'FCNCHOFF':
                        st['fcnchoff'] = True
                    else:
                        go(m[1])
                elif m := re.fullmatch(r'(UTOOL|UFRAME)_NUM=(\d+)', line):
                    st['ut' if m[1] == 'UTOOL' else 'uf'] = int(m[2])
                elif m := re.fullmatch(r'PR\[(\d+)\]=PR\[(\d+)\]', line):
                    pr[int(m[1])] = pr[int(m[2])].copy()
                elif m := re.fullmatch(r'PR\[(\d+),4\]=PR\[(\d+),4\]([+-])([\d.]+)', line):
                    pr[int(m[1])][3] = pr[int(m[2])][3] + float(m[3] + m[4])
                    if abs(pr[int(m[1])][3]) > 180:
                        breaches.append(f'{where}: W of PR[{m[1]}] beyond 180 deg')
                elif m := re.fullmatch(r'PR\[(\d+)\]=LPOS(-LPOS)?', line):
                    pr[int(m[1])] = np.zeros(6)
                elif m := re.fullmatch(r'PR\[(\d+),(\d)\]=\(?(-?[\d.]+)\)?', line):
                    pr[int(m[1])][int(m[2]) - 1] = float(m[3])
                elif m := re.fullmatch(r'PR\[(\d+),(\d)\]=R\[(\d+)\]\*\(-1\)', line):
                    pr[int(m[1])][int(m[2]) - 1] = -(reg[int(m[3])] if at is None else at)
                elif m := re.fullmatch(r'(UFRAME|UTOOL)\[(\d+)\]=PR\[(\d+)\]', line):
                    (uframe if m[1] == 'UFRAME' else utool)[int(m[2])] = pose(pr[int(m[3])])
                elif m := re.fullmatch(r'FORCE CTRL\[(\d+):\] ErrorLBL\[0\]', line):
                    last = motions[-1] if motions else None
                    if last is None or not last['fine']:
                        breaches.append(f'{where}: FORCE CTRL[{m[1]}] not after a FINE move')
                    if int(m[1]) == REG['schedule'][0]:
                        if st['section'] or not st['fcnchoff']:
                            breaches.append(f'{where}: section start without FCNCHOFF before it, or inside a section')
                        if prev != push_off + '=0':
                            breaches.append(f'{where}: section start not right after {push_off}=0 (the push back on)')
                        if (st['uf'], st['ut']) != (REG['uf'], REG['ut']) or st['ut'] == 0:
                            breaches.append(f'{where}: UF {st["uf"]} / UT {st["ut"]} against the schedule\'s {REG["uf"]} / {REG["ut"]}')
                        st['section'], st['fcnchoff'], st['start'] = True, False, len(motions)
                    elif int(m[1]) == REG['schedule'][1]:
                        if not st['section']:
                            breaches.append(f'{where}: section end without a start')
                        a, b = motions[-2], motions[-1]  # the last contact move and the retreat
                        if reg.get(REG['push_off_r']) != 1 or a['fine'] or not (a['offset'] and b['offset']) or \
                                np.linalg.norm(b['tcp'] - a['tcp'] + RETREAT * b['push']) > 0.01:
                            breaches.append(f'{where}: the section does not end on a CNT move, {push_off}=1 and a FINE stop '
                                            f'{RETREAT:g} mm back along the push')
                        st['section'] = False
                        motions[st['start'] - 1]['starts'] = True
                        for x in motions[st['start']:]:
                            x['section'] = True
                    else:
                        breaches.append(f'{where}: FORCE CTRL[{m[1]}] is not one of the schedules')
                elif m := re.fullmatch(r'(J|L) P\[(\d+)\] (\S+) (FINE|CNT\d+)( Offset,PR\[(\d+)\])?', line):
                    p, config = pos[int(m[2])]
                    if pframes[int(m[2])] != (st['uf'], st['ut']):  # joint positions too: no manual says they are exempt
                        breaches.append(f'{where}: P[{m[2]}] is recorded in UF/UT {pframes[int(m[2])]}, used in {(st["uf"], st["ut"])}')
                    if config is None:
                        F, offset, tcp, W, ut = fk(p[None])[0], None, None, None, None
                    else:
                        T = pose(p)
                        if m[6]:
                            T[:3, 3] += pr[int(m[6])][:3]
                        W, ut = uframe[st['uf']] @ T, utool[st['ut']]  # the TCP's frame in WORLD, the tool frame
                        F = W @ np.linalg.inv(ut)
                        offset, tcp = uframe[st['uf']][:3, 2], W[:3, 3]
                    motions.append({'where': where, 'move': m[1], 'F': F, 'W': W, 'UT': ut, 'tcp': tcp, 'config': config,
                                    'joints': None if config else p,
                                    'fine': m[4] == 'FINE', 'speed': m[3], 'offset': bool(m[6]), 'push': offset,
                                    'section': False, 'starts': False, 'run': name, 'group': st['group']})
                elif m := re.fullmatch(r'R\[(\d+)\]=(-?[\d.]+)', line):
                    reg[int(m[1])] = float(m[2])
                elif line == 'PAUSE':
                    printed.append(line)
                elif line:
                    raise SystemExit(f'{where}: "{line}" is not understood here')
            return

        go(frame_program)
        go(main)
        return motions, printed, breaches


    def solve(F, configs):
        """Joints (n, 6) of faceplate poses F (n, 4, 4) on their FANUC configurations ('N U T, 0, 0, -1'), inside the
        joint limits and the J2 + J3 rule; NaN where none."""
        J, up = ik_all(F)
        want = np.array([[c[0] == 'F', c[2] == 'U', c[4] == 'B', int(c.split(',')[-1])] for c in configs])
        out = np.full((len(F), 6), np.nan)
        for b in range(8):
            for t3 in (-1, 0, 1):
                for t6 in (-1, 0, 1):
                    q = J[:, b] + 360.0 * np.array([0, 0, t3, 0, 0, t6])
                    good = np.all((LO <= q) & (q <= HI), 1) & (J23[0] <= q[:, 1] + q[:, 2]) & (q[:, 1] + q[:, 2] <= J23[1])
                    good &= ((q[:, 4] >= 0) == want[:, 0]) & (up[:, b] == want[:, 1]) & ((b >= 4) == want[:, 2])
                    good &= (np.floor((q[:, 5] + 180) / 360) == want[:, 3]) & np.isnan(out[:, 0])
                    out[good] = q[good]
        return out


    def margins(q, F):
        """For joints q (n, 6) at faceplate poses F: the least distance (deg) to any limit or the J2 + J3 rule, to
        J5_TOOL, and to FORC-199's poses (J5 = 0, J3 + J5 = 90), and the wrist centre's distance from J1's axis (mm)."""
        limit = np.minimum(np.min(np.minimum(q - LO, HI - q), 1), np.minimum(q[:, 1] + q[:, 2] - J23[0], J23[1] - q[:, 1] - q[:, 2]))
        wrist = F[:, :3, 3] - D6 * F[:, :3, 2]
        return {'limits': limit, 'tool fold': M['j5_tool_deg'] - np.abs(q[:, 4]),
                'FORC-199 J5': np.abs(q[:, 4]), 'FORC-199 J3+J5': np.abs((q[:, 2] + q[:, 4] - 90 + 180) % 360 - 180),
                'FORC-201': np.hypot(wrist[:, 0], wrist[:, 1])}


    def upper_arm(q):
        """Least distance (mm) of the upper arm (a GUESS: UPPER_ARM round the line from J2 to J3) to the sander."""
        s = np.linspace(0, 1, 12)
        q1, q2 = np.radians(q[:, 0]), np.radians(q[:, 1])
        radial = A1 + A2 * np.sin(q2)[:, None] * s
        up = A2 * np.cos(q2)[:, None] * s
        pts = np.stack([radial * np.cos(q1)[:, None], radial * np.sin(q1)[:, None], up], -1)
        return gap(pts.reshape(-1, 3)).min(0).reshape(len(q), -1).min(1) - UPPER_ARM


    def clearances(F, q, s, own=True):
        """Least distances (mm) at faceplate poses F (joints q) at sleeve s, each against its margin: {name: (values, margin)}."""
        out = {}
        if own:
            for body, gaps in (('grip', M['gaps_mm']['grip']), ('holder', M['gaps_mm']['stack']), ('tool', M['gaps_mm']['stack'])):
                for g in sorted(set(gaps.values())):
                    parts = [NAMES[f'{n} {s}'] for n, v in gaps.items() if v == g]
                    out[f'{body} to spindle ({g:g} mm parts)'] = (least_gap(F, body, parts, g + 10), g)
        out['grip, holder, tool to the cell'] = (np.min([least_gap(F, b, CELL[s], M['cell_mm'] + 10) for b in ('grip2', 'holder', 'tool')], 0), M['cell_mm'])
        out['hoses to the sander'] = (least_gap(F, 'hoses', SOLIDS, M['hoses_mm'] + 10), M['hoses_mm'])
        c, r = arm(q)
        out['wrist and forearm to the sander'] = ((gap(c.reshape(-1, 3)).min(0).reshape(len(q), -1) - r).min(1), M['arm_mm'])
        out['upper arm to the sander (GUESS)'] = (upper_arm(q), M['cell_mm'])
        return out


    K_CHECK = digest('check', SETTINGS, M, UPPER_ARM, {b: BODIES[b] for b in BODIES}, SOLIDS, SLEEVES,
                     [clearances, upper_arm, least_gap, gap, arm, fk])


    def by_run(name, fn, arrays, groups, *static):
        """fn(*arrays) (rows first; an array (n,) or {check: (values (n,), margin)}) from the cache, one piece per
        run: the rows of each run (groups: its label per row) under the hash of those rows' inputs, `static` (what fn
        holds fixed: the sleeve, a body, the stand-ins) and the checker's context. The rows of every run not seen
        before are computed together, in their own order, as the checker without a cache computes them all."""
        groups = np.asarray(groups)
        if not len(groups):
            return fn(*arrays)
        labels = list(dict.fromkeys(groups.tolist()))
        rows = {g: np.flatnonzero(groups == g) for g in labels}
        keys = [digest(K_CHECK, name, static, [None if a is None else a[rows[g]] for a in arrays]) for g in labels]

        def compute(missing):
            at = np.sort(np.concatenate([rows[labels[i]] for i in missing]))
            got = fn(*[None if a is None else a[at] for a in arrays])
            pick = lambda v, g: v[np.searchsorted(at, rows[g])]  # noqa: E731
            if isinstance(got, dict):
                return [{k: (pick(v, labels[i]), m) for k, (v, m) in got.items()} for i in missing]
            return [pick(got, labels[i]) for i in missing]
        pieces = CACHE.many('check ' + name, keys, compute, ids=[(name, str(static[:1]), g) for g in labels])
        if isinstance(pieces[0], dict):
            out = {}
            for k in pieces[0]:
                values = np.empty(len(groups), pieces[0][k][0].dtype)
                for g, piece in zip(labels, pieces):
                    values[rows[g]] = piece[k][0]
                out[k] = (values, pieces[0][k][1])
            return out
        values = np.empty(len(groups), pieces[0].dtype)
        for g, piece in zip(labels, pieces):
            values[rows[g]] = piece
        return values


    results, least, failures = {}, {}, []


    def note(name, values, margin, where):
        """Record a check: its least value against its margin; a failure names the first place it fails."""
        values = np.asarray(values, float)
        bad = ~(values >= margin - 1e-6)  # the builder's closed forms and these gaps round differently
        least[name] = min(least.get(name, np.inf), float(np.nanmin(values)) if len(values) else np.inf)
        results.setdefault(name, {'margin': margin, 'checked': 0, 'failed': 0})
        results[name]['checked'] += int(len(values))
        results[name]['failed'] += int(bad.sum())
        if bad.any():
            failures.append(f'{name}: {values[np.argmax(bad)]:.2f} against {margin} at {where[int(np.argmax(bad))]}')


    along_moves = {}  # straight moves that fail between their positions: where -> turn, length, the checks failed
    MODELS = ('one axis', 'Z swung')  # arm.straight's two ways of turning the tool, its two halves
    TURN_LISTED = 0.0 if ALONG_ONLY else CHK['turn_listed_deg']  # deg: moves turning this much are listed whatever they keep
    NEAR = CHK['near_mm']  # mm: a move with an end this near the sandpaper or the sander (the largest turn there)
    by_model = {}  # check -> {model: least} over every straight move
    listed_moves = {}  # where -> turn, length, the ends' distance from the sander, and each check's least per model
    largest_near = {}  # sleeve and stand-off -> the largest turn of a straight move with an end within NEAR


    def along_note(name, values, margin, owner, which, motions, label, ends=None, check=True):
        """note() for poses between positions, each on the straight move to motions[owner], turned the `which` way of
        MODELS; the least per model, the moves of listed_moves, and a failing move with its turn and length and whether
        its two positions pass the same check (ends: the check's values at every motion; None: they pass by definition).
        With check False only measured (information)."""
        values = np.asarray(values, float)
        if check:
            note('along straight moves: ' + name, values, margin, [f'{label}, the straight move to {motions[k]["where"]}' for k in owner])
        for m, model in enumerate(MODELS):
            if (which == m).any():
                by_model.setdefault(name, {'margin': margin})[model] = min(by_model.get(name, {}).get(model, np.inf),
                                                                           round(float(np.nanmin(values[which == m])), 2))
        for k in np.unique(owner):
            key = f'{label}, {motions[k]["where"]}'
            if key in listed_moves:
                for m, model in enumerate(MODELS):
                    sel = (owner == k) & (which == m)
                    if sel.any():
                        listed_moves[key]['by_model'].setdefault(model, {})[name] = [round(float(np.nanmin(values[sel])), 2), margin]
        bad = ~(values >= margin - 1e-6) if check else np.zeros(len(values), bool)
        for k in np.unique(owner[bad]):
            x, y = motions[k - 1], motions[k]
            rec = along_moves.setdefault(f'{label}, {y["where"]}', {'turn_deg': round(turn_of(x, y), 1), 'checks': {},
                                                                    'length_mm': round(float(np.linalg.norm(y['tcp'] - x['tcp'])), 1)})
            rec['checks'][name] = {'least': round(float(np.nanmin(values[owner == k])), 2), 'margin': margin,
                                   'by_model': {model: round(float(np.nanmin(values[(owner == k) & (which == m)])), 2)
                                                for m, model in enumerate(MODELS) if ((owner == k) & (which == m)).any()},
                                   'ends_pass': True if ends is None else bool(min(ends[k - 1], ends[k]) >= margin - 1e-6)}


    def turn_of(x, y):
        """The turn (deg) of the straight move from motion x to motion y."""
        return float(np.degrees(np.linalg.norm(Rotation.from_matrix(x['W'][:3, :3].T @ y['W'][:3, :3]).as_rotvec())))


    def along(motions, q, s, standoff, label, solves, mg, at_positions):
        """Every straight move between its positions (Moonshot's bridge moves turn the grip up to 176 deg
        in one move), at poses step_mm and STEP_DEG apart on the controller's path, turned both ways of arm.straight:
        every check made at the positions, the singular poses inside sections, and at the sanding stand-off the model
        grip no more than DIG nearer the sleeve than at the move's ends; at the stand-offs without force, amendment B.
        Moves turning TURN_LISTED or more are listed with every check's least per model, and the model grip's distance
        from the sleeve."""
        F = np.array([x['F'] for x in motions])
        near = np.full(len(motions), np.inf)
        cart = [k for k, x in enumerate(motions) if x['config']]
        group = np.array([x['group'] for x in motions])
        near[cart] = np.min([by_run('least gap', lambda F_: least_gap(F_, b, SOLIDS, NEAR), [F[cart]], group[cart], b, 'all', NEAR)
                             for b in ('grip', 'holder', 'tool')], 0)
        AF, cfg, owner, which = [], [], [], []
        for k in range(1, len(motions)):
            x, y = motions[k - 1], motions[k]
            if y['move'] == 'L' and x['config'] and y['config']:
                turn = turn_of(x, y)
                if min(near[k - 1], near[k]) <= NEAR and turn > largest_near.get(label, (-1.0,))[0]:
                    largest_near[label] = (round(turn, 1), y['where'])
                if turn >= TURN_LISTED:
                    listed_moves[f'{label}, {y["where"]}'] = {'turn_deg': round(turn, 1), 'by_model': {},
                                                              'length_mm': round(float(np.linalg.norm(y['tcp'] - x['tcp'])), 1),
                                                              'ends_from_sander_mm': round(float(min(near[k - 1], near[k])), 1)}
                P = straight(x['W'], y['W'], M['step_mm'], STEP_DEG)
                AF += [T @ np.linalg.inv(y['UT']) for T in P]
                cfg += [y['config']] * len(P)
                owner += [k] * len(P)
                which += [0] * (len(P) // 2) + [1] * (len(P) // 2)
        if not AF:
            return
        AF, owner, which = np.array(AF), np.array(owner), np.array(which)
        Aq = solve(AF, cfg)
        along_note('solves on its CONFIG', np.where(np.isnan(Aq[:, 0]), -1.0, 1.0), 0.0, owner, which, motions, label, solves)
        Aq = np.nan_to_num(Aq)
        am = margins(Aq, AF)
        along_note('joint limits and J2+J3', am['limits'], M['joint_deg'], owner, which, motions, label, mg['limits'])
        along_note('tool fold (J5)', am['tool fold'], M['joint_deg'], owner, which, motions, label, mg['tool fold'])
        for name, (values, margin) in by_run('clearances', lambda F_, q_: clearances(F_, q_, s), [AF, Aq], group[owner], s, True).items():
            along_note(name, values, margin, owner, which, motions, label, at_positions[name][0])
        both = np.array([motions[k - 1]['offset'] and motions[k]['offset'] for k in owner])  # contact moves
        if standoff == REG['sanding']:
            inside = np.array([motions[k]['section'] for k in owner])
            if inside.any():
                for name, key, margin in (('FORC-199 J5 = 0', 'FORC-199 J5', M['singular_deg']),
                                          ('FORC-199 J3 + J5 = 90', 'FORC-199 J3+J5', M['singular_deg']),
                                          ('FORC-201 wrist over J1', 'FORC-201', M['axis_min_mm'])):
                    along_note(name, am[key][inside], margin, owner[inside], which[inside], motions, label, mg[key])
            if both.any():
                ends = by_run('least gap', lambda F_: least_gap(F_, 'grip', SLEEVE[s], 10.0), [F], group, 'grip', s, 'sleeve', 10.0)
                sleeve = by_run('least gap', lambda F_: least_gap(F_, 'grip', SLEEVE[s], 10.0), [AF[both]], group[owner[both]],
                                'grip', s, 'sleeve', 10.0)
                along_note('model grip to the sleeve (mm, information; a lower bound, the point spacing taken off)', sleeve,
                           None, owner[both], which[both], motions, label, check=False)
                deeper = sleeve - np.minimum(ends[owner[both] - 1], ends[owner[both]])
                along_note('model grip nearer the sleeve than at the move\'s ends (mm)', deeper, -DIG, owner[both], which[both], motions, label)
        elif both.any():
            scan_gap = lambda F_: least_gap(F_, 'scan', SLEEVE[s], M['b_gap_mm'] + 5)  # noqa: E731
            along_note('amendment B: scanned grip off the sleeve', by_run('least gap', scan_gap, [AF[both]], group[owner[both]], 'scan', s, 'sleeve'),
                       M['b_gap_mm'], owner[both], which[both], motions, label, by_run('least gap', scan_gap, [F], group, 'scan', s, 'sleeve'))


    stage('the text and the refusals')
    # --- the text --------------------------------------------------------------------------------------------------------
    text_breaches = []
    for name, (lines, pos, _, text) in PROGRAMS.items():
        if (name.startswith(RUN_NAME['plain']) or name in (MAIN['plain'], GAPP)) and re.search(r'FORCE|FCNCH', text):
            text_breaches.append(f'{name}: a force line in a program without force')
    for name in [n for n in PROGRAMS if re.fullmatch(re.escape(RUN_NAME['force']) + r'\d\d', n)]:
        a, b = PROGRAMS[name][1], PROGRAMS.get(RUN_NAME['plain'] + name[len(RUN_NAME['force']):], (None, {}))[1]
        if set(a) != set(b) or any(not np.allclose(a[k][0], b[k][0]) or a[k][1] != b[k][1] for k in a):
            text_breaches.append(f'{name}: positions differ from the plain version\'s')
    refused = {}
    for main, allowed in ((MAIN['force'], (REG['sanding'], REG['floor'], REG['ceiling'])), (MAIN['plain'], (REG['floor'], REG['ceiling']))):
        for v in (0.0, REG['sanding'], 2.0, REG['floor'] - 0.1, REG['floor'], REG['ceiling'], REG['ceiling'] + 0.1, 6.0):
            motions, printed, _ = execute(main, v, FRAME_OF[SLEEVES[0]])
            ok = v in allowed
            refused[f'{main} at {v:g}'] = 'runs' if motions and not printed else ('refused' if printed and not motions else 'BOTH')
            if (ok and refused[f'{main} at {v:g}'] != 'runs') or (not ok and refused[f'{main} at {v:g}'] != 'refused'):
                text_breaches.append(f'{main} at R[80] = {v:g}: {refused[f"{main} at {v:g}"]}, expected {"runs" if ok else "refused"}')

    # --- every position, every stand-off, every sleeve ------------------------------------------------------------------
    stage('the holder\'s dense points')
    data = np.load(os.path.join(folder, 'build.npz'), allow_pickle=True)
    travel = np.array(M['travel_mm'])
    # the holder's surface densely, as tool.py builds it but unthinned (its stand-in and the scanned blade): where the push
    # limit's travel takes least_gap's lower bound below 0, the touch is measured again on these points ("if
    # something touches, lower the force, not the margin")
    scan_fit = np.load(part['files']['scan_file'])
    inside_model = scan_fit['scan_points'] @ np.linalg.inv(scan_fit['T'])[:3, :3].T + np.linalg.inv(scan_fit['T'])[:3, 3]
    HOLDER_DENSE = np.r_[trimesh.sample.sample_surface(trimesh.load(part['files']['holder_file']),
                                                       2000000, seed=5)[0],
                         scan_fit['scan_points'][(scan_fit['scan_state'] == 2) & (np.abs(inside_model[:, 1]) < part['blade']['half_width_mm']) & (inside_model[:, 2] < part['blade']['below_mm'])]]
    FULL = PUSH_LIMIT - REG['sanding']  # mm past the planned contact the push limit lets the grip go
    wide = np.arange(travel[-1] + 1, FULL + 1.01, 1.0)  # past D8's travel, to the push limit's and 1 mm beyond (a higher force)
    first_tcp, uf5, versus, push_least, gap_sheet, touch_beyond = [], None, {}, {}, {}, {}
    push_under, holder_full = {}, {}  # how many positions keep less than each margin; where the holder does at full travel
    for s in SLEEVES:
        for main, standoff, register in RUNS:
            stage('positions: solved, margins, clearances', sleeve=s, standoff=standoff)
            motions, printed, breaches = execute(main, register, FRAME_OF[s], at=standoff)
            text_breaches += [f'sleeve {s}, stand-off {standoff:g}: {b}' for b in breaches]
            cart = [k for k, x in enumerate(motions) if x['config']]
            F = np.array([x['F'] for x in motions])
            q = np.array([x['joints'] if x['config'] is None else np.full(6, np.nan) for x in motions])
            q[cart] = solve(F[cart], [motions[k]['config'] for k in cart])
            where = [f'sleeve {s}, stand-off {standoff:g}, {x["where"]}' for x in motions]
            note('solves on its CONFIG', np.where(np.isnan(q[:, 0]), -1.0, 1.0), 0.0, where)
            solves = np.where(np.isnan(q[:, 0]), -1.0, 1.0)
            q = np.nan_to_num(q)
            mg = margins(q, F)
            note('joint limits and J2+J3', mg['limits'], M['joint_deg'], where)
            note('tool fold (J5)', mg['tool fold'], M['joint_deg'], where)
            group = np.array([x['group'] for x in motions])
            at_positions = by_run('clearances', lambda F_, q_: clearances(F_, q_, s), [F, q], group, s, True)
            for name, (values, margin) in at_positions.items():
                note(name, values, margin, where)
            stage('straight moves along their path', sleeve=s, standoff=standoff)
            if standoff != 0:  # at the planned contact itself the straight moves are those at stand-off 1, less 1 mm
                along(motions, q, s, standoff, f'sleeve {s}, stand-off {standoff:g}', solves, mg, at_positions)
            if ALONG_ONLY:
                continue
            # inside sections: the singular poses and the limits over the push travel
            if standoff == 0:  # the rest is the same as at stand-off 1, or meaningless in contact
                continue
            stage('push travel inside sections; first moves', sleeve=s, standoff=standoff)
            inside = [k for k, x in enumerate(motions) if x['section'] or x['starts']]
            if standoff == REG['sanding'] and inside:
                for name, d_set in (('D8', travel), ('push limit', wide)):
                    Fs, cs, ws, ds, gs = [], [], [], [], []
                    for k in inside:
                        x = motions[k]
                        for d in d_set:  # d mm along the push from the planned contact (the taught position is at -standoff)
                            T = x['F'].copy()
                            T[:3, 3] += (d + standoff) * x['push']
                            Fs.append(T)
                            cs.append(x['config'])
                            ws.append(f'{where[k]}, {d:+g} mm')
                            ds.append(d)
                            gs.append(x['group'])
                    Fs, ds, gs = np.array(Fs), np.array(ds), np.array(gs)
                    qs = solve(Fs, cs)
                    bad_solve = np.isnan(qs[:, 0])
                    mt = margins(np.nan_to_num(qs), Fs)
                    label = '' if name == 'D8' else ' [push limit travel, information]'
                    note('solves over the push travel' + label, np.where(bad_solve, -1.0, 1.0), 0.0, ws)
                    note('joint limits over the push travel (FORC-203)' + label, np.where(bad_solve, -1.0, mt['limits']), M['joint_deg'], ws)
                    note('FORC-199 J5 = 0' + label, np.where(bad_solve, -1.0, mt['FORC-199 J5']), M['singular_deg'], ws)
                    note('FORC-199 J3 + J5 = 90' + label, np.where(bad_solve, -1.0, mt['FORC-199 J3+J5']), M['singular_deg'], ws)
                    note('FORC-201 wrist over J1' + label, np.where(bad_solve, -1.0, mt['FORC-201']), M['axis_min_mm'], ws)
                    for d in d_set[d_set > 0]:  # the clearances past the planned contact, which no stand-off covers
                        sel = (ds == d) & ~bad_solve
                        for cname, (values, margin) in by_run('clearances', lambda F_, q_: clearances(F_, q_, s), [Fs[sel], qs[sel]], gs[sel],
                                                              s, True).items():
                            if name == 'D8':
                                note(cname + ', pushed 1 to 3 mm past', values, margin, [w for w, b in zip(ws, sel) if b])
                            else:
                                if cname.startswith('holder to spindle') and values.min() < 0:
                                    g = float(cname.split('(')[1].split(' mm')[0])
                                    parts = [NAMES[f'{n} {s}'] for n, v in M['gaps_mm']['stack'].items() if v == g]
                                    values = values.copy()
                                    for i in np.flatnonzero(values < 0):
                                        T = Fs[sel][i]
                                        values[i] = gap(HOLDER_DENSE @ T[:3, :3].T + T[:3, 3], parts).min()
                                if d > FULL and values.min() < 0:
                                    touch_beyond.setdefault(f'sleeve {s}: {cname}', []).extend(
                                        f'{w} ({v:.2f} mm)' for w, v in zip([w for w, b in zip(ws, sel) if b], values) if v < 0)
                                push_least.setdefault(f'sleeve {s}: {cname} (margin {margin:g})', {})[f'{d:+g}'] = round(float(values.min()), 2)
                                push_under.setdefault(f'sleeve {s}: {cname} (margin {margin:g})', {})[f'{d:+g}'] = int((values < margin).sum())
                                if d == FULL and cname.startswith('holder to spindle'):  # the holder's 0.0x mm, where
                                    holder_full.setdefault(f'sleeve {s}: {cname} (margin {margin:g})', []).extend(
                                        f'{w} ({v:.2f} mm)' for w, v in zip([w for w, b in zip(ws, sel) if b], values) if v < margin)
                surface, sw = [], []
                for k in inside:  # each section's first move against the push: at the grip's points within TOUCHING of
                    # touching first (a line or patch contact has no one touching point; model and scan), and at the TCP
                    x, nxt = motions[k], motions[k + 1]
                    if x['starts']:
                        pts = BODIES['grip']['points'] @ x['F'][:3, :3].T + x['F'][:3, 3]
                        g = gap(pts, [SLEEVE[s][0]])[0]
                        p, step = pts[g <= g.min() + TOUCHING], nxt['F'] @ np.linalg.inv(x['F'])
                        d = p @ step[:3, :3].T + step[:3, 3] - p
                        surface.append(float(np.degrees(np.arccos(np.minimum(np.abs(d @ x['push']) / np.maximum(np.linalg.norm(d, axis=1), 1e-9), 1))).min()))
                        d = nxt['tcp'] - x['tcp']
                        first_tcp.append(float(np.degrees(np.arccos(min(abs(d @ x['push']) / max(np.linalg.norm(d), 1e-9), 1)))))
                        sw.append(where[k])
                note('first move of a section off the push direction (the grip where it touches first)', surface, M['first_deg'], sw)
            # amendment B: the scanned grip off the sleeve at each run's ends and along its set-down and lift-off; at the
            # stand-offs without force, at every position
            stage('amendment B', sleeve=s, standoff=standoff)
            Bp, Bw, Bg = [], [], []
            for k, x in enumerate(motions):
                if not x['config']:
                    continue
                ends = k + 1 < len(motions) and motions[k + 1]['move'] == 'L' and motions[k + 1]['offset'] and not x['offset']
                ends |= x['offset'] and k + 1 < len(motions) and not motions[k + 1]['offset'] and motions[k + 1]['move'] == 'L'
                ends |= x['offset'] and k + 2 < len(motions) and motions[k + 1]['offset'] and motions[k + 1]['fine'] and \
                    not motions[k + 2]['offset']  # the last contact into the retreat: the lift-off's first part
                if ends:  # a set-down (air -> first contact) or a lift-off (last contact -> air): straight, every 0.5 mm
                    a, b = x['F'], motions[k + 1]['F']
                    n = max(2, int(np.ceil(np.linalg.norm(b[:3, 3] - a[:3, 3]) / 0.5)))
                    for t in np.linspace(0, 1, n + 1):
                        T = a.copy()
                        T[:3, 3] = a[:3, 3] + t * (b[:3, 3] - a[:3, 3])
                        Bp.append(T)
                        Bw.append(f'{where[k]} to the next position, {t:.2f}')
                        Bg.append(x['group'])
                elif x['offset'] and standoff != REG['sanding']:
                    Bp.append(x['F'])
                    Bw.append(where[k])
                    Bg.append(x['group'])
            note('amendment B: scanned grip off the sleeve', by_run('least gap', lambda F_: least_gap(F_, 'scan', SLEEVE[s], M['b_gap_mm'] + 5),
                                                                    [np.array(Bp)], Bg, 'scan', s, 'sleeve'), M['b_gap_mm'], Bw)
            # every joint move, every STEP mm of tool motion (absolute positions: the plain version's are the contouring version's)
            stage('joint moves', sleeve=s, standoff=standoff)
            if main in (MAIN['force'], GAPP):
                Jq, Jw, Jg = [], [], []
                for k in range(1, len(motions)):
                    if motions[k]['move'] == 'J':
                        qs = joint_path(q[k - 1], q[k], M['step_mm'])
                        Jq += list(qs)
                        Jw += [f'joint move to {where[k]}'] * len(qs)
                        Jg += [motions[k]['group']] * len(qs)
                Jq = np.array(Jq)
                JF = fk(Jq)
                note('joint moves: grip, holder, tool off the sleeve', np.min([by_run('least gap', lambda F_: least_gap(F_, b, OWN[s], M['sleeve_move_mm'] + 10),
                                                                                      [JF], Jg, b, s, 'own', M['sleeve_move_mm'] + 10)
                                                                               for b in ('grip2', 'holder', 'tool')], 0), M['sleeve_move_mm'], Jw)
                for name, (values, margin) in by_run('clearances', lambda F_, q_: clearances(F_, q_, s, own=False), [JF, Jq], Jg, s, False).items():
                    note('joint moves: ' + name, values, margin, Jw)
            stage('gap check; joints against the builder', sleeve=s, standoff=standoff)
            if main == GAPP:  # the run sheet's numbers, measured again on the stand-in sandpaper
                stops_at = [k for k, x in enumerate(motions) if x['offset']]
                assert len(stops_at) == len(record['gap_check']), f'{GAPP} stops {len(stops_at)} times, the record has {len(record["gap_check"])}'
                edges, ew = [], []
                for k, x in zip(stops_at, record['gap_check']):
                    pts = BODIES['scan']['points'] @ F[k, :3, :3].T + F[k, :3, 3]
                    d = gap(pts, [NAMES[f'sandpaper {s}']])[0]
                    g, e = float(d.min()), SPINDLE[s][0][2] - abs((pts[np.argmin(d)] - MIDDLE[s]) @ AXIS)
                    said = x['sleeves'][str(s)]
                    gap_sheet[f'sleeve {s}, check {x["check"]}'] = {'gap_mm': round(g, 2), 'edge_mm': round(e, 1),
                                                                   'sheet': [said['scan_gap_mm'], said['edge_mm']]}
                    if abs(g - said['scan_gap_mm']) > 0.05 or abs(e - said['edge_mm']) > 0.5:
                        failures.append(f'sleeve {s}, gap check {x["check"]}: the record says gap {said["scan_gap_mm"]}, edge '
                                        f'{said["edge_mm"]}; measured {g:.2f}, {e:.1f}')
                    if x['check'] >= 3:
                        edges.append(e)
                        ew.append(where[k])
                note('gap check: the contact\'s ends from the sandpaper\'s edge (step 11)', edges, CHK['edge_mm'], ew)
            if main == MAIN['force']:  # the builder's own joints, in the same order (the first and last home are not in its list)
                ours = q[1:-1]
                theirs = data[f'path_joints_{s}']
                versus[s] = float(np.abs(ours - theirs).max()) if ours.shape == theirs.shape else f'{len(ours)} against {len(theirs)} positions'
        stage('the taught frame', sleeve=s)
        if TAUGHT and s == TS and TAUGHT_PROGRAM in PROGRAMS and not ALONG_ONLY:  # the taught frame instead of the cell's
            motions, _, _ = execute(MAIN['force'], REG['sanding'], TAUGHT_PROGRAM)
            cart = [k for k, x in enumerate(motions) if x['config']]
            qu = solve(np.array([motions[k]['F'] for k in cart]), [motions[k]['config'] for k in cart])
            uf5 = {'positions': len(cart), 'no_solution': int(np.isnan(qu[:, 0]).sum()),
                   'inside_margins': int((margins(np.nan_to_num(qu), np.array([motions[k]['F'] for k in cart]))['limits'] >= M['joint_deg']).sum())}

    if ALONG_ONLY:  # finished programs: the straight moves only
        report = {'checks': {k: {**v, 'least': least[k]} for k, v in results.items() if k.startswith('along straight moves')},
                  'step_mm': M['step_mm'], 'step_deg': STEP_DEG, 'dig_mm': DIG, 'by_model': by_model,
                  'largest_turn_near_mm': {'near_mm': NEAR, **largest_near}, 'moves': along_moves, 'listed': listed_moves}
        json.dump(report, open(os.path.join(folder, 'along.json'), 'w'), indent=1)
        stage.write(os.path.join(folder, 'timing_check.json'), script='check.py', args=ARGV)
        for k, v in report['checks'].items():
            print(f'{"FAIL" if v["failed"] else "ok  "} {k}: least {v["least"]:.2f} (margin {v["margin"]}), {v["failed"]} of {v["checked"]} fail')
        print(f'{len(along_moves)} straight moves fail between their positions; '
              f'{sum(all(c["ends_pass"] for c in m["checks"].values()) for m in along_moves.values())} of them where both ends pass')
        return 0

    stage('depth change along the push; force estimate')
    # --- how fast the real grip's depth under the model changes along the push ----------------------------
    # the median offset of the scan's matched points within 4 mm of each contact (+ proud), over 5 mm of contact (a run
    # under 5 mm: the whole run, if 2 mm or more) at the plan's own times; a move takes the fastest stretch it lies in
    rows = list(csv.DictReader(open(record['plan'])))
    if record.get('plan_lines'):  # a slice of the plan (build.py --lines), for tests
        first_line, last_line = (int(x) for x in record['plan_lines'].split('-'))
        rows = [r for r in rows if first_line <= int(r['line']) <= last_line]
    contact = np.array([[float(rows[i][a]) for a in ('contact_x', 'contact_y', 'contact_z')] for i in data['ci']]) * 25.4 \
        + np.array(part['frames']['moonshot_frame_in']) * 25.4  # in the model's frame, mm
    depth = depth_at(contact)
    secs = record['time_factor'] * np.array([float(rows[i]['time_ms']) / 1000 for i in data['ci']])  # as programmed
    rate = np.full(len(depth), np.nan)
    for a, b in zip(data['run_first'], data['run_last']):
        j = np.arange(a, b + 1)
        s = np.r_[0, np.cumsum(np.linalg.norm(np.diff(contact[j], axis=0), axis=1))]
        t = np.r_[0, np.cumsum(secs[j][1:])]  # from the run's first move
        for i in range(len(j)):
            e = min(np.searchsorted(s, s[i] + 5.0), len(j) - 1)
            r = (depth[j[e]] - depth[j[i]]) / (t[e] - t[i]) if s[e] - s[i] >= min(4.5, max(s[-1], 2.0)) and t[e] > t[i] else np.nan
            for m in j[i:e + 1]:
                if np.isfinite(r) and (np.isnan(rate[m]) or abs(r) > abs(rate[m])):
                    rate[m] = r
    sanded = np.flatnonzero(data['sanded_by'] >= 0)  # the programmed moves (a run's first is its set-down's, not sanded)
    top = min(float(rows[i]['contact_z']) for i in data['ci'])


    def place(m):
        """A contact move's place on the grip in words: its pass, the face it sands and how far below the plan's top."""
        row = rows[data['ci'][m]]
        n = [float(row[a]) for a in ('normal_x', 'normal_y')]
        face = 'left side' if n[1] > 0.6 else 'right side' if n[1] < -0.6 else 'back' if n[0] > 0 else 'front'
        return f'pass {row["pass"]}, {face}, {25.4 * (float(row["contact_z"]) - top):.0f} mm below the top'


    r, t = rate[sanded], secs[sanded]
    fall, rise = int(np.nanargmin(r)), int(np.nanargmax(r))
    depth_change = {'programmed': len(sanded), 'measured': int(np.isfinite(r).sum()), 'no_scan_round_the_contact': int(np.isnan(depth[sanded]).sum()),
                    'runs_under_2_mm': int((np.isnan(r) & np.isfinite(depth[sanded])).sum()),
                    'falling_largest_mm_s': -float(r[fall]), 'falling_where': place(sanded[fall]),
                    'rising_largest_mm_s': float(r[rise]), 'rising_where': place(sanded[rise]),
                    **{f'{word}_over_{v}_mm_s [moves, s]': [int((sign * r > v).sum()), float(t[sign * r > v].sum())]
                       for word, sign in (('falling', -1), ('rising', 1)) for v in (1, 2, 5, 10)}}
    # --- a first-order estimate of the push on each run (an ESTIMATE) ----------------------------
    # Schedule 11 stores its 0.10 Hz gain as Environment Spring K over Damper D: K / (2 pi D) = 0.100 Hz (SYSFSCDL.VA,
    # translation and rotation alike; its defaults beside them are FANUC's older example, 0.0079 Hz). Read as a first-order
    # loop: from first contact the force closes on the set force with time constant D / K, and a change of the real grip's
    # depth under the model (the scan, as above; linear between scanned contacts) presses on the spring as it closes.
    # K is FANUC's example spring, not the cell's contact: a bag (about BAG N/mm) swings less and closes slower still, with the
    # same damper. On the bag the run starts at the Contact F Threshold, where the approach stops.
    GAIN_HZ, SPRING, LIMIT_N, THRESHOLD = CHK['gain_hz'], CHK['spring_n_mm'], CHK['force_limit_n'], CHK['threshold_n']  # Hz, N/mm, Force Limit over the set force, N
    tau = 1 / (2 * np.pi * GAIN_HZ)
    force_estimate = {'gain_hz': GAIN_HZ, 'spring_n_mm': SPRING, 'time_constant_s': tau, 'threshold_n': THRESHOLD, 'by_time_factor': {}}
    for key, factor, k, start in ((1, 1, SPRING, 0.0), (4, 4, SPRING, 0.0), (10, 10, SPRING, 0.0), ('4, bag', 4, BAG, THRESHOLD / FIRST_FORCE)):
        tk = tau * SPRING / k
        reached, up, down, lengths = [], [], [], []
        for a, b in zip(data['run_first'], data['run_last']):
            j = np.arange(a, b + 1)
            h = factor * np.array([max(int(round(float(rows[data['ci'][m]]['time_ms']))), 1) for m in j[1:]]) / 1000
            ok = np.isfinite(depth[j])
            d = np.interp(np.arange(len(j)), np.flatnonzero(ok), depth[j][ok]) if ok.any() else np.zeros(len(j))
            swing = [0.0]
            for hk, dd in zip(h, np.diff(d)):
                swing.append(swing[-1] * np.exp(-hk / tk) + k * dd / hk * tk * (1 - np.exp(-hk / tk)))
            reached.append(start + (1 - start) * (1 - np.exp(-h.sum() / tk)))
            lengths.append(h.sum())
            up.append(max(swing))
            down.append(-min(swing))
        force_estimate['by_time_factor'][key] = {
            'spring_n_mm': k, 'time_constant_s': tk, 'start_share': start, 'run_s_median': float(np.median(lengths)),
            'reached_median': float(np.median(reached)), 'reached_least': float(min(reached)),
            'swing_up_largest_n': float(max(up)), 'swing_down_largest_n': float(max(down)),
            'swing_median_n': float(np.median(np.maximum(up, down))), 'runs_up_past_limit': int(sum(u > LIMIT_N for u in up)),
            'runs_down_past_threshold': int(sum(x > THRESHOLD for x in down)), 'runs': len(reached)}
    for word, x, m in (('falls away', -r[fall], sanded[fall]), ('rises', r[rise], sanded[rise])):
        if x * record['time_factor'] > 10:  # at the plan's own times: slower runs do not make the loop follow (the estimate)
            failures.append(f'depth change along the push: the grip {word} at {x * record["time_factor"]:.1f} mm/s at the plan\'s own '
                            f'times at {place(m)}, over FANUC\'s 10 mm/s of Pushing Dir. Velocity (follow-up 4: fix the model\'s top band first)')
    for b in text_breaches:
        failures.append('text: ' + b)
    for s, v in versus.items():
        if not isinstance(v, float) or v > 0.01:
            failures.append(f'sleeve {s}: joints differ from the builder\'s by {v}')
    report = {'checks': {k: {**v, 'least': least[k]} for k, v in results.items()}, 'text_breaches': text_breaches,
              'refusals': refused, 'first_move_tcp_from_push_deg': {'least': min(first_tcp, default=None), 'under_30': sum(a < 30 for a in first_tcp)},
              'joints_against_builder_deg': versus, f'{TNAME}_frame': uf5, 'push_limit_mm': PUSH_LIMIT, 'push_limit_with_d6_mm': PUSH_LIMIT_D6, 'push_limit_parts_mm': [LARGEST, GIVE, READING, RESEAT],
              'first_force_n': FIRST_FORCE, 'bag_n_mm': BAG,
              'clearances_past_d8_travel_mm (information: least, by mm past the planned contact)': push_least,
              'push_limit_travel_touching': {k: v for k, v in push_least.items() if min((x for d, x in v.items() if float(d) <= FULL), default=0.0) < 0},
              'positions_under_margin_past_d8_travel (information: count, by mm past the planned contact)': push_under,
              'holder_under_margin_at_full_travel (information)': holder_full,
              'touching_1_mm_beyond_the_push_limit (information: what a higher force brings)': touch_beyond,
              'upper_arm_radius_guess_mm': UPPER_ARM, 'gap_check': gap_sheet, 'depth_change_along_push': depth_change,
              'force_estimate': force_estimate, 'along_straight_moves': along_moves, 'along_by_model': by_model,
              'along_largest_turn_near': {'near_mm': NEAR, **largest_near}, 'along_turning_10_deg_or_more': listed_moves,
              'failures': failures}
    json.dump(report, open(os.path.join(folder, 'check.json'), 'w'), indent=1)
    pieces_used = CACHE.report()
    json.dump({'cache': CACHE.folder if CACHE.on else None, 'pieces': pieces_used, 'size': CACHE.size()},
              open(os.path.join(folder, 'cache_check.json'), 'w'), indent=1)
    stage.write(os.path.join(folder, 'timing_check.json'), script='check.py', args=ARGV, cache=pieces_used)
    for k, v in report['checks'].items():
        print(f'{"FAIL" if v["failed"] else "ok  "} {k}: least {v["least"]:.2f} (margin {v["margin"]}), {v["failed"]} of {v["checked"]} fail')
    print('first move of the TCP from the push direction:', report['first_move_tcp_from_push_deg'], '| joints against the builder:', versus, f'| {TNAME} frame:', uf5)
    print(f'depth change along the push: falls away at most {depth_change["falling_largest_mm_s"]:.1f} mm/s ({depth_change["falling_where"]}), '
          f'rises at most {depth_change["rising_largest_mm_s"]:.1f} mm/s ({depth_change["rising_where"]}); {depth_change["measured"]} of {len(sanded)} moves measured')
    for factor, e in force_estimate['by_time_factor'].items():
        print(f'estimate at {factor} x the plan\'s times (spring {e["spring_n_mm"]:g} N/mm): {e["reached_median"]:.0%} of the way to the set force by a run\'s end (median; least '
              f'{e["reached_least"]:.0%}); the depth change swings the force up to +{e["swing_up_largest_n"]:.0f} / -{e["swing_down_largest_n"]:.0f} N '
              f'(median {e["swing_median_n"]:.0f} N), {e["runs_up_past_limit"]} runs past +{LIMIT_N:g} N')
    if failures:
        information = [f for f in failures if 'information' in f or 'GUESS' in f]
        real = [f for f in failures if f not in information]
        print('\n'.join(['FAILURES:'] + real[:40] + ['information only:'] + information[:10]))
        return len(real)
    return 0

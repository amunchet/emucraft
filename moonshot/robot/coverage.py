"""How much of the part a build sands: every grid point of Moonshot's result goes to the nearest contact move of its
pass, weighted 1/max|n| (tri-dexel), and is sanded when its move is; the moves not sanded are counted by why.

Moved from the sanding builder's coverage report (its counting; its picture is left out).
"""
import csv
import json
import os

import numpy as np
from scipy.spatial import cKDTree

MM = 25.4


def coverage(build, run, out):
    """Count build folder `build` on its Moonshot run folder `run` and write the numbers to `out` (json): (a) how much
    of the part the plan reaches, (b) how much of the plan the programs sand, (c) a x b, and each fate's share."""
    res = np.load(os.path.join(run, 'result.npz'))
    points, normals, passes = res['points'] * MM, res['normals'], res['pass']
    frame = np.array(json.load(open(os.path.join(run, 'fanuc', 'program.json')))['frame']) * MM
    rows = [r for r in csv.DictReader(open(os.path.join(run, 'fanuc', 'program.csv'))) if r['kind'] in ('touch', 'sand', 'bridge')]
    rec = json.load(open(os.path.join(build, 'build.json')))
    if rec.get('plan_lines'):  # a slice of the plan
        first_line, last_line = (int(x) for x in rec['plan_lines'].split('-'))
        rows = [r for r in rows if first_line <= int(r['line']) <= last_line]
    contact = np.array([[float(r[k]) for k in ('contact_x', 'contact_y', 'contact_z')] for r in rows]) * MM + frame
    row_pass = np.array([int(r['pass']) for r in rows])
    nearest = np.full(len(points), -1)
    for p in np.unique(passes[passes >= 0]):
        mine, moves = np.flatnonzero(passes == p), np.flatnonzero(row_pass == p)
        if not len(moves):  # a pass Moonshot's program leaves out: not planned
            continue
        nearest[mine] = moves[cKDTree(contact[moves]).query(points[mine])[1]]
    d = np.load(os.path.join(build, 'build.npz'), allow_pickle=True)
    if len(d['ci']) != len(rows):
        raise ValueError(f'the build has {len(d["ci"])} contact moves, the plan {len(rows)}: not the same plan')
    names = list(rec['moves_only_this_check_takes'])
    bits = d['bits']
    fate = np.full(len(rows), '', dtype=object)
    fate[d['sanded_by'] >= 0] = 'sanded'
    reach = (bits == 0).any(0)
    for j, why in zip(d['lost_move'].tolist(), d['lost_why'].tolist()) if 'lost_move' in d else ():
        fate[j] = why
    for j in np.flatnonzero(~reach):
        alone = [name for k, name in enumerate(names) if (((bits[:, j] & ~bits.dtype.type(1 << k)) == 0).any())]
        fate[j] = f'no presentation: {alone[0]}' if len(alone) == 1 else 'no presentation: several checks together'
    fate[fate == ''] = 'other'
    planned = nearest >= 0
    area_all = 1 / np.abs(normals).max(1)  # every grid point's share of the part's surface (tri-dexel)
    area = np.where(planned, area_all, 0.0)
    fates = np.where(planned, fate[np.maximum(nearest, 0)], '')
    sanded = planned & (fates == 'sanded')
    a = float(100 * area_all[planned].sum() / area_all.sum())
    b = float(100 * area[sanded].sum() / area[planned].sum())
    record = {'a_plan_reaches_pct_of_part': round(a, 1), 'a_plan_reaches_pct_of_grid_points': round(float(100 * planned.mean()), 1),
              'b_programs_sand_pct_of_plan': round(b, 1), 'c_programs_sand_pct_of_part': round(a * b / 100, 1),
              'fates_pct_of_plan': {f: round(float(100 * area[planned & (fates == f)].sum() / area[planned].sum()), 2)
                                    for f in sorted(set(fates[planned]))}}
    json.dump(record, open(out, 'w'), indent=1)
    print(f"(a) the plan reaches {record['a_plan_reaches_pct_of_part']} % of the part; (b) the programs sand "
          f"{record['b_programs_sand_pct_of_plan']} % of the plan; (c) {record['c_programs_sand_pct_of_part']} % of the part")
    return record

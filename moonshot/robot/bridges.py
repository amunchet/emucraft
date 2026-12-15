"""Moonshot's bridge moves inside a build's runs, and what the check measured along each.

A bridge row of the plan inside a run, not its first move (the set-down reaches that one), is a straight move from
the run's move before it. Its program and line are found from the run's '!run n:' comment: a run's m-th contact move
is the (m + 1)-th Offset line after it. For each bridge, each sleeve and stand-off and each way of turning the tool
(kinematics.straight's two), the model part's least distance from the sleeve, how much nearer the sleeve than the
move's ends it comes, and the check with the least slack (its least value less its margin).

Moved from the sanding builder's bridges.py; the program names and the offset register come from the cell's settings.
"""
import csv
import json
import os
import re

import numpy as np

from . import settings

SLEEVE_INFO = 'model grip to the sleeve (mm, information; a lower bound, the point spacing taken off)'
DEEPER = "model grip nearer the sleeve than at the move's ends (mm)"


def bridges(build, out, along_path=None):
    """List the bridge moves of build folder `build` (checked: check.json, or along.json from check --along-only)
    with what the check measured along each; write them to `out` (json)."""
    cell = settings.load(json.load(open(os.path.join(build, 'settings.json')))['cell']['file'], 'cell')
    prefix, offset = cell['program']['run_prefix']['force'], f"Offset,PR[{cell['registers']['offset_pr']}]"
    record = json.load(open(os.path.join(build, 'build.json')))
    data = np.load(os.path.join(build, 'build.npz'))
    rows = list(csv.DictReader(open(record['plan'])))
    if record.get('plan_lines'):  # a slice of the plan
        first_line, last_line = (int(x) for x in record['plan_lines'].split('-'))
        rows = [r for r in rows if first_line <= int(r['line']) <= last_line]
    along_path = along_path or next(p for p in (os.path.join(build, 'along.json'), os.path.join(build, 'check.json')) if os.path.exists(p))
    along = json.load(open(along_path))
    listed = along.get('listed') or along.get('along_turning_10_deg_or_more', {})

    lines = {}  # run number -> (program, the LS line of each of its contact moves)
    for name in sorted(f[:-3] for f in os.listdir(build) if re.fullmatch(re.escape(prefix) + r'\d\d\.LS', f)):
        text = open(os.path.join(build, name + '.LS'), newline='').read().split('/POS')[0]
        run = None
        for m in re.finditer(r'^\s*(\d+):(.*)$', text, re.M):
            if r := re.match(r'\s*!run (\d+):', m[2]):
                run = int(r[1])
                lines[run] = (name, [])
            elif run is not None and offset in m[2] and m[2].lstrip().startswith('L '):
                lines[run][1].append(int(m[1]))

    found = []
    for n, (first, last) in enumerate(zip(data['run_first'], data['run_last'])):
        for m, j in enumerate(range(int(first), int(last) + 1)):
            row = rows[int(data['ci'][j])]
            if row['kind'] != 'bridge' or m == 0:
                continue
            program, at = lines[n + 1]
            line = at[m]
            entry = {'run': n + 1, 'move_in_run': m, 'plan_line': int(row['line']), 'program': program, 'line': line, 'measured': {}}
            for key, rec in listed.items():
                if not key.endswith(f', {program} line {line}'):
                    continue
                entry['turn_deg'], entry['length_mm'] = rec['turn_deg'], rec['length_mm']
                where = key.rsplit(f', {program}', 1)[0]
                for model, checks in rec['by_model'].items():
                    slack = {c: v - mg for c, (v, mg) in checks.items()
                             if mg is not None and np.isfinite(mg) and c not in (DEEPER, 'solves on its CONFIG')}
                    tight = min(slack, key=slack.get) if slack else None
                    entry['measured'].setdefault(where, {})[model] = {
                        'grip_to_sleeve_mm': checks.get(SLEEVE_INFO, [None])[0],
                        'nearer_than_ends_mm': -checks[DEEPER][0] if DEEPER in checks else None,
                        'least_slack': [tight, round(slack[tight], 2)] if tight else None}
            found.append(entry)
    json.dump({'build': build, 'bridges': found}, open(out, 'w'), indent=1)
    print(f'{len(found)} bridge moves inside runs')
    for b in found:
        print(f"run {b['run']} move {b['move_in_run']}: {b['program']} line {b['line']}, turn {b.get('turn_deg')} deg, {b.get('length_mm')} mm")
    return found

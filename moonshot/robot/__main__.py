"""Build and check robot programs from a Moonshot plan.

    python -m moonshot.robot build <plan> --robot <file> --cell <file> --part <file> --out <dir> [options]
    python -m moonshot.robot check <out> [--robot <file> --cell <file> --part <file>] [options]
    python -m moonshot.robot coverage <out> <moonshot run folder> [--json <file>]
    python -m moonshot.robot bridges <out> [--json <file>]

<plan> is the plan's fanuc/program.csv. `check` reads the build's settings.json for any settings file not given.
Set OPENBLAS_NUM_THREADS=1: the work is single-core NumPy, and OpenBLAS's own threads only slow it down. Set
SOURCE_DATE_EPOCH to fix the LS files' CREATE/MODIFIED stamps, so two builds can be compared byte for byte.
"""
import argparse
import json
import os
import sys

from . import settings


def main(argv=None):
    """The command line: build, check, coverage or bridges."""
    argv = sys.argv[1:] if argv is None else argv
    p = argparse.ArgumentParser(prog='python -m moonshot.robot', description=__doc__.split('\n\n')[0],
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest='command', required=True)

    def common(q):
        q.add_argument('--robot', help='robot settings file (a name such as fanuc_m710ic50 picks a bundled one)')
        q.add_argument('--cell', help='cell settings file')
        q.add_argument('--part', help='part settings file')
        q.add_argument('--sleeves', help='sleeves to build for, e.g. 2,1 (default: the cell\'s)')
        q.add_argument('--cache', help='cache folder (default: <out>/../cache)')
        q.add_argument('--no-cache', action='store_true', help='compute everything; read and write no cache')

    b = sub.add_parser('build', help='build the programs')
    b.add_argument('plan', help="Moonshot's fanuc/program.csv")
    b.add_argument('--out', required=True, help='output folder')
    common(b)
    b.add_argument('--band', type=float, help='contact band (deg, default: the cell\'s)')
    b.add_argument('--b-gap', type=float, help='scanned part to sleeve at run ends (mm, default: the cell\'s)')
    b.add_argument('--max-turn', help='the most a straight move may turn the part (deg), or off (default: the cell\'s)')
    b.add_argument('--lines', help='only plan lines A-B (a slice, for tests)')
    c = sub.add_parser('check', help='read a build\'s programs back and check them')
    c.add_argument('out', help='the build folder')
    common(c)
    c.add_argument('--along-only', action='store_true', help='only the straight moves between positions')
    v = sub.add_parser('coverage', help='how much of the planned surface a build sands')
    v.add_argument('out', help='the build folder')
    v.add_argument('run', help="the Moonshot run folder (result.npz, fanuc/program.csv, fanuc/program.json)")
    v.add_argument('--json', help='write the numbers here (default: <out>/coverage.json)')
    g = sub.add_parser('bridges', help="the plan's bridge moves inside the runs, and what the check measured along each")
    g.add_argument('out', help='the build folder (checked)')
    g.add_argument('--json', help='write them here (default: <out>/bridges.json)')
    a = p.parse_args(argv)

    def robot_file(name):
        if name and not os.path.exists(name) and os.path.exists(os.path.join(settings.ROBOTS, name + '.toml')):
            return os.path.join(settings.ROBOTS, name + '.toml')
        return name
    cache = False if getattr(a, 'no_cache', False) else a.__dict__.get('cache')
    if a.command == 'build':
        missing = [k for k in ('robot', 'cell', 'part') if not getattr(a, k)]
        if missing:
            p.error('build needs ' + ', '.join('--' + k for k in missing))
        from .builder import build
        build(a.plan, robot_file(a.robot), a.cell, a.part, a.out, sleeves=a.sleeves and a.sleeves.split(','), band=a.band,
              b_gap=a.b_gap, cache=cache, max_turn=a.max_turn, plan_lines=a.lines, argv=argv)
    elif a.command == 'check':
        used = json.load(open(os.path.join(a.out, 'settings.json')))
        files = {k: robot_file(getattr(a, k)) or used[k]['file'] for k in ('robot', 'cell', 'part')}
        from .checker import check
        failed = check(a.out, files['robot'], files['cell'], files['part'], sleeves=a.sleeves and a.sleeves.split(','),
                       cache=cache, along_only=a.along_only, argv=argv)
        return 1 if failed else 0
    elif a.command == 'coverage':
        from .coverage import coverage
        coverage(a.out, a.run, a.json or os.path.join(a.out, 'coverage.json'))
    else:
        from .bridges import bridges
        bridges(a.out, a.json or os.path.join(a.out, 'bridges.json'))
    return 0


if __name__ == '__main__':
    sys.exit(main())

"""moonshot.robot: the robot math, the settings files, the LS writer, the cache's keys, and the demo cell and part
built and checked from Moonshot's plan.

With MOONSHOT_ROBOT_PRIVATE naming a folder of a private cell (cell.toml, part.toml, program.csv and reference/, the
LS programs and check.json of plan lines PRIVATE_LINES built by the original builder), the slice test runs on it too.
"""
import glob
import json
import os
import shutil
from pathlib import Path

import numpy as np
import pytest

from moonshot.robot import settings
from moonshot.robot.__main__ import main
from moonshot.robot.kinematics import Robot, pose, xyzwpr
from moonshot.robot.ls import ls, positions

DATA = Path(__file__).parent / 'data'
DEMO = Path(settings.DEMO)
M710 = os.path.join(settings.ROBOTS, 'fanuc_m710ic50.toml')
LRMATE = os.path.join(settings.ROBOTS, 'fanuc_lrmate200id.toml')
DEMO_LINES = '230-505'  # a few runs of the demo plan: a build and its check in a minute or two
PRIVATE_LINES = '3300-3520'
EPOCH = '1797259599'


def joints_inside(robot, n, seed):
    """n random joint sets inside the robot's limits and its J2 + J3 rule, J4 within +-180 (turn number 0)."""
    rng = np.random.default_rng(seed)
    lo, hi = robot.LO.copy(), robot.HI.copy()
    lo[3], hi[3] = max(lo[3], -179.0), min(hi[3], 179.0)
    q = rng.uniform(lo, hi, (20 * n, 6))
    q = q[(robot.J23[0] < q[:, 1] + q[:, 2]) & (q[:, 1] + q[:, 2] < robot.J23[1]) & (q[:, 2] <= robot.J3_IK)]
    return q[:n]


def test_lrmate_matches_the_reference_solver():
    """FK to 1e-6 mm and IK's solutions, configuration by configuration, to 1e-6 deg against an independent solver."""
    robot = Robot(settings.load(LRMATE, 'robot'))
    reference = json.loads((DATA / 'lrmate200id_reference.json').read_text())['poses']
    for p in reference:
        F = robot.fk(p['joints_deg'])
        assert np.abs(F - np.array(p['faceplate'])).max() < 1e-6
        mine = sorted([c] + q.tolist() for q, c in robot.ik(np.array(p['faceplate'])))
        assert [s[0] for s in mine] == [s[0] for s in p['ik']]
        assert np.abs(np.array([s[1:] for s in mine]) - np.array([s[1:] for s in p['ik']])).max() < 1e-6


@pytest.mark.parametrize('file', [M710, LRMATE])
def test_ik_finds_the_joints_fk_started_from(file):
    """Every pose reached from joints inside the limits solves back to those joints, among IK's solutions."""
    robot = Robot(settings.load(file, 'robot'))
    for q in joints_inside(robot, 200, 1):
        sols = robot.ik(robot.fk(q))
        assert min(np.abs(s - q).max() for s, _ in sols) < 1e-6
        assert all(np.abs(robot.fk(s) - robot.fk(q)).max() < 1e-6 for s, _ in sols)
    assert np.allclose(pose(xyzwpr(robot.fk(q))), robot.fk(q))


def test_settings_load_check_and_hash(tmp_path):
    """Files named in settings resolve beside them and enter the hash; a missing key or file, or a file of the wrong
    kind, is refused by name."""
    cell = settings.load(str(DEMO / 'cell.toml'), 'cell')
    assert cell['tool']['stack_files'][0] == str(DEMO / 'data' / 'tool_faceplate_mm.ply')
    with pytest.raises(settings.SettingsError, match='a cell settings file, not a part one'):
        settings.load(str(DEMO / 'cell.toml'), 'part')
    copy = tmp_path / 'demo'
    shutil.copytree(DEMO, copy)
    assert settings.load(str(copy / 'part.toml'), 'part')['_hash'] == settings.load(str(DEMO / 'part.toml'), 'part')['_hash']
    with open(copy / 'data' / 'holder_faceplate_mm.ply', 'ab') as f:
        f.write(b' ')
    assert settings.load(str(copy / 'part.toml'), 'part')['_hash'] != settings.load(str(DEMO / 'part.toml'), 'part')['_hash']
    text = (copy / 'part.toml').read_text()
    (copy / 'part.toml').write_text(text.replace('floor_mm = 4', ''))
    with pytest.raises(settings.SettingsError, match=r'\[rules\] lacks floor_mm'):
        settings.load(str(copy / 'part.toml'), 'part')
    (copy / 'part.toml').write_text(text.replace('data/scan.npz', 'data/nothing.npz'))
    with pytest.raises(settings.SettingsError, match='scan_file names .*nothing.npz, which does not exist'):
        settings.load(str(copy / 'part.toml'), 'part')


def test_ls_reads_back_and_stamps_from_source_date_epoch(monkeypatch):
    """Positions read back as written (to the LS file's 0.001), and SOURCE_DATE_EPOCH fixes the stamp."""
    monkeypatch.setenv('SOURCE_DATE_EPOCH', EPOCH)
    T = pose(np.array([1200.5, -300.25, 410.0, 179.5, -10.0, 45.0]))
    text = ls('TEST', 'a test program', ['J P[1] 30% FINE', 'L P[2] 50mm/sec FINE'],
              [(np.array([0.0, 10, -20, 0, -90, 0]), None), (T, 'N U T, 0, 0, 0')], 7, 8)
    assert 'CREATE\t\t= DATE 26-12-14  TIME 14:46:39;' in text and text.endswith('/END\r\n')
    got = positions(text)
    assert got[1][1] is None and np.allclose(got[1][0], [0, 10, -20, 0, -90, 0])
    assert got[2][1] == 'N U T, 0, 0, 0' and np.allclose(got[2][0], xyzwpr(T), atol=5e-4)
    with pytest.raises(AssertionError, match='longer than FANUC takes'):
        ls('TEST', 'x', ['  !' + 'a' * 40], [], 7, 8)


def build(tmp_path, name, cell=DEMO / 'cell.toml', cache=None, lines=DEMO_LINES):
    """Build the demo plan's lines into tmp_path/name with the demo settings; the build folder."""
    out = tmp_path / name
    main(['build', str(DEMO / 'data' / 'plan' / 'program.csv'), '--robot', 'fanuc_m710ic50', '--cell', str(cell),
          '--part', str(DEMO / 'part.toml'), '--out', str(out), '--lines', lines]
         + (['--cache', str(cache)] if cache else ['--no-cache']))
    return out


def programs(folder):
    """{LS file name: bytes} of a build."""
    return {Path(p).name: Path(p).read_bytes() for p in sorted(glob.glob(str(folder / '*.LS')))}


@pytest.fixture(scope='module')
def demo(tmp_path_factory):
    """The demo plan's lines built once with a fresh cache, then again on the warm cache."""
    os.environ['SOURCE_DATE_EPOCH'] = EPOCH
    tmp = tmp_path_factory.mktemp('robot')
    cold = build(tmp, 'cold', cache=tmp / 'cache')
    warm = build(tmp, 'warm', cache=tmp / 'cache')
    return tmp, cold, warm


def test_demo_builds_runs_and_passes_its_check(demo):
    """The demo plan becomes runs in both versions, every frame program and the gap check, and the checker passes it."""
    tmp, cold, _ = demo
    record = json.loads((cold / 'build.json').read_text())
    names = programs(cold)
    assert {'DEMOSAND.LS', 'DEMODRY.LS', 'DEMOGAP.LS', 'DEMOSF1.LS', 'DEMOSF2.LS', 'DEMOS01.LS', 'DEMOD01.LS'} <= set(names)
    assert record['plan_lines'] == DEMO_LINES and record['runs'] >= 1
    assert json.loads((cold / 'settings.json').read_text())['cell']['file'] == str(DEMO / 'cell.toml')
    assert main(['check', str(cold), '--cache', str(tmp / 'cache')]) == 0
    report = json.loads((cold / 'check.json').read_text())
    assert not any(v['failed'] for v in report['checks'].values())


def test_cache_gives_the_same_bytes_and_keys_follow_the_settings(demo, tmp_path):
    """A warm build reuses every piece and writes the same bytes as the cold one and as a build without the cache;
    a changed rule in the cell's settings changes the keys, so its pieces are computed again."""
    tmp, cold, warm = demo
    assert programs(warm) == programs(cold)
    assert (warm / 'build.npz').read_bytes() == (cold / 'build.npz').read_bytes()
    used = json.loads((warm / 'cache.json').read_text())['pieces']
    assert used and all(v['recomputed'] == 0 for v in used.values())
    assert programs(build(tmp_path, 'none')) == programs(cold)
    cell = tmp_path / 'cell.toml'
    cell.write_text((DEMO / 'cell.toml').read_text().replace('data/', str(DEMO / 'data') + '/').replace('cell_mm = 15.0', 'cell_mm = 15.5'))
    changed = build(tmp_path, 'changed', cell=cell, cache=tmp / 'cache')
    keys = {folder: {k for pieces in json.loads((folder / 'pieces.json').read_text()).values() for _, k in pieces}
            for folder in (cold, changed)}
    assert keys[cold] and keys[changed] and not keys[cold] & keys[changed]


@pytest.mark.skipif(not os.environ.get('MOONSHOT_ROBOT_PRIVATE'), reason='set MOONSHOT_ROBOT_PRIVATE to a private cell')
def test_private_slice_matches_the_original_builder(tmp_path, monkeypatch):
    """The private cell's slice, built and checked by the package, is byte for byte the original builder's."""
    monkeypatch.setenv('SOURCE_DATE_EPOCH', EPOCH)
    private = Path(os.environ['MOONSHOT_ROBOT_PRIVATE'])
    out = tmp_path / 'slice'
    main(['build', str(private / 'program.csv'), '--robot', 'fanuc_m710ic50', '--cell', str(private / 'cell.toml'),
          '--part', str(private / 'part.toml'), '--out', str(out), '--lines', PRIVATE_LINES, '--no-cache'])
    assert programs(out) == programs(private / 'reference')
    main(['check', str(out), '--no-cache'])
    assert (out / 'check.json').read_bytes() == (private / 'reference' / 'check.json').read_bytes()

"""Make the demo part's files: a made-up part (a rounded block), its holder, a scan of it, the tool stack and the
hose stand-in, and Moonshot's plan for it. Everything is synthetic.

    python moonshot/robot/settings/demo/make_demo.py      (needs .[moonshot-dev]; writes beside this file)
"""
import os
import tempfile

import numpy as np
import trimesh

from moonshot import fanuc
from moonshot.pipeline import run
from moonshot.samples import mesh_field, rounded_rect, round_intersect, slab

HERE = os.path.dirname(os.path.abspath(__file__))
MM = 25.4
LIFT_MM = 240.0  # the model's frame sits this far out along the faceplate's Z (the part's settings say the same)


def block(x, y, z):
    """The demo part (inches): a rounded block 1.2 x 2.0 x 2.4 in, resting on z = 0."""
    return round_intersect(rounded_rect(x, y, -0.6, 0.6, -1.0, 1.0, 0.35), slab(z, 0, 2.4), 0.3)


def main():
    """Write every file the demo settings name."""
    data = os.path.join(HERE, 'data')
    os.makedirs(data, exist_ok=True)
    model = mesh_field(block, (-0.6, -1.0, 0), (0.6, 1.0, 2.4), voxel=0.03, faces=3000)
    T = np.eye(4)
    T[2, 3] = LIFT_MM  # the model's frame (mm) -> faceplate
    faceplate = model.copy()
    faceplate.apply_scale(MM)
    faceplate.apply_transform(T)
    faceplate.export(os.path.join(data, 'part_faceplate_mm.ply'))
    holder = trimesh.creation.box((20.0, 40.0, 40.0))
    holder.apply_translation((0, 0, LIFT_MM - 20.0))
    holder.export(os.path.join(data, 'holder_faceplate_mm.ply'))
    tool = trimesh.creation.cylinder(radius=50.0, height=200.0, sections=48)
    tool.apply_translation((0, 0, 100.0))
    tool.export(os.path.join(data, 'tool_faceplate_mm.ply'))
    hose = trimesh.creation.capsule(height=80.0, radius=15.0, count=(16, 16))
    hose.apply_translation((0, 75.0, 60.0))  # its axis from z = 20 to 100, at +Y: the capsule in cell.toml
    hose.export(os.path.join(data, 'hose_faceplate_mm.ply'))
    # the scan: the part's surface with a little noise and a 0.2 mm high patch on one side (matched, state 1), and
    # the holder's top between the panels (unmatched, state 2)
    rng = np.random.default_rng(7)
    pts, faces = trimesh.sample.sample_surface(faceplate, 6000, seed=7)
    diff = rng.normal(0, 0.02, len(pts)) + 0.2 * (pts[:, 0] > 12) * (pts[:, 2] > LIFT_MM + 30)
    pts = pts + diff[:, None] * faceplate.face_normals[faces]
    blade = np.c_[rng.uniform(-4, 4, 200), rng.uniform(-15, 15, 200), np.full(200, LIFT_MM - 1.0)]
    np.savez_compressed(os.path.join(data, 'scan.npz'), scan_points=np.r_[pts, blade],
                        scan_state=np.r_[np.ones(len(pts), int), np.full(len(blade), 2)],
                        scan_diff=np.r_[diff, np.zeros(len(blade))], T=T)
    # Moonshot's plan: the drum of the cell (0.6 in radius, 4 in long), the part frame at the model's origin
    with tempfile.TemporaryDirectory() as tmp:
        model.export(os.path.join(tmp, 'part_in.stl'))
        result = run(os.path.join(tmp, 'part_in.stl'), spacing=0.05, radius=0.6, length=4.0, holder='none', track=3.6,
                     log=lambda *_: None)
    frame = fanuc.frame([0.0, 0.0, 0.0], 'in', (0.0, 0.0, 0.0))
    program = fanuc.build(result, frame, 'part', 0.25, 2.0, 0.1, 2.0, 4.0, 90.0, log=lambda *_: None)
    os.remove(fanuc.write(program, frame, os.path.join(data, 'plan'), 'DEMOPLAN', 'part', False, 8, 8))  # csv and json kept
    print('wrote', data)


if __name__ == '__main__':
    main()

"""Load and check the three settings files a robot build reads: one for the robot, one for the cell, one for the part.

Each is TOML (units in the key names). File paths inside a cell or part file are relative to that file's folder.
`load` returns the parsed tables with `_path`, `_dir` and `_hash` added; `_hash` covers the file's text and the
content of every file it names, so a cache key built from it changes whenever any input does.
"""
import hashlib
import os

try:
    import tomllib
except ImportError:  # Python < 3.11
    import tomli as tomllib

HERE = os.path.dirname(os.path.abspath(__file__))
ROBOTS = os.path.join(HERE, 'settings', 'robots')
DEMO = os.path.join(HERE, 'settings', 'demo')

REQUIRED = {  # kind -> table -> keys every file of that kind must hold
    'robot': {'': ['name'], 'arm': ['a1_mm', 'a2_mm', 'a3_mm', 'd4_mm', 'd6_mm'],
              'limits': ['joint_min_deg', 'joint_max_deg', 'j2_plus_j3_deg', 'top_speed_deg_s']},
    'cell': {'': ['name'], 'shaft': ['axis', 'middles_mm', 'outward'], 'drum': ['radius_mm', 'moonshot_length_mm'],
             'spindle': [], 'motor': ['along_mm', 'radius_mm'], 'boxes': [], 'tool': ['stack_files'],
             'hoses': ['mesh_file', 'side_azimuth_deg', 'capsules'], 'frames': ['home_deg'],
             'program': ['main', 'run_prefix', 'run_comment', 'main_comment', 'title', 'machine', 'frame_comment', 'gap',
                         'gap_comment', 'gap_intro', 'chunk', 'move_form', 'frames'],
             'registers': ['run_uf', 'part_ut', 'drum_pr', 'frame_pr', 'offset_pr', 'standoff_r', 'push_off_r', 'schedule'],
             'rules': ['sleeves', 'band_deg', 'b_gap_mm', 'sanding_mm', 'ceiling_mm', 'thetas_deg', 'travel_mm', 'margin_deg',
                       'singular_deg', 'axis_min_mm', 'j5_tool_deg', 'gaps_mm', 'brush_mm', 'cell_mm', 'hoses_mm',
                       'sleeve_move_mm', 'shift_mm', 'approach_mm', 'first_deg', 'b_guard_mm', 'match_mm', 'lift_mm',
                       'lift_min_mm', 'heights_mm', 'retreat_mm', 'retreat_mm_s', 'end_cnt', 'time_factor', 'min_run_mm',
                       'min_run_share', 'depth_rate_mm_s', 'ups_mm', 'step_mm', 'step_deg', 'dig_mm', 'max_turn_deg',
                       'patch_mm', 'guard_deg', 'dust_objects', 'stand_objects'],
             'check': ['reading_mm', 'reseat_mm', 'first_force_n', 'bag_n_mm', 'touching_mm', 'near_mm', 'turn_listed_deg',
                       'edge_mm', 'gain_hz', 'spring_n_mm', 'force_limit_n', 'threshold_n']},
    'part': {'': ['name'], 'frames': ['part_frame_in_faceplate_xyzwpr', 'moonshot_frame_in', 'model_mm_to_faceplate_mm'],
             'rules': ['floor_mm'], 'blade': ['half_width_mm', 'below_mm'], 'files': ['model_file', 'holder_file', 'scan_file']},
}


class SettingsError(ValueError):
    """A settings file is missing, unreadable or incomplete."""


def load(path, kind):
    """The settings file at `path` of `kind` ('robot', 'cell' or 'part'), checked for its required keys, with every
    `*_file` / `*_files` value turned into an absolute path that must exist."""
    path = os.path.abspath(path)
    with open(path, 'rb') as f:
        raw = f.read()
    try:
        data = tomllib.loads(raw.decode('utf-8'))
    except tomllib.TOMLDecodeError as e:
        raise SettingsError(f'{path}: {e}') from None
    if data.get('kind', kind) != kind:
        raise SettingsError(f'{path}: a {data["kind"]} settings file, not a {kind} one')
    for table, keys in REQUIRED[kind].items():
        if table and table not in data:
            raise SettingsError(f'{path}: lacks the [{table}] table')
        holder = data[table] if table else data
        missing = [k for k in keys if k not in holder]
        if missing:
            raise SettingsError(f'{path}: [{table or "top level"}] lacks {", ".join(missing)}')
    folder = os.path.dirname(path)
    digest = hashlib.blake2b(raw, digest_size=16)

    def resolve(table):
        for key, value in table.items():
            if isinstance(value, dict):
                resolve(value)
            elif key.endswith('_file') or key.endswith('_files'):
                names = value if isinstance(value, list) else [value]
                full = [os.path.normpath(os.path.join(folder, os.path.expanduser(v))) for v in names]
                for p in full:
                    if not os.path.isfile(p):
                        raise SettingsError(f'{path}: {key} names {p}, which does not exist')
                    with open(p, 'rb') as f:
                        digest.update(hashlib.blake2b(f.read(), digest_size=16).digest())
                table[key] = full if isinstance(value, list) else full[0]
    resolve(data)
    data.update(_path=path, _dir=folder, _hash=digest.hexdigest())
    return data

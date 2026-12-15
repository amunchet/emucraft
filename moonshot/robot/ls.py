"""FANUC LS program text: `ls` writes one program, `positions` reads a program's positions back (moved from the
builder's tp.py unchanged)."""
import os
import re
import time
import numpy as np
from scipy.spatial.transform import Rotation


def ls(name, comment, body, points, uf, ut):
    """LS text of program `name`: body lines without their numbers ("J P[1] 30% FINE", "  R[1]=0") and points, each
    (4x4 pose in user frame uf of tool frame ut, CONFIG string) or (six joints in degrees, None)."""
    long = [x for x in body if (x.strip().startswith('!') and len(x.strip()) > 33) or (x.strip().startswith('MESSAGE[') and len(x.strip()) > 32)]
    assert not long, f'{name}: longer than FANUC takes (a comment 32 characters, a message 23): {long}'
    # SOURCE_DATE_EPOCH (seconds, the reproducible-builds convention), if set, is the stamp, so two builds of
    # the same programs are byte-identical; unset, the time of writing, as before
    stamp = time.strftime('DATE %y-%m-%d  TIME %H:%M:%S', time.gmtime(int(os.environ['SOURCE_DATE_EPOCH']) if 'SOURCE_DATE_EPOCH' in os.environ else None))
    text = (f'/PROG  {name}\n/ATTR\nOWNER\t\t= MNEDITOR;\nCOMMENT\t\t= "{comment[:16]}";\nPROG_SIZE\t= 913;\n'
            f'CREATE\t\t= {stamp};\nMODIFIED\t= {stamp};\nFILE_NAME\t= ;\nVERSION\t\t= 0;\nLINE_COUNT\t= {len(body)};\n'
            'MEMORY_SIZE\t= 1197;\nPROTECT\t\t= READ_WRITE;\nTCD:  STACK_SIZE\t= 0,\n      TASK_PRIORITY\t= 50,\n'
            '      TIME_SLICE\t= 0,\n      BUSY_LAMP_OFF\t= 0,\n      ABORT_REQUEST\t= 0,\n      PAUSE_REQUEST\t= 0;\n'
            'DEFAULT_GROUP\t= 1,*,*,*,*;\nCONTROL_CODE\t= 00000000 00000000;\n/MN\n')
    text += ''.join(f'{k + 1:4d}:{line} ;\n' for k, line in enumerate(body)) + '/POS\n'
    for k, (p, config) in enumerate(points):
        if config is None:
            j = [f'J{a + 1}= {p[a]:9.3f} deg' for a in range(6)]
            text += f'P[{k + 1}]{{\n   GP1:\n\tUF : {uf}, UT : {ut},\t\n\t{",	".join(j[:3])},\n\t{",	".join(j[3:])}\n}};\n'
        else:
            w, pp, r = Rotation.from_matrix(p[:3, :3]).as_euler('xyz', degrees=True)
            text += (f"P[{k + 1}]{{\n   GP1:\n\tUF : {uf}, UT : {ut},\t\tCONFIG : '{config}',\n"
                     f'\tX = {p[0, 3]:9.3f}  mm,\tY = {p[1, 3]:9.3f}  mm,\tZ = {p[2, 3]:9.3f}  mm,\n'
                     f'\tW = {w:9.3f} deg,\tP = {pp:9.3f} deg,\tR = {r:9.3f} deg\n}};\n')
    return (text + '/END\n').replace('\n', '\r\n')


def positions(text):
    """The positions of an LS program: {number: (x, y, z, w, p, r array, CONFIG string) or (six joints, None)}."""
    number, out = r'\s*(-?[\d.]+)', {}
    for m in re.finditer(r"P\[(\d+)[^\]]*\]\{[^}]*?CONFIG : '([^']*)',\s*X =" + number + r"\s*mm,\s*Y =" + number +
                         r"\s*mm,\s*Z =" + number + r"\s*mm,\s*W =" + number + r" deg,\s*P =" + number +
                         r" deg,\s*R =" + number, text):
        out[int(m.group(1))] = (np.array([float(v) for v in m.groups()[2:]]), m.group(2))
    for m in re.finditer(r'P\[(\d+)[^\]]*\]\{[^}]*?' + r',\s*'.join(rf'J{a}=' + number + ' deg' for a in range(1, 7)), text):
        out[int(m.group(1))] = (np.array([float(v) for v in m.groups()[1:]]), None)
    return out

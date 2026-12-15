"""The builder's cache: pieces of work saved on disk, each under a key that hashes exactly what it depends on.

A piece's key is the BLAKE2b hash of its stage's context and its own inputs. The context is everything the stage reads
besides the piece's inputs: named parts (the tool frame, a sleeve frame, the robot's lengths and limits, a body's
points, the cell's stand-ins), the rules' numbers by name, and the source of every function that computes it. The
inputs are what the piece is computed from: its poses, joints and heights as their float64 bytes. Change any of them
and the key changes, so that piece alone is computed again. Nothing is invalidated by hand.

Values are pickled (NumPy arrays and Python floats keep every bit) into one SQLite file per cache folder,
pieces.sqlite. A stage computes all its missing pieces in one batch, in the order the uncached code takes them. The
same numbers can differ in their last bit with the size of the batch (OpenBLAS picks its kernels by size), so a cold
cache computes every piece exactly as the build without a cache does.

    store = Store(folder, on)                      # on False: --no-cache, everything computed, nothing read or written
    key = digest(context, inputs...)               # 16 bytes
    values = store.many(stage, keys, compute)      # compute(missing positions) -> their values, in that order
    store.one(stage, key, compute)                 # compute() -> the value
    store.report()                                 # per stage: pieces reused and recomputed
"""
import glob
import hashlib
import inspect
import os
import pickle
import sqlite3
import time
import tokenize

import numpy as np

# every script's lines as they were when this process started (as linecache reads them), so that a script edited
# while a long build runs cannot change the keys of the pieces it has still to compute
LINES = {}
for path in glob.glob(os.path.join(os.path.dirname(os.path.abspath(__file__)), '*.py')):
    with tokenize.open(path) as file:
        LINES[path] = file.readlines()


def source(fn):
    """A function's source, as inspect.getsource gives it, from the lines read when the process started."""
    code = fn.__code__
    if code.co_filename not in LINES:
        return inspect.getsource(fn)
    return ''.join(inspect.getblock(LINES[code.co_filename][code.co_firstlineno - 1:]))


def feed(h, x):
    """Add x to hash h without ambiguity: arrays by dtype, shape and bytes, numbers by their float64 or integer
    value, strings, containers item by item (dicts in key order), functions by their source."""
    if isinstance(x, np.ndarray):
        h.update(b'A' + str(x.dtype).encode() + repr(x.shape).encode())
        h.update(np.ascontiguousarray(x).tobytes())
    elif isinstance(x, (bool, np.bool_)):
        h.update(b'T' if x else b'F')
    elif isinstance(x, (int, np.integer)):
        h.update(b'I' + str(int(x)).encode() + b';')
    elif isinstance(x, (float, np.floating)):
        h.update(b'R' + np.float64(x).tobytes())
    elif isinstance(x, str):
        b = x.encode()
        h.update(b'S' + str(len(b)).encode() + b':' + b)
    elif isinstance(x, bytes):
        h.update(b'Y' + str(len(x)).encode() + b':' + x)
    elif x is None:
        h.update(b'N')
    elif isinstance(x, (tuple, list)):
        h.update(b'L' + str(len(x)).encode() + b'[')
        for v in x:
            feed(h, v)
        h.update(b']')
    elif isinstance(x, dict):
        h.update(b'D' + str(len(x)).encode() + b'{')
        for k in sorted(x, key=repr):
            feed(h, k)
            feed(h, x[k])
        h.update(b'}')
    elif callable(x):
        feed(h, 'source:' + source(x))
    else:
        raise TypeError(f'cannot hash a {type(x).__name__}')


def digest(*parts):
    """16-byte BLAKE2b hash of parts (see feed)."""
    h = hashlib.blake2b(digest_size=16)
    feed(h, parts)
    return h.digest()


class Store:
    """Saved pieces: (stage, key) -> pickled value; counts per stage of pieces reused and recomputed."""

    def __init__(self, folder, on=True):
        self.on, self.folder, self.counts, self.seconds, self.manifest = on, folder, {}, {}, {}
        if on:
            os.makedirs(folder, exist_ok=True)
            self.db = sqlite3.connect(os.path.join(folder, 'pieces.sqlite'))
            self.db.execute('CREATE TABLE IF NOT EXISTS pieces (stage TEXT, key BLOB, value BLOB, PRIMARY KEY (stage, key))'
                            ' WITHOUT ROWID')

    def _get(self, stage, keys):
        """{key: value} of the keys saved under stage."""
        found, keys = {}, list(set(keys))
        for a in range(0, len(keys), 500):
            part = keys[a:a + 500]
            rows = self.db.execute(f'SELECT key, value FROM pieces WHERE stage = ? AND key IN ({",".join("?" * len(part))})',
                                   [stage] + part)
            found.update((bytes(k), pickle.loads(v)) for k, v in rows)
        return found

    def many(self, stage, keys, compute, ids=None):
        """Values of the pieces `keys` of `stage`, in order: those saved read back, the others computed together by
        compute(positions) (a list of their values in the order of the positions, which keep the keys' order; a key
        met twice is computed twice, as the code without the cache does) and saved. ids: what each piece is (a move,
        a step, a run's end), kept with its key in the manifest that the key tests compare."""
        t, keys = time.time(), list(keys)
        if ids is not None:
            self.manifest.setdefault(stage, []).extend((i, k.hex()) for i, k in zip(ids, keys))
        found = self._get(stage, keys) if self.on and keys else {}
        missing = [i for i, k in enumerate(keys) if k not in found]
        values = compute(missing) if missing else []
        assert len(values) == len(missing), f'{stage}: {len(values)} values for {len(missing)} pieces'
        new = dict(zip([keys[i] for i in missing], values))
        if self.on and new:
            self.db.executemany('INSERT OR REPLACE INTO pieces VALUES (?, ?, ?)',
                                [(stage, k, pickle.dumps(v, protocol=5)) for k, v in new.items()])
            self.db.commit()
        reused, done = self.counts.get(stage, (0, 0))
        self.counts[stage] = (reused + len(keys) - len(missing), done + len(missing))
        self.seconds[stage] = self.seconds.get(stage, 0.0) + time.time() - t
        by_position = dict(zip(missing, values))
        return [by_position[i] if i in by_position else found[k] for i, k in enumerate(keys)]

    def one(self, stage, key, compute, id=None):
        """The value of one piece: saved, or compute() and saved."""
        return self.many(stage, [key], lambda missing: [compute()], None if id is None else [id])[0]

    def report(self):
        """{stage: {'reused': n, 'recomputed': n, 'seconds': s}} and one printed line per stage."""
        out = {stage: {'reused': r, 'recomputed': c, 'seconds': round(self.seconds[stage], 1)} for stage, (r, c) in self.counts.items()}
        for stage, v in out.items():
            print(f'cache {stage}: {v["reused"]} reused, {v["recomputed"]} recomputed ({v["seconds"]} s)'
                  + ('' if self.on else ' [--no-cache]'), flush=True)
        return out

    def size(self):
        """Bytes on disk and pieces saved, per stage."""
        if not self.on:
            return {}
        rows = self.db.execute('SELECT stage, COUNT(*), SUM(LENGTH(value)) FROM pieces GROUP BY stage').fetchall()
        return {'file_bytes': os.path.getsize(os.path.join(self.folder, 'pieces.sqlite')),
                'stages': {s: {'pieces': n, 'value_bytes': b} for s, n, b in rows}}

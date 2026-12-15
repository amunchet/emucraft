"""Wall-clock timing of a script's stages (where a build's and a check's hours go).

    stage = Stages()      # the clock starts here
    stage('routes')       # closes the stage running, if any, and starts this one
    stage.write(path)     # closes the last stage; writes every stage's start, end and seconds, and the totals by name

A stage named again (check.py's, once per sleeve and stand-off) adds up in the totals.
"""
import json
import time


def utc(seconds):
    """ISO time (UTC, to the second) of a wall-clock time."""
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(seconds))


class Stages:
    """The stages of one run of a script, in order: name, start and end (wall clock, seconds)."""

    def __init__(self, start=None):
        self.start = time.time() if start is None else start
        self.rows, self.open = [], None

    def __call__(self, name, **where):
        """Close the stage running and start `name` (None: close only); `where` is kept with it (sleeve, stand-off)."""
        now = time.time()
        begin = now if self.open or self.rows else self.start  # the first stage starts with the clock
        if self.open:
            self.open['end'] = now
            self.rows.append(self.open)
        self.open = {'stage': name, **where, 'start': begin} if name else None

    def write(self, path, **extra):
        """Close the last stage and write the timing to `path` (JSON): every stage and the totals by name."""
        self(None)
        end = max([r['end'] for r in self.rows], default=time.time())
        totals = {}
        for r in self.rows:
            totals[r['stage']] = totals.get(r['stage'], 0.0) + r['end'] - r['start']
        json.dump({'start': utc(self.start), 'end': utc(end), 'seconds': round(end - self.start, 1), **extra,
                   'totals_s': {k: round(v, 1) for k, v in totals.items()},
                   'stages': [{**{k: v for k, v in r.items() if k not in ('start', 'end')}, 'start': utc(r['start']),
                               'end': utc(r['end']), 'seconds': round(r['end'] - r['start'], 1)} for r in self.rows]},
                  open(path, 'w'), indent=1)

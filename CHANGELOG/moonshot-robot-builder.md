# Changelog: Robot builder into Moonshot

- Armada session: `Job 34 - Robot builder into Moonshot`
- Branch: `moonshot-robot-builder`
- Base branch: `master`
- Started: 2026-12-15 07:48 UTC

Entries are appended newest last, each stamped with the Central and UTC date and time.

## 2026-12-15 02:14 CST (2026-12-15 08:14 UTC)
Moved the sanding-cell robot builder (plan to FANUC LS programs, its checker and its cache) out of standalone
scripts and into Moonshot, as the `moonshot.robot` subpackage.
- **What moved.** `python -m moonshot.robot build|check|coverage|bridges` now covers the builder and the
  checker, the robot math, the LS writer, the cache and its stage timing, the cell's stand-ins and carried
  bodies, and the coverage and bridge-move reports.
- **Unchanged.** The builder's and checker's algorithms, their order and their float arithmetic. Their bodies
  are the original scripts', inside `build()` and `check()`.
- **Settings files.** Every number describing the robot, the cell or the part now comes from a TOML settings
  file (`--robot`, `--cell`, `--part`), with units in the key names.
- **Bundled robots.** Settings for the FANUC M-710iC/50 and the LR Mate 200iD.
- **Demo.** A made-up demo cell and part, with Moonshot's own plan for the part.
- **Cache keys.** They now include the settings files' content, and every file those settings name.
- **Proof.** On the original cell, a slice of the plan built from the settings gives LS files and a check.json
  byte-identical to the original builder's.
- **Outside the subpackage:**
  - `pyproject.toml`: the new package and its data;
  - the two READMEs: how to run it;
  - `tests/moonshot/test_robot.py` and its LR Mate reference poses.

## 2026-12-15 02:47 CST (2026-12-15 08:47 UTC)
CI: the Python 3.9 test job now runs on ubuntu-24.04. GitHub's `ubuntu-latest` image is now Ubuntu 26.04, and
setup-python has no Python 3.9 build for it, so that job failed at setup on any branch, master included. The
Python 3.12 job and the Moonshot job stay on `ubuntu-latest`.

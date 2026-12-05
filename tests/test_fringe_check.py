"""fringe_check.py needs numpy + Pillow, which the app's test env lacks: run it (and build the
synthetic images) in a subprocess with any Python that has both (env FRINGE_PYTHON overrides)."""
import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "skills/asset-pipeline/scripts/fringe_check.py"


def _find_python():
    cands = [os.environ.get("FRINGE_PYTHON"), sys.executable, shutil.which("python3"),
             "/Users/arshiajahan/anaconda3/bin/python"]
    for c in cands:
        if not c or not Path(c).exists():
            continue
        r = subprocess.run([c, "-c", "import numpy, PIL"], capture_output=True)
        if r.returncode == 0:
            return c
    return None


PY = _find_python()
pytestmark = pytest.mark.skipif(PY is None, reason="no Python with numpy+Pillow found (set FRINGE_PYTHON)")

MAKE = r'''
import sys, numpy as np
from PIL import Image
path, fringe = sys.argv[1], sys.argv[2] == "1"
a = np.zeros((24, 24, 4), np.uint8)
a[6:18, 6:18] = (40, 160, 60, 255)
if fringe:
    a[5, 6:18] = (255, 0, 255, 120)
    a[18, 6:18] = (255, 0, 255, 120)
    a[6:18, 5] = (250, 20, 250, 100)
    a[6:18, 18] = (250, 20, 250, 100)
    a[6:18, 6] = (230, 60, 230, 255)
    a[6:18, 17] = (230, 60, 230, 255)
Image.fromarray(a, "RGBA").save(path)
'''


def sprite(path, fringe):
    subprocess.run([PY, "-c", MAKE, str(path), "1" if fringe else "0"], check=True)


def run(*args):
    return subprocess.run([PY, str(SCRIPT), *map(str, args)], capture_output=True, text=True)


def digest(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def test_clean_passes_and_fringed_fails(tmp_path):
    sprite(tmp_path / "clean.png", False)
    sprite(tmp_path / "bad.png", True)
    ok = run(tmp_path / "clean.png")
    bad = run(tmp_path / "bad.png")
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert "PASS" in ok.stdout
    assert bad.returncode == 1, bad.stdout + bad.stderr
    assert "FAIL" in bad.stdout


def test_fix_writes_clean_copy_and_keeps_original(tmp_path):
    src = tmp_path / "in"
    src.mkdir()
    sprite(src / "bad.png", True)
    before = digest(src / "bad.png")
    out = tmp_path / "out"
    r = run(src, "--fix", "--out", out)
    assert r.returncode == 1, r.stdout + r.stderr
    assert digest(src / "bad.png") == before
    assert (out / "bad.png").exists()
    assert run(out / "bad.png").returncode == 0


def test_fix_requires_out(tmp_path):
    sprite(tmp_path / "a.png", True)
    assert run(tmp_path / "a.png", "--fix").returncode == 2

#!/usr/bin/env python3
"""Key-colour fringe/haze check for cut-out PNGs (default key: magenta #FF00FF).

Per image reports:
  fringe %  = edge pixels (semi-transparent, or opaque next to transparency) whose colour is close to the key
  haze %    = opaque pixels strongly tinted toward the key
and a PASS/FAIL line. Exit 0 when all pass, 1 when any fails, 2 on usage/dependency error.
--fix writes cleaned copies to --out (originals untouched): despill, erode alpha 1px, zero weak alpha.

  fringe_check.py art/*.png art_dir/ [--key '#FF00FF'] [--tolerance 90] [--max-fringe 2] [--max-haze 0.5]
                  [--fix --out cleaned/]
"""
import argparse
import sys
from pathlib import Path

try:
    import numpy as np
    from PIL import Image
except ImportError as e:  # pragma: no cover
    print(f"fringe_check: missing dependency ({e.name}); install with: pip install pillow numpy")
    sys.exit(2)

WEAK_ALPHA = 24      # alpha below this is zeroed by --fix
HAZE_TINT = 0.5      # opaque pixel counts as haze when key-tint exceeds this


def parse_key(text):
    t = text.lstrip("#")
    if len(t) != 6:
        raise ValueError(f"bad key colour {text!r}")
    return np.array([int(t[i:i + 2], 16) for i in (0, 2, 4)], dtype=np.float32)


def tint(rgb, key):
    """0..1: how far a colour is pulled toward the key hue (chroma projected on the key direction)."""
    k = key - key.mean()
    kn = float(np.linalg.norm(k))
    if kn < 1e-6:
        return np.zeros(rgb.shape[:2], dtype=np.float32)
    c = rgb - rgb.mean(axis=2, keepdims=True)
    return np.clip((c @ (k / kn)) / (kn * 0.9), 0, 1)


def shifted(arr, r, fn):
    """Combine the (2r+1)^2 shifted views of a padded 2D array with fn(acc, view)."""
    h, w = arr.shape[0] - 2 * r, arr.shape[1] - 2 * r
    acc = None
    for dy in range(-r, r + 1):
        for dx in range(-r, r + 1):
            v = arr[r + dy:r + dy + h, r + dx:r + dx + w]
            acc = v.copy() if acc is None else fn(acc, v)
    return acc


def analyse(rgba, key, tol):
    rgb = rgba[..., :3].astype(np.float32)
    a = rgba[..., 3]
    keyish = np.linalg.norm(rgb - key, axis=2) <= tol
    near_t = shifted(np.pad(a == 0, 1, constant_values=True), 1, np.logical_or)
    edge = (a > 0) & ((a < 255) | near_t)
    opaque = a == 255
    fringe_n = int((edge & keyish).sum())
    haze_n = int((opaque & (keyish | (tint(rgb, key) > HAZE_TINT))).sum())
    return (100.0 * fringe_n / max(int(edge.sum()), 1),
            100.0 * haze_n / max(int(opaque.sum()), 1), fringe_n, haze_n)


def despill(rgba, key, tol):
    out = rgba.copy()
    rgb = out[..., :3].astype(np.float32)
    a = shifted(np.pad(out[..., 3], 1, mode="edge"), 1, np.minimum)  # erode alpha 1px
    a[a < WEAK_ALPHA] = 0
    bad = ((np.linalg.norm(rgb - key, axis=2) <= tol) | (tint(rgb, key) > HAZE_TINT)) & (a > 0)
    clean = ((a == 255) & ~bad).astype(np.float32)
    for r in (1, 2, 3, 4):  # fill from the mean of nearby clean pixels, widening the window
        if not bad.any():
            break
        cnt = shifted(np.pad(clean, r), r, np.add)
        acc = shifted(np.pad(rgb * clean[..., None], ((r, r), (r, r), (0, 0))), r, np.add)
        fill = bad & (cnt > 0)
        rgb[fill] = acc[fill] / cnt[fill][:, None]
        bad &= ~fill
    if bad.any():  # nothing clean nearby: luminance grey
        rgb[bad] = rgb[bad].mean(axis=1, keepdims=True)
    out[..., :3] = np.clip(rgb, 0, 255).astype(np.uint8)
    out[..., 3] = a
    out[a == 0, :3] = 0
    return out


def collect(paths):
    files = []
    for p in map(Path, paths):
        if p.is_dir():
            files += sorted(p.rglob("*.png"))
        elif p.is_file():
            files.append(p)
        else:
            print(f"fringe_check: not found: {p}")
    return files


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("paths", nargs="+")
    ap.add_argument("--key", default="#FF00FF")
    ap.add_argument("--tolerance", type=float, default=90.0, help="RGB distance counted as key colour")
    ap.add_argument("--max-fringe", type=float, default=2.0, help="max %% key-coloured edge pixels")
    ap.add_argument("--max-haze", type=float, default=0.5, help="max %% key-tinted opaque pixels")
    ap.add_argument("--fix", action="store_true")
    ap.add_argument("--out", help="output folder for --fix (required with --fix)")
    a = ap.parse_args(argv)
    if a.fix and not a.out:
        print("fringe_check: --fix needs --out <folder>")
        return 2
    try:
        key = parse_key(a.key)
    except ValueError as e:
        print(f"fringe_check: {e}")
        return 2
    files = collect(a.paths)
    if not files:
        print("fringe_check: no PNG files")
        return 2
    out_dir = Path(a.out).resolve() if a.fix else None
    failed = 0
    for f in files:
        rgba = np.array(Image.open(f).convert("RGBA"))
        fr, hz, fn, hn = analyse(rgba, key, a.tolerance)
        ok = fr <= a.max_fringe and hz <= a.max_haze
        failed += not ok
        print(f"{'PASS' if ok else 'FAIL'} {f} fringe={fr:.1f}% ({fn}px) haze={hz:.1f}% ({hn}px)")
        if a.fix and not ok:
            dst = out_dir / f.name
            if dst.resolve() == f.resolve():
                print(f"SKIP {f}: --out would overwrite the original")
                continue
            out_dir.mkdir(parents=True, exist_ok=True)
            fixed = despill(rgba, key, a.tolerance)
            Image.fromarray(fixed, "RGBA").save(dst)
            fr2, hz2, _, _ = analyse(fixed, key, a.tolerance)
            print(f"FIXED {dst} fringe={fr2:.1f}% haze={hz2:.1f}%")
    print(f"RESULT: {'OK' if not failed else 'FAIL'} checked={len(files)} failed={failed}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

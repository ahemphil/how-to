"""Score frame-to-frame noise flicker ("boiling") in one or more folders of PNG frames. Lower is steadier.

    <BLENDER_DIR>/<VERSION>/python/bin/python3.13 flicker_score.py <PNG_DIR> [<PNG_DIR> ...] [--frames A-B]

Each folder is scored on the frames all the folders share, so two versions of the same shot compare fairly.

Per frame t, on 8x8-pixel block means of luminance (0-255, ITU-R 601 weights):
  r = S[t] - (S[t-1] + S[t+1]) / 2      the second temporal difference: steady change and linear fades cancel
  static_rms   rms of r over "static" blocks, those that change less than 1 level from t-1 to t+1. Camera motion
               mostly drops out, so what is left is noise boiling. The score is the median over frames.
  static_frac  share of blocks counted as static. Under about 20%, static_rms rests on few blocks: trust it less.
  pump         median |r| of the whole-frame mean: overall brightness pumping.
"""
import os
import re
import sys

import numpy as np
import OpenImageIO as oiio

B, STATIC = 8, 1.0


def frames_in(d):
    out = {}
    for n in os.listdir(d):
        m = re.search(r"(\d+)\.png$", n)
        if m:
            out[int(m.group(1))] = os.path.join(d, n)
    return out


def load(path):
    px = oiio.ImageBuf(path).get_pixels(oiio.FLOAT)[..., :3] * 255.0
    y = px[..., 0] * 0.299 + px[..., 1] * 0.587 + px[..., 2] * 0.114
    h, w = y.shape
    return y[:h // B * B, :w // B * B].reshape(h // B, B, w // B, B).mean((1, 3))


def score(paths):
    S = np.stack([load(p) for p in paths])
    r = S[1:-1] - 0.5 * (S[:-2] + S[2:])
    st = np.abs(S[2:] - S[:-2]) < STATIC
    srms = [float(np.sqrt((r[i][st[i]] ** 2).mean())) for i in range(len(r)) if st[i].any()]
    g = S.mean((1, 2))
    pump = np.abs(g[1:-1] - 0.5 * (g[:-2] + g[2:]))
    return (float(np.median(srms)) if srms else float("nan"), float(st.mean()), float(np.median(pump)))


def main():
    args = sys.argv[1:]
    rng = None
    if "--frames" in args:
        i = args.index("--frames")
        rng = tuple(int(v) for v in args[i + 1].split("-"))
        args = args[:i] + args[i + 2:]
    if not args:
        print(__doc__)
        sys.exit(1)
    sets = [frames_in(d) for d in args]
    common = sorted(set.intersection(*(set(s) for s in sets)))
    if rng:
        common = [f for f in common if rng[0] <= f <= rng[1]]
    if len(common) < 3:
        raise SystemExit("need at least 3 frames that every folder has (found %d)" % len(common))
    gaps = [b for a, b in zip(common, common[1:]) if b != a + 1]
    if gaps:
        raise SystemExit("the frames must be consecutive: gap before frame %d (use --frames to pick one run)" % gaps[0])
    print("frames %d-%d (%d)" % (common[0], common[-1], len(common)))
    print("%-40s %10s %12s %8s" % ("folder", "static_rms", "static_frac", "pump"))
    for d, s in zip(args, sets):
        srms, frac, pump = score([s[f] for f in common])
        print("%-40s %10.3f %11.0f%% %8.3f" % (os.path.basename(os.path.normpath(d)), srms, 100 * frac, pump))


if __name__ == "__main__":
    main()

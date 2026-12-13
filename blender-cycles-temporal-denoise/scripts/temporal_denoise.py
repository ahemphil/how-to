"""Multi-frame temporal denoising for Cycles animations: motion-compensated averaging of the noisy frames, then OIDN.

Run it with Blender's own bundled Python, which already has numpy, OpenImageIO, Blender's OCIO config and the OIDN
library (nothing to install):

    <BLENDER_DIR>/<VERSION>/python/bin/python3.13 temporal_denoise.py <EXR_DIR> <OUT_DIR> [options]

<EXR_DIR> holds the multilayer EXRs and frames.json written by prepare_render.py.

    --frames A-B        only these frames (default: every frame in frames.json)
    --radius R          neighbours each side (default 2: 5 frames in all)
    --method M          B1 (default): average the warped noisy neighbours, then OIDN
                        B0: OIDN on each frame alone (the single-frame result, for comparison)
    --firefly K         B1: before averaging, limit each warped sample to K times the median brightness of the samples
                        that see the same surface (default 4; 0 turns it off). Fireflies come and go between frames;
                        real highlights stay in most frames, set the median and are kept
    --exclude-groups G  comma-separated light groups to keep out of the average (light that changes without moving:
                        flashing or shader-animated emitters); each is denoised alone from its own frame
    --linear            write scene-linear 32-bit EXRs (no exposure or view transform) instead of 8-bit PNGs
    --threads N         OIDN threads (default 0: all cores)
    --force             redo frames whose output exists (default: skip them, so a stopped run resumes)

For each frame t:
1. Warp each neighbour's noisy colour onto frame t with the Vector pass, chained one frame at a time, nearest pixel.
2. Weight each warped pixel by agreement in depth (Z pass, within 5%) and normal (cos > 0.9); off-screen -> 0.
3. Limit fireflies (--firefly): scale each sample down, hue kept, to at most K times the median luminance of the
   samples that agree (weight > 0.5); where fewer than 3 agree, the reference is frame t's own 3x3 median.
4. Average with frame t, then denoise with OIDN (quality HIGH, prefilter ACCURATE, as Cycles does) using frame t's
   albedo and normal.
5. Add the compositor's effects back (Composite minus the denoised Combined of frame t), then apply the frame's
   exposure and view transform from frames.json and write the PNG.
The window never crosses a cut: it stays inside the frame's shot and shifts at the shot's ends.
"""
import ctypes
import json
import os
import sys
import time

import numpy as np
import OpenImageIO as oiio

# Blender's OCIO config and OIDN library, found from the Blender Python running this script:
# <BLENDER_DIR>/<VERSION>/python/bin/python3.13 -> <BLENDER_DIR>/<VERSION>/datafiles/... and <BLENDER_DIR>/lib/
_VER_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(sys.executable))))
OCIO = os.environ.get("TD_OCIO", os.path.join(_VER_DIR, "datafiles", "colormanagement", "config.ocio"))
OIDN_LIB = os.environ.get("TD_OIDN_LIB", os.path.join(os.path.dirname(_VER_DIR), "lib", "libOpenImageDenoise.so.2"))
GROUP_MIN = 1e-5    # an excluded light group under this share of the frame's light stays in the average
REQUIRED = ["ViewLayer.Noisy Image", "ViewLayer.Combined", "ViewLayer.Denoising Albedo",
            "ViewLayer.Denoising Normal", "ViewLayer.Depth", "ViewLayer.Vector"]


# ---------------------------------------------------------------- EXR
class Frame:
    """One frame's passes as float32 arrays, row 0 at the top."""

    def __init__(self, path, exclude_groups=()):
        inp = oiio.ImageInput.open(path)
        if inp is None:
            raise RuntimeError("cannot read %s: %s" % (path, oiio.geterror()))
        chans, sub = {}, 0
        while inp.seek_subimage(sub, 0):            # Blender writes one EXR part per pass
            spec = inp.spec()
            px = inp.read_image(sub, 0, 0, spec.nchannels, oiio.FLOAT)
            px = px.reshape(spec.height, spec.width, spec.nchannels)
            for i, n in enumerate(spec.channelnames):
                chans[n] = px[..., i]
            sub += 1
        inp.close()
        layers = {n.rsplit(".", 1)[0] for n in chans}
        missing = [p for p in REQUIRED if p not in layers]
        if missing:
            raise RuntimeError("missing pass(es) in %s: %s (run prepare_render.py before rendering)" % (
                path, ", ".join(missing)))
        self.h, self.w = next(iter(chans.values())).shape

        def ch(layer, comps):
            return np.stack([chans["%s.%s" % (layer, c)] for c in comps], -1)
        self.noisy = ch("ViewLayer.Noisy Image", "RGB")
        self.denoised = ch("ViewLayer.Combined", "RGB")
        self.composite = ch("Composite.Combined", "RGB") if "Composite.Combined" in layers else None
        self.albedo = ch("ViewLayer.Denoising Albedo", "RGB")
        self.normal = ch("ViewLayer.Denoising Normal", "XYZ")
        self.vector = ch("ViewLayer.Vector", "XYZW")
        # the plain Z pass: the first surface hit. (The Denoising Depth is no use here: volumes scatter it.)
        # Pixels with no surface (sky, world, volume only) are 1e10: set to inf, they match only each other.
        z = chans["ViewLayer.Depth.Z"]
        self.z = np.where(z < 1e9, z, np.inf).astype(np.float32)
        ref = max(float(self.noisy.mean()), 1e-12)
        self.groups = []
        for g in exclude_groups:
            layer = "ViewLayer.Combined_%s" % g
            if layer not in layers:
                raise RuntimeError("light group pass %s not in %s (check the name in View Layer Properties > "
                                   "Light Groups; it is case-sensitive)" % (layer, path))
            img = ch(layer, "RGB")
            if float(img.mean()) >= GROUP_MIN * ref:
                self.groups.append(img)
        self.temporal = self.noisy                  # what gets averaged: the noisy image less the excluded groups
        for g in self.groups:
            self.temporal = self.temporal - g


# ---------------------------------------------------------------- OIDN through ctypes
class OIDN:
    QUALITY = {"FAST": 4, "BALANCED": 5, "HIGH": 6}

    def __init__(self, threads=0):
        L = self.L = ctypes.CDLL(OIDN_LIB)
        L.oidnNewDevice.restype = ctypes.c_void_p
        L.oidnNewDevice.argtypes = [ctypes.c_int]
        for f in ("oidnCommitDevice", "oidnCommitFilter", "oidnExecuteFilter", "oidnReleaseFilter"):
            getattr(L, f).argtypes = [ctypes.c_void_p]
        L.oidnNewFilter.restype = ctypes.c_void_p
        L.oidnNewFilter.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
        L.oidnSetSharedFilterImage.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_int]\
            + [ctypes.c_size_t] * 5
        L.oidnSetFilterBool.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_bool]
        L.oidnSetFilterInt.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
        L.oidnSetDeviceInt.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
        L.oidnGetDeviceError.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_char_p)]
        self.dev = L.oidnNewDevice(1)               # 1 = CPU
        if threads:
            L.oidnSetDeviceInt(self.dev, b"numThreads", threads)
        L.oidnCommitDevice(self.dev)
        self._check()

    def _check(self):
        msg = ctypes.c_char_p()
        if self.L.oidnGetDeviceError(self.dev, ctypes.byref(msg)) != 0:
            raise RuntimeError("OIDN: %s" % msg.value)

    def _run(self, images, flags, quality="HIGH"):
        L = self.L
        f = L.oidnNewFilter(self.dev, b"RT")
        keep = []
        for name, arr in images.items():
            a = np.ascontiguousarray(arr, dtype=np.float32)
            keep.append(a)
            L.oidnSetSharedFilterImage(f, name.encode(), a.ctypes.data, 3, a.shape[1], a.shape[0], 0, 0, 0)  # FLOAT3
        for k, v in flags.items():
            L.oidnSetFilterBool(f, k.encode(), v)
        L.oidnSetFilterInt(f, b"quality", self.QUALITY[quality])
        L.oidnCommitFilter(f)
        L.oidnExecuteFilter(f)
        self._check()
        L.oidnReleaseFilter(f)
        return keep[-1]                             # "output" is passed last

    def clean_aux(self, albedo, normal):
        """The ACCURATE prefilter: denoise the albedo and normal once a frame, then pass them as clean."""
        h, w = albedo.shape[:2]
        return (self._run({"albedo": albedo, "output": np.zeros((h, w, 3), np.float32)}, {}),
                self._run({"normal": normal, "output": np.zeros((h, w, 3), np.float32)}, {}))

    def denoise(self, color, aux):
        h, w = color.shape[:2]
        return self._run({"color": color, "albedo": aux[0], "normal": aux[1],
                          "output": np.zeros((h, w, 3), np.float32)}, {"hdr": True, "cleanAux": True})


# ---------------------------------------------------------------- output
def to_display(lin, exposure, view, look, display):
    """Scene-linear RGB -> display 0-1, as Blender shows it: exposure, then the view transform and look (OCIO)."""
    h, w = lin.shape[:2]
    a = np.ascontiguousarray(lin * (2.0 ** exposure), dtype=np.float32)
    src = oiio.ImageBuf(oiio.ImageSpec(w, h, 3, oiio.FLOAT))
    src.set_pixels(oiio.ROI(0, w, 0, h, 0, 1, 0, 3), a)
    dst = oiio.ImageBufAlgo.ociodisplay(src, display, view, fromspace="Linear Rec.709",
                                        looks="" if look in ("", "None") else look, colorconfig=OCIO)
    if dst.has_error:
        raise RuntimeError("OCIO: %s" % dst.geterror())
    return np.clip(dst.get_pixels(oiio.FLOAT), 0, 1)


def write_image(path, rgb, linear):
    h, w = rgb.shape[:2]
    out = oiio.ImageOutput.create(path)
    if linear:
        spec = oiio.ImageSpec(w, h, 3, oiio.FLOAT)
        spec.attribute("compression", "zip")
        out.open(path, spec)
        out.write_image(np.ascontiguousarray(rgb, dtype=np.float32))
    else:
        out.open(path, oiio.ImageSpec(w, h, 3, oiio.UINT8))
        out.write_image(np.ascontiguousarray(np.round(np.clip(rgb, 0, 1) * 255).astype(np.uint8)))
    out.close()


# ---------------------------------------------------------------- motion
def _blur(a, s):
    """Separable box blur, 3 passes (about gaussian), edges clamped."""
    for _ in range(3):
        for ax in (0, 1):
            c = np.cumsum(np.pad(a, [(s + 1, s) if i == ax else (0, 0) for i in range(a.ndim)], mode="edge"), axis=ax)
            n = a.shape[ax]
            a = (np.take(c, np.arange(2 * s + 1, 2 * s + 1 + n), axis=ax) - np.take(c, np.arange(0, n), axis=ax)) / (2 * s + 1)
    return a


def fill_vectors(v):
    """Cycles gives volume-only pixels (clouds, mist) zero vectors. Fill them from the valid vectors around them
    (normalized convolution at growing radii)."""
    valid = (np.abs(v).sum(-1) > 1e-6).astype(np.float32)
    if valid.mean() > 0.999:
        return v
    out = v.copy()
    for s in (8, 24, 64):
        num = _blur(v * valid[..., None], s)
        den = _blur(valid, s)[..., None]
        fill = num / np.maximum(den, 1e-6)
        m = (valid < 0.5) & (den[..., 0] > 0.02)
        out[m] = fill[m]
        valid = np.maximum(valid, m.astype(np.float32))
    return out


def _nearest(img, x, y):
    h, w = img.shape[:2]
    return img[np.clip(np.rint(y), 0, h - 1).astype(np.int32), np.clip(np.rint(x), 0, w - 1).astype(np.int32)]


def warp_positions(S, t, offsets):
    """{offset: (x, y)}: where each pixel of frame t is in frame t+offset, chained one frame at a time.
    Cycles' Vector pass: XY is the motion to the previous frame, ZW to the next. With row 0 at the top, pixel
    (x, row) was at (x + X, row - Y) in the previous frame and is at (x - Z, row + W) in the next."""
    c = S[t]
    yy, xx = np.mgrid[0:c.h, 0:c.w].astype(np.float32)
    pos = {0: (xx, yy)}
    for d in (-1, 1):
        reach = max([abs(o) for o in offsets if o * d > 0], default=0)
        x, y = xx, yy
        for k in range(1, reach + 1):
            src = S[t + d * (k - 1)]
            v = src.vfill if k == 1 else _bilinear(src.vfill, x, y)
            if d < 0:
                x, y = x + v[..., 0], y - v[..., 1]
            else:
                x, y = x - v[..., 2], y + v[..., 3]
            if d * k in offsets:
                pos[d * k] = (x, y)
    return pos


def _bilinear(img, x, y):
    h, w = img.shape[:2]
    x = np.clip(x, 0, w - 1.001)
    y = np.clip(y, 0, h - 1.001)
    x0, y0 = np.floor(x).astype(np.int32), np.floor(y).astype(np.int32)
    fx, fy = (x - x0)[..., None], (y - y0)[..., None]
    return (img[y0, x0] * (1 - fx) * (1 - fy) + img[y0, x0 + 1] * fx * (1 - fy)
            + img[y0 + 1, x0] * (1 - fx) * fy + img[y0 + 1, x0 + 1] * fx * fy)


LUM = np.array([0.2126, 0.7152, 0.0722], np.float32)


def median3(img):
    """3x3 median of a 2-D array, edges repeated."""
    p = np.pad(img, 1, mode="edge")
    h, w = img.shape
    return np.median(np.stack([p[i:i + h, j:j + w] for i in range(3) for j in range(3)]), 0)


def firefly_limit(samples, k):
    """Fireflies are single samples far brighter than the same surface in the neighbouring frames. Scale each sample
    (frame t's own included) down, hue kept, to at most k times the median luminance of the samples that see the same
    surface (weight > 0.5). A real highlight shows in most frames and sets the median, so it stays. Where fewer than
    3 samples agree (occlusion, a shot's ends), the reference is frame t's own 3x3 median instead."""
    cols = [s for s, _ in samples]
    lum = np.stack([s @ LUM for s in cols])
    ok = np.stack([w > 0.5 for _, w in samples])
    with np.errstate(invalid="ignore"):
        ref = np.nanmedian(np.where(ok, lum, np.nan), axis=0)
    ref = np.where(ok.sum(0) >= 3, ref, median3(lum[0]))
    cap = k * np.maximum(ref, 1e-4)
    return [c * np.minimum(1.0, cap / np.maximum(l, 1e-6)).astype(np.float32)[..., None] for c, l in zip(cols, lum)]


def average_noisy(S, t, offsets, depth_tol=0.05, normal_min=0.9, firefly=4.0):
    """Frame t's noisy colour averaged with its warped, weighted neighbours: (average, weight sum per pixel).
    firefly: limit each sample to that many times the agreeing samples' median first (0 or None: off)."""
    c = S[t]
    pos = warp_positions(S, t, offsets)
    cinf = ~np.isfinite(c.z)
    samples = [(c.temporal, np.ones((c.h, c.w), np.float32))]
    for o in offsets:
        n, (x, y) = S[t + o], pos[o]
        inb = (x >= 0) & (x <= c.w - 1) & (y >= 0) & (y <= c.h - 1)
        d, nn = _nearest(n.z, x, y), _nearest(n.normal, x, y)
        with np.errstate(invalid="ignore"):
            rel = np.abs(d - c.z) / np.maximum(np.abs(c.z), 1e-3)
        dw = np.where(cinf, (~np.isfinite(d)).astype(np.float32),
                      np.where(np.isfinite(d), np.exp(-(np.nan_to_num(rel, nan=1e3, posinf=1e3) / depth_tol) ** 2), 0.0))
        cos = (nn * c.normal).sum(-1) / np.maximum(np.linalg.norm(nn, axis=-1) * np.linalg.norm(c.normal, axis=-1), 1e-6)
        nw = np.where(cinf, 1.0, (cos > normal_min).astype(np.float32))
        w = (inb * dw * nw).astype(np.float32)
        # nearest pixel, never bilinear: bilinear blurs the noise into blotches that OIDN keeps as detail
        samples.append((_nearest(n.temporal, x, y), w))
    cols = firefly_limit(samples, firefly) if firefly else [s for s, _ in samples]
    acc, wsum = cols[0].copy(), samples[0][1].copy()
    for col, (_, w) in zip(cols[1:], samples[1:]):
        acc += col * w[..., None]
        wsum += w
    return acc / wsum[..., None], wsum


# ---------------------------------------------------------------- driver
class Seq:
    """Frames read on demand and cached, with their vectors filled."""

    def __init__(self, fmt, groups):
        self.fmt, self.groups, self.cache = fmt, groups, {}

    def __getitem__(self, f):
        if f not in self.cache:
            fr = Frame(self.fmt % f, self.groups)
            fr.vfill = fill_vectors(fr.vector)
            self.cache[f] = fr
        return self.cache[f]

    def keep(self, lo, hi):
        for k in [k for k in self.cache if not lo <= k <= hi]:
            del self.cache[k]


def have(path):
    return os.path.exists(path) and os.path.getsize(path) > 0     # an empty file is a placeholder, not a frame


def window(t, a, b, radius):
    """The 2*radius neighbour offsets of frame t inside its shot [a, b], nearest first, shifted at the ends."""
    cand = sorted((o for o in range(-2 * radius, 2 * radius + 1) if o and a <= t + o <= b), key=lambda o: (abs(o), o))
    return sorted(cand[:2 * radius])


def main():
    args = sys.argv[1:]
    if len(args) < 2 or args[0].startswith("-"):
        print(__doc__)
        sys.exit(1)
    exr_dir, out_dir = args[0], args[1]
    opt = {"--frames": None, "--radius": "2", "--method": "B1", "--threads": "0", "--exclude-groups": "", "--firefly": "4"}
    for k in opt:
        if k in args:
            opt[k] = args[args.index(k) + 1]
    force, linear = "--force" in args, "--linear" in args
    radius, method = int(opt["--radius"]), opt["--method"].upper()
    firefly = float(opt["--firefly"])
    if method not in ("B0", "B1"):
        raise SystemExit("--method must be B1 or B0")
    groups = [g for g in opt["--exclude-groups"].split(",") if g]
    meta = json.load(open(os.path.join(exr_dir, "frames.json")))
    prefix, pad = meta.get("prefix", "frame"), int(meta.get("pad", 4))
    exr_fmt = os.path.join(exr_dir, "%s_%%0%dd.exr" % (prefix, pad))
    out_fmt = os.path.join(out_dir, "%s_%%0%dd.%s" % (prefix, pad, "exr" if linear else "png"))
    exposure = {int(k): v for k, v in meta["exposure"].items()}
    view = meta.get("view", {})
    vt, look, disp = view.get("view", "AgX"), view.get("look", "None"), view.get("display", "sRGB")
    lo, hi = (int(v) for v in opt["--frames"].split("-")) if opt["--frames"] else (-10 ** 9, 10 ** 9)
    os.makedirs(out_dir, exist_ok=True)
    oidn = OIDN(int(opt["--threads"]))
    S = Seq(exr_fmt, groups)
    n_done = 0
    t_start = time.time()
    for shot in meta["shots"]:
        name = shot["name"]
        avail = [f for f in range(shot["start"], shot["end"] + 1) if have(exr_fmt % f)]
        if not avail:
            continue
        a, b = avail[0], avail[-1]    # the rendered part of the shot: a part-rendered shot shifts its windows too
        for t in range(max(a, lo), min(b, hi) + 1):
            if not have(exr_fmt % t) or (os.path.exists(out_fmt % t) and not force):
                continue
            t0 = time.time()
            offs = window(t, a, b, radius) if method == "B1" else []
            # a missing file breaks the chain of vectors: keep only the offsets reachable without a gap
            offs = [o for o in offs if all(have(exr_fmt % (t + k)) for k in (range(o, 0) if o < 0 else range(1, o + 1)))]
            c = S[t]
            avg, wsum = average_noisy(S, t, offs, firefly=firefly) if offs else (c.temporal, np.ones((c.h, c.w), np.float32))
            aux = oidn.clean_aux(c.albedo, c.normal)
            lin = oidn.denoise(avg, aux)
            for g in c.groups:                       # excluded light groups: this frame's own, denoised alone
                lin = lin + oidn.denoise(g, aux)
            if c.composite is not None:
                lin = lin + (c.composite - c.denoised)   # the compositor's effects (glare and the like)
            if linear:
                write_image(out_fmt % t, lin, True)
            else:
                write_image(out_fmt % t, to_display(lin, exposure.get(t, 0.0), vt, look, disp), False)
            S.keep(t - 2 * radius + 1, t + 2 * radius)
            n_done += 1
            print("%s f%d  %d neighbours, mean weight %.2f of %d  %.1f s" % (
                name, t, len(offs), wsum.mean(), len(offs) + 1, time.time() - t0), flush=True)
        S.keep(0, -1)
    print("done: %d frame(s) in %.0f s -> %s" % (n_done, time.time() - t_start, out_dir), flush=True)


if __name__ == "__main__":
    main()

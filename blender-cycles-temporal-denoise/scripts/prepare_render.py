"""Set a Blender scene up for multi-frame temporal denoising, and write frames.json for temporal_denoise.py.

Run inside Blender, from the command line:

    blender -b <SCENE>.blend --python prepare_render.py -- <EXR_DIR>

or add -s/-e/-a before the "--" to render a frame range straight after:

    blender -b <SCENE>.blend --python prepare_render.py -s <FIRST> -e <LAST> -a -- <EXR_DIR>

or from the Scripting workspace in the Blender window: set EXR_DIR below and press Run Script.

It changes the open scene only (it never saves the .blend):
- Seed: animated (Cycles' use_animated_seed), so each frame's noise is independent and averages out.
- Passes: Denoising Data (noisy image, albedo, normal), Z and Vector.
- Output: OpenEXR Multilayer, 32-bit float, ZIP, to <EXR_DIR>/frame_####.exr. The compositor's result is saved in
  the same file as the "Composite" layer when the compositor is in use.
- Motion blur must be off: Cycles writes no Vector pass with motion blur on.

frames.json records the shots (one per timeline marker, or the whole frame range when there are none), the
exposure of every frame (animated exposure is evaluated per frame) and the view transform, look and display.
"""
import json
import os
import sys

import bpy

EXR_DIR = ""        # used when run from the Text Editor; on the command line, pass it after "--"
PREFIX = "frame"
PAD = 4


def shots(scn):
    """[(name, first, last)]: one shot per timeline marker inside the frame range, else the whole range."""
    ms = sorted((m for m in scn.timeline_markers if scn.frame_start <= m.frame <= scn.frame_end), key=lambda m: m.frame)
    if not ms:
        return [("all", scn.frame_start, scn.frame_end)]
    out = []
    for i, m in enumerate(ms):
        last = ms[i + 1].frame - 1 if i + 1 < len(ms) else scn.frame_end
        out.append((m.name or "shot%d" % i, m.frame, last))
    if ms[0].frame > scn.frame_start:
        out.insert(0, ("start", scn.frame_start, ms[0].frame - 1))
    return out


def exposure_at(scn, f):
    """The scene's exposure at frame f, following its animation if it has one."""
    ad = scn.animation_data
    if ad and ad.action:
        for fc in getattr(ad.action, "fcurves", []):
            if fc.data_path == "view_settings.exposure" and not fc.mute:
                return fc.evaluate(f)
        # Blender 4.4+ layered actions keep the F-curves in channelbags
        for layer in getattr(ad.action, "layers", []):
            for strip in layer.strips:
                bag = strip.channelbag(ad.action_slot) if ad.action_slot else None
                for fc in (bag.fcurves if bag else []):
                    if fc.data_path == "view_settings.exposure" and not fc.mute:
                        return fc.evaluate(f)
    return scn.view_settings.exposure


def prepare(scn, exr_dir):
    if scn.render.use_motion_blur:
        raise RuntimeError("Motion blur is on: Cycles writes no Vector pass with motion blur. Turn it off "
                           "(Render Properties > Motion Blur) and run this again.")
    if scn.render.engine != "CYCLES":
        raise RuntimeError("Render engine is %s: this needs Cycles." % scn.render.engine)
    os.makedirs(exr_dir, exist_ok=True)
    scn.cycles.use_animated_seed = True
    for vl in scn.view_layers:
        vl.use_pass_z = True
        vl.use_pass_vector = True
        vl.cycles.denoising_store_passes = True
    st = scn.render.image_settings
    if hasattr(st, "media_type"):           # Blender 5.0+: the format list is filtered by media type
        st.media_type = "MULTI_LAYER_IMAGE"
    st.file_format = "OPEN_EXR_MULTILAYER"
    st.color_depth = "32"                   # half float clips at 65504: physical-unit scenes go far above that
    st.exr_codec = "ZIP"
    scn.render.filepath = os.path.join(exr_dir, PREFIX + "_" + "#" * PAD)
    scn.render.use_file_extension = True
    scn.render.use_placeholder = False      # empty placeholder files would look like finished frames
    scn.render.use_overwrite = False        # a re-run resumes: frames already written are skipped

    sl = shots(scn)
    vs = scn.view_settings
    meta = {"prefix": PREFIX, "pad": PAD,
            "shots": [{"name": n, "start": a, "end": b} for n, a, b in sl],
            "exposure": {str(f): exposure_at(scn, f) for f in range(scn.frame_start, scn.frame_end + 1)},
            "view": {"view": vs.view_transform, "look": vs.look, "display": scn.display_settings.display_device}}
    with open(os.path.join(exr_dir, "frames.json"), "w") as fh:
        json.dump(meta, fh, indent=1)
    print("prepare_render: %d shot(s), frames %d-%d, EXRs to %s" % (len(sl), scn.frame_start, scn.frame_end,
                                                                     scn.render.filepath))
    for n, a, b in sl:
        print("  shot %-20s %d-%d" % (n, a, b))


def main():
    argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
    exr_dir = argv[0] if argv else EXR_DIR
    if not exr_dir:
        raise SystemExit("prepare_render: give the EXR folder after '--' (or set EXR_DIR in the script)")
    prepare(bpy.context.scene, bpy.path.abspath(exr_dir))


main()

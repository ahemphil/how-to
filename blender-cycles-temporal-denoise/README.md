---
title: "Stop Cycles animation flicker with multi-frame temporal denoising (Blender 5.3, Linux, any GPU)"
description: "Average each Cycles frame's noisy image with its motion-compensated neighbours before Open Image Denoise, using Blender's own bundled Python and no add-ons, to remove the boiling that single-frame denoising leaves in animations."
status: working
status_note: "Every step was run: the denoiser (with the firefly step), scoring and encode on a production film's EXRs, and the command-line render end to end on a small test scene. The Blender-window alternatives in Steps 6 and 8 were not run in the exact form given."
last_verified: 2026-12-13
tested_on:
  - "Ubuntu 26.10"
  - "Blender 5.3.0 (snap, revision 7998), Cycles on HIP with HIP-RT"
  - "Blender's bundled Python 3.13.13, with numpy 2.3.4, OpenImageIO 3.1.16 and Open Image Denoise 2.5.0"
  - "AMD Radeon RX 6700 XT (rendering, HIP); AMD Ryzen 7 5800X3D, 16 threads (denoising, and the command-line render test on the CPU)"
  - "ffmpeg 8.1.2"
ai_assisted: true
tags: [blender, cycles, denoising, oidn, temporal, flicker, animation, openexr, ffmpeg]
---

# Stop Cycles animation flicker with multi-frame temporal denoising (Blender 5.3, Linux, any GPU)

**Goal:** Remove the "boiling" that Cycles animations show after denoising. Open Image Denoise (OIDN) works one frame at a time, so the noise it leaves (soft blotches, most visible in volumes such as clouds and mist) changes every frame. Still frames look clean, but in motion the image crawls. Blender's only temporal denoiser (`denoise_animation`) needs an NVIDIA GPU with OptiX, and OIDN 3, which adds temporal denoising, is not released yet.

**End state:** A script turns your render's multilayer EXRs into finished PNG frames (or linear EXRs). Each frame is the average of itself and its two neighbours on each side, warped onto it with Cycles' own Vector pass, with pixels rejected where depth or normals disagree and fireflies limited, then denoised with the same OIDN that Blender uses. On a cloud-heavy test shot this was 2.3 times steadier than single-frame denoising.

**Time:** about 30 minutes of setup, plus render time, plus about 1.5 s a frame at 854×480 or 8.5 s a frame at 1920×1080 for the denoise on an 8-core CPU. **Difficulty:** intermediate.

## Summary

- Check that Blender's bundled Python has numpy, OpenImageIO and the OIDN library (it does on 5.3; nothing gets installed).
- Run `prepare_render.py` on your scene: animated seed, Denoising Data, Z and Vector passes, 32-bit multilayer EXR output, and a `frames.json` describing the shots and exposure.
- Render each shot as its own Blender run.
- Run `temporal_denoise.py` on the EXRs to get the final frames.
- Measure the result against single-frame denoising with `flicker_score.py`, then encode with ffmpeg.

## Before you start

### Requirements

- Linux, and Blender 5.3 from the snap (`/snap/blender/current`) or the blender.org tarball. The scripts find OIDN and Blender's colour configuration relative to the Python that runs them.
- A scene rendered with **Cycles**, with **motion blur off**. Cycles writes no Vector pass when motion blur is on.
- Disk space for 32-bit EXRs: about 23 MB a frame at 854×480 and about 170 MB a frame at 1920×1080, with the passes this guide turns on. A 1080p film of 5,800 frames needs about 1 TB. The EXRs can be deleted once the frames are made.
- ffmpeg, only to encode the frames into a video.

### Assumptions

- The camera and objects move by keyframes, constraints, drivers or simulation, so Cycles can write motion vectors for them. Light that changes **without anything moving** (a flashing emitter, an animated emission shader) can't be followed by the vectors. Step 8 covers it.
- Cuts are marked with timeline markers, one marker on the first frame of each shot. With no markers, the whole frame range is treated as one shot. The averaging never crosses a cut.
- Any compositor effects are additive, such as Glare. The script adds back the difference between the compositor's output and the denoised render. Colour grading in the compositor won't carry over correctly; grade afterwards instead.

### Back up first

- `prepare_render.py` changes the open scene's seed, passes and output settings. It never saves the `.blend`. If you run it in the Blender window and then save, those settings are saved too. Keep a copy of `<SCENE>.blend` if you want the old settings back.

## Steps

### Step 1: Check Blender's bundled Python

The scripts run on Blender's own Python, which already has numpy, OpenImageIO, the OIDN library and Blender's OCIO colour configuration. Nothing gets installed with pip.

```bash
/snap/blender/current/5.3/python/bin/python3.13 -c "import numpy, OpenImageIO; print(numpy.__version__, OpenImageIO.__version__)"
ls /snap/blender/current/lib/libOpenImageDenoise.so.2 /snap/blender/current/5.3/datafiles/colormanagement/config.ocio
```

For a blender.org tarball, replace `/snap/blender/current` with the folder you unpacked, for example `~/blender-5.3.0-linux-x64`.

**Check:** The first command prints `2.3.4 3.1.16.0` (other versions on other Blender releases). The second lists both files with no `No such file or directory`.

**If it fails:** see Troubleshooting, under `ModuleNotFoundError: No module named 'OpenImageIO'`.

### Step 2: Download the three scripts

```bash
mkdir -p ~/temporal-denoise && cd ~/temporal-denoise
for f in prepare_render.py temporal_denoise.py flicker_score.py; do
  curl -fsSLO "https://raw.githubusercontent.com/ahemphil/how-to/main/blender-cycles-temporal-denoise/scripts/$f"
done
```

**Check:** Run `ls ~/temporal-denoise`. Expected output: `flicker_score.py  prepare_render.py  temporal_denoise.py`.

### Step 3: Turn off motion blur

Cycles writes no Vector pass while motion blur is on, and the averaging needs the vectors. Open `<SCENE>.blend` in Blender, go to **Render Properties > Motion Blur**, untick it, and save the file.

**Check:** In `<SCENE>.blend`, **Render Properties > Motion Blur** is unticked.

### Step 4: Mark the first frame of each shot

The averaging must never mix frames from either side of a cut. In `<SCENE>.blend`, in the **Timeline**, go to the first frame of each shot and press M to add a marker. Double-click a marker's name (or press F2) to rename it; the name becomes the shot's name in the output. With no markers, the whole frame range is one shot. Save the file.

**Check:** In the Timeline of `<SCENE>.blend`, each shot's first frame has a marker, and there is no marker anywhere else.

### Step 5: Run prepare_render.py on the scene

The script sets the passes and output, and writes `frames.json` beside the EXRs. `frames.json` records the shots, the exposure of every frame (animated exposure is followed) and the view transform, look and display device.

```bash
/snap/bin/blender -b <SCENE>.blend --python-exit-code 1 --python ~/temporal-denoise/prepare_render.py -- <EXR_DIR>
```

Replace `<SCENE>.blend` with your file and `<EXR_DIR>` with an empty folder on a disk with room for the EXRs. This run renders nothing and saves nothing; it only writes `frames.json`. Step 6 runs the same script again before each render.

What it sets:

| Setting | Value | Why |
|---|---|---|
| Seed > Use Animated Seed | on | Each frame's noise must differ, or averaging frames removes little of it. |
| Passes > Data > Z | on | The depth test that rejects pixels which don't match. |
| Passes > Data > Vector | on | Where each pixel was in the previous and next frame. |
| Passes > Data > Denoising Data | on | The noisy image, albedo and normal that OIDN needs. |
| Output | OpenEXR Multilayer, Float (Full), ZIP | Half float tops out at 65,504. Scenes in physical light units go past it: in the test scene, noisy pixels reached 14,800 in an interior shot, and the sun disc is far brighter. |
| Output > Placeholders | off | An empty placeholder file would look like a finished frame. |
| Output > Overwrite | off | A stopped render resumes where it stopped. |

**Check:** Run `ls <EXR_DIR>`. Expected output: `frames.json`. The terminal shows `prepare_render: N shot(s), frames A-B, EXRs to <EXR_DIR>/frame_####`, followed by one `shot` line per marker.

**If it fails:** see Troubleshooting, under `RuntimeError: Motion blur is on: Cycles writes no Vector pass with motion blur.` and `RuntimeError: Render engine is BLENDER_EEVEE: this needs Cycles.`

### Step 6: Render each shot as its own Blender run

Run the setup script and render the shot in one command, once per shot, each with its own first and last frame. A new Blender process per shot means no state carries over from the previous shot.

```bash
/snap/bin/blender -b <SCENE>.blend --python-exit-code 1 --python ~/temporal-denoise/prepare_render.py -s <FIRST> -e <LAST> -a -- <EXR_DIR>
```

Replace `<FIRST>` and `<LAST>` with the shot's first and last frame (the `shot` lines that `prepare_render.py` printed), `<SCENE>.blend` with your file, and `<EXR_DIR>` with the folder that holds `frames.json`. Keep `--python-exit-code 1`. Without it, if the script stops with an error, Blender carries on and renders with the scene's old settings to its old output path. In testing, a scene with motion blur on rendered two PNGs to `/tmp` without the option; with it, Blender exited with code 1 and rendered nothing.

Blender reads command-line options in order, so the script runs before `-s`, `-e` and `-a` are applied, and `frames.json` still lists every shot. Running the command again for a shot skips the frames already written (the terminal shows `Skipping existing frame`).

To render from the Blender window instead (not run in this exact form; the production film was rendered from the window with the same settings by a script that did the same):
- Open `~/temporal-denoise/prepare_render.py` in the **Text Editor**, set `EXR_DIR = "<EXR_DIR>"` near the top, and press **Run Script** while the frame range still covers the whole film (`frames.json` lists only the shots inside the frame range).
- Untick **Render Properties > Performance > Final Render > Persistent Data**. With it on, a session that started on one shot rendered a later shot about 10% noisier (see What didn't work).
- Set the frame range to one shot, then **Render > Render Animation**, then repeat for each shot.

**Check:** Each command exits with code 0 (`echo $?` prints `0`), and the terminal shows one `Saved: '<EXR_DIR>/frame_####.exr'` line per frame. Run `ls -l <EXR_DIR>`. Expected: files named `frame_0001.exr`, `frame_0002.exr` and so on, each over 1 MB (about 1.1 MB at 320×180, 23 MB at 854×480). A file of 0 bytes is not a finished frame.

### Step 7: Denoise a short test range

Try a few frames first, from a shot with visible boiling (clouds, mist, dim interiors).

```bash
/snap/blender/current/5.3/python/bin/python3.13 ~/temporal-denoise/temporal_denoise.py <EXR_DIR> <OUT_DIR> --frames <FIRST>-<LAST>
```

Replace `<EXR_DIR>` with the folder that holds the EXRs and `frames.json`, `<OUT_DIR>` with a new folder for the finished frames, and `<FIRST>-<LAST>` with a range of 20 to 30 frames, for example `4398-4425`.

Options:

| Option | Meaning |
|---|---|
| `--radius 2` | Neighbours on each side (default 2, so 5 frames in all). |
| `--method B0` | OIDN on each frame alone, the single-frame result, for comparison in Step 9. |
| `--firefly 4` | Before averaging, limit each frame's sample to 4 times the median brightness of the frames that see the same surface (default 4; `--firefly 0` turns it off). See "The firefly step" below. |
| `--exclude-groups a,b` | Light groups kept out of the average (Step 8). |
| `--linear` | Write scene-linear 32-bit EXRs (no exposure or view transform) instead of 8-bit PNGs, for grading elsewhere. |
| `--threads N` | Threads for OIDN (default: all). Leave some free when Blender is rendering on the same machine. |
| `--force` | Redo frames that already exist. By default they are skipped, so a stopped run resumes. |

**Check:** Each frame prints one line like `descent f4400  4 neighbours, mean weight 4.91 of 5  1.4 s`, and the run ends with `done: 28 frame(s) in 46 s -> <OUT_DIR>`. The **mean weight** is how many of the 5 frames were used on average. Near 5 means the neighbours lined up. A low value (under about 3.5) means many pixels were rejected, as in fast motion, and those pixels fall back to single-frame noise.

**If it fails:** see Troubleshooting, under `RuntimeError: missing pass(es) in <FILE>: ViewLayer.Vector` and `OSError: <PATH>/libOpenImageDenoise.so.2: cannot open shared object file`.

#### The firefly step

A firefly is a single pixel that one frame's samples made far brighter than the surface really is: a rare, very bright light path, most often on rough surfaces. Single-frame denoising shows it in one frame. Averaging spreads it over all five frames of the window, and OIDN then smears it into a soft blob that blinks on and off from frame to frame. In the production film these blinking spots were the most visible flicker left after averaging, on roofs and greenhouses seen from far away: about 55 to 190 pixels a frame were 10 times or more their denoised value, and one roof dome got a pixel of 93,000 to 155,000 (the area around it was about 20) in about every second frame.

The firefly step runs before the average. For each pixel, it takes the median brightness of the frames whose warped pixel sees the same surface (depth and normal agree), and scales any frame's sample down to at most 4 times that median, keeping its hue. A highlight that is really there shows in most of the frames, sets the median, and stays. A spike that comes and goes is limited. Where fewer than 3 frames agree (occlusion, the ends of a shot), the reference is the current frame's own 3×3 median instead.

It changes very little else. On the production film it changed 0.03–0.14% of pixels by more than 10 levels (out of 255), all on the blobs, and made frames 0.3–0.8% darker overall.

### Step 8: Keep flashing lights out of the average (only if the scene has them)

Motion vectors follow geometry. Light that changes from frame to frame **without anything moving** gets averaged across frames and smears in time. Examples are a flickering emitter, welding sparks made by an animated shader, or a light whose strength is keyed. Put such lights in a light group, and the script denoises that group from the current frame alone.

In Blender's **Scripting** workspace, select the flashing lights and emissive objects, paste this into the Python console and press Enter:

```python
vl = bpy.context.view_layer; vl.lightgroups.get("flash") or vl.lightgroups.add(name="flash"); [setattr(o, "lightgroup", "flash") for o in bpy.context.selected_objects]
```

Replace `flash` (three times) with a group name of your choice. Every light group is written to the EXR as its own pass, `ViewLayer.Combined_flash`, alongside the full image. In the interface, the same settings are **View Layer Properties > Light Groups** and **Object Properties > Shading > Light Group**. The test scene's groups were made from Python as above; the interface route was not run.

Render the shots again, one Blender run per shot:

```bash
/snap/bin/blender -b <SCENE>.blend --python-exit-code 1 --python ~/temporal-denoise/prepare_render.py -s <FIRST> -e <LAST> -a -- <EXR_DIR>
```

Replace `<SCENE>.blend` with your file, `<FIRST>` and `<LAST>` with the shot's first and last frame, and `<EXR_DIR>` with the folder that holds `frames.json`. Then denoise with the extra option:

```bash
/snap/blender/current/5.3/python/bin/python3.13 ~/temporal-denoise/temporal_denoise.py <EXR_DIR> <OUT_DIR> --exclude-groups flash
```

Replace `<EXR_DIR>` with the folder of EXRs, `<OUT_DIR>` with the folder for the finished frames, and `flash` with your group names, comma-separated with no spaces.

**Check:** The run completes with a `done:` line. In the frames, the flashing light changes sharply from frame to frame, with no trail.

### Step 9: Measure the result against single-frame denoising

Make the single-frame version of the same frames, then score both. `flicker_score.py` measures frame-to-frame change in 8×8 pixel blocks that otherwise hold still, so camera motion mostly drops out. Lower is steadier.

```bash
/snap/blender/current/5.3/python/bin/python3.13 ~/temporal-denoise/temporal_denoise.py <EXR_DIR> <OUT_DIR>_B0 --frames <FIRST>-<LAST> --method B0
/snap/blender/current/5.3/python/bin/python3.13 ~/temporal-denoise/flicker_score.py <OUT_DIR> <OUT_DIR>_B0
```

Replace `<EXR_DIR>` with the folder of EXRs, `<OUT_DIR>` with the folder of temporally denoised frames (the second command reads `<OUT_DIR>` and `<OUT_DIR>_B0`), and `<FIRST>-<LAST>` with the frames already denoised into `<OUT_DIR>`.

**Check:** The first folder's `static_rms` is lower than the second's. On the test shot (854×480, 64 samples, clouds, frames 4400 to 4423) the output was (the two folders were named `B1` and `B0`):

```
folder                                   static_rms  static_frac     pump
B1                                            0.442          62%    0.659
B0                                            1.280          43%    0.624
```

A fixed-seed render denoised one frame at a time, which is what a plain Blender render gives, scored 1.031 on the same frames. If `static_frac` is under about 20%, the camera moves too much for the score to say much: judge by eye.

The score works on 8×8 blocks, so it does not show fireflies (a few blinking pixels don't move a block). To see the firefly step, compare `--firefly 4` with `--firefly 0` on a shot with blinking spots and watch those spots.

### Step 10: Denoise every frame

```bash
/snap/blender/current/5.3/python/bin/python3.13 ~/temporal-denoise/temporal_denoise.py <EXR_DIR> <OUT_DIR>
```

Replace `<EXR_DIR>` with the folder of EXRs and `<OUT_DIR>` with the folder for the finished frames. Frames already in `<OUT_DIR>` are skipped, so a test range or a stopped run isn't redone. Add `--exclude-groups <NAMES>` if the scene has light groups to keep out of the average.

**Check:** Run `ls <OUT_DIR> | wc -l`. Expected: the number of frames in the film (last frame − first frame + 1, from the `prepare_render.py` output).

### Step 11: Encode the frames

```bash
ffmpeg -framerate 24 -start_number <FIRST> -i <OUT_DIR>/frame_%04d.png -c:v libx264 -crf 18 -pix_fmt yuv420p -movflags +faststart <FILM>.mp4
```

Replace `<FIRST>` with the first frame number, `<OUT_DIR>` with the folder of PNGs and `<FILM>.mp4` with the output file. ffmpeg stops at the first missing frame number, so the frames must be consecutive.

**Check:** Run `ffprobe -v error -count_frames -show_entries stream=width,height,nb_read_frames -of csv=p=0 <FILM>.mp4`. Expected: your width, height and frame count, for example `854,480,28`.

## Verify everything works

Encode the single-frame and temporal versions of a test range and play them side by side, looping 4 times, single-frame on the left:

```bash
ffmpeg -framerate 24 -start_number <FIRST> -i <OUT_DIR>_B0/frame_%04d.png -c:v libx264 -crf 18 -pix_fmt yuv420p B0.mp4
ffmpeg -framerate 24 -start_number <FIRST> -i <OUT_DIR>/frame_%04d.png -c:v libx264 -crf 18 -pix_fmt yuv420p B1.mp4
ffmpeg -i B0.mp4 -i B1.mp4 -filter_complex "[0:v][1:v]hstack=inputs=2,loop=loop=3:size=<N_FRAMES>" -c:v libx264 -crf 18 -pix_fmt yuv420p B0_vs_B1.mp4
```

Replace `<FIRST>` with the first frame of the range, `<N_FRAMES>` with its length, and `<OUT_DIR>` with the folder of temporally denoised frames (`<OUT_DIR>_B0` holds the single-frame ones). In areas that should be still (walls, sky, clouds, mist), the left side crawls and the right side holds steady. Then score both folders:

```bash
/snap/blender/current/5.3/python/bin/python3.13 ~/temporal-denoise/flicker_score.py <OUT_DIR> <OUT_DIR>_B0
```

**Expected:** the temporal folder (`<OUT_DIR>`) has the lower `static_rms`. On the test shots it was 39–65% lower.

Results on the project this was developed for:

| Test | Single-frame | Temporal (this guide) |
|---|---|---|
| Clouds, 854×480, 64 spp, `static_rms` (Step 9) | 1.280 (animated seed), 1.031 (fixed seed) | 0.442 |
| Clouds, 1920×1080, 128 spp, 240 frames, `static_rms` | 2.905 (fixed seed) | 1.782 (−39%) |
| Distance from a 1024-spp reference, 1920×1080, 128 spp: an interior shot / a cloud shot | 3.60 / 3.85 | 2.49 / 2.49 |
| Temporal, 64 spp (half the render time) against single-frame at 128 spp | 3.60 / 3.85 | 3.09 / 3.12 |

The last row means the temporal method at half the samples was still closer to the reference than single-frame denoising at full samples. These four rows were measured before the firefly step was added.

The firefly step (`--firefly 4` against `--firefly 0`), on the same film at 854×480, 64 spp:

| Spot | Without | With |
|---|---|---|
| A roof dome, its brightest output pixel from frame to frame (0–255) | jumps between 130 and 248 | 124–130, brightening smoothly as the camera nears |
| A greenhouse patch, mean level from frame to frame | pulses 112 → 117 → 112 | 111–112 |
| Pixels changed by more than 10 levels | — | 0.03–0.14% a frame |
| Mean brightness of the frame | — | 0.3–0.8% lower |

## What didn't work

### Sampling the neighbours with bilinear filtering

Warping the neighbours with bilinear interpolation, before OIDN, blurs the noise into small soft blotches. OIDN keeps those as texture, and the result came out speckled, at 9.2 from the 1024-spp reference. After switching to nearest-pixel sampling it was 2.5. The script samples the nearest pixel.

### Using the Denoising Depth pass for the depth test

The Denoising Depth pass is scattered by volumes. Through a misty interior it read 400–6000 m where the surfaces were 20–120 m away, and neighbouring pixels differed by a median 9%. The depth test then rejected most neighbours (on average 2.1 of 5 frames used, in a town shot with moving trams). The plain **Z** pass (Passes > Data > Z) is clean: 0.01–0.05% between neighbouring pixels, and 4.1 of 5 frames used in the same shot.

### Denoising each frame first, then averaging and clamping

This variant borrowed the variance clamp from Dresser's SIGGRAPH 2018 talk (below): denoise each frame with OIDN, average the warped results, then clamp each pixel to the current frame plus or minus a noise estimate. It was worse than averaging the noisy frames before one OIDN pass. Distance from the reference / flicker in an interior shot: 3.36 / 3.51, against 2.53 / 2.90. Averaging first gives OIDN more samples to work from.

### Turning on the animated seed without the averaging

On its own, the animated seed makes flicker worse (3.70 to 5.07 in an interior shot): each frame's noise is independent, so it changes more from frame to frame. It only helps as the input to the averaging.

### A firefly limit of 2 instead of 4

`--firefly 2` darkened whole frames by 1.1–2.8% (against 0.3–0.8% at 4) and removed no more of the blinking. The default stays at 4.

### Other render settings

Each was tried on its own, against single-frame denoising at the same settings:

- **Adaptive sampling off** and **volume bounces 16 to 8:** no change in flicker.
- **Sampling pattern Tabulated Sobol** instead of Automatic: worse (flicker 3.79 against 3.34).
- **Indirect light clamp of 10:** unusable in a scene with physical light units. The frame's mean brightness fell from 68 to 15 levels. Any clamp has to be in the scene's own units (around 1000 or more there; not tested).

### Rendering several shots in one session with Persistent Data on

With **Performance > Final Render > Persistent Data** on, Cycles keeps state from the frame a session starts on. A session started on an exterior shot rendered the following interior shot about 10% noisier (flicker 3.70 against 3.34), reproduced pixel for pixel. The cause inside Cycles wasn't found. Render each shot in its own session (Step 6), or turn Persistent Data off.

### Motion blur

Cycles writes no Vector pass when motion blur is on, so the neighbours can't be lined up. In a film cut inside one scene by jumping the camera, the blurred frame at each cut also smears across the jump. Use this method with motion blur off.

### Output > Placeholders on

Blender writes an empty file as each frame starts. Anything watching the folder (a script, or a re-run that skips frames that exist) treats it as a finished frame. `prepare_render.py` turns placeholders off, and `temporal_denoise.py` ignores empty files.

## Troubleshooting

### `ModuleNotFoundError: No module named 'OpenImageIO'`

**Cause:** The script was run with the system Python (`python3`) instead of Blender's bundled one.

**Fix:** Run it with Blender's Python:

```bash
/snap/blender/current/5.3/python/bin/python3.13 ~/temporal-denoise/temporal_denoise.py <EXR_DIR> <OUT_DIR>
```

For a blender.org tarball, replace `/snap/blender/current` with the folder you unpacked.

### `OSError: <PATH>/libOpenImageDenoise.so.2: cannot open shared object file: No such file or directory`

**Cause:** The script looks for OIDN in `<BLENDER_DIR>/lib/`, found from the Python that runs it. A different layout, or a Python outside Blender, puts it elsewhere.

**Fix:** Point the script at the library and the colour configuration:

```bash
TD_OIDN_LIB=<BLENDER_DIR>/lib/libOpenImageDenoise.so.2 TD_OCIO=<BLENDER_DIR>/5.3/datafiles/colormanagement/config.ocio /snap/blender/current/5.3/python/bin/python3.13 ~/temporal-denoise/temporal_denoise.py <EXR_DIR> <OUT_DIR>
```

Replace `<BLENDER_DIR>` with Blender's folder, for example `/snap/blender/current`.

### `RuntimeError: missing pass(es) in <FILE>: ViewLayer.Vector (run prepare_render.py before rendering)`

**Cause:** The EXRs were rendered without a pass the script needs: Vector, Z (`ViewLayer.Depth`), or Denoising Data (`ViewLayer.Noisy Image`, `ViewLayer.Denoising Albedo`, `ViewLayer.Denoising Normal`). The message lists which ones. A Vector pass is also missing when motion blur was on.

**Fix:** Turn motion blur off, run `prepare_render.py` (Step 5) and render again (Step 6). The missing passes can't be added to finished EXRs.

### `RuntimeError: Motion blur is on: Cycles writes no Vector pass with motion blur.`

**Cause:** `prepare_render.py` found **Render Properties > Motion Blur** on.

**Fix:** Untick it, save the `.blend`, and run Step 5 again.

### `RuntimeError: Render engine is BLENDER_EEVEE: this needs Cycles.`

**Cause:** The scene renders with EEVEE (or Workbench). The passes and the method are Cycles'.

**Fix:** **Render Properties > Render Engine:** Cycles. Save, and run Step 5 again.

### `RuntimeError: light group pass ViewLayer.Combined_<NAME> not in <FILE>`

**Cause:** `--exclude-groups` names a light group that has no pass in the EXR: a misspelt or wrongly capitalised name, or a group added after the render.

**Fix:** Check the group's exact name in **View Layer Properties > Light Groups** and run the command again with that name. If the group was added after the render, render again (Step 6).

## Open questions

- **Windows and macOS:** not tried. The script needs `TD_OIDN_LIB` pointing at `OpenImageDenoise.dll` or `libOpenImageDenoise.2.dylib` in Blender's folder, and `TD_OCIO` at its `config.ocio`.
- **Reflections and refraction:** the Vector, Z and normal passes describe the glass surface, not what is seen through it. In one shot, a glass roof looked different from the single-frame version (more contrast between panels) but held steadier. There was no visible ghosting on clouds or moving vehicles.
- **OIDN 3:** Intel's next OIDN adds temporal denoising. Keep the EXRs of anything important, since they hold every pass a future temporal denoiser is likely to need.
- **OptiX temporal (`bpy.ops.cycles.denoise_animation`):** NVIDIA only, not compared.
- **Compositor colour grading:** not carried over (see Assumptions). Grading the `--linear` EXRs elsewhere was not tried.
- **OIDN on the GPU:** the script runs OIDN on the CPU, as the tested renders did. OIDN's HIP, CUDA and SYCL devices ship with Blender but were not tried.
- The script's OIDN call differs from Blender's own denoise by about 2 levels (out of 255) on the same frame. It scores the same.

## Sources and related links

- [Dresser, "Practical Denoising for VFX Production Using Temporal Blur", SIGGRAPH 2018 talk](https://history.siggraph.org/wp-content/uploads/2022/09/2018-Talks-Dresser_Practical-Denoising-for-VFX-Production-Using-Temporal-Blur.pdf): the 5-frame motion-compensated average and variance clamp used in production, which this method builds on.
- [Open Image Denoise releases](https://github.com/RenderKit/oidn/releases): OIDN 2.5 is what Blender 5.3 bundles; no temporal mode.
- [Open Image Denoise 3 will support temporal denoising (CG Channel)](https://www.cgchannel.com/2026/01/open-image-denoise-3-will-support-temporal-denoising/): the planned temporal OIDN.
- [Blender PR #157787](https://projects.blender.org/blender/blender/pulls/157787) and [PR #164995](https://projects.blender.org/blender/blender/pulls/164995): new denoising motion passes for a future temporal OIDN.
- [OIDN API documentation](https://github.com/RenderKit/oidn#open-image-denoise-api): the `RT` filter, `hdr`, `cleanAux` and `quality` used by the script.
- [Blender manual, Render Passes](https://docs.blender.org/manual/en/latest/render/layers/passes.html): the Vector, Z and Denoising Data passes.

## Changelog

- 2026-12-13: Added the firefly step (`--firefly`, on by default at 4) to `temporal_denoise.py`, with its measurements. Checked on 8 frames of the production film: `--firefly 4` matches the production denoiser within 1 level (out of 255), and `--firefly 0` gives exactly the previous version's output.
- 2026-12-08: First version.

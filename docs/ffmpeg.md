# FFmpeg Video Processing Cheatsheet

Useful FFmpeg commands for creating and editing soccer highlight videos.

---

# Brighten a Video

Use the balanced preset by default, or choose mild/strong correction:

```bash
clippr brighten input.mp4
clippr brighten input.mp4 mild
clippr brighten input.mp4 strong
```

Tune individual settings when needed:

```bash
clippr brighten input.mp4 balanced --gamma 1.35
clippr brighten input.mp4 strong --saturation 1.05 --no-denoise
```

The presets favor stable gamma correction over per-frame histogram
equalization. Strong mode adds denoising to control noise revealed in shadows.
Detected PQ and HLG HDR footage is rejected because it needs a color-managed
workflow.

---

# Quality Notes

## Video Quality

* `-crf 18` produces visually lossless H.264 output.
* `-preset medium` provides a good balance of encoding speed and compression.
* `-pix_fmt yuv420p` maximizes compatibility across players and devices.

## Audio

* Use `-c:a copy` whenever the audio does not need modification.
* Use AAC (`-c:a aac -b:a 192k`) when creating new audio streams (such as title cards or concatenated videos).

## Brightness

For soccer footage:

* **Daytime:** No correction needed.
* **Overcast:** Mild brightness adjustment.
* **Dusk:** Balanced gamma correction.
* **Very dark:** Strong gamma correction plus denoising.

Gamma correction generally produces a more natural result than simply increasing brightness.

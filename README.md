# Clippr

Clippr is a small macOS-friendly wrapper around FFmpeg for a handful of common
video operations. It favors memorable commands, accurate cuts, safe filenames,
and visible FFmpeg commands over a large set of options.

## First-version interface

The primary interface uses subcommands, so it works naturally from a directory
containing your media. Running `clippr` with no arguments opens a small
interactive menu for the same operations.

```sh
clippr trim-start "vacation video.mov" 5
clippr trim-end "vacation video.mov" 00:00:12.5
clippr slice "vacation video.mov" 01:10 01:45
clippr image-to-video "title card.png"
clippr image-to-video "title card.png" 8
clippr prepend-image "vacation video.mov" "title card.png"
clippr prepend-image "vacation video.mov" "title card.png" 8
clippr brighten "evening game.mov"
clippr brighten "dark game.mov" strong
```

Times may be seconds, `MM:SS`, or `HH:MM:SS`. Add `--dry-run` to inspect a
command without executing it, or `--output path.mp4` to choose an output path.

## Install and run

Install FFmpeg if needed:

```sh
brew install ffmpeg
```

Clippr is managed with Poetry. Install it into the project's `.venv`:

```sh
poetry install
```

Then expose Poetry's generated console command from your personal bin directory:

```sh
mkdir -p ~/bin
ln -s "/Users/chris/Documents/github/clippr/.venv/bin/clippr" ~/bin/clippr
```

Make sure `~/bin` is on your `PATH` (add `export PATH="$HOME/bin:$PATH"` to
`~/.zshrc` if needed). You can then use Clippr from any working directory:

```sh
cd "/path/to/a/directory/full/of/mp4s"
clippr trim-start "vacation video.mp4" 5
```

Output defaults to a descriptive `.mp4` alongside the input, such as
`vacation video_trim_start.mp4`. If that name exists, Clippr adds `_2`, `_3`, and
so on. Explicit output paths must not exist.

## Exact FFmpeg recipes

Clippr defaults to accurate cuts, re-encoding video as H.264 (`libx264`, CRF 18)
while copying the original audio without quality loss. If the audio codec cannot
be written to the output container, Clippr automatically retries with AAC at
256 kbps. Accurate video cutting is slower than stream copying but does not limit
cuts to keyframes. `-n` is always used to prevent overwriting.

Remove the first N seconds:

```sh
ffmpeg -hide_banner -n -i INPUT -ss N -map 0:v:0 -map '0:a?' \
  -c:v libx264 -preset medium -crf 18 -c:a copy -movflags +faststart OUTPUT.mp4
```

Remove the last N seconds (Clippr uses `ffprobe` to calculate `DURATION - N`):

```sh
ffprobe -v error -show_entries format=duration -of json INPUT
ffmpeg -hide_banner -n -i INPUT -t DURATION_MINUS_N -map 0:v:0 -map '0:a?' \
  -c:v libx264 -preset medium -crf 18 -c:a copy -movflags +faststart OUTPUT.mp4
```

Extract a middle slice (Clippr calculates `END - START`):

```sh
ffmpeg -hide_banner -n -i INPUT -ss START -t END_MINUS_START \
  -map 0:v:0 -map '0:a?' -c:v libx264 -preset medium -crf 18 \
  -c:a copy -movflags +faststart OUTPUT.mp4
```

If any of those commands fail because the source audio is incompatible with the
output container, Clippr removes the partial output and retries with
`-c:a aac -b:a 256k`.

Turn an image into a 5-second, 30 fps video with a stereo, 48 kHz silent audio
track:

```sh
ffmpeg -hide_banner -n -loop 1 -framerate 30 -i INPUT_IMAGE \
  -f lavfi -i anullsrc=channel_layout=stereo:sample_rate=48000 -t 5 \
  -map 0:v:0 -map 1:a:0 \
  -vf 'scale=trunc(iw/2)*2:trunc(ih/2)*2,format=yuv420p' \
  -c:v libx264 -preset medium -crf 18 -c:a aac -b:a 192k \
  -movflags +faststart OUTPUT.mp4
```

The scale expression makes odd image dimensions H.264-compatible without
changing the image more than necessary. The `yuv420p` pixel format provides broad
playback compatibility, including QuickTime.

Prepend an image title card to an existing video:

```sh
clippr prepend-image INPUT_VIDEO INPUT_IMAGE 5
```

Clippr first inspects the video. For a typical H.264/yuv420p video with AAC
audio, it creates a temporary title segment matching the video's dimensions,
frame rate, video time base, audio sample rate, and audio layout. It then joins
the title and original streams with the concat demuxer and `-c copy`, so only the
title is encoded and the original video and audio packets are preserved.

Some media cannot be safely joined by packet copying—for example, videos with a
different codec, pixel format, missing audio, or incompatible codec parameters.
If title creation or stream-copy concatenation fails, Clippr automatically uses
a compatibility path: it fits and pads the image to the video's canvas,
normalizes both sections, and encodes H.264 at CRF 18 with stereo 48 kHz AAC at
192 kbps. Temporary files are removed automatically in either case.

Brighten an SDR video using `balanced` by default, or select `mild` or `strong`:

```sh
clippr brighten INPUT_VIDEO
clippr brighten INPUT_VIDEO mild
clippr brighten INPUT_VIDEO strong
```

The presets use predictable gamma-based correction rather than automatic
histogram equalization. `strong` also applies `hqdn3d` denoising because lifting
very dark footage tends to reveal sensor noise. Individual settings can be
overridden, and denoising can be switched independently:

```sh
clippr brighten INPUT_VIDEO balanced --gamma 1.35
clippr brighten INPUT_VIDEO strong --saturation 1.05 --no-denoise
clippr brighten INPUT_VIDEO mild --brightness 0.04 --denoise
```

Available overrides are `--brightness`, `--gamma`, `--gamma-weight`,
`--contrast`, `--saturation`, and `--denoise`/`--no-denoise`. Video is encoded
as H.264 at CRF 18 with the medium preset. Audio is copied without quality loss
when possible, with an automatic AAC 256 kbps fallback. Clippr rejects detected
PQ or HLG HDR input because it requires color-managed tone mapping rather than
these SDR adjustments. Default output names include the preset, such as
`game_brighten_balanced.mp4`.

## Development

The project has no runtime dependencies. Run its tests with Poetry:

```sh
poetry run python -m unittest discover -s tests -v
```

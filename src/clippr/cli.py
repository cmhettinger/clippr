from __future__ import annotations

import argparse
import json
import shlex
import shutil
import subprocess
import sys
import tempfile
from fractions import Fraction
from pathlib import Path
from typing import Sequence


VIDEO_OPTIONS = [
    "-map", "0:v:0",
    "-map", "0:a?",
    "-c:v", "libx264",
    "-preset", "medium",
    "-crf", "18",
    "-movflags", "+faststart",
]

AAC_FALLBACK_OPTIONS = ["-c:a", "aac", "-b:a", "256k"]

BRIGHTEN_PRESETS = {
    "mild": {
        "brightness": 0.02, "gamma": 1.10, "gamma_weight": 0.85,
        "contrast": 1.00, "saturation": 1.00, "denoise": False,
    },
    "balanced": {
        "brightness": 0.02, "gamma": 1.25, "gamma_weight": 0.80,
        "contrast": 1.05, "saturation": 1.06, "denoise": False,
    },
    "strong": {
        "brightness": 0.02, "gamma": 1.45, "gamma_weight": 0.70,
        "contrast": 1.08, "saturation": 1.10, "denoise": True,
    },
}

HDR_TRANSFERS = {"smpte2084", "arib-std-b67"}


class ClipprError(Exception):
    """An error that can be shown directly to the user."""


def parse_time(value: str, *, allow_zero: bool = False) -> float:
    """Parse seconds, MM:SS, or HH:MM:SS into a number of seconds."""
    raw = value.strip()
    if not raw:
        raise argparse.ArgumentTypeError("time cannot be empty")

    parts = raw.split(":")
    if len(parts) > 3:
        raise argparse.ArgumentTypeError(
            f"invalid time {value!r}; use seconds, MM:SS, or HH:MM:SS"
        )
    try:
        numbers = [float(part) for part in parts]
    except ValueError as error:
        raise argparse.ArgumentTypeError(
            f"invalid time {value!r}; use seconds, MM:SS, or HH:MM:SS"
        ) from error

    if any(number < 0 for number in numbers):
        raise argparse.ArgumentTypeError("time cannot be negative")
    if len(numbers) > 1 and any(number >= 60 for number in numbers[1:]):
        raise argparse.ArgumentTypeError("minutes and seconds must be less than 60")

    seconds = sum(number * (60 ** index) for index, number in enumerate(reversed(numbers)))
    if seconds < 0 or (seconds == 0 and not allow_zero):
        raise argparse.ArgumentTypeError("time must be greater than zero")
    return seconds


def parse_timestamp(value: str) -> float:
    return parse_time(value, allow_zero=True)


def bounded_float(name: str, minimum: float, maximum: float):
    def parse(value: str) -> float:
        try:
            number = float(value)
        except ValueError as error:
            raise argparse.ArgumentTypeError(f"{name} must be a number") from error
        if not minimum <= number <= maximum:
            raise argparse.ArgumentTypeError(
                f"{name} must be between {minimum:g} and {maximum:g}"
            )
        return number

    return parse


def format_seconds(seconds: float) -> str:
    return f"{seconds:.3f}".rstrip("0").rstrip(".")


def require_input(path: Path) -> Path:
    resolved = path.expanduser().resolve()
    if not resolved.is_file():
        raise ClipprError(f"input file does not exist: {resolved}")
    return resolved


def safe_output(input_path: Path, operation: str, requested: Path | None = None) -> Path:
    if requested is not None:
        candidate = requested.expanduser().resolve()
        if candidate == input_path:
            raise ClipprError("output cannot be the same file as the input")
        if candidate.exists():
            raise ClipprError(f"output already exists: {candidate}")
        if not candidate.parent.is_dir():
            raise ClipprError(f"output directory does not exist: {candidate.parent}")
        return candidate

    base = input_path.with_name(f"{input_path.stem}_{operation}.mp4")
    candidate = base
    counter = 2
    while candidate.exists():
        candidate = base.with_name(f"{base.stem}_{counter}{base.suffix}")
        counter += 1
    return candidate


def probe_duration(input_path: Path) -> float:
    command = [
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration",
        "-of", "json",
        str(input_path),
    ]
    try:
        result = subprocess.run(command, capture_output=True, text=True, check=True)
        duration = float(json.loads(result.stdout)["format"]["duration"])
    except (subprocess.CalledProcessError, KeyError, ValueError, json.JSONDecodeError) as error:
        detail = getattr(error, "stderr", "").strip()
        raise ClipprError(f"could not determine video duration{': ' + detail if detail else ''}") from error
    if duration <= 0:
        raise ClipprError("video duration must be greater than zero")
    return duration


def probe_media(input_path: Path) -> dict:
    command = [
        "ffprobe", "-v", "error",
        "-show_entries",
        (
            "format=duration:stream=codec_type,codec_name,width,height,pix_fmt,"
            "sample_aspect_ratio,avg_frame_rate,r_frame_rate,time_base,"
            "sample_rate,channel_layout,channels,color_transfer,color_primaries,"
            "color_space,color_range"
        ),
        "-of", "json", str(input_path),
    ]
    try:
        result = subprocess.run(command, capture_output=True, text=True, check=True)
        data = json.loads(result.stdout)
        video = next(
            stream for stream in data["streams"] if stream["codec_type"] == "video"
        )
        audio = next(
            (stream for stream in data["streams"] if stream["codec_type"] == "audio"),
            None,
        )
        duration = float(data["format"]["duration"])
        width, height = int(video["width"]), int(video["height"])
        frame_rate = video.get("avg_frame_rate") or video.get("r_frame_rate")
        if not frame_rate or Fraction(frame_rate) <= 0:
            raise ValueError("invalid video frame rate")
    except (
        subprocess.CalledProcessError, KeyError, StopIteration, TypeError,
        ValueError, ZeroDivisionError, json.JSONDecodeError,
    ) as error:
        detail = getattr(error, "stderr", "").strip()
        raise ClipprError(
            f"could not inspect video streams{': ' + detail if detail else ''}"
        ) from error
    if duration <= 0 or width <= 0 or height <= 0:
        raise ClipprError("video dimensions and duration must be greater than zero")
    return {
        "duration": duration,
        "video": video,
        "audio": audio,
        "width": width,
        "height": height,
        "frame_rate": frame_rate,
    }


def video_command(
    input_path: Path,
    output_path: Path,
    *,
    start: float | None = None,
    duration: float | None = None,
    copy_audio: bool = True,
) -> list[str]:
    command = ["ffmpeg", "-hide_banner", "-n", "-i", str(input_path)]
    if start is not None:
        command.extend(["-ss", format_seconds(start)])
    if duration is not None:
        command.extend(["-t", format_seconds(duration)])
    command.extend(VIDEO_OPTIONS)
    command.extend(["-c:a", "copy"] if copy_audio else AAC_FALLBACK_OPTIONS)
    command.append(str(output_path))
    return command


def aac_fallback_command(command: list[str]) -> list[str]:
    """Replace audio stream-copy options with the AAC compatibility fallback."""
    fallback = command.copy()
    codec_index = fallback.index("-c:a")
    fallback[codec_index:codec_index + 2] = AAC_FALLBACK_OPTIONS
    return fallback


def image_command(input_path: Path, output_path: Path, duration: float) -> list[str]:
    return [
        "ffmpeg", "-hide_banner", "-n",
        "-loop", "1", "-framerate", "30", "-i", str(input_path),
        "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000",
        "-t", format_seconds(duration),
        "-map", "0:v:0", "-map", "1:a:0",
        "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2,format=yuv420p",
        "-c:v", "libx264", "-preset", "medium", "-crf", "18",
        "-c:a", "aac", "-b:a", "192k",
        "-movflags", "+faststart",
        str(output_path),
    ]


def brighten_filter(args: argparse.Namespace) -> str:
    settings = BRIGHTEN_PRESETS[args.preset].copy()
    for name in (
        "brightness", "gamma", "gamma_weight", "contrast", "saturation"
    ):
        override = getattr(args, name)
        if override is not None:
            settings[name] = override
    if args.denoise is not None:
        settings["denoise"] = args.denoise

    eq = "eq=" + ":".join(
        f"{name}={format_seconds(settings[name])}"
        for name in (
            "brightness", "gamma", "gamma_weight", "contrast", "saturation"
        )
    )
    return f"hqdn3d=2:2:4:4,{eq}" if settings["denoise"] else eq


def brighten_command(
    input_path: Path, output_path: Path, args: argparse.Namespace
) -> list[str]:
    return [
        "ffmpeg", "-hide_banner", "-n", "-i", str(input_path),
        "-vf", brighten_filter(args),
        *VIDEO_OPTIONS, "-c:a", "copy", str(output_path),
    ]


def reject_hdr_brightening(media: dict) -> None:
    transfer = media["video"].get("color_transfer")
    if transfer in HDR_TRANSFERS:
        raise ClipprError(
            f"brighten currently supports SDR video only; detected HDR transfer "
            f"{transfer}. HDR requires a color-managed tone-mapping workflow"
        )


def can_stream_copy_prepend(media: dict) -> bool:
    """Whether Clippr can synthesize a likely packet-compatible title segment."""
    video, audio = media["video"], media["audio"]
    return bool(
        video.get("codec_name") == "h264"
        and video.get("pix_fmt") == "yuv420p"
        and media["width"] % 2 == 0
        and media["height"] % 2 == 0
        and video.get("time_base")
        and audio
        and audio.get("codec_name") == "aac"
        and audio.get("sample_rate")
        and audio.get("channel_layout")
    )


def matching_title_command(
    image_path: Path, output_path: Path, duration: float, media: dict
) -> list[str]:
    audio = media["audio"]
    sample_rate = str(audio["sample_rate"])
    layout = audio.get("channel_layout") or (
        "mono" if int(audio.get("channels", 2)) == 1 else "stereo"
    )
    time_base = Fraction(media["video"].get("time_base", "1/90000"))
    track_timescale = round(time_base.denominator / time_base.numerator)
    sar = media["video"].get("sample_aspect_ratio") or "1/1"
    video_filter = (
        f"scale={media['width']}:{media['height']}:"
        "force_original_aspect_ratio=decrease,"
        f"pad={media['width']}:{media['height']}:(ow-iw)/2:(oh-ih)/2:black,"
        f"fps={media['frame_rate']},setsar={sar},format=yuv420p"
    )
    return [
        "ffmpeg", "-hide_banner", "-n",
        "-loop", "1", "-framerate", media["frame_rate"], "-i", str(image_path),
        "-f", "lavfi", "-i",
        f"anullsrc=channel_layout={layout}:sample_rate={sample_rate}",
        "-t", format_seconds(duration),
        "-map", "0:v:0", "-map", "1:a:0", "-vf", video_filter,
        "-c:v", "libx264", "-preset", "medium", "-crf", "18",
        "-video_track_timescale", str(track_timescale),
        "-c:a", "aac", "-b:a", "192k", str(output_path),
    ]


def concat_copy_command(manifest_path: Path, output_path: Path) -> list[str]:
    return [
        "ffmpeg", "-hide_banner", "-n", "-f", "concat", "-safe", "0",
        "-i", str(manifest_path), "-map", "0:v:0", "-map", "0:a:0",
        "-c", "copy", "-movflags", "+faststart", str(output_path),
    ]


def prepend_fallback_command(
    video_path: Path,
    image_path: Path,
    output_path: Path,
    duration: float,
    media: dict,
) -> list[str]:
    width, height, fps = media["width"], media["height"], media["frame_rate"]
    title_video = (
        f"[0:v]scale={width}:{height}:force_original_aspect_ratio=decrease,"
        f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:black,fps={fps},"
        "setsar=1,format=yuv420p,setpts=PTS-STARTPTS[v0]"
    )
    title_audio = (
        f"[1:a]atrim=duration={format_seconds(duration)},asetpts=PTS-STARTPTS,"
        "aformat=sample_rates=48000:channel_layouts=stereo[a0]"
    )
    source_video = (
        f"[2:v]scale={width}:{height},setsar=1,format=yuv420p,"
        "setpts=PTS-STARTPTS[v1]"
    )
    if media["audio"]:
        source_audio = (
            "[2:a:0]aresample=48000,"
            "aformat=sample_rates=48000:channel_layouts=stereo,"
            "asetpts=PTS-STARTPTS[a1]"
        )
    else:
        source_audio = (
            "anullsrc=channel_layout=stereo:sample_rate=48000,"
            f"atrim=duration={format_seconds(media['duration'])},"
            "asetpts=PTS-STARTPTS[a1]"
        )
    graph = ";".join([
        title_video, title_audio, source_video, source_audio,
        "[v0][a0][v1][a1]concat=n=2:v=1:a=1[outv][outa]",
    ])
    return [
        "ffmpeg", "-hide_banner", "-n",
        "-loop", "1", "-t", format_seconds(duration), "-i", str(image_path),
        "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000",
        "-i", str(video_path), "-filter_complex", graph,
        "-map", "[outv]", "-map", "[outa]",
        "-c:v", "libx264", "-crf", "18", "-preset", "medium",
        "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k",
        "-movflags", "+faststart", str(output_path),
    ]


def ffconcat_path(path: Path) -> str:
    return "'" + str(path).replace("'", "'\\''") + "'"


def print_command(command: list[str]) -> None:
    print(f"Command:\n  {shlex.join(command)}", flush=True)


def run_prepend_image(args: argparse.Namespace) -> int:
    video_path = require_input(args.video)
    image_path = require_input(args.image)
    output_path = safe_output(video_path, "prepend_image", args.output)
    media = probe_media(video_path)

    with tempfile.TemporaryDirectory(prefix="clippr-prepend-") as directory:
        temporary = Path(directory)
        fallback_path = temporary / "normalized.mp4"
        fallback = prepend_fallback_command(
            video_path, image_path, fallback_path, args.duration, media
        )
        if can_stream_copy_prepend(media):
            title_path = temporary / "title.mp4"
            copied_path = temporary / "joined.mp4"
            manifest_path = temporary / "segments.ffconcat"
            manifest_path.write_text(
                "ffconcat version 1.0\n"
                f"file {ffconcat_path(title_path)}\n"
                f"file {ffconcat_path(video_path)}\n",
                encoding="utf-8",
            )
            title_command = matching_title_command(
                image_path, title_path, args.duration, media
            )
            copy_command = concat_copy_command(manifest_path, copied_path)
            if args.dry_run:
                print("Optimized path (encodes the title only):")
                print_command(title_command)
                print_command(copy_command)
                print("\nAutomatic fallback if stream-copy is incompatible:")
                print_command(fallback)
                return 0

            print("Trying optimized prepend (the existing video will not be re-encoded)…")
            print_command(title_command)
            title_result = subprocess.run(title_command)
            if title_result.returncode == 0:
                print_command(copy_command)
                copy_result = subprocess.run(copy_command)
                if copy_result.returncode == 0:
                    copied_path.replace(output_path)
                    print(f"\nDone without re-encoding the existing video: {output_path}")
                    return 0
            print("\nStream-copy prepend was incompatible; using quality fallback…")
        elif args.dry_run:
            print("Source streams require the normalized compatibility path:")
            print_command(fallback)
            return 0

        print_command(fallback)
        result = subprocess.run(fallback)
        if result.returncode != 0:
            raise ClipprError(
                f"FFmpeg failed with exit code {result.returncode}. "
                "Review its output above for details."
            )
        fallback_path.replace(output_path)
        print(f"\nDone with normalized CRF 18 output: {output_path}")
        return 0


def build_command(args: argparse.Namespace) -> tuple[list[str], Path]:
    input_path = require_input(args.input)
    operation = (
        f"brighten_{args.preset}"
        if args.command == "brighten"
        else args.command.replace("-", "_")
    )
    output_path = safe_output(input_path, operation, args.output)

    if args.command == "trim-start":
        return video_command(input_path, output_path, start=args.duration), output_path
    if args.command == "trim-end":
        source_duration = probe_duration(input_path)
        if args.duration >= source_duration:
            raise ClipprError(
                f"cannot remove {format_seconds(args.duration)}s from a "
                f"{format_seconds(source_duration)}s video"
            )
        return video_command(
            input_path, output_path, duration=source_duration - args.duration
        ), output_path
    if args.command == "slice":
        if args.end <= args.start:
            raise ClipprError("slice end time must be after its start time")
        return video_command(
            input_path, output_path, start=args.start, duration=args.end - args.start
        ), output_path
    if args.command == "image-to-video":
        return image_command(input_path, output_path, args.duration), output_path
    if args.command == "brighten":
        reject_hdr_brightening(probe_media(input_path))
        return brighten_command(input_path, output_path, args), output_path
    raise ClipprError(f"unknown operation: {args.command}")


def add_common_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("input", type=Path, help="input file")
    parser.add_argument("-o", "--output", type=Path, help="output .mp4 path")
    parser.add_argument(
        "--dry-run", action="store_true", help="print the command without running it"
    )


def create_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="clippr",
        description="Simple, accurate FFmpeg operations with safe output naming.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    trim_start = subparsers.add_parser("trim-start", help="remove the first N seconds")
    add_common_arguments(trim_start)
    trim_start.add_argument("duration", type=parse_time, help="amount to remove")

    trim_end = subparsers.add_parser("trim-end", help="remove the last N seconds")
    add_common_arguments(trim_end)
    trim_end.add_argument("duration", type=parse_time, help="amount to remove")

    slice_parser = subparsers.add_parser("slice", help="extract a start-to-end slice")
    add_common_arguments(slice_parser)
    slice_parser.add_argument("start", type=parse_timestamp, help="slice start time")
    slice_parser.add_argument("end", type=parse_timestamp, help="slice end time")

    image = subparsers.add_parser(
        "image-to-video", help="turn a still image into a video"
    )
    add_common_arguments(image)
    image.add_argument(
        "duration", nargs="?", type=parse_time, default=5.0,
        help="video duration (default: 5 seconds)",
    )

    prepend = subparsers.add_parser(
        "prepend-image", help="prepend a still-image title card to a video"
    )
    prepend.add_argument("video", type=Path, help="video to play after the title")
    prepend.add_argument("image", type=Path, help="title-card image")
    prepend.add_argument(
        "duration", nargs="?", type=parse_time, default=5.0,
        help="title duration (default: 5 seconds)",
    )
    prepend.add_argument("-o", "--output", type=Path, help="output .mp4 path")
    prepend.add_argument(
        "--dry-run", action="store_true", help="print commands without running them"
    )

    brighten = subparsers.add_parser(
        "brighten", help="brighten SDR video with a tuned preset"
    )
    add_common_arguments(brighten)
    brighten.add_argument(
        "preset", nargs="?", choices=BRIGHTEN_PRESETS, default="balanced",
        help="correction preset (default: balanced)",
    )
    brighten.add_argument(
        "--brightness", type=bounded_float("brightness", -0.20, 0.20),
        help="override brightness (-0.20 to 0.20)",
    )
    brighten.add_argument(
        "--gamma", type=bounded_float("gamma", 0.50, 2.50),
        help="override gamma (0.50 to 2.50)",
    )
    brighten.add_argument(
        "--gamma-weight", type=bounded_float("gamma weight", 0.0, 1.0),
        help="override highlight protection (0 to 1)",
    )
    brighten.add_argument(
        "--contrast", type=bounded_float("contrast", 0.50, 1.50),
        help="override contrast (0.50 to 1.50)",
    )
    brighten.add_argument(
        "--saturation", type=bounded_float("saturation", 0.0, 2.0),
        help="override saturation (0 to 2)",
    )
    brighten.add_argument(
        "--denoise", action=argparse.BooleanOptionalAction, default=None,
        help="enable or disable hqdn3d denoising for the selected preset",
    )
    return parser


def interactive_arguments() -> list[str]:
    choices = {
        "1": "trim-start",
        "2": "trim-end",
        "3": "slice",
        "4": "image-to-video",
        "5": "prepend-image",
        "6": "brighten",
    }
    print("Clippr — choose an operation")
    print("  1. Remove the beginning of a video")
    print("  2. Remove the end of a video")
    print("  3. Extract a slice from a video")
    print("  4. Turn an image into a video")
    print("  5. Prepend an image title card to a video")
    print("  6. Brighten a video")
    operation = choices.get(input("Selection: ").strip())
    if operation is None:
        raise ClipprError("selection must be 1, 2, 3, 4, 5, or 6")
    if operation == "prepend-image":
        video = input("Video file: ").strip()
        image = input("Title image: ").strip()
        if not video or not image:
            raise ClipprError("video and title image cannot be empty")
        arguments = [operation, video, image]
        duration = input("Title duration [5 seconds]: ").strip()
        if duration:
            arguments.append(duration)
        return arguments
    path = input("Input file: ").strip()
    if not path:
        raise ClipprError("input file cannot be empty")
    arguments = [operation, path]
    if operation in {"trim-start", "trim-end"}:
        arguments.append(input("Amount to remove (seconds or HH:MM:SS): ").strip())
    elif operation == "slice":
        arguments.extend([
            input("Start time: ").strip(),
            input("End time: ").strip(),
        ])
    elif operation == "image-to-video":
        duration = input("Duration [5 seconds]: ").strip()
        if duration:
            arguments.append(duration)
    elif operation == "brighten":
        preset = input("Preset [balanced] (mild, balanced, strong): ").strip()
        if preset:
            arguments.append(preset)
    return arguments


def main(argv: Sequence[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    try:
        if not arguments and sys.stdin.isatty():
            arguments = interactive_arguments()
        args = create_parser().parse_args(arguments)

        required_tools = ["ffmpeg"]
        if args.command in {"trim-end", "prepend-image", "brighten"}:
            required_tools.append("ffprobe")
        missing = [tool for tool in required_tools if shutil.which(tool) is None]
        if missing and (
            not args.dry_run or args.command in {"prepend-image", "brighten"}
        ):
            raise ClipprError(
                f"missing {', '.join(missing)}. Install FFmpeg with: brew install ffmpeg"
            )

        if args.command == "prepend-image":
            return run_prepend_image(args)

        command, output_path = build_command(args)
        print_command(command)
        if args.dry_run:
            return 0
        print("\nRunning FFmpeg…", flush=True)
        result = subprocess.run(command)
        if result.returncode != 0 and "-c:a" in command:
            # FFmpeg may leave an unusable partial file, which would prevent the
            # retry because every generated command deliberately includes -n.
            if output_path.exists():
                output_path.unlink()
            command = aac_fallback_command(command)
            print(
                "\nAudio stream copy was not accepted; retrying with AAC at 256 kbps…",
                flush=True,
            )
            print_command(command)
            result = subprocess.run(command)
        if result.returncode != 0:
            raise ClipprError(
                f"FFmpeg failed with exit code {result.returncode}. "
                "Review its output above for details."
            )
        print(f"\nDone: {output_path}")
        return 0
    except (ClipprError, KeyboardInterrupt) as error:
        message = "cancelled" if isinstance(error, KeyboardInterrupt) else str(error)
        print(f"Error: {message}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

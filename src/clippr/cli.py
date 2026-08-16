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


def format_duration(seconds: float) -> str:
    """Show duration as total seconds plus a compact clock-like form."""
    seconds_text = f"{format_seconds(seconds)}s"
    hours = int(seconds // 3600)
    minutes = int(seconds % 3600 // 60)
    remaining = seconds - (hours * 3600) - (minutes * 60)
    remaining_text = f"{format_seconds(remaining)}s"
    if hours:
        compact = f"{hours}h{minutes}m{remaining_text}"
    elif minutes:
        compact = f"{minutes}m{remaining_text}"
    else:
        compact = remaining_text
    return seconds_text if compact == seconds_text else f"{seconds_text} ({compact})"


def format_file_size(size: int) -> str:
    units = ("bytes", "KiB", "MiB", "GiB", "TiB")
    value = float(size)
    unit = units[0]
    for unit in units:
        if value < 1024 or unit == units[-1]:
            break
        value /= 1024
    if unit == "bytes":
        return f"{size:,} bytes"
    return f"{value:.1f} {unit} ({size:,} bytes)"


def format_bitrate(value: str | int | None) -> str | None:
    try:
        bits = int(value) if value is not None else 0
    except (TypeError, ValueError):
        return None
    if bits <= 0:
        return None
    if bits >= 1_000_000:
        return f"{bits / 1_000_000:.2f} Mb/s"
    return f"{bits / 1_000:.0f} kb/s"


def format_frame_rate(value: str | None) -> str | None:
    try:
        rate = Fraction(value) if value else Fraction(0)
    except (ValueError, ZeroDivisionError):
        return None
    if rate <= 0:
        return None
    return f"{float(rate):.3f}".rstrip("0").rstrip(".") + " fps"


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


def probe_file_info(input_path: Path) -> dict:
    command = [
        "ffprobe", "-v", "error", "-show_format", "-show_streams",
        "-of", "json", str(input_path),
    ]
    try:
        result = subprocess.run(command, capture_output=True, text=True, check=True)
        data = json.loads(result.stdout)
    except (subprocess.CalledProcessError, json.JSONDecodeError) as error:
        detail = getattr(error, "stderr", "").strip()
        raise ClipprError(
            f"could not inspect media{': ' + detail if detail else ''}"
        ) from error
    if not isinstance(data.get("format"), dict) or not isinstance(
        data.get("streams"), list
    ):
        raise ClipprError("could not inspect media: ffprobe returned incomplete data")
    return data


def info_line(label: str, value: object | None) -> str | None:
    if value in (None, "", "unknown", "N/A"):
        return None
    return f"  {label + ':':<14} {value}"


def stream_codec(stream: dict) -> str | None:
    name, long_name = stream.get("codec_name"), stream.get("codec_long_name")
    if long_name and name:
        return f"{long_name} ({name})"
    return long_name or name


def numeric_value(value: object, kind=float):
    try:
        return kind(value)
    except (TypeError, ValueError):
        return None


def frame_rate_value(value: str | None) -> float | None:
    try:
        rate = Fraction(value) if value else Fraction(0)
    except (TypeError, ValueError, ZeroDivisionError):
        return None
    return float(rate) if rate > 0 else None


def grouped_other_streams(streams: list[dict]) -> list[dict]:
    groups: dict[tuple, dict] = {}
    for stream in streams:
        stream_type = stream.get("codec_type") or "other"
        codec_tag = stream.get("codec_tag_string")
        handler = (stream.get("tags") or {}).get("handler_name")
        codec = stream.get("codec_name")
        if codec_tag == "mebx" and handler == "Core Media Metadata":
            description = "Apple Core Media Metadata"
        else:
            description = handler or stream.get("codec_long_name") or codec or stream_type
        key = (stream_type, description, codec_tag, codec)
        if key not in groups:
            groups[key] = {
                "type": stream_type,
                "description": description,
                "codec": codec,
                "codec_tag": codec_tag,
                "count": 0,
            }
        groups[key]["count"] += 1
    return list(groups.values())


def info_as_json(input_path: Path, data: dict) -> dict:
    metadata = data["format"]
    streams = data["streams"]
    duration = numeric_value(metadata.get("duration"))
    size = input_path.stat().st_size
    result = {
        "file": {
            "name": input_path.name,
            "path": str(input_path),
            "size_bytes": size,
            "size_display": format_file_size(size),
            "duration_seconds": duration,
            "duration_display": format_duration(duration) if duration is not None else None,
            "container": metadata.get("format_long_name") or metadata.get("format_name"),
            "bitrate_bps": numeric_value(metadata.get("bit_rate"), int),
            "bitrate_display": format_bitrate(metadata.get("bit_rate")),
        },
        "video": [],
        "audio": [],
        "metadata": [],
        "other_streams": [],
    }
    for stream in streams:
        stream_type = stream.get("codec_type")
        if stream_type == "video":
            rate_text = stream.get("avg_frame_rate") or stream.get("r_frame_rate")
            color = {
                name: stream.get(source)
                for name, source in (
                    ("space", "color_space"), ("primaries", "color_primaries"),
                    ("transfer", "color_transfer"), ("range", "color_range"),
                )
                if stream.get(source) not in (None, "unknown", "N/A")
            }
            result["video"].append({
                "index": stream.get("index"),
                "codec": stream.get("codec_name"),
                "codec_description": stream.get("codec_long_name"),
                "profile": stream.get("profile"),
                "width": stream.get("width"),
                "height": stream.get("height"),
                "frame_rate": frame_rate_value(rate_text),
                "frame_rate_display": format_frame_rate(rate_text),
                "pixel_format": stream.get("pix_fmt"),
                "bitrate_bps": numeric_value(stream.get("bit_rate"), int),
                "bitrate_display": format_bitrate(stream.get("bit_rate")),
                "color": color or None,
            })
        elif stream_type == "audio":
            language = (stream.get("tags") or {}).get("language")
            result["audio"].append({
                "index": stream.get("index"),
                "codec": stream.get("codec_name"),
                "codec_description": stream.get("codec_long_name"),
                "profile": stream.get("profile"),
                "channels": stream.get("channels"),
                "channel_layout": stream.get("channel_layout"),
                "sample_rate_hz": numeric_value(stream.get("sample_rate"), int),
                "bitrate_bps": numeric_value(stream.get("bit_rate"), int),
                "bitrate_display": format_bitrate(stream.get("bit_rate")),
                "language": None if language == "und" else language,
            })
    others = [
        stream for stream in streams
        if stream.get("codec_type") not in {"video", "audio"}
    ]
    for group in grouped_other_streams(others):
        destination = "metadata" if group["type"] == "data" else "other_streams"
        result[destination].append(group)
    return result


def render_info(input_path: Path, data: dict) -> str:
    metadata = data["format"]
    streams = data["streams"]
    try:
        duration = float(metadata.get("duration"))
    except (TypeError, ValueError):
        duration = None

    lines = ["Media information", "", "File"]
    file_values = [
        ("Name", input_path.name),
        ("Path", str(input_path)),
        ("Size", format_file_size(input_path.stat().st_size)),
        ("Duration", format_duration(duration) if duration is not None else "Unknown"),
        ("Container", metadata.get("format_long_name") or metadata.get("format_name")),
        ("Bitrate", format_bitrate(metadata.get("bit_rate"))),
    ]
    lines.extend(line for label, value in file_values if (line := info_line(label, value)))

    video_streams = [stream for stream in streams if stream.get("codec_type") == "video"]
    audio_streams = [stream for stream in streams if stream.get("codec_type") == "audio"]
    other_streams = [
        stream for stream in streams
        if stream.get("codec_type") not in {"video", "audio"}
    ]

    for index, stream in enumerate(video_streams, 1):
        title = "Video" if len(video_streams) == 1 else f"Video {index}"
        lines.extend(["", title])
        width, height = stream.get("width"), stream.get("height")
        resolution = f"{width} × {height}" if width and height else None
        rate = stream.get("avg_frame_rate") or stream.get("r_frame_rate")
        color = ", ".join(
            str(value) for value in (
                stream.get("color_space"), stream.get("color_primaries"),
                stream.get("color_transfer"), stream.get("color_range"),
            ) if value not in (None, "unknown", "N/A")
        ) or None
        values = [
            ("Codec", stream_codec(stream)),
            ("Profile", stream.get("profile")),
            ("Resolution", resolution),
            ("Frame rate", format_frame_rate(rate)),
            ("Pixel format", stream.get("pix_fmt")),
            ("Bitrate", format_bitrate(stream.get("bit_rate"))),
            ("Color", color),
        ]
        lines.extend(line for label, value in values if (line := info_line(label, value)))

    if not video_streams:
        lines.extend(["", "Video", "  None"])

    for index, stream in enumerate(audio_streams, 1):
        title = "Audio" if len(audio_streams) == 1 else f"Audio {index}"
        lines.extend(["", title])
        sample_rate = stream.get("sample_rate")
        try:
            sample_rate_text = f"{int(sample_rate) / 1000:g} kHz"
        except (TypeError, ValueError):
            sample_rate_text = None
        layout = stream.get("channel_layout")
        channels = stream.get("channels")
        channel_text = layout
        if channels and layout:
            noun = "channel" if channels == 1 else "channels"
            channel_text = f"{layout} ({channels} {noun})"
        elif channels:
            noun = "channel" if channels == 1 else "channels"
            channel_text = f"{channels} {noun}"
        language = (stream.get("tags") or {}).get("language")
        if language == "und":
            language = None
        values = [
            ("Codec", stream_codec(stream)),
            ("Profile", stream.get("profile")),
            ("Channels", channel_text),
            ("Sample rate", sample_rate_text),
            ("Bitrate", format_bitrate(stream.get("bit_rate"))),
            ("Language", language),
        ]
        lines.extend(line for label, value in values if (line := info_line(label, value)))

    if not audio_streams:
        lines.extend(["", "Audio", "  None"])
    groups = grouped_other_streams(other_streams)
    metadata_groups = [group for group in groups if group["type"] == "data"]
    remaining_groups = [group for group in groups if group["type"] != "data"]
    if metadata_groups:
        lines.extend(["", "Metadata"])
        for group in metadata_groups:
            tag = f" ({group['codec_tag']})" if group["codec_tag"] else ""
            lines.append(f"  {group['count']} × {group['description']}{tag}")
    if remaining_groups:
        lines.extend(["", "Other streams"])
        for group in remaining_groups:
            tag = f" ({group['codec_tag']})" if group["codec_tag"] else ""
            lines.append(f"  {group['count']} × {group['description']}{tag}")
    return "\n".join(lines)


def run_info(args: argparse.Namespace) -> int:
    input_path = require_input(args.input)
    data = probe_file_info(input_path)
    if args.json:
        print(json.dumps(info_as_json(input_path, data), indent=2, ensure_ascii=False))
    else:
        print(render_info(input_path, data))
    return 0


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


def assemble_command(
    input_paths: Sequence[Path], output_path: Path, media: Sequence[dict]
) -> list[str]:
    """Build a normalized concat command that retains each clip's audio."""
    command = ["ffmpeg", "-hide_banner", "-n"]
    for input_path in input_paths:
        command.extend(["-i", str(input_path)])

    filters = []
    concat_inputs = []
    for index, details in enumerate(media):
        filters.append(
            f"[{index}:v:0]setsar=1,format=yuv420p,"
            f"setpts=PTS-STARTPTS[v{index}]"
        )
        if details["audio"]:
            filters.append(
                f"[{index}:a:0]aresample=48000,"
                "aformat=sample_rates=48000:channel_layouts=stereo,"
                f"asetpts=PTS-STARTPTS[a{index}]"
            )
        else:
            filters.append(
                "anullsrc=channel_layout=stereo:sample_rate=48000,"
                f"atrim=duration={format_seconds(details['duration'])},"
                f"asetpts=PTS-STARTPTS[a{index}]"
            )
        concat_inputs.append(f"[v{index}][a{index}]")

    filters.append(
        "".join(concat_inputs)
        + f"concat=n={len(input_paths)}:v=1:a=1[outv][outa]"
    )
    command.extend([
        "-filter_complex", ";".join(filters),
        "-map", "[outv]", "-map", "[outa]",
        "-c:v", "libx264", "-preset", "medium", "-crf", "18",
        "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "256k",
        "-movflags", "+faststart", str(output_path),
    ])
    return command


def run_assemble(args: argparse.Namespace) -> int:
    directory = Path.cwd().resolve()
    output_path = directory / "combined.mp4"
    if output_path.exists():
        raise ClipprError(f"output already exists: {output_path}")

    input_paths = sorted(
        (path.resolve() for path in directory.glob("*.mp4") if path.is_file()),
        key=lambda path: path.name,
    )
    if not input_paths:
        raise ClipprError(f"no .mp4 files found in: {directory}")

    media = [probe_media(path) for path in input_paths]
    expected = (media[0]["width"], media[0]["height"])
    mismatches = [
        (path, details["width"], details["height"])
        for path, details in zip(input_paths, media)
        if (details["width"], details["height"]) != expected
    ]
    if mismatches:
        mismatch_text = ", ".join(
            f"{path.name} ({width}x{height})"
            for path, width, height in mismatches
        )
        raise ClipprError(
            f"all clips must have the same dimensions; expected "
            f"{expected[0]}x{expected[1]}, but found {mismatch_text}"
        )

    command = assemble_command(input_paths, output_path, media)
    print("Clips (in assembly order):")
    for path in input_paths:
        print(f"  {path.name}")
    print_command(command)
    if args.dry_run:
        return 0

    print("\nRunning FFmpeg…", flush=True)
    result = subprocess.run(command)
    if result.returncode != 0:
        raise ClipprError(
            f"FFmpeg failed with exit code {result.returncode}. "
            "Review its output above for details."
        )
    print(f"\nDone: {output_path}")
    return 0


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
    if args.command == "take-end":
        source_duration = probe_duration(input_path)
        if args.duration > source_duration:
            raise ClipprError(
                f"cannot take {format_seconds(args.duration)}s from the end of a "
                f"{format_seconds(source_duration)}s video"
            )
        return video_command(
            input_path, output_path, start=source_duration - args.duration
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
        epilog=(
            "For detailed help with a subcommand, run: clippr help COMMAND "
            "(for example: clippr help assemble)"
        ),
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    trim_start = subparsers.add_parser("trim-start", help="remove the first N seconds")
    add_common_arguments(trim_start)
    trim_start.add_argument("duration", type=parse_time, help="amount to remove")

    trim_end = subparsers.add_parser("trim-end", help="remove the last N seconds")
    add_common_arguments(trim_end)
    trim_end.add_argument("duration", type=parse_time, help="amount to remove")

    take_end = subparsers.add_parser("take-end", help="keep only the last N seconds")
    add_common_arguments(take_end)
    take_end.add_argument("duration", type=parse_time, help="amount to keep")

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

    info = subparsers.add_parser(
        "info", help="show human-readable information about a media file"
    )
    info.add_argument("input", type=Path, help="media file to inspect")
    info.add_argument(
        "--json", action="store_true", help="write structured JSON to stdout"
    )

    assemble = subparsers.add_parser(
        "assemble", help="combine all .mp4 clips in the current directory"
    )
    assemble.add_argument(
        "--dry-run", action="store_true", help="print the command without running it"
    )

    help_parser = subparsers.add_parser(
        "help", help="show all commands or detailed help for one command"
    )
    help_parser.add_argument(
        "topic", nargs="?", choices=sorted(subparsers.choices), metavar="COMMAND",
        help="command to show detailed usage for",
    )
    return parser


def run_help(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    if args.topic is None:
        parser.print_help()
        return 0

    subparsers = next(
        action
        for action in parser._actions
        if isinstance(action, argparse._SubParsersAction)
    )
    subparsers.choices[args.topic].print_help()
    return 0


def interactive_arguments() -> list[str]:
    choices = {
        "1": "trim-start",
        "2": "trim-end",
        "3": "slice",
        "4": "image-to-video",
        "5": "prepend-image",
        "6": "brighten",
        "7": "info",
        "8": "take-end",
        "9": "assemble",
    }
    print("Clippr — choose an operation")
    print("  1. Remove the beginning of a video")
    print("  2. Remove the end of a video")
    print("  3. Extract a slice from a video")
    print("  4. Turn an image into a video")
    print("  5. Prepend an image title card to a video")
    print("  6. Brighten a video")
    print("  7. Show video information")
    print("  8. Keep only the end of a video")
    print("  9. Assemble all MP4 clips in this directory")
    operation = choices.get(input("Selection: ").strip())
    if operation is None:
        raise ClipprError("selection must be 1, 2, 3, 4, 5, 6, 7, 8, or 9")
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
    if operation == "assemble":
        return [operation]
    path = input("Input file: ").strip()
    if not path:
        raise ClipprError("input file cannot be empty")
    arguments = [operation, path]
    if operation in {"trim-start", "trim-end"}:
        arguments.append(input("Amount to remove (seconds or HH:MM:SS): ").strip())
    elif operation == "take-end":
        arguments.append(input("Amount to keep (seconds or HH:MM:SS): ").strip())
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
        parser = create_parser()
        args = parser.parse_args(arguments)

        if args.command == "help":
            return run_help(args, parser)

        required_tools = ["ffprobe"] if args.command == "info" else ["ffmpeg"]
        if args.command in {
            "trim-end", "take-end", "prepend-image", "brighten", "assemble"
        }:
            required_tools.append("ffprobe")
        missing = [tool for tool in required_tools if shutil.which(tool) is None]
        dry_run = getattr(args, "dry_run", False)
        if missing and (
            not dry_run or args.command in {"prepend-image", "brighten"}
        ):
            raise ClipprError(
                f"missing {', '.join(missing)}. Install FFmpeg with: brew install ffmpeg"
            )

        if args.command == "prepend-image":
            return run_prepend_image(args)
        if args.command == "assemble":
            return run_assemble(args)
        if args.command == "info":
            return run_info(args)

        command, output_path = build_command(args)
        print_command(command)
        if dry_run:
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

import argparse
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from clippr.cli import (
    ClipprError,
    aac_fallback_command,
    assemble_command,
    brighten_filter,
    build_command,
    can_stream_copy_prepend,
    create_parser,
    format_duration,
    info_as_json,
    image_command,
    main,
    matching_title_command,
    parse_time,
    parse_timestamp,
    prepend_fallback_command,
    render_info,
    safe_output,
    video_command,
)


class TimeParsingTests(unittest.TestCase):
    def test_accepts_seconds_and_timestamps(self):
        self.assertEqual(parse_time("90"), 90)
        self.assertEqual(parse_time("01:30"), 90)
        self.assertEqual(parse_time("1:02:03.5"), 3723.5)

    def test_rejects_invalid_time(self):
        with self.assertRaises(argparse.ArgumentTypeError):
            parse_time("1:99")
        with self.assertRaises(argparse.ArgumentTypeError):
            parse_time("0")

    def test_slice_timestamp_allows_zero(self):
        self.assertEqual(parse_timestamp("0"), 0)


class NamingTests(unittest.TestCase):
    def test_never_reuses_an_existing_name(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "my clip.mov"
            source.touch()
            first = Path(directory) / "my clip_slice.mp4"
            first.touch()
            self.assertEqual(
                safe_output(source, "slice"),
                Path(directory) / "my clip_slice_2.mp4",
            )

    def test_rejects_source_as_explicit_output(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "clip.mp4"
            source.touch()
            with self.assertRaises(ClipprError):
                safe_output(source, "slice", source)


class InfoTests(unittest.TestCase):
    INFO = {
        "format": {
            "duration": "64.000000",
            "format_long_name": "QuickTime / MOV",
            "bit_rate": "5000000",
        },
        "streams": [
            {
                "codec_type": "video", "codec_name": "h264",
                "codec_long_name": "H.264 / AVC", "profile": "High",
                "width": 1920, "height": 1080, "avg_frame_rate": "30000/1001",
                "pix_fmt": "yuv420p", "bit_rate": "4800000",
                "color_space": "bt709", "color_primaries": "bt709",
                "color_transfer": "bt709", "color_range": "tv",
            },
            {
                "codec_type": "audio", "codec_name": "aac",
                "codec_long_name": "AAC", "profile": "LC", "channels": 2,
                "channel_layout": "stereo", "sample_rate": "48000",
                "bit_rate": "192000", "tags": {"language": "eng"},
            },
            {
                "codec_type": "data", "codec_tag_string": "mebx",
                "tags": {"handler_name": "Core Media Metadata"},
            },
            {
                "codec_type": "data", "codec_tag_string": "mebx",
                "tags": {"handler_name": "Core Media Metadata"},
            },
        ],
    }

    def test_duration_has_seconds_and_compact_form(self):
        self.assertEqual(format_duration(64), "64s (1m4s)")
        self.assertEqual(format_duration(3664.5), "3664.5s (1h1m4.5s)")

    def test_info_report_is_human_readable(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "match.mp4"
            source.write_bytes(b"x" * 2048)
            report = render_info(source, self.INFO)
        self.assertIn("Duration:      64s (1m4s)", report)
        self.assertIn("Size:          2.0 KiB (2,048 bytes)", report)
        self.assertIn("Resolution:    1920 × 1080", report)
        self.assertIn("Frame rate:    29.97 fps", report)
        self.assertIn("Channels:      stereo (2 channels)", report)
        self.assertIn("Sample rate:   48 kHz", report)
        self.assertIn("2 × Apple Core Media Metadata (mebx)", report)

    def test_json_info_is_structured_and_keeps_numeric_values(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "match.mp4"
            source.write_bytes(b"x" * 2048)
            result = info_as_json(source, self.INFO)
        self.assertEqual(result["file"]["duration_seconds"], 64.0)
        self.assertEqual(result["file"]["duration_display"], "64s (1m4s)")
        self.assertEqual(result["file"]["size_bytes"], 2048)
        self.assertAlmostEqual(result["video"][0]["frame_rate"], 29.97003, places=4)
        self.assertEqual(result["audio"][0]["sample_rate_hz"], 48000)
        self.assertEqual(result["metadata"][0]["count"], 2)
        self.assertEqual(
            result["metadata"][0]["description"], "Apple Core Media Metadata"
        )

    def test_info_reports_missing_audio(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "silent.mp4"
            source.touch()
            report = render_info(
                source, {**self.INFO, "streams": [self.INFO["streams"][0]]}
            )
        self.assertIn("\nAudio\n  None", report)

    @patch("clippr.cli.shutil.which", return_value="/usr/bin/ffprobe")
    def test_info_command_prints_report(self, _which):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "match.mp4"
            source.touch()
            output = io.StringIO()
            with patch("clippr.cli.probe_file_info", return_value=self.INFO):
                with redirect_stdout(output):
                    result = main(["info", str(source)])
        self.assertEqual(result, 0)
        self.assertIn("Media information", output.getvalue())
        self.assertIn("Duration:      64s (1m4s)", output.getvalue())

    @patch("clippr.cli.shutil.which", return_value="/usr/bin/ffprobe")
    def test_info_json_command_prints_only_valid_json(self, _which):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "match.mp4"
            source.touch()
            output = io.StringIO()
            with patch("clippr.cli.probe_file_info", return_value=self.INFO):
                with redirect_stdout(output):
                    result = main(["info", str(source), "--json"])
        parsed = json.loads(output.getvalue())
        self.assertEqual(result, 0)
        self.assertEqual(parsed["file"]["duration_seconds"], 64.0)


class CommandTests(unittest.TestCase):
    MEDIA = {
        "duration": 60.0,
        "width": 1920,
        "height": 1080,
        "frame_rate": "30000/1001",
        "video": {
            "codec_name": "h264", "pix_fmt": "yuv420p",
            "time_base": "1/30000", "sample_aspect_ratio": "1:1",
        },
        "audio": {
            "codec_name": "aac", "sample_rate": "48000",
            "channel_layout": "stereo", "channels": 2,
        },
    }

    def test_video_command_keeps_space_in_path_as_one_argument(self):
        command = video_command(
            Path("/tmp/my clip.mov"), Path("/tmp/output clip.mp4"),
            start=2.5, duration=4,
        )
        self.assertIn("/tmp/my clip.mov", command)
        self.assertIn("/tmp/output clip.mp4", command)
        self.assertEqual(command[command.index("-ss") + 1], "2.5")
        self.assertEqual(command[command.index("-c:a") + 1], "copy")

    def test_brighten_defaults_to_balanced_preset(self):
        args = create_parser().parse_args(["brighten", "clip.mp4"])
        self.assertEqual(args.preset, "balanced")
        self.assertEqual(
            brighten_filter(args),
            "eq=brightness=0.02:gamma=1.25:gamma_weight=0.8:"
            "contrast=1.05:saturation=1.06",
        )

    def test_strong_brighten_denoises_and_allows_overrides(self):
        args = create_parser().parse_args([
            "brighten", "clip.mp4", "strong", "--gamma", "1.35",
            "--saturation", "1.05",
        ])
        video_filter = brighten_filter(args)
        self.assertTrue(video_filter.startswith("hqdn3d=2:2:4:4,"))
        self.assertIn("gamma=1.35", video_filter)
        self.assertIn("saturation=1.05", video_filter)

    def test_denoise_can_be_enabled_or_disabled_per_preset(self):
        mild = create_parser().parse_args([
            "brighten", "clip.mp4", "mild", "--denoise",
        ])
        strong = create_parser().parse_args([
            "brighten", "clip.mp4", "strong", "--no-denoise",
        ])
        self.assertIn("hqdn3d", brighten_filter(mild))
        self.assertNotIn("hqdn3d", brighten_filter(strong))

    @patch("clippr.cli.probe_media", return_value=MEDIA)
    def test_brighten_command_uses_quality_settings_and_preset_name(self, _probe):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "game.mov"
            source.touch()
            args = create_parser().parse_args([
                "brighten", str(source), "mild", "--dry-run",
            ])
            command, output = build_command(args)
            self.assertEqual(output.name, "game_brighten_mild.mp4")
            self.assertEqual(command[command.index("-crf") + 1], "18")
            self.assertEqual(command[command.index("-c:a") + 1], "copy")
            self.assertIn("gamma=1.1", command[command.index("-vf") + 1])

    def test_brighten_rejects_hdr_video(self):
        media = {
            **self.MEDIA,
            "video": {**self.MEDIA["video"], "color_transfer": "smpte2084"},
        }
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "hdr.mp4"
            source.touch()
            args = create_parser().parse_args(["brighten", str(source)])
            with patch("clippr.cli.probe_media", return_value=media):
                with self.assertRaisesRegex(ClipprError, "supports SDR video only"):
                    build_command(args)

    def test_brighten_override_bounds_are_validated(self):
        with self.assertRaises(SystemExit):
            create_parser().parse_args([
                "brighten", "clip.mp4", "--gamma", "4",
            ])

    def test_aac_fallback_replaces_audio_copy_at_high_quality(self):
        command = video_command(Path("input.mov"), Path("output.mp4"), start=2.5)
        fallback = aac_fallback_command(command)
        self.assertEqual(fallback[fallback.index("-c:a") + 1], "aac")
        self.assertEqual(fallback[fallback.index("-b:a") + 1], "256k")
        self.assertNotIn("copy", fallback)

    @patch("clippr.cli.shutil.which", return_value="/usr/bin/ffmpeg")
    def test_failed_audio_copy_removes_partial_output_and_retries_with_aac(
        self, _which
    ):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "clip.mov"
            output = Path(directory) / "trimmed.mp4"
            source.touch()
            commands = []

            def run(command):
                commands.append(command)
                if len(commands) == 1:
                    output.touch()
                    return SimpleNamespace(returncode=1)
                self.assertFalse(output.exists())
                return SimpleNamespace(returncode=0)

            with patch("clippr.cli.subprocess.run", side_effect=run):
                result = main([
                    "trim-start", str(source), "5", "--output", str(output)
                ])

            self.assertEqual(result, 0)
            self.assertEqual(commands[0][commands[0].index("-c:a") + 1], "copy")
            self.assertEqual(commands[1][commands[1].index("-c:a") + 1], "aac")
            self.assertEqual(commands[1][commands[1].index("-b:a") + 1], "256k")

    def test_image_defaults_are_compatible(self):
        command = image_command(Path("image.png"), Path("out.mp4"), 5)
        self.assertIn("yuv420p", command[command.index("-vf") + 1])
        self.assertEqual(command[command.index("-framerate") + 1], "30")
        self.assertIn(
            "anullsrc=channel_layout=stereo:sample_rate=48000", command
        )
        self.assertEqual(command[command.index("-c:a") + 1], "aac")
        self.assertEqual(command[command.index("-b:a") + 1], "192k")
        self.assertIn("1:a:0", command)

    def test_matching_title_uses_source_stream_properties(self):
        command = matching_title_command(
            Path("title.png"), Path("title.mp4"), 5, self.MEDIA
        )
        video_filter = command[command.index("-vf") + 1]
        self.assertIn("scale=1920:1080", video_filter)
        self.assertIn("fps=30000/1001", video_filter)
        self.assertEqual(
            command[command.index("-video_track_timescale") + 1], "30000"
        )
        self.assertTrue(can_stream_copy_prepend(self.MEDIA))

    def test_prepend_fallback_synthesizes_audio_when_source_is_silent(self):
        media = {**self.MEDIA, "audio": None}
        command = prepend_fallback_command(
            Path("video.mp4"), Path("title.png"), Path("out.mp4"), 5, media
        )
        graph = command[command.index("-filter_complex") + 1]
        self.assertIn("anullsrc=channel_layout=stereo:sample_rate=48000", graph)
        self.assertIn("atrim=duration=60", graph)
        self.assertFalse(can_stream_copy_prepend(media))

    @patch("clippr.cli.shutil.which", return_value="/usr/bin/tool")
    @patch("clippr.cli.probe_media", return_value=MEDIA)
    def test_prepend_uses_stream_copy_when_compatible(self, _probe, _which):
        with tempfile.TemporaryDirectory() as directory:
            video = Path(directory) / "video.mp4"
            image = Path(directory) / "title.png"
            output = Path(directory) / "final.mp4"
            video.touch()
            image.touch()
            commands = []

            def run(command):
                commands.append(command)
                Path(command[-1]).touch()
                return SimpleNamespace(returncode=0)

            with patch("clippr.cli.subprocess.run", side_effect=run):
                result = main([
                    "prepend-image", str(video), str(image), "5",
                    "--output", str(output),
                ])

            self.assertEqual(result, 0)
            self.assertTrue(output.exists())
            self.assertEqual(len(commands), 2)
            self.assertIn("libx264", commands[0])
            self.assertEqual(commands[1][commands[1].index("-c") + 1], "copy")

    @patch("clippr.cli.shutil.which", return_value="/usr/bin/tool")
    @patch("clippr.cli.probe_media", return_value=MEDIA)
    def test_prepend_falls_back_when_copy_concat_fails(self, _probe, _which):
        with tempfile.TemporaryDirectory() as directory:
            video = Path(directory) / "video.mp4"
            image = Path(directory) / "title.png"
            output = Path(directory) / "final.mp4"
            video.touch()
            image.touch()
            commands = []

            def run(command):
                commands.append(command)
                if len(commands) == 2:
                    return SimpleNamespace(returncode=1)
                Path(command[-1]).touch()
                return SimpleNamespace(returncode=0)

            with patch("clippr.cli.subprocess.run", side_effect=run):
                result = main([
                    "prepend-image", str(video), str(image),
                    "--output", str(output),
                ])

            self.assertEqual(result, 0)
            self.assertEqual(len(commands), 3)
            self.assertTrue(output.exists())
            self.assertIn("-filter_complex", commands[2])
            self.assertEqual(commands[2][commands[2].index("-crf") + 1], "18")

    @patch("clippr.cli.probe_duration", return_value=100.0)
    def test_trim_end_calculates_remaining_duration(self, _probe):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "clip.mov"
            source.touch()
            args = argparse.Namespace(
                command="trim-end", input=source, output=None, duration=12.5
            )
            command, _ = build_command(args)
            self.assertEqual(command[command.index("-t") + 1], "87.5")

    @patch("clippr.cli.probe_duration", return_value=114.53)
    def test_take_end_calculates_start_from_exact_duration(self, _probe):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "clip.mov"
            source.touch()
            args = argparse.Namespace(
                command="take-end", input=source, output=None, duration=5.0
            )
            command, output = build_command(args)
            self.assertEqual(command[command.index("-ss") + 1], "109.53")
            self.assertNotIn("-t", command)
            self.assertEqual(output.name, "clip_take_end.mp4")

    @patch("clippr.cli.probe_duration", return_value=4.5)
    def test_take_end_rejects_duration_longer_than_video(self, _probe):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "clip.mov"
            source.touch()
            args = argparse.Namespace(
                command="take-end", input=source, output=None, duration=5.0
            )
            with self.assertRaisesRegex(ClipprError, "cannot take 5s"):
                build_command(args)


class AssembleTests(unittest.TestCase):
    MEDIA = {
        "duration": 10.0,
        "width": 1920,
        "height": 1080,
        "frame_rate": "30/1",
        "video": {"codec_name": "h264", "pix_fmt": "yuv420p"},
        "audio": {
            "codec_name": "aac", "sample_rate": "48000",
            "channel_layout": "stereo", "channels": 2,
        },
    }

    def test_command_combines_video_and_audio(self):
        media = [self.MEDIA, {**self.MEDIA, "duration": 4.5, "audio": None}]
        command = assemble_command(
            [Path("a.mp4"), Path("b.mp4")], Path("combined.mp4"), media
        )
        graph = command[command.index("-filter_complex") + 1]
        self.assertIn("[0:a:0]aresample=48000", graph)
        self.assertIn("anullsrc=channel_layout=stereo:sample_rate=48000", graph)
        self.assertIn("atrim=duration=4.5", graph)
        self.assertIn("concat=n=2:v=1:a=1[outv][outa]", graph)
        self.assertEqual(command[command.index("-c:a") + 1], "aac")

    @patch("clippr.cli.shutil.which", return_value="/usr/bin/tool")
    def test_assemble_uses_filename_order(self, _which):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "z-last.mp4").touch()
            (root / "a-first.mp4").touch()
            commands = []

            def run(command):
                commands.append(command)
                return SimpleNamespace(returncode=0)

            with patch("clippr.cli.Path.cwd", return_value=root):
                with patch("clippr.cli.probe_media", return_value=self.MEDIA):
                    with patch("clippr.cli.subprocess.run", side_effect=run):
                        result = main(["assemble"])

        self.assertEqual(result, 0)
        inputs = [
            commands[0][index + 1]
            for index, value in enumerate(commands[0]) if value == "-i"
        ]
        self.assertEqual(
            [Path(value).name for value in inputs],
            ["a-first.mp4", "z-last.mp4"],
        )
        self.assertEqual(Path(commands[0][-1]).name, "combined.mp4")

    @patch("clippr.cli.shutil.which", return_value="/usr/bin/tool")
    def test_existing_combined_file_stops_before_probe(self, _which):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "clip.mp4").touch()
            (root / "combined.mp4").touch()
            errors = io.StringIO()
            with patch("clippr.cli.Path.cwd", return_value=root):
                with patch("clippr.cli.probe_media") as probe:
                    with redirect_stderr(errors):
                        result = main(["assemble"])

        self.assertEqual(result, 1)
        probe.assert_not_called()
        self.assertIn("output already exists", errors.getvalue())

    @patch("clippr.cli.shutil.which", return_value="/usr/bin/tool")
    def test_dimension_mismatch_stops_before_ffmpeg(self, _which):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "a.mp4").touch()
            (root / "b.mp4").touch()
            different = {**self.MEDIA, "width": 1280, "height": 720}
            errors = io.StringIO()
            with patch("clippr.cli.Path.cwd", return_value=root):
                with patch(
                    "clippr.cli.probe_media", side_effect=[self.MEDIA, different]
                ):
                    with patch("clippr.cli.subprocess.run") as run:
                        with redirect_stderr(errors):
                            result = main(["assemble"])

        self.assertEqual(result, 1)
        run.assert_not_called()
        self.assertIn("same dimensions", errors.getvalue())
        self.assertIn("b.mp4 (1280x720)", errors.getvalue())


class HelpTests(unittest.TestCase):
    def test_help_lists_all_commands_and_top_level_usage(self):
        output = io.StringIO()
        with patch("clippr.cli.shutil.which") as which:
            with redirect_stdout(output):
                result = main(["help"])

        self.assertEqual(result, 0)
        which.assert_not_called()
        help_text = output.getvalue()
        self.assertIn("usage: clippr", help_text)
        for command in (
            "trim-start", "trim-end", "take-end", "slice",
            "image-to-video", "prepend-image", "brighten", "info",
            "assemble", "help",
        ):
            self.assertIn(command, help_text)
        self.assertIn("clippr help COMMAND", help_text)
        self.assertIn("clippr help assemble", help_text)

    def test_help_for_command_shows_detailed_usage(self):
        output = io.StringIO()
        with redirect_stdout(output):
            result = main(["help", "assemble"])

        self.assertEqual(result, 0)
        self.assertIn("usage: clippr assemble [-h] [--dry-run]", output.getvalue())
        self.assertIn("--dry-run", output.getvalue())


if __name__ == "__main__":
    unittest.main()

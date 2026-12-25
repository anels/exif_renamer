import datetime
import logging
import os
import tempfile
import unittest
from unittest import mock

from PIL import Image

import exif_renamer
from exif_renamer import _parse_creation_time, parse_exif_datetime, sanitize_filename


class TestParseCreationTime(unittest.TestCase):
    def test_utc_z_converts_to_local(self):
        dt = _parse_creation_time("2024-06-01T12:00:00Z")
        expected = datetime.datetime(
            2024, 6, 1, 12, 0, 0, tzinfo=datetime.timezone.utc
        ).astimezone()
        self.assertEqual(dt, expected)

    def test_offset_is_converted(self):
        dt = _parse_creation_time("2024-06-01T12:00:00+02:00")
        expected = datetime.datetime(
            2024, 6, 1, 12, 0, 0,
            tzinfo=datetime.timezone(datetime.timedelta(hours=2)),
        ).astimezone()
        self.assertEqual(dt, expected)

    def test_naive_stays_naive(self):
        dt = _parse_creation_time("2024-06-01T12:00:00")
        self.assertIsNone(dt.tzinfo)

    def test_fractional_seconds(self):
        dt = _parse_creation_time("2024-06-01T12:00:00.000Z")
        expected = datetime.datetime(
            2024, 6, 1, 12, 0, 0, tzinfo=datetime.timezone.utc
        ).astimezone()
        self.assertEqual(dt, expected)

    def test_epoch_sentinels_are_ignored(self):
        # Cameras with an unset clock write the QuickTime/Unix epochs.
        for stamp in (
            "1970-01-01T00:00:00Z",
            "1904-01-01T00:00:00Z",
            "1970-01-01T00:00:00",  # naive twin
        ):
            with self.subTest(stamp=stamp):
                self.assertIsNone(_parse_creation_time(stamp))


class TestParseExifDatetime(unittest.TestCase):
    def test_plain(self):
        self.assertEqual(
            parse_exif_datetime("2024:06:01 12:00:00"), datetime.datetime(2024, 6, 1, 12, 0)
        )

    def test_subseconds_are_truncated(self):
        self.assertEqual(
            parse_exif_datetime("2024:06:01 12:00:00.55"), datetime.datetime(2024, 6, 1, 12, 0)
        )

    def test_hour_24_rolls_to_next_day(self):
        self.assertEqual(
            parse_exif_datetime("2024:06:01 24:30:16"), datetime.datetime(2024, 6, 2, 0, 30, 16)
        )

    def test_mixed_nul_and_space_padding(self):
        for raw in ("2024:06:01 12:00:00 \x00", "\x00 2024:06:01 12:00:00"):
            with self.subTest(raw=raw):
                self.assertEqual(parse_exif_datetime(raw), datetime.datetime(2024, 6, 1, 12, 0))

    def test_unset_clock_sentinel_is_rejected(self):
        self.assertIsNone(parse_exif_datetime("0000:00:00 00:00:00"))

    def test_unpadded_fields_and_extra_spaces(self):
        # strptime accepted these; the regex must not be stricter than it was.
        for raw in ("2024:6:1 9:05:00", "2024:06:01  12:00:00"):
            with self.subTest(raw=raw):
                self.assertIsNotNone(parse_exif_datetime(raw))


class TestSanitizeFilename(unittest.TestCase):
    def test_collapses_doubled_vendor_prefix(self):
        self.assertEqual(
            sanitize_filename("2024-06-01 12.00.00 Canon_Canon_EOS_R5"),
            "2024-06-01 12.00.00 Canon_EOS_R5",
        )

    def test_strips_nul_and_slash(self):
        self.assertEqual(sanitize_filename("a\x00b/c"), "ab_c")

    def test_strips_backslash(self):
        self.assertEqual(sanitize_filename("a\\b"), "a_b")

    def test_replaces_windows_invalid_chars(self):
        # ':' would turn the destination into an NTFS alternate data stream.
        self.assertEqual(
            sanitize_filename("2024-06-01 12.00.00 Canon_EOS:R5?"),
            "2024-06-01 12.00.00 Canon_EOS_R5_",
        )


class TestScanDir(unittest.TestCase):
    def _scan(self, tmp):
        with mock.patch.object(
            exif_renamer, "get_image_exif_datetime", return_value="2024-06-01 12.00.00"
        ):
            exif_renamer.scan_dir(tmp, verbose=False)

    def test_same_timestamp_suffixes_follow_original_name_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("c.jpg", "a.jpg", "b.jpg"):
                with open(os.path.join(tmp, name), "w") as f:
                    f.write(name)
            self._scan(tmp)

            renamed = os.path.join(tmp, "renamed")
            expected = {
                "2024-06-01 12.00.00.jpg": "a.jpg",
                "2024-06-01 12.00.00-1.jpg": "b.jpg",
                "2024-06-01 12.00.00-2.jpg": "c.jpg",
            }
            self.assertEqual(sorted(os.listdir(renamed)), sorted(expected))
            for new_name, original in expected.items():
                with open(os.path.join(renamed, new_name)) as f:
                    self.assertEqual(f.read(), original)

    def test_each_move_is_logged(self):
        with tempfile.TemporaryDirectory() as tmp:
            open(os.path.join(tmp, "a.jpg"), "w").close()
            with self.assertLogs(level="INFO") as logs:
                self._scan(tmp)
            expected = f"{os.path.join(tmp, 'a.jpg')} => 2024-06-01 12.00.00.jpg"
            self.assertTrue(any(expected in line for line in logs.output))

    def test_suffix_continues_from_existing_renamed_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "renamed"))
            open(os.path.join(tmp, "renamed", "2024-06-01 12.00.00.jpg"), "w").close()
            open(os.path.join(tmp, "a.jpg"), "w").close()
            self._scan(tmp)
            self.assertIn("2024-06-01 12.00.00-1.jpg", os.listdir(os.path.join(tmp, "renamed")))

    def test_suffix_probing_is_linear(self):
        with tempfile.TemporaryDirectory() as tmp:
            for i in range(20):
                open(os.path.join(tmp, f"f{i:02}.jpg"), "w").close()
            real_open = os.open
            calls = []

            def counting_open(path, flags, *args):
                calls.append(flags)
                return real_open(path, flags, *args)

            with mock.patch.object(exif_renamer.os, "open", counting_open):
                with mock.patch.object(
                    exif_renamer, "get_image_exif_datetime", return_value="2024-06-01 12.00.00"
                ):
                    exif_renamer.scan_dir(tmp, verbose=False)
            self.assertTrue(calls)
            self.assertTrue(all(flags & os.O_EXCL for flags in calls))
            self.assertLess(len(calls), 60)


class TestFallbacks(unittest.TestCase):
    def test_error_reported_after_a_successful_rename_keeps_the_file(self):
        real_replace = os.replace

        def replace(src, dst):
            real_replace(src, dst)
            raise OSError("network name no longer available")

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "x.jpg")
            Image.new("RGB", (8, 8)).save(path)
            with mock.patch.object(exif_renamer.os, "replace", side_effect=replace):
                self.assertEqual(exif_renamer.scan_dir(tmp, verbose=False), 0)
            renamed = os.path.join(tmp, "renamed")
            self.assertEqual([os.path.getsize(os.path.join(renamed, n)) > 0 for n in os.listdir(renamed)], [True])

    def test_bad_video_time_falls_back_to_earlier_file_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "v.mp4")
            open(path, "w").close()
            os.utime(path, (2000, 2000))
            streams = [{"tags": {"creation_time": "0000-00-00T00:00:00Z"}}]
            with mock.patch.object(exif_renamer.ffmpeg, "probe", return_value={"streams": streams}):
                exif_renamer.scan_dir(tmp, verbose=False)
            expected = datetime.datetime.fromtimestamp(2000).strftime("%Y-%m-%d %H.%M.%S") + ".mp4"
            self.assertEqual(os.listdir(os.path.join(tmp, "renamed")), [expected])

    def test_valid_video_time_wins_over_file_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            open(os.path.join(tmp, "v.mp4"), "w").close()
            streams = [{"tags": {"creation_time": "2024-06-01T12:00:00Z"}}]
            with mock.patch.object(exif_renamer.ffmpeg, "probe", return_value={"streams": streams}):
                exif_renamer.scan_dir(tmp, verbose=False)
            expected = datetime.datetime(
                2024, 6, 1, 12, tzinfo=datetime.timezone.utc
            ).astimezone().strftime("%Y-%m-%d %H.%M.%S") + ".mp4"
            self.assertEqual(os.listdir(os.path.join(tmp, "renamed")), [expected])

    def test_bad_first_stream_still_uses_later_valid_stream(self):
        streams = [
            {"tags": {"creation_time": "0000-00-00T00:00:00Z"}},
            {"tags": {"creation_time": "2024-06-01T12:00:00Z"}},
        ]
        with mock.patch.object(exif_renamer.ffmpeg, "probe", return_value={"streams": streams}):
            dt = exif_renamer.get_video_creation_time("x.mp4")
        expected = datetime.datetime(2024, 6, 1, 12, tzinfo=datetime.timezone.utc).astimezone()
        self.assertEqual(dt, expected)

    def test_bad_datetime_original_falls_back_to_datetime(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "x.jpg")
            exif = Image.Exif()
            exif[0x8769] = {0x9003: "0000:00:00 00:00:00"}
            exif[0x0132] = "2024:06:01 10:00:00"
            Image.new("RGB", (8, 8)).save(p, "jpeg", exif=exif.tobytes())
            self.assertEqual(
                exif_renamer.get_image_exif_datetime(p, verbose=False), "2024-06-01 10.00.00"
            )

    def test_make_and_model_are_stripped(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "x.jpg")
            exif = Image.Exif()
            exif[0x8769] = {0x9003: "2024:06:01 10:00:00"}
            exif[0x010F] = "Canon "
            exif[0x0110] = "Canon EOS "
            Image.new("RGB", (8, 8)).save(p, "jpeg", exif=exif.tobytes())
            self.assertEqual(
                exif_renamer.get_image_exif_datetime(p, verbose=False),
                "2024-06-01 10.00.00 Canon_Canon_EOS",
            )

    def test_walk_error_is_counted(self):
        def fake_walk(root, topdown=True, onerror=None):
            onerror(OSError("denied"))
            yield from ()

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(exif_renamer.os, "walk", fake_walk):
                with self.assertRaises(SystemExit) as exit_info:
                    self._main(tmp)
            self.assertEqual(exit_info.exception.code, 1)

    def test_log_file_falls_back_to_cwd(self):
        with tempfile.TemporaryDirectory() as tmp:
            real_handler = logging.FileHandler
            calls = []

            def handler(path, **kwargs):
                calls.append(path)
                if len(calls) == 1:
                    raise PermissionError("denied")
                return real_handler(path, **kwargs)

            with mock.patch.object(exif_renamer.logging, "FileHandler", handler):
                with mock.patch.object(exif_renamer.os, "getcwd", return_value=tmp):
                    with mock.patch.object(exif_renamer.logging, "basicConfig") as basic_config:
                        with mock.patch.object(exif_renamer, "scan_dir", return_value=0):
                            with mock.patch.object(exif_renamer, "register_heif_opener"):
                                with mock.patch.object(
                                    exif_renamer.sys, "argv", ["exif-renamer", "-p", tmp]
                                ):
                                    exif_renamer.main()
            handlers = basic_config.call_args.kwargs["handlers"]
            try:
                self.assertTrue(calls[1].startswith(tmp))
                self.assertIsInstance(handlers[0], real_handler)
                self.assertIsInstance(handlers[-1], logging.StreamHandler)
            finally:
                handlers[0].close()

    def test_format_level_creation_time_is_used(self):
        probe = {"streams": [{}], "format": {"tags": {"creation_time": "2024-06-01T12:00:00Z"}}}
        with mock.patch.object(exif_renamer.ffmpeg, "probe", return_value=probe):
            dt = exif_renamer.get_video_creation_time("x.mp4")
        expected = datetime.datetime(2024, 6, 1, 12, tzinfo=datetime.timezone.utc).astimezone()
        self.assertEqual(dt, expected)

    def test_video_location_tags(self):
        cases = (
            ({"location": "+48.8584+002.2945/"}, (48.8584, 2.2945)),
            ({"location-eng": "-33.8688+151.2093/"}, (-33.8688, 151.2093)),
            ({"com.apple.quicktime.location.ISO6709": "+36.1126-115.1767+610.000/"}, (36.1126, -115.1767)),
            ({"location": "+36.1126-115.1767+610.000CRSWGS_84/"}, (36.1126, -115.1767)),
            ({"location": "+0000.0000+00000.0000/"}, None),  # degrees and minutes: not supported
            ({"location": "+00.0000+000.0000/"}, None),
            ({"location": "+95.0000+002.0000/"}, None),
            ({"location": "Paris"}, None),
            ({}, None),
        )
        for tags, expected in cases:
            with self.subTest(tags=tags):
                with mock.patch.object(exif_renamer.ffmpeg, "probe", return_value={"format": {"tags": tags}}):
                    self.assertEqual(exif_renamer.get_video_info("x.mp4"), (None, expected))

    def test_pre_1970_file_time_does_not_raise(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "x.jpg")
            open(path, "w").close()
            os.utime(path, (-100, -100))
            self.assertRegex(
                exif_renamer.get_file_fallback_time(path), r"^\d{4}-\d{2}-\d{2} \d{2}\.\d{2}\.\d{2}$"
            )

    def test_main_exits_nonzero_when_scan_reports_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(exif_renamer, "scan_dir", return_value=1):
                with self.assertRaises(SystemExit) as exit_info:
                    self._main(tmp)
            self.assertEqual(exit_info.exception.code, 1)

    def test_unwritable_log_dir_does_not_crash(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(
                exif_renamer.logging, "FileHandler", side_effect=PermissionError("denied")
            ):
                with mock.patch.object(exif_renamer, "scan_dir", return_value=0):
                    with mock.patch.object(exif_renamer, "register_heif_opener"):
                        with mock.patch.object(
                            exif_renamer.sys, "argv", ["exif-renamer", "-p", tmp]
                        ):
                            exif_renamer.main()  # must not raise

    def _main(self, tmp, argv=()):
        """Run main() with logging and the HEIF opener stubbed; return the basicConfig mock."""
        with mock.patch.object(exif_renamer, "register_heif_opener"):
            with mock.patch.object(exif_renamer.logging, "FileHandler"):
                with mock.patch.object(exif_renamer.logging, "basicConfig") as basic_config:
                    with mock.patch.object(
                        exif_renamer.sys, "argv", ["exif-renamer", "-p", tmp, *argv]
                    ):
                        exif_renamer.main()
        return basic_config

    def test_scan_error_does_not_abort_walk(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "sub"))
            seen = []

            def fake_scan(root, verbose):
                seen.append(root)
                if len(seen) == 1:
                    raise OSError("boom")
                return 0

            with mock.patch.object(exif_renamer, "scan_dir", side_effect=fake_scan):
                with self.assertRaises(SystemExit) as exit_info:
                    self._main(tmp)
            self.assertEqual(len(seen), 2)
            self.assertEqual(exit_info.exception.code, 1)

    def test_hidden_and_renamed_directories_are_not_scanned(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, ".cache"))
            os.makedirs(os.path.join(tmp, "renamed"))
            os.makedirs(os.path.join(tmp, "normal"))
            seen = []

            def fake_scan(root, verbose):
                seen.append(root)
                return 0

            with mock.patch.object(exif_renamer, "scan_dir", side_effect=fake_scan):
                self._main(tmp)
            self.assertEqual(sorted(seen), sorted([tmp, os.path.join(tmp, "normal")]))

    def test_verbose_does_not_raise_the_log_level_to_debug(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(exif_renamer, "scan_dir", return_value=0):
                basic_config = self._main(tmp, ["-v"])
        self.assertEqual(basic_config.call_args.kwargs["level"], logging.INFO)

    def test_already_named_file_stays_in_place(self):
        with tempfile.TemporaryDirectory() as tmp:
            open(os.path.join(tmp, "2024-06-01 12.00.00.jpg"), "w").close()
            with mock.patch.object(
                exif_renamer, "get_image_exif_datetime", return_value="2024-06-01 12.00.00"
            ):
                exif_renamer.scan_dir(tmp, verbose=False)
            self.assertEqual(sorted(os.listdir(tmp)), ["2024-06-01 12.00.00.jpg", "renamed"])
            self.assertEqual(os.listdir(os.path.join(tmp, "renamed")), [])

    def test_directory_with_media_extension_is_not_moved(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "old.jpg"))
            exif_renamer.scan_dir(tmp, verbose=False)
            self.assertTrue(os.path.isdir(os.path.join(tmp, "old.jpg")))
            self.assertFalse(os.path.exists(os.path.join(tmp, "renamed")))

    def test_hidden_files_are_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            open(os.path.join(tmp, "._a.jpg"), "wb").close()
            with mock.patch.object(
                exif_renamer, "get_image_exif_datetime", return_value="2024-06-01 12.00.00"
            ):
                exif_renamer.scan_dir(tmp, verbose=False)
            self.assertFalse(os.path.exists(os.path.join(tmp, "renamed")))

    def test_move_failure_is_returned_as_error_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            open(os.path.join(tmp, "a.jpg"), "w").close()
            with mock.patch.object(
                exif_renamer.os, "replace", side_effect=PermissionError("locked")
            ):
                with self.assertLogs(level="ERROR"):
                    errors = exif_renamer.scan_dir(tmp, verbose=False)
            self.assertEqual(errors, 1)
            self.assertEqual(os.listdir(os.path.join(tmp, "renamed")), [])

    def test_scan_of_renamed_root_is_noop(self):
        with tempfile.TemporaryDirectory() as tmp:
            renamed = os.path.join(tmp, "renamed")
            os.makedirs(renamed)
            open(os.path.join(renamed, "2024-06-01 12.00.00-1.jpg"), "w").close()
            with self.assertLogs(level="INFO"):
                self.assertEqual(exif_renamer.scan_dir(renamed, verbose=False), 0)
            self.assertFalse(os.path.exists(os.path.join(renamed, "renamed")))


if __name__ == "__main__":
    unittest.main()

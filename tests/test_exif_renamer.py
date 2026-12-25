import contextlib
import datetime
import io
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import pillow_heif
from PIL import Image

import exif_renamer
import organize
from exif_renamer import _parse_creation_time, parse_exif_datetime, sanitize_filename
from tests.test_organize import make_photo, make_video, unreadable


class TestParseCreationTime(unittest.TestCase):
    def test_utc_z_converts_to_local(self):
        dt = _parse_creation_time("2024-06-01T12:00:00Z")
        expected = datetime.datetime(
            2024, 6, 1, 12, 0, 0, tzinfo=datetime.timezone.utc
        ).astimezone()
        self.assertEqual(dt, expected)
        # Equal only means the same instant.
        self.assertEqual(dt.utcoffset(), expected.utcoffset())

    def test_offset_is_converted(self):
        dt = _parse_creation_time("2024-06-01T12:00:00+02:00")
        expected = datetime.datetime(
            2024, 6, 1, 12, 0, 0,
            tzinfo=datetime.timezone(datetime.timedelta(hours=2)),
        ).astimezone()
        self.assertEqual(dt, expected)

    def test_naive_stays_naive(self):
        dt = _parse_creation_time("2024-06-01T12:00:00")
        self.assertEqual(dt, datetime.datetime(2024, 6, 1, 12, 0))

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

    def test_bytes_are_decoded(self):
        self.assertEqual(
            parse_exif_datetime(b"2024:06:01 12:00:00\x00"), datetime.datetime(2024, 6, 1, 12, 0)
        )

    def test_unset_clock_and_impossible_hour_are_rejected(self):
        for raw in ("0000:00:00 00:00:00", "2024:06:01 25:00:00"):
            with self.subTest(raw=raw):
                self.assertIsNone(parse_exif_datetime(raw))

    def test_unpadded_fields_and_extra_spaces(self):
        # strptime accepted these; the regex must not be stricter than it was.
        for raw, hour, minute in (("2024:6:1 9:05:00", 9, 5), ("2024:06:01  12:00:00", 12, 0)):
            with self.subTest(raw=raw):
                self.assertEqual(parse_exif_datetime(raw), datetime.datetime(2024, 6, 1, hour, minute))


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

    def test_camera_names_are_shortened(self):
        cameras = {
            ("Canon", "Canon EOS R5"): "Canon_EOS_R5",
            ("OnePlus", "ONEPLUS A6003"): "OnePlus_A6003",
            ("OLYMPUS CORPORATION", "E-M10"): "OLYMPUS_E-M10",
            ("CASIO COMPUTER CO.,LTD ", "EX-Z750"): "CASIO_EX-Z750",
            ("CASIO COMPUTER CO.,LTD.", "EX-Z1000"): "CASIO_EX-Z1000",
            ("PENTAX Corporation", "PENTAX K10D"): "PENTAX_K10D",
            ("NIKON CORPORATION", "NIKON D70"): "NIKON_D70",
        }
        with tempfile.TemporaryDirectory() as tmp:
            for i, camera in enumerate(cameras):
                make_photo(os.path.join(tmp, f"{i}.jpg"), camera=camera)
            exif_renamer.scan_dir(tmp, verbose=False)
            self.assertEqual(
                sorted(os.listdir(os.path.join(tmp, "renamed"))),
                sorted(f"2024-06-01 10.00.00 {name}.jpg" for name in cameras.values()),
            )

    def test_camera_name_cannot_leave_the_renamed_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            make_photo(os.path.join(tmp, "a.jpg"), camera=("a\\..\\..\\b", "c/d:e"))
            exif_renamer.scan_dir(tmp, verbose=False)
            self.assertEqual(os.listdir(tmp), ["renamed"])
            self.assertEqual(
                os.listdir(os.path.join(tmp, "renamed")), ["2024-06-01 10.00.00 a_.._.._b_c_d_e.jpg"]
            )

    def _scan_three(self, tmp, vanished=None):
        """Scan a.jpg, b.jpg and c.jpg, which become new-a.jpg and so on; return (errors, left, renamed)."""
        for name in ("a.jpg", "b.jpg", "c.jpg"):
            open(os.path.join(tmp, name), "w").close()

        def new_name(path, verbose):
            if os.path.basename(path) == vanished:
                raise OSError("vanished")
            return "new-" + os.path.basename(path)[0]

        with mock.patch.object(exif_renamer, "get_image_exif_datetime", new_name), mock.patch("time.sleep"):
            errors = exif_renamer.scan_dir(tmp, verbose=False)
        left = sorted(set(os.listdir(tmp)) - {"renamed"})
        return errors, left, sorted(os.listdir(os.path.join(tmp, "renamed")))

    def test_other_files_are_renamed_after_one_fails(self):
        real_replace, real_open = os.replace, os.open

        def replace(src, dst):
            if os.path.basename(src) == "a.jpg":
                raise PermissionError("locked")
            real_replace(src, dst)

        def reserve(path, *args):
            if os.path.basename(path) == "new-a.jpg":
                raise PermissionError("denied")
            return real_open(path, *args)

        expected = (1, ["a.jpg"], ["new-b.jpg", "new-c.jpg"])
        with self.subTest("move"), tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(exif_renamer.os, "replace", replace):
                self.assertEqual(self._scan_three(tmp), expected)
        with self.subTest("reserve"), tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(exif_renamer.os, "open", reserve):
                self.assertEqual(self._scan_three(tmp), expected)
        with self.subTest("metadata"), tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(self._scan_three(tmp, vanished="a.jpg"), expected)

    def test_other_files_are_renamed_after_an_already_named_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            make_photo(os.path.join(tmp, "2024-06-01 10.00.00.jpg"))
            make_photo(os.path.join(tmp, "b.jpg"), "2024:06:02 10:00:00")
            self.assertEqual(exif_renamer.scan_dir(tmp, verbose=False), 0)
            self.assertEqual(sorted(os.listdir(tmp)), ["2024-06-01 10.00.00.jpg", "renamed"])
            self.assertEqual(os.listdir(os.path.join(tmp, "renamed")), ["2024-06-02 10.00.00.jpg"])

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
    def test_files_that_cannot_be_read_stay_in_place(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("a.jpg", "b.jpg"):
                make_photo(os.path.join(tmp, name))
            open(os.path.join(tmp, "v.mp4"), "w").close()
            no_ffprobe = mock.patch.object(
                exif_renamer, "_probe", side_effect=FileNotFoundError(2, "file not found")
            )
            with unreadable("a.jpg"), no_ffprobe, self.assertLogs(level="ERROR") as logs:
                self.assertEqual(exif_renamer.scan_dir(tmp, verbose=False), 2)
            self.assertIn("cannot run ffprobe", "\n".join(logs.output))
            self.assertEqual(sorted(os.listdir(tmp)), ["a.jpg", "renamed", "v.mp4"])
            self.assertEqual(os.listdir(os.path.join(tmp, "renamed")), ["2024-06-01 10.00.00.jpg"])

    def test_listed_file_that_cannot_be_reached_is_an_error(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(os, "listdir", return_value=["gone.jpg"]):
            with self.assertLogs(level="ERROR") as logs:
                self.assertEqual(exif_renamer.scan_dir(tmp, verbose=False), 1)
        self.assertIn("gone.jpg", logs.output[0])

    def test_damaged_files_get_their_file_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("bad.jpg", "bad.mp4"):
                path = os.path.join(tmp, name)
                with open(path, "wb") as f:
                    f.write(bytes(44))  # ffprobe takes a TIFF header for a picture
                os.utime(path, (200000, 200000))
            with self.assertRaises(subprocess.CalledProcessError):
                exif_renamer._probe(os.path.join(tmp, "bad.mp4"))
            self.assertEqual(exif_renamer.scan_dir(tmp, verbose=False), 0)
            expected = datetime.datetime.fromtimestamp(200000).strftime("%Y-%m-%d %H.%M.%S")
            self.assertEqual(
                sorted(os.listdir(os.path.join(tmp, "renamed"))), [f"{expected}.jpg", f"{expected}.mp4"]
            )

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
            with mock.patch.object(exif_renamer, "_probe", return_value={"streams": streams}):
                exif_renamer.scan_dir(tmp, verbose=False)
            expected = datetime.datetime.fromtimestamp(2000).strftime("%Y-%m-%d %H.%M.%S") + ".mp4"
            self.assertEqual(os.listdir(os.path.join(tmp, "renamed")), [expected])

    def test_valid_video_time_wins_over_file_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            open(os.path.join(tmp, "v.mp4"), "w").close()
            streams = [{"tags": {"creation_time": "2024-06-01T12:00:00Z"}}]
            with mock.patch.object(exif_renamer, "_probe", return_value={"streams": streams}):
                exif_renamer.scan_dir(tmp, verbose=False)
            expected = datetime.datetime(
                2024, 6, 1, 12, tzinfo=datetime.timezone.utc
            ).astimezone().strftime("%Y-%m-%d %H.%M.%S") + ".mp4"
            self.assertEqual(os.listdir(os.path.join(tmp, "renamed")), [expected])

    def test_bad_first_stream_still_uses_later_valid_stream(self):
        expected = datetime.datetime(2024, 6, 1, 12, tzinfo=datetime.timezone.utc).astimezone()
        for bad in ("0000-00-00T00:00:00Z", "1970-01-01T00:00:00Z"):
            streams = [{"tags": {"creation_time": bad}}, {"tags": {"creation_time": "2024-06-01T12:00:00Z"}}]
            with self.subTest(bad=bad):
                with mock.patch.object(exif_renamer, "_probe", return_value={"streams": streams}):
                    self.assertEqual(exif_renamer.get_video_info("x.mp4")[0], expected)

    def test_capture_time_wins_over_change_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "x.jpg")
            make_photo(p, "2024:06:01 10:00:00", changed="2025:01:01 00:00:00")
            self.assertEqual(exif_renamer.get_image_exif_datetime(p, verbose=False), "2024-06-01 10.00.00")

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

    def test_log_file_falls_back_to_script_folder_then_cwd(self):
        with tempfile.TemporaryDirectory() as tmp:
            real_handler = logging.FileHandler
            calls = []

            def handler(path, **kwargs):
                calls.append(path)
                if len(calls) == 1:
                    raise PermissionError("denied")
                return real_handler(path, **kwargs)

            # A file has the name of the log folder, so that folder cannot be created.
            log_dir = os.path.join(tmp, "blocked")
            open(log_dir, "w").close()
            with mock.patch.object(exif_renamer.logging, "FileHandler", handler), \
                    mock.patch.object(exif_renamer, "LOG_DIR", log_dir):
                with mock.patch.object(exif_renamer.os, "getcwd", return_value=tmp):
                    with mock.patch.object(exif_renamer.logging, "basicConfig") as basic_config:
                        with mock.patch.object(exif_renamer, "scan_dir", return_value=0):
                            with mock.patch.object(exif_renamer, "register_heif_opener"):
                                with mock.patch.object(
                                    exif_renamer.sys, "argv", ["exif-renamer", "-p", tmp]
                                ):
                                    exif_renamer.main()
            # Without root handlers, logging.info() calls basicConfig() again.
            handlers = basic_config.call_args_list[0].kwargs["handlers"]
            try:
                self.assertEqual(
                    [os.path.dirname(path) for path in calls], [os.path.dirname(exif_renamer.__file__), tmp]
                )
                self.assertIsInstance(handlers[0], real_handler)
                self.assertIsInstance(handlers[-1], logging.StreamHandler)
            finally:
                handlers[0].close()

    def test_format_level_creation_time_is_used(self):
        probe = {"streams": [{}], "format": {"tags": {"creation_time": "2024-06-01T12:00:00Z"}}}
        with mock.patch.object(exif_renamer, "_probe", return_value=probe):
            dt = exif_renamer.get_video_info("x.mp4")[0]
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
            # The first of _LOCATION_TAGS wins.
            ({"location": "+48.8584+002.2945/", "com.apple.quicktime.location.ISO6709": "+36.1126-115.1767/"},
             (36.1126, -115.1767)),
            ({"location": "+00.0000+010.0000/"}, (0.0, 10.0)),
            ({"location": "+95.0000+002.0000/"}, None),
            ({"location": "Paris"}, None),
            ({}, None),
        )
        for tags, expected in cases:
            with self.subTest(tags=tags):
                with mock.patch.object(exif_renamer, "_probe", return_value={"format": {"tags": tags}}):
                    self.assertEqual(exif_renamer.get_video_info("x.mp4"), (None, expected))

    def test_pre_1970_file_time_does_not_raise(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "x.jpg")
            open(path, "w").close()
            os.utime(path, (-100, -100))
            self.assertRegex(
                exif_renamer.get_file_fallback_time(path), r"^\d{4}-\d{2}-\d{2} \d{2}\.\d{2}\.\d{2}$"
            )
        # A time that no system accepts, as Windows does with -100.
        self.assertEqual(exif_renamer._local_datetime(1e20), datetime.datetime(1970, 1, 1))

    def test_main_exits_nonzero_when_scan_reports_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(exif_renamer, "scan_dir", return_value=1):
                with self.assertRaises(SystemExit) as exit_info:
                    self._main(tmp)
            self.assertEqual(exit_info.exception.code, 1)

    def test_unwritable_log_dir_logs_to_the_console_only(self):
        root = logging.getLogger()
        self.addCleanup(root.setLevel, root.level)
        self.addCleanup(setattr, root, "handlers", root.handlers[:])
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(out):
            with mock.patch.object(
                exif_renamer.logging, "FileHandler", side_effect=PermissionError("denied")
            ), mock.patch.object(exif_renamer, "LOG_DIR", tmp):
                with mock.patch.object(exif_renamer, "scan_dir", return_value=0):
                    with mock.patch.object(exif_renamer, "register_heif_opener"):
                        with mock.patch.object(
                            exif_renamer.sys, "argv", ["exif-renamer", "-p", tmp]
                        ):
                            exif_renamer.main()
        self.assertIn("Log file: console only", out.getvalue())

    def _main(self, tmp, argv=()):
        """Run main() with logging and the HEIF opener stubbed; return the basicConfig mock."""
        with mock.patch.object(exif_renamer, "register_heif_opener"):
            with mock.patch.object(exif_renamer.logging, "FileHandler"), \
                    mock.patch.object(exif_renamer, "LOG_DIR", tmp):
                with mock.patch.object(exif_renamer.logging, "basicConfig") as basic_config:
                    with mock.patch.object(
                        exif_renamer.sys, "argv", ["exif-renamer", "-p", tmp, *argv]
                    ):
                        exif_renamer.main()
        return basic_config

    def test_missing_path_is_an_error(self):
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(out):
            with self.assertRaises(SystemExit) as exit_info:
                self._main(os.path.join(tmp, "missing"))
        self.assertEqual(exit_info.exception.code, 1)
        self.assertIn("is not a valid directory", out.getvalue())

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
        # Without root handlers, logging.info() calls basicConfig() again.
        self.assertEqual(basic_config.call_args_list[0].kwargs["level"], logging.INFO)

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


class TestRealRun(unittest.TestCase):
    def test_script_renames_a_library(self):
        """Run the script as a user does, with nothing mocked."""
        pillow_heif.register_heif_opener()
        with tempfile.TemporaryDirectory() as tmp:
            app, cwd, home, library = (os.path.join(tmp, name) for name in ("app", "cwd", "home", "library"))
            for folder in (app, cwd, os.path.join(library, "empty"), os.path.join(library, "sub")):
                os.makedirs(folder)
            for module in (exif_renamer, organize):
                shutil.copy(module.__file__, app)
            make_photo(os.path.join(library, "a.JPG"), camera=("Canon", "Canon EOS R5"))
            make_photo(os.path.join(library, "sub", "b.heic"), "2024:06:01 11:00:00", fmt="HEIF")
            make_photo(os.path.join(library, "sub", "c.cr2"), "2024:06:01 12:00:00", fmt="TIFF")
            make_video(os.path.join(library, "sub", "d.mov"))

            result = subprocess.run(
                [sys.executable, os.path.join(app, "exif_renamer.py"), "-p", library], cwd=cwd,
                # 3 hours ahead of UTC on every machine; Windows finds the home folder in USERPROFILE
                env={**os.environ, "TZ": "ABC-3", "HOME": home, "USERPROFILE": home},
                capture_output=True, text=True, encoding="utf-8",
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

            moves = {
                "a.JPG": "2024-06-01 10.00.00 Canon_EOS_R5.JPG",
                os.path.join("sub", "b.heic"): "2024-06-01 11.00.00.heic",
                os.path.join("sub", "c.cr2"): "2024-06-01 12.00.00.cr2",
                os.path.join("sub", "d.mov"): "2024-06-01 15.00.00.mov",
            }
            files = {os.path.join(folder, name) for folder, _dirs, names in os.walk(library) for name in names}
            self.assertEqual(files, {
                os.path.join(library, os.path.dirname(old), "renamed", new) for old, new in moves.items()
            })

            self.assertEqual(os.listdir(cwd), [])
            self.assertEqual([name for name in os.listdir(app) if name.endswith(".log")], [])
            log_dir = os.path.join(home, ".exif_renamer")
            logs = os.listdir(log_dir)
            self.assertEqual(len(logs), 1)
            self.assertRegex(logs[0], r"^rename_\d{14}\.log$")
            with open(os.path.join(log_dir, logs[0]), encoding="utf-8") as f:
                log = f.read()
            for old, new in moves.items():
                self.assertIn(f"{os.path.join(library, old)} => {new}\n", log)


if __name__ == "__main__":
    unittest.main()

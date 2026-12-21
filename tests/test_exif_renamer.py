import datetime
import logging
import os
import tempfile
import unittest
from unittest import mock

import exif_renamer
from exif_renamer import _parse_creation_time, sanitize_filename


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
            real_exists = os.path.exists
            calls = []

            def counting_exists(path):
                calls.append(path)
                return real_exists(path)

            with mock.patch.object(exif_renamer.os.path, "exists", counting_exists):
                with mock.patch.object(
                    exif_renamer, "get_image_exif_datetime", return_value="2024-06-01 12.00.00"
                ):
                    exif_renamer.scan_dir(tmp, verbose=False)
            self.assertLess(len(calls), 60)


class TestFallbacks(unittest.TestCase):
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
            with mock.patch.object(
                exif_renamer, "scan_dir", side_effect=lambda root, verbose: seen.append(root)
            ):
                self._main(tmp)
            self.assertEqual(sorted(seen), sorted([tmp, os.path.join(tmp, "normal")]))

    def test_verbose_does_not_raise_the_log_level_to_debug(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(exif_renamer, "scan_dir"):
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


if __name__ == "__main__":
    unittest.main()

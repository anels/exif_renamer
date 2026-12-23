import contextlib
import datetime
import io
import logging
import os
import tempfile
import unittest
from unittest import mock

from PIL import Image

import exif_renamer
import organize
from organize import cluster, folder_name, organize_dir, plan_moves, walk_and_organize

LAS_VEGAS = (36.1719, -115.1398)
SEATTLE = (47.6062, -122.3321)


def fake_geolocator(lat, lon):
    return "Vegas" if lat < 45 else "Seattle"


def make_photo(path, dt="2024:06:01 10:00:00", coords=None):
    exif = Image.Exif()
    exif[0x8769] = {0x9003: dt}  # Exif IFD: DateTimeOriginal
    if coords:
        lat, lon = coords

        def dms(v):
            d = int(abs(v))
            m = int((abs(v) - d) * 60)
            sec = int(round(((abs(v) - d) * 60 - m) * 60))
            return (float(d), float(m), float(sec))
        exif[0x8825] = {  # GPS IFD
            1: "N" if lat >= 0 else "S",
            2: dms(lat),
            3: "E" if lon >= 0 else "W",
            4: dms(lon),
        }
    img = Image.new("RGB", (8, 8), color=(120, 120, 120))
    img.save(path, "jpeg", exif=exif.tobytes())


def run_main(*argv):
    with mock.patch.object(exif_renamer.logging, "basicConfig"):
        with mock.patch.object(exif_renamer.logging, "FileHandler"):
            with mock.patch.object(exif_renamer.sys, "argv", ["exif-renamer", *argv]):
                exif_renamer.main()


class TestCluster(unittest.TestCase):
    def test_gap_boundary_is_inclusive(self):
        t = datetime.datetime(2024, 6, 1, 10, 0)
        items = [("/a", t, None), ("/b", t + datetime.timedelta(hours=24), None)]
        self.assertEqual(len(cluster(items, gap_hours=24)), 1)
        items[1] = ("/b", t + datetime.timedelta(hours=24, minutes=1), None)
        self.assertEqual(len(cluster(items, gap_hours=24)), 2)

    def test_input_order_does_not_matter(self):
        late = ("/late", datetime.datetime(2024, 6, 5, 10, 0), None)
        early = ("/early", datetime.datetime(2024, 6, 1, 10, 0), None)
        segments = cluster([late, early], gap_hours=24)
        self.assertEqual(segments[0][0][0], "/early")


class TestFolderName(unittest.TestCase):
    def _seg(self, *times, coords=LAS_VEGAS):
        return [(f"/p{i}", t, coords) for i, t in enumerate(times)]

    def test_same_day_single_date(self):
        t = datetime.datetime(2024, 6, 1, 10, 0)
        name = folder_name(self._seg(t, t.replace(hour=11)), fake_geolocator)
        self.assertEqual(name, "2024-06-01 Vegas")

    def test_multi_day_uses_to_format(self):
        d1 = datetime.datetime(2024, 6, 3, 10, 0)
        d2 = datetime.datetime(2024, 6, 4, 8, 0)
        name = folder_name(self._seg(d1, d1.replace(hour=23), d2, coords=SEATTLE), fake_geolocator)
        self.assertEqual(name, "2024-06-03 to 06-04 Seattle")

    def test_no_gps_gives_date_only(self):
        t = datetime.datetime(2024, 6, 1, 10, 0)
        name = folder_name(self._seg(t, coords=None), fake_geolocator)
        self.assertEqual(name, "2024-06-01")

    def test_city_slash_sanitized(self):
        t = datetime.datetime(2024, 6, 1, 10, 0)
        name = folder_name(self._seg(t), lambda lat, lon: "a/b:c")
        self.assertEqual(name, "2024-06-01 a_b_c")

    def test_city_control_characters_sanitized(self):
        t = datetime.datetime(2024, 6, 1, 10, 0)
        name = folder_name(self._seg(t), lambda lat, lon: "a\tb")
        self.assertEqual(name, "2024-06-01 a_b")

    def test_city_names_from_dataset_are_valid_on_windows(self):
        t = datetime.datetime(2024, 6, 1, 10, 0)
        cases = (('T"boli', "T_boli"), ("Washington, D.C.", "Washington, D.C"), ("a<b>|?*\\", "a_b_____"))
        for city, expected in cases:
            with self.subTest(city=city):
                self.assertEqual(folder_name(self._seg(t), lambda lat, lon: city), f"2024-06-01 {expected}")

    def test_city_lookup_uses_a_real_photo_position(self):
        t = datetime.datetime(2024, 6, 1, 10, 0)
        cases = (
            ([LAS_VEGAS, SEATTLE], (LAS_VEGAS, SEATTLE)),  # equally far from the median: either is right
            ([LAS_VEGAS, LAS_VEGAS, SEATTLE], (LAS_VEGAS,)),
            ([LAS_VEGAS, None], (LAS_VEGAS,)),
        )
        for coords, allowed in cases:
            with self.subTest(coords=coords):
                geolocator = mock.Mock(return_value="City")
                folder_name([(f"/p{i}", t, c) for i, c in enumerate(coords)], geolocator)
                geolocator.assert_called_once()
                self.assertIn(geolocator.call_args[0], allowed)


class TestOrganizeDir(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        make_photo(os.path.join(self.tmp, "a1.jpg"), "2024:06:01 10:00:00", LAS_VEGAS)
        make_photo(os.path.join(self.tmp, "a2.jpg"), "2024:06:01 10:05:00", LAS_VEGAS)
        make_photo(os.path.join(self.tmp, "b1.jpg"), "2024:06:03 10:00:00", SEATTLE)
        (open(os.path.join(self.tmp, "v.mp4"), "w")).close()
        Image.new("RGB", (8, 8)).save(os.path.join(self.tmp, "noexif.jpg"))

    def tearDown(self):
        self._tmp.cleanup()

    def test_dry_run_moves_nothing(self):
        with self.assertLogs(level=logging.INFO) as logs:
            organize_dir(self.tmp, gap_hours=24, apply_moves=False, geolocator=fake_geolocator)
        joined = "\n".join(logs.output)
        self.assertIn("dry run", joined)
        self.assertIn("2024-06-01 Vegas", joined)
        self.assertIn("2024-06-03 Seattle", joined)
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "a1.jpg")))
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "b1.jpg")))

    def test_apply_moves_and_second_run_is_noop(self):
        with self.assertLogs(level=logging.INFO):
            organize_dir(self.tmp, gap_hours=24, apply_moves=True, geolocator=fake_geolocator)
        vegas = os.path.join(self.tmp, "2024-06-01 Vegas")
        seattle = os.path.join(self.tmp, "2024-06-03 Seattle")
        self.assertTrue(os.path.isdir(vegas) and os.path.isfile(os.path.join(vegas, "a1.jpg")))
        self.assertTrue(os.path.isdir(seattle) and os.path.isfile(os.path.join(seattle, "b1.jpg")))
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "v.mp4")))
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "noexif.jpg")))
        # 第二次跑：文件已在子目录里，直接目录下没有照片，不再动
        with self.assertLogs(level=logging.INFO) as logs:
            organize_dir(self.tmp, gap_hours=24, apply_moves=True, geolocator=fake_geolocator)
        # 直接目录下只剩 noexif.jpg 与 v.mp4（都没有拍摄时间，被跳过），照片不再被移动
        self.assertIn("Moved: 0", "\n".join(logs.output))

    def test_no_exif_photo_is_skipped_and_stays(self):
        moves, skipped = plan_moves(self.tmp, 24.0, fake_geolocator)
        srcs = [os.path.basename(s) for s, _d in moves]
        self.assertNotIn("noexif.jpg", srcs)
        self.assertNotIn("v.mp4", srcs)
        self.assertEqual(skipped, 2)


class TestVideos(unittest.TestCase):
    def test_video_joins_its_time_segment(self):
        with tempfile.TemporaryDirectory() as tmp:
            make_photo(os.path.join(tmp, "a.jpg"), "2024:06:01 10:00:00", LAS_VEGAS)
            open(os.path.join(tmp, "v.mp4"), "w").close()
            # Naive + astimezone() keeps the wall time 10:05 on any machine timezone.
            video_time = datetime.datetime(2024, 6, 1, 10, 5).astimezone()
            geolocator = mock.Mock(return_value="Vegas")
            with mock.patch.object(exif_renamer, "get_video_creation_time", return_value=video_time):
                with self.assertLogs(level=logging.INFO):
                    organize_dir(tmp, 24, True, geolocator)
            trip = os.path.join(tmp, "2024-06-01 Vegas")
            self.assertEqual(sorted(os.listdir(trip)), ["a.jpg", "v.mp4"])
            # The video has no coords, so the city comes from the photo.
            lat, lon = geolocator.call_args[0]
            self.assertAlmostEqual(lat, LAS_VEGAS[0], places=2)
            self.assertAlmostEqual(lon, LAS_VEGAS[1], places=2)

    def test_video_without_time_is_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            open(os.path.join(tmp, "v.mp4"), "w").close()
            with mock.patch.object(exif_renamer, "get_video_creation_time", return_value=None):
                with self.assertLogs(level="WARNING") as logs:
                    moves, skipped = plan_moves(tmp, 24.0, fake_geolocator)
            self.assertIn("v.mp4", "\n".join(logs.output))
            self.assertEqual((moves, skipped), ([], 1))

    def test_unknown_extension_is_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            open(os.path.join(tmp, "notes.txt"), "w").close()
            moves, skipped = plan_moves(tmp, 24.0, fake_geolocator)
            self.assertEqual((moves, skipped), ([], 1))


class TestWalkAndOrganize(unittest.TestCase):
    def test_only_renamed_folders_are_touched(self):
        with tempfile.TemporaryDirectory() as root:
            renamed = os.path.join(root, "renamed")
            os.makedirs(renamed)
            make_photo(os.path.join(renamed, "a1.jpg"), "2024:06:01 10:00:00", LAS_VEGAS)
            make_photo(os.path.join(root, "outside.jpg"), "2024:06:01 10:00:00", LAS_VEGAS)
            with self.assertLogs(level=logging.INFO):
                walk_and_organize(root, 24.0, True, geolocator=fake_geolocator)
            self.assertTrue(os.path.exists(os.path.join(root, "outside.jpg")))
            self.assertTrue(os.path.isdir(os.path.join(renamed, "2024-06-01 Vegas")))

    def test_path_may_be_the_renamed_folder_itself(self):
        with tempfile.TemporaryDirectory() as root:
            renamed = os.path.join(root, "renamed")
            os.makedirs(renamed)
            make_photo(os.path.join(renamed, "a1.jpg"), coords=LAS_VEGAS)
            for path in (renamed, renamed + "/", os.path.join(renamed, ".")):
                with self.subTest(path=path), self.assertLogs(level=logging.INFO) as logs:
                    walk_and_organize(path, 24.0, False, geolocator=fake_geolocator)
                    self.assertIn("planned 1 moves", "\n".join(logs.output))

    def test_no_renamed_folders_message(self):
        with tempfile.TemporaryDirectory() as root:
            with self.assertLogs(level=logging.INFO) as logs:
                errors = walk_and_organize(root, 24.0, False, geolocator=fake_geolocator)
            self.assertEqual(errors, 0)
            self.assertIn("No renamed/ folders", "\n".join(logs.output))

    def test_uppercase_renamed_folder_is_organized(self):
        if os.path.normcase("A") == "A":
            self.skipTest("case-sensitive filesystem")
        with tempfile.TemporaryDirectory() as root:
            upper = os.path.join(root, "Renamed")
            os.makedirs(upper)
            make_photo(os.path.join(upper, "a1.jpg"), coords=LAS_VEGAS)
            with self.assertLogs(level=logging.INFO):
                walk_and_organize(root, 24.0, True, geolocator=fake_geolocator)
            self.assertTrue(os.path.isdir(os.path.join(upper, "2024-06-01 Vegas")))


class TestReadPhotoInfo(unittest.TestCase):
    def test_reads_time_and_gps(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "x.jpg")
            make_photo(p, "2024:06:01 10:00:00", LAS_VEGAS)
            dt, coords = organize.read_photo_info(p)
            self.assertEqual(dt, datetime.datetime(2024, 6, 1, 10, 0))
            self.assertAlmostEqual(coords[0], LAS_VEGAS[0], places=3)
            self.assertAlmostEqual(coords[1], LAS_VEGAS[1], places=3)

    def test_reads_southern_and_eastern_hemispheres(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "x.jpg")
            make_photo(p, coords=(-33.8688, 151.2093))
            _dt, coords = organize.read_photo_info(p)
            self.assertAlmostEqual(coords[0], -33.8688, places=3)
            self.assertAlmostEqual(coords[1], 151.2093, places=3)

    def test_bad_file_returns_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "y.jpg")
            open(p, "w").close()
            self.assertEqual(organize.read_photo_info(p), (None, None))

    def test_zero_gps_is_not_a_position(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "x.jpg")
            make_photo(p, coords=(0.0, 0.0))
            self.assertIsNone(organize.read_photo_info(p)[1])

    def test_subsecond_time_is_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "x.jpg")
            make_photo(p, "2024:06:01 10:00:00.55")
            self.assertEqual(organize.read_photo_info(p)[0], datetime.datetime(2024, 6, 1, 10, 0))

    def test_bad_datetime_original_falls_back_to_datetime(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "x.jpg")
            exif = Image.Exif()
            exif[0x8769] = {0x9003: "0000:00:00 00:00:00"}
            exif[0x0132] = "2024:06:01 10:00:00"
            Image.new("RGB", (8, 8)).save(p, "jpeg", exif=exif.tobytes())
            self.assertEqual(organize.read_photo_info(p)[0], datetime.datetime(2024, 6, 1, 10, 0))


class TestFailures(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = self._tmp.name
        self.dirs = []
        for parent in ("A", "B"):
            renamed = os.path.join(self.root, parent, "renamed")
            os.makedirs(renamed)
            make_photo(os.path.join(renamed, "x.jpg"), coords=LAS_VEGAS)
            self.dirs.append(renamed)

    def test_existing_photo_in_trip_folder_is_not_overwritten(self):
        trip = os.path.join(self.dirs[0], "2024-06-01 Vegas")
        os.makedirs(trip)
        with open(os.path.join(trip, "x.jpg"), "w") as f:
            f.write("old")
        organize_dir(self.dirs[0], 24, True, fake_geolocator)
        self.assertEqual(sorted(os.listdir(trip)), ["x-1.jpg", "x.jpg"])
        with open(os.path.join(trip, "x.jpg")) as f:
            self.assertEqual(f.read(), "old")

    def test_uncreatable_folder_is_counted_and_others_continue(self):
        # A plain file already has the trip folder's name, so makedirs fails.
        open(os.path.join(self.dirs[0], "2024-06-01 Vegas"), "w").close()
        with self.assertLogs(level=logging.INFO) as logs:
            errors = walk_and_organize(self.root, 24, True, fake_geolocator)
        self.assertEqual(errors, 1)
        self.assertIn("Errors: 1", "\n".join(logs.output))
        self.assertTrue(os.path.exists(os.path.join(self.dirs[0], "x.jpg")))
        self.assertTrue(os.path.exists(os.path.join(self.dirs[1], "2024-06-01 Vegas", "x.jpg")))

    def test_failed_move_is_counted(self):
        with mock.patch.object(organize.os, "replace", side_effect=PermissionError("locked")):
            with mock.patch.object(organize.shutil, "move", side_effect=PermissionError("locked")):
                self.assertEqual(organize_dir(self.dirs[0], 24, True, fake_geolocator), 1)
        self.assertEqual(os.listdir(os.path.join(self.dirs[0], "2024-06-01 Vegas")), [])

    def test_unreadable_folder_does_not_abort_walk(self):
        real_listdir = os.listdir

        def fake_listdir(path):
            if os.path.basename(os.path.dirname(path)) == "A":
                raise PermissionError("denied")
            return real_listdir(path)

        with mock.patch.object(organize.os, "listdir", side_effect=fake_listdir):
            self.assertEqual(walk_and_organize(self.root, 24, True, fake_geolocator), 1)
        self.assertTrue(os.path.exists(os.path.join(self.dirs[1], "2024-06-01 Vegas", "x.jpg")))

    def test_geolocator_failure_falls_back_to_date(self):
        def broken(lat, lon):
            raise RuntimeError("boom")

        organize_dir(self.dirs[0], 24, True, broken)
        self.assertTrue(os.path.exists(os.path.join(self.dirs[0], "2024-06-01", "x.jpg")))


class TestCli(unittest.TestCase):
    def test_organize_errors_exit_nonzero(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(organize, "walk_and_organize", return_value=2) as walk:
                with self.assertRaises(SystemExit) as exit_info:
                    run_main("-p", tmp, "--organize", "--apply", "--gap-hours", "6")
            walk.assert_called_once_with(tmp, 6.0, True)
            self.assertEqual(exit_info.exception.code, 1)

    def test_organize_success_does_not_rename(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(organize, "walk_and_organize", return_value=0) as walk:
                with mock.patch.object(exif_renamer, "scan_dir") as scan:
                    run_main("-p", tmp, "--organize")
            walk.assert_called_once_with(tmp, 24.0, False)
            scan.assert_not_called()

    def test_apply_without_organize_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(exif_renamer, "scan_dir") as scan:
                with contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as exit_info:
                        run_main("-p", tmp, "--apply")
            self.assertEqual(exit_info.exception.code, 2)
            scan.assert_not_called()

    def test_gap_hours_without_organize_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(exif_renamer, "scan_dir") as scan:
                with contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as exit_info:
                        run_main("-p", tmp, "--gap-hours", "6")
            self.assertEqual(exit_info.exception.code, 2)
            scan.assert_not_called()

    def test_invalid_gap_hours_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            for value in ("nan", "inf", "1e12", "-1", "abc"):
                with self.subTest(value=value), contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as exit_info:
                        run_main("-p", tmp, "--organize", f"--gap-hours={value}")
                    self.assertEqual(exit_info.exception.code, 2)


class TestDefaultGeolocator(unittest.TestCase):
    def test_uses_single_process_lookup(self):
        fake = mock.Mock()
        fake.search.return_value = [{"name": "Las Vegas"}]
        with mock.patch.dict("sys.modules", {"reverse_geocoder": fake}):
            self.assertEqual(organize.default_geolocator(*LAS_VEGAS), "Las Vegas")
        # The library default (mode=2) starts a process pool on every lookup.
        fake.search.assert_called_once_with(LAS_VEGAS, mode=1, verbose=False)


if __name__ == "__main__":
    unittest.main()

import contextlib
import datetime
import errno
import io
import itertools
import logging
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

import pillow_heif
from PIL import Image, TiffImagePlugin

import exif_renamer
import organize
from organize import Homes, cluster, folder_name, organize_dir, plan_moves, trip_name, walk_and_organize

LAS_VEGAS = (36.1719, -115.1398)
SEATTLE = (47.6062, -122.3321)
PARIS = (48.8584, 2.2945)
VERSAILLES = (48.8049, 2.1204)  # about 14 km from PARIS
RAMBOUILLET = (48.6437, 1.8290)  # about 41 km from PARIS and 33 km from CHARTRES
CHARTRES = (48.4439, 1.4890)  # about 75 km from PARIS
TOKYO = (35.6586, 139.7454)
KYOTO = (34.9671, 135.7727)
OSAKA = (34.6937, 135.5023)
PLACES = {
    PARIS: ("Paris", "Ile-de-France", "FR"),
    VERSAILLES: ("Versailles", "Ile-de-France", "FR"),
    CHARTRES: ("Chartres", "Centre", "FR"),
    TOKYO: ("Tokyo", "Tokyo", "JP"),
    KYOTO: ("Kyoto", "Kyoto", "JP"),
    OSAKA: ("Osaka", "Osaka", "JP"),
}


def fake_geolocator(lat, lon):
    return ("Vegas", "Nevada", "US") if lat < 45 else ("Seattle", "Washington", "US")


@contextlib.contextmanager
def unreadable(name):
    """Deny access to one file or folder, as the system would."""
    def deny(real):
        def call(path, *args, **kwargs):
            if str(path).endswith(os.sep + name):
                raise PermissionError(13, "denied", path)
            return real(path, *args, **kwargs)
        return call

    class File(organize.TrackedFile):
        def __init__(self, path):
            deny(super().__init__)(path)

    with mock.patch.object(os, "listdir", deny(os.listdir)), mock.patch.object(os, "scandir", deny(os.scandir)), \
            mock.patch.object(organize, "open", deny(open), create=True), \
            mock.patch.object(organize, "TrackedFile", File):
        yield


def nearest_place(lat, lon):
    return PLACES[min(PLACES, key=lambda p: abs(p[0] - lat) + abs(p[1] - lon))]


def monthly(coords, months, year=2023, day=15):
    """One located photo in each of so many consecutive months."""
    return [(datetime.datetime(year + m // 12, m % 12 + 1, day, 12), coords) for m in range(months)]


def make_photo(path, dt="2024:06:01 10:00:00", coords=None, camera=None, changed=None, fmt="jpeg"):
    exif = Image.Exif()
    exif[0x8769] = {0x9003: dt}  # Exif IFD: DateTimeOriginal
    if camera:
        exif[0x010F], exif[0x0110] = camera  # Make, Model
    if changed:
        exif[0x0132] = changed  # DateTime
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
    img.save(path, fmt, exif=exif.tobytes())


def make_video(path):
    """A real video taken in PARIS at 2024-06-01 12:00:00 UTC."""
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=16x16:d=0.1",
         "-metadata", "creation_time=2024-06-01T12:00:00Z", "-metadata", "location=+48.8584+002.2945/", path],
        check=True, stdin=subprocess.DEVNULL,
    )


def run_main(*argv):
    with mock.patch.object(exif_renamer.logging, "basicConfig"):
        with mock.patch.object(exif_renamer.logging, "FileHandler"), \
                mock.patch.object(exif_renamer, "LOG_DIR", tempfile.gettempdir()):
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
        name = folder_name(self._seg(t), lambda lat, lon: ("a/b:c", "", ""))
        self.assertEqual(name, "2024-06-01 a_b_c")

    def test_city_control_characters_sanitized(self):
        t = datetime.datetime(2024, 6, 1, 10, 0)
        name = folder_name(self._seg(t), lambda lat, lon: ("a\tb", "", ""))
        self.assertEqual(name, "2024-06-01 a_b")

    def test_city_names_from_dataset_are_valid_on_windows(self):
        t = datetime.datetime(2024, 6, 1, 10, 0)
        cases = (('T"boli', "T_boli"), ("Washington, D.C.", "Washington, D.C"), ("a<b>|?*\\", "a_b_____"))
        for city, expected in cases:
            with self.subTest(city=city):
                name = folder_name(self._seg(t), lambda lat, lon: (city, "", ""))
                self.assertEqual(name, f"2024-06-01 {expected}")

    def test_city_lookup_uses_a_real_photo_position(self):
        t = datetime.datetime(2024, 6, 1, 10, 0)
        cases = (
            ([LAS_VEGAS, SEATTLE], (LAS_VEGAS, SEATTLE)),  # equally far from the median: either is right
            ([LAS_VEGAS, LAS_VEGAS, SEATTLE], (LAS_VEGAS,)),
            ([LAS_VEGAS, None], (LAS_VEGAS,)),
        )
        for coords, allowed in cases:
            with self.subTest(coords=coords):
                geolocator = mock.Mock(return_value=("City", "", ""))
                folder_name([(f"/p{i}", t, c) for i, c in enumerate(coords)], geolocator)
                geolocator.assert_called_once()
                self.assertIn(geolocator.call_args[0], allowed)

    def test_city_lookup_uses_the_photo_nearest_to_the_median(self):
        t = datetime.datetime(2024, 6, 1, 10, 0)
        geolocator = mock.Mock(return_value=("City", "", ""))
        # (40, 130) is the nearest to the mean.
        coords = ((10.0, 100.0), (11.0, 101.0), (12.0, 102.0), (40.0, 130.0), (80.0, 170.0))
        folder_name([("/p", t, c) for c in coords], geolocator)
        geolocator.assert_called_once_with(12.0, 102.0)


class TestHomes(unittest.TestCase):
    def test_twelve_different_months_make_a_home(self):
        self.assertFalse(Homes(monthly(PARIS, 11) * 3))
        homes = Homes(monthly(PARIS, 12))
        self.assertTrue(homes.contains(datetime.datetime(2023, 6, 1), VERSAILLES))
        self.assertFalse(homes.contains(datetime.datetime(2023, 6, 1), CHARTRES))

    def test_input_order_does_not_matter(self):
        points = monthly(PARIS, 14) + monthly(VERSAILLES, 14) + monthly(TOKYO, 12)
        self.assertEqual(Homes(points).dates, Homes(points[::-1]).dates)

    def test_outskirts_do_not_borrow_months_from_home(self):
        # Rambouillet belongs to the home but is also within 50 km of Chartres.
        points = monthly(PARIS, 24) + monthly(RAMBOUILLET, 20, day=3) + monthly(CHARTRES, 3)
        self.assertEqual(len(Homes(points).dates), 1)

    def test_former_home_is_home_then_but_a_trip_later(self):
        homes = Homes(monthly(TOKYO, 24, 2015) + monthly(PARIS, 24, 2020) + [(datetime.datetime(2021, 7, 2), TOKYO)])
        self.assertEqual(len(homes.dates), 2)
        self.assertTrue(homes.contains(datetime.datetime(2016, 7, 2), TOKYO))
        self.assertFalse(homes.contains(datetime.datetime(2021, 7, 2), TOKYO))
        self.assertTrue(homes.contains(datetime.datetime(2021, 7, 2), PARIS))

    def test_nearby_second_home_does_not_make_the_first_a_trip(self):
        # Reims is about 130 km from Paris: an ordinary week there and back, not a visit.
        reims = (49.2583, 4.0317)
        homes = Homes(monthly(PARIS, 24) + monthly(reims, 12))
        self.assertTrue(homes.contains(datetime.datetime(2024, 1, 5), reims))

    def test_former_home_distance_is_measured_between_the_homes(self):
        # Photo 44 km from the former home; only the distance between the homes decides.
        for busier, photo, at_home in (((49.6, 2.0), (47.6, 2.0), True), ((50.1, 2.0), (48.4, 2.0), False)):
            with self.subTest(busier=busier):
                homes = Homes(monthly((48.0, 2.0), 12, 2021) + monthly(busier, 24, 2021))
                self.assertEqual(len(homes.dates), 2)
                self.assertEqual(homes.contains(datetime.datetime(2022, 1, 15), photo), at_home)

    def test_equally_busy_homes_are_both_home(self):
        homes = Homes(monthly(PARIS, 24) + monthly(TOKYO, 24))
        day = datetime.datetime(2024, 1, 5)
        self.assertTrue(homes.contains(day, PARIS) and homes.contains(day, TOKYO))

    def test_current_home_is_the_one_lived_in_then(self):
        homes = Homes(monthly(TOKYO, 24, 2015) + monthly(PARIS, 36, 2017))
        for year, expected in ((2015, TOKYO), (2010, TOKYO), (2018, PARIS), (2030, PARIS)):
            with self.subTest(year=year):
                self.assertEqual(homes.current(datetime.date(year, 6, 1)), expected)

    def test_center_is_a_real_photo_position(self):
        # The rounded grid corner can lie in another region than every photo.
        self.assertEqual(list(Homes(monthly(VERSAILLES, 12)).dates), [VERSAILLES])

    def test_extreme_years_do_not_raise(self):
        homes = Homes(monthly(PARIS, 12))
        for year in (1, 9999):
            with self.subTest(year=year):
                self.assertTrue(homes.contains(datetime.datetime(year, 1 if year == 1 else 12, 31), PARIS))


class TestPlanByHome(unittest.TestCase):
    homes = Homes(monthly(PARIS, 24))

    def _plan(self, *items, gap_hours=None):
        """items: (name, datetime, coords) -> {folder: [names]}"""
        loaded = ([(os.path.join("d", n), dt, c) for n, dt, c in items], 0)
        plan = {}
        for src, dest in plan_moves("d", gap_hours, nearest_place, self.homes, loaded)[0]:
            plan.setdefault(os.path.basename(dest), []).append(os.path.basename(src))
        return plan

    def test_home_photos_go_to_month_folders(self):
        plan = self._plan(
            ("a", datetime.datetime(2024, 5, 31, 23), PARIS), ("b", datetime.datetime(2024, 6, 1, 1), VERSAILLES),
        )
        self.assertEqual(plan, {"2024-05": ["a"], "2024-06": ["b"]})

    def test_trip_ends_after_72_hours_without_photos(self):
        t = datetime.datetime(2024, 6, 1, 10)
        joined = self._plan(("a", t, TOKYO), ("b", t + datetime.timedelta(hours=72), TOKYO))
        self.assertEqual(joined, {"2024-06-01 to 06-04 Tokyo": ["a", "b"]})
        split = self._plan(("a", t, TOKYO), ("b", t + datetime.timedelta(hours=72, minutes=1), TOKYO))
        self.assertEqual(split, {"2024-06-01 Tokyo": ["a"], "2024-06-04 Tokyo": ["b"]})

    def test_trip_ends_at_home(self):
        t = datetime.datetime(2024, 6, 1, 10)
        day = datetime.timedelta(days=1)
        plan = self._plan(("a", t, CHARTRES), ("b", t + day, PARIS), ("c", t + 2 * day, CHARTRES))
        self.assertEqual(plan, {"2024-06": ["b"], "2024-06-01 Chartres": ["a"], "2024-06-03 Chartres": ["c"]})

    def test_files_without_location_follow_the_nearest_located_file(self):
        day = datetime.timedelta(days=1)
        t = datetime.datetime(2024, 6, 10, 10)
        plan = self._plan(
            ("home", t, PARIS), ("camera-home", t + day, None),
            ("camera-trip", t + 4 * day, None), ("trip", t + 5 * day, TOKYO),
            ("camera-unknown", t + 9 * day, None), ("camera-unknown-2", t + 9.5 * day, None),
        )
        self.assertEqual(plan, {
            "2024-06": ["home", "camera-home"],
            "2024-06-14 to 06-15 Tokyo": ["camera-trip", "trip"],
            "2024-06-19": ["camera-unknown", "camera-unknown-2"],
        })

    def test_equally_near_files_follow_the_earlier_one(self):
        t = datetime.datetime(2024, 6, 10, 10)
        day = datetime.timedelta(days=1)
        plan = self._plan(("home", t, PARIS), ("camera", t + day, None), ("trip", t + 2 * day, TOKYO))
        self.assertEqual(plan["2024-06"], ["home", "camera"])

    def test_same_second_in_two_places_does_not_depend_on_the_folder(self):
        t = datetime.datetime(2024, 6, 1, 10)
        east, west = (35.0, 139.0), (34.0, 135.0)  # exactly as far from their median
        names = set()
        for first, second in (("x", "y"), ("y", "x")):
            loaded = ([(os.path.join("d", first, "a"), t, east), (os.path.join("d", second, "b"), t, west)], 0)
            loaded[0].sort()
            names.add(plan_moves("d", None, nearest_place, self.homes, loaded)[0][0][1])
        self.assertEqual(len(names), 1)

    def test_gap_hours_overrides_the_trip_gap(self):
        t = datetime.datetime(2024, 6, 1, 10)
        items = (("a", t, TOKYO), ("b", t + datetime.timedelta(hours=30), TOKYO))
        self.assertEqual(len(self._plan(*items)), 1)
        self.assertEqual(len(self._plan(*items, gap_hours=24)), 2)

    def test_files_without_any_location_split_after_24_hours_or_gap_hours(self):
        t = datetime.datetime(2024, 6, 1, 10)
        items = (("a", t, None), ("b", t + datetime.timedelta(hours=24, minutes=1), None))
        self.assertEqual(self._plan(*items), {"2024-06-01": ["a"], "2024-06-02": ["b"]})
        self.assertEqual(self._plan(*items, gap_hours=48), {"2024-06-01 to 06-02": ["a", "b"]})


class TestTripName(unittest.TestCase):
    homes = Homes(monthly(PARIS, 24))

    def _name(self, *stops, geolocator=nearest_place):
        """stops: (day offset, coords, files)"""
        start = datetime.datetime(2024, 6, 1, 10)
        trip = [
            (f"/{day}-{i}", start + datetime.timedelta(days=day, minutes=i), coords)
            for day, coords, files in stops for i in range(files)
        ]
        return trip_name(trip, geolocator, self.homes)

    def test_names(self):
        cases = (
            ("one place", [(0, TOKYO, 1), (2, TOKYO, 1)], "2024-06-01 to 06-03 Tokyo"),
            ("two regions, more files first", [(0, TOKYO, 1), (2, KYOTO, 2)], "2024-06-01 to 06-03 Kyoto, Tokyo"),
            ("three regions", [(0, TOKYO, 2), (2, KYOTO, 3), (4, OSAKA, 1)], "2024-06-01 to 06-05 Kyoto, Tokyo"),
            ("no location", [(0, None, 1)], "2024-06-01"),
        )
        for label, stops, expected in cases:
            with self.subTest(label):
                self.assertEqual(self._name(*stops), expected)

    def test_photos_every_day_count_as_one_place(self):
        # As before homes existed: one name per run of photos without a 24-hour gap.
        name = self._name((0, TOKYO, 3), (1, TOKYO, 1), (2, KYOTO, 1))
        self.assertEqual(name, "2024-06-01 to 06-03 Tokyo")

    def test_several_places_in_one_region(self):
        def places(region):
            return lambda lat, lon: ("Here", region, "FR") if lat > 47 else ("There", region, "FR")

        # The home is looked up with the same function, so it is in the region as well.
        self.assertEqual(
            self._name((0, CHARTRES, 1), (2, KYOTO, 3), geolocator=places("Centre")), "2024-06-01 to 06-03 There"
        )
        self.assertEqual(
            self._name((0, TOKYO, 1), (2, KYOTO, 3), geolocator=lambda lat, lon: (str(lat), "Japan", "JP")
                       if lon > 100 else ("Paris", "Ile-de-France", "FR")),
            "2024-06-01 to 06-03 Japan",
        )

    def test_trip_through_the_home_region_and_another_names_both(self):
        def geolocator(lat, lon):
            return ("Provins", "Ile-de-France", "FR") if (lat, lon) == CHARTRES else nearest_place(lat, lon)

        name = self._name((0, CHARTRES, 1), (2, KYOTO, 3), geolocator=geolocator)
        self.assertEqual(name, "2024-06-01 to 06-03 Kyoto, Ile-de-France")

    def test_place_without_region_uses_its_name(self):
        def no_region(lat, lon):
            name, _region, country = nearest_place(lat, lon)
            return name, "", country
        name = self._name((0, TOKYO, 2), (2, KYOTO, 1), geolocator=no_region)
        self.assertEqual(name, "2024-06-01 to 06-03 Tokyo, Kyoto")

    def test_failed_lookup_gives_date_only(self):
        with self.assertLogs(level="WARNING"):
            name = self._name((0, TOKYO, 1), geolocator=mock.Mock(side_effect=RuntimeError("x")))
        self.assertEqual(name, "2024-06-01")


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
            geolocator = mock.Mock(return_value=("Vegas", "Nevada", "US"))
            with mock.patch.object(exif_renamer, "get_video_info", return_value=(video_time, None)):
                with self.assertLogs(level=logging.INFO):
                    organize_dir(tmp, 24, True, geolocator)
            trip = os.path.join(tmp, "2024-06-01 Vegas")
            self.assertEqual(sorted(os.listdir(trip)), ["a.jpg", "v.mp4"])
            # The video has no coords, so the city comes from the photo.
            lat, lon = geolocator.call_args[0]
            self.assertAlmostEqual(lat, LAS_VEGAS[0], places=2)
            self.assertAlmostEqual(lon, LAS_VEGAS[1], places=2)

    def test_video_location_names_the_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            open(os.path.join(tmp, "v.mov"), "w").close()
            tags = {"creation_time": "2024-06-01T12:00:00Z",
                    "com.apple.quicktime.location.ISO6709": "+36.1719-115.1398+610.000/"}
            with mock.patch.object(exif_renamer, "_probe", return_value={"format": {"tags": tags}}) as probe:
                items, _skipped = organize.read_items(tmp)
            probe.assert_called_once()
            self.assertEqual(items[0][2], LAS_VEGAS)

    def test_real_video(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "v.mov")
            make_video(path)
            taken = datetime.datetime(2024, 6, 1, 12, tzinfo=datetime.timezone.utc).astimezone().replace(tzinfo=None)
            self.assertEqual(organize.read_video_info(path), (taken, PARIS))

    def test_video_without_time_is_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            open(os.path.join(tmp, "v.mp4"), "w").close()
            with mock.patch.object(exif_renamer, "get_video_info", return_value=(None, None)):
                with self.assertLogs(level="WARNING") as logs:
                    moves, skipped = plan_moves(tmp, 24.0, fake_geolocator)
            self.assertIn("v.mp4", "\n".join(logs.output))
            self.assertEqual((moves, skipped), ([], 1))

    def _probe(self, *results, readable=5):
        """read_video_info() of a 10-byte video while ffprobe gives these results in turn."""
        class File(io.BytesIO):
            def read(self, size=-1):
                if self.tell() >= readable:
                    raise OSError(22, "unexpected network error")
                return super().read(min(size, 5) if size > 0 else size)

        with mock.patch.object(exif_renamer, "_probe", side_effect=results), \
                mock.patch.object(organize, "open", return_value=File(bytes(10)), create=True):
            return organize.read_video_info("v.mp4")

    def test_video_that_fails_to_probe_is_read_to_the_end(self):
        failed = subprocess.CalledProcessError(1, "ffprobe", b"", b"moov atom not found")
        found = {"format": {"tags": {"creation_time": "2024-06-01T12:00:00Z"}}}
        with self.assertRaisesRegex(OSError, "network error"):
            self._probe(failed, failed)
        with self.assertLogs(level="WARNING"):
            self.assertEqual(self._probe(failed, failed, readable=99), (None, None))
        self.assertIsNotNone(self._probe(failed, found, readable=99)[0])
        with self.assertRaisesRegex(OSError, "cannot run ffprobe: no answer.*v.mp4"):
            self._probe(failed, TimeoutError(errno.ETIMEDOUT, "no answer"), readable=99)

    def test_missing_ffprobe_is_an_error(self):
        with self.assertRaisesRegex(OSError, "ffprobe"):
            self._probe(FileNotFoundError(2, "The system cannot find the file specified"))

    def test_ffprobe_that_does_not_answer_is_an_error(self):
        stuck = subprocess.TimeoutExpired("ffprobe", 120)
        with mock.patch("subprocess.run", side_effect=stuck) as run:
            with self.assertRaisesRegex(OSError, "cannot run ffprobe: no answer in .*v.mp4"):
                organize.read_video_info("v.mp4")
        run.assert_called_once()  # a second try would only wait again
        self.assertGreater(run.call_args.kwargs["timeout"], 0)

    def test_timeout_does_not_wait_for_the_program_behind_a_launcher(self):
        # Some scoop shims leave the real ffprobe running, with the output of the shim, when they are killed.
        launcher = "import subprocess, sys; subprocess.run([sys.executable, '-c', 'import time; time.sleep(12)'])"
        real_run = subprocess.run

        def run(_command, **kwargs):
            return real_run([sys.executable, "-c", launcher], **kwargs)

        start = time.monotonic()
        with mock.patch("subprocess.run", run), mock.patch.object(exif_renamer, "PROBE_TIMEOUT", 2):
            with self.assertRaisesRegex(OSError, "no answer in 2 seconds"):
                organize.read_video_info("v.mp4")
        self.assertLess(time.monotonic() - start, 9)

    def test_ffprobe_output_that_could_not_be_written_is_an_error(self):
        # On a full disk ffprobe writes nothing and still exits with 0.
        with mock.patch("subprocess.run"), self.assertRaisesRegex(OSError, "incomplete.*v.mp4"):
            organize.read_video_info("v.mp4")

    def test_ffprobe_that_always_fails_is_an_error(self):
        # A scoop shim whose program is gone starts, but fails even for "-version".
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "v.mp4")
            open(path, "w").close()
            with mock.patch("subprocess.run", side_effect=subprocess.CalledProcessError(1, "ffprobe")):
                with self.assertRaisesRegex(OSError, "cannot run ffprobe"):
                    organize.read_video_info(path)

    def test_unknown_extension_is_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            open(os.path.join(tmp, "notes.txt"), "w").close()
            moves, skipped = plan_moves(tmp, 24.0, fake_geolocator)
            self.assertEqual((moves, skipped), ([], 1))

    def test_uppercase_extension_is_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            make_photo(os.path.join(tmp, "A.JPG"))
            items, skipped = organize.read_items(tmp)
            self.assertEqual((len(items), skipped), (1, 0))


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


class TestOrganizeWithHome(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.renamed = os.path.join(self._tmp.name, "renamed")
        os.makedirs(self.renamed)

    def _photo(self, folder, name, dt, coords):
        os.makedirs(os.path.join(self.renamed, folder), exist_ok=True)
        make_photo(os.path.join(self.renamed, folder, name), dt.strftime("%Y:%m:%d %H:%M:%S"), coords)

    def _organize(self):
        with self.assertLogs(level=logging.INFO) as logs:
            self.assertEqual(walk_and_organize(self._tmp.name, None, True, nearest_place), 0)
        return "\n".join(logs.output)

    def test_small_import_learns_home_from_month_folders(self):
        for dt, coords in monthly(PARIS, 12):
            self._photo(dt.strftime("%Y-%m"), "old.jpg", dt, coords)
        self._photo("", "home.jpg", datetime.datetime(2024, 1, 5, 9), VERSAILLES)
        self._photo("", "trip.jpg", datetime.datetime(2024, 1, 9, 9), TOKYO)
        self.assertIn("Home area: around Paris, photos in 13 different months.", self._organize())
        self.assertTrue(os.path.isfile(os.path.join(self.renamed, "2024-01", "home.jpg")))
        self.assertTrue(os.path.isfile(os.path.join(self.renamed, "2024-01-09 Tokyo", "trip.jpg")))

    def test_unreadable_month_folder_or_sample_stops_all_moves(self):
        for dt, coords in monthly(PARIS, 12):
            self._photo(dt.strftime("%Y-%m"), "old.jpg", dt, coords)
        self._photo("", "home.jpg", datetime.datetime(2024, 1, 5, 9), PARIS)
        for name in ("2023-04", os.path.join("2023-04", "old.jpg")):
            with self.subTest(name), unreadable(name), self.assertLogs(level="ERROR") as logs:
                self.assertEqual(walk_and_organize(self._tmp.name, None, True, nearest_place), 1)
                self.assertIn("Nothing was moved", logs.output[-1])
                self.assertTrue(os.path.isfile(os.path.join(self.renamed, "home.jpg")))

    def test_folder_named_like_a_photo_is_not_sampled(self):
        self._photo("", "home.jpg", datetime.datetime(2024, 1, 5, 9), PARIS)
        os.makedirs(os.path.join(self.renamed, "2023-04", "old.jpg"))
        self._organize()

    def test_system_folders_are_left_out(self):
        self._photo("", "home.jpg", datetime.datetime(2024, 1, 5, 9), PARIS)
        deleted = os.path.join(self._tmp.name, "#recycle", "renamed")
        os.makedirs(deleted)
        make_photo(os.path.join(deleted, "old.jpg"), coords=PARIS)
        self._organize()
        self.assertEqual(os.listdir(deleted), ["old.jpg"])
        for name in ("#recycle", "$RECYCLE.BIN", "@eaDir", "System Volume Information"):
            os.makedirs(os.path.join(self._tmp.name, name), exist_ok=True)
            with self.subTest(name), unreadable(name):
                self._organize()

    def test_import_without_locations_still_reports_home(self):
        for dt, coords in monthly(PARIS, 12):
            self._photo(dt.strftime("%Y-%m"), "old.jpg", dt, coords)
        self._photo("", "camera.jpg", datetime.datetime(2024, 1, 5, 9), None)
        self.assertIn("Home area: around Paris", self._organize())

    def test_without_home_only_time_gaps_split(self):
        self._photo("", "a.jpg", datetime.datetime(2024, 1, 5, 9), PARIS)
        self._photo("", "b.jpg", datetime.datetime(2024, 1, 7, 9), PARIS)
        self.assertIn("No home area found", self._organize())
        self.assertEqual(sorted(os.listdir(self.renamed)), ["2024-01-05 Paris", "2024-01-07 Paris"])

    def test_home_is_inferred_across_all_renamed_folders(self):
        for dt, coords in monthly(PARIS, 12):
            self._photo("", dt.strftime("%m.jpg"), dt, coords)
        other = os.path.join(self._tmp.name, "phone", "renamed")
        os.makedirs(other)
        make_photo(os.path.join(other, "x.jpg"), "2023:07:01 10:00:00", PARIS)
        self._organize()
        self.assertEqual(os.listdir(other), ["2023-07"])

    def test_sampling_stops_after_enough_located_photos(self):
        folder = os.path.join(self.renamed, "2024-01")
        os.makedirs(folder)
        for i in range(30):
            open(os.path.join(folder, f"{i:02}.jpg"), "w").close()
        found = (datetime.datetime(2024, 1, 1), PARIS)
        for info, reads, points in ((found, 3, 3), ((found[0], None), 10, 0)):
            with self.subTest(info=info), mock.patch.object(organize, "read_photo_info", return_value=info) as read:
                self.assertEqual(len(organize.sample_month_folders(self.renamed)), points)
                self.assertEqual(read.call_count, reads)


class TestReorganize(unittest.TestCase):
    """Run the real CLI against real log files."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.logs = os.path.join(self._tmp.name, "logs")
        self.library = os.path.join(self._tmp.name, "library")
        self.renamed = os.path.join(self.library, "renamed")
        os.makedirs(self.logs)
        os.makedirs(self.renamed)
        root = logging.getLogger()
        self.addCleanup(root.setLevel, root.level)
        self.runs = 0

    def _organized(self, folder, name, dt, coords, logged=True):
        os.makedirs(os.path.join(self.renamed, folder), exist_ok=True)
        make_photo(os.path.join(self.renamed, folder, name), dt.strftime("%Y:%m:%d %H:%M:%S"), coords)
        if logged:
            # The format of the logs written before --reorganize existed.
            with open(os.path.join(self.logs, "organize_20240101000000.log"), "a", encoding="utf-8") as log:
                log.write(f"2024-01-01 00:00:00 [INFO]     {name} => {folder}/{name}\n")

    def _daily_life(self, months=12):
        for dt, coords in monthly(PARIS, months):
            self._organized(f"{dt:%Y-%m-%d} Paris", f"{dt:%m}.jpg", dt, coords)

    def _files(self):
        found = {}
        for folder, _dirs, files in os.walk(self.library):
            for name in files:
                with open(os.path.join(folder, name), "rb") as f:
                    path = os.path.relpath(os.path.join(folder, name), self.renamed)
                    found[path.replace(os.sep, "/")] = f.read()
        return found

    def _run(self, *options, code=0):
        """Run main() with old logs in the script folder, self.logs; return what it logged."""
        self.runs += 1
        stamp = datetime.datetime(2024, 2, 1, 0, 0, self.runs)
        clock = mock.Mock(wraps=datetime.datetime)
        clock.now.return_value = stamp
        out = io.StringIO()
        handlers = []
        real_handler = logging.FileHandler

        def handler(path, **kwargs):
            handlers.append(real_handler(path, **kwargs))
            return handlers[-1]

        root = logging.getLogger()
        before = root.handlers[:]
        try:
            with mock.patch.object(exif_renamer, "LOG_DIR", os.path.join(self._tmp.name, "home", ".exif_renamer")), \
                    mock.patch.object(exif_renamer, "__file__", os.path.join(self.logs, "exif_renamer.py")), \
                    mock.patch.object(exif_renamer.os, "getcwd", return_value=self.logs), \
                    mock.patch.object(exif_renamer.datetime, "datetime", clock), \
                    mock.patch.object(exif_renamer.logging, "FileHandler", handler), \
                    mock.patch.object(organize, "default_geolocator", nearest_place), \
                    mock.patch.object(exif_renamer.sys, "argv", ["exif-renamer", "-p", self.library, *options]), \
                    contextlib.redirect_stdout(out):
                try:
                    exif_renamer.main()
                    result = 0
                except SystemExit as e:
                    result = e.code
        finally:
            root.handlers[:] = before
            for h in handlers:
                h.close()
        self.assertEqual(result, code, out.getvalue())
        return out.getvalue()

    def test_regroups_and_second_run_moves_nothing(self):
        self._daily_life()
        self._organized("2023-06-20 Tokyo", "t1.jpg", datetime.datetime(2023, 6, 20, 10), TOKYO)
        self._organized("2023-06-22 Kyoto", "t2.jpg", datetime.datetime(2023, 6, 22, 10), KYOTO)
        self._organized("2023-06-20", "camera.jpg", datetime.datetime(2023, 6, 20, 12), None)
        before = self._files()

        plan = self._run("--reorganize")
        self.assertIn("[dry-run] 2023-06-20 to 06-22 Tokyo, Kyoto: 3 files from 3 folders", plan)
        self.assertEqual(self._files(), before)

        self._run("--reorganize", "--apply")
        after = self._files()
        expected = {f"2023-{m:02}/{m:02}.jpg" for m in range(1, 13)}
        expected |= {f"2023-06-20 to 06-22 Tokyo, Kyoto/{n}.jpg" for n in ("t1", "t2", "camera")}
        self.assertEqual(set(after), expected)
        self.assertEqual(sorted(after.values()), sorted(before.values()))
        # Emptied folders are gone.
        self.assertEqual(set(os.listdir(self.renamed)), {p.split("/")[0] for p in expected})

        self.assertIn("nothing to organize", self._run("--reorganize", "--apply"))
        self.assertEqual(self._files(), after)

    def test_logs_of_every_folder_are_read(self):
        other = os.path.join(self._tmp.name, "other")
        os.makedirs(other)
        for folder, name in ((self.logs, "a.jpg"), (other, "b.jpg")):
            with open(os.path.join(folder, "organize_20240101000000.log"), "w", encoding="utf-8") as log:
                log.write(f"2024-01-01 00:00:00 [INFO]     {name} => 2023-06/{name}\n")
        missing, file = (os.path.join(self._tmp.name, name) for name in ("missing", "file"))
        open(file, "w").close()
        self.assertEqual(organize.logged_files((missing, file, self.logs, other)), {"2023-06": {"a.jpg", "b.jpg"}})

    def test_only_logged_files_are_touched(self):
        self._daily_life()
        day = datetime.datetime(2023, 6, 16, 9)
        self._organized("2023-06-15 Paris", "added-by-hand.jpg", day, PARIS, logged=False)
        self._organized("2023-06-16 Birthday", "renamed-folder.jpg", day, PARIS, logged=False)
        with open(os.path.join(self.logs, "organize_20240102000000.log"), "w", encoding="utf-8") as log:
            log.write("2024-01-02 00:00:00 [INFO]     [dry-run] renamed-folder.jpg => 2023-06-16 Birthday/\n")
            log.write("2024-01-02 00:00:00 [INFO]     [dry-run] x => 2023-06-16 Birthday/renamed-folder.jpg\n")
        with open(os.path.join(self.logs, "backup.log"), "w", encoding="utf-8") as log:  # not one of ours
            log.write("2024-01-02 00:00:00 [INFO]     x => 2023-06-16 Birthday/renamed-folder.jpg\n")
        self.assertIn("Kept 2023-06-15 Paris", self._run("--reorganize", "--apply"))
        files = self._files()
        self.assertIn("2023-06-15 Paris/added-by-hand.jpg", files)
        self.assertIn("2023-06-16 Birthday/renamed-folder.jpg", files)
        self.assertIn("2023-06/06.jpg", files)

    def test_plain_organize_leaves_organized_files_alone(self):
        self._daily_life()
        before = self._files()
        self._run("--organize", "--apply")
        self.assertEqual(self._files(), before)

    def test_library_that_was_moved_is_recognized(self):
        self._daily_life()
        moved = os.path.join(self._tmp.name, "elsewhere", "photos")
        os.makedirs(os.path.dirname(moved))
        os.rename(self.library, moved)
        self.library = moved
        self.renamed = os.path.join(moved, "renamed")
        self._run("--reorganize", "--apply")
        self.assertIn("2023-06/06.jpg", self._files())

    def test_without_home_nothing_moves(self):
        self._daily_life(months=11)
        before = self._files()
        self.assertIn("Nothing was moved", self._run("--reorganize", "--apply", code=1))
        self.assertEqual(self._files(), before)

    def test_name_collision_keeps_both_files(self):
        self._daily_life()
        self._organized("2023-06-18 Paris", "06.jpg", datetime.datetime(2023, 6, 18, 9), PARIS)
        before = self._files()
        self._run("--reorganize", "--apply")
        after = self._files()
        self.assertIn("2023-06/06-1.jpg", after)
        self.assertEqual(sorted(after.values()), sorted(before.values()))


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

    def test_impossible_gps_is_not_a_position(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "x.jpg")
            for coords in ((95.0, 10.0), (10.0, 190.0)):
                with self.subTest(coords=coords):
                    make_photo(p, coords=coords)
                    self.assertIsNone(organize.read_photo_info(p)[1])

    def test_capture_time_wins_over_change_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "x.jpg")
            make_photo(p, "2024:06:01 10:00:00", changed="2025:01:01 00:00:00")
            self.assertEqual(organize.read_photo_info(p)[0], datetime.datetime(2024, 6, 1, 10, 0))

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


class TestMoveReserved(unittest.TestCase):
    """Whatever fails, one complete copy survives and success is only reported for a complete one."""

    CROSS_DEVICE = OSError(errno.EXDEV, "not same device")

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.src = os.path.join(tmp.name, "src.jpg")
        self.target = os.path.join(tmp.name, "target.jpg")
        with open(self.src, "wb") as f:
            f.write(b"photo")
        open(self.target, "w").close()

    def _content(self, path):
        if not os.path.exists(path):
            return None
        with open(path, "rb") as f:
            return f.read()

    def _assert_files(self, src, target):
        self.assertEqual((self._content(self.src), self._content(self.target)), (src, target))

    def test_moved_but_reported_as_failed_and_source_check_is_denied(self):
        real_replace, real_open = os.replace, open

        def replace(src, dst):
            real_replace(src, dst)
            raise OSError("network name no longer available")

        def fake_open(path, *args):
            if path == self.src:
                raise PermissionError("network busy")
            return real_open(path, *args)

        with mock.patch.object(organize.os, "replace", side_effect=replace):
            with mock.patch.object(organize, "open", side_effect=fake_open, create=True):
                organize.move_reserved(self.src, self.target)
        self._assert_files(None, b"photo")

    @unittest.skipUnless(os.name == "nt", "an open file only blocks a rename on Windows")
    def test_late_rename_cannot_lose_the_file(self):
        # The drive reports a timeout and finishes the rename while target is being dropped.
        real_replace, real_unlink = os.replace, os.unlink

        def unlink(path):
            with contextlib.suppress(PermissionError):  # src is held open
                real_replace(self.src, self.target)
            real_unlink(path)

        with mock.patch.object(organize.os, "replace", side_effect=OSError(22, "timeout")):
            with mock.patch.object(organize.os, "unlink", side_effect=unlink):
                with self.assertRaises(OSError):
                    organize.move_reserved(self.src, self.target)
        self._assert_files(b"photo", None)

    def test_source_cannot_be_opened_after_a_failed_move(self):
        real_open = open
        denied, missing = PermissionError(13, "in use"), FileNotFoundError(2, "no path")
        timeout = OSError(22, "timeout")

        def fake_open(path, *args):
            if path == self.src:
                raise reason
            return real_open(path, *args)

        # After a timeout the move may still finish: dropping target then would lose the photo.
        for error, reason, target in (
                (denied, denied, None), (missing, missing, None), (timeout, denied, b""), (timeout, missing, b"")):
            with self.subTest(error=error, reason=reason), mock.patch("time.sleep"), \
                    mock.patch.object(organize.os, "replace", side_effect=error), \
                    mock.patch.object(organize, "open", side_effect=fake_open, create=True):
                with self.assertRaisesRegex(OSError, error.strerror):
                    organize.move_reserved(self.src, self.target)
                self._assert_files(b"photo", target)
            open(self.target, "w").close()

    def test_refused_move_drops_the_target(self):
        refused = mock.patch.object(organize.os, "replace", side_effect=PermissionError("in use"))
        with refused, mock.patch("time.sleep"), mock.patch.object(organize.os, "chmod", side_effect=OSError):
            with self.assertRaises(PermissionError):
                organize.move_reserved(self.src, self.target)
        self._assert_files(b"photo", None)

    def test_interrupted_wait_leaves_no_empty_file(self):
        with mock.patch.object(organize.os, "replace", side_effect=PermissionError("in use")):
            with mock.patch("time.sleep", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
                organize.move_reserved(self.src, self.target)
        self._assert_files(b"photo", None)

    def test_target_briefly_in_use_is_retried(self):
        results = [PermissionError("virus scanner"), None]
        with mock.patch.object(organize.os, "replace", side_effect=results), mock.patch("time.sleep") as sleep:
            organize.move_reserved(self.src, self.target)
        sleep.assert_called_once()

    def test_vanished_source_leaves_no_empty_file(self):
        def replace(src, dst):
            os.unlink(src)  # another run took it
            raise FileNotFoundError("gone")

        with mock.patch.object(organize.os, "replace", side_effect=replace):
            with self.assertRaises(FileNotFoundError):
                organize.move_reserved(self.src, self.target)
        self._assert_files(None, None)

    def test_other_volume(self):
        with mock.patch.object(organize.os, "replace", side_effect=self.CROSS_DEVICE):
            organize.move_reserved(self.src, self.target)
        self._assert_files(None, b"photo")

    def test_failed_copy_is_never_reported_as_moved(self):
        def copy(src, dst):
            with open(dst, "wb") as f:
                f.write(bytes(5))  # Windows sets the full size before it copies the data
            raise OSError("connection lost")

        with mock.patch.object(organize.os, "replace", side_effect=self.CROSS_DEVICE):
            with mock.patch.object(organize.shutil, "copy2", side_effect=copy):
                with self.assertRaises(OSError):
                    organize.move_reserved(self.src, self.target)
        self._assert_files(b"photo", None)

    def _move_with_failing_delete(self, delete_first):
        real_unlink = os.unlink

        def unlink(path):
            if path != self.src or delete_first:
                real_unlink(path)
            if path == self.src:
                raise OSError("cannot delete")

        with mock.patch.object(organize.os, "replace", side_effect=self.CROSS_DEVICE):
            with mock.patch.object(organize.os, "unlink", side_effect=unlink):
                with self.assertRaises(OSError):
                    organize.move_reserved(self.src, self.target)

    def test_copied_source_that_cannot_be_deleted_drops_the_copy(self):
        self._move_with_failing_delete(delete_first=False)
        self._assert_files(b"photo", None)

    def test_copy_of_a_read_only_file_is_dropped_too(self):
        os.chmod(self.src, 0o444)
        self.addCleanup(os.chmod, self.src, 0o666)  # Windows cannot delete it otherwise
        self._move_with_failing_delete(delete_first=False)
        self._assert_files(b"photo", None)

    def test_source_deleted_but_reported_as_failed_keeps_the_copy(self):
        self._move_with_failing_delete(delete_first=True)
        self._assert_files(None, b"photo")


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
            self.assertEqual(organize_dir(self.dirs[0], 24, True, fake_geolocator), 1)
        self.assertEqual(os.listdir(os.path.join(self.dirs[0], "2024-06-01 Vegas")), [])

    def test_other_files_are_moved_after_one_fails(self):
        make_photo(os.path.join(self.dirs[0], "a.jpg"), coords=LAS_VEGAS)
        real_replace = os.replace

        def replace(src, dst):
            if os.path.basename(src) == "a.jpg":
                raise PermissionError("locked")
            real_replace(src, dst)

        with mock.patch.object(organize.os, "replace", side_effect=replace), mock.patch("time.sleep"):
            self.assertEqual(organize_dir(self.dirs[0], 24, True, fake_geolocator), 1)
        self.assertEqual(sorted(os.listdir(self.dirs[0])), ["2024-06-01 Vegas", "a.jpg"])
        self.assertEqual(os.listdir(os.path.join(self.dirs[0], "2024-06-01 Vegas")), ["x.jpg"])

    def test_folder_that_cannot_be_organized_does_not_stop_the_others(self):
        with mock.patch.object(organize, "organize_dir", side_effect=[OSError("connection lost"), 0]) as organized:
            self.assertEqual(walk_and_organize(self.root, 24, True, fake_geolocator), 1)
        self.assertCountEqual([call.args[0] for call in organized.call_args_list], self.dirs)

    def test_error_reported_after_a_successful_move_keeps_the_file(self):
        # A dropped network reply: the file has moved, but the call fails.
        real_replace = os.replace

        def replace(src, dst):
            real_replace(src, dst)
            raise OSError("network name no longer available")

        with mock.patch.object(organize.os, "replace", side_effect=replace):
            with self.assertLogs(level=logging.INFO) as logs:
                self.assertEqual(organize_dir(self.dirs[0], 24, True, fake_geolocator), 0)
        moved = os.path.join(self.dirs[0], "2024-06-01 Vegas", "x.jpg")
        self.assertGreater(os.path.getsize(moved), 0)
        self.assertIn("x.jpg => 2024-06-01 Vegas/x.jpg", "\n".join(logs.output))

    def test_lost_connection_during_a_move_never_deletes_the_target(self):
        # The file has moved, then neither side can be reached.
        real_replace = os.replace

        def replace(src, dst):
            real_replace(src, dst)
            raise OSError("network name no longer available")

        with mock.patch.object(organize.os, "replace", side_effect=replace):
            with mock.patch.object(organize, "open", side_effect=OSError("network path not found"), create=True):
                with self.assertLogs(level="ERROR"):
                    self.assertEqual(organize_dir(self.dirs[0], 24, True, fake_geolocator), 1)
        self.assertGreater(os.path.getsize(os.path.join(self.dirs[0], "2024-06-01 Vegas", "x.jpg")), 0)

    def test_anything_unreadable_stops_all_moves(self):
        # Folder A holds the evidence that Paris is home.
        for dt, coords in monthly(PARIS, 12):
            make_photo(os.path.join(self.dirs[0], f"{dt:%m}.jpg"), dt.strftime("%Y:%m:%d %H:%M:%S"), coords)
        open(os.path.join(self.dirs[0], "v.mp4"), "w").close()
        make_photo(os.path.join(self.dirs[1], "x.jpg"), "2023:06:20 10:00:00", PARIS)
        for name in ("05.jpg", "v.mp4", os.path.join("A", "renamed"), "A"):
            with self.subTest(name), unreadable(name), self.assertLogs(level="ERROR") as logs:
                self.assertEqual(walk_and_organize(self.root, None, True, nearest_place), 1)
                self.assertIn(name, "".join(logs.output).replace("\\\\", "\\"))
                self.assertIn("Nothing was moved", logs.output[-1])
                self.assertEqual(os.listdir(self.dirs[1]), ["x.jpg"])

    def test_damaged_files_do_not_stop_the_run(self):
        for name in ("bad.jpg", "bad.heic", "bad.cr2", "bad.mp4"):
            with open(os.path.join(self.dirs[0], name), "wb") as f:
                f.write(b"II*\0" + bytes(40))
        self.assertEqual(walk_and_organize(self.root, 24, True, fake_geolocator), 0)
        self.assertTrue(os.path.exists(os.path.join(self.dirs[0], "2024-06-01 Vegas", "x.jpg")))

    def test_every_failed_read_of_a_photo_is_reported(self):
        # Pillow hides read errors inside TIFF metadata, which CR2 uses.
        path = os.path.join(self.root, "x.cr2")
        info = TiffImagePlugin.ImageFileDirectory_v2()
        info[0x010E] = "x" * 20000  # spread the metadata over several reads
        info[0x0132] = "2024:06:01 12:00:00"
        info[0x8825] = {1: "N", 2: (36.0, 10.0, 0.0), 3: "W", 4: (115.0, 8.0, 0.0)}
        Image.new("RGB", (200, 200)).save(path, "TIFF", tiffinfo=info)
        self.assertIsNotNone(organize.read_photo_info(path)[1])
        for failing in range(3):
            reads = itertools.count()

            class Failing(io.FileIO):
                def readinto(self, buffer):
                    if next(reads) == failing:
                        raise OSError(22, "unexpected network error")
                    return super().readinto(buffer)

            class File(organize.TrackedFile, Failing):
                pass

            with self.subTest(read=failing), mock.patch.object(organize, "TrackedFile", File):
                with self.assertRaisesRegex(OSError, "x.cr2"):
                    organize.read_photo_info(path)

    def test_failed_seek_to_the_end_of_a_photo_is_reported(self):
        # Pillow asks for the size of a TIFF or CR2 this way.
        path = os.path.join(self.root, "x.cr2")
        make_photo(path, fmt="TIFF")

        class Failing(io.FileIO):
            def seek(self, pos, whence=0):
                if whence == os.SEEK_END:
                    raise OSError(22, "unexpected network error")
                return super().seek(pos, whence)

        class File(organize.TrackedFile, Failing):
            pass

        with mock.patch.object(organize, "TrackedFile", File), self.assertRaisesRegex(OSError, "x.cr2"):
            organize.read_photo_info(path)

    def test_seek_to_before_the_start_is_not_a_system_error(self):
        # Wrong offsets in a damaged file ask for this.
        with organize.TrackedFile(os.path.join(self.dirs[0], "x.jpg")) as file:
            with self.assertRaises(OSError):
                file.seek(-10**6, os.SEEK_END)
            self.assertIsNone(file.error)

    def test_heic_is_read_in_parts_and_every_failed_read_is_reported(self):
        pillow_heif.register_heif_opener()
        path = os.path.join(self.root, "x.heic")
        exif = Image.Exif()
        exif[0x0132] = "2024:06:01 12:00:00"
        exif[0x8825] = {1: "N", 2: (36.0, 10.0, 0.0), 3: "W", 4: (115.0, 8.0, 0.0)}
        Image.effect_noise((1200, 1200), 90).convert("RGB").save(path, "HEIF", quality=95, exif=exif.tobytes())
        done = []

        class File(organize.TrackedFile):
            def readinto(self, buffer):
                done.append(super().readinto(buffer))
                return done[-1]

            def readall(self):
                data = super().readall()
                done.append(len(data))
                return data

        with mock.patch.object(organize, "TrackedFile", File):
            expected = organize.read_photo_info(path)
        self.assertIsNotNone(expected[1])
        if os.name == "nt":
            self.assertLess(sum(done), os.path.getsize(path) / 2)

        # The drive disconnects: from some call on, the open file cannot be used.
        real_stat = os.fstat
        for working in range(6):
            calls = itertools.count()

            def fstat(fd):
                if next(calls) >= working:
                    raise OSError(22, "unexpected network error")
                return real_stat(fd)

            class Dropped(io.FileIO):
                def readinto(self, buffer):
                    if next(calls) >= working:
                        raise OSError(22, "unexpected network error")
                    return super().readinto(buffer)

                def readall(self):
                    raise OSError(22, "unexpected network error")

            class DroppedFile(organize.TrackedFile, Dropped):
                pass

            with self.subTest(working=working), mock.patch.object(organize, "TrackedFile", DroppedFile), \
                    mock.patch("pillow_heif.misc.os.fstat", fstat):
                try:
                    self.assertEqual(organize.read_photo_info(path), expected)
                except OSError as e:
                    self.assertIn("x.heic", str(e))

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
            walk.assert_called_once_with(tmp, 6.0, True, logged=None)
            self.assertEqual(exit_info.exception.code, 1)

    def test_organize_success_does_not_rename(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(organize, "walk_and_organize", return_value=0) as walk:
                with mock.patch.object(exif_renamer, "scan_dir") as scan:
                    run_main("-p", tmp, "--organize")
            walk.assert_called_once_with(tmp, None, False, logged=None)
            scan.assert_not_called()

    def test_reorganize_reads_the_logs(self):
        with tempfile.TemporaryDirectory() as tmp:
            logged = {"2024-06-01 Paris": {"a.jpg"}}
            with mock.patch.object(organize, "logged_files", return_value=logged):
                with mock.patch.object(organize, "walk_and_organize", return_value=0) as walk:
                    run_main("-p", tmp, "--reorganize", "--apply")
            walk.assert_called_once_with(tmp, None, True, logged=logged)

    def test_organize_and_reorganize_are_exclusive(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as exit_info:
                run_main("-p", tmp, "--organize", "--reorganize")
            self.assertEqual(exit_info.exception.code, 2)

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

    def test_zero_gap_hours_is_allowed(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(organize, "walk_and_organize", return_value=0) as walk:
                run_main("-p", tmp, "--organize", "--gap-hours", "0")
            walk.assert_called_once_with(tmp, 0.0, False, logged=None)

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
        fake.search.return_value = [{"name": "Las Vegas", "admin1": "Nevada", "admin2": "Clark County", "cc": "US"}]
        with mock.patch.dict("sys.modules", {"reverse_geocoder": fake}):
            self.assertEqual(organize.default_geolocator(*LAS_VEGAS), ("Las Vegas", "Nevada", "US"))
        # The library default (mode=2) starts a process pool on every lookup.
        fake.search.assert_called_once_with(LAS_VEGAS, mode=1, verbose=False)

    def test_real_lookup(self):
        self.assertEqual(organize.default_geolocator(*PARIS)[1:], ("Ile-de-France", "FR"))


if __name__ == "__main__":
    unittest.main()

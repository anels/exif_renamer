"""Travel organizing: cluster renamed media by capture time into trip folders.

Runs on the renamer's own output (folders named ``renamed``). Files without a
capture time stay where they are. Photos use EXIF time and GPS; videos use the
creation time and location in their container. Home areas are inferred on every
run: files taken there go to month folders, the rest to trip folders. The
default is a dry run; pass ``--apply`` to actually move files.
"""
import bisect
import collections
import contextlib
import datetime
import errno
import io
import logging
import math
import os
import re
import shutil
import statistics
import time
from concurrent.futures import ThreadPoolExecutor

import pillow_heif
from PIL import Image

IMAGE_EXTENSIONS = frozenset({".jpg", ".jpeg", ".heic", ".cr2", ".png"})
VIDEO_EXTENSIONS = frozenset({".mp4", ".mov"})
MAX_WORKERS = min(os.cpu_count() or 1, 8)

HOME_RADIUS_KM = 50
HOME_MIN_MONTHS = 12
# A former home counts as a trip while another home this far away is the busier one.
OTHER_HOME_KM = 200
HOME_WINDOW_DAYS = 90
SEGMENT_GAP_HOURS = 24
TRIP_GAP_HOURS = 72
# Recycle bins, thumbnails and Windows data: not part of the photo library, often not readable.
SYSTEM_FOLDERS = frozenset({"#recycle", "$recycle.bin", "@eadir", "system volume information"})
MONTH_FOLDER = re.compile(r"\d{4}-\d{2}")
SAMPLES_PER_MONTH = 3
MAX_READS_PER_MONTH = 10
# The move lines written by organize_dir; "[dry-run]" lines moved nothing.
_MOVE_LINE = re.compile(r"\[INFO\]     (?!\[dry-run\]).* => ([^/]+)/([^/]+)")


def _dms_to_deg(dms):
    return float(dms[0]) + float(dms[1]) / 60.0 + float(dms[2]) / 3600.0


class TrackedFile(io.FileIO):
    """Remembers a failed read or seek: Pillow turns some into missing metadata.

    Without that photo its companions could land in the wrong folder.
    """
    error = None

    def readinto(self, buffer):
        try:
            return super().readinto(buffer)
        except OSError as e:
            self.error = e
            raise

    def readall(self):
        try:
            return super().readall()
        except OSError as e:
            self.error = e
            raise

    def seek(self, pos, whence=os.SEEK_SET):
        try:
            return super().seek(pos, whence)
        except OSError as e:
            if pos >= 0:  # else a damaged file can ask for a place before its start
                self.error = e
            raise


def _open_photo(buffered, file_path):
    # Image.open() would read all of a HEIC. pillow-heif reads parts of it when it has the path,
    # but on other systems (os.pread) its failed reads bypass TrackedFile.
    if os.name == "nt" and file_path.lower().endswith(".heic"):
        try:
            return pillow_heif.HeifImageFile(buffered, file_path)
        except SyntaxError:  # damaged, or a failure TrackedFile did not see: read all of it
            buffered.seek(0)
    return Image.open(buffered)


def read_exif(file_path, extract):
    """Return (capture_datetime, extract(exif)); (None, None) for a damaged photo.

    Raise OSError if the system cannot read the file.
    """
    dt = None
    extracted = None
    file = None
    try:
        file = TrackedFile(file_path)
        with io.BufferedReader(file) as buffered, _open_photo(buffered, file_path) as img:
            exif = img.getexif()
            try:
                exif_ifd = exif.get_ifd(0x8769)  # Exif IFD
            except Exception:
                exif_ifd = {}
            # local import: exif_renamer imports organize at module level
            from exif_renamer import parse_exif_datetime

            # Prefer DateTimeOriginal (the capture time); DateTime (0x0132) is
            # the file change time and moves whenever the image is re-saved.
            # Try each source: a present but broken tag must not mask a good one.
            for raw in (exif_ifd.get(0x9003), exif.get(0x0132)):
                dt = parse_exif_datetime(raw)
                if dt:
                    break
            extracted = extract(exif)
    except Exception as e:
        logging.warning(f"    Error reading EXIF from {file_path}: {e}")
        if file is None:
            raise
    if file.error:
        raise OSError(file.error.errno, file.error.strerror, file_path) from file.error
    return dt, extracted


def _gps_position(exif):
    """Return (lat, lon), or None when absent or unusable."""
    try:
        gps_ifd = exif.get_ifd(0x8825)  # GPSInfo
        lat_dms, lat_ref = gps_ifd.get(2), gps_ifd.get(1)
        lon_dms, lon_ref = gps_ifd.get(4), gps_ifd.get(3)
        # All-zero DMS is the "no fix" placeholder, not a position.
        if lat_dms and lon_dms and lat_ref and lon_ref and any(lat_dms) and any(lon_dms):
            lat = _dms_to_deg(lat_dms) * (1 if str(lat_ref).upper().startswith("N") else -1)
            lon = _dms_to_deg(lon_dms) * (1 if str(lon_ref).upper().startswith("E") else -1)
            if abs(lat) <= 90 and abs(lon) <= 180:
                return lat, lon
    except Exception:
        pass
    return None


def read_photo_info(file_path):
    """Return (capture_datetime, (lat, lon) or None); see read_exif for errors."""
    return read_exif(file_path, _gps_position)


def _video_info(file_path):
    from exif_renamer import get_video_info  # local: exif_renamer imports organize

    try:
        return get_video_info(file_path)
    except OSError as e:
        raise OSError(e.errno, f"cannot run ffprobe: {e.strerror}", file_path) from e


def read_video_info(file_path):
    """Return (capture_datetime, (lat, lon) or None); local naive time like EXIF.

    Raise OSError if the system cannot read the file or run ffprobe.
    """
    dt = coords = None
    try:
        try:
            dt, coords = _video_info(file_path)
        except OSError:
            raise
        except Exception:
            # ffprobe does not say why it failed. If all of the file can be read, it
            # is damaged, or the failure was a short one.
            with open(file_path, "rb") as f:
                while f.read(1 << 20):
                    pass
            dt, coords = _video_info(file_path)
    except OSError:
        raise
    except Exception as e:
        logging.warning(f"    Error reading video time from {file_path}: {e}")
    return (dt.replace(tzinfo=None) if dt else None), coords


def default_geolocator(lat, lon):
    """Return (name, admin1, country code) offline via reverse_geocoder (loaded on first call)."""
    import reverse_geocoder

    # mode=1: the default mode starts a process pool on every lookup.
    result = reverse_geocoder.search((lat, lon), mode=1, verbose=False)
    return (result[0]["name"], result[0]["admin1"], result[0]["cc"]) if result else None


def _by_time(items):
    # Position breaks ties: the input order changes once files have moved.
    return sorted(items, key=lambda it: (it[1], it[2] or ()))


def cluster(items, gap_hours):
    """items: [(path, dt, coords)] -> segments sorted by capture time."""
    items = _by_time(items)
    gap = datetime.timedelta(hours=gap_hours)
    segments = []
    for item in items:
        if segments and item[1] - segments[-1][-1][1] <= gap:
            segments[-1].append(item)
        else:
            segments.append([item])
    return segments


def _sanitize_folder(name):
    # Windows rejects these characters and drops trailing dots and spaces.
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).rstrip(". ")


def _central_position(coords):
    """The photo position nearest to the median, which itself may be nowhere near a photo."""
    lat = statistics.median(c[0] for c in coords)
    lon = statistics.median(c[1] for c in coords)
    return min(coords, key=lambda c: (c[0] - lat) ** 2 + (c[1] - lon) ** 2)


def _km(a, b):
    """Great-circle distance between two (lat, lon) positions."""
    lat1, lon1, lat2, lon2 = map(math.radians, (*a, *b))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 2 * 6371 * math.asin(math.sqrt(min(1.0, h)))


def _months(dates):
    return len({(d.year, d.month) for d in dates})


class Homes:
    """Areas with photos in at least HOME_MIN_MONTHS different calendar months."""

    def __init__(self, points):
        """points: [(capture_datetime, (lat, lon))], in any order."""
        cells = collections.defaultdict(set)
        positions = collections.defaultdict(list)
        for dt, (lat, lon) in points:
            cell = (round(lat, 1), round(lon, 1))
            cells[cell].add(dt.date())
            positions[cell].append((lat, lon))
        self.dates = {}  # center -> sorted dates with photos in that area
        self._nearby_months = {}
        # Busiest cell first. Each cell belongs to one area only, or the
        # outskirts would borrow the home's months and become a second home.
        left = sorted(cells, key=lambda c: (-len(cells[c]), c))
        while left:
            # A real position: the corner of the cell can be in another region.
            center = _central_position(sorted(positions[left[0]]))
            area = {left[0]} | {c for c in left if _km(c, center) <= HOME_RADIUS_KM}
            left = [c for c in left if c not in area]
            dates = set().union(*(cells[c] for c in area))
            if _months(dates) >= HOME_MIN_MONTHS:
                self.dates[center] = sorted(dates)

    def __bool__(self):
        return bool(self.dates)

    def _months_around(self, day):
        if day not in self._nearby_months:
            def offset(d):
                return (d - day).days

            self._nearby_months[day] = {
                center: _months(dates[bisect.bisect_left(dates, -HOME_WINDOW_DAYS, key=offset):
                                      bisect.bisect_right(dates, HOME_WINDOW_DAYS, key=offset)])
                for center, dates in self.dates.items()
            }
        return self._nearby_months[day]

    def current(self, day):
        """The home lived in around this day."""
        months = self._months_around(day)
        return min(self.dates, key=lambda c: (-months[c], min(abs(d - day) for d in self.dates[c])))

    def contains(self, dt, coords):
        """Whether a photo was taken at the home of its time."""
        near = [center for center in self.dates if _km(center, coords) <= HOME_RADIUS_KM]
        if not near:
            return False
        months = self._months_around(dt.date())
        own = max(near, key=months.get)
        return not any(months[c] > months[own] and _km(c, own) > OTHER_HOME_KM for c in self.dates)


def _lookup(position, geolocator):
    """(name, admin1, country code) of a position, or None."""
    try:
        return geolocator(*position)
    except Exception as e:
        logging.warning(f"    Reverse geocoding failed: {e}")
        return None


def _segment_place(segment, geolocator):
    coords = [it[2] for it in segment if it[2] is not None]
    return _lookup(_central_position(coords), geolocator) if coords and geolocator is not None else None


def folder_name(segment, geolocator):
    return _dated_name(segment, (_segment_place(segment, geolocator) or ("",))[0])


def _region(place):
    # A few places in the dataset have no admin1.
    return place[1] or place[0], place[2]


def trip_name(trip, geolocator, homes):
    """One place: its name. Several: the top two regions, unless all are in the home region."""
    # Look up each time segment, not each photo: a single drive passes many towns.
    places = collections.Counter()
    for segment in cluster(trip, SEGMENT_GAP_HOURS):
        place = _segment_place(segment, geolocator)
        if place:
            places[place] += len(segment)
    if not places:
        return _dated_name(trip, "")
    regions = collections.Counter()
    for place, count in places.items():
        regions[_region(place)] += count
    if len(places) > 1:
        home = _lookup(homes.current(trip[0][1].date()), geolocator)
        if len(regions) > 1 or not home or _region(home) not in regions:
            return _dated_name(trip, ", ".join(region for (region, _cc), _n in regions.most_common(2)))
    return _dated_name(trip, places.most_common(1)[0][0][0])


def _dated_name(segment, city):
    first, last = segment[0][1], segment[-1][1]
    city = _sanitize_folder(str(city)).strip()
    if first.date() == last.date():
        base = first.strftime("%Y-%m-%d")
    else:
        base = f"{first.strftime('%Y-%m-%d')} to {last.strftime('%m-%d')}"
    return f"{base} {city}".strip()


def _read_info(src):
    is_video = os.path.splitext(src)[1].lower() in VIDEO_EXTENSIONS
    return read_video_info(src) if is_video else read_photo_info(src)


def logged_files(log_dirs):
    """Files this tool has organized, from its logs: {folder name: {file names}}.

    Parent paths are ignored, so a photo library that was moved is still recognized.
    """
    logged = collections.defaultdict(set)
    for log_dir in {os.path.abspath(d) for d in log_dirs}:
        try:
            names = os.listdir(log_dir)
        except (FileNotFoundError, NotADirectoryError):
            continue
        for name in names:
            if not (name.startswith("organize_") and name.endswith(".log")):
                continue
            with open(os.path.join(log_dir, name), encoding="utf-8", errors="replace") as log:
                for line in log:
                    match = _MOVE_LINE.search(line.rstrip("\n"))
                    if match:
                        logged[match.group(1)].add(match.group(2))
    return logged


def read_items(directory, logged=None):
    """Return (items, skipped): items is [(path, capture_datetime, coords)] in name order.

    With logged, also read those files from the folders they were organized into.
    """
    names = sorted(os.listdir(directory))
    paths = [os.path.join(directory, n) for n in names]
    for folder in names:
        # "not isfile" and "not isdir": if the system cannot tell, reading must fail, not skip it.
        if logged and folder in logged and not os.path.isfile(os.path.join(directory, folder)):
            paths += [
                os.path.join(directory, folder, n)
                for n in sorted(os.listdir(os.path.join(directory, folder))) if n in logged[folder]
            ]
    files = [p for p in paths if not os.path.isdir(p)]
    media = [p for p in files if os.path.splitext(p)[1].lower() in IMAGE_EXTENSIONS | VIDEO_EXTENSIONS]
    skipped = len(files) - len(media)
    items = []
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        for src, (dt, coords) in zip(media, executor.map(_read_info, media)):
            if dt is None:
                logging.warning(f"    [{os.path.basename(src)}] No capture time; left in place.")
                skipped += 1
            else:
                items.append((src, dt, coords))
    return items, skipped


def _sample_month_folder(folder):
    """A few located photos from a month folder: [(capture_datetime, coords)]."""
    with os.scandir(folder) as entries:
        names = sorted(
            e.name for e in entries if os.path.splitext(e.name)[1].lower() in IMAGE_EXTENSIONS and not e.is_dir()
        )
    reads = min(len(names), MAX_READS_PER_MONTH)
    points = []
    for i in range(reads):
        dt, coords = read_photo_info(os.path.join(folder, names[i * len(names) // reads]))
        if dt and coords:
            points.append((dt, coords))
            if len(points) == SAMPLES_PER_MONTH:
                break
    return points


def sample_month_folders(directory):
    """Evidence of home from earlier runs; a small import cannot show 12 months itself."""
    folders = [
        path for name in sorted(os.listdir(directory))
        if MONTH_FOLDER.fullmatch(name) and not os.path.isfile(path := os.path.join(directory, name))
    ]
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        return [point for points in executor.map(_sample_month_folder, folders) for point in points]


def _group_by_home(items, gap_hours, homes):
    """Split items into (at_home, trips, unknown); each trip is a time-ordered list."""
    gap = datetime.timedelta(hours=TRIP_GAP_HOURS if gap_hours is None else gap_hours)
    items = _by_time(items)
    located = [(dt, homes.contains(dt, coords)) for _src, dt, coords in items if coords is not None]
    times = [dt for dt, _ in located]
    at_home, trips, unknown = [], [], []
    away = False
    for item in items:
        _src, dt, coords = item
        if coords is not None:
            home = homes.contains(dt, coords)
        else:
            # Follow the located file nearest in time; the earlier one on a tie.
            i = bisect.bisect_left(times, dt)
            near = min(located[max(i - 1, 0):i + 1], key=lambda p: abs(p[0] - dt), default=None)
            if near is None or abs(near[0] - dt) > gap:
                unknown.append(item)
                continue
            home = near[1]
        if home:
            at_home.append(item)
        elif away and dt - trips[-1][-1][1] <= gap:
            trips[-1].append(item)
        else:
            trips.append([item])
        away = not home
    return at_home, trips, unknown


def plan_moves(directory, gap_hours, geolocator, homes=None, loaded=None):
    """Return (moves, skipped): moves is [(src, dest_dir)], photos and videos.

    Without homes, files are only split by time gaps.
    """
    items, skipped = loaded or read_items(directory)
    at_home, trips, unknown = _group_by_home(items, gap_hours, homes) if homes else ([], [], items)
    groups = [(item[1].strftime("%Y-%m"), [item]) for item in at_home]
    groups += [(trip_name(trip, geolocator, homes), trip) for trip in trips]
    groups += [
        (folder_name(segment, geolocator), segment)
        for segment in cluster(unknown, SEGMENT_GAP_HOURS if gap_hours is None else gap_hours)
    ]
    moves = [(item[0], os.path.join(directory, name)) for name, group in groups for item in group]
    return moves, skipped


def _reserve_target(dest_dir, name):
    """Reserve a free name in dest_dir atomically; a concurrent run cannot take it."""
    stem, ext = os.path.splitext(name)
    n = 0
    while True:
        target = os.path.join(dest_dir, name if n == 0 else f"{stem}-{n}{ext}")
        try:
            fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            n += 1
            continue
        os.close(fd)
        return target


def _size(path):
    # From an open file: a network drive can answer for a path from its cache.
    with open(path, "rb") as f:
        return os.fstat(f.fileno()).st_size


def _drop(target):
    with contextlib.suppress(OSError):
        os.chmod(target, 0o600)  # a copy of a read-only file cannot be deleted
    with contextlib.suppress(OSError):
        os.unlink(target)


def _replace(src, target):
    for delay in (0.2, 1):
        try:
            return os.replace(src, target)
        except PermissionError:
            try:
                time.sleep(delay)  # a virus scanner can briefly hold the new target
            except KeyboardInterrupt:
                _drop(target)
                raise
    return os.replace(src, target)


def move_reserved(src, target):
    """Move src over target, the empty file that reserves its name.

    On failure raise OSError and drop target, unless target is or may become the only copy.
    """
    try:
        _replace(src, target)  # atomic over the reservation
        return
    except OSError as e:
        # Hold src open, so that a move still running on a network drive cannot finish.
        may_finish = False
        try:
            hold = open(src, "rb")
        except (FileNotFoundError, PermissionError):
            hold = contextlib.nullcontext()
            # The running move itself can block src. These errors say that none was started.
            may_finish = not isinstance(e, (FileNotFoundError, PermissionError)) and e.errno != errno.EXDEV
        with hold:
            # A network drive can report an error for a move that worked. Nothing
            # else has written to target, so any content is the moved file. If
            # target cannot be read, this raises and leaves it alone.
            if _size(target):
                return
            if may_finish:
                raise
            if e.errno != errno.EXDEV:
                _drop(target)
                raise
    # Another volume. src is only deleted once the copy is complete.
    try:
        shutil.copy2(src, target)
    except OSError:
        _drop(target)
        raise
    try:
        os.unlink(src)
    except OSError:
        with open(src, "rb"):  # raises, and keeps the copy, unless src is certainly still there
            _drop(target)
        raise


def organize_dir(directory, gap_hours, apply_moves, geolocator, homes=None, loaded=None):
    """Plan or apply the moves for one folder; return the number of failed moves."""
    moves, skipped = plan_moves(directory, gap_hours, geolocator, homes, loaded)
    moves = [(src, dest_dir) for src, dest_dir in moves if os.path.dirname(src) != dest_dir]
    if not moves and not skipped:
        logging.info(f"    {directory}: nothing to organize.")
        return 0
    if not apply_moves:
        sources = collections.defaultdict(list)
        for src, dest_dir in moves:
            logging.info(f"    [dry-run] {os.path.relpath(src, directory)} => {os.path.basename(dest_dir)}/")
            sources[os.path.basename(dest_dir)].append(os.path.dirname(src))
        for folder, dirs in sorted(sources.items()):
            logging.info(f"    [dry-run] {folder}: {len(dirs)} files from {len(set(dirs))} folders")
        logging.info(f"    {directory}: planned {len(moves)} moves, {skipped} skipped (dry run; pass --apply to move).")
        return 0
    moved = 0
    errors = 0
    for src, dest_dir in moves:
        try:
            os.makedirs(dest_dir, exist_ok=True)
            target = _reserve_target(dest_dir, os.path.basename(src))
            move_reserved(src, target)
        except OSError as e:
            logging.error(f"    Error moving {src}: {e}")
            errors += 1
            continue
        # Log each move as it happens: the log is the record of the move.
        # logged_files() reads this line back.
        logging.info(
            f"    {os.path.relpath(src, directory)} => {os.path.basename(dest_dir)}/{os.path.basename(target)}"
        )
        moved += 1
    for folder in sorted({os.path.dirname(src) for src, _dest_dir in moves} - {directory}):
        try:
            os.rmdir(folder)  # only ever removes an empty folder
        except OSError as e:
            logging.info(f"    Kept {os.path.basename(folder)}: {e.strerror}")
    logging.info(f"    Finished organizing {directory}. Moved: {moved}, Skipped: {skipped}, Errors: {errors}.")
    return errors


def walk_and_organize(root, gap_hours, apply_moves, geolocator=None, logged=None):
    """Organize every renamed/ folder under root; return the number of errors.

    With logged (see logged_files), also regroup the files organized earlier.
    """
    if geolocator is None:
        geolocator = default_geolocator
    renamed_dirs = []
    errors = 0

    def _walk_error(error):
        nonlocal errors
        errors += 1
        logging.error(f"Error walking {getattr(error, 'filename', '')}: {error}")

    # abspath: "renamed/" and "." have no usable basename.
    for dirpath, dirnames, _filenames in os.walk(os.path.abspath(root), onerror=_walk_error):
        dirnames[:] = [d for d in dirnames if d.lower() not in SYSTEM_FOLDERS]
        if os.path.normcase(os.path.basename(dirpath)) == os.path.normcase("renamed"):
            renamed_dirs.append(dirpath)
    if not renamed_dirs and not errors:
        logging.info(
            f"No renamed/ folders under {root}; run the renamer first, or point -p at a renamed folder."
        )
        return errors
    # Read every folder before planning any: one folder alone can look like it
    # was all taken at a trip's destination.
    loaded = {}
    points = []
    for directory in renamed_dirs if not errors else ():
        logging.info(f"Reading {directory}...")
        try:
            loaded[directory] = read_items(directory, logged)
            points += [(dt, coords) for _src, dt, coords in loaded[directory][0] if coords is not None]
        except OSError as e:
            errors += 1
            logging.error(f"Error reading {directory}: {e}")
    # Regrouping has already read the month folders.
    if logged is None and not errors and any(items for items, _skipped in loaded.values()):
        for directory in loaded:
            try:
                points += sample_month_folders(directory)
            except OSError as e:
                errors += 1
                logging.error(f"Error sampling month folders in {directory}: {e}")
    if errors:
        logging.error(
            "Nothing was moved: what could not be read above could change where home is. Fix it and run again."
        )
        return errors
    homes = Homes(points)
    for center, dates in homes.dates.items():
        place = _lookup(center, geolocator) or ("unknown place",)
        logging.info(f"Home area: around {place[0]}, photos in {_months(dates)} different months.")
    if not homes and logged is not None:
        logging.error(
            f"No home area found (needs photos in {HOME_MIN_MONTHS} different months within {HOME_RADIUS_KM} km). "
            "Nothing was moved; point -p at a larger part of the photo library."
        )
        return errors + 1
    if not homes:
        logging.info(
            f"No home area found (needs photos in {HOME_MIN_MONTHS} different months within "
            f"{HOME_RADIUS_KM} km); splitting by time gaps only."
        )
    for directory, items in loaded.items():
        logging.info(f"Organizing {directory}...")
        try:
            errors += organize_dir(directory, gap_hours, apply_moves, geolocator, homes, items)
        except OSError as e:
            errors += 1
            logging.error(f"Error organizing {directory}: {e}")
    logging.info(f"Organize complete ({'applied' if apply_moves else 'dry run'}). Errors: {errors}")
    return errors

"""Travel organizing: cluster renamed media by capture time into trip folders.

Runs on the renamer's own output (folders named ``renamed``). Files without a
capture time stay where they are. Photos use EXIF (and GPS for the city);
videos use their creation time and have no GPS. The default is a dry run; pass
``--apply`` to actually move files.
"""
import datetime
import logging
import os
import re
import shutil
import statistics

from PIL import Image

IMAGE_EXTENSIONS = frozenset({".jpg", ".jpeg", ".heic", ".cr2", ".png"})
VIDEO_EXTENSIONS = frozenset({".mp4", ".mov"})


def _dms_to_deg(dms):
    return float(dms[0]) + float(dms[1]) / 60.0 + float(dms[2]) / 3600.0


def read_photo_info(file_path):
    """Return (capture_datetime, (lat, lon) or None); (None, None) when absent."""
    dt = None
    coords = None
    try:
        with Image.open(file_path) as img:
            exif = img.getexif()
            try:
                exif_ifd = exif.get_ifd(0x8769)  # Exif IFD; numeric keeps Pillow 9.3 working
            except Exception:
                exif_ifd = {}
            # local import: exif_renamer imports organize at module level
            from exif_renamer import parse_exif_datetime

            # Try each source: a broken DateTimeOriginal must not mask DateTime.
            for raw in (exif_ifd.get(0x9003), exif.get(0x0132)):
                dt = parse_exif_datetime(raw)
                if dt:
                    break
            try:
                gps_ifd = exif.get_ifd(0x8825)  # GPSInfo
                lat_dms, lat_ref = gps_ifd.get(2), gps_ifd.get(1)
                lon_dms, lon_ref = gps_ifd.get(4), gps_ifd.get(3)
                # All-zero DMS is the "no fix" placeholder, not a position.
                if lat_dms and lon_dms and lat_ref and lon_ref and any(lat_dms) and any(lon_dms):
                    lat = _dms_to_deg(lat_dms) * (1 if str(lat_ref).upper().startswith("N") else -1)
                    lon = _dms_to_deg(lon_dms) * (1 if str(lon_ref).upper().startswith("E") else -1)
                    if abs(lat) <= 90 and abs(lon) <= 180:
                        coords = (lat, lon)
            except Exception:
                coords = None
    except Exception as e:
        logging.warning(f"    Error reading EXIF from {file_path}: {e}")
    return dt, coords


def read_video_info(file_path):
    """Return (capture_datetime, None) for a video; local naive time like EXIF."""
    try:
        from exif_renamer import get_video_creation_time  # local: exif_renamer imports organize

        dt = get_video_creation_time(file_path)
        return (dt.replace(tzinfo=None) if dt else None), None
    except Exception as e:
        logging.warning(f"    Error reading video time from {file_path}: {e}")
        return None, None


def default_geolocator(lat, lon):
    """Offline reverse geocoding via reverse_geocoder (loaded on first call)."""
    import reverse_geocoder

    # mode=1: the default mode starts a process pool on every lookup.
    result = reverse_geocoder.search((lat, lon), mode=1, verbose=False)
    return result[0]["name"] if result else None


def cluster(items, gap_hours):
    """items: [(path, dt, coords)] -> segments sorted by capture time."""
    items = sorted(items, key=lambda it: it[1])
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


def folder_name(segment, geolocator):
    first, last = segment[0][1], segment[-1][1]
    coords = [it[2] for it in segment if it[2] is not None]
    city = ""
    if coords and geolocator is not None:
        try:
            city = geolocator(*_central_position(coords)) or ""
        except Exception as e:
            logging.warning(f"    Reverse geocoding failed: {e}")
    city = _sanitize_folder(str(city)).strip()
    if first.date() == last.date():
        base = first.strftime("%Y-%m-%d")
    else:
        base = f"{first.strftime('%Y-%m-%d')} to {last.strftime('%m-%d')}"
    return f"{base} {city}".strip()


def plan_moves(directory, gap_hours, geolocator):
    """Return (moves, skipped): moves is [(src, dest_dir)], photos and videos."""
    items = []
    skipped = 0
    for name in sorted(os.listdir(directory)):
        src = os.path.join(directory, name)
        if not os.path.isfile(src):
            continue
        ext = os.path.splitext(name)[1].lower()
        if ext in VIDEO_EXTENSIONS:
            dt, coords = read_video_info(src)
        elif ext in IMAGE_EXTENSIONS:
            dt, coords = read_photo_info(src)
        else:
            skipped += 1
            continue
        if dt is None:
            logging.warning(f"    [{name}] No capture time; left in place.")
            skipped += 1
            continue
        items.append((src, dt, coords))
    moves = []
    for segment in cluster(items, gap_hours):
        dest_dir = os.path.join(directory, folder_name(segment, geolocator))
        for src, _dt, _coords in segment:
            moves.append((src, dest_dir))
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


def organize_dir(directory, gap_hours, apply_moves, geolocator):
    """Plan or apply the moves for one folder; return the number of failed moves."""
    moves, skipped = plan_moves(directory, gap_hours, geolocator)
    if not moves and not skipped:
        logging.info(f"    {directory}: nothing to organize.")
        return 0
    if not apply_moves:
        for src, dest_dir in moves:
            logging.info(f"    [dry-run] {os.path.basename(src)} => {os.path.basename(dest_dir)}/")
        logging.info(f"    {directory}: planned {len(moves)} moves, {skipped} skipped (dry run; pass --apply to move).")
        return 0
    moved = 0
    errors = 0
    for src, dest_dir in moves:
        if os.path.abspath(os.path.dirname(src)) == os.path.abspath(dest_dir):
            continue
        target = None
        try:
            os.makedirs(dest_dir, exist_ok=True)
            target = _reserve_target(dest_dir, os.path.basename(src))
            try:
                os.replace(src, target)  # atomic over the reservation
            except OSError:
                shutil.move(src, target)  # cross-device
        except OSError as e:
            logging.error(f"    Error moving {src}: {e}")
            errors += 1
            if target:
                try:
                    os.unlink(target)  # drop the empty reservation
                except OSError:
                    pass
            continue
        # Log each move as it happens: the log is the record of the move.
        logging.info(f"    {os.path.basename(src)} => {os.path.basename(dest_dir)}/{os.path.basename(target)}")
        moved += 1
    logging.info(f"    Finished organizing {directory}. Moved: {moved}, Skipped: {skipped}, Errors: {errors}.")
    return errors


def walk_and_organize(root, gap_hours, apply_moves, geolocator=None):
    """Organize every renamed/ folder under root; return the number of errors."""
    if geolocator is None:
        geolocator = default_geolocator
    renamed_dirs = []
    errors = 0

    def _walk_error(error):
        nonlocal errors
        errors += 1
        logging.error(f"Error walking {getattr(error, 'filename', '')}: {error}")

    # abspath: "renamed/" and "." have no usable basename.
    for dirpath, _dirnames, _filenames in os.walk(os.path.abspath(root), onerror=_walk_error):
        if os.path.normcase(os.path.basename(dirpath)) == os.path.normcase("renamed"):
            renamed_dirs.append(dirpath)
    if not renamed_dirs:
        logging.info(
            f"No renamed/ folders under {root}; run the renamer first, or point -p at a renamed folder."
        )
        return errors
    for directory in renamed_dirs:
        logging.info(f"Organizing {directory}...")
        try:
            errors += organize_dir(directory, gap_hours, apply_moves, geolocator)
        except OSError as e:
            errors += 1
            logging.error(f"Error organizing {directory}: {e}")
    logging.info(f"Organize complete ({'applied' if apply_moves else 'dry run'}). Errors: {errors}")
    return errors

import argparse
import datetime
import errno
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed

import organize
from pillow_heif import register_heif_opener
from tqdm import tqdm
from tqdm.contrib.logging import logging_redirect_tqdm

IMAGE_EXTENSIONS = frozenset({".jpg", ".jpeg", ".heic", ".cr2", ".png"})
VIDEO_EXTENSIONS = frozenset({".mp4", ".mov"})
ALL_EXTENSIONS = IMAGE_EXTENSIONS | VIDEO_EXTENSIONS

DATE_FORMAT = "%Y-%m-%d %H.%M.%S"
PROBE_TIMEOUT = 120  # seconds: a sleeping network drive needs time to wake up
# Outside the git checkout: "git clean" or a new clone must not lose the only record of the original names.
LOG_DIR = os.path.join(os.path.expanduser("~"), ".exif_renamer")
_EPOCH_FLOOR = datetime.datetime(1970, 1, 2, tzinfo=datetime.timezone.utc)
# ISO 6709 in decimal degrees, optionally with altitude and CRS: "+36.1126-115.1767+610.000/".
_ISO6709 = re.compile(r"([+-]\d{2}(?:\.\d+)?)([+-]\d{3}(?:\.\d+)?)(?:[+-]\d+(?:\.\d+)?)?(?:CRS[^/]*)?/?")
_LOCATION_TAGS = ("com.apple.quicktime.location.ISO6709", "location", "location-eng")


def _text(value):
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return "" if value is None else str(value)


def parse_exif_datetime(raw):
    """Parse an EXIF 'YYYY:MM:DD HH:MM:SS' value; None when unusable.

    Tolerates NUL/whitespace padding, trailing subseconds and hour 24 (the
    next day), all written by real cameras.
    """
    match = re.match(
        r"(\d{4}):(\d{1,2}):(\d{1,2})[\sT]+(\d{1,2}):(\d{1,2}):(\d{1,2})",
        _text(raw).strip(" \t\r\n\x00"),
    )
    if not match:
        return None
    year, month, day, hour, minute, second = map(int, match.groups())
    try:
        return datetime.datetime(year, month, day, hour, minute, second)
    except ValueError:
        if hour != 24:
            return None
    try:
        return datetime.datetime(year, month, day, 0, minute, second) + datetime.timedelta(days=1)
    except ValueError:
        return None


def _parse_creation_time(dt_str):
    """Parse ffmpeg's creation_time; None for epoch sentinels (unset clock)."""
    dt = datetime.datetime.fromisoformat(dt_str.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        return dt if dt >= _EPOCH_FLOOR.replace(tzinfo=None) else None
    if dt < _EPOCH_FLOOR:
        # 1970/1904 are what cameras with an unset clock write.
        return None
    try:
        # ffmpeg reports creation_time in UTC; convert to local time so video
        # filenames line up with the local-time EXIF stamps used for photos.
        return dt.astimezone()
    except (OSError, OverflowError):
        # Windows rejects pre-1970 local times; treat as no metadata.
        return None


def _parse_location(text):
    """Return (lat, lon) from an ISO 6709 string; None when absent or not a position."""
    match = _ISO6709.fullmatch(str(text).strip())
    if not match:
        return None
    lat, lon = float(match.group(1)), float(match.group(2))
    if abs(lat) > 90 or abs(lon) > 180 or (lat == 0 and lon == 0):
        return None
    return lat, lon


def _ffprobe(*args):
    # A file, not a pipe: some scoop shims leave the real ffprobe running when they are
    # killed, and run() would then wait until that closes the pipe.
    with tempfile.TemporaryFile() as output:
        try:
            subprocess.run(
                ["ffprobe", *args], stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.DEVNULL,
                timeout=PROBE_TIMEOUT, check=True,
            )
        except subprocess.TimeoutExpired as e:
            raise TimeoutError(errno.ETIMEDOUT, f"no answer in {PROBE_TIMEOUT} seconds") from e
        output.seek(0)
        return output.read()


def _probe(file_path):
    """Return what ffprobe says about a file; raise OSError if it cannot run or does not answer."""
    try:
        return json.loads(_ffprobe("-v", "error", "-show_format", "-show_streams", "-of", "json", file_path))
    except ValueError as e:
        # ffprobe exits with 0 even when it cannot write its output.
        raise OSError(errno.EIO, "its output is incomplete; is the disk with the temporary folder full?") from e
    except subprocess.CalledProcessError:
        # Blame the file only if ffprobe works: a scoop shim whose program is gone starts, then fails.
        try:
            _ffprobe("-version")
        except subprocess.CalledProcessError as e:
            raise OSError(errno.EIO, "it fails for every file; reinstall ffmpeg") from e
        raise


def get_video_info(file_path):
    """Return (creation_datetime or None, (lat, lon) or None) from a single probe; raise if ffprobe fails."""
    probe = _probe(file_path)
    tag_sources = [stream.get("tags") or {} for stream in probe.get("streams", [])]
    # Some containers put creation_time only on the format.
    tag_sources.append((probe.get("format") or {}).get("tags") or {})
    locations = (_parse_location(tags.get(key, "")) for key in _LOCATION_TAGS for tags in tag_sources)
    return _first_creation_time(tag_sources, file_path), next(filter(None, locations), None)


def _first_creation_time(tag_sources, file_path):
    for tags in tag_sources:
        dt_str = tags.get("creation_time")
        if not dt_str:
            continue
        try:
            dt = _parse_creation_time(dt_str)
        except ValueError:
            # Some cameras write 0000-00-00: try the next source.
            logging.warning(f"    Ignoring unparsable creation_time {dt_str!r} for {file_path}")
            continue
        if dt is not None:
            return dt
    return None


def _camera(exif):
    make = _text(exif.get(0x010F)).strip()    # Make
    model = _text(exif.get(0x0110)).strip()   # Model
    return f" {make.replace(' ', '_')}_{model.replace(' ', '_')}" if make and model else ""


def get_image_exif_datetime(file_path, verbose):
    """Return the new name without extension; None without a capture time. Raise OSError if unreadable."""
    dt_obj, camera = organize.read_exif(file_path, _camera)
    if dt_obj is None:
        if verbose:
            logging.warning(f"    Cannot find capture time in EXIF for {file_path}")
        return None
    return dt_obj.strftime(DATE_FORMAT) + (camera or "")


def _local_datetime(timestamp):
    try:
        return datetime.datetime.fromtimestamp(timestamp)
    except (OSError, OverflowError, ValueError):
        # Windows rejects pre-1970 local timestamps; clamp instead of skipping.
        return datetime.datetime(1970, 1, 1)


def get_file_fallback_time(file_path):
    mtime = _local_datetime(os.path.getmtime(file_path))
    ctime = _local_datetime(os.path.getctime(file_path))
    return min(ctime, mtime).strftime(DATE_FORMAT)


# Windows rejects these in names; ':' is worse: "name:stream" silently writes
# the data into an NTFS alternate data stream instead of a visible file.
_WINDOWS_INVALID = re.compile(r'[<>:"|?*\x00-\x1f]')


def sanitize_filename(new_name):
    new_name = new_name.replace("\x00", "")
    new_name = _WINDOWS_INVALID.sub("_", new_name)
    # Both separators: an EXIF model like "\..\..\x" would escape the renamed folder.
    new_name = new_name.replace("/", "_").replace("\\", "_")
    new_name = new_name.replace("Canon_Canon_", "Canon_")
    new_name = new_name.replace("OnePlus_ONEPLUS_", "OnePlus_")
    new_name = new_name.replace("OLYMPUS_CORPORATION_", "OLYMPUS_")
    new_name = new_name.replace("CASIO_COMPUTER_CO.,LTD_", "CASIO_")
    new_name = new_name.replace("CASIO_COMPUTER_CO.,LTD._", "CASIO_")
    new_name = new_name.replace("PENTAX_Corporation_PENTAX_", "PENTAX_")
    new_name = new_name.replace("NIKON_CORPORATION_NIKON_", "NIKON_")
    return new_name


def scan_dir(directory, verbose):
    if os.path.normcase(os.path.basename(os.path.abspath(directory))) == os.path.normcase("renamed"):
        # -p may point at our own output; never nest renamed/renamed.
        logging.info(f"Skipping renamer output directory {directory}.")
        return 0
    file_list = [
        f
        for f in os.listdir(directory)
        if not f.startswith(".")
        # Not isfile(): if the system cannot tell, reading must fail, not skip it.
        and not os.path.isdir(os.path.join(directory, f))
        and os.path.splitext(f)[1].lower() in ALL_EXTENSIONS
    ]
    if not file_list:
        return 0

    output_path = os.path.join(directory, "renamed")
    os.makedirs(output_path, exist_ok=True)

    max_workers = min(os.cpu_count() or 1, 8)
    count = 0
    skipped = 0
    errors = 0
    next_suffix = {}

    def _extract_metadata(file):
        """Extract new name from metadata; runs in thread pool.

        A file that cannot be read raises and stays in place: its file time is not its capture time.
        """
        _, extension = os.path.splitext(file)
        source_path = os.path.join(directory, file)
        new_name = None
        if extension.lower() in VIDEO_EXTENSIONS:
            creation_time = organize.read_video_info(source_path)[0]
            if creation_time:
                new_name = creation_time.strftime(DATE_FORMAT)
        elif extension.lower() in IMAGE_EXTENSIONS:
            new_name = get_image_exif_datetime(source_path, verbose)
        if new_name:
            new_name = sanitize_filename(new_name)
        else:
            if verbose:
                logging.warning(
                    f"    [{file}] Cannot get creation time from exif. "
                    "Using file modification/creation time..."
                )
            new_name = get_file_fallback_time(source_path)
        return file, new_name, extension

    # Phase 1: extract metadata in parallel
    metadata_results = []
    with logging_redirect_tqdm(), ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {executor.submit(_extract_metadata, f): f for f in file_list}
        with tqdm(
            total=len(file_list),
            desc="Processing",
            ascii=True,
            unit="file",
            dynamic_ncols=True,
            bar_format="{l_bar}{bar}| {n_fmt}/{total_fmt}",
        ) as pbar:
            for future in as_completed(futures):
                try:
                    metadata_results.append(future.result())
                except Exception as e:
                    errors += 1
                    logging.error(f"    Error processing {futures[future]}: {e}")
                finally:
                    pbar.update(1)

    # Phase 2: rename sequentially to avoid TOCTOU races. Sort by original
    # name so files sharing a timestamp get their -N suffixes in a stable
    # order instead of thread-completion order.
    for file, new_name, extension in sorted(metadata_results):
        new_file = new_name + extension
        if file == new_file:
            skipped += 1
            continue
        key = (new_name, extension)
        dup_count = next_suffix.get(key, 0)
        source_path = os.path.join(directory, file)
        dst = None
        while True:
            suffix = "" if dup_count == 0 else f"-{dup_count}"
            candidate = os.path.join(output_path, f"{new_name}{suffix}{extension}")
            try:
                # Reserve the name atomically: an exists() check loses the race
                # against another run, and the move would then overwrite it.
                fd = os.open(candidate, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                dup_count += 1
                continue
            except OSError as e:
                logging.error(f"    Cannot reserve {os.path.basename(candidate)}: {e}")
                errors += 1
                break
            os.close(fd)
            dst = candidate
            break
        if dst is None:
            continue
        next_suffix[key] = dup_count + 1
        try:
            organize.move_reserved(source_path, dst)
        except OSError as e:
            logging.error(f"    Error renaming {file} to {os.path.basename(dst)}: {e}")
            errors += 1
            continue
        # Log each move as it happens: the log is the only record of the
        # original names if the run is interrupted.
        logging.info(f"    {source_path} => {os.path.basename(dst)}")
        count += 1

    if not count:
        logging.info("\nNo files needed renaming in this directory.")
    logging.info(
        f"\nFinished processing {directory}. Renamed: {count}, Skipped: {skipped}, Errors: {errors}"
    )
    return errors


def _gap_hours(value):
    try:
        hours = float(value)
        datetime.timedelta(hours=hours)  # rejects nan, inf and out-of-range values
    except (ValueError, OverflowError):
        raise argparse.ArgumentTypeError(f"invalid number of hours: {value!r}")
    if hours < 0:
        raise argparse.ArgumentTypeError("must not be negative")
    return hours


def main():
    parser = argparse.ArgumentParser(
        description="Rename image and video files based on EXIF/metadata creation time."
    )
    parser.add_argument("-p", "--path", required=True, help="Directory path to scan for files.")
    parser.add_argument("-v", "--verbose", action="store_true",
                        help="Also warn about files without a capture time.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--organize", action="store_true",
                      help="Skip renaming and organize the renamed/ results into month and trip folders "
                           "(dry run by default).")
    mode.add_argument("--reorganize", action="store_true",
                      help="Like --organize, but also regroup files that earlier runs organized, "
                           "according to the organize_*.log files.")
    parser.add_argument("--apply", action="store_true",
                        help="With --organize or --reorganize: actually move files; "
                             "without it only the plan is printed.")
    parser.add_argument("--gap-hours", type=_gap_hours, default=None,
                        help="Max hours without photos inside one trip (default 72, or 24 when the home "
                             "or location is unknown; requires --organize or --reorganize).")
    args = parser.parse_args()
    organizing = args.organize or args.reorganize
    if args.apply and not organizing:
        # Without this, "--apply" alone would run the rename instead.
        parser.error("--apply requires --organize or --reorganize")
    if args.gap_hours is not None and not organizing:
        parser.error("--gap-hours requires --organize or --reorganize")

    path = args.path
    verbose = args.verbose

    if not os.path.isdir(path):
        print(f"Error: Path '{path}' is not a valid directory.")
        sys.exit(1)

    current_ts = datetime.datetime.now().strftime("%Y%m%d%H%M%S")
    log_file_name = f"organize_{current_ts}.log" if organizing else f"rename_{current_ts}.log"

    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    handlers = [logging.StreamHandler(sys.stdout)]
    log_file_path = None
    # Use the first writable folder. Older versions logged to the script
    # directory or cwd, so --reorganize reads all three.
    log_dirs = (LOG_DIR, os.path.dirname(__file__) or ".", os.getcwd())
    for log_dir in log_dirs:
        candidate = os.path.join(log_dir, log_file_name)
        try:
            os.makedirs(log_dir, exist_ok=True)
            handler = logging.FileHandler(candidate, encoding="utf-8")
        except OSError:
            continue
        handlers.insert(0, handler)
        log_file_path = candidate
        break
    logging.basicConfig(
        # -v turns on the extra warnings in the code; DEBUG here would also
        # dump Pillow's per-tag EXIF output into the log.
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=handlers,
        force=True,
    )

    logging.info(f"Starting scan in directory: {path}")
    logging.info(f"Log file: {log_file_path or 'console only'}")

    register_heif_opener()

    if organizing:
        logged = None
        if args.reorganize:
            logged = organize.logged_files(log_dirs)
            logging.info(f"The logs record {sum(map(len, logged.values()))} organized files.")
        if organize.walk_and_organize(path, args.gap_hours, args.apply, logged=logged):
            sys.exit(1)
        return

    if os.path.normcase(os.path.basename(os.path.abspath(path))) == os.path.normcase("renamed"):
        # The whole tree is our output; renaming it again only nests folders.
        logging.info(f"{path} is a renamer output directory; nothing to rename.")
        return

    errors = 0

    def _walk_error(error):
        nonlocal errors
        errors += 1
        logging.error(f"Error scanning {getattr(error, 'filename', '')}: {error}")

    for root, dirs, files in os.walk(path, topdown=True, onerror=_walk_error):
        # Skip this tool's output and hidden app caches (.photo_cull, .thumbnails).
        hidden = [d for d in dirs if d.startswith('.')]
        if hidden:
            logging.info(f"Skipping hidden directories in {root}: {', '.join(hidden)}")
        dirs[:] = [
            d for d in dirs
            if os.path.normcase(d) != os.path.normcase("renamed") and not d.startswith('.')
        ]
        logging.info(f"Scanning {root}...")
        try:
            errors += scan_dir(root, verbose)
        except OSError as e:
            errors += 1
            logging.error(f"Error scanning {root}: {e}")
        else:
            logging.info(f"Finished scanning {root}.")
        logging.info("")

    logging.info("Scan complete.")
    if errors:
        sys.exit(1)


if __name__ == "__main__":
    main()

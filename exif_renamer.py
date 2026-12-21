import argparse
import datetime
import logging
import os
import shutil
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed

import ffmpeg
import organize
from PIL import ExifTags, Image
from pillow_heif import register_heif_opener
from tqdm import tqdm
from tqdm.contrib.logging import logging_redirect_tqdm

IMAGE_EXTENSIONS = frozenset({".jpg", ".jpeg", ".heic", ".cr2", ".png"})
VIDEO_EXTENSIONS = frozenset({".mp4", ".mov"})
ALL_EXTENSIONS = IMAGE_EXTENSIONS | VIDEO_EXTENSIONS

DATE_FORMAT = "%Y-%m-%d %H.%M.%S"


def _parse_creation_time(dt_str):
    dt = datetime.datetime.fromisoformat(dt_str.replace("Z", "+00:00"))
    if dt.tzinfo is not None:
        # ffmpeg reports creation_time in UTC; convert to local time so video
        # filenames line up with the local-time EXIF stamps used for photos.
        dt = dt.astimezone()
    return dt


def get_video_creation_time(file_path):
    try:
        streams = ffmpeg.probe(file_path)["streams"]
    except Exception:
        return None
    for stream in streams:
        dt_str = (stream.get("tags") or {}).get("creation_time")
        if not dt_str:
            continue
        try:
            return _parse_creation_time(dt_str)
        except ValueError:
            # Some cameras write 0000-00-00: try the next stream.
            logging.warning(f"    Ignoring unparsable creation_time {dt_str!r} for {file_path}")
    return None


def get_image_exif_datetime(file_path, verbose):
    try:
        with Image.open(file_path) as img:
            exif = img.getexif()
            try:
                exif_ifd = exif.get_ifd(ExifTags.IFD.Exif)
            except Exception:
                exif_ifd = {}
            # Prefer DateTimeOriginal (the capture time); DateTime (0x0132) is
            # the file change time and moves whenever the image is re-saved.
            dt_str = exif_ifd.get(0x9003) or exif.get(0x0132)
            if dt_str:
                # EXIF strings can carry trailing null bytes or whitespace;
                # strip so strptime does not throw and silently drop the
                # file to the file-time fallback.
                dt_str = dt_str.strip().strip("\x00")
            make = exif.get(0x010F)    # Make
            model = exif.get(0x0110)   # Model

            if dt_str:
                dt_obj = datetime.datetime.strptime(dt_str, "%Y:%m:%d %H:%M:%S")
                new_name = dt_obj.strftime(DATE_FORMAT)
            else:
                if verbose:
                    logging.warning(f"    Cannot find capture time in EXIF for {file_path}")
                new_name = None

            if new_name and make and model:
                make = make.replace(" ", "_")
                model = model.replace(" ", "_")
                new_name += f" {make}_{model}"
            return new_name
    except Exception as e:
        logging.warning(f"    Error reading EXIF from {file_path}: {e}")
        return None


def get_file_fallback_time(file_path):
    mtime = datetime.datetime.fromtimestamp(os.path.getmtime(file_path))
    ctime = datetime.datetime.fromtimestamp(os.path.getctime(file_path))
    return min(ctime, mtime).strftime(DATE_FORMAT)


def sanitize_filename(new_name):
    new_name = new_name.replace("\x00", "")
    # Both separators: an EXIF model like "\..\..\x" would escape the renamed folder.
    new_name = new_name.replace("/", "_").replace("\\", "_")
    new_name = new_name.replace("Canon_Canon_", "Canon_")
    new_name = new_name.replace("OnePlus_ONEPLUS_", "OnePlus_")
    new_name = new_name.replace("OLYMPUS_CORPORATION_", "OLYMPUS_")
    new_name = new_name.replace("CASIO_COMPUTER_CO.,LTD__", "CASIO_")
    new_name = new_name.replace("PENTAX_Corporation_PENTAX_", "PENTAX_")
    new_name = new_name.replace("NIKON_CORPORATION_NIKON_", "NIKON_")
    return new_name


def scan_dir(directory, verbose):
    file_list = [
        f
        for f in os.listdir(directory)
        if os.path.isfile(os.path.join(directory, f))
        and os.path.splitext(f)[1].lower() in ALL_EXTENSIONS
    ]
    if not file_list:
        return

    output_path = os.path.join(directory, "renamed")
    os.makedirs(output_path, exist_ok=True)

    max_workers = min(os.cpu_count() or 1, 8)
    count = 0
    skipped = 0
    next_suffix = {}

    def _extract_metadata(file):
        """Extract new name from metadata; runs in thread pool."""
        _, extension = os.path.splitext(file)
        source_path = os.path.join(directory, file)
        new_name = None
        if extension.lower() in VIDEO_EXTENSIONS:
            creation_time = get_video_creation_time(source_path)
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
                    skipped += 1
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
        while True:
            suffix = "" if dup_count == 0 else f"-{dup_count}"
            dst = os.path.join(output_path, f"{new_name}{suffix}{extension}")
            if not os.path.exists(dst):
                break
            dup_count += 1
        next_suffix[key] = dup_count + 1
        source_path = os.path.join(directory, file)
        try:
            shutil.move(source_path, dst)
        except OSError as e:
            logging.error(f"    Error renaming {file} to {os.path.basename(dst)}: {e}")
            skipped += 1
            continue
        # Log each move as it happens: the log is the only record of the
        # original names if the run is interrupted.
        logging.info(f"    {source_path} => {os.path.basename(dst)}")
        count += 1

    if not count:
        logging.info("\nNo files needed renaming in this directory.")
    logging.info(f"\nFinished processing {directory}. Renamed: {count}, Skipped/Errors: {skipped}")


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
    parser.add_argument("--organize", action="store_true",
                        help="Skip renaming and organize the renamed/ results into trip folders (dry run by default).")
    parser.add_argument("--apply", action="store_true",
                        help="With --organize: actually move files; without it only the plan is printed.")
    parser.add_argument("--gap-hours", type=_gap_hours, default=24.0,
                        help="Max hours between photos in the same trip (default 24).")
    args = parser.parse_args()
    if args.apply and not args.organize:
        # Without this, "--apply" alone would run the rename instead.
        parser.error("--apply requires --organize")

    path = args.path
    verbose = args.verbose

    if not os.path.isdir(path):
        print(f"Error: Path '{path}' is not a valid directory.")
        sys.exit(1)

    current_ts = datetime.datetime.now().strftime("%Y%m%d%H%M%S")
    log_file_name = f"organize_{current_ts}.log" if args.organize else f"rename_{current_ts}.log"
    log_file_path = os.path.join(os.path.dirname(__file__) or '.', log_file_name)

    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    logging.basicConfig(
        # -v turns on the extra warnings in the code; DEBUG here would also
        # dump Pillow's per-tag EXIF output into the log.
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=[
            logging.FileHandler(log_file_path, encoding="utf-8"),
            logging.StreamHandler(sys.stdout),
        ],
        force=True,
    )

    logging.info(f"Starting scan in directory: {path}")
    logging.info(f"Log file: {log_file_path}")

    register_heif_opener()

    if args.organize:
        if organize.walk_and_organize(path, args.gap_hours, args.apply):
            sys.exit(1)
        return

    errors = 0
    for root, dirs, files in os.walk(path, topdown=True):
        # Skip this tool's output and hidden app caches (.photo_cull, .thumbnails).
        hidden = [d for d in dirs if d.startswith('.')]
        if hidden:
            logging.info(f"Skipping hidden directories in {root}: {', '.join(hidden)}")
        dirs[:] = [d for d in dirs if d != 'renamed' and not d.startswith('.')]
        logging.info(f"Scanning {root}...")
        try:
            scan_dir(root, verbose)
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

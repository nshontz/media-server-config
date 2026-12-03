#!/usr/bin/env python3
"""
Large MP4 Shrinker for Jellyfin Library
========================================

Finds the biggest .mp4 files in the Jellyfin library that aren't already on
an efficient codec, re-encodes each to HEVC (H.265), and -- only if the
re-encode succeeds and is actually smaller -- backs up the original to
/mnt/media-library/_original_mp4/<same relative path> and puts the new
encode in its place. Same "never delete, always back up" pattern as
convert_mkv_library.sh/_original_mkv/.

Defaults to hardware encoding via VAAPI (hevc_vaapi, /dev/dri/renderD128),
since this box is a weak 4-core Alder Lake-N and software HEVC encoding is
slow at library scale. --encoder software falls back to libx265, which
compresses better at the same visual quality but is much slower here.

The re-encode is written to a hidden temp file alongside the original
first. Nothing about the original is touched unless the temp file finishes
successfully and ends up smaller.

Usage:
    ./shrink_large_mp4s.py --dry-run             # preview top 5 candidates
    ./shrink_large_mp4s.py                        # actually re-encode them
    ./shrink_large_mp4s.py --top 10 --qp 26
    ./shrink_large_mp4s.py --encoder software --crf 23
"""

import argparse
import fcntl
import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional

LIBRARY_DIR = Path("/mnt/media-library")
ORIGINALS_MKV_DIR = LIBRARY_DIR / "_original_mkv"
ORIGINALS_MP4_DIR = LIBRARY_DIR / "_original_mp4"
RECYCLE_DIR = LIBRARY_DIR / "$RECYCLE.BIN"
SCRIPT_DIR = Path(__file__).resolve().parent.parent
LOG_DIR = SCRIPT_DIR / "logs"

VIDEO_EXTENSIONS = {".mp4"}
EFFICIENT_CODECS = {"hevc", "av1", "vp9"}

# Audio codecs that are already compatible with Jellyfin direct play on iOS and web.
# Everything else (dts, truehd, flac, pcm_*, mlp, etc.) gets transcoded to AAC.
PASSTHROUGH_AUDIO_CODECS = {"aac", "ac3", "eac3"}

# AAC bitrate for transcoded audio: 192k for mono/stereo, 64k per channel above
# that (5.1 -> 384k, 7.1 -> 512k), capped so 7.1+ doesn't go past 512k.
STEREO_AAC_BITRATE_KBPS = 192
PER_CHANNEL_AAC_BITRATE_KBPS = 64
MAX_AAC_BITRATE_KBPS = 512

LOCK_PATH = Path("/tmp/shrink_large_mp4s.lock")

DEFAULT_TOP = 5
DEFAULT_VAAPI_DEVICE = "/dev/dri/renderD128"
DEFAULT_VAAPI_QP = 25
DEFAULT_X265_CRF = 23
DEFAULT_X265_PRESET = "medium"


class Logger:
    """Writes timestamped lines to both stdout and a log file, like convert_mkv_library.sh."""

    def __init__(self, log_path: Path) -> None:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        self.log_path = log_path
        self.handle = log_path.open("a", encoding="utf-8")
        return None

    def write(self, message: str, level: str = "INFO") -> None:
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        line = f"[{timestamp}] [{level}] {message}"
        print(line)
        self.handle.write(line + "\n")
        self.handle.flush()
        return None

    def close(self) -> None:
        self.handle.close()
        return None


@dataclass
class AudioStream:
    codec: str
    channels: int

    @property
    def passthrough(self) -> bool:
        return self.codec in PASSTHROUGH_AUDIO_CODECS

    @property
    def aac_bitrate_kbps(self) -> int:
        if self.channels <= 2:
            return STEREO_AAC_BITRATE_KBPS
        return min(self.channels * PER_CHANNEL_AAC_BITRATE_KBPS, MAX_AAC_BITRATE_KBPS)

    @property
    def label(self) -> str:
        if self.passthrough:
            return f"{self.codec}/{self.channels}ch (copy)"
        return f"{self.codec}/{self.channels}ch (-> aac {self.aac_bitrate_kbps}k)"


@dataclass
class Candidate:
    path: Path
    size_bytes: int
    codec: str
    audio_streams: list[AudioStream]

    @property
    def size_gb(self) -> float:
        return self.size_bytes / (1024 ** 3)


def acquire_lock() -> object:
    # Lock lives on local disk, not under /mnt/media-library -- that's a
    # FUSE/NTFS mount and flock isn't reliable through FUSE.
    lock_file = LOCK_PATH.open("w")
    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print(f"Another instance is already running (lock: {LOCK_PATH}). Exiting.", file=sys.stderr)
        sys.exit(1)
    return lock_file


def find_video_files(library_dir: Path) -> list[Path]:
    exclude_names = {ORIGINALS_MKV_DIR.name, ORIGINALS_MP4_DIR.name, RECYCLE_DIR.name, "unknown"}
    files: list[Path] = []
    for root, dirs, filenames in os.walk(library_dir):
        dirs[:] = [d for d in dirs if d not in exclude_names]
        for filename in filenames:
            if Path(filename).suffix.lower() in VIDEO_EXTENSIONS:
                files.append(Path(root) / filename)
    return files


def probe_codec(path: Path) -> Optional[str]:
    cmd = [
        "ffprobe", "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "stream=codec_name",
        "-of", "default=noprint_wrappers=1:nokey=1",
        str(path),
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        return None
    if result.returncode != 0:
        return None
    codec = result.stdout.strip()
    return codec or None


def probe_audio_streams(path: Path) -> Optional[list[AudioStream]]:
    """Returns every audio stream in file order, or None if ffprobe fails."""
    cmd = [
        "ffprobe", "-v", "error",
        "-select_streams", "a",
        "-show_entries", "stream=codec_name,channels",
        "-of", "json",
        str(path),
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        return None
    if result.returncode != 0:
        return None
    streams = json.loads(result.stdout).get("streams", [])
    return [
        AudioStream(codec=stream.get("codec_name", "unknown"), channels=int(stream.get("channels", 2)))
        for stream in streams
    ]


def find_candidates(library_dir: Path, top: int, min_size_bytes: float,
                     logger: Logger) -> list[Candidate]:
    all_files = find_video_files(library_dir)
    sized = [(path, path.stat().st_size) for path in all_files]
    sized = [item for item in sized if item[1] >= min_size_bytes]
    sized.sort(key=lambda item: item[1], reverse=True)

    logger.write(f"Found {len(all_files)} .mp4 file(s); scanning by size for {top} re-encode candidate(s)...")

    candidates: list[Candidate] = []
    for path, size_bytes in sized:
        if len(candidates) >= top:
            break
        codec = probe_codec(path)
        rel_path = path.relative_to(library_dir)
        if codec is None:
            logger.write(f"  ffprobe failed, skipping: {rel_path}", level="WARN")
            continue
        if codec in EFFICIENT_CODECS:
            logger.write(f"  already efficient ({codec}), skipping: {rel_path}")
            continue
        audio_streams = probe_audio_streams(path)
        if audio_streams is None:
            logger.write(f"  ffprobe (audio) failed, skipping: {rel_path}", level="WARN")
            continue
        candidates.append(Candidate(path, size_bytes, codec, audio_streams))

    return candidates


def build_audio_args(audio_streams: list[AudioStream]) -> list[str]:
    # Decided per stream: pass through AAC/AC3/EAC3 unchanged; transcode anything
    # else (DTS, TrueHD, FLAC, PCM, etc.) to AAC so Jellyfin web and Apple clients
    # can direct play the audio without the server transcoding on the fly.
    audio_args: list[str] = []
    for index, stream in enumerate(audio_streams):
        if stream.passthrough:
            audio_args += [f"-c:a:{index}", "copy"]
        else:
            audio_args += [f"-c:a:{index}", "aac", f"-b:a:{index}", f"{stream.aac_bitrate_kbps}k"]
    return audio_args


def build_ffmpeg_cmd(input_path: Path, output_path: Path, encoder: str,
                      vaapi_device: str, qp: int, crf: int, preset: str,
                      audio_streams: list[AudioStream]) -> list[str]:
    common = ["ffmpeg", "-hide_banner", "-loglevel", "warning", "-y"]

    audio_args = build_audio_args(audio_streams)

    # Apple players (AVPlayer on tvOS/iOS, Safari) only direct play HEVC in MP4
    # when it's tagged hvc1. ffmpeg defaults to hev1.
    video_tag_args = ["-tag:v", "hvc1"]

    # Subtitle streams are dropped intentionally. PGS/image-based subs (common in
    # Blu-ray rips) are not supported in MP4 containers and would be silently mangled
    # by -c:s copy. The MKV originals are preserved in _original_mp4/, so subtitles
    # can be extracted separately as .srt files if needed.
    subtitle_args = ["-sn"]

    if encoder == "vaapi":
        return common + [
            "-vaapi_device", vaapi_device,
            "-i", str(input_path),
            "-map", "0:v:0", "-map", "0:a?",
            "-map_metadata", "0",
            "-vf", "format=nv12,hwupload",
            "-c:v", "hevc_vaapi",
            "-qp", str(qp),
        ] + video_tag_args + audio_args + subtitle_args + [
            "-movflags", "+faststart",
            str(output_path),
        ]

    return common + [
        "-i", str(input_path),
        "-map", "0:v:0", "-map", "0:a?",
        "-map_metadata", "0",
        "-c:v", "libx265",
        "-preset", preset,
        "-crf", str(crf),
    ] + video_tag_args + audio_args + subtitle_args + [
        "-movflags", "+faststart",
        str(output_path),
    ]


def shrink_one(candidate: Candidate, library_dir: Path, originals_mp4_dir: Path, encoder: str,
                vaapi_device: str, qp: int, crf: int, preset: str, logger: Logger) -> str:
    """Returns one of: "shrunk", "not_smaller", "failed"."""
    path = candidate.path
    rel_path = path.relative_to(library_dir)
    tmp_output = path.with_name(f".{path.stem}.shrink_tmp.mp4")
    if tmp_output.exists():
        tmp_output.unlink()

    cmd = build_ffmpeg_cmd(path, tmp_output, encoder, vaapi_device, qp, crf, preset,
                           candidate.audio_streams)

    start_time = datetime.now()
    result = subprocess.run(cmd, capture_output=True, text=True)
    duration = int((datetime.now() - start_time).total_seconds())

    if result.stderr.strip():
        for line in result.stderr.strip().splitlines():
            logger.write(f"    ffmpeg: {line}")

    if result.returncode != 0 or not tmp_output.exists():
        logger.write(f"  Re-encode failed (exit {result.returncode}) after {duration}s: {rel_path}", level="ERROR")
        if tmp_output.exists():
            tmp_output.unlink()
        return "failed"

    new_size = tmp_output.stat().st_size
    if new_size >= candidate.size_bytes:
        logger.write(
            f"  Re-encode not smaller ({new_size / (1024**3):.2f} GB >= "
            f"{candidate.size_gb:.2f} GB), discarding: {rel_path}", level="WARN")
        tmp_output.unlink()
        return "not_smaller"

    backup_dest = originals_mp4_dir / rel_path
    if backup_dest.exists():
        logger.write(f"  Backup already exists, skipping to avoid overwrite: {backup_dest}", level="WARN")
        tmp_output.unlink()
        return "failed"

    backup_dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(path), str(backup_dest))
    shutil.move(str(tmp_output), str(path))

    saved_gb = candidate.size_gb - new_size / (1024 ** 3)
    pct = 100 * saved_gb / candidate.size_gb
    logger.write(
        f"  Done in {duration}s: {candidate.size_gb:.2f} GB -> {new_size / (1024**3):.2f} GB "
        f"(saved {saved_gb:.2f} GB, {pct:.0f}%). Original backed up to "
        f"_original_mp4/{rel_path}"
    )
    return "shrunk"


def check_prerequisites(encoder: str, vaapi_device: str) -> None:
    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        print("ffmpeg/ffprobe not found on PATH.", file=sys.stderr)
        sys.exit(1)
    if encoder == "vaapi" and not Path(vaapi_device).exists():
        print(
            f"VAAPI device not found: {vaapi_device}\n"
            "Check that the GPU is present and that this user is in the "
            "'render' group (sudo usermod -aG render $USER, then log back in).",
            file=sys.stderr,
        )
        sys.exit(1)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Re-encode the largest non-efficient .mp4 files in the Jellyfin "
                     "library to HEVC, backing up each original before replacing it."
    )
    parser.add_argument("--top", type=int, default=DEFAULT_TOP,
                         help=f"Number of re-encode candidates to process (default: {DEFAULT_TOP})")
    parser.add_argument("--min-size-gb", type=float, default=0.0,
                         help="Only consider files at least this many GB (default: 0, no floor)")
    parser.add_argument("--library-dir", default=str(LIBRARY_DIR),
                         help=f"Library directory to scan (default: {LIBRARY_DIR})")
    parser.add_argument("--encoder", choices=["vaapi", "software"], default="vaapi",
                         help="vaapi = hardware hevc_vaapi (fast, default); "
                              "software = libx265 (slower, better compression)")
    parser.add_argument("--vaapi-device", default=DEFAULT_VAAPI_DEVICE,
                         help=f"VAAPI render device (default: {DEFAULT_VAAPI_DEVICE})")
    parser.add_argument("--qp", type=int, default=DEFAULT_VAAPI_QP,
                         help=f"hevc_vaapi constant QP, lower = better quality/larger "
                              f"(default: {DEFAULT_VAAPI_QP})")
    parser.add_argument("--crf", type=int, default=DEFAULT_X265_CRF,
                         help=f"libx265 CRF, lower = better quality/larger (default: {DEFAULT_X265_CRF})")
    parser.add_argument("--preset", default=DEFAULT_X265_PRESET,
                         help=f"libx265 preset (default: {DEFAULT_X265_PRESET})")
    parser.add_argument("--dry-run", action="store_true",
                         help="Show which files would be re-encoded without encoding anything")
    arguments = parser.parse_args()

    library_dir = Path(arguments.library_dir).resolve()
    if not library_dir.is_dir():
        print(f"Library directory not found: {library_dir}", file=sys.stderr)
        return 1

    check_prerequisites(arguments.encoder, arguments.vaapi_device)

    lock_file = acquire_lock()

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    logger = Logger(LOG_DIR / f"shrink_large_mp4s_{timestamp}.log")

    logger.write("==========================================")
    logger.write("Large MP4 Shrinker for Jellyfin Library")
    logger.write("==========================================")
    logger.write(f"Library dir: {library_dir}")
    logger.write(f"Top N:       {arguments.top}")
    logger.write(f"Min size:    {arguments.min_size_gb} GB")
    logger.write(f"Encoder:     {arguments.encoder}"
                 + (f" ({arguments.vaapi_device}, qp={arguments.qp})" if arguments.encoder == "vaapi"
                    else f" (crf={arguments.crf}, preset={arguments.preset})"))
    logger.write(f"Dry run:     {arguments.dry_run}")
    logger.write("")

    min_size_bytes = arguments.min_size_gb * (1024 ** 3)
    candidates = find_candidates(library_dir, arguments.top, min_size_bytes, logger)

    if not candidates:
        logger.write("")
        logger.write("No re-encode candidates found.")
        logger.close()
        return 0

    logger.write("")
    logger.write(f"{len(candidates)} candidate(s) to re-encode:")
    for candidate in candidates:
        rel_path = candidate.path.relative_to(library_dir)
        audio_label = ", ".join(stream.label for stream in candidate.audio_streams) or "none"
        logger.write(
            f"  {candidate.size_gb:>7.2f} GB  video={candidate.codec:<6} "
            f"audio=[{audio_label}]  {rel_path}"
        )
    logger.write("")

    if arguments.dry_run:
        logger.write("[DRY RUN] No files were modified.")
        logger.close()
        return 0

    originals_mp4_dir = library_dir / "_original_mp4"

    shrunk = 0
    not_smaller = 0
    failed = 0
    total_saved_gb = 0.0

    for index, candidate in enumerate(candidates, start=1):
        rel_path = candidate.path.relative_to(library_dir)
        logger.write("------------------------------------------")
        logger.write(f"[{index}/{len(candidates)}] {rel_path} ({candidate.size_gb:.2f} GB, {candidate.codec})")

        original_size_gb = candidate.size_gb
        outcome = shrink_one(candidate, library_dir, originals_mp4_dir, arguments.encoder,
                              arguments.vaapi_device, arguments.qp, arguments.crf,
                              arguments.preset, logger)
        if outcome == "shrunk":
            shrunk += 1
            new_size_gb = candidate.path.stat().st_size / (1024 ** 3)
            total_saved_gb += original_size_gb - new_size_gb
        elif outcome == "not_smaller":
            not_smaller += 1
        else:
            failed += 1

    logger.write("")
    logger.write("==========================================")
    logger.write("SUMMARY")
    logger.write("==========================================")
    logger.write(f"Shrunk:      {shrunk}")
    logger.write(f"Not smaller: {not_smaller}")
    logger.write(f"Failed:      {failed}")
    logger.write(f"Total saved: {total_saved_gb:.2f} GB")
    logger.write(f"Log:         {logger.log_path}")
    logger.close()

    return 1 if failed > 0 else 0


if __name__ == "__main__":
    sys.exit(main())

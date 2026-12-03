#!/bin/bash
#
# MKV to MP4 Library Converter for Jellyfin
# ==========================================
#
# Recursively finds all MKV files under /mnt/media-library, converts each
# to MP4 using ffmpeg stream copy (fast remux, no re-encoding), and moves
# the original MKV to /mnt/media-library/_original_mkv/ preserving the
# relative folder structure.
#
# The _original_mkv/ backup folder and $RECYCLE.BIN/ are automatically excluded from the search.
# Sample files are skipped automatically.
# MKV files that fail conversion are moved to _original_mkv/_failed/ (preserving
# relative path) so they don't get retried -- and re-fail -- on every run.
#
# Usage:
#   ./scripts/convert_mkv_library.sh [options]
#
# Options:
#   -d, --dry-run       Show what would be done without processing
#   -r, --re-encode     Use HandBrakeCLI to re-encode instead of ffmpeg remux
#   -p, --preset P      HandBrake preset (default: "Fast 1080p30", only with -r)
#   -q, --quality N     HandBrake RF quality value (default: 20, only with -r)
#   -m, --max-files N   Max MKV files to process this run (default: 50, 0 = unlimited)
#   -h, --help          Show this help
#
# Requirements:
#   ffmpeg (default):    sudo apt install ffmpeg
#   HandBrakeCLI (-r):   sudo apt install handbrake-cli

set -uo pipefail

# Prevent overlapping runs (e.g. a slow library scan still running when the
# next cron trigger fires). Lock lives on local disk, not under
# /mnt/media-library -- that's a FUSE/NTFS mount and flock isn't reliable
# through FUSE.
LOCK_FILE="/tmp/convert_mkv_library.lock"
exec 200>"$LOCK_FILE"
if ! flock -n 200; then
    echo "$(date +"%Y-%m-%d %H:%M:%S") Another instance is already running (lock: $LOCK_FILE). Exiting." >&2
    exit 1
fi

LIBRARY_DIR="/mnt/media-library"
ORIGINALS_DIR="$LIBRARY_DIR/_original_mkv"
FAILED_DIR="$ORIGINALS_DIR/_failed"
RECYCLE_DIR="$LIBRARY_DIR/\$RECYCLE.BIN"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LOG_DIR="$SCRIPT_DIR/logs"
TIMESTAMP=$(date +"%Y%m%d_%H%M%S")
LOG_FILE="$LOG_DIR/mkv_library_convert_${TIMESTAMP}.log"
FAILURES_LOG="$LOG_DIR/failures.log"

DRY_RUN=false
RE_ENCODE=false
PRESET="Fast 1080p30"
QUALITY=20
MAX_FILES=50

CONVERTED=0
FAILED=0
SKIPPED=0

# Colors
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m'

log() {
    local level="$1"
    local message="$2"
    local timestamp
    timestamp=$(date +"%Y-%m-%d %H:%M:%S")
    echo "[$timestamp] [$level] $message" >> "$LOG_FILE"
    case "$level" in
        INFO)    echo -e "${BLUE}[INFO]${NC} $message" ;;
        WARN)    echo -e "${YELLOW}[WARN]${NC} $message" ;;
        ERROR)   echo -e "${RED}[ERROR]${NC} $message" ;;
        SUCCESS) echo -e "${GREEN}[SUCCESS]${NC} $message" ;;
        *)       echo "$message" ;;
    esac
}

show_help() {
    head -37 "$0" | grep -E "^#" | sed 's/^# \?//'
    exit 0
}

check_dependencies() {
    if [[ "$RE_ENCODE" == true ]]; then
        if ! command -v HandBrakeCLI &>/dev/null; then
            log "ERROR" "HandBrakeCLI not found. Install with: sudo apt install handbrake-cli"
            exit 1
        fi
        log "INFO" "Using HandBrakeCLI: $(which HandBrakeCLI)"
    else
        if ! command -v ffmpeg &>/dev/null; then
            log "ERROR" "ffmpeg not found. Install with: sudo apt install ffmpeg"
            exit 1
        fi
        log "INFO" "Using ffmpeg: $(which ffmpeg)"
    fi
}

# Convert a single MKV to MP4 in-place (same directory, .mkv -> .mp4)
convert_mkv() {
    local mkv_file="$1"
    local mp4_file="${mkv_file%.*}.mp4"

    if [[ -f "$mp4_file" ]]; then
        log "WARN" "Output already exists, skipping: ${mkv_file#$LIBRARY_DIR/}"
        ((SKIPPED++)) || true
        return 2
    fi

    local rel_in="${mkv_file#$LIBRARY_DIR/}"
    log "INFO" "  $rel_in"
    log "INFO" "  -> ${mp4_file#$LIBRARY_DIR/}"

    if [[ "$DRY_RUN" == true ]]; then
        log "INFO" "  [DRY RUN] skipped"
        return 0
    fi

    local start_time
    start_time=$(date +%s)

    local out_file
    out_file=$(mktemp "${TMPDIR:-/tmp}/convert_mkv_output.XXXXXX")

    if [[ "$RE_ENCODE" == true ]]; then
        HandBrakeCLI \
            --input "$mkv_file" \
            --output "$mp4_file" \
            --preset "$PRESET" \
            --quality "$QUALITY" \
            --optimize \
            < /dev/null > "$out_file" 2>&1
        local exit_code=$?
    else
        # Apple players (AVPlayer on tvOS/iOS, Safari) only direct play HEVC in
        # MP4 when it's tagged hvc1; ffmpeg defaults to hev1 on stream copy.
        # Only applied to HEVC -- forcing hvc1 on H.264 would break the file.
        local video_codec
        video_codec=$(ffprobe -v error -select_streams v:0 \
            -show_entries stream=codec_name \
            -of default=noprint_wrappers=1:nokey=1 "$mkv_file" < /dev/null)
        local video_tag_args=()
        if [[ "$video_codec" == "hevc" ]]; then
            video_tag_args=(-tag:v hvc1)
        fi

        # Fast remux: copy video and audio streams, no re-encoding.
        # Subtitle streams are dropped intentionally (-sn). PGS/image-based subs
        # (common in Blu-ray rips) are not supported in MP4 containers; -c copy
        # would silently mangle them. Original MKVs are preserved in _original_mkv/.
        ffmpeg -hide_banner -loglevel error \
            -i "$mkv_file" \
            -c:v copy \
            "${video_tag_args[@]}" \
            -c:a copy \
            -sn \
            -movflags +faststart \
            "$mp4_file" \
            < /dev/null > "$out_file" 2>&1
        local exit_code=$?
    fi

    cat "$out_file" >> "$LOG_FILE"

    local duration=$(( $(date +%s) - start_time ))

    if [[ $exit_code -eq 0 ]]; then
        log "SUCCESS" "  Done in ${duration}s"
        rm -f "$out_file"
        return 0
    else
        log "ERROR" "  Conversion failed (exit $exit_code)"

        # Surface the actual tool output (not just the exit code) on the
        # console and in the run log, and keep a running cross-run record
        # of failures so they don't require digging through full run logs.
        local reason
        reason=$(grep -v '^[[:space:]]*$' "$out_file" | tail -n 5)
        if [[ -n "$reason" ]]; then
            while IFS= read -r line; do
                log "ERROR" "    $line"
            done <<< "$reason"
        fi

        local reason_oneline
        reason_oneline=$(echo "$reason" | tr '\n' ' ' | tr -s ' ')
        echo "$(date +"%Y-%m-%d %H:%M:%S") | $rel_in | exit=$exit_code | ${reason_oneline:-no output captured}" >> "$FAILURES_LOG"

        rm -f "$out_file"
        [[ -f "$mp4_file" ]] && rm -f "$mp4_file"
        return 1
    fi
}

# Move original MKV to $ORIGINALS_DIR, preserving relative path from $LIBRARY_DIR
move_original() {
    local mkv_file="$1"
    local rel="${mkv_file#$LIBRARY_DIR/}"
    local dest="$ORIGINALS_DIR/$rel"

    if [[ "$DRY_RUN" == true ]]; then
        log "INFO" "  [DRY RUN] Would move to: _original_mkv/$rel"
        return 0
    fi

    mkdir -p "$(dirname "$dest")"
    mv "$mkv_file" "$dest"
    log "INFO" "  Moved original to _original_mkv/$rel"
}

# Move a source MKV that failed conversion to $FAILED_DIR, preserving relative
# path from $LIBRARY_DIR, so it doesn't get re-picked-up (and re-fail) on
# every subsequent run.
move_failed() {
    local mkv_file="$1"
    local rel="${mkv_file#$LIBRARY_DIR/}"
    local dest="$FAILED_DIR/$rel"

    if [[ "$DRY_RUN" == true ]]; then
        log "INFO" "  [DRY RUN] Would move to: _original_mkv/_failed/$rel"
        return 0
    fi

    mkdir -p "$(dirname "$dest")"
    mv "$mkv_file" "$dest"
    log "WARN" "  Moved failed source to _original_mkv/_failed/$rel"
}

is_sample() {
    local path="$1"
    local lower
    lower="$(echo "$path" | tr '[:upper:]' '[:lower:]')"
    if [[ "$lower" == *"/sample"* ]] || [[ "$(basename "$lower")" == sample* ]]; then
        return 0
    fi
    return 1
}

main() {
    while [[ $# -gt 0 ]]; do
        case "$1" in
            -d|--dry-run)   DRY_RUN=true; shift ;;
            -r|--re-encode) RE_ENCODE=true; shift ;;
            -p|--preset)    PRESET="$2"; shift 2 ;;
            -q|--quality)   QUALITY="$2"; shift 2 ;;
            -m|--max-files) MAX_FILES="$2"; shift 2 ;;
            -h|--help)      show_help ;;
            *) echo "Unknown option: $1"; show_help ;;
        esac
    done

    mkdir -p "$LOG_DIR"

    log "INFO" "=========================================="
    log "INFO" "MKV to MP4 Library Converter for Jellyfin"
    log "INFO" "=========================================="
    log "INFO" "Library dir:   $LIBRARY_DIR"
    log "INFO" "Originals dir: $ORIGINALS_DIR"
    log "INFO" "Failed dir:    $FAILED_DIR"
    log "INFO" "Mode:          $([ "$RE_ENCODE" == true ] && echo "HandBrakeCLI re-encode" || echo "ffmpeg remux (fast)")"
    log "INFO" "Max files:     $([ "$MAX_FILES" -eq 0 ] && echo "unlimited" || echo "$MAX_FILES")"
    log "INFO" "Dry run:       $DRY_RUN"
    log "INFO" "Log:           $LOG_FILE"
    log "INFO" ""

    check_dependencies

    # Collect all MKV files, excluding the originals backup folder
    mapfile -t mkv_files < <(
        find "$LIBRARY_DIR" \
            -path "$ORIGINALS_DIR" -prune -o \
            -path "$RECYCLE_DIR" -prune -o \
            -path "$LIBRARY_DIR/unknown" -prune -o \
            \( -name "*.mkv" -o -name "*.MKV" \) -print \
        | sort
    )

    if [[ ${#mkv_files[@]} -eq 0 ]]; then
        log "INFO" "No MKV files found in $LIBRARY_DIR"
        exit 0
    fi

    log "INFO" "Found ${#mkv_files[@]} MKV file(s)"

    if [[ "$MAX_FILES" -gt 0 && ${#mkv_files[@]} -gt "$MAX_FILES" ]]; then
        log "INFO" "Limiting this run to the first $MAX_FILES file(s) (use -m/--max-files to change, 0 = unlimited)"
        mkv_files=("${mkv_files[@]:0:$MAX_FILES}")
    fi

    log "INFO" ""

    for mkv_file in "${mkv_files[@]+"${mkv_files[@]}"}"; do
        [[ -z "$mkv_file" ]] && continue

        log "INFO" "------------------------------------------"

        if is_sample "$mkv_file"; then
            log "WARN" "Skipping sample: ${mkv_file#$LIBRARY_DIR/}"
            ((SKIPPED++)) || true
            continue
        fi

        if convert_mkv "$mkv_file"; then
            move_original "$mkv_file"
            ((CONVERTED++)) || true
        elif [[ $? -eq 2 ]]; then
            # MP4 already existed -- still archive the leftover MKV
            move_original "$mkv_file"
        else
            move_failed "$mkv_file"
            ((FAILED++)) || true
        fi

        log "INFO" ""
    done

    log "INFO" "=========================================="
    log "INFO" "SUMMARY"
    log "INFO" "=========================================="
    log "INFO" "Converted: $CONVERTED"
    log "INFO" "Failed:    $FAILED"
    log "INFO" "Skipped:   $SKIPPED"
    log "INFO" "Log:       $LOG_FILE"
    [[ $FAILED -gt 0 ]] && log "INFO" "Failures:  $FAILURES_LOG"

    [[ $FAILED -gt 0 ]] && exit 1 || exit 0
}

main "$@"

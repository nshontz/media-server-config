#!/bin/bash
#
# WARNING: This file is managed by Ansible.
# DO NOT EDIT MANUALLY - Changes will be overwritten.
# Edit the source file in the Ansible repository instead.
#
# Nightly media pipeline
# ======================
#
# Runs the nightly media jobs one after another so they never overlap:
#
#   1. Move new files from /srv/media into /mnt/media-library/Unknown
#   2. convert_mkv_library.sh (MKV to MP4 remux), as the media user
#   3. shrink_large_mp4s.py (HEVC re-encode), as the media user
#
# Each step runs even if an earlier one failed, since the steps work on
# different files. Any failure makes the script exit non-zero after all steps
# have run, and is logged with its exit code.
#
# Usage (as root):
#   nightly-media-pipeline.sh <media-user>

set -uo pipefail

# cron's default PATH (/usr/bin:/bin) doesn't include runuser in /usr/sbin.
export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

if [ "$(id -u)" -ne 0 ]; then
    echo "$(date +"%Y-%m-%d %H:%M:%S") ERROR: must run as root" >&2
    exit 1
fi

if [ $# -ne 1 ]; then
    echo "Usage: $0 <media-user>" >&2
    exit 1
fi

MEDIA_USER="$1"

LOCK_FILE="/run/nightly-media-pipeline.lock"
exec 200>"$LOCK_FILE"
if ! flock -n 200; then
    echo "$(date +"%Y-%m-%d %H:%M:%S") ERROR: another instance is already running (lock: $LOCK_FILE)" >&2
    exit 1
fi

INCOMING_DIR="/srv/media"
UNKNOWN_DIR="/mnt/media-library/Unknown"
CONVERT_DIR="/mnt/media-library/scripts/file-convert"
CONVERT_SCRIPT="$CONVERT_DIR/scripts/convert_mkv_library.sh"
CONVERT_LOG="$CONVERT_DIR/logs/cron_convert_mkv_library.log"
SHRINK_SCRIPT="$CONVERT_DIR/scripts/shrink_large_mp4s.py"
SHRINK_LOG="$CONVERT_DIR/logs/cron_shrink_large_mp4s.log"

FAILED_STEPS=()

log() {
    echo "$(date +"%Y-%m-%d %H:%M:%S") $1"
}

# Without the drive mounted, every step would read or write the empty mount
# point on the root SSD instead of the library.
if ! mountpoint -q /mnt/media-library; then
    log "ERROR /mnt/media-library is not mounted; pipeline skipped"
    exit 1
fi

run_step() {
    local step_name="$1"
    shift
    log "START $step_name"
    "$@"
    local exit_code=$?
    if [ "$exit_code" -ne 0 ]; then
        log "ERROR $step_name failed with exit code $exit_code"
        FAILED_STEPS+=("$step_name")
        return "$exit_code"
    fi
    log "DONE  $step_name"
    return 0
}

move_incoming() {
    find "$INCOMING_DIR" -mindepth 1 -maxdepth 1 -exec mv {} "$UNKNOWN_DIR/" \;
    return $?
}

convert_mkv() {
    runuser -u "$MEDIA_USER" -- /bin/bash "$CONVERT_SCRIPT" >> "$CONVERT_LOG" 2>&1
    return $?
}

shrink_mp4() {
    # The script takes its own lock in /tmp; do not wrap it in flock on the
    # same lock file or every run exits as "already running".
    runuser -u "$MEDIA_USER" -- /usr/bin/python3 "$SHRINK_SCRIPT" >> "$SHRINK_LOG" 2>&1
    return $?
}

run_step "move incoming media" move_incoming
run_step "convert MKV library" convert_mkv
run_step "shrink large MP4s" shrink_mp4

if [ ${#FAILED_STEPS[@]} -gt 0 ]; then
    log "ERROR pipeline finished with failures: ${FAILED_STEPS[*]}"
    exit 1
fi

log "Pipeline finished successfully"
exit 0

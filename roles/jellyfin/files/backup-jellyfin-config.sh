#!/bin/bash
#
# WARNING: This file is managed by Ansible.
# DO NOT EDIT MANUALLY - Changes will be overwritten.
# Edit the source file in the Ansible repository instead.
#
# Mirrors /etc/jellyfin to the external media drive.
#
# /mnt/media-library is NTFS via ntfs-3g, which can't store Linux owners or
# modes, so rsync uses -rt instead of -a.

set -uo pipefail

export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

SOURCE_DIR="/etc/jellyfin/"
BACKUP_DIR="/mnt/media-library/_backups/jellyfin/"

log() {
    echo "$(date +"%Y-%m-%d %H:%M:%S") $1"
}

# Without the drive mounted, rsync would write the backup onto the root SSD.
if ! mountpoint -q /mnt/media-library; then
    log "ERROR /mnt/media-library is not mounted; backup skipped"
    exit 1
fi

log "START Jellyfin config backup"
rsync -rt --delete "$SOURCE_DIR" "$BACKUP_DIR"
exit_code=$?
if [ "$exit_code" -ne 0 ]; then
    log "ERROR rsync failed with exit code $exit_code"
    exit "$exit_code"
fi

log "DONE  Jellyfin config backup"
exit 0

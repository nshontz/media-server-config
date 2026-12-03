#!/usr/bin/env python3
#
# WARNING: This file is managed by Ansible.
# DO NOT EDIT MANUALLY - Changes will be overwritten.
# Edit the source file in the Ansible repository instead.
"""
Live TV Playlist and Guide Builder
==================================

Builds the Jellyfin Live TV playlist and XMLTV guide from the i.mjh.nz US
guides for Pluto TV and Plex. The playlist is generated from the guide's own
channel list, so every channel's tvg-id matches a guide channel id exactly
(Jellyfin only shows guide data on an exact match). Streams resolve through
jmp2.uk using the same channel ids.

Each source's last good download is cached in /var/lib/jellyfin/livetv/sources/.
If a download fails, the cached copy is used and the run exits non-zero so the
failure shows in the log. The playlist and guide are written to temp files and
only replace the live ones once both are complete.

After a successful build it starts Jellyfin's "Refresh Guide" task, if a
Jellyfin API key is set in /etc/default/livetv-update.
"""

import gzip
import json
import os
import shutil
import sys
import tempfile
import urllib.error
import urllib.request
import xml.etree.ElementTree as ElementTree
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional

LIVETV_DIR = Path("/var/lib/jellyfin/livetv")
PLAYLIST_PATH = LIVETV_DIR / "channels.m3u"
GUIDE_PATH = LIVETV_DIR / "epg" / "guide.xml"
CACHE_DIR = LIVETV_DIR / "sources"
SETTINGS_PATH = Path("/etc/default/livetv-update")
OWNER = "jellyfin"

DOWNLOAD_TIMEOUT_SECONDS = 120
JELLYFIN_TIMEOUT_SECONDS = 10
STREAM_URL_TEMPLATE = "https://jmp2.uk/{prefix}-{channel_id}.m3u8"
REFRESH_GUIDE_TASK_KEY = "RefreshGuide"


@dataclass(frozen=True)
class Source:
    group_title: str
    guide_url: str
    stream_prefix: str
    cache_name: str


@dataclass
class Channel:
    channel_id: str
    name: str
    logo: str
    group_title: str
    stream_url: str


SOURCES = [
    Source("Pluto TV", "https://i.mjh.nz/PlutoTV/us.xml.gz", "plu", "plutotv-us.xml.gz"),
    Source("Plex", "https://i.mjh.nz/Plex/us.xml.gz", "plex", "plex-us.xml.gz"),
]


def log(message: str, level: str = "INFO") -> None:
    print(f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} {level} {message}", flush=True)
    return None


def read_settings(path: Path) -> dict[str, str]:
    settings: dict[str, str] = {}
    if not path.exists():
        return settings
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        settings[key.strip()] = value.strip()
    return settings


def parse_guide(path: Path) -> ElementTree.Element:
    with gzip.open(path, "rb") as guide_file:
        root = ElementTree.parse(guide_file).getroot()
    if root.tag != "tv":
        raise ValueError(f"{path} is not an XMLTV file (root <{root.tag}>)")
    if root.find("channel") is None:
        raise ValueError(f"{path} has no channels")
    return root


def fetch_source(source: Source) -> tuple[ElementTree.Element, bool]:
    """Returns the parsed guide and whether it is fresh (False means the cached copy was used)."""
    cache_path = CACHE_DIR / source.cache_name
    temp_handle, temp_name = tempfile.mkstemp(dir=CACHE_DIR, prefix=".download-")
    os.close(temp_handle)
    temp_path = Path(temp_name)
    try:
        request = urllib.request.Request(source.guide_url, headers={"User-Agent": "jellyfin-livetv-update"})
        with urllib.request.urlopen(request, timeout=DOWNLOAD_TIMEOUT_SECONDS) as response, temp_path.open("wb") as output:
            shutil.copyfileobj(response, output)
        root = parse_guide(temp_path)
        os.replace(temp_path, cache_path)
        log(f"{source.group_title}: downloaded {source.guide_url}")
        return root, True
    except (urllib.error.URLError, TimeoutError, OSError, EOFError, ElementTree.ParseError, ValueError) as error:
        log(f"{source.group_title}: download failed: {error}", "ERROR")
        if not cache_path.exists():
            raise RuntimeError(f"{source.group_title}: no cached guide to fall back on") from error
        log(f"{source.group_title}: using cached guide from "
            f"{datetime.fromtimestamp(cache_path.stat().st_mtime).strftime('%Y-%m-%d %H:%M')}", "ERROR")
        return parse_guide(cache_path), False
    finally:
        temp_path.unlink(missing_ok=True)


def collect_channels(source: Source, root: ElementTree.Element) -> list[Channel]:
    channels = []
    for element in root.findall("channel"):
        channel_id = element.get("id", "").strip()
        if not channel_id:
            continue
        name = (element.findtext("display-name") or channel_id).strip()
        icon = element.find("icon")
        channels.append(Channel(
            channel_id=channel_id,
            name=name,
            logo=icon.get("src", "") if icon is not None else "",
            group_title=source.group_title,
            stream_url=STREAM_URL_TEMPLATE.format(prefix=source.stream_prefix, channel_id=channel_id),
        ))
    return channels


def attribute_value(value: str) -> str:
    # M3U attributes are double-quoted with no escaping, so swap out any quotes.
    return value.replace('"', "'")


def write_playlist(channels: list[Channel], path: Path) -> None:
    lines = ["#EXTM3U"]
    for channel in channels:
        lines.append(
            f'#EXTINF:-1 tvg-id="{attribute_value(channel.channel_id)}" '
            f'tvg-name="{attribute_value(channel.name)}" '
            f'tvg-logo="{attribute_value(channel.logo)}" '
            f'group-title="{attribute_value(channel.group_title)}",{channel.name}'
        )
        lines.append(channel.stream_url)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return None


def write_guide(roots: list[ElementTree.Element], channel_ids: set[str], path: Path) -> int:
    merged = ElementTree.Element("tv", {"generator-info-name": "update-livetv.py"})
    for root in roots:
        for element in root.findall("channel"):
            if element.get("id") in channel_ids:
                merged.append(element)
    programme_count = 0
    for root in roots:
        for element in root.findall("programme"):
            if element.get("channel") in channel_ids:
                merged.append(element)
                programme_count += 1
    ElementTree.ElementTree(merged).write(path, encoding="utf-8", xml_declaration=True)
    return programme_count


def install_file(temp_path: Path, final_path: Path) -> None:
    shutil.chown(temp_path, user=OWNER, group=OWNER)
    temp_path.chmod(0o644)
    os.replace(temp_path, final_path)
    return None


def refresh_jellyfin_guide(base_url: str, api_key: str) -> None:
    headers = {"Authorization": f'MediaBrowser Token="{api_key}"'}
    request = urllib.request.Request(f"{base_url}/ScheduledTasks", headers=headers)
    with urllib.request.urlopen(request, timeout=JELLYFIN_TIMEOUT_SECONDS) as response:
        tasks = json.load(response)
    task_id: Optional[str] = next((task["Id"] for task in tasks if task.get("Key") == REFRESH_GUIDE_TASK_KEY), None)
    if task_id is None:
        raise RuntimeError(f"Jellyfin has no scheduled task with key {REFRESH_GUIDE_TASK_KEY}")
    start_request = urllib.request.Request(f"{base_url}/ScheduledTasks/Running/{task_id}", headers=headers, method="POST")
    with urllib.request.urlopen(start_request, timeout=JELLYFIN_TIMEOUT_SECONDS):
        pass
    return None


def main() -> int:
    log("START live TV update")
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    GUIDE_PATH.parent.mkdir(parents=True, exist_ok=True)

    roots: list[ElementTree.Element] = []
    channels: list[Channel] = []
    used_cache = False
    for source in SOURCES:
        try:
            root, fresh = fetch_source(source)
        except RuntimeError as error:
            log(f"{error}; keeping existing playlist and guide", "ERROR")
            return 1
        used_cache = used_cache or not fresh
        source_channels = collect_channels(source, root)
        log(f"{source.group_title}: {len(source_channels)} channels")
        roots.append(root)
        channels.extend(source_channels)

    # The same id in two sources would make the guide ambiguous; keep the first.
    seen_ids: set[str] = set()
    unique_channels = []
    for channel in channels:
        if channel.channel_id in seen_ids:
            log(f"duplicate channel id {channel.channel_id} ({channel.name}) skipped", "WARNING")
            continue
        seen_ids.add(channel.channel_id)
        unique_channels.append(channel)

    playlist_handle, playlist_temp_name = tempfile.mkstemp(dir=PLAYLIST_PATH.parent, prefix=".channels-")
    guide_handle, guide_temp_name = tempfile.mkstemp(dir=GUIDE_PATH.parent, prefix=".guide-")
    os.close(playlist_handle)
    os.close(guide_handle)
    playlist_temp = Path(playlist_temp_name)
    guide_temp = Path(guide_temp_name)
    try:
        write_playlist(unique_channels, playlist_temp)
        programme_count = write_guide(roots, seen_ids, guide_temp)
        install_file(guide_temp, GUIDE_PATH)
        install_file(playlist_temp, PLAYLIST_PATH)
    finally:
        playlist_temp.unlink(missing_ok=True)
        guide_temp.unlink(missing_ok=True)
    log(f"wrote {len(unique_channels)} channels to {PLAYLIST_PATH} and {programme_count} programmes to {GUIDE_PATH}")

    settings = read_settings(SETTINGS_PATH)
    api_key = settings.get("JELLYFIN_API_KEY", "")
    refresh_failed = False
    if api_key:
        try:
            refresh_jellyfin_guide(settings.get("JELLYFIN_URL", "http://127.0.0.1:8096").rstrip("/"), api_key)
            log("started Jellyfin Refresh Guide task")
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError, KeyError, RuntimeError) as error:
            log(f"could not start Jellyfin Refresh Guide task: {error}", "ERROR")
            refresh_failed = True
    else:
        log(f"JELLYFIN_API_KEY not set in {SETTINGS_PATH}; Jellyfin picks up the new guide on its own schedule", "WARNING")

    if used_cache or refresh_failed:
        log("DONE with errors (see above)", "ERROR")
        return 1
    log("DONE live TV update")
    return 0


if __name__ == "__main__":
    sys.exit(main())

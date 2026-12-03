#!/usr/bin/env python3
#
# WARNING: This file is managed by Ansible.
# DO NOT EDIT MANUALLY - Changes will be overwritten.
# Edit the source file in the Ansible repository instead.
"""
Playback Freeze Monitor
=======================

Writes one line per second so a short playback freeze (about 5 seconds) can be
lined up against what the server and network were doing at that moment:

    disk_r_mbs / disk_w_mbs   media drive read/write throughput (MB/s)
    disk_r_await_ms           average time per read on the media drive
    disk_util                 percent of the second the drive was busy
    io_psi                    percent of the second some task was stalled on I/O
    ntfs3g_cpu                CPU used by the ntfs-3g FUSE process (100 = one core)
    net_tx_mbps               bits sent on the server NIC (Mbps)
    ping_ms / ping_lost       worst ping time and lost pings to the Apple TV
                              (lost pings only alert if it answered in the last 30s,
                              since it stops answering when asleep)
    load1                     1-minute load average

Lines that cross a threshold get an "alerts=" field, so `grep alerts=` finds
the suspicious seconds. Every 10 seconds it also logs running Jellyfin
scheduled tasks and active playback sessions, when there are any.

Configuration comes from environment variables (see /etc/default/playback-monitor).
"""

import json
import logging
import logging.handlers
import os
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from types import FrameType
from typing import Optional
from zoneinfo import ZoneInfo

SECTOR_BYTES = 512
SAMPLE_INTERVAL_SECONDS = 1.0
JELLYFIN_POLL_SECONDS = 10.0
JELLYFIN_TIMEOUT_SECONDS = 5.0
PING_RESTART_SECONDS = 5.0
# The Apple TV stops answering pings when it sleeps. Lost pings only count as an
# alert if it answered within this window, so a sleeping Apple TV isn't flagged.
PING_RECENT_REPLY_SECONDS = 30.0
CLOCK_TICKS_PER_SECOND = os.sysconf("SC_CLK_TCK")
NTFS3G_PROCESS_NAMES = {"ntfs-3g", "mount.ntfs-3g", "mount.ntfs"}

ALERT_READ_AWAIT_MS = 100.0
ALERT_DISK_UTIL_PERCENT = 80.0
ALERT_IO_PSI_PERCENT = 20.0
ALERT_NTFS3G_CPU_PERCENT = 90.0
ALERT_PING_MS = 100.0


@dataclass
class Config:
    mount_path: str
    interface: str
    ping_target: str
    jellyfin_url: str
    jellyfin_api_key: str
    timezone: ZoneInfo
    log_path: Path


@dataclass
class DiskCounters:
    reads_completed: int
    sectors_read: int
    read_milliseconds: int
    sectors_written: int
    io_ticks_milliseconds: int


@dataclass
class Snapshot:
    monotonic_seconds: float
    disk: DiskCounters
    net_tx_bytes: int
    io_pressure_microseconds: Optional[int]
    ntfs3g_cpu_ticks: Optional[int]


class ZonedFormatter(logging.Formatter):
    """Timestamps in the configured zone so freeze times noted on a clock match the log."""

    def __init__(self, zone: ZoneInfo) -> None:
        super().__init__("%(asctime)s %(levelname)s %(message)s")
        self.zone = zone
        return None

    def formatTime(self, record: logging.LogRecord, datefmt: Optional[str] = None) -> str:
        return datetime.fromtimestamp(record.created, self.zone).strftime("%Y-%m-%d %H:%M:%S %Z")


def require_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"missing required environment variable {name}")
    return value


def load_config() -> Config:
    return Config(
        mount_path=require_env("MONITOR_MOUNT").rstrip("/"),
        interface=require_env("MONITOR_INTERFACE"),
        ping_target=require_env("MONITOR_PING_TARGET"),
        jellyfin_url=require_env("JELLYFIN_URL").rstrip("/"),
        jellyfin_api_key=os.environ.get("JELLYFIN_API_KEY", "").strip(),
        timezone=ZoneInfo(require_env("MONITOR_TIMEZONE")),
        log_path=Path(require_env("MONITOR_LOG_PATH")),
    )


def build_logger(config: Config) -> logging.Logger:
    logger = logging.getLogger("playback-monitor")
    logger.setLevel(logging.INFO)
    formatter = ZonedFormatter(config.timezone)

    # WatchedFileHandler reopens the file after logrotate renames it.
    file_handler = logging.handlers.WatchedFileHandler(config.log_path)
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    # Warnings and errors also go to the journal.
    journal_handler = logging.StreamHandler(sys.stderr)
    journal_handler.setLevel(logging.WARNING)
    journal_handler.setFormatter(formatter)
    logger.addHandler(journal_handler)
    return logger


def find_mount_device(mount_path: str) -> str:
    with open("/proc/self/mountinfo", encoding="utf-8") as mountinfo:
        for line in mountinfo:
            mount_fields, _, filesystem_fields = line.partition(" - ")
            mount_parts = mount_fields.split()
            filesystem_parts = filesystem_fields.split()
            if len(mount_parts) < 5 or len(filesystem_parts) < 2:
                continue
            if mount_parts[4] != mount_path:
                continue
            source = filesystem_parts[1]
            if not source.startswith("/dev/"):
                raise RuntimeError(f"{mount_path} is mounted from {source}, not a block device")
            return os.path.basename(os.path.realpath(source))
    raise RuntimeError(f"{mount_path} is not mounted")


def read_disk_counters(device: str) -> DiskCounters:
    with open("/proc/diskstats", encoding="utf-8") as diskstats:
        for line in diskstats:
            fields = line.split()
            if len(fields) > 12 and fields[2] == device:
                return DiskCounters(
                    reads_completed=int(fields[3]),
                    sectors_read=int(fields[5]),
                    read_milliseconds=int(fields[6]),
                    sectors_written=int(fields[9]),
                    io_ticks_milliseconds=int(fields[12]),
                )
    raise RuntimeError(f"device {device} not found in /proc/diskstats (drive disconnected?)")


def read_net_tx_bytes(interface: str) -> int:
    with open("/proc/net/dev", encoding="utf-8") as net_dev:
        for line in net_dev:
            name, separator, counters = line.partition(":")
            if separator and name.strip() == interface:
                return int(counters.split()[8])
    raise RuntimeError(f"interface {interface} not found in /proc/net/dev")


def read_io_pressure_microseconds() -> Optional[int]:
    pressure_path = Path("/proc/pressure/io")
    if not pressure_path.exists():
        return None
    for line in pressure_path.read_text(encoding="utf-8").splitlines():
        if line.startswith("some "):
            for part in line.split():
                if part.startswith("total="):
                    return int(part.removeprefix("total="))
    return None


def find_ntfs3g_pid(mount_path: str) -> Optional[int]:
    mount_argument = mount_path.encode()
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            process_name = (entry / "comm").read_text(encoding="utf-8").strip()
            if process_name not in NTFS3G_PROCESS_NAMES:
                continue
            arguments = [argument.rstrip(b"/") for argument in (entry / "cmdline").read_bytes().split(b"\0")]
        except (FileNotFoundError, ProcessLookupError):
            # The process exited while we were scanning; not an error.
            continue
        if mount_argument in arguments:
            return int(entry.name)
    return None


def read_process_cpu_ticks(pid: int) -> Optional[int]:
    try:
        stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except (FileNotFoundError, ProcessLookupError):
        return None
    # Fields after the ")" that closes the process name start at field 3 (state);
    # utime and stime are fields 14 and 15.
    fields_after_name = stat_text.rpartition(")")[2].split()
    return int(fields_after_name[11]) + int(fields_after_name[12])


def read_load_average() -> float:
    return float(Path("/proc/loadavg").read_text(encoding="utf-8").split()[0])


class PingMonitor:
    """Keeps one long-running ping process and reports worst RTT and losses per sample."""

    RTT_PATTERN = re.compile(r"time=([\d.]+) ms")

    def __init__(self, target: str, logger: logging.Logger) -> None:
        self.target = target
        self.logger = logger
        self.lock = threading.Lock()
        self.worst_rtt_ms: Optional[float] = None
        self.lost_count = 0
        self.last_reply_monotonic: Optional[float] = None
        return None

    def start(self) -> None:
        threading.Thread(target=self.run, name="ping", daemon=True).start()
        return None

    def run(self) -> None:
        while True:
            # -O reports each ping with no reply instead of staying silent.
            process = subprocess.Popen(
                ["ping", "-n", "-O", "-i", "1", self.target],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            if process.stdout is not None:
                for line in process.stdout:
                    self.handle_line(line)
            exit_code = process.wait()
            self.logger.error("ping to %s exited with code %s; restarting in %ss",
                              self.target, exit_code, PING_RESTART_SECONDS)
            time.sleep(PING_RESTART_SECONDS)

    def handle_line(self, line: str) -> None:
        match = self.RTT_PATTERN.search(line)
        with self.lock:
            if match:
                rtt_ms = float(match.group(1))
                self.last_reply_monotonic = time.monotonic()
                if self.worst_rtt_ms is None or rtt_ms > self.worst_rtt_ms:
                    self.worst_rtt_ms = rtt_ms
            elif "no answer yet" in line or "Unreachable" in line:
                self.lost_count += 1
        return None

    def take_sample(self) -> tuple[Optional[float], int, bool]:
        """Returns (worst RTT, lost pings, whether the target answered recently)."""
        with self.lock:
            recently_answering = (
                self.last_reply_monotonic is not None
                and time.monotonic() - self.last_reply_monotonic <= PING_RECENT_REPLY_SECONDS
            )
            sample = (self.worst_rtt_ms, self.lost_count, recently_answering)
            self.worst_rtt_ms = None
            self.lost_count = 0
        return sample


class JellyfinPoller:
    """Logs running scheduled tasks and active playback sessions every poll."""

    def __init__(self, base_url: str, api_key: str, logger: logging.Logger) -> None:
        self.base_url = base_url
        self.api_key = api_key
        self.logger = logger
        return None

    def start(self) -> None:
        threading.Thread(target=self.run, name="jellyfin", daemon=True).start()
        return None

    def run(self) -> None:
        while True:
            try:
                self.poll()
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError, KeyError, TypeError) as error:
                self.logger.error("Jellyfin poll failed: %s", error)
            time.sleep(JELLYFIN_POLL_SECONDS)

    def get_json(self, path: str) -> object:
        request = urllib.request.Request(
            f"{self.base_url}{path}",
            headers={"Authorization": f'MediaBrowser Token="{self.api_key}"'},
        )
        with urllib.request.urlopen(request, timeout=JELLYFIN_TIMEOUT_SECONDS) as response:
            return json.load(response)

    def poll(self) -> None:
        tasks = self.get_json("/ScheduledTasks?isHidden=false")
        running_tasks = [
            f"{task['Name']} {task.get('CurrentProgressPercentage') or 0:.0f}%"
            for task in tasks
            if task.get("State") == "Running"
        ]

        sessions = self.get_json("/Sessions?activeWithinSeconds=120")
        playing_sessions = []
        for session in sessions:
            item = session.get("NowPlayingItem")
            if not item:
                continue
            play_state = session.get("PlayState") or {}
            position_seconds = (play_state.get("PositionTicks") or 0) / 10_000_000
            playing_sessions.append(
                f"{session.get('Client')}@{session.get('RemoteEndPoint')} \"{item.get('Name')}\" "
                f"{play_state.get('PlayMethod')} paused={play_state.get('IsPaused')} pos={position_seconds:.0f}s"
            )

        if running_tasks or playing_sessions:
            self.logger.info("jellyfin tasks=[%s] sessions=[%s]",
                             "; ".join(running_tasks) or "none",
                             "; ".join(playing_sessions) or "none")
        return None


class Sampler:
    def __init__(self, config: Config, device: str, ping_monitor: PingMonitor, logger: logging.Logger) -> None:
        self.config = config
        self.device = device
        self.ping_monitor = ping_monitor
        self.logger = logger
        self.ntfs3g_pid: Optional[int] = None
        return None

    def read_ntfs3g_ticks(self) -> Optional[int]:
        if self.ntfs3g_pid is not None:
            ticks = read_process_cpu_ticks(self.ntfs3g_pid)
            if ticks is not None:
                return ticks
            self.logger.warning("ntfs-3g process %s is gone; searching again", self.ntfs3g_pid)
        self.ntfs3g_pid = find_ntfs3g_pid(self.config.mount_path)
        if self.ntfs3g_pid is None:
            return None
        return read_process_cpu_ticks(self.ntfs3g_pid)

    def take_snapshot(self) -> Snapshot:
        return Snapshot(
            monotonic_seconds=time.monotonic(),
            disk=read_disk_counters(self.device),
            net_tx_bytes=read_net_tx_bytes(self.config.interface),
            io_pressure_microseconds=read_io_pressure_microseconds(),
            ntfs3g_cpu_ticks=self.read_ntfs3g_ticks(),
        )

    def log_interval(self, previous: Snapshot, current: Snapshot) -> None:
        elapsed_seconds = max(current.monotonic_seconds - previous.monotonic_seconds, 0.001)
        reads = current.disk.reads_completed - previous.disk.reads_completed
        read_milliseconds = current.disk.read_milliseconds - previous.disk.read_milliseconds
        read_await_ms = read_milliseconds / reads if reads > 0 else 0.0
        read_mbs = (current.disk.sectors_read - previous.disk.sectors_read) * SECTOR_BYTES / elapsed_seconds / 1_000_000
        write_mbs = (current.disk.sectors_written - previous.disk.sectors_written) * SECTOR_BYTES / elapsed_seconds / 1_000_000
        busy_milliseconds = current.disk.io_ticks_milliseconds - previous.disk.io_ticks_milliseconds
        disk_util = min(busy_milliseconds / (elapsed_seconds * 1000) * 100, 100.0)
        net_tx_mbps = (current.net_tx_bytes - previous.net_tx_bytes) * 8 / elapsed_seconds / 1_000_000

        io_psi: Optional[float] = None
        if current.io_pressure_microseconds is not None and previous.io_pressure_microseconds is not None:
            stalled_microseconds = current.io_pressure_microseconds - previous.io_pressure_microseconds
            io_psi = min(stalled_microseconds / (elapsed_seconds * 1_000_000) * 100, 100.0)

        ntfs3g_cpu: Optional[float] = None
        if current.ntfs3g_cpu_ticks is not None and previous.ntfs3g_cpu_ticks is not None:
            used_ticks = current.ntfs3g_cpu_ticks - previous.ntfs3g_cpu_ticks
            if used_ticks >= 0:
                ntfs3g_cpu = used_ticks / CLOCK_TICKS_PER_SECOND / elapsed_seconds * 100

        worst_rtt_ms, lost_pings, ping_recently_answering = self.ping_monitor.take_sample()

        fields = [
            f"disk_r_mbs={read_mbs:.1f}",
            f"disk_w_mbs={write_mbs:.1f}",
            f"disk_r_await_ms={read_await_ms:.1f}",
            f"disk_util={disk_util:.0f}",
            f"io_psi={format_optional(io_psi, 0)}",
            f"ntfs3g_cpu={format_optional(ntfs3g_cpu, 0)}",
            f"net_tx_mbps={net_tx_mbps:.1f}",
            f"ping_ms={format_optional(worst_rtt_ms, 1)}",
            f"ping_lost={lost_pings}",
            f"load1={read_load_average():.2f}",
        ]

        alerts = []
        if read_await_ms > ALERT_READ_AWAIT_MS:
            alerts.append("disk_await")
        if disk_util > ALERT_DISK_UTIL_PERCENT:
            alerts.append("disk_busy")
        if io_psi is not None and io_psi > ALERT_IO_PSI_PERCENT:
            alerts.append("io_stall")
        if ntfs3g_cpu is not None and ntfs3g_cpu > ALERT_NTFS3G_CPU_PERCENT:
            alerts.append("ntfs3g_cpu")
        if worst_rtt_ms is not None and worst_rtt_ms > ALERT_PING_MS:
            alerts.append("ping_slow")
        if lost_pings > 0 and ping_recently_answering:
            alerts.append("ping_lost")
        if alerts:
            fields.append("alerts=" + ",".join(alerts))

        self.logger.info(" ".join(fields))
        return None


def format_optional(value: Optional[float], decimals: int) -> str:
    if value is None:
        return "-"
    return f"{value:.{decimals}f}"


def handle_stop_signal(signal_number: int, frame: Optional[FrameType]) -> None:
    raise SystemExit(0)


def main() -> int:
    config = load_config()
    logger = build_logger(config)
    signal.signal(signal.SIGTERM, handle_stop_signal)

    try:
        device = find_mount_device(config.mount_path)
    except RuntimeError as error:
        logger.error("cannot start: %s", error)
        return 1

    if read_io_pressure_microseconds() is None:
        logger.warning("/proc/pressure/io not available; io_psi will be '-'")

    ping_monitor = PingMonitor(config.ping_target, logger)
    sampler = Sampler(config, device, ping_monitor, logger)
    if sampler.read_ntfs3g_ticks() is None:
        logger.warning("no ntfs-3g process found for %s; ntfs3g_cpu will be '-'", config.mount_path)

    logger.info("START device=%s mount=%s interface=%s ping_target=%s",
                device, config.mount_path, config.interface, config.ping_target)
    ping_monitor.start()

    if config.jellyfin_api_key:
        JellyfinPoller(config.jellyfin_url, config.jellyfin_api_key, logger).start()
    else:
        logger.warning("JELLYFIN_API_KEY not set; Jellyfin tasks and sessions will not be logged")

    try:
        previous = sampler.take_snapshot()
        next_sample_at = time.monotonic() + SAMPLE_INTERVAL_SECONDS
        while True:
            time.sleep(max(next_sample_at - time.monotonic(), 0.0))
            next_sample_at += SAMPLE_INTERVAL_SECONDS
            current = sampler.take_snapshot()
            sampler.log_interval(previous, current)
            previous = current
    except RuntimeError as error:
        logger.error("stopping: %s", error)
        return 1
    except SystemExit:
        logger.info("STOP")
        return 0


if __name__ == "__main__":
    sys.exit(main())

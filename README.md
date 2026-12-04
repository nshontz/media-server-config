# Jellyfin Ansible Provisioner

This Ansible playbook provisions a Jellyfin media server on Ubuntu 24.04, with Caddy, Samba, live TV and nightly media jobs.

## Hardware

**Server Specifications:**
- **Beelink Mini S12 Pro Mini PC**
- Intel 12th Gen N100 (4C/4T, up to 3.4GHz)
- 16GB DDR4 RAM
- 500GB SSD
- Dual HDMI 4K@60Hz support
- WiFi 6, Bluetooth 5.2
- Low power consumption, NAS capable

## Prerequisites

1. Ubuntu 24.04 server with SSH access
2. Ansible installed on your local machine
3. SSH key configured for passwordless access, with the server's host key in `~/.ssh/known_hosts` (`bootstrap.sh` handles both)
4. The external media drive mounted at `/mnt/media-library` (not yet managed by the playbook)

## Setup

1. Copy the example inventory file and set the host and user:
   ```bash
   cp inventory.yml.example inventory.yml
   ```

2. Create and encrypt the vault with the sudo password, domain and email:
   ```bash
   cp group_vars/jellyfin_servers/vault.yml.example group_vars/jellyfin_servers/vault.yml
   # edit vault.yml
   ansible-vault encrypt group_vars/jellyfin_servers/vault.yml
   ```
   Never commit `vault.yml` unencrypted.

3. Review `group_vars/jellyfin_servers/vars.yml` (media user, static IP, gateway, DNS, LAN subnet).

4. Test connectivity:
   ```bash
   ansible all -m ping --ask-vault-pass
   ```

## Installation

```bash
ansible-playbook jellyfin-playbook.yml --ask-vault-pass
```

## What Gets Installed and Configured

- **Jellyfin** and jellyfin-web from the official repository
- **Caddy** reverse proxy for `jellyfin_domain` (automatic HTTPS)
- **Samba** shares `internal` (`/srv/media`) and `big-red` (`/mnt/media-library`), with Mac compatibility settings
- **Avahi** for network discovery
- **Static IP** via netplan (the playbook validates the file but never applies it live; it takes effect on reboot or with `sudo netplan try`)
- **Firewall (UFW):** 22, 80, 443 open; Jellyfin 8096/8920 open to `lan_subnets` only (IPv4 /22 plus IPv6 local ranges); DLNA/discovery UDP 1900/7359; Samba
- **Live TV:** Pluto TV and Plex US channels (about 1,150) with a matching guide, built from the i.mjh.nz guides
- **Tools:** ffmpeg, HandBrake CLI (snap)
- **Media user** added to the `render` group for VAAPI hardware encoding

## Layout

`jellyfin-playbook.yml` checks the vault variables, then runs these roles in order:

| Role | What it manages |
|------|-----------------|
| `base` | Prerequisite packages, universe repo, render group, `/var/log/media-server` and its logrotate config |
| `network` | Static IP (netplan), ARP settings so the Ethernet address is only answered on Ethernet |
| `storage` | `/mnt/phat` fstab entry, `/srv/media`, library directories |
| `jellyfin` | Jellyfin repo, install, service, nightly config backup |
| `caddy` | Caddy repo, install, Caddyfile |
| `samba` | Samba shares, Avahi |
| `firewall` | UFW rules |
| `livetv` | Live TV playlist and guide builder, every 6 hours |
| `media_jobs` | HandBrake, file-convert scripts, nightly media pipeline |
| `diagnostics` | Playback freeze monitor (set `diagnostics_enabled: false` to stop it) |

Host settings live in `group_vars/jellyfin_servers/vars.yml`, secrets in `vault.yml`.

## Scheduled Jobs

All times are UTC (server clock). 09:00 UTC is 2 AM MST / 3 AM MDT. Each job is a script in `/usr/local/bin` that sets its own PATH, logs to `/var/log/media-server/` (rotated weekly, 8 kept) and exits non-zero on failure.

| Time  | Job | Log |
|-------|-----|-----|
| 09:00 | `nightly-media-pipeline.sh`: move `/srv/media` into `Unknown`, MKV to MP4 conversion, shrink large MP4s. Steps run in order so they never overlap. | `nightly-media-pipeline.log` |
| Every 6 h at :20 | `update-livetv.py`: rebuild the Live TV playlist and guide | `livetv.log` |
| 09:30 | `backup-jellyfin-config.sh`: mirror `/etc/jellyfin` to `/mnt/media-library/_backups/jellyfin` | `jellyfin-backup.log` |

The Live TV job only replaces the playlist and guide once both are fully built. The pipeline and backup skip with an error if `/mnt/media-library` isn't mounted.

The pipeline's per-step logs under `/mnt/media-library` are not rotated.

## Live TV

`update-livetv.py` downloads the i.mjh.nz US guides for Pluto TV and Plex and builds both files Jellyfin reads:

- `channels.m3u`: one entry per guide channel. `tvg-id` is the guide's channel id and the stream is `https://jmp2.uk/<plu|plex>-<id>.m3u8`.
- `epg/guide.xml`: the two guides merged.

Jellyfin only shows guide data when a channel's `tvg-id` exactly matches a guide channel id, so building the playlist from the guide guarantees a match. The guides cover the next 12 to 24 hours, so the job runs every 6 hours. With `vault_jellyfin_api_key` set, it starts Jellyfin's Refresh Guide task after each build.

If a download fails, the last good copy in `/var/lib/jellyfin/livetv/sources/` is used and the run exits non-zero. To hide channels, use Jellyfin's channel settings.

## Playback Freeze Monitor

The `diagnostics` role runs `playback-monitor` (systemd) to help find the cause of short playback freezes. Each second it logs media drive throughput, read latency and busy time, I/O stall time, ntfs-3g CPU, NIC send rate, and worst ping time and lost pings to the Apple TV (`appletv_ip`). Every 10 seconds it logs running Jellyfin scheduled tasks and active playback sessions, if `vault_jellyfin_api_key` is set.

Times are in Mountain time. Log: `/var/log/media-server/diagnostics/playback-monitor.log` (rotated daily, 14 kept).

When a freeze happens, note the time, then on the server:

```bash
# Every second that crossed a threshold
grep alerts= /var/log/media-server/diagnostics/playback-monitor.log

# The minute around a freeze at 7:42 PM
grep '19:4[12]:' /var/log/media-server/diagnostics/playback-monitor.log
```

How to read it:
- `ping_slow` / `ping_lost` with a quiet disk: Wi-Fi between the router and the Apple TV.
- `disk_await` / `disk_busy` / `io_stall`: the media drive is stalling. Check the `jellyfin tasks=` lines around it for a library scan or Intro Skipper run.
- `ntfs3g_cpu` near 100: the single ntfs-3g FUSE process is the bottleneck.
- Nothing unusual: the stall is likely in the client player.

## Post-Installation

1. Access Jellyfin at `http://YOUR_SERVER_IP:8096` from the LAN, or `https://YOUR_DOMAIN` remotely
2. Complete the initial setup wizard
3. Configure your media libraries
4. Add the live TV tuner (M3U, `/var/lib/jellyfin/livetv/channels.m3u`) and guide (XMLTV, `/var/lib/jellyfin/livetv/epg/guide.xml`)

## Security Notes

- `inventory.yml` is gitignored. Secrets belong in the encrypted vault.
- Samba shares allow guest read/write. Keep the server on a trusted network.
- Regularly update system packages and Jellyfin for security patches.

# fake-ntp-server

A lightweight, zero-dependency, Dockerized **fake NTP server** with a configurable UTC offset and a built-in read-only dark-mode status Web UI.

Published to GitHub Container Registry (multi-arch `linux/amd64` + `linux/arm64`):

```text
ghcr.io/chimeng62/fake-ntp-server:latest
```

---

## Problem Summary

China-market **TP-Link `TL-IPC485EP-AI4 1.0`** cameras (firmware `1.0.1 Build 230817 Rel.62120n`) hardcode `TimeZone.TZ = CST-8` (UTC+8, no DST) and silently ignore ONVIF `SetSystemDateAndTime` attempts to set `CST-7`, `ICT-7`, `UTC-7`, or `<+07>-7`.

When deployed in **Cambodia (`UTC+7`, no DST)**, standard NTP returns real UTC and the camera locally adds `+8h`, burning an OSD timestamp **1 hour ahead** of real time.

### Workaround

`fake-ntp-server` replies to NTP UDP requests with **real UTC + `OFFSET`** (default **`-3600`** seconds). The camera adds its hardcoded `+8h` and lands on accurate Cambodia `UTC+7` OSD time:

```text
Real UTC 08:55:41 -> Fake NTP sends 07:55:41 -> Camera adds +8h -> OSD 15:55:41 (Cambodia UTC+7)
```

> **Accepted side effect:** The camera's internal UTC clock is shifted 1 hour behind real UTC, so on-camera SD-card recording indices and ONVIF event timestamps will be 1 hour behind. NVR systems such as **Frigate** use the host server clock and are completely unaffected.

---

## Quick Start (`docker-compose.yml`)

Ready for Docker Compose / Arcane / `ansible-proxmox-stack`:

```yaml
services:
  fake-ntp-server:
    image: ghcr.io/chimeng62/fake-ntp-server:latest
    container_name: fake-ntp-server
    restart: unless-stopped
    labels:
      com.getarcaneapp.arcane.updater: "false"
    ports:
      - "123:123/udp"
      - "8085:8085"
    environment:
      TZ: Asia/Phnom_Penh
      OFFSET: "-3600"
      WEB_PORT: "8085"
      LOG_BUFFER_SIZE: "200"
```

Start the service:

```bash
docker compose up -d
```

Open the read-only status dashboard at `http://<docker-host-ip>:8085`.

---

## Environment Variables

| Variable | Default | Description |
| --- | --- | --- |
| `PORT` | `123` | UDP port the fake NTP server listens on inside the container. |
| `OFFSET` | `-3600` | Integer seconds added to real UTC before replying (`-3600` = `-1h`). Read-only at runtime; change via Compose env vars and recreate the container. |
| `WEB_PORT` | `8085` | TCP port for the built-in read-only status Web UI and `/health` endpoint. Set to `0` to disable the HTTP server cleanly. |
| `LOG_BUFFER_SIZE` | `200` | Maximum number of recent camera NTP requests retained in memory for the Web UI log table. |
| `TZ` | `UTC` | IANA timezone (e.g. `Asia/Phnom_Penh`) used for container stdout logs and local timestamps in the Web UI (`tzdata` is pre-installed). |

---

## Built-In Read-Only Web UI & HTTP API

All HTML, CSS, and JavaScript are served inline from `fakentp.py` with **zero external CDNs** so the dashboard works 100% offline on an isolated camera LAN.

- **`GET /`** — Dark-mode dashboard (auto-refreshes every 10 seconds):
  - Real UTC clock, Fake UTC sent, configured `OFFSET`, expected `CST-8` Camera OSD time, server uptime, and total requests served.
  - **Active Cameras** table grouped by client IP (request count, last seen local time + relative age, estimated polling interval, NTP version). Loopback `127.0.0.1` self-tests are automatically excluded.
  - **Recent Connection Log** (in-memory ring buffer, newest first).
  - **Run Self-Test** button that runs a live UDP NTP query against `127.0.0.1:PORT`.
- **`GET /api/status`** — Full JSON snapshot of server info, clocks, active cameras, and recent logs.
- **`POST /api/selftest`** — Executes a live UDP loopback NTP query and returns `{ ok, expected_offset, measured_offset, diff_seconds, fake_utc, real_utc }`.
- **`GET /health`** — Lightweight health endpoint returning HTTP `200` JSON `{ "status": "ok", "offset": -3600, "udp_port": 123, "uptime_seconds": ... }` (used by Docker `HEALTHCHECK`).

`OFFSET` is **strictly read-only** in the Web UI — there are no unauthenticated mutation endpoints.

---

## Verification & `--selftest`

Run the built-in UDP self-test inside the running container:

```bash
docker exec fake-ntp-server python /app/fakentp.py --selftest
```

Expected output (exit code `0` when measured offset is within ±2s of `OFFSET`, `1` otherwise):

```text
PASS: measured_offset=-3600.000s (expected=-3600s, diff=+0.000s) | real_utc=... | fake_utc=...
```

Inspect live logs (stdout is unbuffered and visible in Arcane Logs):

```bash
docker logs -f fake-ntp-server
```

---

## Camera Setup (TP-Link `TL-IPC485EP-AI4`)

1. Ensure the host firewall / LXC allows **UDP port `123`** from the camera VLAN/subnet (and that no other NTP daemon such as `chronyd` or `systemd-timesyncd` is bound to host UDP `123` on the same interface).
2. Log in to the camera web UI (or TP-Link IPC configuration tool) -> **System / Time Settings** -> **NTP Sync**:
   - Enable NTP synchronization.
   - Set **NTP Server Address** to the IP of your Docker host (the `frigate` LXC IP).
   - Set **Port** to `123`.
   - Set sync interval as desired (e.g., 30–60 minutes) and click **Sync / Test**.
3. Confirm the camera appears in the **Active Cameras** table at `http://<docker-host-ip>:8085` and that the camera's live OSD timestamp matches Cambodia `UTC+7`.

---

## Publishing & GHCR Visibility

Pushes to `main` and semver tags (`v*.*.*`) automatically build and publish multi-arch (`linux/amd64`, `linux/arm64`) images via `.github/workflows/docker-publish.yml`.

> **Important (First Push):** Newly published GHCR packages may default to **Private**. After the first workflow run completes:
> 1. Go to GitHub -> **Packages** -> **`fake-ntp-server`**.
> 2. Open **Package settings** -> **Danger Zone** -> **Change package visibility** -> select **Public**.
> 3. Once public, Arcane / Ansible can pull `ghcr.io/chimeng62/fake-ntp-server:latest` without registry credentials.

---

## Rollback (If Camera Timezone Is Ever Fixed)

If a future TP-Link firmware update adds proper `UTC+7` (`CST-7` / `ICT-7`) support:

1. In each camera's Time Settings, change the timezone to `UTC+7` (Bangkok / Phnom Penh / Hanoi) and point the NTP server back to your normal LAN NTP server (e.g. router gateway) or `pool.ntp.org`.
2. Verify the camera's OSD timestamp and ONVIF/SD-card timestamps match real UTC+7.
3. Stop and remove the `fake-ntp-server` stack from Arcane / `ansible-proxmox-stack`:
   ```bash
   docker compose down
   ```

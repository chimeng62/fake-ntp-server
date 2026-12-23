# Project Brief: `fake-ntp-server` (Docker + GHCR + Built-In Status Web UI)

Build a clean, public, Dockerized GitHub project called **`fake-ntp-server`** and publish its container image to GitHub Container Registry at:

```
ghcr.io/chimeng62/fake-ntp-server:latest
```

---

## 1. Background & Problem

- Camera: **TP-Link `TL-IPC485EP-AI4 1.0`** (China-market model, Chinese-only web UI, firmware `1.0.1 Build 230817 Rel.62120n`).
- Location: **Cambodia (UTC+7, no DST)**.
- Root cause (confirmed via ONVIF port 2020 `GetSystemDateAndTime`): `TimeZone.TZ = CST-8` (UTC+8, no DST). `SetSystemDateAndTime` silently ignores `CST-7`, `ICT-7`, `UTC-7`, and `<+07>-7`.
- Because NTP only carries UTC, the camera adds `+8h` locally and burns an OSD timestamp **1 hour ahead** of real Cambodia time.
- **Workaround:** Reply to NTP requests with **real UTC + `OFFSET`** (default **`-3600`** seconds). The camera adds `+8h` and lands on correct UTC+7 OSD time:
  ```
  real UTC 08:55:41 -> fake NTP sends 07:55:41 -> camera adds +8h -> OSD 15:55:41 (Cambodia UTC+7)
  ```
- **Known side effect (accepted):** Camera internal UTC is 1 hour behind, so SD-card recordings and ONVIF event timestamps are 1h off. Frigate uses the server clock, so Frigate recordings are unaffected.

---

## 2. End Goal / Integration Contract

The published image will be deployed via **Ansible** into **Arcane** (Docker Compose UI) running inside a **Debian 13 privileged Proxmox LXC** (`frigate` LXC, alongside Frigate and `hikvision-onvif-ir-bridge`).

Your `docker-compose.yml` **must** match this contract:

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

---

## 3. Core NTP Server Requirements (`fakentp.py`)

- **Python standard library only** (`os`, `socket`, `struct`, `time`, `threading`, `collections`, `datetime`, `json`, `http.server`, `signal`, `sys`) — zero `pip` dependencies.
- Base image: `python:3.12-slim` (or `python:3.13-slim`), install `tzdata` so `TZ` works accurately in log timestamps and the Web UI.
- UDP server listening on `0.0.0.0` port `PORT` (env var, default `123`).
- `OFFSET` env var (integer seconds, default `-3600`).
- Reference core NTP reply logic (preserve this protocol behavior):
  ```python
  NTP_EPOCH = 2208988800

  def to_ntp_ts(t: float) -> bytes:
      sec = int(t)
      return struct.pack("!II", sec + NTP_EPOCH, int((t - sec) * (2**32)))

  # On each UDP packet where len(data) >= 48:
  vn = (data[0] >> 3) & 7
  now = time.time() + OFFSET
  resp = struct.pack("!BBBb", (vn << 3) | 4, 2, 6, -20)   # mode 4 (server), stratum 2
  resp += struct.pack("!III", 0, 0, 0)                    # root delay, dispersion, ref id
  resp += to_ntp_ts(now)                                  # reference timestamp
  resp += data[40:48]                                     # originate = client transmit time
  resp += to_ntp_ts(now) + to_ntp_ts(now)                 # receive, transmit timestamps
  sock.sendto(resp, addr)
  ```
- Log every startup (bind port, `OFFSET`, `WEB_PORT`, real UTC, fake UTC) and every served request (local `TZ` timestamp, client IP, NTP version, fake UTC sent, offset) to stdout with `flush=True` (visible in Arcane Logs).
- Handle `SIGTERM` and `SIGINT` gracefully so `docker compose stop` / `restart` exits immediately without waiting for Docker's 10s kill timeout.
- Include a **`--selftest`** CLI flag that sends a real UDP NTP packet to `127.0.0.1:PORT`, calculates the measured offset vs real UTC, prints PASS/FAIL, and exits `0` if within ±2 seconds of `OFFSET` (else `1`). Usage:
  ```bash
  docker exec fake-ntp-server python /app/fakentp.py --selftest
  ```
- Note on self-test / internal health checks: do **not** pollute the "Active Cameras" table or connection log with `127.0.0.1` loopback self-tests (or clearly tag them separately / ignore loopback in camera stats).

---

## 4. Built-In Read-Only Web UI (Zero Dependencies)

Run a lightweight **read-only** HTTP server (`http.server.ThreadingHTTPServer`) in a background daemon thread on `WEB_PORT` (env var, default `8085`; set `0` to disable the Web UI cleanly).

### Endpoints
1. **`GET /`** — Clean dark-mode single-page HTML dashboard (all CSS & JS inline, **zero external CDNs**, works 100% offline on LAN, auto-refreshes every 10s via `fetch('/api/status')`):
   - **Top Status Banner:**
     - Real UTC clock
     - Fake UTC sent (`Real UTC + OFFSET`)
     - Configured `OFFSET` (e.g., `-3600s / -1h`)
     - Expected `CST-8` Camera OSD Time (`Fake UTC + 8h` — matches Cambodia UTC+7!)
     - Server uptime & total requests served
   - **Active Cameras Table (grouped by client IP):**
     - Client IP | Requests served | Last seen (local `TZ` timestamp + relative age, e.g., `3 min ago`) | Estimated polling interval (average delta between requests once 2+ packets received)
   - **Recent Connection Log** (in-memory thread-safe `collections.deque(maxlen=LOG_BUFFER_SIZE)`):
     - Local timestamp (`TZ`), Client IP, NTP version (`v3`/`v4`), Real UTC, Fake UTC sent, Offset
   - **One-click "Run Self-Test" button:** calls `POST /api/selftest`, queries `127.0.0.1:PORT` via UDP, and displays PASS/FAIL + measured offset inline.
2. **`GET /api/status`** — JSON payload with server info, clocks, uptime, total served, per-camera summary, and recent connection logs.
3. **`POST /api/selftest`** — runs the UDP loopback NTP query and returns JSON `{ ok, expected_offset, measured_offset, diff_seconds, fake_utc, real_utc }`.
4. **`GET /health`** — returns HTTP `200` JSON `{ "status": "ok", "offset": -3600, "udp_port": 123, "uptime_seconds": ... }` (use for Docker `HEALTHCHECK`).

Keep `OFFSET` **strictly read-only** in the Web UI (no edit endpoint or unauthenticated settings mutation; changing `OFFSET` happens declaratively via `compose.yaml` in Arcane/Ansible).

---

## 5. Required Project Structure

```text
fake-ntp-server/
├── fakentp.py                         # NTP UDP server + background Web UI + --selftest
├── Dockerfile                         # python:3.12-slim + tzdata, PYTHONUNBUFFERED=1, EXPOSE 123/udp 8085/tcp, HEALTHCHECK
├── docker-compose.yml                 # Matching the exact integration contract in Section 2
├── .github/
│   └── workflows/
│       └── docker-publish.yml         # Build & push multi-arch (linux/amd64, linux/arm64) to ghcr.io/chimeng62/fake-ntp-server:latest
├── .gitignore
└── README.md                          # Problem summary, quick start, env vars, --selftest, camera setup, rollback steps if TZ is ever fixed
```

### GitHub Actions Requirements (`.github/workflows/docker-publish.yml`)
- Trigger on push to `main` and semver tags (`v*.*.*`), plus `workflow_dispatch`.
- Build & push with `docker/setup-qemu-action`, `docker/setup-buildx-action`, `docker/login-action` (using `GITHUB_TOKEN`, `packages: write`), and `docker/build-push-action` for `linux/amd64,linux/arm64`.
- Tag `latest` on `main` (and version tag when pushed on `v*`).
- Make sure the GHCR package visibility is documented in `README.md` (set package to **Public** after first push if it defaults to Private).

---

## 6. Out of Scope — Do NOT Include

- The old bash interactive menu (`/usr/local/bin/fakentp`) or systemd unit (`fakentp.service`) — Docker + Arcane replaces both.
- Any database, persistent volumes, or pip packages.
- Any unauthenticated endpoint that modifies `OFFSET` or container state.

---

## 7. Verification Before Handing Back

1. Syntax/run check locally (`fakentp.py` with unprivileged test ports, e.g. `PORT=1123 WEB_PORT=18085`).
2. Confirm `--selftest` passes (`diff` within ±2s of `OFFSET`).
3. Confirm `GET /`, `GET /api/status`, `GET /health`, and `POST /api/selftest` all work and `127.0.0.1` self-tests do not pollute the Active Cameras table.
4. Confirm `docker build` succeeds and document the exact `image:` tag and `docker-compose.yml` to hand back to our Ansible repo (`ansible-proxmox-stack`).
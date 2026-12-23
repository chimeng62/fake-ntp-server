#!/usr/bin/env python3
"""Fake NTP server with configurable UTC offset and built-in read-only status Web UI.

Uses Python standard library only (zero external dependencies).
Designed for IP cameras with hardcoded timezones (e.g., CST-8 cameras deployed in UTC+7).
"""

from __future__ import annotations

import collections
import datetime
import http.server
import json
import os
import signal
import socket
import struct
import sys
import threading
import time
import urllib.error
import urllib.request
from typing import Any

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore[assignment]

NTP_EPOCH = 2208988800
UTC = datetime.timezone.utc
CST8_TZ = datetime.timezone(datetime.timedelta(hours=8), name="CST-8")


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw.strip())
    except ValueError:
        print(
            f"[warn] Invalid integer for {name}={raw!r}; falling back to {default}",
            flush=True,
        )
        return default


def get_local_tz() -> datetime.tzinfo:
    tz_name = os.environ.get("TZ", "").strip()
    if tz_name and ZoneInfo is not None:
        try:
            return ZoneInfo(tz_name)
        except Exception:
            pass
    return datetime.datetime.now().astimezone().tzinfo or UTC


def get_tz_label(tz: datetime.tzinfo) -> str:
    tz_env = os.environ.get("TZ", "").strip()
    if tz_env:
        return tz_env
    return datetime.datetime.now(tz).tzname() or "UTC"


def fmt_utc(ts: float) -> str:
    return datetime.datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%d %H:%M:%S UTC")


def fmt_iso_utc(ts: float) -> str:
    return datetime.datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def fmt_local(ts: float, tz: datetime.tzinfo) -> str:
    dt = datetime.datetime.fromtimestamp(ts, tz=tz)
    return dt.strftime("%Y-%m-%d %H:%M:%S %Z")


def fmt_cst8(ts: float) -> str:
    dt = datetime.datetime.fromtimestamp(ts, tz=CST8_TZ)
    return dt.strftime("%Y-%m-%d %H:%M:%S (UTC+8 OSD)")


def fmt_offset(seconds: int) -> str:
    sign = "+" if seconds >= 0 else "-"
    abs_s = abs(seconds)
    hours, rem = divmod(abs_s, 3600)
    minutes, secs = divmod(rem, 60)
    parts: list[str] = []
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    if secs or not parts:
        parts.append(f"{secs}s")
    return f"{seconds:+d}s ({sign}{''.join(parts)})"


def fmt_duration(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    if days > 0:
        return f"{days}d {hours}h {minutes}m"
    if hours > 0:
        return f"{hours}h {minutes}m {secs}s"
    if minutes > 0:
        return f"{minutes}m {secs}s"
    return f"{secs}s"


def fmt_ago(seconds: float) -> str:
    s = max(0, int(seconds))
    if s < 5:
        return "just now"
    if s < 60:
        return f"{s}s ago"
    if s < 3600:
        m = s // 60
        return f"{m} min ago"
    if s < 86400:
        h = s // 3600
        m = (s % 3600) // 60
        return f"{h}h {m}m ago" if m else f"{h}h ago"
    d = s // 86400
    return f"{d}d ago"


def is_loopback_ip(ip: str) -> bool:
    return ip == "127.0.0.1" or ip == "::1" or ip.startswith("127.")


def to_ntp_ts(t: float) -> bytes:
    sec = int(t)
    frac = int((t - sec) * (2**32)) & 0xFFFFFFFF
    return struct.pack("!II", (sec + NTP_EPOCH) & 0xFFFFFFFF, frac)


def from_ntp_ts(data: bytes) -> float:
    sec, frac = struct.unpack("!II", data)
    return (sec - NTP_EPOCH) + (frac / float(2**32))


def run_selftest(
    host: str = "127.0.0.1",
    port: int = 123,
    expected_offset: int = -3600,
    timeout: float = 3.0,
) -> dict[str, Any]:
    """Send a real UDP NTP client packet and compare server transmit time vs real UTC."""
    packet = bytearray(48)
    packet[0] = (0 << 6) | (4 << 3) | 3  # LI=0, VN=4, Mode=3 (client)
    t_send = time.time()
    packet[40:48] = to_ntp_ts(t_send)

    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client:
            client.settimeout(timeout)
            client.sendto(bytes(packet), (host, port))
            resp, _ = client.recvfrom(1024)
            t_recv = time.time()
    except OSError as exc:
        real_now = time.time()
        return {
            "ok": False,
            "expected_offset": expected_offset,
            "measured_offset": None,
            "diff_seconds": None,
            "fake_utc": None,
            "real_utc": fmt_utc(real_now),
            "error": f"UDP query to {host}:{port} failed: {exc}",
        }

    if len(resp) < 48:
        real_now = time.time()
        return {
            "ok": False,
            "expected_offset": expected_offset,
            "measured_offset": None,
            "diff_seconds": None,
            "fake_utc": None,
            "real_utc": fmt_utc(real_now),
            "error": f"Short NTP response ({len(resp)} bytes)",
        }

    real_mid = (t_send + t_recv) / 2.0
    fake_ts = from_ntp_ts(resp[40:48])
    measured_offset = fake_ts - real_mid
    diff_seconds = measured_offset - expected_offset
    ok = abs(diff_seconds) <= 2.0

    return {
        "ok": ok,
        "expected_offset": expected_offset,
        "measured_offset": round(measured_offset, 3),
        "diff_seconds": round(diff_seconds, 3),
        "fake_utc": fmt_utc(fake_ts),
        "real_utc": fmt_utc(real_mid),
    }


class ServerState:
    """Thread-safe runtime metrics and recent connection log."""

    def __init__(
        self,
        udp_port: int,
        web_port: int,
        offset: int,
        log_buffer_size: int,
        local_tz: datetime.tzinfo,
    ) -> None:
        self.udp_port = udp_port
        self.web_port = web_port
        self.offset = offset
        self.log_buffer_size = max(1, log_buffer_size)
        self.local_tz = local_tz
        self.tz_label = get_tz_label(local_tz)
        self.started_at = time.time()

        self._lock = threading.Lock()
        self._total_requests = 0
        self._cameras: dict[str, dict[str, Any]] = {}
        self._logs: collections.deque[dict[str, Any]] = collections.deque(
            maxlen=self.log_buffer_size
        )

    def record_request(
        self, client_ip: str, ntp_version: int, real_ts: float, fake_ts: float
    ) -> None:
        """Record a non-loopback NTP request in camera stats and recent logs."""
        local_str = fmt_local(real_ts, self.local_tz)
        real_str = fmt_utc(real_ts)
        fake_str = fmt_utc(fake_ts)

        with self._lock:
            self._total_requests += 1
            cam = self._cameras.get(client_ip)
            if cam is None:
                self._cameras[client_ip] = {
                    "ip": client_ip,
                    "requests": 1,
                    "first_seen": real_ts,
                    "last_seen": real_ts,
                    "last_seen_local": local_str,
                    "last_ntp_version": ntp_version,
                }
            else:
                cam["requests"] += 1
                cam["last_seen"] = real_ts
                cam["last_seen_local"] = local_str
                cam["last_ntp_version"] = ntp_version

            self._logs.append(
                {
                    "timestamp_local": local_str,
                    "timestamp_unix": round(real_ts, 3),
                    "client_ip": client_ip,
                    "ntp_version": f"v{ntp_version}",
                    "real_utc": real_str,
                    "fake_utc": fake_str,
                    "offset_seconds": self.offset,
                }
            )

    def health_snapshot(self) -> dict[str, Any]:
        return {
            "status": "ok",
            "offset": self.offset,
            "udp_port": self.udp_port,
            "uptime_seconds": round(time.time() - self.started_at, 1),
        }

    def status_snapshot(self) -> dict[str, Any]:
        now = time.time()
        fake_now = now + self.offset
        uptime = max(0.0, now - self.started_at)

        with self._lock:
            total_requests = self._total_requests
            cameras_raw = list(self._cameras.values())
            logs = list(reversed(self._logs))

        cameras_raw.sort(key=lambda c: c["last_seen"], reverse=True)
        cameras: list[dict[str, Any]] = []
        for cam in cameras_raw:
            req_count = cam["requests"]
            age = max(0.0, now - cam["last_seen"])
            avg_interval: float | None = None
            avg_interval_human = "—"
            if req_count >= 2:
                avg_interval = max(
                    0.0, (cam["last_seen"] - cam["first_seen"]) / (req_count - 1)
                )
                avg_interval_human = fmt_duration(avg_interval)

            cameras.append(
                {
                    "ip": cam["ip"],
                    "requests": req_count,
                    "first_seen_local": fmt_local(cam["first_seen"], self.local_tz),
                    "last_seen_local": cam["last_seen_local"],
                    "last_seen_unix": round(cam["last_seen"], 3),
                    "last_seen_ago_seconds": round(age, 1),
                    "last_seen_ago_human": fmt_ago(age),
                    "avg_interval_seconds": (
                        round(avg_interval, 1) if avg_interval is not None else None
                    ),
                    "avg_interval_human": avg_interval_human,
                    "last_ntp_version": f"v{cam['last_ntp_version']}",
                }
            )

        return {
            "server": {
                "udp_port": self.udp_port,
                "web_port": self.web_port,
                "offset_seconds": self.offset,
                "offset_human": fmt_offset(self.offset),
                "timezone": self.tz_label,
                "log_buffer_size": self.log_buffer_size,
                "started_at_utc": fmt_iso_utc(self.started_at),
                "started_at_local": fmt_local(self.started_at, self.local_tz),
                "uptime_seconds": round(uptime, 1),
                "uptime_human": fmt_duration(uptime),
                "total_requests": total_requests,
                "read_only": True,
            },
            "clocks": {
                "real_utc": fmt_utc(now),
                "fake_utc": fmt_utc(fake_now),
                "local_time": fmt_local(now, self.local_tz),
                "cst8_osd_time": fmt_cst8(fake_now),
                "unix_real": round(now, 3),
                "unix_fake": round(fake_now, 3),
            },
            "cameras": cameras,
            "logs": logs,
        }


DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>fake-ntp-server — Status Dashboard</title>
  <style>
    :root {
      --bg: #0b0f17;
      --surface: #121826;
      --surface-2: #182133;
      --border: #243047;
      --text: #e6edf7;
      --muted: #8ea0bc;
      --accent: #38bdf8;
      --accent-soft: rgba(56, 189, 248, 0.14);
      --green: #34d399;
      --green-soft: rgba(52, 211, 153, 0.15);
      --amber: #fbbf24;
      --amber-soft: rgba(251, 191, 36, 0.15);
      --red: #f87171;
      --red-soft: rgba(248, 113, 113, 0.16);
      --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", monospace;
      --sans: ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      padding: 24px 18px 48px;
      background: radial-gradient(circle at top right, #132038 0%, var(--bg) 52%);
      color: var(--text);
      font-family: var(--sans);
      line-height: 1.5;
    }
    .container {
      max-width: 1180px;
      margin: 0 auto;
    }
    header {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 14px;
      margin-bottom: 22px;
      padding-bottom: 16px;
      border-bottom: 1px solid var(--border);
    }
    .title-group {
      display: flex;
      align-items: center;
      gap: 12px;
    }
    .status-dot {
      width: 11px;
      height: 11px;
      border-radius: 50%;
      background: var(--green);
      box-shadow: 0 0 12px var(--green);
      flex-shrink: 0;
    }
    .status-dot.error {
      background: var(--red);
      box-shadow: 0 0 12px var(--red);
    }
    h1 {
      margin: 0;
      font-size: 1.35rem;
      font-weight: 700;
      letter-spacing: -0.01em;
    }
    .subtitle {
      font-size: 0.85rem;
      color: var(--muted);
      margin-top: 2px;
    }
    .header-actions {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 10px;
    }
    .pill {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 5px 10px;
      border-radius: 999px;
      font-size: 0.78rem;
      font-family: var(--mono);
      background: var(--surface-2);
      border: 1px solid var(--border);
      color: var(--muted);
    }
    .pill.readonly {
      color: var(--amber);
      background: var(--amber-soft);
      border-color: rgba(251, 191, 36, 0.35);
    }
    button {
      appearance: none;
      border: 1px solid var(--border);
      background: var(--surface-2);
      color: var(--text);
      padding: 8px 14px;
      border-radius: 8px;
      font-size: 0.86rem;
      font-weight: 600;
      cursor: pointer;
      transition: background 0.15s ease, border-color 0.15s ease, transform 0.06s ease;
    }
    button:hover:not(:disabled) {
      background: #202d45;
      border-color: var(--accent);
    }
    button:active:not(:disabled) { transform: translateY(1px); }
    button:disabled { opacity: 0.55; cursor: not-allowed; }
    button.primary {
      background: var(--accent-soft);
      border-color: rgba(56, 189, 248, 0.45);
      color: var(--accent);
    }
    button.primary:hover:not(:disabled) {
      background: rgba(56, 189, 248, 0.24);
    }
    .cards {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(210px, 1fr));
      gap: 14px;
      margin-bottom: 20px;
    }
    .card {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 15px 16px;
    }
    .card-label {
      font-size: 0.74rem;
      text-transform: uppercase;
      letter-spacing: 0.06em;
      color: var(--muted);
      margin-bottom: 6px;
    }
    .card-value {
      font-family: var(--mono);
      font-size: 1.05rem;
      font-weight: 600;
      color: var(--text);
      word-break: break-word;
    }
    .card-value.highlight { color: var(--green); }
    .card-value.accent { color: var(--accent); }
    .card-sub {
      font-size: 0.78rem;
      color: var(--muted);
      margin-top: 5px;
      font-family: var(--mono);
    }
    .selftest-panel {
      display: none;
      margin-bottom: 20px;
      padding: 14px 16px;
      border-radius: 12px;
      border: 1px solid var(--border);
      background: var(--surface);
      font-family: var(--mono);
      font-size: 0.85rem;
    }
    .selftest-panel.visible { display: block; }
    .selftest-panel.pass {
      border-color: rgba(52, 211, 153, 0.45);
      background: linear-gradient(90deg, var(--green-soft), var(--surface));
    }
    .selftest-panel.fail {
      border-color: rgba(248, 113, 113, 0.45);
      background: linear-gradient(90deg, var(--red-soft), var(--surface));
    }
    .badge {
      display: inline-block;
      padding: 2px 8px;
      border-radius: 6px;
      font-size: 0.76rem;
      font-weight: 700;
      font-family: var(--mono);
    }
    .badge.pass { background: var(--green-soft); color: var(--green); border: 1px solid rgba(52, 211, 153, 0.4); }
    .badge.fail { background: var(--red-soft); color: var(--red); border: 1px solid rgba(248, 113, 113, 0.4); }
    .badge.info { background: var(--accent-soft); color: var(--accent); border: 1px solid rgba(56, 189, 248, 0.35); }
    section {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 12px;
      margin-bottom: 20px;
      overflow: hidden;
    }
    .section-head {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      padding: 14px 16px;
      background: var(--surface-2);
      border-bottom: 1px solid var(--border);
    }
    .section-head h2 {
      margin: 0;
      font-size: 0.98rem;
      font-weight: 600;
    }
    .section-meta {
      font-size: 0.78rem;
      color: var(--muted);
      font-family: var(--mono);
    }
    .table-wrap {
      width: 100%;
      overflow-x: auto;
    }
    table {
      width: 100%;
      border-collapse: collapse;
      font-size: 0.86rem;
    }
    th, td {
      text-align: left;
      padding: 10px 16px;
      border-bottom: 1px solid rgba(36, 48, 71, 0.65);
      white-space: nowrap;
    }
    th {
      font-size: 0.73rem;
      text-transform: uppercase;
      letter-spacing: 0.05em;
      color: var(--muted);
      font-weight: 600;
    }
    tbody tr:last-child td { border-bottom: none; }
    tbody tr:hover { background: rgba(255, 255, 255, 0.02); }
    .mono { font-family: var(--mono); }
    .muted { color: var(--muted); }
    .empty {
      padding: 26px 16px;
      text-align: center;
      color: var(--muted);
      font-size: 0.88rem;
    }
    footer {
      text-align: center;
      color: var(--muted);
      font-size: 0.78rem;
      margin-top: 12px;
    }
  </style>
</head>
<body>
  <div class="container">
    <header>
      <div class="title-group">
        <span id="status-dot" class="status-dot" title="Server status"></span>
        <div>
          <h1>fake-ntp-server</h1>
          <div class="subtitle" id="server-subtitle">Loading status...</div>
        </div>
      </div>
      <div class="header-actions">
        <span class="pill readonly" title="Change OFFSET via docker-compose.yml / environment variables">READ-ONLY</span>
        <span class="pill" id="refresh-pill">Auto-refresh: 10s</span>
        <button type="button" id="refresh-btn">Refresh</button>
        <button type="button" class="primary" id="selftest-btn">Run Self-Test</button>
      </div>
    </header>

    <div class="cards">
      <div class="card">
        <div class="card-label">Real UTC Clock</div>
        <div class="card-value" id="real-utc">—</div>
        <div class="card-sub" id="local-time">Local: —</div>
      </div>
      <div class="card">
        <div class="card-label">Fake UTC Sent</div>
        <div class="card-value accent" id="fake-utc">—</div>
        <div class="card-sub">Real UTC + OFFSET</div>
      </div>
      <div class="card">
        <div class="card-label">Configured Offset</div>
        <div class="card-value" id="offset-val">—</div>
        <div class="card-sub" id="udp-port-sub">UDP Port: —</div>
      </div>
      <div class="card">
        <div class="card-label">Expected CST-8 Camera OSD</div>
        <div class="card-value highlight" id="cst8-osd">—</div>
        <div class="card-sub">Fake UTC + 8h (matches UTC+7)</div>
      </div>
      <div class="card">
        <div class="card-label">Uptime &amp; Requests</div>
        <div class="card-value" id="uptime-val">—</div>
        <div class="card-sub" id="total-req-sub">Total served: 0</div>
      </div>
    </div>

    <div id="selftest-panel" class="selftest-panel" role="status" aria-live="polite"></div>

    <section>
      <div class="section-head">
        <h2>Active Cameras</h2>
        <span class="section-meta" id="cameras-meta">0 clients (loopback self-tests excluded)</span>
      </div>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>Client IP</th>
              <th>Requests Served</th>
              <th>Last Seen</th>
              <th>Est. Polling Interval</th>
              <th>NTP Version</th>
            </tr>
          </thead>
          <tbody id="cameras-body">
            <tr><td colspan="5" class="empty">Waiting for NTP clients...</td></tr>
          </tbody>
        </table>
      </div>
    </section>

    <section>
      <div class="section-head">
        <h2>Recent Connection Log</h2>
        <span class="section-meta" id="logs-meta">0 / 200 entries</span>
      </div>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>Local Timestamp</th>
              <th>Client IP</th>
              <th>Version</th>
              <th>Real UTC</th>
              <th>Fake UTC Sent</th>
              <th>Offset</th>
            </tr>
          </thead>
          <tbody id="logs-body">
            <tr><td colspan="6" class="empty">No camera NTP packets recorded yet.</td></tr>
          </tbody>
        </table>
      </div>
    </section>

    <footer>
      Zero-dependency read-only status UI &middot; Offset is configured declaratively via container environment variables.
    </footer>
  </div>

  <script>
    const $ = (id) => document.getElementById(id);

    function esc(str) {
      return String(str ?? "")
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;");
    }

    async function fetchStatus() {
      try {
        const res = await fetch("/api/status", { cache: "no-store" });
        if (!res.ok) throw new Error("HTTP " + res.status);
        const data = await res.json();
        renderStatus(data);
        $("status-dot").classList.remove("error");
      } catch (err) {
        $("status-dot").classList.add("error");
        $("server-subtitle").textContent = "Disconnected: " + err.message;
      }
    }

    function renderStatus(data) {
      const s = data.server;
      const c = data.clocks;

      $("server-subtitle").textContent =
        `UDP :${s.udp_port} • Web :${s.web_port} • TZ ${s.timezone} • Started ${s.started_at_local}`;
      $("real-utc").textContent = c.real_utc;
      $("local-time").textContent = "Local: " + c.local_time;
      $("fake-utc").textContent = c.fake_utc;
      $("offset-val").textContent = s.offset_human;
      $("udp-port-sub").textContent = `UDP Port: ${s.udp_port} • Buffer: ${s.log_buffer_size}`;
      $("cst8-osd").textContent = c.cst8_osd_time;
      $("uptime-val").textContent = s.uptime_human;
      $("total-req-sub").textContent = `Total served: ${s.total_requests}`;

      const cams = data.cameras || [];
      $("cameras-meta").textContent =
        `${cams.length} client${cams.length === 1 ? "" : "s"} (loopback self-tests excluded)`;

      if (cams.length === 0) {
        $("cameras-body").innerHTML =
          '<tr><td colspan="5" class="empty">No cameras have queried this server yet.</td></tr>';
      } else {
        $("cameras-body").innerHTML = cams.map((cam) => `
          <tr>
            <td class="mono">${esc(cam.ip)}</td>
            <td class="mono">${esc(cam.requests)}</td>
            <td class="mono">${esc(cam.last_seen_local)} <span class="muted">(${esc(cam.last_seen_ago_human)})</span></td>
            <td class="mono">${esc(cam.avg_interval_human)}</td>
            <td><span class="badge info">${esc(cam.last_ntp_version)}</span></td>
          </tr>
        `).join("");
      }

      const logs = data.logs || [];
      $("logs-meta").textContent = `${logs.length} / ${s.log_buffer_size} entries`;

      if (logs.length === 0) {
        $("logs-body").innerHTML =
          '<tr><td colspan="6" class="empty">No camera NTP packets recorded yet.</td></tr>';
      } else {
        $("logs-body").innerHTML = logs.map((row) => `
          <tr>
            <td class="mono">${esc(row.timestamp_local)}</td>
            <td class="mono">${esc(row.client_ip)}</td>
            <td><span class="badge info">${esc(row.ntp_version)}</span></td>
            <td class="mono">${esc(row.real_utc)}</td>
            <td class="mono">${esc(row.fake_utc)}</td>
            <td class="mono">${row.offset_seconds >= 0 ? "+" : ""}${esc(row.offset_seconds)}s</td>
          </tr>
        `).join("");
      }
    }

    async function triggerSelfTest() {
      const btn = $("selftest-btn");
      const panel = $("selftest-panel");
      btn.disabled = true;
      btn.textContent = "Testing...";
      panel.className = "selftest-panel visible";
      panel.textContent = "Sending UDP NTP request to 127.0.0.1...";

      try {
        const res = await fetch("/api/selftest", { method: "POST" });
        const data = await res.json();
        const passed = Boolean(data.ok);
        panel.className = "selftest-panel visible " + (passed ? "pass" : "fail");

        if (data.error) {
          panel.innerHTML =
            `<span class="badge fail">FAIL</span> &nbsp; ${esc(data.error)}`;
        } else {
          const sign = data.measured_offset >= 0 ? "+" : "";
          const diffSign = data.diff_seconds >= 0 ? "+" : "";
          panel.innerHTML =
            `<span class="badge ${passed ? "pass" : "fail"}">${passed ? "PASS" : "FAIL"}</span> ` +
            `&nbsp; Measured offset: <strong>${sign}${esc(data.measured_offset)}s</strong> ` +
            `(expected ${data.expected_offset >= 0 ? "+" : ""}${esc(data.expected_offset)}s, ` +
            `diff ${diffSign}${esc(data.diff_seconds)}s) ` +
            `&middot; Real UTC: ${esc(data.real_utc)} &rarr; Fake UTC: ${esc(data.fake_utc)}`;
        }
      } catch (err) {
        panel.className = "selftest-panel visible fail";
        panel.innerHTML = `<span class="badge fail">FAIL</span> &nbsp; Request error: ${esc(err.message)}`;
      } finally {
        btn.disabled = false;
        btn.textContent = "Run Self-Test";
      }
    }

    $("refresh-btn").addEventListener("click", fetchStatus);
    $("selftest-btn").addEventListener("click", triggerSelfTest);

    fetchStatus();
    setInterval(fetchStatus, 10000);
  </script>
</body>
</html>
"""


def make_http_handler(state: ServerState) -> type[http.server.BaseHTTPRequestHandler]:
    class StatusHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            # Keep container stdout focused on NTP requests and lifecycle logs.
            return

        def _send_bytes(
            self, status: int, body: bytes, content_type: str
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._send_bytes(status, raw, "application/json; charset=utf-8")

        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path == "/":
                self._send_bytes(
                    200,
                    DASHBOARD_HTML.encode("utf-8"),
                    "text/html; charset=utf-8",
                )
            elif path == "/api/status":
                self._send_json(200, state.status_snapshot())
            elif path == "/health":
                self._send_json(200, state.health_snapshot())
            elif path == "/api/selftest":
                self._send_json(405, {"error": "Method not allowed; use POST"})
            else:
                self._send_json(404, {"error": "Not found"})

        def do_POST(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path == "/api/selftest":
                result = run_selftest(
                    host="127.0.0.1",
                    port=state.udp_port,
                    expected_offset=state.offset,
                )
                self._send_json(200, result)
            elif path in ("/", "/api/status", "/health"):
                self._send_json(405, {"error": "Method not allowed; use GET"})
            else:
                self._send_json(404, {"error": "Not found"})

        def do_PUT(self) -> None:  # noqa: N802
            self._send_json(405, {"error": "Read-only server"})

        def do_PATCH(self) -> None:  # noqa: N802
            self._send_json(405, {"error": "Read-only server"})

        def do_DELETE(self) -> None:  # noqa: N802
            self._send_json(405, {"error": "Read-only server"})

    return StatusHandler


class ReusableThreadingHTTPServer(http.server.ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def run_cli_selftest(port: int, offset: int) -> int:
    result = run_selftest(host="127.0.0.1", port=port, expected_offset=offset)
    if result.get("error"):
        print(f"FAIL: {result['error']}", flush=True)
        return 1
    status = "PASS" if result["ok"] else "FAIL"
    print(
        f"{status}: measured_offset={result['measured_offset']:+.3f}s "
        f"(expected={result['expected_offset']:+d}s, diff={result['diff_seconds']:+.3f}s) | "
        f"real_utc={result['real_utc']} | fake_utc={result['fake_utc']}",
        flush=True,
    )
    return 0 if result["ok"] else 1


def run_cli_healthcheck(port: int, web_port: int, offset: int) -> int:
    if web_port > 0:
        url = f"http://127.0.0.1:{web_port}/health"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(url, timeout=3.0) as resp:
                if resp.status != 200:
                    return 1
                data = json.loads(resp.read().decode("utf-8"))
                return 0 if data.get("status") == "ok" else 1
        except (urllib.error.URLError, OSError, ValueError):
            return 1
    return run_cli_selftest(port=port, offset=offset)


def run_server(port: int, offset: int, web_port: int, log_buffer_size: int) -> int:
    if hasattr(time, "tzset"):
        try:
            time.tzset()
        except Exception:
            pass

    local_tz = get_local_tz()
    state = ServerState(
        udp_port=port,
        web_port=web_port,
        offset=offset,
        log_buffer_size=log_buffer_size,
        local_tz=local_tz,
    )

    stop_event = threading.Event()

    def _handle_signal(signum: int, _frame: Any) -> None:
        sig_name = signal.Signals(signum).name
        print(f"[shutdown] Received {sig_name}; stopping fake-ntp-server...", flush=True)
        stop_event.set()

    signal.signal(signal.SIGINT, _handle_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_signal)

    udp_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    udp_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    udp_sock.bind(("0.0.0.0", port))
    udp_sock.settimeout(0.5)

    httpd: ReusableThreadingHTTPServer | None = None
    http_thread: threading.Thread | None = None

    if web_port > 0:
        handler_cls = make_http_handler(state)
        httpd = ReusableThreadingHTTPServer(("0.0.0.0", web_port), handler_cls)
        http_thread = threading.Thread(
            target=httpd.serve_forever,
            kwargs={"poll_interval": 0.25},
            name="web-ui",
            daemon=True,
        )
        http_thread.start()

    now = time.time()
    fake_now = now + offset
    web_desc = f"http://0.0.0.0:{web_port}" if web_port > 0 else "disabled"
    print(
        f"[startup] fake-ntp-server listening on 0.0.0.0:{port}/udp | "
        f"OFFSET={fmt_offset(offset)} | WEB_PORT={web_port} ({web_desc}) | "
        f"TZ={state.tz_label} | LOG_BUFFER_SIZE={state.log_buffer_size}",
        flush=True,
    )
    print(
        f"[startup] Real UTC: {fmt_utc(now)} | Fake UTC: {fmt_utc(fake_now)} | "
        f"Expected CST-8 OSD: {fmt_cst8(fake_now)}",
        flush=True,
    )

    try:
        while not stop_event.is_set():
            try:
                data, addr = udp_sock.recvfrom(1024)
            except socket.timeout:
                continue
            except OSError:
                if stop_event.is_set():
                    break
                raise

            if len(data) < 48:
                continue

            vn = (data[0] >> 3) & 7
            real_now = time.time()
            fake_now = real_now + offset

            resp = struct.pack("!BBBb", (vn << 3) | 4, 2, 6, -20)
            resp += struct.pack("!III", 0, 0, 0)
            resp += to_ntp_ts(fake_now)
            resp += data[40:48]
            resp += to_ntp_ts(fake_now) + to_ntp_ts(fake_now)
            udp_sock.sendto(resp, addr)

            client_ip = addr[0]
            if is_loopback_ip(client_ip):
                continue

            state.record_request(client_ip, vn, real_now, fake_now)
            print(
                f"[{fmt_local(real_now, local_tz)}] client={client_ip} "
                f"ntp=v{vn} fake_utc={fmt_utc(fake_now)} offset={offset:+d}s",
                flush=True,
            )
    finally:
        udp_sock.close()
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        if http_thread is not None:
            http_thread.join(timeout=2.0)
        print("[shutdown] fake-ntp-server stopped cleanly.", flush=True)

    return 0


def main(argv: list[str]) -> int:
    port = _env_int("PORT", 123)
    offset = _env_int("OFFSET", -3600)
    web_port = _env_int("WEB_PORT", 8085)
    log_buffer_size = _env_int("LOG_BUFFER_SIZE", 200)

    if "--selftest" in argv:
        return run_cli_selftest(port=port, offset=offset)
    if "--healthcheck" in argv:
        return run_cli_healthcheck(port=port, web_port=web_port, offset=offset)

    return run_server(
        port=port,
        offset=offset,
        web_port=web_port,
        log_buffer_size=log_buffer_size,
    )


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

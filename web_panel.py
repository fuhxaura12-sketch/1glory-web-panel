#!/usr/bin/env python3
"""
FuHx Glory Web Panel
Zero-dependency multi-session web manager for main.py.
Each session runs main.py in an isolated working directory with its own
accounts.json, FF_BOT_REGION, and FF_BOT_CLAN environment variables.
"""

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
MAIN_SCRIPT = os.path.join(BASE_DIR, "main.py")
SESSIONS_DIR = os.path.join(BASE_DIR, "sessions")

REGIONS = [
    ("BD", "Bangladesh"),
    ("IND", "India"),
    ("ME", "Middle East"),
    ("ID", "Indonesia"),
    ("VN", "Vietnam"),
    ("TH", "Thailand"),
    ("PK", "Pakistan"),
    ("TW", "Taiwan"),
    ("RU", "Russia"),
    ("SAC", "South America"),
    ("BR", "Brazil"),
    ("NA", "North America"),
    ("SG", "Singapore"),
    ("US", "United States"),
]
VALID_REGION_CODES = {code for code, _ in REGIONS}

ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]|\x1b\][^\x07]*\x07")


def strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text)


class BotSession:
    """Represents a single isolated bot instance running main.py."""

    def __init__(self, session_id: str, region: str, guild_id: str, name: str = "", created_at: float | None = None):
        self.id = session_id
        self.region = region
        self.guild_id = str(guild_id)
        self.name = name.strip() or f"{region}-{self.guild_id}"
        self.created_at = created_at or time.time()
        self.dir = os.path.join(SESSIONS_DIR, self.id)
        self.meta_path = os.path.join(self.dir, "session.json")
        self.log_path = os.path.join(self.dir, "bot.log")
        self.accounts_path = os.path.join(self.dir, "accounts.json")

        self.lock = threading.Lock()
        self.proc: subprocess.Popen | None = None
        self.started_at: float | None = None
        self.stopped_at: float | None = None
        self.exit_code: int | None = None
        self.logs: deque[str] = deque(maxlen=600)
        self._load_tail_logs()

    def _load_tail_logs(self):
        if os.path.isfile(self.log_path):
            try:
                with open(self.log_path, "r", encoding="utf-8", errors="replace") as f:
                    for line in deque(f, maxlen=600):
                        self.logs.append(line.rstrip("\r\n"))
            except Exception:
                pass

    def save_meta(self):
        os.makedirs(self.dir, exist_ok=True)
        tmp = self.meta_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "id": self.id,
                    "name": self.name,
                    "region": self.region,
                    "guild_id": self.guild_id,
                    "created_at": self.created_at,
                },
                f,
                indent=2,
            )
        os.replace(tmp, self.meta_path)

    def is_running(self) -> bool:
        with self.lock:
            return self.proc is not None and self.proc.poll() is None

    def get_accounts_count(self) -> int:
        if not os.path.isfile(self.accounts_path):
            return 0
        try:
            with open(self.accounts_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return len(data) if isinstance(data, list) else 0
        except Exception:
            return 0

    def start(self) -> tuple[bool, str]:
        with self.lock:
            if self.proc is not None and self.proc.poll() is None:
                return False, "Session is already running"

            os.makedirs(self.dir, exist_ok=True)
            self.save_meta()

            env = os.environ.copy()
            env["FF_BOT_REGION"] = self.region
            env["FF_BOT_CLAN"] = self.guild_id
            env["PYTHONUNBUFFERED"] = "1"
            env["PYTHONIOENCODING"] = "utf-8"

            # If accounts.json already exists with accounts, skip regeneration on manual restart
            if self.get_accounts_count() > 0:
                env["FF_BOT_GENERATED"] = "1"
            else:
                env.pop("FF_BOT_GENERATED", None)

            popen_kwargs: dict = {
                "cwd": self.dir,
                "env": env,
                "stdout": subprocess.PIPE,
                "stderr": subprocess.STDOUT,
                "stdin": subprocess.DEVNULL,
                "bufsize": 1,
                "text": True,
                "encoding": "utf-8",
                "errors": "replace",
            }
            if os.name == "posix":
                popen_kwargs["start_new_session"] = True

            self.proc = subprocess.Popen([sys.executable, "-u", MAIN_SCRIPT], **popen_kwargs)
            self.started_at = time.time()
            self.stopped_at = None
            self.exit_code = None

            t = threading.Thread(target=self._read_output, args=(self.proc,), daemon=True)
            t.start()
            return True, "Started"

    def _read_output(self, proc: subprocess.Popen):
        log_file = None
        try:
            log_file = open(self.log_path, "a", encoding="utf-8", errors="replace")
            if proc.stdout is not None:
                for raw_line in proc.stdout:
                    clean = strip_ansi(raw_line.rstrip("\r\n"))
                    with self.lock:
                        self.logs.append(clean)
                    log_file.write(clean + "\n")
                    log_file.flush()
        except Exception as e:
            with self.lock:
                self.logs.append(f"[PANEL] Log reader error: {e}")
        finally:
            if log_file is not None:
                try:
                    log_file.close()
                except Exception:
                    pass
            code = proc.wait()
            with self.lock:
                if self.proc is proc:
                    self.exit_code = code
                    self.stopped_at = time.time()
                    self.logs.append(f"[PANEL] Process exited with code {code}")

    def stop(self) -> tuple[bool, str]:
        with self.lock:
            proc = self.proc
            if proc is None or proc.poll() is not None:
                return False, "Session is not running"

        try:
            if os.name == "posix":
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            else:
                proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                if os.name == "posix":
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                else:
                    proc.kill()
                proc.wait(timeout=3)
        except ProcessLookupError:
            pass
        except Exception as e:
            return False, str(e)

        with self.lock:
            self.stopped_at = time.time()
            if self.exit_code is None:
                self.exit_code = proc.poll()
            self.logs.append("[PANEL] Session stopped by user")
        return True, "Stopped"

    def to_dict(self) -> dict:
        with self.lock:
            running = self.proc is not None and self.proc.poll() is None
            pid = self.proc.pid if running and self.proc else None
            uptime = int(time.time() - self.started_at) if running and self.started_at else 0
            status = "running" if running else ("stopped" if self.started_at is None else "exited")
            exit_code = self.exit_code
        return {
            "id": self.id,
            "name": self.name,
            "region": self.region,
            "guild_id": self.guild_id,
            "status": status,
            "pid": pid,
            "uptime": uptime,
            "accounts_count": self.get_accounts_count(),
            "created_at": self.created_at,
            "exit_code": exit_code,
        }

    def get_logs(self, tail: int = 250) -> list[str]:
        with self.lock:
            if tail <= 0 or tail >= len(self.logs):
                return list(self.logs)
            return list(self.logs)[-tail:]


class SessionManager:
    """Manages all BotSession instances."""

    def __init__(self):
        self.lock = threading.Lock()
        self.sessions: dict[str, BotSession] = {}
        os.makedirs(SESSIONS_DIR, exist_ok=True)
        self._load_existing()

    def _load_existing(self):
        if not os.path.isdir(SESSIONS_DIR):
            return
        for entry in sorted(os.listdir(SESSIONS_DIR)):
            meta_path = os.path.join(SESSIONS_DIR, entry, "session.json")
            if os.path.isfile(meta_path):
                try:
                    with open(meta_path, "r", encoding="utf-8") as f:
                        meta = json.load(f)
                    sess = BotSession(
                        session_id=meta["id"],
                        region=meta["region"],
                        guild_id=meta["guild_id"],
                        name=meta.get("name", ""),
                        created_at=meta.get("created_at"),
                    )
                    self.sessions[sess.id] = sess
                except Exception:
                    pass

    def create_and_start(self, region: str, guild_id: str, name: str = "") -> BotSession:
        region = region.strip().upper()
        guild_id = guild_id.strip()
        if region not in VALID_REGION_CODES:
            raise ValueError(f"Invalid server region: {region}")
        if not guild_id.isdigit():
            raise ValueError("Guild ID must contain numbers only")

        sid = f"{region.lower()}_{guild_id}_{uuid.uuid4().hex[:6]}"
        sess = BotSession(session_id=sid, region=region, guild_id=guild_id, name=name)
        sess.save_meta()
        with self.lock:
            self.sessions[sid] = sess
        sess.start()
        return sess

    def get(self, sid: str) -> BotSession | None:
        with self.lock:
            return self.sessions.get(sid)

    def list_all(self) -> list[dict]:
        with self.lock:
            items = list(self.sessions.values())
        items.sort(key=lambda s: s.created_at, reverse=True)
        return [s.to_dict() for s in items]

    def delete(self, sid: str) -> tuple[bool, str]:
        with self.lock:
            sess = self.sessions.pop(sid, None)
        if sess is None:
            return False, "Session not found"
        if sess.is_running():
            sess.stop()
        shutil.rmtree(sess.dir, ignore_errors=True)
        return True, "Deleted"

    def stop_all(self):
        with self.lock:
            items = list(self.sessions.values())
        for sess in items:
            if sess.is_running():
                sess.stop()


MANAGER = SessionManager()


HTML_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>FuHx Glory Panel</title>
  <style>
    :root {
      --bg: #0b0f17;
      --panel: #131a26;
      --panel-2: #1a2333;
      --border: #263248;
      --text: #e6edf7;
      --muted: #8b9bb4;
      --accent: #38bdf8;
      --accent-2: #22c55e;
      --danger: #ef4444;
      --warn: #f59e0b;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Inter, sans-serif;
      background: var(--bg);
      color: var(--text);
      min-height: 100vh;
    }
    .container {
      max-width: 1120px;
      margin: 0 auto;
      padding: 20px 16px 40px;
    }
    .topbar {
      display: flex;
      flex-wrap: wrap;
      gap: 14px;
      align-items: center;
      justify-content: space-between;
      padding: 16px 20px;
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 14px;
      margin-bottom: 18px;
    }
    .brand h1 {
      margin: 0;
      font-size: 20px;
      letter-spacing: 0.4px;
      display: flex;
      align-items: center;
      gap: 10px;
    }
    .brand .tag {
      font-size: 11px;
      padding: 3px 8px;
      border-radius: 999px;
      background: rgba(56, 189, 248, 0.14);
      color: var(--accent);
      border: 1px solid rgba(56, 189, 248, 0.35);
    }
    .brand p {
      margin: 4px 0 0;
      color: var(--muted);
      font-size: 13px;
    }
    .stats {
      display: flex;
      gap: 12px;
      align-items: center;
      flex-wrap: wrap;
    }
    .stat-pill {
      background: var(--panel-2);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 8px 12px;
      font-size: 13px;
      color: var(--muted);
    }
    .stat-pill strong { color: var(--text); }
    .btn {
      border: none;
      border-radius: 10px;
      padding: 10px 16px;
      font-size: 14px;
      font-weight: 600;
      cursor: pointer;
      transition: opacity 0.15s, transform 0.1s;
      display: inline-flex;
      align-items: center;
      gap: 6px;
    }
    .btn:active { transform: scale(0.98); }
    .btn:disabled { opacity: 0.5; cursor: not-allowed; }
    .btn-primary { background: var(--accent); color: #06131f; }
    .btn-success { background: var(--accent-2); color: #052010; }
    .btn-danger { background: rgba(239, 68, 68, 0.18); color: #fca5a5; border: 1px solid rgba(239, 68, 68, 0.4); }
    .btn-ghost { background: var(--panel-2); color: var(--text); border: 1px solid var(--border); }
    .btn-sm { padding: 7px 11px; font-size: 12px; border-radius: 8px; }

    .grid {
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(310px, 1fr));
      gap: 14px;
    }
    .card {
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 16px;
      display: flex;
      flex-direction: column;
      gap: 12px;
    }
    .card.active-log {
      border-color: var(--accent);
      box-shadow: 0 0 0 1px rgba(56, 189, 248, 0.35);
    }
    .card-head {
      display: flex;
      justify-content: space-between;
      align-items: flex-start;
      gap: 10px;
    }
    .card-title {
      font-size: 16px;
      font-weight: 700;
      word-break: break-word;
    }
    .card-sub {
      font-size: 12px;
      color: var(--muted);
      margin-top: 2px;
    }
    .badge {
      font-size: 11px;
      font-weight: 700;
      text-transform: uppercase;
      padding: 4px 9px;
      border-radius: 999px;
      white-space: nowrap;
    }
    .badge-running { background: rgba(34, 197, 94, 0.16); color: #4ade80; border: 1px solid rgba(34, 197, 94, 0.4); }
    .badge-stopped { background: rgba(139, 155, 180, 0.15); color: var(--muted); border: 1px solid var(--border); }
    .badge-exited { background: rgba(245, 158, 11, 0.16); color: #fbbf24; border: 1px solid rgba(245, 158, 11, 0.4); }

    .meta-grid {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 8px;
      background: var(--panel-2);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 10px 12px;
      font-size: 12px;
    }
    .meta-item span { display: block; color: var(--muted); font-size: 11px; }
    .meta-item strong { color: var(--text); font-size: 13px; }

    .card-actions {
      display: flex;
      gap: 8px;
      flex-wrap: wrap;
    }
    .empty {
      background: var(--panel);
      border: 1px dashed var(--border);
      border-radius: 14px;
      padding: 42px 20px;
      text-align: center;
      color: var(--muted);
    }
    .empty h3 { margin: 0 0 8px; color: var(--text); }

    .log-panel {
      margin-top: 20px;
      background: #070a10;
      border: 1px solid var(--border);
      border-radius: 14px;
      overflow: hidden;
      display: none;
    }
    .log-panel.open { display: block; }
    .log-head {
      background: var(--panel);
      border-bottom: 1px solid var(--border);
      padding: 12px 16px;
      display: flex;
      justify-content: space-between;
      align-items: center;
      flex-wrap: wrap;
      gap: 10px;
    }
    .log-body {
      padding: 14px 16px;
      font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
      font-size: 12px;
      line-height: 1.5;
      color: #cbd5e1;
      height: 360px;
      overflow-y: auto;
      white-space: pre-wrap;
      word-break: break-word;
    }

    /* Modal */
    .modal-backdrop {
      position: fixed;
      inset: 0;
      background: rgba(0, 0, 0, 0.72);
      display: none;
      align-items: center;
      justify-content: center;
      padding: 16px;
      z-index: 50;
    }
    .modal-backdrop.open { display: flex; }
    .modal {
      width: 100%;
      max-width: 430px;
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 16px;
      padding: 20px;
    }
    .modal h2 { margin: 0 0 6px; font-size: 18px; }
    .modal p { margin: 0 0 16px; font-size: 13px; color: var(--muted); }
    .field { margin-bottom: 14px; }
    .field label {
      display: block;
      font-size: 12px;
      font-weight: 600;
      color: var(--muted);
      margin-bottom: 6px;
    }
    .field input, .field select {
      width: 100%;
      background: var(--panel-2);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 10px 12px;
      color: var(--text);
      font-size: 14px;
      outline: none;
    }
    .field input:focus, .field select:focus {
      border-color: var(--accent);
    }
    .err-msg {
      color: #fca5a5;
      font-size: 13px;
      margin-bottom: 12px;
      display: none;
    }
    .modal-actions {
      display: flex;
      justify-content: flex-end;
      gap: 10px;
      margin-top: 8px;
    }
  </style>
</head>
<body>
  <div class="container">
    <div class="topbar">
      <div class="brand">
        <h1>FuHx Glory Panel <span class="tag">@always_FuHx</span></h1>
        <p>Single web dashboard for multi-server Guild Glory sessions</p>
      </div>
      <div class="stats">
        <div class="stat-pill">Running: <strong id="statRunning">0</strong></div>
        <div class="stat-pill">Total Accounts: <strong id="statAccounts">0</strong></div>
        <button class="btn btn-primary" onclick="openModal()">+ Create Server</button>
      </div>
    </div>

    <div id="sessionsContainer"></div>

    <div id="logPanel" class="log-panel">
      <div class="log-head">
        <div>
          <strong id="logTitle">Session Logs</strong>
          <span id="logSubtitle" style="color: var(--muted); font-size: 12px; margin-left: 8px;"></span>
        </div>
        <div style="display:flex; gap:8px; align-items:center;">
          <label style="font-size:12px; color:var(--muted); display:flex; align-items:center; gap:5px; cursor:pointer;">
            <input type="checkbox" id="autoScroll" checked /> Auto-scroll
          </label>
          <button class="btn btn-ghost btn-sm" onclick="closeLogs()">Close</button>
        </div>
      </div>
      <div id="logBody" class="log-body">Loading...</div>
    </div>
  </div>

  <!-- Create Server Modal -->
  <div id="modalBackdrop" class="modal-backdrop">
    <div class="modal">
      <h2>Create Server Session</h2>
      <p>Select a server region and enter Guild ID. The bot will generate accounts and start automatically.</p>
      <div id="formErr" class="err-msg"></div>
      <form id="createForm" onsubmit="submitCreate(event)">
        <div class="field">
          <label for="regionInput">Server (Region)</label>
          <select id="regionInput" required></select>
        </div>
        <div class="field">
          <label for="guildInput">Guild / Clan ID</label>
          <input id="guildInput" type="text" inputmode="numeric" pattern="[0-9]+" placeholder="e.g. 3045128901" required />
        </div>
        <div class="field">
          <label for="nameInput">Session Label (Optional)</label>
          <input id="nameInput" type="text" placeholder="e.g. BD Main Guild" />
        </div>
        <div class="modal-actions">
          <button type="button" class="btn btn-ghost" onclick="closeModal()">Cancel</button>
          <button type="submit" id="createBtn" class="btn btn-success">Start Bot</button>
        </div>
      </form>
    </div>
  </div>

  <script>
    const REGIONS = __REGIONS_JSON__;
    let activeLogId = null;

    function initRegions() {
      const sel = document.getElementById("regionInput");
      sel.innerHTML = REGIONS.map(([code, name]) =>
        `<option value="${code}">${name} (${code})</option>`
      ).join("");
    }

    function fmtUptime(sec) {
      if (!sec || sec <= 0) return "-";
      const h = Math.floor(sec / 3600);
      const m = Math.floor((sec % 3600) / 60);
      const s = sec % 60;
      if (h > 0) return `${h}h ${m}m ${s}s`;
      if (m > 0) return `${m}m ${s}s`;
      return `${s}s`;
    }

    function esc(str) {
      return String(str).replace(/[&<>"']/g, c => ({
        "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
      }[c]));
    }

    function openModal() {
      document.getElementById("formErr").style.display = "none";
      document.getElementById("guildInput").value = "";
      document.getElementById("nameInput").value = "";
      document.getElementById("modalBackdrop").classList.add("open");
      setTimeout(() => document.getElementById("guildInput").focus(), 50);
    }

    function closeModal() {
      document.getElementById("modalBackdrop").classList.remove("open");
    }

    async function submitCreate(e) {
      e.preventDefault();
      const errEl = document.getElementById("formErr");
      const btn = document.getElementById("createBtn");
      const region = document.getElementById("regionInput").value;
      const guild_id = document.getElementById("guildInput").value.trim();
      const name = document.getElementById("nameInput").value.trim();

      errEl.style.display = "none";
      btn.disabled = true;
      btn.textContent = "Starting...";

      try {
        const res = await fetch("/api/sessions", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ region, guild_id, name })
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.error || "Failed to start session");
        closeModal();
        activeLogId = data.session.id;
        await refreshSessions();
        openLogs(data.session.id, data.session.name, data.session.region, data.session.guild_id);
      } catch (err) {
        errEl.textContent = err.message;
        errEl.style.display = "block";
      } finally {
        btn.disabled = false;
        btn.textContent = "Start Bot";
      }
    }

    async function actionSession(id, action) {
      await fetch(`/api/sessions/${encodeURIComponent(id)}/${action}`, { method: "POST" });
      await refreshSessions();
      if (activeLogId === id) await refreshLogs();
    }

    async function deleteSession(id) {
      await fetch(`/api/sessions/${encodeURIComponent(id)}`, { method: "DELETE" });
      if (activeLogId === id) closeLogs();
      await refreshSessions();
    }

    function openLogs(id, name, region, guildId) {
      activeLogId = id;
      document.getElementById("logTitle").textContent = name || id;
      document.getElementById("logSubtitle").textContent = `${region} · Guild ${guildId}`;
      document.getElementById("logPanel").classList.add("open");
      refreshLogs();
      refreshSessions();
    }

    function closeLogs() {
      activeLogId = null;
      document.getElementById("logPanel").classList.remove("open");
      refreshSessions();
    }

    async function refreshLogs() {
      if (!activeLogId) return;
      try {
        const res = await fetch(`/api/sessions/${encodeURIComponent(activeLogId)}/logs?tail=300`);
        if (!res.ok) return;
        const data = await res.json();
        const el = document.getElementById("logBody");
        el.textContent = data.logs.length ? data.logs.join("\\n") : "Waiting for output...";
        if (document.getElementById("autoScroll").checked) {
          el.scrollTop = el.scrollHeight;
        }
      } catch (_) {}
    }

    async function refreshSessions() {
      try {
        const res = await fetch("/api/sessions");
        const data = await res.json();
        const list = data.sessions || [];

        const runningCount = list.filter(s => s.status === "running").length;
        const totalAccounts = list.reduce((a, b) => a + (b.accounts_count || 0), 0);
        document.getElementById("statRunning").textContent = runningCount;
        document.getElementById("statAccounts").textContent = totalAccounts;

        const container = document.getElementById("sessionsContainer");
        if (!list.length) {
          container.innerHTML = `
            <div class="empty">
              <h3>No Server Sessions Yet</h3>
              <p>Click <strong>+ Create Server</strong> above to select a server &amp; Guild ID and start a bot session.</p>
            </div>`;
          return;
        }

        container.innerHTML = `<div class="grid">${list.map(s => {
          const isRun = s.status === "running";
          const badgeClass = isRun ? "badge-running" : (s.status === "exited" ? "badge-exited" : "badge-stopped");
          const activeClass = activeLogId === s.id ? "active-log" : "";
          return `
            <div class="card ${activeClass}">
              <div class="card-head">
                <div>
                  <div class="card-title">${esc(s.name)}</div>
                  <div class="card-sub">ID: ${esc(s.id)}</div>
                </div>
                <span class="badge ${badgeClass}">${esc(s.status)}</span>
              </div>
              <div class="meta-grid">
                <div class="meta-item"><span>Server</span><strong>${esc(s.region)}</strong></div>
                <div class="meta-item"><span>Guild ID</span><strong>${esc(s.guild_id)}</strong></div>
                <div class="meta-item"><span>Accounts</span><strong>${s.accounts_count}</strong></div>
                <div class="meta-item"><span>Uptime</span><strong>${fmtUptime(s.uptime)}</strong></div>
              </div>
              <div class="card-actions">
                <button class="btn btn-ghost btn-sm" onclick="openLogs('${esc(s.id)}','${esc(s.name)}','${esc(s.region)}','${esc(s.guild_id)}')">Logs</button>
                ${isRun
                  ? `<button class="btn btn-danger btn-sm" onclick="actionSession('${esc(s.id)}','stop')">Stop</button>`
                  : `<button class="btn btn-success btn-sm" onclick="actionSession('${esc(s.id)}','start')">Start</button>`
                }
                <button class="btn btn-danger btn-sm" onclick="deleteSession('${esc(s.id)}')">Delete</button>
              </div>
            </div>`;
        }).join("")}</div>`;
      } catch (_) {}
    }

    initRegions();
    refreshSessions();
    setInterval(refreshSessions, 3000);
    setInterval(refreshLogs, 2000);
  </script>
</body>
</html>
""".replace("__REGIONS_JSON__", json.dumps(REGIONS))


class PanelHandler(BaseHTTPRequestHandler):
    """HTTP request handler for the web panel and JSON API."""

    def log_message(self, format, *args):
        # Suppress noisy per-request HTTP logs in terminal
        return

    def _send_json(self, status: int, payload: dict):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, html: str):
        body = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        return json.loads(raw.decode("utf-8"))

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/" or path == "/index.html":
            self._send_html(HTML_PAGE)
            return

        if path == "/health":
            self._send_json(200, {"status": "ok"})
            return

        if path == "/api/sessions":
            self._send_json(200, {"sessions": MANAGER.list_all()})
            return

        m = re.match(r"^/api/sessions/([^/]+)/logs$", path)
        if m:
            sid = m.group(1)
            sess = MANAGER.get(sid)
            if not sess:
                self._send_json(404, {"error": "Session not found"})
                return
            tail = 250
            if "tail=" in parsed.query:
                try:
                    tail = int(parsed.query.split("tail=")[1].split("&")[0])
                except ValueError:
                    pass
            self._send_json(200, {"logs": sess.get_logs(tail)})
            return

        self._send_json(404, {"error": "Not found"})

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/api/sessions":
            try:
                body = self._read_json_body()
                sess = MANAGER.create_and_start(
                    region=body.get("region", ""),
                    guild_id=str(body.get("guild_id", "")),
                    name=body.get("name", ""),
                )
                self._send_json(201, {"session": sess.to_dict()})
            except ValueError as e:
                self._send_json(400, {"error": str(e)})
            except Exception as e:
                self._send_json(500, {"error": str(e)})
            return

        m = re.match(r"^/api/sessions/([^/]+)/(start|stop)$", path)
        if m:
            sid, action = m.group(1), m.group(2)
            sess = MANAGER.get(sid)
            if not sess:
                self._send_json(404, {"error": "Session not found"})
                return
            ok, msg = sess.start() if action == "start" else sess.stop()
            self._send_json(200 if ok else 400, {"ok": ok, "message": msg, "session": sess.to_dict()})
            return

        self._send_json(404, {"error": "Not found"})

    def do_DELETE(self):
        parsed = urlparse(self.path)
        m = re.match(r"^/api/sessions/([^/]+)$", parsed.path)
        if m:
            sid = m.group(1)
            ok, msg = MANAGER.delete(sid)
            self._send_json(200 if ok else 404, {"ok": ok, "message": msg})
            return
        self._send_json(404, {"error": "Not found"})


def main():
    parser = argparse.ArgumentParser(description="FuHx Glory Multi-Session Web Panel")
    parser.add_argument("--host", default=os.environ.get("HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8080")))
    args = parser.parse_args()

    server = ThreadingHTTPServer((args.host, args.port), PanelHandler)
    print(f"[FuHx Web Panel] Running at http://{args.host}:{args.port}")
    print(f"[FuHx Web Panel] Managing script: {MAIN_SCRIPT}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[FuHx Web Panel] Shutting down all active sessions...")
    finally:
        server.server_close()
        MANAGER.stop_all()


if __name__ == "__main__":
    main()

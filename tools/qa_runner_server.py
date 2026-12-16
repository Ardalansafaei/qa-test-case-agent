"""Lightweight local web server for fast QA test execution synced with Google Sheets."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

def _load_dotenv_defaults() -> dict[str, str]:
    env_path = Path(__file__).resolve().parent.parent / ".env"
    vals: dict[str, str] = {}
    if not env_path.exists():
        return vals
    for line in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        t = line.strip()
        if not t or t.startswith("#") or "=" not in t:
            continue
        k, v = t.split("=", 1)
        vals[k.strip()] = v.strip().strip('"').strip("'")
    return vals


_DOTENV = _load_dotenv_defaults()
DEFAULT_SHEET_ID = os.environ.get("QA_DEFAULT_SHEET_ID") or _DOTENV.get("QA_DEFAULT_SHEET_ID", "")
HOST = "127.0.0.1"
PORT = int(os.environ.get("QA_RUNNER_PORT") or _DOTENV.get("QA_RUNNER_PORT") or "8791")


def extract_sheet_id(raw: str) -> str:
    raw = (raw or "").strip()
    m = re.search(r"/spreadsheets/d/([a-zA-Z0-9_-]+)", raw)
    if m:
        return m.group(1)
    return raw or DEFAULT_SHEET_ID


def parse_issue_cell(raw: str) -> str:
    raw = (raw or "").strip()
    m = re.match(r'^=HYPERLINK\(\s*"([^"]+)"\s*,\s*"([^"]*)"\s*\)$', raw, re.IGNORECASE)
    if m:
        return m.group(1)
    return raw


def format_issue_for_sheet(raw: str) -> str:
    raw = (raw or "").strip()
    if not raw:
        return ""
    if raw.startswith(("http://", "https://")):
        m = re.search(r"(?:/issues/|/work_items/|/)(\d+)(?:[/?#].*)?$", raw)
        label = f"#{m.group(1)}" if m else "لینک ایشو"
        safe_url = raw.replace('"', "%22")
        return f'=HYPERLINK("{safe_url}", "{label}")'
    return raw


def run_gsheets(args: list[str]) -> tuple[int, str, str]:
    cmd = ["cmd", "/c", "gsheets", *args] if os.name == "nt" else ["gsheets", *args]
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    return proc.returncode, proc.stdout, proc.stderr


def load_sheet(sheet_id: str) -> dict:
    code_info, out_info, err_info = run_gsheets(["readonly", "info", sheet_id, "--json"])
    title = sheet_id
    if code_info == 0 and out_info.strip():
        try:
            info = json.loads(out_info)
            title = info.get("properties", {}).get("title") or sheet_id
        except json.JSONDecodeError:
            pass

    user_story_url = ""
    code_us, out_us, _ = run_gsheets(
        ["readonly", "read", sheet_id, "Dashboard!B5", "--value-render-option", "FORMULA", "--json"]
    )
    if code_us == 0 and out_us.strip():
        try:
            us_rows = json.loads(out_us)
            if us_rows and us_rows[0]:
                parsed_us = parse_issue_cell(str(us_rows[0][0]))
                if parsed_us.startswith(("http://", "https://")):
                    user_story_url = parsed_us
        except json.JSONDecodeError:
            pass

    code, out, err = run_gsheets(
        ["readonly", "read", sheet_id, "'Test Cases'!A1:Q500", "--value-render-option", "FORMULA", "--json"]
    )
    if code != 0:
        raise RuntimeError(err.strip() or out.strip() or "Failed to read Google Sheet")

    rows = json.loads(out) if out.strip() else []
    cases = []
    for idx, row in enumerate(rows[1:], start=2):
        def cell(i: int) -> str:
            return str(row[i]) if i < len(row) and row[i] is not None else ""

        tc_id = cell(1).strip()
        if not tc_id and not cell(10).strip():
            continue
        cases.append(
            {
                "row": idx,
                "scenarioId": cell(0),
                "id": tc_id,
                "title": cell(5),
                "priority": cell(6),
                "steps": cell(10),
                "expected": cell(11),
                "status": cell(12) or "Not Run",
                "actual": cell(13),
                "defectId": parse_issue_cell(cell(14)),
            }
        )
    return {"sheetId": sheet_id, "title": title, "userStoryUrl": user_story_url, "cases": cases}


def update_case(sheet_id: str, row: int, status: str, actual: str, defect_id: str) -> None:
    if row < 2:
        raise ValueError("Invalid row number")
    sheet_defect = format_issue_for_sheet(defect_id)
    payload = [
        {
            "op": "write",
            "range": f"'Test Cases'!M{row}:O{row}",
            "data": [[status, actual, sheet_defect]],
        }
    ]
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".json", encoding="utf-8", delete=False
        ) as f:
            json.dump(payload, f, ensure_ascii=False)
            tmp_path = f.name
        code, out, err = run_gsheets(["mutate", "batch", sheet_id, "-f", tmp_path])
        if code != 0:
            raise RuntimeError(err.strip() or out.strip() or "Failed to update Google Sheet")
    finally:
        if tmp_path and os.path.exists(tmp_path):
            os.unlink(tmp_path)


def reset_all_cases(sheet_id: str, total_rows: int) -> None:
    if total_rows < 1:
        return
    last_row = total_rows + 1
    data = [["Not Run", "", ""] for _ in range(total_rows)]
    payload = [
        {
            "op": "write",
            "range": f"'Test Cases'!M2:O{last_row}",
            "data": data,
        }
    ]
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".json", encoding="utf-8", delete=False
        ) as f:
            json.dump(payload, f, ensure_ascii=False)
            tmp_path = f.name
        code, out, err = run_gsheets(["mutate", "batch", sheet_id, "-f", tmp_path])
        if code != 0:
            raise RuntimeError(err.strip() or out.strip() or "Failed to reset Google Sheet")
    finally:
        if tmp_path and os.path.exists(tmp_path):
            os.unlink(tmp_path)


HTML_PAGE = r"""<!DOCTYPE html>
<html lang="fa" dir="rtl">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>QA Fast Runner — اجرای سریع تست‌ها</title>
<style>
  :root {
    --bg: #0f172a;
    --card: #1e293b;
    --card-hover: #253349;
    --border: #334155;
    --text: #f1f5f9;
    --muted: #94a3b8;
    --pass: #10b981;
    --pass-bg: rgba(16, 185, 129, 0.14);
    --fail: #ef4444;
    --fail-bg: rgba(239, 68, 68, 0.14);
    --blocked: #f59e0b;
    --blocked-bg: rgba(245, 158, 11, 0.14);
    --accent: #38bdf8;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    font-family: Vazirmatn, Tahoma, system-ui, -apple-system, sans-serif;
    background: var(--bg);
    color: var(--text);
    line-height: 1.6;
  }
  .topbar {
    position: sticky;
    top: 0;
    z-index: 20;
    background: rgba(15, 23, 42, 0.94);
    backdrop-filter: blur(8px);
    border-bottom: 1px solid var(--border);
    padding: 12px 20px;
  }
  .topbar-row {
    max-width: 1400px;
    margin: 0 auto;
    display: flex;
    flex-wrap: wrap;
    gap: 10px;
    align-items: center;
    justify-content: space-between;
  }
  .brand {
    display: flex;
    align-items: center;
    gap: 10px;
    font-weight: 700;
    font-size: 16px;
  }
  .sheet-title {
    color: var(--accent);
    font-size: 14px;
    font-weight: 600;
  }
  .controls {
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
    align-items: center;
  }
  input[type="text"], select {
    background: var(--card);
    color: var(--text);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 7px 11px;
    font-family: inherit;
    font-size: 13px;
    outline: none;
  }
  input[type="text"]:focus, select:focus, textarea:focus {
    border-color: var(--accent);
  }
  .sheet-input { width: 290px; direction: ltr; text-align: left; }
  .btn {
    background: var(--card);
    color: var(--text);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 7px 13px;
    cursor: pointer;
    font-family: inherit;
    font-size: 13px;
    font-weight: 600;
    transition: 0.15s ease;
  }
  .btn:hover { background: var(--card-hover); }
  .btn-primary { background: #0284c7; border-color: #0284c7; }
  .btn-primary:hover { background: #0369a1; }

  .stats-bar {
    max-width: 1400px;
    margin: 10px auto 0;
    display: flex;
    flex-wrap: wrap;
    gap: 12px;
    align-items: center;
    font-size: 13px;
  }
  .pill {
    padding: 3px 10px;
    border-radius: 999px;
    border: 1px solid var(--border);
    background: var(--card);
    cursor: pointer;
    user-select: none;
  }
  .pill.active { border-color: var(--accent); color: var(--accent); }
  .pill.pass { color: var(--pass); }
  .pill.fail { color: var(--fail); }
  .sync-badge {
    margin-right: auto;
    font-size: 12px;
    color: var(--muted);
  }
  .sync-badge.ok { color: var(--pass); }
  .sync-badge.err { color: var(--fail); }

  .container {
    max-width: 1400px;
    margin: 16px auto 40px;
    padding: 0 20px;
    display: flex;
    flex-direction: column;
    gap: 10px;
  }
  .tc-card {
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 14px 16px;
    display: grid;
    grid-template-columns: 1fr 1fr 270px;
    gap: 14px;
    align-items: start;
    transition: border-color 0.15s ease;
  }
  .tc-card.is-pass { border-right: 4px solid var(--pass); background: linear-gradient(90deg, var(--card), rgba(16,185,129,0.06)); }
  .tc-card.is-fail { border-right: 4px solid var(--fail); background: linear-gradient(90deg, var(--card), rgba(239,68,68,0.07)); }
  .tc-card.is-blocked { border-right: 4px solid var(--blocked); }

  .tc-header {
    grid-column: 1 / -1;
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
    align-items: center;
    border-bottom: 1px solid rgba(51,65,85,0.6);
    padding-bottom: 8px;
  }
  .tc-id {
    font-family: ui-monospace, Consolas, monospace;
    font-weight: 700;
    font-size: 13px;
    color: var(--accent);
    background: rgba(56,189,248,0.12);
    padding: 2px 8px;
    border-radius: 6px;
  }
  .tc-title { font-weight: 600; font-size: 14px; }
  .tc-prio {
    margin-right: auto;
    font-size: 11px;
    color: var(--muted);
    padding: 2px 7px;
    border: 1px solid var(--border);
    border-radius: 6px;
  }

  .col-label {
    font-size: 11px;
    font-weight: 700;
    color: var(--muted);
    margin-bottom: 4px;
  }
  .pre-text {
    white-space: pre-wrap;
    font-size: 13px;
    color: #e2e8f0;
  }
  .result-box {
    display: flex;
    flex-direction: column;
    gap: 8px;
  }
  .toggle-row {
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 6px;
  }
  .status-btn {
    display: flex;
    align-items: center;
    justify-content: center;
    gap: 6px;
    padding: 8px 10px;
    border-radius: 8px;
    border: 1px solid var(--border);
    background: rgba(15, 23, 42, 0.5);
    color: var(--muted);
    font-family: inherit;
    font-size: 13px;
    font-weight: 700;
    cursor: pointer;
    transition: 0.15s ease;
  }
  .status-btn:hover { border-color: #64748b; color: var(--text); }
  .status-btn.pass.active {
    background: var(--pass-bg);
    border-color: var(--pass);
    color: var(--pass);
  }
  .status-btn.fail.active {
    background: var(--fail-bg);
    border-color: var(--fail);
    color: var(--fail);
  }
  .mini-actions {
    display: flex;
    gap: 6px;
    align-items: center;
    font-size: 11px;
    color: var(--muted);
  }
  .mini-link {
    cursor: pointer;
    text-decoration: underline;
    color: var(--muted);
  }
  .mini-link.active { color: var(--blocked); font-weight: 700; }
  textarea.actual-input {
    width: 100%;
    min-height: 46px;
    resize: vertical;
    background: rgba(15, 23, 42, 0.55);
    color: var(--text);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 6px 8px;
    font-family: inherit;
    font-size: 12px;
  }
  input.defect-input {
    width: 100%;
    padding: 5px 8px;
    font-size: 12px;
    background: rgba(15, 23, 42, 0.55);
    direction: ltr;
    text-align: left;
  }
  .issue-wrap { display: flex; gap: 6px; align-items: center; }
  .issue-badge {
    flex-shrink: 0;
    padding: 4px 8px;
    border-radius: 6px;
    background: rgba(239, 68, 68, 0.16);
    border: 1px solid rgba(239, 68, 68, 0.45);
    color: #fca5a5;
    font-size: 11px;
    font-weight: 700;
    text-decoration: none;
    font-family: ui-monospace, Consolas, monospace;
  }
  .issue-badge:hover { background: rgba(239, 68, 68, 0.28); }
  .row-sync { font-size: 11px; color: var(--muted); min-height: 16px; }
  .row-sync.ok { color: var(--pass); }
  .row-sync.err { color: var(--fail); }

  #printReport { display: none; }

  @media print {
    @page { size: A4; margin: 12mm; }
    body { background: #ffffff !important; color: #0f172a !important; font-size: 11px; }
    .topbar, #list { display: none !important; }
    #printReport { display: block !important; }
    .pr-header { border-bottom: 2px solid #0f172a; padding-bottom: 8px; margin-bottom: 12px; display: flex; justify-content: space-between; align-items: flex-end; }
    .pr-title { font-size: 16px; font-weight: 800; }
    .pr-meta { font-size: 11px; color: #475569; text-align: left; }
    .pr-summary-grid { display: grid; grid-template-columns: repeat(6, 1fr); gap: 8px; margin-bottom: 12px; }
    .pr-kpi { border: 1px solid #cbd5e1; border-radius: 6px; padding: 8px; text-align: center; background: #f8fafc; }
    .pr-kpi .val { font-size: 16px; font-weight: 800; display: block; }
    .pr-kpi .lbl { font-size: 10px; color: #475569; }
    .pr-kpi.pass .val { color: #059669; }
    .pr-kpi.fail .val { color: #dc2626; }
    .pr-kpi.blocked .val { color: #d97706; }
    .pr-bar-wrap { height: 10px; background: #e2e8f0; border-radius: 999px; overflow: hidden; display: flex; margin-bottom: 14px; border: 1px solid #cbd5e1; }
    .pr-bar-pass { background: #10b981; }
    .pr-bar-fail { background: #ef4444; }
    .pr-bar-blocked { background: #f59e0b; }
    .pr-sec-title { font-size: 13px; font-weight: 700; margin: 12px 0 6px; color: #0f172a; }
    table.pr-table { width: 100%; border-collapse: collapse; margin-bottom: 14px; font-size: 10.5px; }
    table.pr-table th, table.pr-table td { border: 1px solid #cbd5e1; padding: 5px 6px; vertical-align: top; text-align: right; }
    table.pr-table th { background: #f1f5f9; font-weight: 700; }
    table.pr-table tr { break-inside: avoid; }
    .pr-badge { display: inline-block; padding: 1px 6px; border-radius: 4px; font-weight: 700; font-size: 10px; }
    .pr-badge.Pass { background: #d1fae5; color: #065f46; }
    .pr-badge.Fail { background: #fee2e2; color: #991b1b; }
    .pr-badge.Blocked { background: #fef3c7; color: #92400e; }
    .pr-badge.NotRun { background: #f1f5f9; color: #475569; }
    .pr-pre { white-space: pre-wrap; }
  }

  @media (max-width: 960px) {
    .tc-card { grid-template-columns: 1fr; }
  }
</style>
</head>
<body>
  <header class="topbar">
    <div class="topbar-row">
      <div class="brand">
        <span>⚡ اجرای سریع تست‌ها</span>
        <span id="sheetTitle" class="sheet-title">در حال بارگذاری...</span>
      </div>
      <div class="controls">
        <input id="sheetInput" class="sheet-input" type="text" placeholder="لینک یا ID فایل Google Sheet" />
        <button class="btn btn-primary" onclick="loadFromInput()">بارگذاری شیت</button>
        <input id="searchInput" type="text" placeholder="جستجو در مراحل / شناسه..." oninput="render()" />
        <button class="btn" onclick="exportPdf()">📄 خروجی PDF</button>
        <button class="btn" style="border-color:rgba(239,68,68,0.5);color:#fca5a5;" onclick="resetAll()">🔄 ریست کل تست‌ها</button>
        <a id="openUserStoryLink" class="btn" target="_blank" rel="noopener" style="display:none;">📖 یوزر استوری ↗</a>
        <a id="openSheetLink" class="btn" target="_blank" rel="noopener">باز کردن شیت ↗</a>
      </div>
    </div>
    <div class="stats-bar">
      <span class="pill active" data-filter="ALL" onclick="setFilter('ALL')">همه: <b id="cntAll">0</b></span>
      <span class="pill" data-filter="Not Run" onclick="setFilter('Not Run')">اجرانشده: <b id="cntNotRun">0</b></span>
      <span class="pill pass" data-filter="Pass" onclick="setFilter('Pass')">Pass ✓: <b id="cntPass">0</b></span>
      <span class="pill fail" data-filter="Fail" onclick="setFilter('Fail')">Fail ✗: <b id="cntFail">0</b></span>
      <span class="pill" data-filter="Blocked" onclick="setFilter('Blocked')">Blocked: <b id="cntBlocked">0</b></span>
      <span id="globalSync" class="sync-badge">آماده همگام‌سازی با شیت</span>
    </div>
  </header>

  <main id="list" class="container"></main>
  <section id="printReport"></section>

<script>
  let currentSheetId = new URLSearchParams(location.search).get("id") || "";
  let allCases = [];
  let activeFilter = "ALL";

  function extractId(val) {
    const m = (val || "").match(/\/spreadsheets\/d\/([a-zA-Z0-9_-]+)/);
    return m ? m[1] : (val || "").trim();
  }

  function setFilter(f) {
    activeFilter = f;
    document.querySelectorAll(".pill").forEach(el => {
      el.classList.toggle("active", el.dataset.filter === f);
    });
    render();
  }

  function setGlobalSync(msg, cls = "") {
    const el = document.getElementById("globalSync");
    el.textContent = msg;
    el.className = "sync-badge " + cls;
  }

  async function loadSheet(sheetId) {
    setGlobalSync("در حال خواندن اطلاعات از Google Sheet...");
    try {
      const q = sheetId ? `?id=${encodeURIComponent(sheetId)}` : "";
      const res = await fetch("/api/load" + q);
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || "خطا در خواندن شیت");
      currentSheetId = data.sheetId;
      allCases = data.cases || [];
      document.getElementById("sheetTitle").textContent = data.title || currentSheetId;
      document.getElementById("sheetInput").value = currentSheetId;
      document.getElementById("openSheetLink").href = `https://docs.google.com/spreadsheets/d/${currentSheetId}/edit`;
      const usLink = document.getElementById("openUserStoryLink");
      if (data.userStoryUrl) {
        usLink.href = data.userStoryUrl;
        usLink.style.display = "inline-block";
      } else {
        usLink.style.display = "none";
      }
      history.replaceState(null, "", `?id=${encodeURIComponent(currentSheetId)}`);
      updateStats();
      render();
      setGlobalSync(`همگام با شیت (${allCases.length} تست‌کیس) ✓`, "ok");
    } catch (e) {
      setGlobalSync("خطا: " + e.message, "err");
    }
  }

  function loadFromInput() {
    const id = extractId(document.getElementById("sheetInput").value);
    if (id) loadSheet(id);
  }

  function updateStats() {
    const cnt = { ALL: allCases.length, "Not Run": 0, Pass: 0, Fail: 0, Blocked: 0 };
    for (const c of allCases) {
      cnt[c.status] = (cnt[c.status] || 0) + 1;
    }
    document.getElementById("cntAll").textContent = cnt.ALL;
    document.getElementById("cntNotRun").textContent = cnt["Not Run"] || 0;
    document.getElementById("cntPass").textContent = cnt.Pass || 0;
    document.getElementById("cntFail").textContent = cnt.Fail || 0;
    document.getElementById("cntBlocked").textContent = cnt.Blocked || 0;
  }

  function esc(s) {
    return (s || "").replace(/[&<>"']/g, m => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
    }[m]));
  }

  function parseIssueInfo(raw) {
    const val = (raw || "").trim();
    if (!val) return { url: "", label: "" };
    if (/^https?:\/\//i.test(val)) {
      const m = val.match(/(?:\/issues\/|\/work_items\/|\/)(\d+)(?:[\/?#].*)?$/);
      return { url: val, label: m ? `#${m[1]}` : "ایشو" };
    }
    const m = val.match(/(\d+)/);
    return { url: "", label: m ? `#${m[1]}` : val };
  }

  function render() {
    const q = (document.getElementById("searchInput").value || "").trim().toLowerCase();
    const list = document.getElementById("list");
    const filtered = allCases.filter(c => {
      if (activeFilter !== "ALL" && c.status !== activeFilter) return false;
      if (!q) return true;
      return (c.id + " " + c.title + " " + c.steps + " " + c.expected).toLowerCase().includes(q);
    });

    if (!filtered.length) {
      list.innerHTML = `<div style="text-align:center;color:var(--muted);padding:40px;">موردی یافت نشد.</div>`;
      return;
    }

    list.innerHTML = filtered.map(c => {
      const cls = c.status === "Pass" ? "is-pass" : c.status === "Fail" ? "is-fail" : c.status === "Blocked" ? "is-blocked" : "";
      return `
      <section class="tc-card ${cls}" id="card-${c.row}">
        <div class="tc-header">
          <span class="tc-id">${esc(c.id)}</span>
          <span class="tc-title">${esc(c.title)}</span>
          <span class="tc-prio">${esc(c.priority)}</span>
        </div>
        <div>
          <div class="col-label">مراحل اجرا (Test Steps)</div>
          <div class="pre-text">${esc(c.steps)}</div>
        </div>
        <div>
          <div class="col-label">نتیجه مورد انتظار (Expected Result)</div>
          <div class="pre-text">${esc(c.expected)}</div>
        </div>
        <div class="result-box">
          <div class="col-label">نتیجه (ثبت آنی در شیت)</div>
          <div class="toggle-row">
            <button class="status-btn pass ${c.status === 'Pass' ? 'active' : ''}" onclick="toggleStatus(${c.row}, 'Pass')">
              <span>✓</span><span>Pass</span>
            </button>
            <button class="status-btn fail ${c.status === 'Fail' ? 'active' : ''}" onclick="toggleStatus(${c.row}, 'Fail')">
              <span>✗</span><span>Fail</span>
            </button>
          </div>
          <div class="mini-actions">
            <span class="mini-link ${c.status === 'Blocked' ? 'active' : ''}" onclick="toggleStatus(${c.row}, 'Blocked')">Blocked</span>
            <span>|</span>
            <span class="mini-link ${c.status === 'Not Run' ? 'active' : ''}" onclick="setStatus(${c.row}, 'Not Run')">ریست (Not Run)</span>
          </div>
          <textarea class="actual-input" id="actual-${c.row}" placeholder="نتیجه واقعی / یادداشت (اختیاری)..." onchange="saveRow(${c.row})">${esc(c.actual)}</textarea>
          <div class="issue-wrap">
            <input class="defect-input" type="text" id="defect-${c.row}" value="${esc(c.defectId)}" placeholder="لینک ایشو گیت‌لب (کپی/پیست)..." onchange="onIssueChange(${c.row})" />
            ${(() => {
              const info = parseIssueInfo(c.defectId);
              if (!info.label) return "";
              return info.url
                ? `<a class="issue-badge" href="${esc(info.url)}" target="_blank" rel="noopener">${esc(info.label)} ↗</a>`
                : `<span class="issue-badge">${esc(info.label)}</span>`;
            })()}
          </div>
          <div class="row-sync" id="sync-${c.row}"></div>
        </div>
      </section>`;
    }).join("");
  }

  function toggleStatus(row, target) {
    const c = allCases.find(x => x.row === row);
    if (!c) return;
    const next = c.status === target ? "Not Run" : target;
    setStatus(row, next);
  }

  function setStatus(row, nextStatus) {
    const c = allCases.find(x => x.row === row);
    if (!c) return;
    c.status = nextStatus;
    updateStats();
    render();
    saveRow(row);
  }

  function onIssueChange(row) {
    const c = allCases.find(x => x.row === row);
    const el = document.getElementById(`defect-${row}`);
    if (c && el) c.defectId = el.value.trim();
    render();
    saveRow(row);
  }

  async function saveRow(row) {
    const c = allCases.find(x => x.row === row);
    if (!c) return;
    const actualEl = document.getElementById(`actual-${row}`);
    const defectEl = document.getElementById(`defect-${row}`);
    if (actualEl) c.actual = actualEl.value;
    if (defectEl) c.defectId = defectEl.value;

    const syncEl = document.getElementById(`sync-${row}`);
    if (syncEl) {
      syncEl.textContent = "در حال ذخیره در شیت...";
      syncEl.className = "row-sync";
    }
    setGlobalSync(`در حال ثبت ${c.id}...`);

    try {
      const res = await fetch("/api/update", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          sheetId: currentSheetId,
          row: c.row,
          status: c.status,
          actual: c.actual,
          defectId: c.defectId,
        }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || "خطا در ذخیره");
      if (syncEl) {
        syncEl.textContent = "در شیت ذخیره شد ✓";
        syncEl.className = "row-sync ok";
      }
      setGlobalSync(`${c.id} در شیت ذخیره شد ✓`, "ok");
    } catch (e) {
      if (syncEl) {
        syncEl.textContent = "خطا: " + e.message;
        syncEl.className = "row-sync err";
      }
      setGlobalSync("خطا در ذخیره: " + e.message, "err");
    }
  }

  async function resetAll() {
    if (!allCases.length) return;
    const ok = confirm(`آیا مطمئن هستید که می‌خواهید وضعیت، نتیجه واقعی و لینک ایشوی تمام ${allCases.length} تست‌کیس را به حالت اولیه (Not Run) برگردانید؟\nاین تغییر هم‌زمان در Google Sheet نیز اعمال می‌شود.`);
    if (!ok) return;

    setGlobalSync("در حال ریست کردن کل تست‌کیس‌ها در شیت...");
    try {
      const maxRow = Math.max(...allCases.map(c => c.row));
      const res = await fetch("/api/reset-all", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ sheetId: currentSheetId, totalRows: maxRow - 1 }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || "خطا در ریست");
      for (const c of allCases) {
        c.status = "Not Run";
        c.actual = "";
        c.defectId = "";
      }
      updateStats();
      render();
      setGlobalSync("تمام تست‌کیس‌ها ریست و در شیت ذخیره شدند ✓", "ok");
    } catch (e) {
      setGlobalSync("خطا در ریست: " + e.message, "err");
    }
  }

  function exportPdf() {
    const total = allCases.length;
    const pass = allCases.filter(c => c.status === "Pass").length;
    const fail = allCases.filter(c => c.status === "Fail").length;
    const blocked = allCases.filter(c => c.status === "Blocked").length;
    const notRun = allCases.filter(c => !c.status || c.status === "Not Run").length;
    const executed = pass + fail + blocked;
    const progressPct = total ? ((executed / total) * 100).toFixed(1) : "0.0";
    const passRatePct = executed ? ((pass / executed) * 100).toFixed(1) : "0.0";

    const passW = total ? (pass / total) * 100 : 0;
    const failW = total ? (fail / total) * 100 : 0;
    const blockedW = total ? (blocked / total) * 100 : 0;

    const prios = ["Critical", "High", "Medium", "Low"];
    const prioRows = prios.map(p => {
      const sub = allCases.filter(c => c.priority === p);
      if (!sub.length) return "";
      const pPass = sub.filter(c => c.status === "Pass").length;
      const pFail = sub.filter(c => c.status === "Fail").length;
      const pBlk = sub.filter(c => c.status === "Blocked").length;
      const pNot = sub.filter(c => !c.status || c.status === "Not Run").length;
      return `<tr><td><b>${esc(p)}</b></td><td>${sub.length}</td><td>${pPass}</td><td>${pFail}</td><td>${pBlk}</td><td>${pNot}</td></tr>`;
    }).join("");

    const issues = allCases.filter(c => c.status === "Fail" || c.status === "Blocked");
    const issuesHtml = issues.length ? `
      <div class="pr-sec-title">موارد نیازمند پیگیری (Fail / Blocked)</div>
      <table class="pr-table">
        <thead><tr><th style="width:90px">شناسه</th><th>عنوان</th><th style="width:70px">وضعیت</th><th>نتیجه واقعی</th><th style="width:85px">شماره ایشو</th></tr></thead>
        <tbody>
          ${issues.map(c => {
            const info = parseIssueInfo(c.defectId);
            const issueCell = info.label
              ? (info.url ? `<a href="${esc(info.url)}" style="color:#991b1b;font-weight:700;text-decoration:none;">${esc(info.label)}</a>` : `<b>${esc(info.label)}</b>`)
              : "-";
            return `<tr>
              <td><b>${esc(c.id)}</b></td>
              <td>${esc(c.title)}</td>
              <td><span class="pr-badge ${esc(c.status)}">${esc(c.status)}</span></td>
              <td class="pr-pre">${esc(c.actual || "-")}</td>
              <td>${issueCell}</td>
            </tr>`;
          }).join("")}
        </tbody>
      </table>` : "";

    const title = document.getElementById("sheetTitle").textContent || currentSheetId;
    const now = new Date().toLocaleString("fa-IR");

    document.getElementById("printReport").innerHTML = `
      <div class="pr-header">
        <div>
          <div class="pr-title">گزارش اجرای تست‌ها — ${esc(title)}</div>
          <div style="font-size:11px;color:#475569;">خلاصه روند اجرا و جزئیات تست‌کیس‌ها</div>
        </div>
        <div class="pr-meta">
          <div>تاریخ گزارش: ${esc(now)}</div>
          <div>Sheet ID: ${esc(currentSheetId)}</div>
        </div>
      </div>

      <div class="pr-summary-grid">
        <div class="pr-kpi"><span class="val">${total}</span><span class="lbl">کل تست‌کیس‌ها</span></div>
        <div class="pr-kpi"><span class="val">${executed} (${progressPct}%)</span><span class="lbl">پیشرفت اجرا</span></div>
        <div class="pr-kpi pass"><span class="val">${pass} (${passRatePct}%)</span><span class="lbl">Pass (نرخ قبولی)</span></div>
        <div class="pr-kpi fail"><span class="val">${fail}</span><span class="lbl">Fail</span></div>
        <div class="pr-kpi blocked"><span class="val">${blocked}</span><span class="lbl">Blocked</span></div>
        <div class="pr-kpi"><span class="val">${notRun}</span><span class="lbl">Not Run</span></div>
      </div>

      <div class="pr-bar-wrap">
        <div class="pr-bar-pass" style="width:${passW}%"></div>
        <div class="pr-bar-fail" style="width:${failW}%"></div>
        <div class="pr-bar-blocked" style="width:${blockedW}%"></div>
      </div>

      <div class="pr-sec-title">تفکیک روند بر اساس اولویت</div>
      <table class="pr-table">
        <thead><tr><th>اولویت</th><th>کل</th><th>Pass</th><th>Fail</th><th>Blocked</th><th>Not Run</th></tr></thead>
        <tbody>${prioRows}</tbody>
      </table>

      ${issuesHtml}

      <div class="pr-sec-title">فهرست کامل تست‌کیس‌ها (${total} مورد)</div>
      <table class="pr-table">
        <thead>
          <tr>
            <th style="width:85px">شناسه</th>
            <th style="width:32%">مراحل اجرا</th>
            <th style="width:32%">نتیجه مورد انتظار</th>
            <th style="width:65px">وضعیت</th>
            <th>نتیجه واقعی / باگ</th>
          </tr>
        </thead>
        <tbody>
          ${allCases.map(c => {
            const st = c.status || "Not Run";
            const badgeCls = st === "Not Run" ? "NotRun" : st;
            const info = parseIssueInfo(c.defectId);
            const note = [c.actual, info.label ? `ایشو: ${info.label}` : ""].filter(Boolean).join("\n");
            return `<tr>
              <td><b>${esc(c.id)}</b><div style="font-size:9px;color:#64748b">${esc(c.priority)}</div></td>
              <td class="pr-pre">${esc(c.steps)}</td>
              <td class="pr-pre">${esc(c.expected)}</td>
              <td><span class="pr-badge ${badgeCls}">${esc(st)}</span></td>
              <td class="pr-pre">${esc(note || "-")}</td>
            </tr>`;
          }).join("")}
        </tbody>
      </table>
    `;

    window.print();
  }

  loadSheet(currentSheetId);
</script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    def _send_json(self, code: int, payload: dict) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path in ("/", "/index.html"):
            raw = HTML_PAGE.encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return

        if parsed.path == "/api/load":
            qs = parse_qs(parsed.query)
            sheet_id = extract_sheet_id((qs.get("id") or [""])[0])
            if not sheet_id:
                self._send_json(HTTPStatus.OK, {"sheetId": "", "title": "شیت انتخاب نشده", "userStoryUrl": "", "cases": []})
                return
            try:
                data = load_sheet(sheet_id)
                self._send_json(HTTPStatus.OK, data)
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    def do_POST(self) -> None:
        if self.path == "/api/reset-all":
            try:
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                sheet_id = extract_sheet_id(body.get("sheetId", ""))
                total_rows = int(body.get("totalRows", 0))
                reset_all_cases(sheet_id, total_rows)
                self._send_json(HTTPStatus.OK, {"ok": True})
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        if self.path != "/api/update":
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            sheet_id = extract_sheet_id(body.get("sheetId", ""))
            row = int(body["row"])
            status = str(body.get("status", "Not Run"))
            actual = str(body.get("actual", ""))
            defect_id = str(body.get("defectId", ""))
            update_case(sheet_id, row, status, actual, defect_id)
            self._send_json(HTTPStatus.OK, {"ok": True})
        except Exception as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})

    def log_message(self, format: str, *args) -> None:
        pass


def main() -> None:
    port = int(sys.argv[1]) if len(sys.argv) > 1 else PORT
    server = ThreadingHTTPServer((HOST, port), Handler)
    print(f"QA Fast Runner listening on http://{HOST}:{port}/")
    server.serve_forever()


if __name__ == "__main__":
    main()

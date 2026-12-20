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
GITLAB_URL = (os.environ.get("GITLAB_URL") or _DOTENV.get("GITLAB_URL", "")).strip().rstrip("/")
GITLAB_TASKS_PROJECT = (
    os.environ.get("GITLAB_TASKS_PROJECT")
    or _DOTENV.get("GITLAB_TASKS_PROJECT")
    or "superuni/development/tasks/kouleh"
).strip().strip("/")
HOST = "127.0.0.1"
PORT = int(os.environ.get("QA_RUNNER_PORT") or _DOTENV.get("QA_RUNNER_PORT") or "8791")


def get_gitlab_new_issue_url(user_story_url: str = "") -> str:
    base = GITLAB_URL
    if not base and user_story_url.startswith(("http://", "https://")):
        p = urlparse(user_story_url)
        if p.scheme and p.netloc:
            base = f"{p.scheme}://{p.netloc}"
    if not base or not GITLAB_TASKS_PROJECT:
        return ""
    return f"{base}/{GITLAB_TASKS_PROJECT}/-/issues/new"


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


def parse_ref_cell(raw: str) -> tuple[str, str]:
    """Return (label, url) from a sheet reference cell."""
    raw = (raw or "").strip()
    m = re.match(r'^=HYPERLINK\(\s*"([^"]+)"\s*,\s*"([^"]*)"\s*\)$', raw, re.IGNORECASE)
    if m:
        url, label = m.group(1).strip(), m.group(2).strip()
        return (label or url, url)
    url_m = re.search(r"https?://[^\s<>\"']+", raw)
    if url_m:
        return (raw, url_m.group(0))
    return (raw, "")


def format_issue_for_sheet(raw: str) -> str:
    raw = (raw or "").strip()
    if not raw:
        return ""
    items = [p.strip() for p in re.split(r"[\r\n,]+", raw) if p.strip()]
    if not items:
        return ""
    if len(items) == 1:
        item = items[0]
        if item.startswith(("http://", "https://")):
            m = re.search(r"(?:/issues/|/work_items/|/)(\d+)(?:[/?#].*)?$", item)
            label = f"#{m.group(1)}" if m else "لینک ایشو"
            safe_url = item.replace('"', "%22")
            return f'=HYPERLINK("{safe_url}", "{label}")'
        return item
    return "\n".join(items)


def format_ref_for_sheet(raw: str) -> str:
    raw = (raw or "").strip()
    if not raw:
        return ""
    if raw.startswith(("http://", "https://")):
        safe_url = raw.replace('"', "%22")
        return f'=HYPERLINK("{safe_url}", "{safe_url}")'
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


def _gsheets_batch(sheet_id: str, payload: list[dict], error_msg: str) -> None:
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".json", encoding="utf-8", delete=False
        ) as f:
            json.dump(payload, f, ensure_ascii=False)
            tmp_path = f.name
        code, out, err = run_gsheets(["mutate", "batch", sheet_id, "-f", tmp_path])
        if code != 0:
            raise RuntimeError(err.strip() or out.strip() or error_msg)
    finally:
        if tmp_path and os.path.exists(tmp_path):
            os.unlink(tmp_path)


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

    tester = ""
    code_tr, out_tr, _ = run_gsheets(["readonly", "read", sheet_id, "Dashboard!B10", "--json"])
    if code_tr == 0 and out_tr.strip():
        try:
            tr_rows = json.loads(out_tr)
            if tr_rows and tr_rows[0]:
                tester = str(tr_rows[0][0] or "").strip()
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
        ref_label, ref_url = parse_ref_cell(cell(7))
        cases.append(
            {
                "row": idx,
                "scenarioId": cell(0),
                "id": tc_id,
                "title": cell(5),
                "priority": cell(6),
                "refLabel": ref_label,
                "refUrl": ref_url,
                "steps": cell(10),
                "expected": cell(11),
                "status": cell(12) or "Not Run",
                "actual": cell(13),
                "defectId": parse_issue_cell(cell(14)),
                "notes": cell(16),
            }
        )
    return {
        "sheetId": sheet_id,
        "title": title,
        "userStoryUrl": user_story_url,
        "gitlabNewIssueUrl": get_gitlab_new_issue_url(user_story_url),
        "tester": tester,
        "cases": cases,
    }


def set_tester(sheet_id: str, tester: str) -> None:
    if not sheet_id:
        raise ValueError("شناسه شیت مشخص نیست")
    payload = [
        {
            "op": "write",
            "range": "Dashboard!A10:B10",
            "data": [["تست‌گیرنده (QA Tester)", tester.strip()]],
        }
    ]
    _gsheets_batch(sheet_id, payload, "Failed to save tester to Google Sheet")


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
    _gsheets_batch(sheet_id, payload, "Failed to update Google Sheet")


def add_case(sheet_id: str, data: dict) -> dict:
    if not sheet_id:
        raise ValueError("شناسه شیت مشخص نیست")
    title = str(data.get("title", "")).strip()
    steps = str(data.get("steps", "")).strip()
    expected = str(data.get("expected", "")).strip()
    if not title or not steps or not expected:
        raise ValueError("عنوان، مراحل اجرا و نتیجه مورد انتظار الزامی است")

    priority = str(data.get("priority", "Medium")).strip() or "Medium"
    scenario_id = str(data.get("scenarioId", "TS_MANUAL")).strip() or "TS_MANUAL"
    custom_id = str(data.get("id", "")).strip()
    ref_raw = str(data.get("ref", "")).strip()

    code, out, err = run_gsheets(["readonly", "read", sheet_id, "'Test Cases'!A1:K500", "--json"])
    if code != 0:
        raise RuntimeError(err.strip() or out.strip() or "Failed to read Google Sheet")
    rows = json.loads(out) if out.strip() else []

    last_non_empty = 1
    max_manual_num = 0
    for idx, row in enumerate(rows[1:], start=2):
        has_content = any(str(c).strip() for c in row if c is not None)
        if has_content:
            last_non_empty = idx
        tc_val = str(row[1]).strip() if len(row) > 1 and row[1] is not None else ""
        m = re.match(r"^TC_MANUAL_(\d+)$", tc_val, re.IGNORECASE)
        if m:
            max_manual_num = max(max_manual_num, int(m.group(1)))

    next_row = max(2, last_non_empty + 1)
    tc_id = custom_id or f"TC_MANUAL_{max_manual_num + 1:03d}"
    sheet_ref = format_ref_for_sheet(ref_raw)

    row_values = [
        scenario_id,
        tc_id,
        "دستی (Manual)",
        "UI / Manual",
        "Manual",
        title,
        priority,
        sheet_ref,
        "",
        "",
        steps,
        expected,
        "Not Run",
        "",
        "",
        "Staging",
        "",
    ]
    payload = [
        {
            "op": "write",
            "range": f"'Test Cases'!A{next_row}:Q{next_row}",
            "data": [row_values],
        }
    ]
    _gsheets_batch(sheet_id, payload, "Failed to add test case to Google Sheet")
    ref_label, ref_url = parse_ref_cell(sheet_ref)
    return {
        "row": next_row,
        "scenarioId": scenario_id,
        "id": tc_id,
        "title": title,
        "priority": priority,
        "refLabel": ref_label,
        "refUrl": ref_url,
        "steps": steps,
        "expected": expected,
        "status": "Not Run",
        "actual": "",
        "defectId": "",
        "notes": "",
    }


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
    _gsheets_batch(sheet_id, payload, "Failed to reset Google Sheet")


def edit_case(sheet_id: str, row: int, data: dict) -> dict:
    if not sheet_id:
        raise ValueError("شناسه شیت مشخص نیست")
    if row < 2:
        raise ValueError("شماره ردیف نامعتبر است")
    title = str(data.get("title", "")).strip()
    steps = str(data.get("steps", "")).strip()
    expected = str(data.get("expected", "")).strip()
    if not title or not steps or not expected:
        raise ValueError("عنوان، مراحل اجرا و نتیجه مورد انتظار الزامی است")

    priority = str(data.get("priority", "Medium")).strip() or "Medium"
    scenario_id = str(data.get("scenarioId", "")).strip()
    ref_raw = str(data.get("ref", "")).strip()
    sheet_ref = format_ref_for_sheet(ref_raw)

    payload = [
        {
            "op": "write",
            "range": f"'Test Cases'!A{row}:A{row}",
            "data": [[scenario_id]],
        },
        {
            "op": "write",
            "range": f"'Test Cases'!F{row}:H{row}",
            "data": [[title, priority, sheet_ref]],
        },
        {
            "op": "write",
            "range": f"'Test Cases'!K{row}:L{row}",
            "data": [[steps, expected]],
        },
    ]
    _gsheets_batch(sheet_id, payload, "Failed to edit test case in Google Sheet")
    ref_label, ref_url = parse_ref_cell(sheet_ref)
    return {
        "row": row,
        "scenarioId": scenario_id,
        "title": title,
        "priority": priority,
        "refLabel": ref_label,
        "refUrl": ref_url,
        "steps": steps,
        "expected": expected,
    }


def delete_case(sheet_id: str, row: int) -> None:
    if not sheet_id:
        raise ValueError("شناسه شیت مشخص نیست")
    if row < 2:
        raise ValueError("شماره ردیف نامعتبر است")
    code, out, err = run_gsheets(
        ["mutate", "delete-rows", sheet_id, "--range", f"'Test Cases'!{row}:{row}"]
    )
    if code != 0:
        raise RuntimeError(err.strip() or out.strip() or "Failed to delete row from Google Sheet")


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
    font-size: 11px;
    font-weight: 700;
    color: var(--muted);
    padding: 2px 9px;
    border: 1px solid var(--border);
    border-radius: 999px;
  }
  .tc-header-actions {
    margin-right: auto;
    display: flex;
    align-items: center;
    gap: 6px;
  }
  .icon-btn {
    background: rgba(15, 23, 42, 0.5);
    color: var(--muted);
    border: 1px solid var(--border);
    border-radius: 6px;
    padding: 2px 8px;
    font-family: inherit;
    font-size: 11px;
    cursor: pointer;
    transition: 0.15s ease;
  }
  .icon-btn:hover { color: var(--text); border-color: var(--accent); }
  .icon-btn.del:hover { color: #fecaca; border-color: var(--fail); background: rgba(239, 68, 68, 0.16); }
  .create-issue-btn {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    gap: 5px;
    padding: 5px 9px;
    border-radius: 7px;
    border: 1px solid rgba(249, 115, 22, 0.45);
    background: rgba(249, 115, 22, 0.14);
    color: #fdba74;
    font-size: 11px;
    font-weight: 700;
    text-decoration: none;
    cursor: pointer;
    transition: 0.15s ease;
  }
  .create-issue-btn:hover { background: rgba(249, 115, 22, 0.28); color: #ffedd5; }
  .tc-prio.prio-critical { background: rgba(239, 68, 68, 0.18); border-color: rgba(239, 68, 68, 0.55); color: #fca5a5; }
  .tc-prio.prio-high { background: rgba(249, 115, 22, 0.18); border-color: rgba(249, 115, 22, 0.55); color: #fdba74; }
  .tc-prio.prio-medium { background: rgba(234, 179, 8, 0.16); border-color: rgba(234, 179, 8, 0.5); color: #fde047; }
  .tc-prio.prio-low { background: rgba(56, 189, 248, 0.15); border-color: rgba(56, 189, 248, 0.45); color: #7dd3fc; }

  .tc-refs {
    grid-column: 1 / -1;
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
    align-items: center;
    background: rgba(15, 23, 42, 0.45);
    border: 1px solid rgba(51, 65, 85, 0.7);
    border-radius: 8px;
    padding: 6px 10px;
    font-size: 12px;
  }
  .tc-refs-label { color: var(--muted); font-weight: 700; font-size: 11px; }
  .ref-link {
    color: var(--accent);
    text-decoration: none;
    direction: ltr;
    unicode-bidi: embed;
    word-break: break-all;
    background: rgba(56, 189, 248, 0.08);
    border: 1px solid rgba(56, 189, 248, 0.25);
    padding: 2px 8px;
    border-radius: 6px;
  }
  .ref-link:hover { background: rgba(56, 189, 248, 0.18); text-decoration: underline; }
  .inline-link { color: var(--accent); text-decoration: underline; word-break: break-all; }

  .btn-retry {
    display: none;
    background: rgba(239, 68, 68, 0.2);
    border-color: var(--fail);
    color: #fecaca;
    animation: pulseBorder 1.8s infinite;
  }
  .btn-retry:hover { background: rgba(239, 68, 68, 0.35); }
  @keyframes pulseBorder {
    0%, 100% { box-shadow: 0 0 0 0 rgba(239, 68, 68, 0.35); }
    50% { box-shadow: 0 0 0 4px rgba(239, 68, 68, 0); }
  }

  .tester-select {
    min-width: 175px;
    font-weight: 600;
  }

  .modal-backdrop {
    display: none;
    position: fixed;
    inset: 0;
    z-index: 50;
    background: rgba(2, 6, 23, 0.75);
    backdrop-filter: blur(4px);
    align-items: center;
    justify-content: center;
    padding: 16px;
  }
  .modal-backdrop.open { display: flex; }
  .modal-card {
    width: 100%;
    max-width: 620px;
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 14px;
    padding: 18px 20px;
    display: flex;
    flex-direction: column;
    gap: 12px;
  }
  .modal-header {
    display: flex;
    justify-content: space-between;
    align-items: center;
    font-weight: 700;
    font-size: 15px;
    border-bottom: 1px solid var(--border);
    padding-bottom: 10px;
  }
  .form-grid {
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 10px;
  }
  .form-field { display: flex; flex-direction: column; gap: 4px; font-size: 12px; }
  .form-field.full { grid-column: 1 / -1; }
  .form-field label { color: var(--muted); font-weight: 600; }
  .form-field textarea {
    width: 100%;
    min-height: 76px;
    resize: vertical;
    background: rgba(15, 23, 42, 0.65);
    color: var(--text);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 8px 10px;
    font-family: inherit;
    font-size: 13px;
  }
  .modal-actions {
    display: flex;
    justify-content: flex-end;
    gap: 8px;
    margin-top: 4px;
  }
  .modal-err { color: #fca5a5; font-size: 12px; min-height: 16px; }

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
  .issue-list { display: flex; flex-direction: column; gap: 5px; }
  .issue-wrap { display: flex; gap: 6px; align-items: center; }
  .add-issue-link {
    align-self: flex-start;
    background: none;
    border: none;
    padding: 0;
    color: var(--accent);
    font-family: inherit;
    font-size: 11px;
    cursor: pointer;
    text-decoration: underline;
  }
  .add-issue-link:hover { color: #7dd3fc; }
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
  .row-sync.err {
    color: #fecaca;
    background: rgba(239, 68, 68, 0.14);
    border: 1px solid rgba(239, 68, 68, 0.45);
    border-radius: 6px;
    padding: 5px 8px;
    font-weight: 600;
  }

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
        <select id="testerSelect" class="tester-select" onchange="onTesterChange()" title="انتخاب تست‌گیرنده">
          <option value="">-- تست‌گیرنده --</option>
          <option value="پارسا ممتازی نژاد">پارسا ممتازی نژاد</option>
          <option value="علیرضا صادقی">علیرضا صادقی</option>
          <option value="اردلان اسدزاده">اردلان اسدزاده</option>
        </select>
        <input id="sheetInput" class="sheet-input" type="text" placeholder="لینک یا ID فایل Google Sheet" />
        <button class="btn btn-primary" onclick="loadFromInput()">بارگذاری شیت</button>
        <input id="searchInput" type="text" placeholder="جستجو در مراحل / شناسه..." oninput="render()" />
        <button class="btn" style="border-color:rgba(56,189,248,0.5);color:#7dd3fc;" onclick="openAddModal()">➕ افزودن تست‌کیس دستی</button>
        <button id="retryAllBtn" class="btn btn-retry" onclick="retryFailed()">🔄 تلاش مجدد ارسال (0)</button>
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

  <div id="addModal" class="modal-backdrop" onclick="if(event.target===this)closeAddModal()">
    <div class="modal-card">
      <div class="modal-header">
        <span id="modalTitle">➕ افزودن تست‌کیس دستی</span>
        <button class="btn" style="padding:3px 9px;" onclick="closeAddModal()">✕</button>
      </div>
      <div class="form-grid">
        <div class="form-field full">
          <label>عنوان تست‌کیس *</label>
          <input id="addTitle" type="text" placeholder="مثلاً: بررسی نمایش خطا هنگام ارسال فرم خالی" />
        </div>
        <div class="form-field">
          <label>اولویت</label>
          <select id="addPriority">
            <option value="Critical">Critical</option>
            <option value="High">High</option>
            <option value="Medium" selected>Medium</option>
            <option value="Low">Low</option>
          </select>
        </div>
        <div class="form-field">
          <label>شناسه سناریو (اختیاری)</label>
          <input id="addScenario" type="text" placeholder="TS_MANUAL" />
        </div>
        <div class="form-field full">
          <label>لینک مرجع / تصویر سند (اختیاری)</label>
          <input id="addRef" type="text" style="direction:ltr;text-align:left;" placeholder="https://..." />
        </div>
        <div class="form-field full">
          <label>مراحل اجرا (Test Steps) *</label>
          <textarea id="addSteps" placeholder="1. ...&#10;2. ..."></textarea>
        </div>
        <div class="form-field full">
          <label>نتیجه مورد انتظار (Expected Result) *</label>
          <textarea id="addExpected" placeholder="1. ..."></textarea>
        </div>
      </div>
      <div id="addModalErr" class="modal-err"></div>
      <div class="modal-actions">
        <button class="btn" onclick="closeAddModal()">انصراف</button>
        <button id="addSubmitBtn" class="btn btn-primary" onclick="submitManualCase()">ثبت در شیت</button>
      </div>
    </div>
  </div>

<script>
  let currentSheetId = new URLSearchParams(location.search).get("id") || "";
  let allCases = [];
  let activeFilter = "ALL";
  const failedRows = new Map();
  let testerSaveFailed = false;
  let gitlabNewIssueUrl = "";
  let currentUserStoryUrl = "";

  function testerStorageKey() {
    return "qa_tester_" + (currentSheetId || "default");
  }

  function restoreTester(sheetTester) {
    const sel = document.getElementById("testerSelect");
    const val = sheetTester || localStorage.getItem(testerStorageKey()) || localStorage.getItem("qa_tester_last") || "";
    sel.value = val;
    if (sheetTester) {
      localStorage.setItem(testerStorageKey(), sheetTester);
      localStorage.setItem("qa_tester_last", sheetTester);
    }
  }

  async function saveTester(val) {
    if (!currentSheetId) return true;
    setGlobalSync("در حال ثبت تست‌گیرنده در شیت...");
    try {
      const res = await fetch("/api/set-tester", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ sheetId: currentSheetId, tester: val }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || "خطا در ثبت تست‌گیرنده");
      testerSaveFailed = false;
      updateRetryBar();
      setGlobalSync(val ? `تست‌گیرنده (${val}) در شیت ثبت شد ✓` : "تست‌گیرنده در شیت پاک شد ✓", "ok");
      return true;
    } catch (e) {
      testerSaveFailed = true;
      updateRetryBar();
      setGlobalSync("خطا در ثبت تست‌گیرنده روی شیت: " + e.message, "err");
      return false;
    }
  }

  function onTesterChange() {
    const val = document.getElementById("testerSelect").value;
    localStorage.setItem(testerStorageKey(), val);
    localStorage.setItem("qa_tester_last", val);
    saveTester(val);
  }

  function updateRetryBar() {
    const btn = document.getElementById("retryAllBtn");
    if (!btn) return;
    const totalFailed = failedRows.size + (testerSaveFailed ? 1 : 0);
    if (totalFailed > 0) {
      btn.style.display = "inline-block";
      btn.textContent = `🔄 تلاش مجدد ارسال (${totalFailed})`;
    } else {
      btn.style.display = "none";
    }
  }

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
      gitlabNewIssueUrl = data.gitlabNewIssueUrl || "";
      currentUserStoryUrl = data.userStoryUrl || "";
      allCases = data.cases || [];
      failedRows.clear();
      testerSaveFailed = false;
      updateRetryBar();
      restoreTester(data.tester || "");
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

  function prioClass(p) {
    const v = (p || "").trim().toLowerCase();
    if (v === "critical" || v === "بحرانی") return "prio-critical";
    if (v === "high" || v === "بالا") return "prio-high";
    if (v === "medium" || v === "متوسط") return "prio-medium";
    if (v === "low" || v === "پایین") return "prio-low";
    return "";
  }

  function linkify(s) {
    const escaped = esc(s);
    return escaped.replace(/https?:\/\/[^\s&lt;&gt;&quot;&#39;]+/g, url => {
      return `<a class="inline-link" href="${url}" target="_blank" rel="noopener">${url}</a>`;
    });
  }

  function isImageUrl(url) {
    return /\.(png|jpe?g|gif|webp|svg|bmp)(\?.*)?$/i.test(url) || /\/uploads\//i.test(url);
  }

  function collectCaseLinks(c) {
    const urls = [];
    const seen = new Set();
    const addUrl = u => {
      const clean = (u || "").trim().replace(/[),.;]+$/, "");
      if (clean && /^https?:\/\//i.test(clean) && !seen.has(clean)) {
        seen.add(clean);
        urls.push(clean);
      }
    };
    if (c.refUrl) addUrl(c.refUrl);
    for (const field of [c.refLabel, c.steps, c.expected, c.notes]) {
      const matches = (field || "").match(/https?:\/\/[^\s<>"']+/g) || [];
      matches.forEach(addUrl);
    }
    return urls;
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

  function getIssueItems(c) {
    if (Array.isArray(c._issueInputs)) return c._issueInputs;
    const parts = (c.defectId || "").split(/[\r\n,]+/).map(s => s.trim()).filter(Boolean);
    return parts.length ? parts : [""];
  }

  function parseIssuesList(raw) {
    return (raw || "")
      .split(/[\r\n,]+/)
      .map(s => s.trim())
      .filter(Boolean)
      .map(parseIssueInfo)
      .filter(info => info.label);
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
      const pCls = prioClass(c.priority);
      const links = collectCaseLinks(c);
      const refsHtml = links.length ? `
        <div class="tc-refs">
          <span class="tc-refs-label">🔗 لینک مرجع / تصویر:</span>
          ${links.map(u => `<a class="ref-link" href="${esc(u)}" target="_blank" rel="noopener">${isImageUrl(u) ? "🖼️ " : ""}${esc(u)}</a>`).join("")}
        </div>` : "";
      const syncCls = c._syncState ? ` ${c._syncState}` : "";
      const syncMsg = c._syncMsg || "";
      return `
      <section class="tc-card ${cls}" id="card-${c.row}">
        <div class="tc-header">
          <span class="tc-id">${esc(c.id)}</span>
          <span class="tc-title">${esc(c.title)}</span>
          <div class="tc-header-actions">
            <span class="tc-prio ${pCls}">${esc(c.priority || "Medium")}</span>
            <button class="icon-btn" onclick="openEditModal(${c.row})" title="ویرایش تست‌کیس">✏️ ویرایش</button>
            <button class="icon-btn del" onclick="deleteCase(${c.row})" title="حذف تست‌کیس">🗑️ حذف</button>
          </div>
        </div>
        ${refsHtml}
        <div>
          <div class="col-label">مراحل اجرا (Test Steps)</div>
          <div class="pre-text">${linkify(c.steps)}</div>
        </div>
        <div>
          <div class="col-label">نتیجه مورد انتظار (Expected Result)</div>
          <div class="pre-text">${linkify(c.expected)}</div>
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
          <div class="issue-list">
            ${getIssueItems(c).map((item, idx, arr) => {
              const info = parseIssueInfo(item);
              const badge = info.label
                ? (info.url
                    ? `<a class="issue-badge" href="${esc(info.url)}" target="_blank" rel="noopener">${esc(info.label)} ↗</a>`
                    : `<span class="issue-badge">${esc(info.label)}</span>`)
                : "";
              const rmBtn = arr.length > 1
                ? `<button class="icon-btn del" type="button" onclick="removeIssueRow(${c.row}, ${idx})" title="حذف این لینک">✕</button>`
                : "";
              return `<div class="issue-wrap">
                <input class="defect-input" type="text" id="defect-${c.row}-${idx}" value="${esc(item)}" placeholder="لینک ایشو گیت‌لب (کپی/پیست)..." onchange="onIssueListChange(${c.row}, ${idx}, this.value)" />
                ${badge}
                ${rmBtn}
              </div>`;
            }).join("")}
            <button class="add-issue-link" type="button" onclick="addIssueRow(${c.row})">+ افزودن لینک ایشو دیگر</button>
          </div>
          ${gitlabNewIssueUrl ? `<a class="create-issue-btn" href="${esc(buildNewIssueUrl(c))}" target="_blank" rel="noopener" onclick="openNewIssue(event, ${c.row})">🐛 ثبت ایشو در گیت‌لب ↗</a>` : ""}
          <div class="row-sync${syncCls}" id="sync-${c.row}">${esc(syncMsg)}</div>
        </div>
      </section>`;
    }).join("");
  }

  function buildNewIssueUrl(c) {
    if (!gitlabNewIssueUrl) return "#";
    return `${gitlabNewIssueUrl}?issuable_template=QA_react_issue`;
  }

  function openNewIssue(event, row) {
    const c = allCases.find(x => x.row === row);
    if (!c || !gitlabNewIssueUrl) return;
    event.preventDefault();
    window.open(buildNewIssueUrl(c), "_blank", "noopener");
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

  function onIssueListChange(row, idx, val) {
    const c = allCases.find(x => x.row === row);
    if (!c) return;
    const items = [...getIssueItems(c)];
    items[idx] = (val || "").trim();
    const cleaned = items.filter(Boolean);
    c._issueInputs = cleaned.length ? cleaned : [""];
    c.defectId = cleaned.join("\n");
    render();
    saveRow(row);
  }

  function addIssueRow(row) {
    const c = allCases.find(x => x.row === row);
    if (!c) return;
    const items = [...getIssueItems(c)];
    items.push("");
    c._issueInputs = items;
    render();
    const newInput = document.getElementById(`defect-${row}-${items.length - 1}`);
    if (newInput) newInput.focus();
  }

  function removeIssueRow(row, idx) {
    const c = allCases.find(x => x.row === row);
    if (!c) return;
    const items = [...getIssueItems(c)];
    items.splice(idx, 1);
    const cleaned = items.filter(Boolean);
    c._issueInputs = cleaned.length ? cleaned : [""];
    const nextDefect = cleaned.join("\n");
    const changed = nextDefect !== (c.defectId || "");
    c.defectId = nextDefect;
    render();
    if (changed) saveRow(row);
  }

  async function saveRow(row) {
    const c = allCases.find(x => x.row === row);
    if (!c) return;
    const actualEl = document.getElementById(`actual-${row}`);
    if (actualEl) c.actual = actualEl.value;
    const inputs = document.querySelectorAll(`[id^="defect-${row}-"]`);
    if (inputs.length) {
      const vals = Array.from(inputs).map(el => el.value.trim()).filter(Boolean);
      c.defectId = vals.join("\n");
    }

    c._syncState = "";
    c._syncMsg = "در حال ذخیره در شیت...";
    const syncEl = document.getElementById(`sync-${row}`);
    if (syncEl) {
      syncEl.textContent = c._syncMsg;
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
      failedRows.delete(row);
      updateRetryBar();
      c._syncState = "ok";
      c._syncMsg = "در شیت ذخیره شد ✓";
      if (syncEl) {
        syncEl.textContent = c._syncMsg;
        syncEl.className = "row-sync ok";
      }
      setGlobalSync(`${c.id} در شیت ذخیره شد ✓`, "ok");
      return true;
    } catch (e) {
      const errText = "خطا در ذخیره روی گوگل شیت: " + (e.message || "عدم دسترسی به اینترنت");
      failedRows.set(row, errText);
      updateRetryBar();
      c._syncState = "err";
      c._syncMsg = errText;
      if (syncEl) {
        syncEl.textContent = errText;
        syncEl.className = "row-sync err";
      }
      setGlobalSync("خطا در ذخیره: " + e.message, "err");
      return false;
    }
  }

  async function retryFailed() {
    if (!failedRows.size && !testerSaveFailed) return;
    const rows = Array.from(failedRows.keys());
    const total = rows.length + (testerSaveFailed ? 1 : 0);
    setGlobalSync(`در حال ارسال مجدد ${total} مورد...`);
    let okCount = 0;
    if (testerSaveFailed) {
      const ok = await saveTester(document.getElementById("testerSelect").value);
      if (ok) okCount++;
    }
    for (const row of rows) {
      const ok = await saveRow(row);
      if (ok) okCount++;
    }
    const remaining = failedRows.size + (testerSaveFailed ? 1 : 0);
    if (remaining === 0) {
      setGlobalSync(`همه موارد (${okCount}) با موفقیت در شیت ذخیره شدند ✓`, "ok");
    } else {
      setGlobalSync(`${okCount} مورد ذخیره شد، ${remaining} مورد همچنان ناموفق است`, "err");
    }
  }

  let editingRow = null;

  function openAddModal() {
    if (!currentSheetId) {
      alert("لطفاً ابتدا یک شیت را بارگذاری کنید.");
      return;
    }
    editingRow = null;
    document.getElementById("modalTitle").textContent = "➕ افزودن تست‌کیس دستی";
    document.getElementById("addSubmitBtn").textContent = "ثبت در شیت";
    document.getElementById("addModalErr").textContent = "";
    document.getElementById("addTitle").value = "";
    document.getElementById("addPriority").value = "Medium";
    document.getElementById("addScenario").value = "TS_MANUAL";
    document.getElementById("addRef").value = "";
    document.getElementById("addSteps").value = "";
    document.getElementById("addExpected").value = "";
    document.getElementById("addModal").classList.add("open");
    document.getElementById("addTitle").focus();
  }

  function openEditModal(row) {
    const c = allCases.find(x => x.row === row);
    if (!c) return;
    editingRow = row;
    document.getElementById("modalTitle").textContent = `✏️ ویرایش تست‌کیس (${c.id})`;
    document.getElementById("addSubmitBtn").textContent = "ذخیره تغییرات";
    document.getElementById("addModalErr").textContent = "";
    document.getElementById("addTitle").value = c.title || "";
    document.getElementById("addPriority").value = c.priority || "Medium";
    document.getElementById("addScenario").value = c.scenarioId || "";
    document.getElementById("addRef").value = c.refUrl || c.refLabel || "";
    document.getElementById("addSteps").value = c.steps || "";
    document.getElementById("addExpected").value = c.expected || "";
    document.getElementById("addModal").classList.add("open");
    document.getElementById("addTitle").focus();
  }

  function closeAddModal() {
    editingRow = null;
    document.getElementById("addModal").classList.remove("open");
  }

  async function submitManualCase() {
    const title = document.getElementById("addTitle").value.trim();
    const priority = document.getElementById("addPriority").value;
    const scenarioId = document.getElementById("addScenario").value.trim() || (editingRow ? "" : "TS_MANUAL");
    const ref = document.getElementById("addRef").value.trim();
    const steps = document.getElementById("addSteps").value.trim();
    const expected = document.getElementById("addExpected").value.trim();
    const errEl = document.getElementById("addModalErr");
    const btn = document.getElementById("addSubmitBtn");

    if (!title || !steps || !expected) {
      errEl.textContent = "لطفاً عنوان، مراحل اجرا و نتیجه مورد انتظار را وارد کنید.";
      return;
    }

    btn.disabled = true;
    errEl.textContent = "";
    const isEdit = editingRow !== null;
    setGlobalSync(isEdit ? "در حال ذخیره تغییرات تست‌کیس..." : "در حال ثبت تست‌کیس جدید در شیت...");
    try {
      const endpoint = isEdit ? "/api/edit-case" : "/api/add-case";
      const payload = isEdit
        ? { sheetId: currentSheetId, row: editingRow, title, priority, scenarioId, ref, steps, expected }
        : { sheetId: currentSheetId, title, priority, scenarioId, ref, steps, expected };
      const res = await fetch(endpoint, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || "خطا در ثبت تست‌کیس");
      if (isEdit) {
        const target = allCases.find(x => x.row === editingRow);
        if (target) {
          target.title = data.case.title;
          target.priority = data.case.priority;
          target.scenarioId = data.case.scenarioId;
          target.refLabel = data.case.refLabel;
          target.refUrl = data.case.refUrl;
          target.steps = data.case.steps;
          target.expected = data.case.expected;
        }
        render();
        closeAddModal();
        setGlobalSync(`${target ? target.id : "تست‌کیس"} ویرایش و در شیت ذخیره شد ✓`, "ok");
      } else {
        allCases.push(data.case);
        updateStats();
        render();
        closeAddModal();
        setGlobalSync(`${data.case.id} به شیت اضافه شد ✓`, "ok");
      }
    } catch (e) {
      errEl.textContent = "خطا: " + e.message;
      setGlobalSync("خطا در ذخیره تست‌کیس: " + e.message, "err");
    } finally {
      btn.disabled = false;
    }
  }

  async function deleteCase(row) {
    const c = allCases.find(x => x.row === row);
    if (!c) return;
    const ok = confirm(`آیا مطمئن هستید که می‌خواهید تست‌کیس «${c.id} — ${c.title}» را حذف کنید؟\nاین ردیف به‌طور کامل از Google Sheet نیز حذف می‌شود.`);
    if (!ok) return;

    setGlobalSync(`در حال حذف ${c.id} از شیت...`);
    try {
      const res = await fetch("/api/delete-case", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ sheetId: currentSheetId, row }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || "خطا در حذف تست‌کیس");

      allCases = allCases.filter(x => x.row !== row);
      for (const item of allCases) {
        if (item.row > row) item.row -= 1;
      }
      const shifted = new Map();
      for (const [k, v] of failedRows.entries()) {
        if (k < row) shifted.set(k, v);
        else if (k > row) shifted.set(k - 1, v);
      }
      failedRows.clear();
      for (const [k, v] of shifted.entries()) failedRows.set(k, v);
      updateRetryBar();
      updateStats();
      render();
      setGlobalSync(`${c.id} از شیت حذف شد ✓`, "ok");
    } catch (e) {
      setGlobalSync("خطا در حذف تست‌کیس: " + e.message, "err");
      alert("خطا در حذف تست‌کیس: " + e.message);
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
        c._issueInputs = undefined;
        c._syncState = "";
        c._syncMsg = "";
      }
      failedRows.clear();
      updateRetryBar();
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
            const list = parseIssuesList(c.defectId);
            const issueCell = list.length
              ? list.map(info => info.url ? `<a href="${esc(info.url)}" style="color:#991b1b;font-weight:700;text-decoration:none;display:inline-block;margin-left:4px;">${esc(info.label)}</a>` : `<b>${esc(info.label)}</b>`).join(" ")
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
    const tester = document.getElementById("testerSelect").value;
    const now = new Date().toLocaleString("fa-IR");

    document.getElementById("printReport").innerHTML = `
      <div class="pr-header">
        <div>
          <div class="pr-title">گزارش اجرای تست‌ها — ${esc(title)}</div>
          <div style="font-size:11px;color:#475569;">خلاصه روند اجرا و جزئیات تست‌کیس‌ها</div>
        </div>
        <div class="pr-meta">
          ${tester ? `<div>تست‌گیرنده: <b>${esc(tester)}</b></div>` : ""}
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
            const list = parseIssuesList(c.defectId);
            const note = [c.actual, list.length ? `ایشو: ${list.map(i => i.label).join(", ")}` : ""].filter(Boolean).join("\n");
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
                self._send_json(HTTPStatus.OK, {"sheetId": "", "title": "شیت انتخاب نشده", "userStoryUrl": "", "gitlabNewIssueUrl": get_gitlab_new_issue_url(), "tester": "", "cases": []})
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

        if self.path == "/api/set-tester":
            try:
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                sheet_id = extract_sheet_id(body.get("sheetId", ""))
                tester = str(body.get("tester", "")).strip()
                set_tester(sheet_id, tester)
                self._send_json(HTTPStatus.OK, {"ok": True, "tester": tester})
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        if self.path == "/api/add-case":
            try:
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                sheet_id = extract_sheet_id(body.get("sheetId", ""))
                new_case = add_case(sheet_id, body)
                self._send_json(HTTPStatus.OK, {"ok": True, "case": new_case})
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        if self.path == "/api/edit-case":
            try:
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                sheet_id = extract_sheet_id(body.get("sheetId", ""))
                row = int(body["row"])
                updated = edit_case(sheet_id, row, body)
                self._send_json(HTTPStatus.OK, {"ok": True, "case": updated})
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        if self.path == "/api/delete-case":
            try:
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                sheet_id = extract_sheet_id(body.get("sheetId", ""))
                row = int(body["row"])
                delete_case(sheet_id, row)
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

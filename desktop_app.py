import os
import re
import sys
import json
import base64
import ctypes
import threading
import webbrowser
from io import BytesIO
from pathlib import Path
import webview
import pystray
from PIL import Image, ImageDraw
from pypdf import PdfReader
from groq import Groq

# Resolve base folder whether running as .py or compiled .exe
if getattr(sys, "frozen", False):
    BASE_DIR = Path(sys.executable).parent
else:
    BASE_DIR = Path(__file__).parent

SAVE_DIR = BASE_DIR / "saved_tables"
SAVE_DIR.mkdir(exist_ok=True)
CONFIG_FILE = BASE_DIR / "config.json"


# --- Crash-Free Win32 Window & 90% Opacity Helper ---
def apply_win32_window_state(
    window,
    width: int,
    height: int,
    x: int | None,
    y: int | None,
    top_most: bool,
    alpha: int,
    visible: bool = True,
):
    """Atomically update size, position, topmost, visibility, and opacity via Win32 API."""
    if sys.platform != "win32":
        return
    try:
        user32 = ctypes.windll.user32
        hwnd = None
        native_form = getattr(window, "native", None)
        if native_form is not None:
            hwnd = int(native_form.Handle.ToInt64())
        if not hwnd:
            hwnd = user32.FindWindowW(None, "Tickr.")
        if not hwnd:
            return

        SW_HIDE = 0
        SW_RESTORE = 9
        if not visible:
            user32.ShowWindow(hwnd, SW_HIDE)
            return
        user32.ShowWindow(hwnd, SW_RESTORE)

        # Apply layered window opacity (230 = 90%, 255 = 100%)
        GWL_EXSTYLE = -20
        WS_EX_LAYERED = 0x00080000
        LWA_ALPHA = 0x00000002
        style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        user32.SetWindowLongW(hwnd, GWL_EXSTYLE, style | WS_EX_LAYERED)
        user32.SetLayeredWindowAttributes(hwnd, 0, alpha, LWA_ALPHA)

        # Resize, position, and toggle TopMost in a single non-blocking OS call
        HWND_TOPMOST = -1
        HWND_NOTOPMOST = -2
        SWP_NOMOVE = 0x0002
        SWP_SHOWWINDOW = 0x0040
        insert_after = HWND_TOPMOST if top_most else HWND_NOTOPMOST
        flags = SWP_SHOWWINDOW | (SWP_NOMOVE if (x is None or y is None) else 0)
        user32.SetWindowPos(hwnd, insert_after, x or 0, y or 0, width, height, flags)
    except Exception:
        pass


# --- System Tray Icon Generator ---
def create_tray_icon_image() -> Image.Image:
    size = 64
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle([4, 4, 60, 60], radius=18, fill="#080808", outline="#FFFFFF", width=3)
    # Stylized 'T.' mark
    draw.line([18, 22, 38, 22], fill="#FFFFFF", width=4)
    draw.line([28, 22, 28, 44], fill="#FFFFFF", width=4)
    draw.ellipse([40, 38, 46, 44], fill="#FFFFFF")
    return img


# --- Backend API exposed to the UI ---
class TickrAPI:
    def __init__(self):
        self.window = None
        self.active_table_name = None
        self.tray_icon = None
        self.is_widget = False

    def open_url(self, url: str):
        webbrowser.open(url)

    def get_api_key(self) -> str:
        if os.environ.get("GROQ_API_KEY"):
            return os.environ["GROQ_API_KEY"]
        if CONFIG_FILE.exists():
            try:
                return json.loads(CONFIG_FILE.read_text(encoding="utf-8")).get("groq_api_key", "")
            except Exception:
                pass
        return ""

    def test_api_key(self, key: str) -> dict:
        key = key.strip()
        if not key.startswith("gsk_"):
            return {"ok": False, "error": "Groq keys always start with 'gsk_'."}
        try:
            client = Groq(api_key=key)
            client.models.list()
            CONFIG_FILE.write_text(json.dumps({"groq_api_key": key}, indent=2), encoding="utf-8")
            return {"ok": True}
        except Exception:
            return {"ok": False, "error": "Invalid API key or no internet connection."}

    def list_tables(self) -> list[str]:
        return [f.stem for f in sorted(SAVE_DIR.glob("*.json"))]

    def get_active_or_first_table(self) -> dict:
        names = self.list_tables()
        if not names:
            return {"empty": True}
        target = self.active_table_name if self.active_table_name in names else names[0]
        return self.load_table(target)

    def load_table(self, name: str) -> dict:
        path = SAVE_DIR / f"{name}.json"
        if not path.exists():
            return {"error": "Table not found"}
        self.active_table_name = name
        return json.loads(path.read_text(encoding="utf-8"))

    def save_table(self, name: str, columns: list[str], rows: list[dict]) -> dict:
        clean = re.sub(r"[^\w\s-]", "", name).strip() or "Untitled_Schedule"
        path = SAVE_DIR / f"{clean}.json"
        payload = {"name": clean, "columns": columns, "rows": rows}
        path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        self.active_table_name = clean
        return {"ok": True, "name": clean}

    def delete_table(self, name: str) -> dict:
        path = SAVE_DIR / f"{name}.json"
        if path.exists():
            path.unlink()
        if self.active_table_name == name:
            self.active_table_name = None
        return {"ok": True}

    # --- Thread-Safe Window & Widget Lifecycle Controls ---
    def minimize_main(self):
        if sys.platform == "win32" and self.window:
            native_form = getattr(self.window, "native", None)
            hwnd = (
                int(native_form.Handle.ToInt64())
                if native_form
                else ctypes.windll.user32.FindWindowW(None, "Tickr.")
            )
            if hwnd:
                ctypes.windll.user32.ShowWindow(hwnd, 6)  # SW_MINIMIZE

    def enter_widget_mode(self):
        """Morph into 90% opacity compact desktop widget + stay in system tray."""
        self.is_widget = True
        apply_win32_window_state(
            self.window, width=340, height=400, x=36, y=36, top_most=True, alpha=230, visible=True
        )

    def hide_to_tray_completely(self):
        """Hide widget so Tickr. lives silently in the system tray."""
        apply_win32_window_state(
            self.window, width=340, height=400, x=None, y=None, top_most=False, alpha=255, visible=False
        )

    def restore_full_mode(self):
        """Restore full 100% opacity main window from widget or system tray."""
        self.is_widget = False
        apply_win32_window_state(
            self.window, width=1140, height=760, x=140, y=90, top_most=False, alpha=255, visible=True
        )
        if self.window:
            threading.Thread(
                target=lambda: self.window.evaluate_js("setAppMode('full')"), daemon=True
            ).start()

    def open_widget_from_tray(self):
        self.enter_widget_mode()
        if self.window:
            threading.Thread(
                target=lambda: self.window.evaluate_js("setAppMode('widget')"), daemon=True
            ).start()

    def quit_completely(self):
        if self.tray_icon:
            self.tray_icon.stop()
        if self.window:
            self.window.destroy()
        os._exit(0)

    def parse_pdf(self, pdf_base64: str, custom_prompt: str = "") -> dict:
        api_key = self.get_api_key()
        if not api_key:
            return {"error": "Missing Groq API Key. Click 'API Key' (top right) to connect one."}

        try:
            pdf_bytes = base64.b64decode(pdf_base64.split(",")[-1])
            reader = PdfReader(BytesIO(pdf_bytes))
            raw = "\n".join(page.extract_text() or "" for page in reader.pages)
            cleaned = re.sub(r"[ \t]+", " ", raw)
            cleaned = re.sub(r"\n{2,}", "\n", cleaned).strip()
            if not cleaned:
                return {"error": "Could not extract text from this PDF (it might be a scanned image)."}

            client = Groq(api_key=api_key)
            extra = (
                f"\nUser Custom Instructions (HIGHEST PRIORITY):\n{custom_prompt.strip()[:400]}\n"
                if custom_prompt.strip()
                else ""
            )

            system_prompt = f"""
            You are a precision schedule parser. Convert the provided document text into a clean, actionable timetable.
            Output ONLY using this exact pipe-delimited format (no markdown fences, no commentary):

            TITLE: Short Schedule Title
            COLUMNS: Col1 | Col2 | Col3
            ROW: val1 | val2 | val3
            ROW: val1 | val2 | val3

            Rules:
            - Order columns from broadest grouping to specific action (e.g., Week | Dates | Subject | Topics).
            - Every ROW MUST have the exact same number of '|' separated values as COLUMNS.
            - Never put '|' inside a cell value (use ';' to separate distinct sub-sections within a cell).
            - Keep consecutive rows belonging to the same Week/Day grouped together in order.
            {extra}
            """

            models_to_try = ["openai/gpt-oss-120b", "openai/gpt-oss-20b"]
            response = None
            last_err = None

            for model_name in models_to_try:
                try:
                    response = client.chat.completions.create(
                        model=model_name,
                        messages=[
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": f"Document content:\n\n{cleaned[:18000]}"},
                        ],
                        reasoning_effort="low",
                        max_tokens=3500,
                        temperature=0.1,
                    )
                    break
                except Exception as e:
                    last_err = e
                    if "413" in str(e) or "rate_limit_exceeded" in str(e):
                        continue
                    raise

            if response is None:
                return {"error": str(last_err)}

            raw_text = (response.choices[0].message.content or "").strip()
            suggested_name = "Daily Schedule"
            columns = ["Week", "Dates", "Subject", "Topics"]
            rows = []

            for line in raw_text.splitlines():
                line = line.strip()
                if line.startswith("TITLE:"):
                    suggested_name = line.replace("TITLE:", "", 1).strip() or suggested_name
                elif line.startswith("COLUMNS:"):
                    cols = [c.strip() for c in line.replace("COLUMNS:", "", 1).split("|") if c.strip()]
                    if cols:
                        columns = cols
                elif line.startswith("ROW:"):
                    vals = [
                        "\n".join(p.strip() for p in v.strip().split(";") if p.strip())
                        for v in line.replace("ROW:", "", 1).split("|")
                    ]
                    padded = (vals + [""] * len(columns))[:len(columns)]
                    rows.append({"done": False, "cells": padded})

            if not rows:
                return {"error": "Could not parse rows from AI output. Try simplifying your prompt."}

            return {"name": suggested_name, "columns": columns, "rows": rows}
        except Exception as e:
            return {"error": str(e)}


# --- Unified B&W Minimalist UI (Full App Mode + Desktop Widget Mode) ---
HTML_UI = """
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Google+Sans:wght@400;500;600;700&display=swap" rel="stylesheet">
<style>
  :root {
    --bg: #050505;
    --surface: #0F0F0F;
    --surface-hover: #171717;
    --border: #242424;
    --text: #FFFFFF;
    --muted: #888888;
    --danger: #FF5555;
  }

  * {
    box-sizing: border-box;
    margin: 0;
    padding: 0;
    font-family: "Google Sans", -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
  }

  html, body {
    background: var(--bg);
    color: var(--text);
    height: 100%;
    border: 1px solid #262626;
    overflow: hidden;
    display: flex;
    flex-direction: column;
    -webkit-font-smoothing: antialiased;
  }

  body.widget-mode {
    border-radius: 24px;
    border: 1px solid #2F2F2F;
    background: #080808;
  }

  /* Custom Borderless Titlebar */
  .titlebar {
    height: 46px;
    padding: 0 18px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    border-bottom: 1px solid var(--border);
    background: var(--bg);
    user-select: none;
    flex-shrink: 0;
  }
  body.widget-mode .titlebar {
    height: 44px;
    padding: 0 16px;
    border-bottom: none;
    background: transparent;
  }
  .drag-region {
    flex: 1;
    height: 100%;
    display: flex;
    align-items: center;
    gap: 8px;
    overflow: hidden;
    white-space: nowrap;
  }
  .brand-title {
    font-size: 16px;
    font-weight: 700;
    letter-spacing: -0.02em;
    color: #FFFFFF;
  }
  body.widget-mode .brand-title {
    font-size: 11.5px;
    font-weight: 600;
    letter-spacing: 0.12em;
    text-transform: uppercase;
    color: #A0A0A0;
  }
  .win-controls {
    display: flex;
    align-items: center;
    gap: 6px;
  }
  .win-btn {
    background: transparent;
    border: 1px solid var(--border);
    color: var(--muted);
    height: 27px;
    padding: 0 11px;
    border-radius: 999px;
    font-size: 12px;
    font-weight: 500;
    cursor: pointer;
    transition: all 0.14s ease;
  }
  .win-btn:hover {
    color: var(--text);
    border-color: var(--text);
    background: var(--surface);
  }
  .win-btn.close-btn:hover {
    background: #FFFFFF;
    color: #000000;
    border-color: #FFFFFF;
  }

  /* Main Scrollable Body */
  .container {
    flex: 1;
    overflow-y: auto;
    padding: 22px 28px 28px 28px;
  }
  body.widget-mode .container {
    padding: 2px 16px 16px 16px;
    display: flex;
    flex-direction: column;
  }
  ::-webkit-scrollbar { width: 5px; height: 5px; }
  ::-webkit-scrollbar-track { background: transparent; }
  ::-webkit-scrollbar-thumb { background: #2B2B2B; border-radius: 999px; }
  ::-webkit-scrollbar-thumb:hover { background: #555555; }

  /* Pill Tabs */
  .tabs {
    display: flex;
    gap: 8px;
    overflow-x: auto;
    margin-bottom: 20px;
    padding-bottom: 2px;
  }
  .tab {
    padding: 8px 18px;
    cursor: pointer;
    color: var(--muted);
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 999px;
    font-size: 13px;
    font-weight: 500;
    transition: all 0.15s ease;
    white-space: nowrap;
  }
  .tab:hover { color: var(--text); border-color: #4A4A4A; }
  .tab.active {
    background: #FFFFFF;
    color: #000000;
    border-color: #FFFFFF;
    font-weight: 600;
  }

  /* Inputs & Cards */
  .panel {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 18px;
    padding: 20px;
  }
  textarea, input[type="text"], input[type="password"] {
    width: 100%;
    background: var(--bg);
    border: 1px solid var(--border);
    color: var(--text);
    border-radius: 12px;
    padding: 11px 14px;
    font-size: 13.5px;
    outline: none;
    transition: border-color 0.15s ease;
  }
  textarea:focus, input:focus { border-color: #FFFFFF; }
  textarea::placeholder, input::placeholder { color: #555555; }

  .dropzone {
    border: 1px dashed #3A3A3A;
    background: var(--bg);
    border-radius: 14px;
    padding: 22px 20px;
    text-align: center;
    cursor: pointer;
    margin: 12px 0 14px 0;
    transition: all 0.15s ease;
  }
  .dropzone:hover { border-color: #FFFFFF; background: var(--surface-hover); }
  .drop-title { font-size: 14px; font-weight: 600; color: #FFFFFF; }
  .drop-sub { font-size: 12px; color: var(--muted); margin-top: 4px; }

  /* Monochrome Pill Buttons */
  .btn {
    background: #FFFFFF;
    color: #000000;
    border: 1px solid #FFFFFF;
    padding: 9px 20px;
    border-radius: 999px;
    font-size: 13px;
    font-weight: 600;
    cursor: pointer;
    transition: opacity 0.15s ease, transform 0.1s ease;
  }
  .btn:hover { opacity: 0.88; }
  .btn:active { transform: scale(0.98); }
  .btn:disabled { opacity: 0.35; cursor: not-allowed; }

  .btn-secondary {
    background: var(--surface);
    border: 1px solid var(--border);
    color: var(--text);
  }
  .btn-secondary:hover { border-color: #FFFFFF; background: var(--surface-hover); }

  .btn-danger {
    background: transparent;
    border: 1px solid #331C1C;
    color: var(--danger);
  }
  .btn-danger:hover { background: rgba(255, 85, 85, 0.1); border-color: var(--danger); }

  /* Progress Header */
  .progress-bar-wrap {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 14px;
    padding: 12px 16px;
    margin-bottom: 14px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 16px;
  }
  .progress-track {
    flex: 1;
    max-width: 300px;
    height: 6px;
    background: #1F1F1F;
    border-radius: 999px;
    overflow: hidden;
  }
  .progress-fill {
    height: 100%;
    background: #FFFFFF;
    width: 0%;
    border-radius: 999px;
    transition: width 0.25s ease;
  }

  /* Full Table Grid */
  .table-wrap {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 16px;
    overflow: hidden;
    margin-top: 14px;
  }
  table { width: 100%; border-collapse: collapse; table-layout: fixed; }
  th {
    background: #0A0A0A;
    color: var(--muted);
    font-size: 11px;
    font-weight: 600;
    text-transform: uppercase;
    letter-spacing: 0.06em;
    text-align: left;
    padding: 11px 14px;
    border-bottom: 1px solid var(--border);
  }
  td {
    padding: 11px 14px;
    border-bottom: 1px solid #1A1A1A;
    font-size: 13.5px;
    color: var(--text);
    vertical-align: top;
    word-wrap: break-word;
    white-space: pre-wrap;
    line-height: 1.5;
  }
  tr:last-child td { border-bottom: none; }
  tr:hover td { background: #131313; }
  tr.done td { opacity: 0.35; text-decoration: line-through; }
  tr.done td:first-child { text-decoration: none; opacity: 1; }
  td[contenteditable="true"]:focus {
    background: #1B1B1B;
    outline: none;
    box-shadow: inset 0 0 0 1px #FFFFFF;
  }

  /* Circular Monochrome Checkbox */
  input[type="checkbox"] {
    appearance: none;
    -webkit-appearance: none;
    width: 17px;
    height: 17px;
    min-width: 17px;
    border: 1.5px solid #666666;
    border-radius: 50%;
    background: transparent;
    cursor: pointer;
    display: inline-grid;
    place-content: center;
    margin-top: 2px;
    transition: all 0.14s ease;
  }
  input[type="checkbox"]:hover { border-color: #FFFFFF; }
  input[type="checkbox"]:checked { background: #FFFFFF; border-color: #FFFFFF; }
  input[type="checkbox"]:checked::after {
    content: "";
    width: 4px;
    height: 8px;
    border: solid #000000;
    border-width: 0 2px 2px 0;
    transform: rotate(45deg);
    margin-bottom: 2px;
  }

  .row-actions { display: flex; gap: 10px; align-items: center; margin-top: 14px; }
  .footer-bar { display: flex; justify-content: space-between; align-items: center; margin-top: 14px; }
  .error-box {
    background: rgba(255, 85, 85, 0.08);
    border: 1px solid var(--danger);
    color: var(--danger);
    padding: 10px 14px;
    border-radius: 12px;
    margin-top: 12px;
    font-size: 13px;
  }

  /* --- NOTHING-STYLE DESKTOP WIDGET VIEW --- */
  #widgetArea {
    flex: 1;
    display: flex;
    flex-direction: column;
    justify-content: space-between;
    overflow: hidden;
  }
  .widget-subhead {
    display: flex;
    align-items: baseline;
    justify-content: space-between;
    margin-bottom: 10px;
    padding-bottom: 8px;
    border-bottom: 1px solid #1C1C1C;
  }
  .widget-schedule-name {
    font-size: 15px;
    font-weight: 700;
    color: #FFFFFF;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
    max-width: 210px;
  }
  .widget-counter {
    font-size: 11.5px;
    font-weight: 600;
    letter-spacing: 0.06em;
    color: #888888;
  }
  .widget-list {
    flex: 1;
    overflow-y: auto;
    padding-right: 4px;
  }
  .w-item {
    display: flex;
    align-items: flex-start;
    gap: 10px;
    padding: 8px 2px;
    font-size: 13px;
    line-height: 1.4;
  }
  .w-bullet {
    width: 6px;
    height: 6px;
    min-width: 6px;
    border-radius: 50%;
    background: #FFFFFF;
    margin-top: 6px;
    cursor: pointer;
    transition: transform 0.12s ease, background 0.12s ease;
  }
  .w-item:hover .w-bullet { transform: scale(1.35); }
  .w-item.done .w-bullet { background: #3A3A3A; }
  .w-item.done .w-body { opacity: 0.35; text-decoration: line-through; }
  .w-tag {
    font-size: 11px;
    font-weight: 600;
    color: #7A7A7A;
    margin-right: 8px;
    letter-spacing: 0.02em;
  }
  .w-task { color: #F2F2F2; cursor: pointer; }

  .widget-footer {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    padding-top: 10px;
    margin-top: 6px;
    border-top: 1px solid #1A1A1A;
  }
  .widget-quick-input {
    flex: 1;
    background: #121212;
    border: 1px solid #242424;
    border-radius: 999px;
    padding: 7px 13px;
    font-size: 12px;
    color: #FFFFFF;
    outline: none;
  }
  .widget-quick-input:focus { border-color: #FFFFFF; }
  .widget-fab {
    width: 34px;
    height: 34px;
    min-width: 34px;
    border-radius: 50%;
    background: #FFFFFF;
    color: #000000;
    border: none;
    font-size: 19px;
    font-weight: 600;
    display: inline-grid;
    place-content: center;
    cursor: pointer;
    transition: transform 0.12s ease;
  }
  .widget-fab:hover { transform: scale(1.06); }
  .widget-fab:active { transform: scale(0.95); }

  /* Modal */
  .modal-bg {
    position: fixed;
    inset: 0;
    background: rgba(0, 0, 0, 0.8);
    backdrop-filter: blur(4px);
    display: none;
    align-items: center;
    justify-content: center;
    z-index: 50;
  }
  .modal {
    background: var(--surface);
    border: 1px solid #333333;
    padding: 24px;
    border-radius: 18px;
    width: 430px;
  }
</style>
</head>
<body>

<!-- Frameless Custom Top Bar -->
<div class="titlebar">
  <div class="drag-region pywebview-drag-region">
    <span class="brand-title" id="headerTitle">Tickr.</span>
  </div>
  <div class="win-controls" id="fullControls">
    <button class="win-btn" onclick="openSettings()">API Key</button>
    <button class="win-btn" onclick="window.pywebview.api.minimize_main()" title="Minimize">—</button>
    <button class="win-btn close-btn" onclick="switchToWidget()" title="Minimize to Widget & Tray">✕</button>
  </div>
  <div class="win-controls" id="widgetControls" style="display:none">
    <button class="win-btn" onclick="switchToFull()" title="Expand Tickr.">↗</button>
    <button class="win-btn close-btn" onclick="window.pywebview.api.hide_to_tray_completely()" title="Hide to Tray">✕</button>
  </div>
</div>

<div class="container">
  <!-- FULL APP VIEW -->
  <div id="fullAppArea">
    <div class="tabs" id="tabBar"></div>

    <div id="viewCreate">
      <div class="panel">
        <textarea id="customPrompt" rows="2" placeholder="Custom prompt (optional) — e.g., Group by week number and divide into ICT, Maths, Physics"></textarea>

        <div class="dropzone" onclick="document.getElementById('pdfInput').click()">
          <div class="drop-title" id="dropLabel">Select a PDF timetable</div>
          <div class="drop-sub" id="dropSub">Choose a PDF, adjust your prompt if needed, then click Generate</div>
          <input type="file" id="pdfInput" accept="application/pdf" style="display:none" onchange="handleFile(this)">
        </div>

        <div style="display:flex; gap:10px; align-items:center;">
          <button class="btn" id="generateBtn" onclick="runParse()" disabled>Generate</button>
          <span id="statusText" style="color:var(--muted); font-size:13px;"></span>
        </div>

        <div id="errorBox" class="error-box" style="display:none"></div>
      </div>

      <div id="draftSection" style="display:none">
        <div class="table-wrap"><table id="draftTable"></table></div>
        <div class="row-actions">
          <button class="btn btn-secondary" onclick="addRow(true)">+ Add Row</button>
          <input type="text" id="saveNameInput" placeholder="Schedule name..." style="max-width:280px; margin-left:auto;">
          <button class="btn" onclick="saveCurrentDraft()">Save Table</button>
        </div>
      </div>
    </div>

    <div id="viewSaved" style="display:none">
      <div class="progress-bar-wrap">
        <div>
          <span style="font-size:15px; font-weight:700;" id="progressRatio">0 / 0</span>
          <span style="font-size:12.5px; color:var(--muted); margin-left:6px;">completed</span>
        </div>
        <div class="progress-track">
          <div class="progress-fill" id="progressFill"></div>
        </div>
      </div>

      <div class="table-wrap"><table id="savedTable"></table></div>

      <div class="footer-bar">
        <button class="btn btn-secondary" onclick="addRow(false)">+ Add Row</button>
        <button class="btn btn-danger" onclick="deleteCurrentSaved()">Delete</button>
      </div>
    </div>
  </div>

  <!-- DESKTOP WIDGET VIEW -->
  <div id="widgetArea" style="display:none">
    <div>
      <div class="widget-subhead">
        <span class="widget-schedule-name" id="widgetScheduleName">No Schedule</span>
        <span class="widget-counter" id="widgetCounter">0 / 0</span>
      </div>
    </div>
    <div class="widget-list" id="widgetList"></div>
    <div class="widget-footer">
      <input type="text" class="widget-quick-input" id="widgetQuickInput" placeholder="Quick add task..." onkeydown="if(event.key==='Enter') quickAddFromWidget()">
      <button class="widget-fab" onclick="quickAddFromWidget()" title="Add Task">+</button>
    </div>
  </div>
</div>

<!-- API Key Modal -->
<div class="modal-bg" id="settingsModal">
  <div class="modal">
    <h3 style="margin-bottom:6px; font-size:16px; font-weight:700;">Connect Free Groq AI</h3>
    <p style="color:var(--muted); font-size:13px; line-height:1.6; margin-bottom:14px;">
      1. Open <a href="#" onclick="window.pywebview.api.open_url('https://console.groq.com/keys'); return false;" style="color:#FFFFFF; font-weight:600; text-decoration:underline;">console.groq.com/keys ↗</a><br>
      2. Click <b>Create API Key</b> and copy it<br>
      3. Paste it below (saved locally on your PC)
    </p>
    <input type="password" id="apiKeyInput" placeholder="gsk_...">
    <div id="keyStatus" style="font-size:12.5px; margin-top:8px; color:var(--muted);"></div>
    <div style="display:flex; justify-content:flex-end; gap:8px; margin-top:16px;">
      <button class="btn btn-secondary" onclick="closeSettings()">Cancel</button>
      <button class="btn" id="saveKeyBtn" onclick="saveKey()">Verify & Save</button>
    </div>
  </div>
</div>

<script>
let activeTab = "__create__";
let savedNames = [];
let currentPdfBase64 = null;
let draftData = null;
let savedData = null;

window.addEventListener("pywebviewready", async () => {
  await refreshTabs();
  const key = await window.pywebview.api.get_api_key();
  if (!key) openSettings();
});

async function switchToWidget() {
  await setAppMode("widget");
  await window.pywebview.api.enter_widget_mode();
}

async function switchToFull() {
  await window.pywebview.api.restore_full_mode();
}

async function setAppMode(mode) {
  if (mode === "widget") {
    document.body.classList.add("widget-mode");
    document.getElementById("headerTitle").textContent = "TODAY'S SCHEDULE";
    document.getElementById("fullControls").style.display = "none";
    document.getElementById("widgetControls").style.display = "flex";
    document.getElementById("fullAppArea").style.display = "none";
    document.getElementById("widgetArea").style.display = "flex";
    await renderWidget();
  } else {
    document.body.classList.remove("widget-mode");
    document.getElementById("headerTitle").textContent = "Tickr.";
    document.getElementById("fullControls").style.display = "flex";
    document.getElementById("widgetControls").style.display = "none";
    document.getElementById("fullAppArea").style.display = "block";
    document.getElementById("widgetArea").style.display = "none";
    await refreshTabs();
    if (activeTab !== "__create__") {
      savedData = await window.pywebview.api.load_table(activeTab);
      renderTable("savedTable", savedData, false);
    }
  }
}

async function renderWidget() {
  const res = await window.pywebview.api.get_active_or_first_table();
  const list = document.getElementById("widgetList");
  const nameEl = document.getElementById("widgetScheduleName");
  const countEl = document.getElementById("widgetCounter");
  list.innerHTML = "";

  if (!res || res.empty || res.error) {
    nameEl.textContent = "No Schedule";
    countEl.textContent = "0 / 0";
    list.innerHTML = '<div style="color:#666; font-size:12.5px; padding:18px 2px;">No saved schedule yet. Type below to add a task or click ↗ to parse a PDF.</div>';
    return;
  }

  savedData = res;
  nameEl.textContent = savedData.name;
  const updateCount = () => {
    const done = savedData.rows.filter(r => r.done).length;
    countEl.textContent = `${done} / ${savedData.rows.length}`;
  };
  updateCount();

  savedData.rows.forEach((row) => {
    const item = document.createElement("div");
    item.className = "w-item" + (row.done ? " done" : "");

    const toggleDone = async () => {
      row.done = !row.done;
      item.classList.toggle("done", row.done);
      await window.pywebview.api.save_table(savedData.name, savedData.columns, savedData.rows);
      updateCount();
    };

    const dot = document.createElement("span");
    dot.className = "w-bullet";
    dot.onclick = toggleDone;

    const body = document.createElement("div");
    body.className = "w-body";
    body.onclick = toggleDone;

    const nonEmpty = row.cells.filter(c => c && c.trim() !== "");
    if (nonEmpty.length > 1) {
      const tag = document.createElement("span");
      tag.className = "w-tag";
      tag.textContent = nonEmpty.slice(0, -1).join(" · ");
      body.appendChild(tag);
    }
    const task = document.createElement("span");
    task.className = "w-task";
    task.textContent = nonEmpty.length ? nonEmpty[nonEmpty.length - 1] : "(Empty item)";
    body.appendChild(task);

    item.appendChild(dot);
    item.appendChild(body);
    list.appendChild(item);
  });
}

async function quickAddFromWidget() {
  const input = document.getElementById("widgetQuickInput");
  const text = input.value.trim();
  if (!text) return;
  input.value = "";

  if (!savedData || savedData.empty || savedData.error) {
    savedData = { name: "Quick Tasks", columns: ["Task"], rows: [] };
    activeTab = "Quick Tasks";
  }

  const newCells = new Array(savedData.columns.length).fill("");
  newCells[newCells.length - 1] = text;
  savedData.rows.push({ done: false, cells: newCells });
  await window.pywebview.api.save_table(savedData.name, savedData.columns, savedData.rows);
  await renderWidget();
}

async function refreshTabs() {
  savedNames = await window.pywebview.api.list_tables();
  const bar = document.getElementById("tabBar");
  bar.innerHTML = "";

  const createTab = document.createElement("div");
  createTab.className = "tab" + (activeTab === "__create__" ? " active" : "");
  createTab.textContent = "+ New";
  createTab.onclick = () => switchTab("__create__");
  bar.appendChild(createTab);

  savedNames.forEach(name => {
    const t = document.createElement("div");
    t.className = "tab" + (activeTab === name ? " active" : "");
    t.textContent = name;
    t.onclick = () => switchTab(name);
    bar.appendChild(t);
  });
}

async function switchTab(name) {
  activeTab = name;
  await refreshTabs();
  if (name === "__create__") {
    document.getElementById("viewCreate").style.display = "block";
    document.getElementById("viewSaved").style.display = "none";
  } else {
    document.getElementById("viewCreate").style.display = "none";
    document.getElementById("viewSaved").style.display = "block";
    savedData = await window.pywebview.api.load_table(name);
    renderTable("savedTable", savedData, false);
  }
}

function handleFile(input) {
  const file = input.files[0];
  if (!file) return;
  document.getElementById("dropLabel").textContent = file.name;
  document.getElementById("dropSub").textContent = "PDF ready — click Generate when you're ready";
  const reader = new FileReader();
  reader.onload = (e) => {
    currentPdfBase64 = e.target.result;
    document.getElementById("generateBtn").disabled = false;
  };
  reader.readAsDataURL(file);
}

async function runParse() {
  if (!currentPdfBase64) return;
  const errBox = document.getElementById("errorBox");
  const status = document.getElementById("statusText");
  const genBtn = document.getElementById("generateBtn");

  errBox.style.display = "none";
  genBtn.disabled = true;
  status.textContent = "Generating...";

  const prompt = document.getElementById("customPrompt").value;
  const res = await window.pywebview.api.parse_pdf(currentPdfBase64, prompt);

  genBtn.disabled = false;
  status.textContent = "";

  if (res.error) {
    errBox.textContent = res.error;
    errBox.style.display = "block";
    return;
  }

  draftData = res;
  genBtn.textContent = "Regenerate";
  document.getElementById("draftSection").style.display = "block";
  document.getElementById("saveNameInput").value = res.name;
  renderTable("draftTable", draftData, true);
}

function renderTable(tableId, data, isDraft) {
  const table = document.getElementById(tableId);
  table.innerHTML = "";

  const thead = document.createElement("thead");
  const hRow = document.createElement("tr");
  const thCheck = document.createElement("th");
  thCheck.style.width = "46px";
  thCheck.textContent = "✓";
  hRow.appendChild(thCheck);

  data.columns.forEach((col, cIdx) => {
    const th = document.createElement("th");
    th.textContent = col;
    if (cIdx === data.columns.length - 1) th.style.width = "48%";
    hRow.appendChild(th);
  });
  thead.appendChild(hRow);
  table.appendChild(thead);

  const tbody = document.createElement("tbody");
  const groupCount = data.columns.length >= 3 ? data.columns.length - 2 : 0;
  let lastGroupVals = new Array(groupCount).fill(null);

  data.rows.forEach((row) => {
    const tr = document.createElement("tr");
    if (row.done) tr.classList.add("done");

    const tdCheck = document.createElement("td");
    const cb = document.createElement("input");
    cb.type = "checkbox";
    cb.checked = !!row.done;
    cb.onchange = async () => {
      row.done = cb.checked;
      tr.classList.toggle("done", row.done);
      if (!isDraft) {
        await window.pywebview.api.save_table(data.name, data.columns, data.rows);
        updateProgress();
      }
    };
    tdCheck.appendChild(cb);
    tr.appendChild(tdCheck);

    let isNewGroup = false;
    for (let g = 0; g < groupCount; g++) {
      if ((row.cells[g] || "") !== lastGroupVals[g]) isNewGroup = true;
    }
    if (isNewGroup) {
      for (let g = 0; g < groupCount; g++) lastGroupVals[g] = row.cells[g] || "";
    }

    data.columns.forEach((_, cIdx) => {
      const td = document.createElement("td");
      td.contentEditable = "true";
      const val = row.cells[cIdx] || "";
      td.textContent = (!isNewGroup && cIdx < groupCount) ? "" : val;
      if (isNewGroup && cIdx < groupCount) td.style.fontWeight = "600";
      td.onblur = async () => {
        row.cells[cIdx] = td.textContent.trim();
        if (!isDraft) {
          await window.pywebview.api.save_table(data.name, data.columns, data.rows);
        }
      };
      tr.appendChild(td);
    });

    tbody.appendChild(tr);
  });

  table.appendChild(tbody);
  if (!isDraft) updateProgress();
}

function updateProgress() {
  if (!savedData) return;
  const total = savedData.rows.length;
  const done = savedData.rows.filter(r => r.done).length;
  const pct = total > 0 ? Math.round((done / total) * 100) : 0;
  document.getElementById("progressRatio").textContent = `${done} / ${total}`;
  document.getElementById("progressFill").style.width = `${pct}%`;
}

async function addRow(isDraft) {
  const target = isDraft ? draftData : savedData;
  if (!target) return;
  target.rows.push({ done: false, cells: new Array(target.columns.length).fill("") });
  renderTable(isDraft ? "draftTable" : "savedTable", target, isDraft);
  if (!isDraft) await window.pywebview.api.save_table(target.name, target.columns, target.rows);
}

async function saveCurrentDraft() {
  if (!draftData) return;
  const name = document.getElementById("saveNameInput").value.trim() || "Daily Schedule";
  const res = await window.pywebview.api.save_table(name, draftData.columns, draftData.rows);
  draftData = null;
  currentPdfBase64 = null;
  document.getElementById("draftSection").style.display = "none";
  const genBtn = document.getElementById("generateBtn");
  genBtn.textContent = "Generate";
  genBtn.disabled = true;
  document.getElementById("dropLabel").textContent = "Select a PDF timetable";
  document.getElementById("dropSub").textContent = "Choose a PDF, adjust your prompt if needed, then click Generate";
  await switchTab(res.name);
}

async function deleteCurrentSaved() {
  if (!savedData) return;
  await window.pywebview.api.delete_table(savedData.name);
  savedData = null;
  await switchTab("__create__");
}

async function openSettings() {
  document.getElementById("keyStatus").textContent = "";
  document.getElementById("apiKeyInput").value = await window.pywebview.api.get_api_key();
  document.getElementById("settingsModal").style.display = "flex";
}
function closeSettings() {
  document.getElementById("settingsModal").style.display = "none";
}
async function saveKey() {
  const val = document.getElementById("apiKeyInput").value;
  const status = document.getElementById("keyStatus");
  const btn = document.getElementById("saveKeyBtn");

  btn.disabled = true;
  status.style.color = "var(--muted)";
  status.textContent = "Checking key...";

  const res = await window.pywebview.api.test_api_key(val);
  btn.disabled = false;

  if (!res.ok) {
    status.style.color = "var(--danger)";
    status.textContent = res.error;
    return;
  }

  status.textContent = "";
  closeSettings();
}
</script>
</body>
</html>
"""


def start_tray_icon(api: TickrAPI):
    menu = pystray.Menu(
        pystray.MenuItem("Open Tickr.", lambda: api.restore_full_mode(), default=True),
        pystray.MenuItem("Show Widget", lambda: api.open_widget_from_tray()),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Quit Tickr.", lambda: api.quit_completely()),
    )
    icon = pystray.Icon("Tickr.", create_tray_icon_image(), "Tickr.", menu)
    api.tray_icon = icon
    icon.run()


if __name__ == "__main__":
    api = TickrAPI()

    win = webview.create_window(
        "Tickr.",
        html=HTML_UI,
        js_api=api,
        width=1140,
        height=760,
        frameless=True,
        background_color="#050505",
    )
    api.window = win

    threading.Thread(target=start_tray_icon, args=(api,), daemon=True).start()

    webview.start()
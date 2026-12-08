"""Background daemon that launches Altium Designer minimized (never stealing focus),
attaches the DelphiScript MCP bridge, and keeps running so X2.EXE is not terminated by
shell job-object cleanup.

Usage:
    python launch_ad_bg.py --ad-exe "C:/Program Files/Altium/AD26/X2.EXE" \\
        --workspace "%USERPROFILE%/EDA Agent/workspace" \\
        --prjscr "mcps/altium/scripts/altium/Altium_API.PrjScr" \\
        --project "path/to/board.PrjPcb"
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import psutil
from eda_agent.ui import ocr, windows


def x2_pids() -> list[int]:
    return sorted(
        p.pid
        for p in psutil.process_iter(["name"])
        if (p.info["name"] or "").upper() == "X2.EXE"
    )


def main_hwnd(pid: int) -> int | None:
    for w in windows.enumerate_windows(pid=pid, visible_only=False):
        if "Altium Designer" in (w.title or ""):
            return w.hwnd
    return None


def min_no_activate(hwnd: int | None) -> None:
    if hwnd:
        ctypes.windll.user32.ShowWindow(hwnd, 7)  # SW_SHOWMINNOACTIVE


def capture_bg(pid: int, out_png: str | Path) -> None:
    h = main_hwnd(pid)
    if not h:
        raise RuntimeError(f"No Altium main hwnd for PID {pid}")
    u = ctypes.windll.user32
    u.SetWindowPos(h, 1, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)  # HWND_BOTTOM, no activate
    u.ShowWindow(h, 4)  # SW_SHOWNOACTIVATE
    time.sleep(0.6)
    sw, sh = u.GetSystemMetrics(0), u.GetSystemMetrics(1)
    u.SetWindowPos(h, 1, 0, 0, sw, sh, 0x0010)
    time.sleep(1.2)
    Path(out_png).parent.mkdir(parents=True, exist_ok=True)
    ocr.capture_png(h, str(out_png))
    u.ShowWindow(h, 7)  # SW_SHOWMINNOACTIVE


def default_ad_exe() -> str:
    for candidate in (
        os.environ.get("ALTIUM_EXE", ""),
        r"C:\Program Files\Altium\AD26\X2.EXE",
        r"C:\Program Files\Altium\AD25\X2.EXE",
        r"C:\Program Files\Altium\AD24\X2.EXE",
    ):
        if candidate and Path(candidate).exists():
            return candidate
    return r"C:\Program Files\Altium\AD26\X2.EXE"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    default_prjscr = Path(__file__).resolve().parent.parent / "scripts" / "altium" / "Altium_API.PrjScr"
    default_ws = Path.home() / "EDA Agent" / "workspace"
    ap = argparse.ArgumentParser(description="Launch Altium Designer minimized and attach MCP bridge.")
    ap.add_argument("--ad-exe", default=default_ad_exe(), help="Path to Altium X2.EXE")
    ap.add_argument("--workspace", default=str(default_ws), help="EDA Agent workspace directory")
    ap.add_argument("--pointer", default="", help="Optional pointer.txt path (defaults to <workspace>/pointer.txt)")
    ap.add_argument("--prjscr", default=str(default_prjscr), help="Path to Altium_API.PrjScr")
    ap.add_argument("--project", default="", help="Optional .PrjPcb or .PcbDoc to open on launch")
    ap.add_argument("--status-title", default=os.environ.get("EDA_AGENT_STATUS_TITLE", "EDA Agent MCP"),
                    help="Expected status form window title")
    ap.add_argument("--shot-dir", default="", help="Optional directory watching shot_req.json -> shot_done.json")
    ap.add_argument("--target-pid", type=int, default=0, help="Attach to a specific running X2.EXE PID")
    ap.add_argument("--no-wait", action="store_true", help="Exit once bridge is attached instead of staying resident")
    return ap.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    ws = Path(args.workspace).resolve()
    ws.mkdir(parents=True, exist_ok=True)
    ptr = Path(args.pointer).resolve() if args.pointer else (ws / "pointer.txt")
    ptr.parent.mkdir(parents=True, exist_ok=True)
    ptr.write_text(str(ws) + "\\", encoding="utf-8")

    for pat in ("request_*.json", "response_*.json"):
        for p in ws.glob(pat):
            try:
                p.unlink()
            except OSError:
                pass
    for name in ("stop", "attach_target.txt", "attach_reject.txt"):
        p = ws / name
        if p.exists():
            p.unlink()

    pids = x2_pids()
    if args.target_pid:
        if args.target_pid not in pids:
            raise SystemExit(f"Target PID {args.target_pid} not found among X2.EXE ({pids})")
        pid = args.target_pid
    elif len(pids) > 1:
        raise SystemExit(f"Multiple X2.EXE running ({pids}); pass --target-pid to select one.")
    elif not pids:
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 7  # SW_SHOWMINNOACTIVE
        cmd = [args.ad_exe] + ([args.project] if args.project else [])
        subprocess.Popen(cmd, startupinfo=si, close_fds=True)
        print("Launched X2.EXE minimized:", " ".join(cmd), flush=True)
        pid = None
        for _ in range(90):
            time.sleep(2)
            now = x2_pids()
            if now:
                pid = now[0]
                h = main_hwnd(pid)
                if h:
                    min_no_activate(h)
                    break
        if not pid:
            raise SystemExit("Timed out waiting for X2.EXE")
        for _ in range(8):
            time.sleep(1.5)
            min_no_activate(main_hwnd(pid))
    else:
        pid = pids[0]
        print("Using existing X2.EXE PID", pid, flush=True)

    forms = [
        w.title
        for w in windows.enumerate_windows(pid=pid, visible_only=False)
        if (w.title or "").startswith("EDA Agent")
    ]
    if args.status_title not in forms:
        # Write PID guard if TApplication handle is discoverable
        for w in windows.enumerate_windows(pid=pid, visible_only=False):
            if w.class_name == "TApplication":
                (ws / "attach_target.txt").write_text(str(w.hwnd), encoding="utf-8")
                break
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 7
        subprocess.Popen(
            [
                args.ad_exe,
                f"-RScriptingSystem:RunScript(ProjectName={args.prjscr}|ProcName=Dispatcher.pas>StartMCPServer)",
            ],
            startupinfo=si,
            close_fds=True,
        ).wait(timeout=60)
        print("Sent -R attach script (background):", args.prjscr, flush=True)
        for _ in range(30):
            time.sleep(1.5)
            min_no_activate(main_hwnd(pid))
            forms = [
                w.title
                for w in windows.enumerate_windows(pid=pid, visible_only=False)
                if (w.title or "").startswith("EDA Agent")
            ]
            if args.status_title in forms:
                break

    min_no_activate(main_hwnd(pid))
    print(f"DAEMON_READY pid={pid} forms={forms}", flush=True)
    if args.no_wait:
        return 0

    shot_dir = Path(args.shot_dir).resolve() if args.shot_dir else None
    shot_req = (shot_dir / "shot_req.json") if shot_dir else None
    shot_done = (shot_dir / "shot_done.json") if shot_dir else None

    proc = psutil.Process(pid)
    while proc.is_running():
        if shot_req and shot_req.exists():
            try:
                req = json.loads(shot_req.read_text(encoding="utf-8"))
                shot_req.unlink()
                capture_bg(pid, req["out_png"])
                shot_done.write_text(json.dumps({"ok": True, "out_png": req["out_png"]}), encoding="utf-8")
            except Exception as exc:  # noqa: BLE001
                shot_done.write_text(json.dumps({"ok": False, "error": repr(exc)}), encoding="utf-8")
        time.sleep(0.5)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Headless Altium Designer recovery after a DelphiScript crash.

1. Captures screenshots + OCR/text of every blocking dialog into `--crash-dir`.
2. Closes each dialog safely: clicks OK/Close when available, or sends WM_CLOSE on
   Access Violation boxes so crash-report "Send" buttons are never pressed.
3. Executes `X2.EXE -REditScript:Stop` to release the halted script runner.
4. Relaunches the MCP script bridge and polls until ping succeeds.

Usage:
    python recover_ad.py [--prjscr path/to/Altium_API.PrjScr] [--crash-dir ./crashes] [--no-relaunch]
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

from eda_agent.bridge.process_manager import AltiumProcessManager
from eda_agent.ui import dialog_report, ocr, windows

SEND_WORDS = ("发送", "send", "report")


def log(*args) -> None:
    print(*args, flush=True)


def clear_dialogs(pid: int, stamp: str, out_dir: Path) -> bool:
    out_dir.mkdir(parents=True, exist_ok=True)
    for rnd in range(6):
        rep = dialog_report.report(pid)
        dlgs = rep.get("dialogs") or []
        if not rep.get("blocked") and not dlgs:
            return True
        for i, d in enumerate(dlgs):
            hwnd = int(d.get("hwnd") or 0)
            caps = [
                (b.get("caption") or "").replace("&", "").strip()
                for b in d.get("buttons") or []
            ]
            shot = out_dir / f"{stamp}_r{rnd}_{i}.png"
            try:
                ocr.capture_png(hwnd, str(shot))
            except Exception:  # noqa: BLE001
                pass
            log(
                "dialog",
                json.dumps(
                    {
                        "title": d.get("title"),
                        "msg": d.get("message") or d.get("ocr_text"),
                        "buttons": caps,
                    },
                    ensure_ascii=False,
                ),
            )
            ok = [c for c in caps if c.lower() in ("ok", "确定", "关闭", "close")]
            if ok:
                w = windows.capture(hwnd)
                btn = w.find_button(ok[0]) if w else None
                if btn is not None:
                    windows.click(btn)
                    log("  pressed", ok[0])
                else:
                    windows.close_window(hwnd)
                    log("  WM_CLOSE (no button handle)")
            else:
                if any(any(s in c.lower() for s in SEND_WORDS) for c in caps):
                    log("  crash-report dialog detected: closing with WM_CLOSE instead of Send")
                windows.close_window(hwnd)
            windows.wait_for_close(hwnd, 3.0)
        time.sleep(1.0)
    rep = dialog_report.report(pid)
    log("still blocked:", rep.get("summary"))
    return not rep.get("blocked")


def main(argv: list[str] | None = None) -> int:
    default_prjscr = Path(__file__).resolve().parent.parent / "scripts" / "altium" / "Altium_API.PrjScr"
    ap = argparse.ArgumentParser(description="Recover Altium Designer after a script crash.")
    ap.add_argument("--prjscr", default=str(default_prjscr), help="Path to Altium_API.PrjScr")
    ap.add_argument("--crash-dir", default=str(Path.home() / "EDA Agent" / "crashes"),
                    help="Directory to archive dialog screenshots")
    ap.add_argument("--no-relaunch", action="store_true", help="Only clear dialogs and stop script")
    args = ap.parse_args(argv)

    out_dir = Path(args.crash_dir).resolve()
    sel = AltiumProcessManager().select_altium_process()
    if sel.process is None:
        sys.exit("Altium is not running")
    pid, exe = sel.process.pid, sel.process.exe_path
    stamp = time.strftime("%Y%m%d_%H%M%S")
    log("Altium pid", pid)
    if not clear_dialogs(pid, stamp, out_dir):
        sys.exit("A dialog is still blocking Altium")
    for w in windows.enumerate_windows(pid=pid):
        if w.class_name == "TScriptForm":
            windows.close_window(w.hwnd)
            log("closed status form:", windows.wait_for_close(w.hwnd, 5))
    log("EditScript:Stop")
    subprocess.Popen([exe, "-REditScript:Stop"], close_fds=True).wait(timeout=30)
    time.sleep(2)
    clear_dialogs(pid, stamp + "b", out_dir)
    if args.no_relaunch:
        return 0

    r = subprocess.run(
        [
            sys.executable,
            "-m",
            "eda_agent.server",
            "relaunch",
            "--force",
            "--prjscr",
            str(Path(args.prjscr).resolve()),
        ],
        capture_output=True,
        text=True,
        timeout=90,
    )
    log("relaunch:", (r.stdout or "").strip().splitlines()[-1:] if r.stdout else r.stderr[-300:])

    from eda_agent.diag.doctor import _ping_altium

    for _ in range(40):
        ping = _ping_altium()
        if ping is not None:
            log("ping ok:", ping.get("script_version"))
            return 0
        time.sleep(1.5)
        clear_dialogs(pid, stamp + "c", out_dir)
    sys.exit("No ping response after relaunch")


if __name__ == "__main__":
    raise SystemExit(main())

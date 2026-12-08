"""Generate an isolated secondary Altium MCP workspace + custom-captioned DelphiScript folder
for running two Altium Designer instances in parallel (e.g. `altium` + `altium-core`).

Usage:
    python setup_dual_instance.py --name core --title "EDA Agent CORE"
"""
from __future__ import annotations

import argparse
import json
import shutil
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Create an isolated secondary Altium MCP workspace and script copy.")
    ap.add_argument("--name", default="core", help="Instance suffix (default: core)")
    ap.add_argument("--title", default="EDA Agent CORE", help="Unique StatusForm window title")
    ap.add_argument("--base-dir", default=str(Path.home() / "EDA Agent"), help="Base directory for workspaces")
    ap.add_argument("--scripts-src", default=str(Path(__file__).resolve().parent.parent / "scripts" / "altium"),
                    help="Source scripts/altium directory")
    args = ap.parse_args(argv)

    base = Path(args.base_dir).resolve()
    ws = base / f"workspace-{args.name}"
    scr = base / f"scripts-{args.name}"
    ws.mkdir(parents=True, exist_ok=True)
    ptr = ws / "pointer.txt"
    ptr.write_text(str(ws) + "\\", encoding="utf-8")

    if scr.exists():
        shutil.rmtree(scr)
    shutil.copytree(Path(args.scripts_src), scr)

    # Point Main.pas to this instance's dedicated pointer.txt
    main_pas = scr / "Main.pas"
    mt = main_pas.read_text(encoding="utf-8", errors="replace")
    mt = mt.replace(
        "PointerFile := 'C:\\ProgramData\\eda-agent\\workspace-path.txt';",
        f"PointerFile := '{ptr}';",
    )
    main_pas.write_text(mt, encoding="utf-8", newline="")

    # Give StatusForm a unique caption so AltiumProcessManager matches only this instance
    for fname, old, new in [
        ("StatusForm.dfm", "Caption = 'EDA Agent MCP'", f"Caption = '{args.title}'"),
        ("StatusForm.pas", "StatusForm.Caption := 'EDA Agent MCP';", f"StatusForm.Caption := '{args.title}';"),
    ]:
        fp = scr / fname
        t = fp.read_text(encoding="utf-8", errors="replace")
        fp.write_text(t.replace(old, new), encoding="utf-8", newline="")

    snippet = {
        f"altium-{args.name}": {
            "command": "<path-to-altium-venv-python>",
            "args": ["-m", "eda_agent.server", "--no-dashboard"],
            "env": {
                "EDA_AGENT_BACKEND": "altium",
                "PYTHONUTF8": "1",
                "EDA_AGENT_WORKSPACE": str(ws),
                "EDA_AGENT_POINTER_FILE": str(ptr),
                "EDA_AGENT_STATUS_TITLE": args.title,
            },
        }
    }
    print(f"Created isolated workspace: {ws}")
    print(f"Created isolated scripts:   {scr}")
    print("\nMCP client config snippet:")
    print(json.dumps(snippet, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

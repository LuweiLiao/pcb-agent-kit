"""Unit tests for 2026-12-23 patrol enhancements:
- Windows live-locked MCP .exe rename-and-retry upgrade & deferred_locked sweep in ``toolchain_sync``
- Pure-numeric / unannotated '?' designator detection (``INVALID_DESIGNATOR_FORMAT``) in ``bom_sync``
- Opt-in ``--strict-45`` geometric style check (``NON_45_SEGMENT`` & ``OBLIQUE_PAD_EXIT``) in ``net_audit``
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import patch

from pcbtwin.checks.bom_sync import audit_bom_sync
from pcbtwin.checks.net_audit import scan_craft_defects
from pcbtwin.checks.toolchain_sync import audit_toolchain, check_and_upgrade_pypi


def test_windows_locked_exe_rename_and_retry_upgrade(tmp_path: Path) -> None:
    scripts = tmp_path / "Scripts"
    scripts.mkdir(parents=True)
    venv_py = scripts / "python.exe"
    venv_py.write_bytes(b"MZ-fake-py")
    locked_exe = scripts / "solidworks-mcp.exe"
    locked_exe.write_bytes(b"MZ-old-0.22.0")

    calls: list[list[str]] = []

    def _fake_run(cmd, capture_output=True, text=True, **kwargs):
        calls.append([str(c) for c in cmd])
        if "-c" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="0.22.0\n", stderr="")
        # First upgrade attempt fails with WinError 32 while solidworks-mcp.exe is still at original path
        if locked_exe.exists():
            err = f"error: failed to remove file `{locked_exe}`: 另一个程序正在使用此文件，进程无法访问。 (os error 32)"
            return subprocess.CompletedProcess(cmd, 2, stdout="", stderr=err)
        # Second attempt after rename writes the new 0.22.2 launcher
        locked_exe.write_bytes(b"MZ-new-0.22.2")
        return subprocess.CompletedProcess(cmd, 0, stdout="Installed solidworks-mcp==0.22.2\n", stderr="")

    orig_unlink = Path.unlink

    def _locked_unlink(self: Path, *args, **kwargs):
        if ".exe.old_" in self.name:
            raise PermissionError(32, "used by another process", str(self))
        return orig_unlink(self, *args, **kwargs)

    specs = [{"name": "solidworks-mcp", "venv_python": str(venv_py), "target_version": "0.22.2"}]
    with (
        patch("pcbtwin.checks.toolchain_sync.os.name", "nt"),
        patch("pcbtwin.checks.toolchain_sync.subprocess.run", side_effect=_fake_run),
        patch.object(Path, "unlink", _locked_unlink),
    ):
        res = check_and_upgrade_pypi(specs, apply=True)

    assert len(res) == 1
    assert res[0]["outdated"] is True
    assert res[0]["upgraded"] is True
    assert locked_exe.read_bytes() == b"MZ-new-0.22.2"
    parked_files = res[0].get("deferred_locked_files") or []
    assert len(parked_files) == 1
    assert Path(parked_files[0]).exists()

    # Subsequent audit_toolchain(apply=True) sweeps unlocked .exe.old_* leftovers cleanly
    manifest = {"pypi_packages": specs, "agent_skill_dirs": []}
    sweep_rep = audit_toolchain(manifest, home_dir=tmp_path, apply=True, upgrade_pypi=False)
    assert sweep_rep["ok"] is True
    assert not Path(parked_files[0]).exists()


def test_bom_audit_catches_pure_numeric_and_unannotated_designators() -> None:
    board = {
        "comps": {
            "C91": {
                "pkg": "C0402",
                "comment": "100nF/16V",
                "part_code": "C1525",
                "pads": [{"pin": "1", "net": "VCC"}, {"pin": "2", "net": "GND"}],
            },
            "234": {
                "pkg": "C0402",
                "comment": "100nF/16V",
                "part_code": "C1525",
                "pads": [{"pin": "1", "net": "SD_D0"}, {"pin": "2", "net": "GND"}],
            },
            "R?": {
                "pkg": "R0402",
                "comment": "10k",
                "part_code": "C25804",
                "pads": [{"pin": "1", "net": "VCC"}, {"pin": "2", "net": "EN"}],
            },
            "_FREE_PADS": {
                "mechanical": True,
                "pads": [],
            },
        }
    }
    rep = audit_bom_sync(board)
    assert rep["ok"] is False
    bad_refs = {v["ref"] for v in rep["violations"] if v["rule"] == "INVALID_DESIGNATOR_FORMAT"}
    assert bad_refs == {"234", "R?"}


def test_net_audit_strict_45_detects_oblique_segment_and_pad_exit() -> None:
    board = {
        "layers": ["TOP", "BOT"],
        "outline": [[0.0, 0.0], [20.0, 0.0], [20.0, 20.0], [0.0, 20.0]],
        "comps": {
            "R1": {
                "pkg": "R0402",
                "x": 5.0,
                "y": 5.0,
                "rot": 0.0,
                "side": "TOP",
                "pads": [
                    {
                        "pin": "1",
                        "net": "SIG1",
                        "ax": 4.5,
                        "ay": 5.0,
                        "w": 0.6,
                        "h": 0.5,
                        "arot": 0.0,
                        "shape": "rect",
                        "layers": ["TOP"],
                    }
                ],
            },
            "R2": {
                "pkg": "R0402",
                "x": 15.0,
                "y": 8.0,
                "rot": 0.0,
                "side": "TOP",
                "pads": [
                    {
                        "pin": "1",
                        "net": "SIG1",
                        "ax": 14.5,
                        "ay": 8.0,
                        "w": 0.6,
                        "h": 0.5,
                        "arot": 0.0,
                        "shape": "rect",
                        "layers": ["TOP"],
                    }
                ],
            },
        },
        "tracks": [
            # Arbitrary ~16.7 degree oblique trace directly connecting (4.5, 5.0) -> (14.5, 8.0)
            ["TOP", "SIG1", 4.5, 5.0, 14.5, 8.0, 0.15],
        ],
        "arcs": [],
        "vias": [],
        "regions": [],
    }
    # Default audit remains unchanged (strict_45=False)
    rep_default = scan_craft_defects(board, None)
    assert "NON_45_SEGMENT" not in rep_default["summary"]
    assert "OBLIQUE_PAD_EXIT" not in rep_default["summary"]

    # Opt-in strict_45=True catches both the non-45 segment and oblique rectangular pad exits
    rep_strict = scan_craft_defects(board, None, strict_45=True)
    assert rep_strict["summary"].get("NON_45_SEGMENT", 0) == 1
    assert rep_strict["summary"].get("OBLIQUE_PAD_EXIT", 0) == 2

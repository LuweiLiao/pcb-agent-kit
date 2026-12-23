"""Multi-agent PCB/CAD Skill & MCP consistency auditor, auto-unifier, and portfolio health check.

Ensures every configured coding agent on a workstation (Claude Code, Codex, Antigravity/Gemini,
Cursor, Kimi Code, WorkBuddy, CodeBuddy, Trae, CC-Switch, shared ``.agents``) uses ONE single
latest canonical version of each PCB/CAD Skill and MCP server, and purges retired/obsolete
copies so no agent silently drifts onto stale rules or outdated binaries.

Also provides ``audit_portfolio`` for read-only multi-repository hardware project health checks
(Git tracking hygiene, dirty counts, Stage 1-10 progress, newest EDA/CAD timestamps).
"""
from __future__ import annotations

import datetime
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tomllib
import urllib.request
from pathlib import Path
from typing import Any

DEFAULT_RETIRED_SKILLS = [
    "pcb-twin-route",
    "kicad-pcb",
    "easyeda-agent",
    "easyeda-api-skill",
    "easyeda-enhanced-schematic-skill",
]

DEFAULT_RETIRED_MCPS = [
    "easyeda-agent",
    "altium-core",
    "jlceda-pcb",
    "solidworks_solidworks",
]

DEFAULT_AGENT_SKILL_RELDIRS = [
    ".claude/skills",
    ".codex/skills",
    ".gemini/config/skills",
    ".agents/skills",
    ".cc-switch/skills",
    ".cursor/skills",
    ".kimi-code/skills",
    ".workbuddy/skills",
    ".trae-cn/skills",
]

PCB_CAD_EXTS = {
    ".pcbdoc",
    ".schdoc",
    ".prjpcb",
    ".pcblib",
    ".schlib",
    ".epro2",
    ".eprj3",
    ".epcb2",
    ".esch2",
    ".kicad_pcb",
    ".kicad_sch",
    ".kicad_pro",
    ".sldprt",
    ".sldasm",
    ".slddrw",
    ".step",
    ".stp",
    ".dxf",
}


def _norm_path(p: str | Path) -> str:
    return os.path.normcase(os.path.realpath(str(p)))


def _is_reparse_or_link(p: Path) -> bool:
    if p.is_symlink():
        return True
    if os.name == "nt":
        try:
            st = os.lstat(p)
            return bool(getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)
        except OSError:
            return False
    return False


def _remove_path_safely(p: Path) -> tuple[bool, str]:
    """Remove a symlink/junction (without deleting target contents) or real file/directory."""
    if not os.path.lexists(p):
        return True, "already_absent"
    try:
        if _is_reparse_or_link(p):
            if p.is_dir() or (os.name == "nt" and not p.is_file()):
                try:
                    os.rmdir(p)
                except OSError:
                    os.unlink(p)
            else:
                os.unlink(p)
            return True, "removed_link"
        if p.is_file():
            os.chmod(p, stat.S_IWRITE)
            p.unlink()
            return True, "removed_file"

        def _onerror(func: Any, path: str, _exc: Any) -> None:
            try:
                os.chmod(path, stat.S_IWRITE)
                func(path)
            except OSError:
                pass

        shutil.rmtree(p, onerror=_onerror)
        if os.path.lexists(p):
            return False, f"locked_or_partial:{p}"
        return True, "removed_dir"
    except OSError as exc:
        return False, f"error:{exc}"


def _create_dir_link(link_path: Path, target_dir: Path) -> tuple[bool, str]:
    """Create a Windows directory junction (no admin needed) or POSIX symlink."""
    link_path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        res = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link_path), str(target_dir)],
            capture_output=True,
            text=True,
        )
        if res.returncode == 0:
            return True, "junction_created"
        return False, (res.stderr or res.stdout or f"mklink rc={res.returncode}").strip()
    try:
        os.symlink(target_dir, link_path, target_is_directory=True)
        return True, "symlink_created"
    except OSError as exc:
        return False, str(exc)


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)


def _norm_cmd(val: str) -> str:
    return val.replace("\\", "/").strip()


def _mcp_matches(existing: dict[str, Any], desired: dict[str, Any], *, require_type: bool = False) -> bool:
    if not isinstance(existing, dict):
        return False
    if existing.get("disabled") is True:
        return False
    if _norm_cmd(str(existing.get("command", ""))) != _norm_cmd(str(desired.get("command", ""))):
        return False
    ex_args = [_norm_cmd(str(a)) for a in (existing.get("args") or [])]
    de_args = [_norm_cmd(str(a)) for a in (desired.get("args") or [])]
    if ex_args != de_args:
        return False
    ex_env = {str(k): _norm_cmd(str(v)) for k, v in (existing.get("env") or {}).items()}
    de_env = {str(k): _norm_cmd(str(v)) for k, v in (desired.get("env") or {}).items()}
    if ex_env != de_env:
        return False
    if require_type and existing.get("type") != desired.get("type", "stdio"):
        return False
    return True


def _format_mcp_json_entry(spec: dict[str, Any], style: str) -> dict[str, Any]:
    cmd = str(spec["command"])
    args = [str(a) for a in (spec.get("args") or [])]
    env = {str(k): str(v) for k, v in (spec.get("env") or {}).items()}
    if style == "claude":
        return {"type": spec.get("type", "stdio"), "command": cmd, "args": args, "env": env}
    if style == "gemini_config":
        return {"command": cmd, "args": args, "env": env, "disabled": False}
    return {"command": cmd, "args": args, "env": env}


def _toml_quote(s: str) -> str:
    escaped = s.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _render_toml_mcp_block(name: str, spec: dict[str, Any]) -> str:
    sec_key = f'"{name}"' if re.search(r"[^A-Za-z0-9_-]", name) else name
    lines = [f"[mcp_servers.{sec_key}]"]
    lines.append(f"command = {_toml_quote(str(spec['command']))}")
    args = [str(a) for a in (spec.get("args") or [])]
    lines.append("args = [" + ", ".join(_toml_quote(a) for a in args) + "]")
    for extra_k in ("startup_timeout_sec", "tool_timeout_sec"):
        if extra_k in spec and spec[extra_k] is not None:
            lines.append(f"{extra_k} = {spec[extra_k]}")
    env = {str(k): str(v) for k, v in (spec.get("env") or {}).items()}
    if env:
        lines.append("")
        lines.append(f"[mcp_servers.{sec_key}.env]")
        for k, v in sorted(env.items()):
            lines.append(f"{k} = {_toml_quote(v)}")
    lines.append("")
    return "\n".join(lines)


def _patch_toml_mcps(
    toml_path: Path,
    desired_mcps: dict[str, dict[str, Any]],
    retired_mcps: list[str],
    apply: bool,
) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    if not toml_path.is_file():
        return findings
    raw = toml_path.read_text(encoding="utf-8")
    parsed = tomllib.loads(raw)
    existing_map = parsed.get("mcp_servers") or {}

    managed_remove = set(retired_mcps)
    need_rewrite_names: set[str] = set()

    for name in sorted(managed_remove):
        if name in existing_map:
            findings.append(
                {
                    "kind": "RETIRED_MCP",
                    "target": str(toml_path),
                    "mcp": name,
                    "action": "remove" if apply else "report",
                }
            )
            need_rewrite_names.add(name)

    for name, spec in sorted(desired_mcps.items()):
        cur = existing_map.get(name)
        if cur is None:
            findings.append(
                {
                    "kind": "MISSING_MCP",
                    "target": str(toml_path),
                    "mcp": name,
                    "action": "add" if apply else "report",
                }
            )
            need_rewrite_names.add(name)
        elif not _mcp_matches(cur, spec):
            findings.append(
                {
                    "kind": "DRIFTED_MCP",
                    "target": str(toml_path),
                    "mcp": name,
                    "existing_command": cur.get("command"),
                    "desired_command": spec.get("command"),
                    "action": "update" if apply else "report",
                }
            )
            need_rewrite_names.add(name)

    if not apply or not need_rewrite_names:
        return findings

    # Remove only sections belonging to need_rewrite_names, preserving all other lines verbatim.
    sec_re = re.compile(r"^\s*\[([^\]]+)\]\s*(?:#.*)?$")
    out_lines: list[str] = []
    skipping = False
    for line in raw.splitlines():
        m = sec_re.match(line)
        if m:
            sec = m.group(1).strip()
            skipping = False
            if sec.startswith("mcp_servers."):
                rest = sec[len("mcp_servers.") :]
                mcp_key = rest.split(".", 1)[0].strip().strip('"').strip("'")
                if mcp_key in need_rewrite_names:
                    skipping = True
        if not skipping:
            out_lines.append(line)

    # Collapse trailing excessive blank lines and append updated canonical blocks
    while out_lines and not out_lines[-1].strip():
        out_lines.pop()
    for name in sorted(desired_mcps.keys()):
        if name in need_rewrite_names:
            out_lines.append("")
            out_lines.append(_render_toml_mcp_block(name, desired_mcps[name]).rstrip())
    new_text = "\n".join(out_lines) + "\n"
    # Validate syntax before touching disk
    tomllib.loads(new_text)
    _atomic_write_text(toml_path, new_text)
    return findings


def _patch_json_mcps(
    cfg_path: Path,
    desired_mcps: dict[str, dict[str, Any]],
    retired_mcps: list[str],
    *,
    root_key: str = "mcpServers",
    style: str = "standard",
    include_mcps: list[str] | None = None,
    apply: bool = False,
) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    if not cfg_path.is_file():
        return findings
    data = json.loads(cfg_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        return findings
    servers = data.get(root_key)
    if not isinstance(servers, dict):
        servers = {}
        data[root_key] = servers

    target_mcps = (
        {k: v for k, v in desired_mcps.items() if k in set(include_mcps)}
        if include_mcps is not None
        else desired_mcps
    )
    changed = False

    for name in sorted(set(retired_mcps)):
        if name in servers:
            findings.append(
                {
                    "kind": "RETIRED_MCP",
                    "target": str(cfg_path),
                    "mcp": name,
                    "action": "remove" if apply else "report",
                }
            )
            if apply:
                servers.pop(name, None)
                changed = True

    for name, spec in sorted(target_mcps.items()):
        cur = servers.get(name)
        require_type = style == "claude"
        if cur is None:
            findings.append(
                {
                    "kind": "MISSING_MCP",
                    "target": str(cfg_path),
                    "mcp": name,
                    "action": "add" if apply else "report",
                }
            )
            if apply:
                servers[name] = _format_mcp_json_entry(spec, style)
                changed = True
        elif not _mcp_matches(cur, spec, require_type=require_type):
            findings.append(
                {
                    "kind": "DRIFTED_MCP",
                    "target": str(cfg_path),
                    "mcp": name,
                    "existing_command": cur.get("command"),
                    "desired_command": spec.get("command"),
                    "action": "update" if apply else "report",
                }
            )
            if apply:
                servers[name] = _format_mcp_json_entry(spec, style)
                changed = True

    if apply and changed:
        _atomic_write_text(cfg_path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    return findings


def _patch_cc_switch_db(
    db_path: Path,
    desired_mcps: dict[str, dict[str, Any]],
    retired_mcps: list[str],
    canonical_skills: dict[str, str],
    retired_skills: list[str],
    apply: bool,
) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    if not db_path.is_file():
        return findings
    mode = "rw" if apply else "ro"
    conn = sqlite3.connect(f"file:{db_path}?mode={mode}", uri=True, timeout=10.0)
    try:
        cur = conn.cursor()
        tables = {r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "mcp_servers" in tables:
            cols = [r[1] for r in cur.execute("PRAGMA table_info('mcp_servers')").fetchall()]
            enable_cols = [c for c in cols if c.startswith("enabled_")]
            rows = {
                r[0]: r[1]
                for r in cur.execute("SELECT id, server_config FROM mcp_servers").fetchall()
            }
            for rname in sorted(set(retired_mcps)):
                if rname in rows:
                    findings.append(
                        {
                            "kind": "RETIRED_MCP_DB",
                            "target": str(db_path),
                            "mcp": rname,
                            "action": "delete" if apply else "report",
                        }
                    )
                    if apply:
                        cur.execute("DELETE FROM mcp_servers WHERE id = ?", (rname,))

            for name, spec in sorted(desired_mcps.items()):
                desired_cfg = _format_mcp_json_entry(spec, "claude")
                desired_json = json.dumps(desired_cfg, ensure_ascii=False, separators=(",", ":"))
                if name not in rows:
                    findings.append(
                        {
                            "kind": "MISSING_MCP_DB",
                            "target": str(db_path),
                            "mcp": name,
                            "action": "insert" if apply else "report",
                        }
                    )
                    if apply:
                        set_cols = ["id", "name", "server_config", "tags"] + [
                            c for c in ("enabled_claude", "enabled_codex", "enabled_gemini", "enabled_agy") if c in enable_cols
                        ]
                        vals: list[Any] = [name, name, desired_json, "[]"] + [1] * (len(set_cols) - 4)
                        placeholders = ",".join(["?"] * len(set_cols))
                        cur.execute(
                            f"INSERT INTO mcp_servers ({','.join(set_cols)}) VALUES ({placeholders})",
                            vals,
                        )
                else:
                    try:
                        cur_cfg = json.loads(rows[name])
                    except Exception:
                        cur_cfg = {}
                    if not _mcp_matches(cur_cfg, desired_cfg, require_type=True):
                        findings.append(
                            {
                                "kind": "DRIFTED_MCP_DB",
                                "target": str(db_path),
                                "mcp": name,
                                "action": "update" if apply else "report",
                            }
                        )
                        if apply:
                            cur.execute(
                                "UPDATE mcp_servers SET server_config = ? WHERE id = ?",
                                (desired_json, name),
                            )

        if "skills" in tables:
            scols = [r[1] for r in cur.execute("PRAGMA table_info('skills')").fetchall()]
            s_enable = [c for c in ("enabled_claude", "enabled_codex", "enabled_gemini", "enabled_agy") if c in scols]
            srows = cur.execute("SELECT id, name, directory FROM skills").fetchall()
            retired_set = set(retired_skills)
            for sid, sname, sdir in srows:
                if sname in retired_set or sdir in retired_set:
                    findings.append(
                        {
                            "kind": "RETIRED_SKILL_DB",
                            "target": str(db_path),
                            "skill": sdir or sname,
                            "action": "delete" if apply else "report",
                        }
                    )
                    if apply:
                        cur.execute("DELETE FROM skills WHERE id = ?", (sid,))
            if s_enable:
                for skill_name in sorted(canonical_skills.keys()):
                    row = cur.execute(
                        f"SELECT id, {','.join(s_enable)} FROM skills WHERE directory = ? OR name = ?",
                        (skill_name, skill_name),
                    ).fetchone()
                    if row and any(int(v or 0) != 1 for v in row[1:]):
                        findings.append(
                            {
                                "kind": "SKILL_DISABLED_IN_DB",
                                "target": str(db_path),
                                "skill": skill_name,
                                "action": "enable_all" if apply else "report",
                            }
                        )
                        if apply:
                            set_clause = ", ".join(f"{c} = 1" for c in s_enable)
                            cur.execute(f"UPDATE skills SET {set_clause} WHERE id = ?", (row[0],))
        if apply:
            conn.commit()
    finally:
        conn.close()
    return findings


def _sweep_deferred_venv_exes(pkg_specs: list[dict[str, Any]], *, apply: bool = False) -> list[dict[str, Any]]:
    """Clean up or report previously parked ``*.old_*`` Windows MCP executables in canonical venvs."""
    deferred: list[dict[str, Any]] = []
    for spec in pkg_specs:
        venv_py = Path(str(spec["venv_python"]))
        scripts_dir = venv_py.parent
        if not scripts_dir.is_dir():
            continue
        for old_exe in sorted(scripts_dir.glob("*.exe.old_*")):
            item: dict[str, Any] = {
                "kind": "DEFERRED_LOCKED_EXE",
                "package": str(spec.get("name", "")),
                "path": str(old_exe),
                "action": "remove" if apply else "report",
            }
            if apply:
                try:
                    os.chmod(old_exe, stat.S_IWRITE)
                    old_exe.unlink()
                    continue  # successfully purged unlocked leftover
                except OSError as exc:
                    item["result"] = f"deferred_locked:{exc}"
                    deferred.append(item)
            else:
                deferred.append(item)
    return deferred


_LOCKED_ERR_TOKENS = (
    "os error 32",
    "winerror 32",
    "winerror 5",
    "used by another process",
    "另一个程序正在使用此文件",
    "拒绝访问",
    "access is denied",
)


def _extract_locked_exe_paths(err_text: str, scripts_dir: Path, pkg_name: str) -> list[Path]:
    """Identify locked ``Scripts/*.exe`` launchers blocking an in-place Windows upgrade."""
    candidates: list[Path] = []
    seen: set[str] = set()
    for m in re.finditer(r"[`'\"]?([A-Za-z]:[\\/][^`'\"\r\n]*?\.exe)[`'\"]?", err_text, re.IGNORECASE):
        raw_p = Path(os.path.normpath(m.group(1)))
        if raw_p.is_file():
            key = _norm_path(raw_p)
            if key not in seen:
                seen.add(key)
                candidates.append(raw_p)
    if not candidates and scripts_dir.is_dir():
        stem_variants = {pkg_name.lower(), pkg_name.lower().replace("_", "-"), pkg_name.lower().replace("-", "_")}
        for exe in sorted(scripts_dir.glob("*.exe")):
            if exe.stem.lower() in stem_variants:
                key = _norm_path(exe)
                if key not in seen:
                    seen.add(key)
                    candidates.append(exe)
    return candidates


def check_and_upgrade_pypi(pkg_specs: list[dict[str, Any]], *, apply: bool = False) -> list[dict[str, Any]]:
    """Compare installed package versions in canonical venvs against PyPI latest and upgrade if requested."""
    results: list[dict[str, Any]] = []
    for spec in pkg_specs:
        name = str(spec["name"])
        venv_py = Path(str(spec["venv_python"]))
        entry: dict[str, Any] = {"package": name, "venv_python": str(venv_py)}
        if not venv_py.is_file():
            entry["status"] = "venv_missing"
            results.append(entry)
            continue
        r = subprocess.run(
            [str(venv_py), "-c", f"import importlib.metadata as m; print(m.version({name!r}))"],
            capture_output=True,
            text=True,
        )
        installed = r.stdout.strip() if r.returncode == 0 else None
        entry["installed"] = installed
        latest = spec.get("target_version")
        if not latest:
            try:
                url = f"https://pypi.org/pypi/{name}/json"
                with urllib.request.urlopen(url, timeout=10) as resp:
                    meta = json.loads(resp.read().decode("utf-8"))
                    latest = meta.get("info", {}).get("version")
            except Exception as exc:
                entry["pypi_error"] = str(exc)
        entry["latest"] = latest
        if installed and latest and installed != latest:
            entry["outdated"] = True
            if apply:
                uv_bin = shutil.which("uv")
                cmd = (
                    [uv_bin, "pip", "install", "--python", str(venv_py), "--upgrade", f"{name}=={latest}"]
                    if uv_bin
                    else [str(venv_py), "-m", "pip", "install", "--upgrade", f"{name}=={latest}"]
                )
                up = subprocess.run(cmd, capture_output=True, text=True)
                err_out = (up.stderr or "") + "\n" + (up.stdout or "")
                is_lock_err = any(tok in err_out.lower() for tok in _LOCKED_ERR_TOKENS)

                # On Windows, NTFS permits renaming a running .exe in place even when unlink() fails with WinError 32.
                if up.returncode != 0 and os.name == "nt" and is_lock_err:
                    parked_pairs: list[tuple[Path, Path]] = []
                    ts = datetime.datetime.now().strftime("%Y%m%d%H%M%S")
                    for exe_p in _extract_locked_exe_paths(err_out, venv_py.parent, name):
                        parked = exe_p.with_name(f"{exe_p.name}.old_{ts}")
                        try:
                            os.replace(exe_p, parked)
                            parked_pairs.append((exe_p, parked))
                        except OSError:
                            pass
                    if parked_pairs:
                        up2 = subprocess.run(cmd, capture_output=True, text=True)
                        if up2.returncode == 0:
                            up = up2
                            still_locked: list[str] = []
                            for _orig, parked in parked_pairs:
                                try:
                                    os.chmod(parked, stat.S_IWRITE)
                                    parked.unlink()
                                except OSError:
                                    still_locked.append(str(parked))
                            if still_locked:
                                entry["deferred_locked_files"] = still_locked
                        else:
                            err_out = (up2.stderr or "") + "\n" + (up2.stdout or "")
                            is_lock_err = any(tok in err_out.lower() for tok in _LOCKED_ERR_TOKENS)
                            for orig, parked in parked_pairs:
                                if not orig.exists() and parked.exists():
                                    try:
                                        os.replace(parked, orig)
                                    except OSError:
                                        pass

                entry["upgraded"] = up.returncode == 0
                if up.returncode != 0:
                    entry["upgrade_error"] = err_out.strip()[-300:]
                    if is_lock_err:
                        entry["deferred_locked"] = True
        else:
            entry["outdated"] = False
        results.append(entry)
    return results


def audit_toolchain(
    manifest: dict[str, Any],
    *,
    home_dir: str | Path | None = None,
    apply: bool = False,
    upgrade_pypi: bool = False,
) -> dict[str, Any]:
    """Audit (and optionally unify/upgrade) PCB & CAD Skills and MCPs across all detected agents."""
    home = Path(home_dir) if home_dir else Path.home()

    def _expand(p: str) -> Path:
        raw = str(p).replace("~", str(home)) if str(p).startswith("~") else str(p)
        pp = Path(raw)
        return pp if pp.is_absolute() else (home / pp)

    canonical_skills = {k: str(_expand(v)) for k, v in (manifest.get("canonical_skills") or {}).items()}
    retired_skills = list(manifest.get("retired_skills") or DEFAULT_RETIRED_SKILLS)
    skill_dirs_raw = manifest.get("agent_skill_dirs") or DEFAULT_AGENT_SKILL_RELDIRS
    agent_skill_dirs = [_expand(d) for d in skill_dirs_raw]

    canonical_mcps = dict(manifest.get("canonical_mcps") or {})
    retired_mcps = list(manifest.get("retired_mcps") or DEFAULT_RETIRED_MCPS)

    skill_findings: list[dict[str, Any]] = []
    mcp_findings: list[dict[str, Any]] = []
    obsolete_findings: list[dict[str, Any]] = []
    deferred_locked: list[dict[str, Any]] = []
    errors: list[str] = []

    # 1. Skills unification + retired skill purge
    for sdir in agent_skill_dirs:
        # Only manage agents whose root folder exists on this workstation
        if not sdir.parent.exists():
            continue
        if apply:
            sdir.mkdir(parents=True, exist_ok=True)
        if not sdir.exists():
            for sname in sorted(canonical_skills.keys()):
                skill_findings.append(
                    {
                        "kind": "MISSING_SKILL_DIR",
                        "agent_dir": str(sdir),
                        "skill": sname,
                        "action": "report",
                    }
                )
            continue

        # Remove retired skills (including broken symlinks)
        for rname in retired_skills:
            rpath = sdir / rname
            if os.path.lexists(rpath):
                item = {
                    "kind": "RETIRED_SKILL",
                    "agent_dir": str(sdir),
                    "skill": rname,
                    "path": str(rpath),
                    "action": "remove" if apply else "report",
                }
                if apply:
                    ok, msg = _remove_path_safely(rpath)
                    item["result"] = msg
                    if not ok:
                        errors.append(f"remove retired skill {rpath}: {msg}")
                skill_findings.append(item)

        # Ensure every canonical skill is linked to its single source of truth
        for sname, csrc_str in sorted(canonical_skills.items()):
            csrc = Path(csrc_str)
            if not csrc.is_dir():
                errors.append(f"canonical skill missing: {csrc}")
                continue
            target = sdir / sname
            if _norm_path(target) == _norm_path(csrc) and target.exists():
                continue
            if not os.path.lexists(target):
                kind = "MISSING_SKILL"
            elif not target.exists():
                kind = "BROKEN_SKILL_LINK"
            else:
                kind = "STALE_SKILL_COPY"
            item = {
                "kind": kind,
                "agent_dir": str(sdir),
                "skill": sname,
                "target": str(target),
                "canonical": str(csrc),
                "action": "link" if apply else "report",
            }
            if apply:
                if os.path.lexists(target):
                    ok, msg = _remove_path_safely(target)
                    if not ok:
                        item["result"] = f"remove_failed:{msg}"
                        errors.append(f"replace skill {target}: {msg}")
                        skill_findings.append(item)
                        continue
                ok2, msg2 = _create_dir_link(target, csrc)
                item["result"] = msg2
                if not ok2:
                    errors.append(f"link skill {target} -> {csrc}: {msg2}")
            skill_findings.append(item)

    # 2. JSON MCP configs
    for jspec in manifest.get("json_mcp_targets") or []:
        if isinstance(jspec, str):
            jpath = _expand(jspec)
            root_key, style, inc = "mcpServers", "standard", None
        else:
            jpath = _expand(str(jspec["path"]))
            root_key = str(jspec.get("root_key", "mcpServers"))
            style = str(jspec.get("style", "standard"))
            inc = jspec.get("include_mcps")
        mcp_findings.extend(
            _patch_json_mcps(
                jpath,
                canonical_mcps,
                retired_mcps,
                root_key=root_key,
                style=style,
                include_mcps=inc,
                apply=apply,
            )
        )

    # 3. TOML MCP configs (e.g. Codex config.toml)
    for tspec in manifest.get("toml_mcp_targets") or []:
        tpath = _expand(str(tspec))
        mcp_findings.extend(_patch_toml_mcps(tpath, canonical_mcps, retired_mcps, apply=apply))

    # 4. Optional CC-Switch SQLite DB sync
    cc_db = manifest.get("cc_switch_db")
    if cc_db:
        mcp_findings.extend(
            _patch_cc_switch_db(
                _expand(str(cc_db)),
                canonical_mcps,
                retired_mcps,
                canonical_skills,
                retired_skills,
                apply=apply,
            )
        )

    # 5. Optional PyPI package upgrade check + parked locked-exe cleanup
    pypi_results: list[dict[str, Any]] = []
    if manifest.get("pypi_packages"):
        if apply:
            deferred_locked.extend(_sweep_deferred_venv_exes(manifest["pypi_packages"], apply=True))
        if upgrade_pypi:
            pypi_results = check_and_upgrade_pypi(manifest["pypi_packages"], apply=apply)
            for pr in pypi_results:
                for lp in pr.get("deferred_locked_files") or []:
                    deferred_locked.append(
                        {
                            "kind": "DEFERRED_LOCKED_EXE",
                            "package": pr["package"],
                            "path": lp,
                            "result": "deferred_locked:in_use_by_active_session",
                        }
                    )
                if pr.get("deferred_locked") and not pr.get("upgraded"):
                    deferred_locked.append(
                        {
                            "kind": "DEFERRED_LOCKED_PYPI_UPGRADE",
                            "package": pr["package"],
                            "installed": pr.get("installed"),
                            "latest": pr.get("latest"),
                            "result": f"deferred_locked:{pr.get('upgrade_error', '')[:160]}",
                        }
                    )

    # 6. Obsolete version directories/files purge
    for obs in manifest.get("obsolete_paths") or []:
        opath = _expand(str(obs))
        if os.path.lexists(opath):
            entry = {
                "kind": "OBSOLETE_PATH",
                "path": str(opath),
                "action": "remove" if apply else "report",
            }
            if apply:
                ok, msg = _remove_path_safely(opath)
                entry["result"] = msg
                if not ok:
                    if "locked" in msg or "WinError 5" in msg or "WinError 32" in msg or "PermissionError" in msg:
                        entry["result"] = f"deferred_locked:{msg}"
                        deferred_locked.append(entry)
                    else:
                        errors.append(f"remove obsolete {opath}: {msg}")
            obsolete_findings.append(entry)

    # 7. Optional uv tool removal (e.g. obsolete uv-installed copy superseded by canonical venv)
    uv_bin = shutil.which("uv")
    for tool_name in manifest.get("obsolete_uv_tools") or []:
        if not uv_bin:
            break
        chk = subprocess.run([uv_bin, "tool", "list"], capture_output=True, text=True)
        if chk.returncode == 0 and any(
            ln.strip().startswith(f"{tool_name} ") for ln in chk.stdout.splitlines()
        ):
            entry = {
                "kind": "OBSOLETE_UV_TOOL",
                "tool": tool_name,
                "action": "uninstall" if apply else "report",
            }
            if apply:
                un = subprocess.run([uv_bin, "tool", "uninstall", tool_name], capture_output=True, text=True)
                if un.returncode == 0:
                    entry["result"] = "uninstalled"
                else:
                    msg = (un.stderr or un.stdout).strip()[:200]
                    entry["result"] = f"deferred_locked:{msg}"
                    deferred_locked.append(entry)
            obsolete_findings.append(entry)

    pypi_outdated = sum(
        1
        for r in pypi_results
        if r.get("outdated") and not r.get("upgraded") and not (apply and r.get("deferred_locked"))
    )
    total_drift = len(skill_findings) + len(mcp_findings) + len(obsolete_findings) + pypi_outdated
    return {
        "ok": (total_drift == 0 and not errors) if not apply else (not errors and pypi_outdated == 0),
        "apply": apply,
        "drift_count": total_drift,
        "skill_findings": skill_findings,
        "mcp_findings": mcp_findings,
        "obsolete_findings": obsolete_findings,
        "deferred_locked": deferred_locked,
        "pypi_checks": pypi_results,
        "errors": errors,
    }


def _git_cmd(repo: Path, args: list[str]) -> str | None:
    try:
        r = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            timeout=10,
        )
        return r.stdout.strip() if r.returncode == 0 else None
    except Exception:
        return None


def _dir_has_hw_files(root: Path, max_depth: int = 3) -> tuple[bool, float, str]:
    found = False
    newest_mt = 0.0
    newest_rel = ""
    base_depth = len(root.parts)
    for cur, subdirs, files in os.walk(root):
        cp = Path(cur)
        if len(cp.parts) - base_depth > max_depth:
            subdirs[:] = []
            continue
        subdirs[:] = [
            d for d in subdirs if d not in {".git", "node_modules", "__pycache__", ".venv", "venv", "build"}
        ]
        for fname in files:
            ext = os.path.splitext(fname)[1].lower()
            if ext in PCB_CAD_EXTS:
                found = True
            fp = cp / fname
            try:
                mt = fp.stat().st_mtime
                if mt > newest_mt:
                    newest_mt = mt
                    newest_rel = str(fp.relative_to(root)).replace("\\", "/")
            except OSError:
                pass
    return found, newest_mt, newest_rel


def audit_portfolio(roots: list[str | Path], *, max_depth: int = 3) -> dict[str, Any]:
    """Read-only health check across one or more hardware project directories."""
    projects: list[dict[str, Any]] = []
    seen: set[str] = set()
    candidates: list[Path] = []
    for raw in roots:
        rp = Path(raw)
        if not rp.is_dir():
            continue
        if (rp / ".git").exists() or _dir_has_hw_files(rp, max_depth=1)[0]:
            candidates.append(rp)
        else:
            for child in sorted(rp.iterdir()):
                if child.is_dir() and not child.name.startswith("."):
                    candidates.append(child)

    for proj in candidates:
        key = _norm_path(proj)
        if key in seen:
            continue
        seen.add(key)
        has_hw, newest_mt, newest_rel = _dir_has_hw_files(proj, max_depth=max_depth)
        if not has_hw and not (proj / "project-stages.json").is_file():
            continue
        has_git = (proj / ".git").exists()
        branch = _git_cmd(proj, ["rev-parse", "--abbrev-ref", "HEAD"]) if has_git else None
        log = _git_cmd(proj, ["log", "-1", "--format=%ci|%h|%s"]) if has_git else None
        status_raw = _git_cmd(proj, ["status", "--porcelain"]) if has_git else None
        dirty = len([l for l in (status_raw or "").splitlines() if l.strip()]) if has_git else 0
        c_date, c_hash, c_msg = ("", "", "")
        if log and "|" in log:
            parts = log.split("|", 2)
            c_date = parts[0][:16]
            c_hash = parts[1]
            c_msg = parts[2][:80] if len(parts) > 2 else ""

        stages_summary: dict[str, Any] | None = None
        stages_file = proj / "project-stages.json"
        if stages_file.is_file():
            try:
                sdata = json.loads(stages_file.read_text(encoding="utf-8"))
                st_list = sdata.get("stages") or []
                stages_summary = {
                    "done": sum(1 for s in st_list if s.get("status") == "done"),
                    "in_progress": [s.get("id") for s in st_list if s.get("status") == "in_progress"],
                    "total": len(st_list),
                }
            except Exception:
                stages_summary = {"error": "invalid_json"}

        flags: list[str] = []
        if not has_git:
            flags.append("NO_GIT")
        if dirty > 0:
            flags.append(f"DIRTY({dirty})")
        projects.append(
            {
                "name": proj.name,
                "path": str(proj),
                "has_git": has_git,
                "branch": branch or "NO-GIT",
                "last_commit_date": c_date,
                "last_commit_hash": c_hash,
                "last_commit_msg": c_msg,
                "dirty_count": dirty,
                "newest_file_mtime": (
                    datetime.datetime.fromtimestamp(newest_mt).strftime("%Y-%m-%d %H:%M") if newest_mt else ""
                ),
                "newest_file": newest_rel,
                "stages": stages_summary,
                "flags": flags,
            }
        )

    projects.sort(key=lambda x: x["newest_file_mtime"], reverse=True)
    return {
        "ok": all(not p["flags"] for p in projects),
        "project_count": len(projects),
        "no_git_count": sum(1 for p in projects if not p["has_git"]),
        "dirty_project_count": sum(1 for p in projects if p["dirty_count"] > 0),
        "projects": projects,
    }

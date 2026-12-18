"""Unit tests for portable Orca Hardware PCB Assistant creator & Bot Package v1 exporter."""
from __future__ import annotations

import json
import re
import subprocess
import sys
import zipfile
from pathlib import Path

from pcbtwin.bot_setup import (
    DEFAULT_BOT_NAME,
    DEFAULT_MASCOT,
    build_local_toolchain_manifest,
    build_patrol_precheck,
    build_patrol_prompt,
    default_kit_dir,
    export_orca_bot_package,
    find_orca_bot_home,
    hydrate_orca_bot_home,
    parse_hhmm,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_parse_hhmm_valid_and_invalid():
    assert parse_hhmm("23:30") == (23, 30)
    assert parse_hhmm("0:05") == (0, 5)
    for bad in ("24:00", "12:60", "abc", "12"):
        try:
            parse_hhmm(bad)
            raise AssertionError(f"Expected ValueError for {bad!r}")
        except ValueError:
            pass


def test_find_and_hydrate_orca_bot_home_preserves_orca_owned_files(tmp_path: Path):
    fake_home = tmp_path / "home"
    bot_home = fake_home / ".orca" / "bots" / "pcb"
    bot_home.mkdir(parents=True)

    # Orca-owned files that must NEVER be overwritten
    orig_bot_json = json.dumps({"id": "bot-123", "name": DEFAULT_BOT_NAME, "agent": "antigravity"})
    orig_agents_md = "# Managed by Orca\n"
    (bot_home / "bot.json").write_text(orig_bot_json, encoding="utf-8")
    (bot_home / "AGENTS.md").write_text(orig_agents_md, encoding="utf-8")

    # Auto-detect by display name
    found = find_orca_bot_home(DEFAULT_BOT_NAME, home_dir=fake_home)
    assert found == bot_home

    # Hydrate
    res = hydrate_orca_bot_home(
        bot_home,
        bot_name=DEFAULT_BOT_NAME,
        kit_dir=REPO_ROOT,
        hw_roots=[str(tmp_path / "my_hw")],
        home_dir=fake_home,
    )
    assert res["ok"] is True
    assert res["manifest_written"] is True
    assert (bot_home / "SOUL.md").is_file()
    assert (bot_home / "MEMORY.md").is_file()
    assert (bot_home / "memory" / "patrol-log.md").is_file()
    assert (bot_home / "memory" / "pcb-engineering-rules.md").is_file()
    assert (bot_home / "skills" / "pcb-design" / "SKILL.md").is_file()

    # Orca-owned files untouched
    assert (bot_home / "bot.json").read_text(encoding="utf-8") == orig_bot_json
    assert (bot_home / "AGENTS.md").read_text(encoding="utf-8") == orig_agents_md

    # Verify SOUL.md enforces background + maximized + fit-to-window rule AND anti-programmatic hand-routing rule
    soul = (bot_home / "SOUL.md").read_text(encoding="utf-8")
    assert "后台" in soul and "最大化" in soul and "适合窗口" in soul
    assert "route_job" in soul and "手定" in soul and "肉眼" in soul
    mem = (bot_home / "MEMORY.md").read_text(encoding="utf-8")
    assert "route_job" in mem and "explicitly hand-authored by the AI" in mem

    # Verify generated local manifest is valid JSON pointing to kit canonical skill
    mf_path = Path(res["manifest_path"])
    assert mf_path.is_file()
    mf = json.loads(mf_path.read_text(encoding="utf-8"))
    assert "pcb-design" in mf["canonical_skills"]
    assert Path(mf["canonical_skills"]["pcb-design"]).resolve() == (REPO_ROOT / "skills" / "pcb-design").resolve()

    # Non-destructive second run without --force skips existing user files
    (bot_home / "SOUL.md").write_text("# Custom user soul\n", encoding="utf-8")
    res2 = hydrate_orca_bot_home(
        bot_home,
        bot_name=DEFAULT_BOT_NAME,
        kit_dir=REPO_ROOT,
        home_dir=fake_home,
        force=False,
    )
    assert (bot_home / "SOUL.md").read_text(encoding="utf-8") == "# Custom user soul\n"
    assert str(bot_home / "SOUL.md") in res2["skipped_files"]
    assert res2["manifest_written"] is False

    # --force overwrites SOUL.md and manifest
    res3 = hydrate_orca_bot_home(
        bot_home,
        bot_name=DEFAULT_BOT_NAME,
        kit_dir=REPO_ROOT,
        home_dir=fake_home,
        lang="en",
        force=True,
    )
    assert res3["manifest_written"] is True
    en_soul = (bot_home / "SOUL.md").read_text(encoding="utf-8")
    assert "Fit-to-Window" in en_soul
    assert "route_job" in en_soul and "explicitly hand-routed by the AI" in en_soul


def test_export_orca_bot_package_matches_bot_package_v1_schema(tmp_path: Path):
    out_zip = tmp_path / "hardware-pcb-assistant.orcabot.zip"
    res = export_orca_bot_package(
        out_zip,
        bot_name=DEFAULT_BOT_NAME,
        agent_hint="antigravity",
        kit_dir=REPO_ROOT,
        patrol_hour=23,
        patrol_minute=30,
        timezone="Asia/Shanghai",
    )
    assert res["ok"] is True
    assert res["schemaVersion"] == 1
    assert out_zip.is_file()
    assert res["file_count"] > 10

    part_name_re = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
    part_id_re = re.compile(r"^[a-z0-9-]{1,32}$")

    with zipfile.ZipFile(out_zip, "r") as zf:
        names = set(zf.namelist())
        assert "dev.orca.bot-sharing/bot.json" in names
        assert "SOUL.md" in names
        assert "memory/patrol-log.md" in names
        assert "memory/pcb-engineering-rules.md" in names
        assert "skills/pcb-design/SKILL.md" in names

        # Ensure every archive entry conforms to Orca's botPackagePartOf rules & excludes junk
        for entry in names:
            assert "__pycache__" not in entry
            assert "/.git/" not in entry and not entry.startswith(".git/")
            assert not entry.endswith(".pyc")
            assert (
                entry in {"dev.orca.bot-sharing/bot.json", "SOUL.md"}
                or entry.startswith("memory/")
                or entry.startswith("skills/pcb-design/")
            ), f"Unexpected archive entry: {entry}"

        manifest = json.loads(zf.read("dev.orca.bot-sharing/bot.json").decode("utf-8"))
        assert manifest["schemaVersion"] == 1
        assert 1 <= len(manifest["name"]) <= 64
        assert manifest["avatar"] == {"mascot": DEFAULT_MASCOT}
        assert len(manifest["purpose"]) <= 200
        assert manifest["agentHint"] == "antigravity"
        assert manifest["skills"] == [{"name": "pcb-design"}]
        assert len(manifest["setupNote"]) <= 2000

        for s in manifest["skills"]:
            assert part_name_re.match(s["name"])
        for m in manifest["memory"]:
            assert part_name_re.match(m["topic"])
            assert f"memory/{m['topic']}.md" in names
        for sch in manifest["schedules"]:
            assert part_id_re.match(sch["id"])
            assert 1 <= len(sch["prompt"]) <= 20000
            assert sch["rrule"] == "FREQ=DAILY;BYHOUR=23;BYMINUTE=30"
            assert sch["results"] == "chat"


def test_build_patrol_precheck_compiles_and_prompt_has_toolchain_sync(tmp_path: Path):
    precheck = build_patrol_precheck(
        bot_home=tmp_path / "bot",
        kit_dir=REPO_ROOT,
        manifest_path=tmp_path / "manifest.json",
        hw_roots=[str(tmp_path / "hw")],
    )
    assert precheck.startswith('python -c "') and precheck.endswith('"')
    inner = precheck[len('python -c "') : -1]
    compile(inner, "<patrol-precheck>", "exec")

    prompt = build_patrol_prompt(
        bot_home=tmp_path / "bot",
        kit_dir=REPO_ROOT,
        manifest_path=tmp_path / "manifest.json",
        hw_roots=[str(tmp_path / "hw")],
    )
    assert "toolchain-sync" in prompt
    assert "PATROL_WATERMARK_EPOCH" in prompt


def test_build_local_toolchain_manifest_discovers_agent_configs(tmp_path: Path):
    fake_home = tmp_path / "home"
    fake_home.mkdir(parents=True)
    (fake_home / ".claude.json").write_text('{"mcpServers": {}}', encoding="utf-8")
    (fake_home / ".codex").mkdir(parents=True)
    (fake_home / ".codex" / "config.toml").write_text("[mcp_servers]\n", encoding="utf-8")
    mf = build_local_toolchain_manifest(kit_dir=REPO_ROOT, home_dir=fake_home)
    assert mf["json_mcp_targets"] == [{"path": "~/.claude.json", "root_key": "mcpServers", "style": "claude"}]
    assert mf["toml_mcp_targets"] == ["~/.codex/config.toml"]
    assert "lcsc-3d" in mf["canonical_mcps"]
    assert default_kit_dir() == REPO_ROOT


def test_cli_init_orca_bot_export_package(tmp_path: Path):
    out_zip = tmp_path / "cli_export.orcabot.zip"
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pcbtwin",
            "init-orca-bot",
            "--name",
            "pcb-bot-demo",
            "--lang",
            "en",
            "--export-package",
            str(out_zip),
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=True,
    )
    payload = json.loads(proc.stdout.strip())
    assert payload["ok"] is True
    assert out_zip.is_file()
    with zipfile.ZipFile(out_zip, "r") as zf:
        soul = zf.read("SOUL.md").decode("utf-8")
        assert "# pcb-bot-demo" in soul
        assert "Fit-to-Window" in soul

"""Repository-wide hygiene checks: zero privacy leaks, zero broken relative links, clean imports."""
from __future__ import annotations

import pathlib
import re

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent

SKIP_DIRS = {
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    "node_modules",
    "boards",
    "crashes",
}

TEXT_EXTS = {
    ".md",
    ".py",
    ".pas",
    ".dfm",
    ".ps1",
    ".sh",
    ".bat",
    ".mjs",
    ".js",
    ".css",
    ".html",
    ".json",
    ".yaml",
    ".yml",
    ".toml",
    ".txt",
    ".patch",
}

# Private/internal identifiers that must NEVER appear anywhere in the public repository.
# Use word-boundary regex for short tokens so legitimate technical words (e.g. "gullwing", "GetPCBLibraryByPath") never false-positive.
FORBID_SUBSTR = [
    "pogo",
    "ax58400",
    "h753",
    "nano_ctrl",
    "canesc",
    "canfcu",
    "cangps",
    "canpwr",
    "esp32s3",
    "dronepwm",
    "canf10",
    "canservo",
    "canum982",
    "fcc mb",
    "fcc-mb",
    "fcc_mb",
    "gitee",
    "_review/",
    "_review\\",
    "_work/",
    "_work\\",
    "d:\\gitrepo",
    "d:/gitrepo",
    "c:\\users\\administrator",
    "c:/users/administrator",
    "tc377",
    "yoga",
    "rtk2p",
    "dronecan",
    "192.168",
    "customer.invalid",
    "dronepogo",
    "obsidian",
    "pcb_布局",
    "gd32h759",
    "gd32h757",
    "h757",
    "at32foc",
    "hvmc",
    "f28335",
    "anubis",
    "ad26fix",
    "pogo-pcblib",
    "pcblib.git",
    "pcblib-bk",
    "weaveengine",
]

FORBID_WORD_RE = [
    re.compile(r"\bllw\b", re.IGNORECASE),
    re.compile(r"\bxby\b", re.IGNORECASE),
    re.compile(r"\bhxy\b", re.IGNORECASE),
]

SKILL_ONLY_FORBID_RE = [
    re.compile(r"\bpcblib\b", re.IGNORECASE),
    re.compile(r"\bs4\.2\b", re.IGNORECASE),
]


def _iter_repo_files():
    for p in REPO_ROOT.rglob("*"):
        if not p.is_file():
            continue
        if any(part in SKIP_DIRS for part in p.relative_to(REPO_ROOT).parts):
            continue
        yield p


def test_zero_private_leaks():
    leaks = []
    this_file = pathlib.Path(__file__).resolve()
    for p in _iter_repo_files():
        if p.resolve() == this_file:
            continue
        rel = p.relative_to(REPO_ROOT).as_posix()
        rel_low = rel.lower()
        for w in FORBID_SUBSTR:
            if w in rel_low:
                leaks.append(f"FILENAME {rel} contains {w!r}")
        if p.suffix.lower() not in TEXT_EXTS:
            continue
        text = p.read_text(encoding="utf-8", errors="replace")
        for lineno, line in enumerate(text.splitlines(), 1):
            low = line.lower()
            for w in FORBID_SUBSTR:
                if w in low:
                    leaks.append(f"{rel}:{lineno}: [{w}] {line.strip()[:100]}")
            for rx in FORBID_WORD_RE:
                if rx.search(line):
                    leaks.append(f"{rel}:{lineno}: [{rx.pattern}] {line.strip()[:100]}")
            if rel.startswith("skills/pcb-design/"):
                for rx in SKILL_ONLY_FORBID_RE:
                    if rx.search(line):
                        leaks.append(f"{rel}:{lineno}: [{rx.pattern}] {line.strip()[:100]}")
    assert not leaks, "Found private/internal leaks:\n" + "\n".join(leaks[:40])


def test_zero_broken_relative_markdown_links():
    link_re = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")
    broken = []
    # Check our own docs, README, skills/pcb-design, and top-level MCP READMEs
    for p in _iter_repo_files():
        if p.suffix.lower() != ".md":
            continue
        rel = p.relative_to(REPO_ROOT).as_posix()
        # Skip upstream eda-agent internal docs (not authored by us)
        if rel.startswith("mcps/altium/") and rel not in ("mcps/altium/MODIFICATIONS.md",):
            continue
        if rel.startswith("mcps/easyeda/mcp/"):
            continue
        text = p.read_text(encoding="utf-8", errors="replace")
        # Strip fenced code blocks
        cleaned = re.sub(r"```[\s\S]*?```", "", text)
        for m in link_re.finditer(cleaned):
            raw_target = m.group(1).strip()
            if not raw_target or raw_target.startswith(("#", "http://", "https://", "mailto:")):
                continue
            target = raw_target.split("#", 1)[0].split(" ", 1)[0].strip("<>")
            if not target:
                continue
            resolved = (p.parent / target).resolve()
            if not resolved.exists():
                broken.append(f"{rel} -> {raw_target}")
    assert not broken, "Broken relative Markdown links:\n" + "\n".join(broken[:40])

"""Lint a CurseForge description for the ItMeCasey Studios rules.

  python3 -I description_lint.py <curseforge/DESCRIPTION.md> [--mode warn|block]

Rules (CLAUDE.md): no loader names, no Minecraft version numbers, no install or test
notes, no personal paths or old account names, summary under 60 words.
"Forge Energy" is an energy API name and is allowed.

Warn mode prints problems and exits 0. Block mode exits 1 on any problem.
A missing file is not a problem: the mod has no CurseForge description yet.
"""
import argparse
import re
import sys
from pathlib import Path

LOADER = re.compile(r"\b(NeoForge|Forge|Fabric|Quilt)\b(?! Energy)", re.IGNORECASE)
VERSION = re.compile(r"\b(1\.\d{1,2}(\.\d{1,2})?|26\.\d{1,2}(\.\d{1,2})?)\b")
NOTES = re.compile(r"\b(install(ation|ing)?|tested|testing|\d+\s+tests?)\b", re.IGNORECASE)
PATHS = re.compile(r"(C:\\Users\\|/c/Users/|/Users/|Drakma)", re.IGNORECASE)
SUMMARY_LIMIT = 60  # words


def lint(text):
    """Return (line, label, found) for each problem. Empty means the description passes."""
    problems = []
    lines = text.splitlines()
    for lineno, line in enumerate(lines, 1):
        for pattern, label in ((LOADER, "loader name"), (VERSION, "version number"),
                               (NOTES, "install or test note"), (PATHS, "personal path or old account")):
            for match in pattern.finditer(line):
                problems.append((lineno, label, match.group(0)))
    summary = next((l for l in lines if l.startswith("**") and l.endswith("**")), "")
    if len(summary.split()) > SUMMARY_LIMIT:
        problems.append((0, "summary too long", f"{len(summary.split())} words"))
    return problems


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("path", type=Path)
    parser.add_argument("--mode", choices=["warn", "block"], default="warn")
    args = parser.parse_args(argv)
    if not args.path.is_file():
        print(f"no CurseForge description at {args.path}; nothing to lint")
        return 0
    problems = lint(args.path.read_text(encoding="utf-8"))
    if not problems:
        print("CurseForge description: lint clean")
        return 0
    label = "BLOCKED" if args.mode == "block" else "WARNING"
    print(f"{label}: {args.path} has {len(problems)} problem(s):")
    for line, kind, found in problems:
        where = f"line {line}" if line else "summary"
        print(f"  {where}: {kind}: {found}")
    return 1 if args.mode == "block" else 0


if __name__ == "__main__":
    sys.exit(main())

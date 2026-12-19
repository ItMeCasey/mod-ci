#!/usr/bin/env python3
"""Lint Gradle files for forbidden local-maven and internal jar workarounds.

  python3 -I maven_lint.py [root] [--libs-mode warn|block]

Blocking errors (always exit 1):
  - local-maven references (mavenLocal() for pluginManagement is allowed)
  - worktree or hardcoded local user/project paths
  - localBarelyCore or user.home combined with worktrees/local-maven/BarelyCore
  - direct files()/fileTree() dependencies on barelycore jars

Warnings / blocking libs checks (exit 0 in warn mode, exit 1 in block mode; block is the default):
  - local libs/ jar references for our own mods/APIs (bei, smwti, barely, arc, kitted, modjs)
  - fileTree(...libs...) references (excluding devlibs)
  - flatDir { ... libs ... } repositories
"""
import argparse
import os
import re
import sys
from pathlib import Path

GRADLE_FILES = {"build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts"}
SKIP_DIRS = {".git", ".gradle", ".mod-ci", ".claude", "build", "run", "runs", "node_modules"}

BLOCK_PATTERNS = [
    (re.compile(r"local-maven", re.IGNORECASE), "forbidden local-maven repository"),
    (re.compile(r"\.claude[/\\]worktrees", re.IGNORECASE), "hardcoded worktree path"),
    (re.compile(r"(C:\\Users\\|/c/Users/|/Users/)", re.IGNORECASE), "hardcoded local user path"),
    (re.compile(r"H:[/\\]Minecraft Projects", re.IGNORECASE), "hardcoded local project path"),
    (re.compile(r"\blocalBarelyCore\b"), "forbidden localBarelyCore workaround"),
    (re.compile(r"user\.home.*(worktrees|local-maven|BarelyCore)", re.IGNORECASE), "user.home local Maven/worktree path"),
    (re.compile(r"(files|fileTree)\s*\(.*barelycore.*\.jar", re.IGNORECASE), "direct local barelycore jar dependency"),
]

WARN_PATTERNS = [
    (re.compile(r"files\([^)]*libs/[^)]*(bei|smwti|barely|arc|kitted|modjs)[^)]*\.jar", re.IGNORECASE),
     "local libs/ jar for internal mod/API (use com.itmecasey coordinates from droplet Maven)"),
    (re.compile(r"fileTree\([^)]*(?<![a-zA-Z0-9_])libs[^)]*\)", re.IGNORECASE),
     "local fileTree(libs) dependency (use droplet Maven coordinates instead)"),
    (re.compile(r"flatDir\s*\{[^}]*(?<![a-zA-Z0-9_])libs", re.IGNORECASE),
     "local flatDir(libs) repository (use droplet Maven coordinates instead)"),
]


def strip_line_comment(line):
    """Strip a trailing // comment outside single/double quotes and URLs."""
    in_quote = None
    i = 0
    while i < len(line):
        ch = line[i]
        if in_quote:
            if ch == "\\":
                i += 2
                continue
            if ch == in_quote:
                in_quote = None
        else:
            if ch in ("'", '"'):
                in_quote = ch
            elif ch == "/" and i + 1 < len(line) and line[i + 1] == "/":
                return line[:i]
        i += 1
    return line


def lint_text(text, rel_path):
    """Return (errors, warnings) lists of (rel_path, lineno, reason, snippet)."""
    errors = []
    warnings = []
    for lineno, raw in enumerate(text.splitlines(), 1):
        code = strip_line_comment(raw).strip()
        if not code:
            continue
        for pat, reason in BLOCK_PATTERNS:
            if pat.search(code):
                errors.append((rel_path, lineno, reason, code))
        for pat, reason in WARN_PATTERNS:
            if pat.search(code):
                warnings.append((rel_path, lineno, reason, code))
    return errors, warnings


def lint_root(root):
    """Walk root and lint all Gradle files. Returns (errors, warnings)."""
    root = Path(root).resolve()
    errors = []
    warnings = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        for name in sorted(filenames):
            if name not in GRADLE_FILES:
                continue
            path = Path(dirpath) / name
            rel = path.relative_to(root).as_posix()
            text = path.read_text(encoding="utf-8", errors="replace")
            e, w = lint_text(text, rel)
            errors.extend(e)
            warnings.extend(w)
    return errors, warnings


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("root", nargs="?", type=Path, default=Path("."))
    parser.add_argument("--libs-mode", choices=["warn", "block"], default="block")
    args = parser.parse_args(argv)
    errors, warnings = lint_root(args.root)
    if not errors and not warnings:
        print("Maven dependency lint: clean")
        return 0
    for rel, lineno, reason, snippet in errors:
        print(f"::error file={rel},line={lineno}::{reason}: {snippet}")
    label = "error" if args.libs_mode == "block" else "warning"
    for rel, lineno, reason, snippet in warnings:
        print(f"::{label} file={rel},line={lineno}::{reason}: {snippet}")
    print(f"Maven dependency lint: {len(errors)} error(s), {len(warnings)} warning(s)")
    if errors or (args.libs_mode == "block" and warnings):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

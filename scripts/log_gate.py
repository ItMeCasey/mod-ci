#!/usr/bin/env python3
"""Reads a game log and fails on every warning, error and deprecation that nobody has explained.

  python -I log_gate.py LOG [LOG ...] --root MOD [--id modid ...] [--mode report|block]

Noise from Minecraft, the loaders and the dev environment is listed in log_ignore.json, each entry with its reason. A line that names
one of our mods is not covered by that list, except where an entry says "even_ours" (a loader line that only names the mod). What a mod logs on purpose (a self test that loads a broken file) goes in its .github/mod.json:
  "log_gate": {"expected": [{"match": "regex on the message", "reason": "why it is right"}]}
"""
import argparse
import collections
import json
import re
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ANSI = re.compile(r"\x1b\[[0-9;]*m")
# [12:00:00] [Render thread/WARN] [logger/MARKER]: message    [12:00:00] [main/ERROR] (Category) message
LINE = re.compile(r"^(?:\[[^\]]*\d:\d\d[^\]]*\]\s*)\[(?P<thread>[^\]]*)/(?P<level>TRACE|DEBUG|INFO|WARN|ERROR|FATAL)\]:?\s*(?P<rest>.*)$")
LOGGER = re.compile(r"^(?:\[(?P<square>[^\]\s]*)\]|\((?P<round>[^)]*)\)):?\s*(?P<text>.*)$")
FRAME = re.compile(r"^\s*(at\s|\.\.\. \d+ (more|common)|Suppressed:)")
CRASH = re.compile(r"---- Minecraft Crash Report ----|Crash report saved to|has crashed!|A fatal error has been detected by the Java Runtime|Reported exception thrown|Exception in thread \"")
DEPRECATED = re.compile(r"deprecat", re.I)
STUDIO = ("com.itmecasey", "com/itmecasey", "net.drakma", "com.barelytethered")
# Every mod id of ours, so a problem another of our mods causes in this run is not taken for noise.
OURS = re.compile(r"(?<![a-z0-9_])(aeroflux|(?<!\.)anvil(?=[.:])|arc(armor|driller|effects|_?energy|farming|rifle|weapons|tools|translocators)|barely[a-z]+|bei(?=[.:/])|controlf|emberfall|"
                  r"heirloom[a-z]+|hollowcrust|kitted(out)?|modjs|orangepeel|primamateria|slabanything|smootherfont|smwti|techlights|thorough[a-z]+|torchesremastered|voidfactoryidle|skyblock_?resources)")


def entries(text):
    """(level, logger, message, following lines) of each log line; lines without a header belong to the entry above."""
    current = None
    for raw in text.splitlines():
        line = ANSI.sub("", raw).rstrip()
        line = re.sub(r"^(?:>\s+)+(?=\[[^\]]*\d:\d\d)", "", line)
        m = LINE.match(line)
        if m:
            if current:
                yield current
            rest = m.group("rest")
            named = LOGGER.match(rest)
            logger, message = (named.group("square") or named.group("round") or "", named.group("text")) if named else ("", rest)
            current = [m.group("level"), logger, message, []]
        elif current and line.startswith("SELFTEST "):
            # a self test prints its results without a header; they say nothing about the line above
            yield current
            current = ["INFO", "", line, []]
        elif current:
            current[3].append(line)
        elif line:
            yield ["RAW", "", line, []]
    if current:
        yield current


def rules(items, where):
    out = []
    for r in items:
        if not r.get("reason", "").strip():
            sys.exit(f"{where}: \"{r.get('match')}\" has no reason")
        out.append((re.compile(r["match"]), r.get("even_ours", False), re.compile(r.get("with", ""))))
    return out


def shape(message):
    """The message without its numbers and names, so sixteen lines about one block count as one problem."""
    message = re.sub(r"\b([a-z0-9_.-]+):[a-z0-9_./-]*[a-z][a-z0-9_./-]*", r"\1:*", message)
    return re.sub(r"0x[0-9a-f]+|\b[0-9a-f]{8,}\b|\d+", "#", re.sub(r"\[[a-z_]+=[^\]]*\]", "[..]", message))[:160]


def problems(text, noise, expected=(), ids=(), tags=()):
    """[(level, message, times, first detail lines)], worst first."""
    found = collections.OrderedDict()
    own = [re.compile(rf"(?<![a-z0-9_]){re.escape(i)}(?![a-z0-9_])") for i in ids] + [re.compile(rf"#{re.escape(t)}(?![a-z0-9_/])") for t in tags]
    for level, logger, message, more in entries(text):
        detail = [x for x in more if x.strip()]
        if not message.strip() and detail:
            message = detail.pop(0).strip()
        whole = "\n".join([message, *detail])
        crash = CRASH.search(whole)
        raw_deprecation = [x for x in detail if DEPRECATED.search(x) and not FRAME.match(x)]
        if level not in ("WARN", "ERROR", "FATAL") and not crash and not DEPRECATED.search(message) and not raw_deprecation:
            continue
        if level == "RAW" and not crash and not DEPRECATED.search(message):
            continue
        if raw_deprecation and level not in ("WARN", "ERROR", "FATAL") and not DEPRECATED.search(message) and not crash:
            message, whole = raw_deprecation[0].strip(), raw_deprecation[0]
        if any(p.search(whole) and also.search(whole) for p, _, also in expected):
            continue
        head = f"{logger} {message} " + " ".join(x for x in detail if not FRAME.match(x))
        ours = any(s in whole or s in logger for s in STUDIO) or OURS.search(head) or any(p.search(head) for p in own)
        if not crash and any(p.search(message) and also.search(whole) and (even_ours or not ours) for p, even_ours, also in noise):
            continue
        key = ("CRASH" if crash else "DEPRECATED" if DEPRECATED.search(message) else level, bool(ours), shape(message))
        if key in found:
            found[key][1] += 1
            if found[key][1] <= 4 and message != found[key][0]:
                found[key][2].append(f"also: {message[:200]}")
        else:
            causes = [x.strip() for x in detail if not FRAME.match(x)][:3]
            mine = [x.strip() for x in detail if FRAME.match(x) and any(s in x for s in STUDIO)][:2]
            found[key] = [message, 1, causes + mine]
    order = {"CRASH": 0, "FATAL": 1, "ERROR": 2, "WARN": 3, "DEPRECATED": 4}
    return [(k[0], k[1], *v) for k, v in sorted(found.items(), key=lambda kv: (order.get(kv[0][0], 5), not kv[0][1]))]


def settings(root):
    path = root / ".github" / "mod.json" if root else None
    return json.loads(path.read_text(encoding="utf-8")) if path and path.is_file() else {}


def read(path):
    data = Path(path).read_bytes()
    return data.decode("utf-16" if data[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8", "replace")


def shared_tags(root):
    """The tags under c: and forge: that the mod itself adds to, such as c:foods/fruit."""
    if not root:
        return set()
    files = subprocess.run(["git", "-C", str(root), "ls-files", "*/data/c/tags/*.json", "*/data/forge/tags/*.json"], capture_output=True, text=True).stdout
    return {f"{m[1]}:{m[2]}" for m in re.finditer(r"/data/(c|forge)/tags/(?:worldgen/)?[a-z_]+/(\S+)\.json$", files, re.M)}


def gate(texts, root=None, ids=()):
    """Problems of several logs of one run, together."""
    cfg = settings(root)
    noise = rules(json.loads((HERE / "log_ignore.json").read_text(encoding="utf-8")), "log_ignore.json")
    expected = rules(cfg.get("log_gate", {}).get("expected", []), "mod.json log_gate")
    own = [*ids, *([cfg["id"]] if "id" in cfg else [])]
    out, seen, tags = [], set(), shared_tags(root)
    for text in texts:
        for p in problems(text, noise, expected, own, tags):
            if (p[0], shape(p[2])) not in seen:
                seen.add((p[0], shape(p[2])))
                out.append(p)
    return out


def describe(found):
    lines = []
    for level, ours, message, times, detail in found:
        lines.append(f"{level}{' (ours)' if ours else ''}: {message[:300]}" + (f"  (x{times})" if times > 1 else ""))
        lines += [f"    {d[:240]}" for d in detail]
    return lines


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("logs", nargs="+", type=Path)
    ap.add_argument("--root", type=Path)
    ap.add_argument("--id", action="append", default=[])
    ap.add_argument("--mode", choices=["report", "block"], default="block")
    args = ap.parse_args()
    texts = [read(p) for p in args.logs]
    if not any(LINE.match(ANSI.sub("", l)) for t in texts for l in t.splitlines()):
        sys.exit("log gate: there is no game log in " + ", ".join(map(str, args.logs)))
    found = gate(texts, args.root, args.id)
    print("\n".join(describe(found)))
    print(f"log gate: {len(found)} problem(s) nobody has explained" if found else "log gate: clean")
    if found and args.mode == "report":
        print("report only: these do not fail the build yet")
    sys.exit(1 if found and args.mode == "block" else 0)


if __name__ == "__main__":
    main()

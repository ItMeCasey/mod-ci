#!/usr/bin/env python3
"""Static check of client assets and mod metadata, for problems that no server test can see.

  python3 -I asset_lint.py [mod root]

For each module it fails on:
  - a block (a "block.<id>.<name>" lang key, or a fluid registered through Barely Core) with no blockstates/<name>.json
  - an equipment asset with no layers
  - logoFile in neoforge.mods.toml on NeoForge 26.x, which shows a warning screen at startup

A name that is a lang key but not a block can be listed in .github/mod.json:
  "asset_lint": {"not_blocks": ["<id>:<name>"]}
"""
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import modci  # noqa: E402

SRC_DIR = re.compile(r"""srcDirs?\s*\(?\s*['"]([^'"$]+)['"]""")
LANG_BLOCK = re.compile(r"^block\.([a-z0-9_.-]+?)\.([a-z0-9_/]+)$")
FLUID = re.compile(r"""BarelyCoreFluids\s*\.\s*register\w*\(\s*(?:ModInfo\.ID|\w+\.MOD_?ID|MOD_?ID|"(\w+)")\s*,\s*"([a-z0-9_]+)\"""")


def source_roots(root, module):
    """Every folder whose sources or resources go into a module's jar."""
    folder = root / module["dir"]
    found = [folder / "src" / "main" / "java", folder / "src" / "main" / "resources", folder / "src" / "main" / "templates",
             folder / "src" / "generated" / "resources"]
    for shared in (folder.parent / "common", folder.parent / f"version-{module['mc']}"):
        found += [shared / "src" / "main" / "java", shared / "src" / "main" / "resources"]
    for script in ("build.gradle", "build.gradle.kts"):
        if (folder / script).is_file():
            found += [folder / p for p in SRC_DIR.findall((folder / script).read_text(encoding="utf-8", errors="replace"))]
    return sorted({p.resolve() for p in found if p.is_dir()})


def read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except ValueError:
        return None


def check_module(root, module, ignored=()):
    roots = source_roots(root, module)
    assets = [r / "assets" for r in roots if (r / "assets").is_dir()]
    namespaces = {p.name for a in assets for p in a.iterdir() if p.is_dir()}
    states = {(p.parents[1].name, p.stem) for a in assets for p in a.glob("*/blockstates/*.json")}
    blocks = {}
    for a in assets:
        for lang in a.glob("*/lang/en_us.json"):
            for key in read_json(lang) or {}:
                m = LANG_BLOCK.match(key)
                if m and m.group(1) == lang.parents[1].name:
                    blocks[(m.group(1), m.group(2))] = f"lang key {key}"
    for r in roots:
        for java in r.rglob("*.java"):
            for namespace, name in FLUID.findall(java.read_text(encoding="utf-8", errors="replace")):
                namespace = namespace or (next(iter(namespaces)) if len(namespaces) == 1 else None)
                if namespace is None:
                    own = [n for n in namespaces if n != "minecraft" and any((a / n / "lang").is_dir() for a in assets)]
                    namespace = own[0] if len(own) == 1 else None
                if namespace:
                    blocks[(namespace, name)] = f"fluid registered in {java.name}"
    errors = [f"{ns}:{name} has no blockstates/{name}.json ({why})" for (ns, name), why in sorted(blocks.items())
              if (ns, name) not in states and f"{ns}:{name}" not in ignored]
    for a in assets:
        for path in a.glob("*/equipment/*.json"):
            data = read_json(path)
            if not isinstance(data, dict) or not data.get("layers"):
                errors.append(f"{path.relative_to(root.resolve()).as_posix()} has no layers")
    if module["loader"] == "neoforge" and module["mc"].startswith("26."):
        for r in roots:
            for toml in r.rglob("neoforge.mods.toml"):
                if re.search(r"^\s*logoFile\s*=", toml.read_text(encoding="utf-8", errors="replace"), re.MULTILINE):
                    errors.append(f"{toml.relative_to(root.resolve()).as_posix()} uses logoFile; use iconFile or bannerFile")
    return errors


def lint(root):
    cfg = modci.config(root)
    ignored = cfg.get("asset_lint", {}).get("not_blocks", [])
    problems = {}
    for module in modci.modules(root, cfg):
        for error in check_module(root, module, ignored):
            problems.setdefault(error, []).append(module["name"])
    return problems


def main():
    root = Path(sys.argv[1] if len(sys.argv) > 1 else ".")
    problems = lint(root)
    for error, names in problems.items():
        print(f"ERROR: {error} [{', '.join(names)}]")
    print(f"asset lint: {len(problems)} problem(s)")
    sys.exit(1 if problems else 0)


if __name__ == "__main__":
    main()

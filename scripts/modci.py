#!/usr/bin/env python3
"""Shared CI logic for ItMeCasey Studios mods. Standard library only.

A mod describes itself in .github/mod.json (see README.md). Modules are the top-level folders named <loader>-<minecraft>
that hold a gradle.properties, so a new port is picked up without touching CI.

  modci.py plan build --before SHA --sha SHA [--targets T]     modules whose code changed (or explicit targets)
  modci.py plan release --tag v2026.12.1 [--targets T]         modules whose own mod_version equals the tag
  modci.py selftest DIR [--gates report|block]                 boot the module's headless self test and read its log (log_gate.py)
  modci.py jdks DIR CACHE                                      fetch the pinned JDKs a module needs (gradle/jdks.json) and report their paths
  modci.py jdk-update                                          rewrite gradle/jdks.json if Temurin has newer builds; prints what changed
  modci.py collect DIR OUT                                     copy the module's shippable jar to OUT under its release name
  modci.py github-release JARS --version V --notes FILE [--tag TAG] [--clobber]
  modci.py maven JARS --version V [--dry-run]                  put the release jars on our private Maven as com.itmecasey:<id>:<mc>-<loader>-<V>
  modci.py jar-from JARS --version V                           replace the jars that mod.json's jar_from says come from another module
  modci.py preflight --version V [--targets T]                 resolve the CurseForge upload plan from the module names, before anything is built
  modci.py verify JARS --version V [--targets T] [--prune]     check that JARS holds exactly the jars this version releases
  modci.py publish JARS --version V --changelog FILE [--release-type release] [--dry-run] [--record TAG]
"""
import argparse
import hashlib
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import threading
import time
import urllib.error
import urllib.request
import uuid
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

LOADERS = {"fabric": "Fabric", "forge": "Forge", "neoforge": "NeoForge"}
MODULE_NAME = re.compile(r"^(fabric|forge|neoforge)-(\d+(?:\.\d+)+)$")
SINGLE_TARGET = re.compile(r"^(fabric|forge|neoforge)-(\d+(?:_\d+)+)$")
VERSION_DIR = re.compile(r"^version-(\d+(?:\.\d+)*)$")
NO_BUILD_TOP = {"art", "branding", "curseforge", "dist", "docs", "gallery", "licenses", "release", "sound-review", "wiki", ".claude", ".vscode", ".idea"}
NO_BUILD_GITHUB = ("workflows/", "ISSUE_TEMPLATE/", "scripts/", "mod.json")
NO_BUILD_FILES = {".gitignore", ".gitattributes", "LICENSE", ".mod-flow.json"}
MODULE_NOISE = {"build", "run", "runs", "run-data", ".gradle", "logs", "crash-reports"}
API = "https://minecraft.curseforge.com/api"


def bash():
    """The bash of the PATH. Windows would look in its own folder first and start WSL's."""
    return shutil.which("bash") or "bash"


def write_summary(text):
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(text.rstrip("\n") + "\n\n")


def config(root):
    path = root / ".github" / "mod.json"
    if not path.is_file():
        sys.exit(f"{path} is missing")
    return json.loads(path.read_text(encoding="utf-8"))


# Patch releases that run the jars of an earlier version: a file built for the key is listed for these too.
ALSO_MINECRAFT = {"26.4": ["26.4.1"]}


def default_java(mc):
    if mc.startswith("1."):
        parts = [int(x) for x in mc.split(".")]
        return 17 if parts < [1, 20, 5] else 21
    return 25


def module_pattern(cfg):
    layout = cfg.get("layout", "{loader}-{mc}")
    body = re.escape(layout).replace(r"\{loader\}", r"(?P<loader>fabric|forge|neoforge)").replace(r"\{mc\}", r"(?P<mc>\d+(?:\.\d+)+)")
    return re.compile(f"^{body}$")


def module_info(cfg, folder):
    """(loader, minecraft) of a module folder; a single-build mod is either '.' or 'versions/<loader>-<mc>'."""
    if "single" in cfg:
        if folder == ".":
            return "all", "all"
        parts = folder.split("/")
        if len(parts) == 2 and parts[0] == "versions":
            m = SINGLE_TARGET.match(parts[1])
            if m:
                return m.group(1), m.group(2).replace("_", ".")
        sys.exit(f"not a module folder: {folder}")
    m = module_pattern(cfg).match(folder)
    if not m:
        sys.exit(f"not a module folder: {folder}")
    return m.group("loader"), m.group("mc")


def modules(root, cfg):
    if "single" in cfg:
        versions_dir = root / "versions"
        if versions_dir.is_dir():
            found = []
            for child in sorted(versions_dir.iterdir()):
                if not child.is_dir():
                    continue
                m = SINGLE_TARGET.match(child.name)
                if not m:
                    continue
                if not ((child / "build.gradle.kts").is_file() or (child / "build.gradle").is_file()):
                    continue
                loader, mc = m.group(1), m.group(2).replace("_", ".")
                folder = f"versions/{child.name}"
                java = cfg.get("java", {}).get(folder, default_java(mc))
                found.append({"dir": folder, "name": f"{loader}-{mc}", "loader": loader, "mc": mc, "java": java})
            if found:
                return found
        return [{"dir": ".", "name": "all", "loader": "all", "mc": "all", "java": int(cfg["single"]["java"][-1])}]
    pattern = module_pattern(cfg)
    glob = cfg.get("layout", "{loader}-{mc}").replace("{loader}", "*").replace("{mc}", "*")
    found = []
    for child in sorted(root.glob(glob)):
        folder = child.relative_to(root).as_posix()
        m = pattern.match(folder)
        if m and (child / "gradlew").is_file() or m and (child / "gradle.properties").is_file():
            loader, mc = m.group("loader"), m.group("mc")
            java = cfg.get("java", {}).get(folder, default_java(mc))
            found.append({"dir": folder, "name": folder.replace("/", "-"), "loader": loader, "mc": mc, "java": java})
    return found


def shared_sources_map(root, mods):
    """Map shared/<subdir> names to the set of versions/<target> modules referencing them."""
    mapping = {}
    for m in mods:
        if not m["dir"].startswith("versions/"):
            continue
        mod_dir = root / m["dir"]
        for name in ("build.gradle.kts", "build.gradle"):
            script = mod_dir / name
            if script.is_file():
                text = script.read_text(encoding="utf-8", errors="replace")
                for sub in re.findall(r'shared/([^/"\'\s)]+)', text):
                    mapping.setdefault(sub, set()).add(m["dir"])
    return mapping


def filter_modules(mods, targets_expr, jar_from=None):
    """Filter modules by comma/space-separated targets (dir, name, loader-mc, loader, or mc)."""
    tokens = [t.strip() for t in re.split(r"[,\s]+", targets_expr or "") if t.strip()]
    if not tokens:
        return mods
    selected = set()
    for raw in tokens:
        tok = raw.lower()
        norm = tok.replace("_", ".")
        hits = [
            m["dir"] for m in mods
            if tok in (m["dir"].lower(), m["name"].lower(), f"{m['loader']}-{m['mc']}".lower(), m["loader"].lower(), m["mc"].lower())
            or norm in (m["dir"].lower(), m["name"].lower(), f"{m['loader']}-{m['mc']}".lower(), m["loader"].lower(), m["mc"].lower())
        ]
        if not hits:
            avail = ", ".join(m["name"] for m in mods)
            sys.exit(f"unknown target '{raw}'. Available targets: {avail}")
        selected.update(hits)
    if jar_from:
        by_dir = {m["dir"]: m for m in mods}
        for target_dir in list(selected):
            src_dir = jar_from.get(target_dir)
            if src_dir and src_dir in by_dir and src_dir not in selected:
                print(f"including {src_dir} because {target_dir} ships its jar via jar_from")
                selected.add(src_dir)
    return [m for m in mods if m["dir"] in selected]


def modules_for(path, mods, subprojects=(), shared_map=None):
    """Names of the modules a changed path can affect. Anything not understood affects all of them."""
    everything = {m["dir"] for m in mods}
    path = path.replace("\\", "/")
    for prefix in subprojects:  # a nested project with the same module folders, such as barelycables/
        if path.startswith(prefix + "/"):
            path = path[len(prefix) + 1:]
            break
    for folder in everything:
        if folder != "." and path.startswith(folder + "/"):
            rest = path[len(folder) + 1:].split("/")
            return set() if rest[0] in MODULE_NOISE else {folder}
    parts = path.split("/")
    top = parts[0]
    if MODULE_NAME.match(top):
        return set()  # a module that was deleted
    if everything != {"."} and top == "versions" and len(parts) > 1 and SINGLE_TARGET.match(parts[1]):
        return set()  # a deleted single-build target directory
    if shared_map and top == "shared" and len(parts) > 1 and parts[1] in shared_map:
        return set(shared_map[parts[1]])
    v = VERSION_DIR.match(top)
    if v and everything != {"."}:
        base = v.group(1)
        hit = {m["dir"] for m in mods if m["mc"] == base or m["mc"].startswith(base + ".")}
        return hit or everything
    if top in NO_BUILD_TOP or path in NO_BUILD_FILES:
        return set()
    if top == ".github" and "/".join(parts[1:]).startswith(NO_BUILD_GITHUB):
        return set()
    if len(parts) == 1 and path.lower().endswith((".md", ".txt", ".png")):
        return set()
    return everything


def changed_files(root, before, sha):
    if not before or set(before) == {"0"}:
        return None
    out = subprocess.run(["git", "diff", "--name-only", "--no-renames", before, sha], capture_output=True, text=True, cwd=root)
    if out.returncode != 0:
        return None
    return [line for line in out.stdout.splitlines() if line.strip()]


RELEASE_TAG = re.compile(r"^v?(\d{4}\.\d+\.\d+)$")


def left_out(root, version, head="HEAD"):
    """Builds that a release of this version leaves behind: [(module, its version, why, changed source files)].
    A build ships in the release whose tag equals its own version. One that keeps an older version while its source, shared folders
    included, changed since that tag still has the old code for players. Changed dependencies and build files are not looked at."""
    cfg = config(root)
    mods = modules(root, cfg)
    shared = shared_sources_map(root, mods)
    tags = {}
    for tag in subprocess.run(["git", "tag", "--list"], capture_output=True, text=True, cwd=root, check=True).stdout.split():
        m = RELEASE_TAG.match(tag)
        if m:
            tags[m.group(1)] = tag
    changes, out = {}, []
    for m in mods:
        own = mod_version(root, m["dir"], fallback_root="single" in cfg)
        if own == version:
            continue
        if own not in tags:
            out.append((m["name"], own, f"cannot tell: there is no tag for {own}", []))
            continue
        if own not in changes:
            changes[own] = changed_files(root, tags[own], head)
        if changes[own] is None:
            out.append((m["name"], own, f"cannot tell: git could not compare with {tags[own]}", []))
            continue
        files = [f for f in changes[own] if re.search(r"(^|/)src/(?!test/|dev/)", f) and m["dir"] in modules_for(f, mods, cfg.get("subprojects", ()), shared)]
        if files:
            out.append((m["name"], own, f"its source changed since {tags[own]}", files))
    return out


def describe_left_out(rows):
    groups = {}
    for name, own, why, files in rows:
        groups.setdefault((why, tuple(files)), []).append(name)
    lines = []
    for (why, files), names in groups.items():
        lines.append(f"{', '.join(names)}: {why}" + (f" ({', '.join(files[:4])}{f' and {len(files) - 4} more' if len(files) > 4 else ''})" if files else ""))
    return lines


def left_out_command(root, args):
    rows = left_out(root, args.version.removeprefix("v"))
    if not rows:
        print(f"every build with changed source is in {args.version}")
        return
    lines = describe_left_out(rows)
    print(f"{len(rows)} build(s) are not in {args.version}, though they may need it:")
    for line in lines:
        print(f"::warning::Not in {args.version}: {line}" if os.environ.get("GITHUB_ACTIONS") else f"  {line}")
    write_summary("### Not in this release\n" + "\n".join(f"- {x}" for x in lines) + "\n")
    if args.block:
        sys.exit(1)


def mod_version(root, module, fallback_root=False):
    candidates = [root / module]
    if fallback_root and module != ".":
        candidates.append(root)
    for base in candidates:
        props = base / "gradle.properties"
        if props.is_file():
            m = re.search(r"^mod_version\s*=\s*(\S+)", props.read_text(encoding="utf-8"), re.M)
            if m:
                return m.group(1)
        build_file = base / "build.gradle"
        if build_file.is_file():
            m = re.search(r"""^version\s*=\s*['"](\d{4}\.\d+\.\d+)['"]""", build_file.read_text(encoding="utf-8"), re.M)
            if m:
                return m.group(1)
    return None


def shell(steps, cwd, extra_env):
    for step in steps:
        step = step.replace("./gradlew ", os.environ["IMC_GRADLE"] + " ./gradlew ") if "IMC_GRADLE" in os.environ else step
        if os.name == "nt":  # python3 is only a Microsoft Store placeholder there
            step = re.sub(r"\bpython3 ", lambda _: f'"{Path(sys.executable).as_posix()}" ', step)
        subprocess.run([bash(), "-euo", "pipefail", "-c", step], cwd=cwd, env={**os.environ, **extra_env}, check=True)


def module_env(cfg, folder):
    loader, mc = module_info(cfg, folder)
    return {"MODULE": folder, "LOADER": loader, "MC": mc}


def build(root, args):
    cfg = config(root)
    env = module_env(cfg, args.dir)
    if "single" in cfg and args.dir != ".":
        loader, mc = module_info(cfg, args.dir)
        subproject = Path(args.dir).name
        folder = root
        raw_tasks = cfg["single"].get("tasks") or ["buildReleaseJars"]
        target_task = cfg["single"].get("target_task")
        replacement = target_task.format(target=subproject, loader=loader, mc=mc) if target_task else f"releaseJar_{subproject}"
        tasks = [replacement if t == "buildReleaseJars" else t for t in raw_tasks]
        command = [bash(), "./gradlew", f"-Ptarget={subproject}", *tasks, "--no-daemon"]
    else:
        folder = root / args.dir
        tasks = cfg.get("single", {}).get("tasks") or cfg.get("tasks", ["build"])
        command = [bash(), "./gradlew", *tasks, "--no-daemon"]
    (folder / "gradlew").chmod(0o755)
    gradle_env = {**os.environ}
    if cfg.get("maven") is not False and cfg.get("maven_javadoc", True) is not False:
        gradle_env["IMC_BUILD_JAVADOC"] = "1"
    if isinstance(cfg.get("maven_api"), dict) and cfg["maven_api"].get("package"):
        gradle_env["IMC_API_PACKAGE"] = cfg["maven_api"]["package"]
    if subprocess.run(command, cwd=folder, env=gradle_env).returncode != 0:
        # The loaders' servers sometimes refuse GitHub's runners for a minute.
        print("build failed, trying once more in 60s", flush=True)
        time.sleep(60)
        if subprocess.run(command, cwd=folder, env=gradle_env).returncode != 0:
            sys.exit(f"the build of {args.dir} failed twice")
    shell(cfg.get("after_build", []), root, env)


def check(root, args):
    for step in config(root).get("checks", []):
        print(f"+ {step}", flush=True)
        subprocess.run([bash(), "-euo", "pipefail", "-c", step], cwd=root, check=True)


def prebuild(root, args):
    cfg = config(root)
    cwd = root if "single" in cfg else root / args.dir
    shell(cfg.get("before_build", []), cwd, module_env(cfg, args.dir))


JDKS = Path(__file__).resolve().parents[1] / "gradle" / "jdks.json"


def jdks_for(loader, main):
    # Forge's run tasks need Java 8 next to the module's own JDK.
    return (["8"] if loader == "forge" else []) + [str(main)]


def jdks(root, args):
    pinned = json.loads(JDKS.read_text(encoding="utf-8"))
    cfg = config(root)
    loader, mc = module_info(cfg, args.dir)
    if "single" in cfg:
        majors = [str(v) for v in cfg["single"]["java"]]
    else:
        majors = jdks_for(loader, cfg.get("java", {}).get(args.dir, default_java(mc)))
    if len(majors) > 3:
        sys.exit("at most three JDKs per build")
    cache = Path(args.cache).expanduser()
    cache.mkdir(parents=True, exist_ok=True)
    out = {}
    # The last JDK is the one Gradle runs on; any before it are extra toolchains.
    for key, major in zip(["a", "b"][:len(majors) - 1] + ["main"], majors):
        entry = pinned["jdks"].get(major)
        if not entry:
            sys.exit(f"Java {major} is not pinned in mod-ci's gradle/jdks.json")
        target = cache / entry["file"]
        if not target.is_file():
            url = f"https://github.com/ItMeCasey/mod-ci/releases/download/{pinned['release']}/{entry['file']}"
            print(f"downloading {url}", flush=True)
            subprocess.run(["curl", "-sfL", "--retry", "3", "-o", str(target), url], check=True)
        if hashlib.sha256(target.read_bytes()).hexdigest() != entry["sha256"]:
            target.unlink()
            sys.exit(f"{entry['file']} does not match its pinned checksum")
        out[f"file_{key}"], out[f"version_{key}"] = str(target), entry["version"]
    lines = [f"{k}={v}" for k, v in out.items()]
    print("\n".join(lines))
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")


def jdk_update(root, args):
    pinned = json.loads(JDKS.read_text(encoding="utf-8"))
    changes = []
    for major, entry in pinned["jdks"].items():
        url = f"https://api.adoptium.net/v3/assets/latest/{major}/hotspot?os=linux&architecture=x64&image_type=jdk&vendor=eclipse"
        latest = json.loads(subprocess.check_output(["curl", "-sfL", "--retry", "3", url]))[0]
        pkg, v = latest["binary"]["package"], latest["version"]
        if pkg["checksum"] == entry["sha256"]:
            continue
        new = {"version": f"{v['major']}.{v['minor']}.{v['security']}+{v['build']}", "file": pkg["name"], "sha256": pkg["checksum"], "upstream": pkg["link"]}
        changes.append(f"Java {major}: {entry['file']} -> {new['file']}")
        pinned["jdks"][major] = new
    if changes:
        stem, n = pinned["release"].rsplit(".", 1)
        today = time.gmtime()
        month = f"jdks-{today.tm_year}.{today.tm_mon}"
        pinned["release"] = f"{month}.{int(n) + 1 if stem == month else 1}"
        JDKS.write_text(json.dumps(pinned, indent=2) + "\n", encoding="utf-8")
    for line in changes:
        print(line)


def plan(root, args):
    cfg = config(root)
    mods = modules(root, cfg)
    if not mods:
        sys.exit("no module folders found")
    version = ""
    fallback = "single" in cfg
    if args.mode == "build":
        if args.targets:
            picked = filter_modules(mods, args.targets)
        else:
            files = changed_files(root, args.before, args.sha)
            if files is None:
                picked = mods
            else:
                sub_ = cfg.get("subprojects", [])
                smap = shared_sources_map(root, mods)
                names = set().union(*(modules_for(f, mods, sub_, smap) for f in files)) if files else set()
                picked = [m for m in mods if m["dir"] in names]
    else:
        version = (args.tag or "").removeprefix("v")
        if not re.fullmatch(r"\d{4}\.\d{1,2}\.\d+", version):
            found = {mod_version(root, m["dir"], fallback_root=fallback) for m in mods} - {None}
            if not found:
                sys.exit("no module has a mod_version")
            version = max(found, key=lambda v: [int(x) for x in re.findall(r"\d+", v)])
        picked = [m for m in mods if mod_version(root, m["dir"], fallback_root=fallback) == version]
        if not picked:
            sys.exit(f"no module has mod_version={version}, so there is nothing to release")
        if args.targets:
            picked = filter_modules(picked, args.targets, jar_from=cfg.get("jar_from"))
    out = {"matrix": json.dumps({"include": picked}), "any": "true" if picked else "false", "version": version}
    lines = [f"{k}={v}" for k, v in out.items()]
    print("\n".join(lines))
    rows = ["### Build Plan", "", "| Target | Loader | Minecraft | Java |", "| --- | --- | --- | --- |"]
    for m in picked:
        rows.append(f"| `{m['name']}` | {m['loader']} | {m['mc']} | {m['java']} |")
    if not picked:
        rows.append("| *(none)* | - | - | - |")
    write_summary("\n".join(rows))
    target = os.environ.get("GITHUB_OUTPUT")
    if target:
        with open(target, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")


def selftest(root, args):
    cfg = config(root).get("selftest")
    if not cfg:
        print("this mod declares no self test")
        return
    folder = root / args.dir
    module_info(config(root), args.dir)
    if args.dir in cfg.get("skip", []):
        print(f"self test is switched off for {args.dir} in mod.json")
        return
    cfg = {**cfg, **cfg.get("modules", {}).get(args.dir, {})}
    run = folder / "run"
    run.mkdir(exist_ok=True)
    shutil.rmtree(run / "world", ignore_errors=True)
    (run / "eula.txt").write_text("eula=true\n")
    props = {"online-mode": "false", "level-type": "minecraft\\:flat", "spawn-protection": "0", "max-tick-time": "-1", "server-port": "0"}
    props.update(cfg.get("server_properties", {}))
    (run / "server.properties").write_text("".join(f"{k}={v}\n" for k, v in props.items()))
    for name, content in cfg.get("files", {}).items():
        target = run / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
    for step in cfg.get("before", []):
        subprocess.run([bash(), "-euo", "pipefail", "-c", step], cwd=folder, check=True)
    wrapper = [str(folder / "gradlew.bat")] if os.name == "nt" else [bash(), str(folder / "gradlew")]
    command = wrapper + [cfg.get("task", "runServer"), "--no-daemon"] + cfg.get("args", [])
    env = {**os.environ, **cfg.get("env", {})}
    wanted = cfg.get("pass", "SELFTEST DONE failures=0")
    timeout = int(cfg.get("timeout", 600))
    for attempt in (1, 2):
        passed, timed_out, output = run_until(command, folder, env, wanted, timeout)
        if passed:
            print(f"SELF TEST PASSED {args.dir}")
            read_log(root, args.dir, output, getattr(args, "gates", "report"))
            return
        # ForgeGradle downloads game assets before it starts the game, and Mojang's server sometimes times out.
        flaky = "Failed to get asset" in output or "SocketTimeoutException" in output
        if attempt == 1 and flaky and "SELFTEST" not in output and not timed_out:
            print("a download timed out before the game started, trying once more in 60s", flush=True)
            time.sleep(60)
            continue
        if timed_out:
            sys.exit(f"self test for {args.dir} did not print '{wanted}' within {timeout}s")
        sys.exit(f"self test for {args.dir} ended without printing '{wanted}'")


def read_log(root, module, output, mode):
    """A passing self test only says its own checks passed; the log may still hold broken recipes, failed mixins or deprecations."""
    import log_gate
    found = log_gate.gate([output], root)
    lines = log_gate.describe(found)
    print(f"\nLOG GATE {module}: {len(found)} problem(s) nobody has explained")
    print("\n".join(lines))
    if found:
        shown = "\n".join(lines[:60]) + ("\n..." if len(lines) > 60 else "")
        write_summary(f"### Log of {module}: {len(found)} problem(s)\n```\n{shown}\n```")
        if mode == "block":
            sys.exit(f"the log of {module} is not clean")
        print("report only: this does not fail the build yet")


def run_until(command, folder, env, wanted, timeout, drain=5):
    """Runs the command until it prints the pass line, a failing SELFTEST DONE, exits or times out.
    Nothing is printed after it returns: a thread that prints while Python shuts down aborts the whole job."""
    windows = os.name == "nt"
    proc = subprocess.Popen(command, cwd=folder, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                            text=True, errors="replace", start_new_session=not windows)
    finished = threading.Event()
    lines = []
    passed = []
    printing = threading.Lock()
    closed = False

    def pump():
        for line in proc.stdout:
            with printing:
                if closed:
                    return
                print(line, end="", flush=True)
                lines.append(line)
            if wanted in line:
                passed.append(line)
                finished.set()
            elif "SELFTEST DONE" in line:
                finished.set()
        finished.set()

    reader = threading.Thread(target=pump, daemon=True)
    reader.start()
    timed_out = not finished.wait(timeout)
    if proc.poll() is None:
        if windows:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
        else:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except ProcessLookupError:
                pass
    reader.join(drain)  # a process that outlived the kill can keep the pipe open, so do not wait for it forever
    with printing:
        closed = True
    return bool(passed), timed_out, "".join(lines)


def strip_jar(cfg, jar):
    """Removes the entries matching mod.json's strip_from_jar (self-test classes that have to live in the main source set)."""
    pattern = cfg.get("strip_from_jar")
    if not pattern:
        return
    tmp = jar.with_suffix(".stripping")
    removed = 0
    with zipfile.ZipFile(jar) as src, zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as out:
        for info in src.infolist():
            if re.search(pattern, info.filename):
                removed += 1
                continue
            out.writestr(info, src.read(info))
    tmp.replace(jar)
    print(f"stripped {removed} entries from {jar.name}")


def check_contents(cfg, jar):
    with zipfile.ZipFile(jar) as z:
        bad = [n for n in z.namelist() if re.search(cfg.get("forbidden_in_jar", r"/dev/|SelfTest|ShotTour"), n)]
    if bad:
        sys.exit(f"{jar.name} contains development files: {bad[:5]}")


def collect(root, args):
    cfg = config(root)
    version = mod_version(root, args.dir, fallback_root="single" in cfg)
    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    if "single" in cfg:
        if args.dir != ".":
            loader, mc = module_info(cfg, args.dir)
            pattern = re.compile(rf"-{re.escape(loader)}-{re.escape(mc)}-{re.escape(version)}\.jar$")
            found = [j for j in sorted(root.glob(cfg["single"].get("jars", "build/release/*.jar"))) if pattern.search(j.name)]
            if len(found) != 1:
                sys.exit(f"expected one release jar for {loader}-{mc} at version {version}, found {[p.name for p in found]}")
            target = out / f"{cfg['id']}-{loader}-mc{mc}-{version}.jar"
            shutil.copy(found[0], target)
            strip_jar(cfg, target)
            check_contents(cfg, target)
            print(target)
            shell(cfg.get("after_collect", []), root, {**module_env(cfg, args.dir), "JAR": target.as_posix(), "VERSION": version})
            return
        pattern = re.compile(rf"-(fabric|neoforge|forge)-(\d+(?:\.\d+)+)-{re.escape(version)}\.jar$")
        found = sorted(root.glob(cfg["single"].get("jars", "build/release/*.jar")))
        if not found:
            sys.exit("the build produced no release jars")
        for jar in found:
            m = pattern.search(jar.name)
            if not m:
                sys.exit(f"{jar.name} is not named <name>-<loader>-<minecraft>-{version}.jar")
            target = out / f"{cfg['id']}-{m.group(1)}-mc{m.group(2)}-{version}.jar"
            shutil.copy(jar, target)
            strip_jar(cfg, target)
            check_contents(cfg, target)
            print(target)
        return
    libs = root / args.dir / "build" / "libs"
    skip = re.compile(r"-(sources|dev|api|javadoc|slim|dev-shadow)\.jar$|-api-")
    jars = [p for p in libs.glob("*.jar") if not skip.search(p.name) and version in p.name]
    suffix = cfg.get("jar_suffix", {}).get(args.dir)
    if suffix:
        jars = [p for p in jars if p.name.endswith(suffix)]
    elif len(jars) > 1:  # some builds also make a fat "-all" jar; the plain one ships
        jars = [p for p in jars if not p.name.endswith("-all.jar")] or jars
    if len(jars) != 1:
        sys.exit(f"expected one shippable jar at version {version} in {libs}, found {[p.name for p in jars]}")
    name = module_jar_name(cfg, args.dir, version)
    target = out / name
    shutil.copy(jars[0], target)
    strip_jar(cfg, target)
    check_contents(cfg, target)
    print(target)
    if isinstance(cfg.get("maven_api"), dict):
        non_api = re.compile(r"-(sources|dev|javadoc|slim|dev-shadow)\.jar$")
        api = [p for p in libs.glob("*.jar")
               if (p.name.endswith("-api.jar") or "-api-" in p.name)
               and not non_api.search(p.name) and version in p.name]
        if len(api) != 1:
            sys.exit(f"expected one API jar at version {version} in {libs}, found {[p.name for p in api]}")
        api_out = out.parent / (out.name + "-api")
        api_out.mkdir(exist_ok=True)
        shutil.copy(api[0], api_out / name)
        api_sources = [p for p in libs.glob("*.jar")
                       if version in p.name and (p.name.endswith("-api-sources.jar") or ("-api-" in p.name and p.name.endswith("-sources.jar")))]
        if len(api_sources) == 1:
            api_src_out = out.parent / (out.name + "-api-sources")
            api_src_out.mkdir(exist_ok=True)
            shutil.copy(api_sources[0], api_src_out / name)
        api_javadoc = [p for p in libs.glob("*.jar")
                       if version in p.name and (p.name.endswith("-api-javadoc.jar") or ("-api-" in p.name and p.name.endswith("-javadoc.jar")))]
        if len(api_javadoc) == 1:
            api_jd_out = out.parent / (out.name + "-api-javadoc")
            api_jd_out.mkdir(exist_ok=True)
            shutil.copy(api_javadoc[0], api_jd_out / name)
    if cfg.get("maven_sources") is True:
        sources = [p for p in libs.glob("*-sources.jar")
                   if version in p.name and not p.name.endswith("-api-sources.jar") and "-api-" not in p.name]
        if len(sources) == 1:
            sources_out = out.parent / (out.name + "-sources")
            sources_out.mkdir(exist_ok=True)
            shutil.copy(sources[0], sources_out / name)
        elif len(sources) > 1:
            sys.exit(f"expected at most one sources jar at version {version} in {libs}, found {[p.name for p in sources]}")
    if cfg.get("maven_javadoc", True) is not False:
        javadocs = [p for p in libs.glob("*-javadoc.jar")
                    if version in p.name and not p.name.endswith("-api-javadoc.jar") and "-api-" not in p.name]
        if len(javadocs) == 1:
            jd_out = out.parent / (out.name + "-javadoc")
            jd_out.mkdir(exist_ok=True)
            shutil.copy(javadocs[0], jd_out / name)
    shell(cfg.get("after_collect", []), root, {**module_env(cfg, args.dir), "JAR": target.as_posix(), "VERSION": version})


def module_jar_name(cfg, module, version):
    loader, mc = module_info(cfg, module)
    return f"{cfg['id']}-{loader}-mc{mc}-{version}.jar"


def notes(root, args):
    version = args.version
    text = ""
    own = root / "curseforge" / f"CHANGELOG_{version}.md"
    log = root / "CHANGELOG.md"
    if own.is_file():
        text = re.sub(r"\A## .*\n", "", own.read_text(encoding="utf-8")).strip()
    elif log.is_file():
        m = re.search(rf"^##\s+v?{re.escape(version)}\b[^\n]*\n(.*?)(?=^## |\Z)", log.read_text(encoding="utf-8"), re.S | re.M)
        text = m.group(1).strip() if m else ""
    if not text:
        def git(*a):
            return subprocess.run(["git", *a], cwd=root, capture_output=True, text=True)
        prev = git("describe", "--tags", "--abbrev=0", "--match", "v20*", "--match", "20*", "--exclude", f"v{version}", "--exclude", version, "HEAD^")
        span = [f"{prev.stdout.strip()}..HEAD"] if prev.returncode == 0 else ["-n", "20"]
        text = "Changes:\n" + git("log", "--no-merges", "--pretty=format:- %s", *span).stdout
    Path(args.out).write_text(text + "\n", encoding="utf-8")
    print(text)


def request(url, data=None, headers=None):
    token = os.environ.get("CURSEFORGE_TOKEN", "")
    if not token:
        sys.exit("CURSEFORGE_TOKEN is not set")
    req = urllib.request.Request(url, data=data, headers={"X-Api-Token": token, **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=120) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        sys.exit(f"CurseForge answered {error.code} for {url}: {error.read().decode('utf-8', 'replace')[:500]}")


def minecraft_versions(game_versions, version_types):
    """CurseForge has other products' versions under the same names (26.4), so a version number must be of a Minecraft type."""
    types = {t["id"] for t in version_types if t["slug"].startswith("minecraft-")}
    return [v for v in game_versions if not re.fullmatch(r"\d+(?:\.\d+)+", v["name"]) or v["gameVersionTypeID"] in types]


def upload_plan(cfg, jars, version, game_versions):
    def resolve(name):
        for v in game_versions:
            if v["name"] == name:
                return v["id"]
        sys.exit(f"CurseForge has no game version named '{name}'")

    pattern = re.compile(rf"^{re.escape(cfg['id'])}-(fabric|forge|neoforge)-mc(\d+(?:\.\d+)+)-{re.escape(version)}\.jar$")
    cf = cfg.get("curseforge", {})
    result = []
    by_hash = {}
    for jar in sorted(jars):
        m = pattern.match(jar.name)
        if not m:
            sys.exit(f"{jar.name} is not named {cfg['id']}-<loader>-mc<minecraft>-{version}.jar")
        loader, mc = m.groups()
        java = f"Java {default_java(mc)}"
        extra = [LOADERS[x] for x in cf.get("also_loaders", {}).get(f"{loader}-{mc}", [])]
        ids = [resolve(mc), *map(resolve, ALSO_MINECRAFT.get(mc, [])), resolve(LOADERS[loader]), *map(resolve, extra), resolve("Client"), resolve("Server")]
        ids += [v["id"] for v in game_versions if v["name"] == java][:1]
        slugs = list(dict.fromkeys(cf.get("requires", []) + cf.get("requires_by_loader", {}).get(loader, [])
                                   + cf.get("requires_by_build", {}).get(f"{loader}-{mc}", [])))
        optional = cf.get("optional_by_build", {}).get(f"{loader}-{mc}", [])
        label = f"{' and '.join([LOADERS[loader], *extra])} {mc}"
        meta = {"displayName": f"{cfg['name']} {version} ({label})", "gameVersions": ids, "changelogType": "markdown"}
        relations = [{"slug": s, "type": "requiredDependency"} for s in slugs] + [{"slug": s, "type": "optionalDependency"} for s in optional]
        if relations:
            meta["relations"] = {"projects": relations}
        digest = hashlib.sha256(jar.read_bytes()).hexdigest() if jar.is_file() else None
        dedupe_key = (loader, digest) if digest else None
        if dedupe_key and dedupe_key in by_hash:
            kept_jar, kept_meta, labels = by_hash[dedupe_key]
            kept_meta["gameVersions"] = list(dict.fromkeys(kept_meta["gameVersions"] + ids))
            if label not in labels:
                labels.append(label)
                kept_meta["displayName"] = f"{cfg['name']} {version} ({', '.join(labels)})"
            if relations:
                existing_rels = {r["slug"]: r["type"] for r in kept_meta.get("relations", {}).get("projects", [])}
                for r in relations:
                    if existing_rels.get(r["slug"]) != "requiredDependency":
                        existing_rels[r["slug"]] = r["type"]
                kept_meta["relations"] = {"projects": [{"slug": s, "type": t} for s, t in existing_rels.items()]}
            print(f"deduped {jar.name} into {kept_jar.name} (identical sha256 {digest[:12]})")
            continue
        if dedupe_key:
            by_hash[dedupe_key] = (jar, meta, [label])
        result.append((jar, meta))
    if not result:
        sys.exit("there are no jars to upload")
    return result


def release_jar_names(root, cfg, version, targets=""):
    """The jar names this version releases, or None for a legacy single-build mod whose names are only known after the build."""
    mods = modules(root, cfg)
    if "single" in cfg and all(m["dir"] == "." for m in mods):
        return None
    fallback = "single" in cfg
    picked = [m for m in mods if mod_version(root, m["dir"], fallback_root=fallback) == version]
    if not picked:
        sys.exit(f"no module has mod_version={version}")
    if targets:
        picked = filter_modules(picked, targets, jar_from=cfg.get("jar_from"))
    return sorted(module_jar_name(cfg, m["dir"], version) for m in picked)


def preflight(root, args):
    cfg = config(root)
    names = release_jar_names(root, cfg, args.version, targets=args.targets)
    if names is None:
        print("preflight: a single-build mod's jars are only known after its build")
        return
    if not int(cfg.get("curseforge", {}).get("project_id") or 0):
        print("preflight: this mod has no CurseForge project id yet")
        return
    known = minecraft_versions(request(f"{API}/game/versions"), request(f"{API}/game/version-types"))
    for jar, meta in upload_plan(cfg, [Path(n) for n in names], args.version, known):
        print(f"{meta['displayName']}: {jar.name} ids {meta['gameVersions']} {meta.get('relations', '')}")


def verify(root, args):
    expected = release_jar_names(root, config(root), args.version, targets=args.targets)
    jars_dir = Path(args.jars)
    found = sorted(p.name for p in jars_dir.glob("*.jar"))
    if args.prune and args.targets and expected is not None:
        missing = sorted(set(expected) - set(found))
        if missing:
            sys.exit(f"the jars are not the ones {args.version} releases; missing {missing}, unexpected []")
        for p in list(jars_dir.glob("*.jar")):
            if p.name not in expected:
                p.unlink()
                print(f"pruned unselected jar {p.name}")
        found = sorted(p.name for p in jars_dir.glob("*.jar"))
    if not found or expected is not None and found != expected:
        missing = sorted(set(expected or []) - set(found))
        extra = sorted(set(found) - set(expected or []))
        sys.exit(f"the jars are not the ones {args.version} releases; missing {missing}, unexpected {extra}")
    print(f"{len(found)} jars, as expected for {args.version}")


RECORD = re.compile(r"<!-- curseforge-uploaded: (\S+) (\S+) -->")


def gh(*args, text=None):
    return subprocess.run(["gh", *args], input=text, capture_output=True, text=True, encoding="utf-8")


class Record:
    """Which jars of a release are already on CurseForge, kept as invisible comments in the GitHub release's notes."""

    def __init__(self, tag):
        self.tag, self.body, self.done = tag, None, {}
        if not tag:
            return
        found = gh("release", "view", tag, "--json", "body", "--jq", ".body")
        if found.returncode == 0:
            self.body = found.stdout.rstrip("\n")
            self.done = dict(RECORD.findall(self.body))
        elif "release not found" in found.stderr.lower():
            print(f"::warning::there is no GitHub release {tag}, so uploads cannot be recorded for a rerun")
        else:
            sys.exit(f"could not read what is already uploaded from release {tag}: {found.stderr.strip()}")

    def add(self, name, file_id):
        if self.body is None:
            return
        self.body += f"\n<!-- curseforge-uploaded: {name} {file_id} -->"
        saved = gh("release", "edit", self.tag, "--notes-file", "-", text=self.body + "\n")
        if saved.returncode != 0:
            sys.exit(f"{name} IS on CurseForge as file {file_id}, but recording that on release {self.tag} failed. "
                     f"Add the line '<!-- curseforge-uploaded: {name} {file_id} -->' to its notes before running again. {saved.stderr.strip()}")


def multipart(metadata, jar):
    boundary = uuid.uuid4().hex
    body = (f'--{boundary}\r\nContent-Disposition: form-data; name="metadata"\r\nContent-Type: application/json\r\n\r\n{metadata}\r\n'
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{jar.name}"\r\nContent-Type: application/java-archive\r\n\r\n').encode("utf-8")
    body += jar.read_bytes() + f"\r\n--{boundary}--\r\n".encode("utf-8")
    return body, f"multipart/form-data; boundary={boundary}"


def apply_jar_from(cfg, jars, version):
    """One module ships another module's jar (NeoForge 1.20.1 ships the Forge 1.20.1 jar, the one that loads in a real game).
    The release workflow runs this before anything is published; maven and publish run it too. Running it twice changes nothing."""
    for target, source in cfg.get("jar_from", {}).items():
        src = Path(jars) / module_jar_name(cfg, source, version)
        dst = Path(jars) / module_jar_name(cfg, target, version)
        if dst.is_file():
            if not src.is_file():
                sys.exit(f"{target} ships {source}'s jar, so both must be released together at {version}")
            shutil.copy(src, dst)
            print(f"{dst.name} is a copy of {src.name}")


def jar_from(root, args):
    apply_jar_from(config(root), args.jars, args.version)


def resolve_release_tag(version, explicit_tag=""):
    if explicit_tag:
        return explicit_tag
    for candidate in (f"v{version}", version):
        if gh("release", "view", candidate, "--json", "tagName").returncode == 0:
            return candidate
    return f"v{version}"


def resolve_release_type(requested, tag):
    """Determine the effective release type ('alpha', 'beta', or 'release').

    When requested is 'auto' (or empty), the very first release for a repository
    (no other GitHub releases exist) ships as 'beta' (GitHub prerelease), and every
    subsequent release ships as 'release' (GitHub Latest).
    """
    req = (requested or "auto").strip().lower()
    if req in ("alpha", "beta", "release"):
        return req
    out = gh("release", "list", "--limit", "5", "--json", "tagName")
    if out.returncode != 0:
        return "beta"
    try:
        items = json.loads(out.stdout or "[]")
    except ValueError:
        return "beta"
    prior = [r for r in items if isinstance(r, dict) and r.get("tagName") and r.get("tagName") != tag]
    return "release" if prior else "beta"


def github_release(root, args):
    cfg = config(root)
    tag = resolve_release_tag(args.version, args.tag)
    effective_type = resolve_release_type(getattr(args, "release_type", "auto"), tag)
    jars = sorted(Path(args.jars).glob("*.jar"))
    if not jars:
        sys.exit("there are no jars for the GitHub release")
    view = gh("release", "view", tag, "--json", "assets")
    statuses = []
    if view.returncode != 0:
        if "release not found" not in view.stderr.lower():
            sys.exit(f"could not read GitHub release {tag}: {view.stderr.strip()}")
        flag = "--latest" if effective_type == "release" else "--prerelease"
        created = gh("release", "create", tag, *[str(j) for j in jars], "--title", f"{cfg['name']} {args.version}", "--notes-file", args.notes, flag)
        if created.returncode != 0:
            sys.exit(f"could not create GitHub release {tag}: {created.stderr.strip()}")
        label = "created (latest)" if flag == "--latest" else "created (prerelease)"
        for j in jars:
            print(f"{label} {tag}: {j.name}")
            statuses.append((j.name, f"{j.stat().st_size // 1024} KiB", label))
    else:
        existing = {a["name"] for a in json.loads(view.stdout).get("assets", [])}
        if args.clobber:
            up = gh("release", "upload", tag, *[str(j) for j in jars], "--clobber")
            if up.returncode != 0:
                sys.exit(f"could not upload jars to GitHub release {tag}: {up.stderr.strip()}")
            for j in jars:
                st = "replaced" if j.name in existing else "uploaded"
                print(f"{st} {tag}: {j.name}")
                statuses.append((j.name, f"{j.stat().st_size // 1024} KiB", st))
        else:
            missing = [j for j in jars if j.name not in existing]
            if missing:
                up = gh("release", "upload", tag, *[str(j) for j in missing])
                if up.returncode != 0:
                    sys.exit(f"could not upload missing jars to GitHub release {tag}: {up.stderr.strip()}")
            missing_names = {j.name for j in missing}
            for j in jars:
                st = "uploaded" if j.name in missing_names else "already uploaded (kept)"
                print(f"{st} {tag}: {j.name}")
                statuses.append((j.name, f"{j.stat().st_size // 1024} KiB", st))
    rows = [f"### GitHub Release (`{tag}`)", "", "| Jar | Size | Status |", "| --- | --- | --- |"]
    for name, size, st in statuses:
        rows.append(f"| `{name}` | {size} | {st} |")
    write_summary("\n".join(rows))
    out_file = os.environ.get("GITHUB_OUTPUT")
    if out_file:
        with open(out_file, "a", encoding="utf-8") as fh:
            fh.write(f"tag={tag}\n")
            fh.write(f"release_type={effective_type}\n")


def publish(root, args):
    cfg = config(root)
    project = int(cfg.get("curseforge", {}).get("project_id") or 0)
    if args.dry_run and not project and not os.environ.get("CURSEFORGE_TOKEN"):
        print("dry run: this mod has no CurseForge project id or token yet, nothing to check")
        return
    if not project and not args.dry_run:
        sys.exit("curseforge.project_id is not set in .github/mod.json")
    apply_jar_from(cfg, args.jars, args.version)
    known = minecraft_versions(request(f"{API}/game/versions"), request(f"{API}/game/version-types"))
    items = upload_plan(cfg, list(Path(args.jars).glob("*.jar")), args.version, known)
    # files that got through before an upload run failed, so that running it again does not upload them twice
    listed = set(cfg.get("curseforge", {}).get("already_uploaded", {}).get(args.version, []))
    record = Record(args.record)
    done = listed | set(record.done)
    summary_rows = []
    for jar, meta in items:
        if jar.name in record.done:
            print(f"skipping {jar.name}: already uploaded as file id {record.done[jar.name]}")
            summary_rows.append((jar.name, meta["displayName"], f"skipped (file id {record.done[jar.name]})"))
        elif jar.name in listed:
            print(f"skipping {jar.name}: listed in already_uploaded")
            summary_rows.append((jar.name, meta["displayName"], "skipped (already_uploaded)"))
    items = [(jar, meta) for jar, meta in items if jar.name not in done]
    changelog = Path(args.changelog).read_text(encoding="utf-8")
    effective_type = resolve_release_type(args.release_type, args.record or f"v{args.version}")
    for jar, meta in items:
        meta.update(changelog=changelog, releaseType=effective_type)
        print(f"{meta['displayName']}: {jar.name} ({jar.stat().st_size // 1024} KiB) ids {meta['gameVersions']} {meta.get('relations', '')} {effective_type}")
    if args.dry_run:
        for jar, meta in items:
            summary_rows.append((jar.name, meta["displayName"], "dry run"))
        table = ["### CurseForge Publish", "", "| Jar | Display Name | Status |", "| --- | --- | --- |"]
        table.extend(f"| `{n}` | {d} | {s} |" for n, d, s in summary_rows)
        write_summary("\n".join(table))
        print(f"dry run: nothing uploaded (project {project or 'not set'})")
        return
    def upload(jar, meta):
        body, content_type = multipart(json.dumps(meta), jar)
        return request(f"{API}/projects/{project}/upload-file", data=body, headers={"Content-Type": content_type})

    for jar, meta in items:
        relations = meta.get("relations", {}).get("projects", [])
        required = [r for r in relations if r["type"] == "requiredDependency"]
        try:
            result = upload(jar, meta)
        except SystemExit as error:
            if len(required) == len(relations) or "answered 400" not in str(error):
                raise
            print(f"CurseForge refused an optional relation ({error}); uploading without the optional ones")
            meta.pop("relations")
            if required:
                meta["relations"] = {"projects": required}
            result = upload(jar, meta)
        print(f"uploaded {jar.name} as file id {result.get('id')}", flush=True)
        summary_rows.append((jar.name, meta["displayName"], f"uploaded (file id {result.get('id')})"))
        record.add(jar.name, result.get("id"))
    table = ["### CurseForge Publish", "", "| Jar | Display Name | Status |", "| --- | --- | --- |"]
    table.extend(f"| `{n}` | {d} | {s} |" for n, d, s in summary_rows)
    write_summary("\n".join(table))


def maven_dependencies(cfg, build_file):
    """The libraries named in "maven_dependencies" that this module bundles, at the version its build.gradle includes."""
    wanted = cfg.get("maven_dependencies", [])
    if not wanted or not build_file.is_file():
        return []
    text = build_file.read_text(encoding="utf-8")
    found = []
    for library in wanted:
        m = re.search(rf"""^\s*include[\s(]+["']{re.escape(library)}:([^"':]+)["']""", text, re.MULTILINE)
        if m:
            found.append((*library.split(":"), m.group(1)))
    return found


def maven_files(artifact, version, jar, sources=None, javadoc=None, dependencies=()):
    name = f"{artifact}-{version}"
    listed = "".join(f"    <dependency>\n      <groupId>{g}</groupId>\n      <artifactId>{a}</artifactId>\n"
                     f"      <version>{v}</version>\n      <scope>compile</scope>\n    </dependency>\n" for g, a, v in dependencies)
    if listed:
        listed = f"  <dependencies>\n{listed}  </dependencies>\n"
    pom = ('<?xml version="1.0" encoding="UTF-8"?>\n<project xmlns="http://maven.apache.org/POM/4.0.0">\n'
           '  <modelVersion>4.0.0</modelVersion>\n  <groupId>com.itmecasey</groupId>\n'
           f'  <artifactId>{artifact}</artifactId>\n  <version>{version}</version>\n{listed}</project>\n').encode()
    files = {}
    entries = [("jar", jar), ("pom", pom)]
    if sources is not None:
        entries.append(("sources.jar", sources))
    if javadoc is not None:
        entries.append(("javadoc.jar", javadoc))
    for ext, data in entries:
        suffix = f"-{ext}" if ext in ("sources.jar", "javadoc.jar") else f".{ext}"
        files[f"{name}{suffix}"] = data
        files[f"{name}{suffix}.sha1"] = hashlib.sha1(data).hexdigest().encode()
        files[f"{name}{suffix}.md5"] = hashlib.md5(data).hexdigest().encode()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for filename, data in files.items():
            info = tarfile.TarInfo(filename)
            info.size, info.mode = len(data), 0o644
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def ssh(command, data=None):
    cmd = ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes"]
    if os.environ.get("MAVEN_SSH_KEY_FILE"):
        cmd += ["-i", os.environ["MAVEN_SSH_KEY_FILE"], "-o", "IdentitiesOnly=yes"]
    return subprocess.run(cmd + [os.environ["MAVEN_SSH_TARGET"], command], input=data, capture_output=True, timeout=600)


def maven_artifacts(cfg):
    if cfg.get("maven") is False:
        return []
    arts = [cfg.get("maven", {}).get("artifact", cfg["id"])]
    if isinstance(cfg.get("maven_api"), dict):
        arts.append(cfg["maven_api"]["artifact"])
    return arts


def maven_preflight(root, args):
    cfg = config(root)
    arts = maven_artifacts(cfg)
    if not arts:
        print("Maven upload is switched off in mod.json")
        return
    if not args.dry_run and (not os.environ.get("MAVEN_SSH_TARGET") or not os.environ.get("MAVEN_SSH_KEY_FILE")):
        sys.exit('MAVEN_SSH_* secrets are not set; set them on the repository or set "maven": false in .github/mod.json')
    if args.dry_run:
        print("dry run: would check Maven allowlist for " + ", ".join(arts))
        return
    for art in arts:
        out = ssh(f"exists {art} 0.0-neoforge-2000.1.1")
        if out.returncode != 0:
            sys.exit(f"Maven preflight failed for {art} (run `ssh itmecasey-droplet imc-maven-allow {art}`): {out.stderr.decode(errors='replace')[:300]}")
        print(f"Maven preflight ok: {art}")


def maven(root, args):
    cfg = config(root)
    if cfg.get("maven") is False:
        print("Maven upload is switched off in mod.json")
        return
    api = cfg["maven_api"] if args.api else None
    if not api:
        apply_jar_from(cfg, args.jars, args.version)
    artifact = api["artifact"] if api else cfg.get("maven", {}).get("artifact", cfg["id"])
    pattern = re.compile(rf"^{re.escape(cfg['id'])}-(fabric|forge|neoforge)-mc(\d+(?:\.\d+)+)-{re.escape(args.version)}\.jar$")
    jars = sorted(Path(args.jars).glob("*.jar"))
    if not jars:
        sys.exit("there are no jars to put on the Maven")
    summary_rows = []
    for jar in jars:
        m = pattern.match(jar.name)
        if not m:
            sys.exit(f"{jar.name} is not named {cfg['id']}-<loader>-mc<minecraft>-{args.version}.jar")
        version = f"{m.group(2)}-{m.group(1)}-{args.version}"
        coord = f"com.itmecasey:{artifact}:{version}"
        if api:
            with zipfile.ZipFile(jar) as z:
                outside = [n for n in z.namelist() if n.endswith(".class") and not n.startswith(api["package"])]
            if outside:
                sys.exit(f"{artifact} must only hold classes under {api['package']}, found {outside[:3]}")
        print(coord)
        if args.dry_run:
            summary_rows.append((jar.name, coord, "dry run"))
            continue
        out = ssh(f"exists {artifact} {version}")
        if out.returncode != 0:
            sys.exit(f"the Maven server refused {artifact}: {out.stderr.decode(errors='replace')[:300]}")
        if out.stdout.decode().strip() == "yes":
            print("  already on the server, left as it is")
            summary_rows.append((jar.name, coord, "already on server (kept)"))
            continue
        sources_bytes = None
        javadoc_bytes = None
        base_dir = Path(args.jars)
        if api:
            api_src_path = base_dir.parent / (base_dir.name + "-sources") / jar.name
            if api_src_path.is_file():
                with zipfile.ZipFile(api_src_path) as z:
                    outside_src = [n for n in z.namelist() if n.endswith(".java") and not n.startswith(api["package"])]
                if outside_src:
                    sys.exit(f"{artifact} sources jar must only hold .java files under {api['package']}, found {outside_src[:3]}")
                sources_bytes = api_src_path.read_bytes()
            api_jd_path = base_dir.parent / (base_dir.name + "-javadoc") / jar.name
            if api_jd_path.is_file():
                javadoc_bytes = api_jd_path.read_bytes()
        else:
            if cfg.get("maven_sources") is True:
                sources_path = base_dir.parent / (base_dir.name + "-sources") / jar.name
                if sources_path.is_file():
                    sources_bytes = sources_path.read_bytes()
            if cfg.get("maven_javadoc", True) is not False:
                javadoc_path = base_dir.parent / (base_dir.name + "-javadoc") / jar.name
                if javadoc_path.is_file():
                    javadoc_bytes = javadoc_path.read_bytes()
        dependencies = [] if api else maven_dependencies(cfg, root / f"{m.group(1)}-{m.group(2)}" / "build.gradle")
        done = ssh(f"put {artifact} {version}", maven_files(artifact, version, jar.read_bytes(), sources_bytes, javadoc_bytes, dependencies))
        if done.returncode != 0:
            sys.exit(f"  upload failed: {done.stderr.decode(errors='replace')[:300]}")
        print("  uploaded")
        summary_rows.append((jar.name, coord, "uploaded"))
    heading = "### Maven API Publish" if api else "### Maven Publish"
    table = [heading, "", "| Jar | Coordinate | Status |", "| --- | --- | --- |"]
    table.extend(f"| `{n}` | `{c}` | {s} |" for n, c, s in summary_rows)
    write_summary("\n".join(table))
    if args.dry_run:
        print("dry run: nothing put on the Maven")


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", type=Path, default=Path.cwd())
    sub = ap.add_subparsers(dest="command", required=True)
    p = sub.add_parser("plan")
    p.add_argument("mode", choices=["build", "release"])
    p.add_argument("--before", default="")
    p.add_argument("--sha", default="HEAD")
    p.add_argument("--tag", default="")
    p.add_argument("--targets", default="")
    sub.add_parser("check")
    p = sub.add_parser("build")
    p.add_argument("dir")
    p = sub.add_parser("notes")
    p.add_argument("--version", required=True)
    p.add_argument("--out", required=True)
    p = sub.add_parser("prebuild")
    p.add_argument("dir")
    p = sub.add_parser("selftest")
    p.add_argument("dir")
    p.add_argument("--gates", choices=["report", "block"], default="report")
    p = sub.add_parser("jdks")
    p.add_argument("dir")
    p.add_argument("cache")
    sub.add_parser("jdk-update")
    p = sub.add_parser("collect")
    p.add_argument("dir")
    p.add_argument("out")
    p = sub.add_parser("github-release")
    p.add_argument("jars")
    p.add_argument("--version", required=True)
    p.add_argument("--notes", required=True)
    p.add_argument("--tag", default="")
    p.add_argument("--release-type", default="auto", choices=["auto", "alpha", "beta", "release"])
    p.add_argument("--clobber", action="store_true")
    p = sub.add_parser("maven-preflight")
    p.add_argument("--dry-run", action="store_true")
    p = sub.add_parser("maven")
    p.add_argument("jars")
    p.add_argument("--version", required=True)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--api", action="store_true", help="upload the API jars under maven_api.artifact")
    p = sub.add_parser("preflight")
    p.add_argument("--version", required=True)
    p.add_argument("--targets", default="")
    p = sub.add_parser("verify")
    p.add_argument("jars")
    p.add_argument("--version", required=True)
    p.add_argument("--targets", default="")
    p.add_argument("--prune", action="store_true")
    p = sub.add_parser("left-out")
    p.add_argument("--version", required=True)
    p.add_argument("--block", action="store_true")
    p = sub.add_parser("jar-from")
    p.add_argument("jars")
    p.add_argument("--version", required=True)
    p = sub.add_parser("publish")
    p.add_argument("--record", default="", help="GitHub release tag that remembers which jars are already uploaded")
    p.add_argument("jars")
    p.add_argument("--version", required=True)
    p.add_argument("--changelog", required=True)
    p.add_argument("--release-type", default="auto", choices=["auto", "alpha", "beta", "release"])
    p.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    {"build": build, "notes": notes, "check": check, "prebuild": prebuild, "plan": plan, "left-out": left_out_command, "selftest": selftest, "jdks": jdks, "jdk-update": jdk_update, "collect": collect, "github-release": github_release, "maven-preflight": maven_preflight, "maven": maven, "publish": publish, "jar-from": jar_from, "preflight": preflight, "verify": verify}[args.command](args.root.resolve(), args)


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Shared CI logic for ItMeCasey Studios mods. Standard library only.

A mod describes itself in .github/mod.json (see README.md). Modules are the top-level folders named <loader>-<minecraft>
that hold a gradle.properties, so a new port is picked up without touching CI.

  modci.py plan build --before SHA --sha SHA     modules whose code changed
  modci.py plan release --tag v2026.12.1         modules whose own mod_version equals the tag
  modci.py selftest DIR                          boot the module's headless self test
  modci.py jdks DIR CACHE                        fetch the pinned JDKs a module needs (gradle/jdks.json) and report their paths
  modci.py jdk-update                            rewrite gradle/jdks.json if Temurin has newer builds; prints what changed
  modci.py collect DIR OUT                       copy the module's shippable jar to OUT under its release name
  modci.py maven JARS --version V [--dry-run]    put the release jars on our private Maven as com.itmecasey:<id>:<mc>-<loader>-<V>
  modci.py publish JARS --version V --changelog FILE [--release-type beta] [--dry-run]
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

LOADERS = {"fabric": "Fabric", "forge": "Forge", "neoforge": "NeoForge"}
MODULE_NAME = re.compile(r"^(fabric|forge|neoforge)-(\d+(?:\.\d+)+)$")
VERSION_DIR = re.compile(r"^version-(\d+(?:\.\d+)*)$")
NO_BUILD_TOP = {"art", "branding", "curseforge", "dist", "docs", "gallery", "licenses", "release", "wiki", ".claude", ".vscode", ".idea"}
NO_BUILD_GITHUB = ("workflows/", "ISSUE_TEMPLATE/", "scripts/", "mod.json")
NO_BUILD_FILES = {".gitignore", ".gitattributes", "LICENSE", ".mod-flow.json"}
MODULE_NOISE = {"build", "run", "runs", "run-data", ".gradle", "logs", "crash-reports"}
API = "https://minecraft.curseforge.com/api"


def config(root):
    path = root / ".github" / "mod.json"
    if not path.is_file():
        sys.exit(f"{path} is missing")
    return json.loads(path.read_text(encoding="utf-8"))


def default_java(mc):
    if mc.startswith("1."):
        parts = [int(x) for x in mc.split(".")]
        return 17 if parts < [1, 20, 5] else 21
    return 25


def modules(root, cfg):
    found = []
    for child in sorted(root.iterdir()):
        m = MODULE_NAME.match(child.name)
        if m and (child / "gradle.properties").is_file():
            loader, mc = m.groups()
            java = cfg.get("java", {}).get(child.name, default_java(mc))
            found.append({"dir": child.name, "loader": loader, "mc": mc, "java": java})
    return found


def modules_for(path, mods):
    """Names of the modules a changed path can affect. Anything not understood affects all of them."""
    everything = {m["dir"] for m in mods}
    parts = path.replace("\\", "/").split("/")
    top = parts[0]
    if top in everything:
        return set() if len(parts) > 1 and parts[1] in MODULE_NOISE else {top}
    if MODULE_NAME.match(top):
        return set()  # a module that was deleted
    v = VERSION_DIR.match(top)
    if v:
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


def mod_version(root, module):
    text = (root / module / "gradle.properties").read_text(encoding="utf-8")
    m = re.search(r"^mod_version\s*=\s*(\S+)", text, re.M)
    return m.group(1) if m else None


def check(root, args):
    for step in config(root).get("checks", []):
        print(f"+ {step}", flush=True)
        subprocess.run(["bash", "-euo", "pipefail", "-c", step], cwd=root, check=True)


def prebuild(root, args):
    loader, mc = MODULE_NAME.match(args.dir).groups()
    env = {**os.environ, "MODULE": args.dir, "LOADER": loader, "MC": mc}
    for step in config(root).get("before_build", []):
        subprocess.run(["bash", "-euo", "pipefail", "-c", step], cwd=root / args.dir, env=env, check=True)


JDKS = Path(__file__).resolve().parents[1] / "gradle" / "jdks.json"


def jdks_for(loader, main):
    # Forge's run tasks need Java 8 next to the module's own JDK.
    return (["8"] if loader == "forge" else []) + [str(main)]


def jdks(root, args):
    pinned = json.loads(JDKS.read_text(encoding="utf-8"))
    loader, mc = MODULE_NAME.match(args.dir).groups()
    main_major = str(config(root).get("java", {}).get(args.dir, default_java(mc)))
    cache = Path(args.cache).expanduser()
    cache.mkdir(parents=True, exist_ok=True)
    out = {}
    for major in jdks_for(loader, main_major):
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
        key = "8" if major == "8" and major != main_major else "main"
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
        sys.exit("no <loader>-<minecraft> module folders with a gradle.properties")
    version = ""
    if args.mode == "build":
        files = changed_files(root, args.before, args.sha)
        if files is None:
            picked = mods
        else:
            names = set().union(*(modules_for(f, mods) for f in files)) if files else set()
            picked = [m for m in mods if m["dir"] in names]
    else:
        version = (args.tag or "").removeprefix("v")
        if not re.fullmatch(r"\d{4}\.\d{1,2}\.\d+", version):
            found = {mod_version(root, m["dir"]) for m in mods} - {None}
            if not found:
                sys.exit("no module has a mod_version")
            version = max(found, key=lambda v: [int(x) for x in re.findall(r"\d+", v)])
        picked = [m for m in mods if mod_version(root, m["dir"]) == version]
        if not picked:
            sys.exit(f"no module has mod_version={version}, so there is nothing to release")
    out = {"matrix": json.dumps({"include": picked}), "any": "true" if picked else "false", "version": version}
    lines = [f"{k}={v}" for k, v in out.items()]
    print("\n".join(lines))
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
    if not MODULE_NAME.match(args.dir):
        sys.exit(f"not a module folder: {args.dir}")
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
        subprocess.run(["bash", "-euo", "pipefail", "-c", step], cwd=folder, check=True)
    windows = os.name == "nt"
    wrapper = [str(folder / "gradlew.bat")] if windows else ["bash", str(folder / "gradlew")]
    command = wrapper + [cfg.get("task", "runServer"), "--no-daemon"] + cfg.get("args", [])
    env = {**os.environ, **cfg.get("env", {})}
    proc = subprocess.Popen(command, cwd=folder, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                            text=True, errors="replace", start_new_session=not windows)
    wanted = cfg.get("pass", "SELFTEST DONE failures=0")
    finished = threading.Event()
    lines = []
    passed = []

    def pump():
        for line in proc.stdout:
            print(line, end="", flush=True)
            lines.append(line)
            if wanted in line:
                passed.append(line)
                finished.set()
            elif "SELFTEST DONE" in line:
                finished.set()
        finished.set()

    threading.Thread(target=pump, daemon=True).start()
    timeout = int(cfg.get("timeout", 600))
    started = time.time()
    finished.wait(timeout)
    if proc.poll() is None:
        if windows:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
        else:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except ProcessLookupError:
                pass
    if passed:
        print(f"SELF TEST PASSED {args.dir}")
    elif time.time() - started >= timeout:
        sys.exit(f"self test for {args.dir} did not print '{wanted}' within {timeout}s")
    else:
        sys.exit(f"self test for {args.dir} ended without printing '{wanted}'")


def collect(root, args):
    cfg = config(root)
    libs = root / args.dir / "build" / "libs"
    version = mod_version(root, args.dir)
    skip = re.compile(r"-(sources|dev|api|javadoc|slim|dev-shadow)\.jar$|-api-")
    jars = [p for p in libs.glob("*.jar") if not skip.search(p.name) and version in p.name]
    if len(jars) > 1:  # some builds also make a fat "-all" jar; the plain one ships
        jars = [p for p in jars if not p.name.endswith("-all.jar")] or jars
    if len(jars) != 1:
        sys.exit(f"expected one shippable jar at version {version} in {libs}, found {[p.name for p in jars]}")
    with zipfile.ZipFile(jars[0]) as z:
        bad = [n for n in z.namelist() if re.search(cfg.get("forbidden_in_jar", r"/dev/|SelfTest|ShotTour"), n)]
    if bad:
        sys.exit(f"{jars[0].name} contains development files: {bad[:5]}")
    loader, mc = MODULE_NAME.match(args.dir).groups()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    target = out / f"{cfg['id']}-{loader}-mc{mc}-{version}.jar"
    shutil.copy(jars[0], target)
    print(target)


def module_jar_name(cfg, module, version):
    loader, mc = MODULE_NAME.match(module).groups()
    return f"{cfg['id']}-{loader}-mc{mc}-{version}.jar"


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


def upload_plan(cfg, jars, version, game_versions):
    def resolve(name):
        for v in game_versions:
            if v["name"] == name:
                return v["id"]
        sys.exit(f"CurseForge has no game version named '{name}'")

    pattern = re.compile(rf"^{re.escape(cfg['id'])}-(fabric|forge|neoforge)-mc(\d+(?:\.\d+)+)-{re.escape(version)}\.jar$")
    cf = cfg.get("curseforge", {})
    result = []
    for jar in sorted(jars):
        m = pattern.match(jar.name)
        if not m:
            sys.exit(f"{jar.name} is not named {cfg['id']}-<loader>-mc<minecraft>-{version}.jar")
        loader, mc = m.groups()
        java = f"Java {default_java(mc)}"
        ids = [resolve(mc), resolve(LOADERS[loader]), resolve("Client"), resolve("Server")]
        ids += [v["id"] for v in game_versions if v["name"] == java][:1]
        slugs = list(dict.fromkeys(cf.get("requires", []) + cf.get("requires_by_loader", {}).get(loader, [])))
        meta = {"displayName": f"{cfg['name']} {version} ({LOADERS[loader]} {mc})", "gameVersions": ids, "changelogType": "markdown"}
        if slugs:
            meta["relations"] = {"projects": [{"slug": s, "type": "requiredDependency"} for s in slugs]}
        result.append((jar, meta))
    if not result:
        sys.exit("there are no jars to upload")
    return result


def multipart(metadata, jar):
    boundary = uuid.uuid4().hex
    body = (f'--{boundary}\r\nContent-Disposition: form-data; name="metadata"\r\nContent-Type: application/json\r\n\r\n{metadata}\r\n'
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{jar.name}"\r\nContent-Type: application/java-archive\r\n\r\n').encode("utf-8")
    body += jar.read_bytes() + f"\r\n--{boundary}--\r\n".encode("utf-8")
    return body, f"multipart/form-data; boundary={boundary}"


def publish(root, args):
    cfg = config(root)
    project = int(cfg.get("curseforge", {}).get("project_id") or 0)
    if args.dry_run and not project and not os.environ.get("CURSEFORGE_TOKEN"):
        print("dry run: this mod has no CurseForge project id or token yet, nothing to check")
        return
    if not project and not args.dry_run:
        sys.exit("curseforge.project_id is not set in .github/mod.json")
    for target, source in cfg.get("jar_from", {}).items():
        # one module ships another module's jar (ModJS: the Forge 1.20.1 jar is the one that loads on NeoForge 1.20.1)
        src = Path(args.jars) / module_jar_name(cfg, source, args.version)
        dst = Path(args.jars) / module_jar_name(cfg, target, args.version)
        if dst.is_file():
            if not src.is_file():
                sys.exit(f"{target} ships {source}'s jar, so both must be released together at {args.version}")
            shutil.copy(src, dst)
    items = upload_plan(cfg, list(Path(args.jars).glob("*.jar")), args.version, request(f"{API}/game/versions"))
    changelog = Path(args.changelog).read_text(encoding="utf-8")
    for jar, meta in items:
        meta.update(changelog=changelog, releaseType=args.release_type)
        print(f"{meta['displayName']}: {jar.name} ({jar.stat().st_size // 1024} KiB) ids {meta['gameVersions']} {meta.get('relations', '')} {args.release_type}")
    if args.dry_run:
        print(f"dry run: nothing uploaded (project {project or 'not set'})")
        return
    for jar, meta in items:
        body, content_type = multipart(json.dumps(meta), jar)
        result = request(f"{API}/projects/{project}/upload-file", data=body, headers={"Content-Type": content_type})
        print(f"uploaded {jar.name} as file id {result.get('id')}")


def maven_files(artifact, version, jar):
    name = f"{artifact}-{version}"
    pom = ('<?xml version="1.0" encoding="UTF-8"?>\n<project xmlns="http://maven.apache.org/POM/4.0.0">\n'
           '  <modelVersion>4.0.0</modelVersion>\n  <groupId>com.itmecasey</groupId>\n'
           f'  <artifactId>{artifact}</artifactId>\n  <version>{version}</version>\n</project>\n').encode()
    files = {}
    for ext, data in (("jar", jar), ("pom", pom)):
        files[f"{name}.{ext}"] = data
        files[f"{name}.{ext}.sha1"] = hashlib.sha1(data).hexdigest().encode()
        files[f"{name}.{ext}.md5"] = hashlib.md5(data).hexdigest().encode()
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


def maven(root, args):
    cfg = config(root)
    if cfg.get("maven") is False:
        print("Maven upload is switched off in mod.json")
        return
    artifact = cfg.get("maven", {}).get("artifact", cfg["id"])
    pattern = re.compile(rf"^{re.escape(cfg['id'])}-(fabric|forge|neoforge)-mc(\d+(?:\.\d+)+)-{re.escape(args.version)}\.jar$")
    jars = sorted(Path(args.jars).glob("*.jar"))
    if not jars:
        sys.exit("there are no jars to put on the Maven")
    for jar in jars:
        m = pattern.match(jar.name)
        if not m:
            sys.exit(f"{jar.name} is not named {cfg['id']}-<loader>-mc<minecraft>-{args.version}.jar")
        version = f"{m.group(2)}-{m.group(1)}-{args.version}"
        print(f"com.itmecasey:{artifact}:{version}")
        if args.dry_run:
            continue
        out = ssh(f"exists {artifact} {version}")
        if out.returncode != 0:
            sys.exit(f"the Maven server refused {artifact}: {out.stderr.decode(errors='replace')[:300]}")
        if out.stdout.decode().strip() == "yes":
            print("  already on the server, left as it is")
            continue
        done = ssh(f"put {artifact} {version}", maven_files(artifact, version, jar.read_bytes()))
        if done.returncode != 0:
            sys.exit(f"  upload failed: {done.stderr.decode(errors='replace')[:300]}")
        print("  uploaded")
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
    sub.add_parser("check")
    p = sub.add_parser("prebuild")
    p.add_argument("dir")
    p = sub.add_parser("selftest")
    p.add_argument("dir")
    p = sub.add_parser("jdks")
    p.add_argument("dir")
    p.add_argument("cache")
    sub.add_parser("jdk-update")
    p = sub.add_parser("collect")
    p.add_argument("dir")
    p.add_argument("out")
    p = sub.add_parser("maven")
    p.add_argument("jars")
    p.add_argument("--version", required=True)
    p.add_argument("--dry-run", action="store_true")
    p = sub.add_parser("publish")
    p.add_argument("jars")
    p.add_argument("--version", required=True)
    p.add_argument("--changelog", required=True)
    p.add_argument("--release-type", default="beta", choices=["alpha", "beta", "release"])
    p.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    {"check": check, "prebuild": prebuild, "plan": plan, "selftest": selftest, "jdks": jdks, "jdk-update": jdk_update, "collect": collect, "maven": maven, "publish": publish}[args.command](args.root.resolve(), args)


if __name__ == "__main__":
    main()

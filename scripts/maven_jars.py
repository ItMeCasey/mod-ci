#!/usr/bin/env python3
"""Fetches the newest released jar of every build of our mods from our Maven, so checks look at what is released and not at old local builds.

  maven_jars.py OUT MOD...      MOD is a mod's folder. The jars go to OUT/<mod folder>/<artifact>-<loader>-mc<minecraft>-<version>.jar
Mods and builds that are not on the Maven are listed. Jars that are already in OUT are not fetched again.
"""
import concurrent.futures
import html
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import modci  # noqa: E402

BASE = "https://itmecasey.com/maven/com/itmecasey/"
VERSION = re.compile(r"^([\d.]+)-(neoforge|forge|fabric)-(\d[\d.]*)$")

try:
    import certifi  # Windows can hold an expired copy of the root our certificate needs, and Python then refuses the site
    TLS = ssl.create_default_context(cafile=certifi.where())
except ImportError:
    TLS = ssl.create_default_context()


def get(url):
    for wait in (1, 3, 8, None):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "mod-ci"}), timeout=60, context=TLS) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if wait is None or e.code not in (429, 502, 503):
                raise
        except urllib.error.URLError:
            if wait is None:
                raise
        time.sleep(wait)


def newest(versions):
    """{(loader, minecraft): version} with the highest version of each build."""
    best = {}
    for v in versions:
        m = VERSION.match(v)
        if m:
            mc, loader, own = m.groups()
            key = [int(x) for x in own.split(".")]
            if (loader, mc) not in best or key > best[loader, mc][0]:
                best[loader, mc] = (key, own)
    return {k: v for k, (_, v) in best.items()}


def listing(artifact):
    page = get(f"{BASE}{artifact}/")
    return None if page is None else [html.unescape(urllib.parse.unquote(x)) for x in re.findall(r'href="([^"/]+)/"', page.decode())]


def fetch(out, root):
    """(lines to print, jars) of one mod."""
    cfg = modci.config(root)
    artifact = cfg.get("maven", {}).get("artifact", cfg["id"]) if cfg.get("maven") is not False else None
    versions = listing(artifact) if artifact else None
    if versions is None:
        return [f"{root.name}: not on the Maven"], []
    lines, jars, folder = [], [], out / root.name
    current = {(m["loader"], m["mc"]) for m in modci.modules(root, cfg)}
    builds = {k: v for k, v in newest(versions).items() if k in current}  # not the builds a mod no longer has
    if builds:
        folder.mkdir(parents=True, exist_ok=True)
    for (loader, mc), own in sorted(builds.items()):
        jar = folder / f"{artifact}-{loader}-mc{mc}-{own}.jar"
        if not jar.is_file():
            full = f"{mc}-{loader}-{own}"
            data = get(f"{BASE}{artifact}/{full}/{artifact}-{full}.jar")
            if data is None:
                lines.append(f"{root.name}: {loader}-{mc} {own} has no jar on the Maven")
                continue
            part = jar.with_suffix(".part")
            part.write_bytes(data)
            part.replace(jar)
        jars.append(jar)
    missing = [f"{loader}-{mc}" for loader, mc in sorted(current - set(builds))]
    if missing:
        lines.append(f"{root.name}: not on the Maven: {', '.join(missing)}")
    return lines, jars


def main():
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    out, mods = Path(sys.argv[1]), [Path(p).resolve() for p in sys.argv[2:]]
    total = 0
    # The server allows 20 requests a second.
    with concurrent.futures.ThreadPoolExecutor(5) as pool:
        for lines, jars in pool.map(lambda m: fetch(out, m), mods):
            total += len(jars)
            print("".join(line + "\n" for line in lines), end="")
    print(f"{total} jars")


if __name__ == "__main__":
    main()

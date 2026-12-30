#!/usr/bin/env python3
"""Builds vanilla/<minecraft>.json.gz: the names mod_lint.py checks against (items, blocks, models, textures, tags). Names only, no game files.

  python vanilla_index.py 26.4 [more versions]     reads the jars in this PC's Gradle caches; run it when a new Minecraft version is added
"""
import gzip
import io
import json
import re
import sys
import zipfile
from pathlib import Path

CACHE = Path.home() / ".gradle" / "caches"
OUT = Path(__file__).resolve().parents[1] / "vanilla"
TAG = re.compile(r"^data/([^/]+)/tags/(.+)\.json$")
KINDS = {"items": "item", "blocks": "block", "fluids": "fluid", "entity_types": "entity_type"}


def add_tags(archive, into):
    for name in archive.namelist():
        m = TAG.match(name)
        if not m:
            continue
        kind, _, rest = m.group(2).partition("/")
        if rest:
            into.setdefault(KINDS.get(kind, kind), set()).add(f"{m.group(1)}:{rest}")


def needs(models):
    """Texture variables a vanilla model leaves for its child to fill in (cube_all needs 'all')."""
    out = {}
    for name in models:
        textures, used, at = {}, set(), name
        while at in models:
            data = models[at]
            for k, v in data.get("textures", {}).items():
                textures.setdefault(k, v)
            if "elements" in data and not used:
                used = {f["texture"].lstrip("#") for e in data["elements"] for f in e.get("faces", {}).values()}
            at = data.get("parent", "").removeprefix("minecraft:")
        missing = set()
        for var in used:
            seen = set()
            while var not in seen:
                seen.add(var)
                value = textures.get(var)
                if value is None:
                    missing.add(var)
                elif isinstance(value, str) and value.startswith("#"):
                    var = value[1:]
        if missing:
            out[name] = sorted(missing)
    return out


def version_key(path):
    return [int(x) for x in re.findall(r"\d+", path.name)[:6]]


def loader_jars(mc):
    neo = mc[2:] if mc.startswith("1.") else mc
    files = CACHE / "modules-2" / "files-2.1"
    found = {}
    pools = {
        "neoforge": [p for p in files.glob("net.neoforged/neoforge/*/*/neoforge-*-universal.jar") if p.name.startswith(f"neoforge-{neo}.")],
        "forge": [p for p in [*files.glob("net.minecraftforge/forge/*/*/*universal*.jar"), *CACHE.glob("forge_gradle/maven_downloader/net/minecraftforge/forge/*/*universal*.jar"),
                              *CACHE.glob("minecraftforge/**/forge-*universal*.jar")] if p.name.startswith(f"forge-{mc}-")],
    }
    for loader, jars in pools.items():
        if jars:
            found[loader] = [max(jars, key=version_key)]
    # The fabric-api pom of this Minecraft version says which convention tag modules it ships.
    poms = [p for p in files.glob("net.fabricmc.fabric-api/fabric-api/*/*/*.pom") if p.stem.endswith("+" + mc)]
    if poms:
        text = max(poms, key=version_key).read_text(encoding="utf-8")
        wanted = re.findall(r"<artifactId>(fabric-convention-tags-v\d)</artifactId>\s*<version>([^<]+)</version>", text)
        found["fabric"] = [j for a, v in wanted for j in files.glob(f"net.fabricmc.fabric-api/{a}/{v}/*/{a}-{v}.jar")]
    return found


def client_classes(mc):
    """Numbers of the client-only classes in Fabric's names (class_437 is Screen), which is all a Fabric jar for 1.x says about them."""
    tables = sorted((CACHE / "fabric-loom" / mc).glob("loom.mappings.*/mappings.tiny"))
    if not tables:
        sys.exit(f"no Fabric mappings for {mc} in the Gradle cache: build a Fabric module for it once")
    out = set()
    for line in tables[0].read_text(encoding="utf-8").splitlines():
        cell = line.split("\t")
        if cell[0] == "c" and cell[3].startswith(("net/minecraft/client/", "com/mojang/blaze3d/", "com/mojang/realmsclient/")):
            out.update(int(n) for n in re.findall(r"^net/minecraft/class_(\d+)$", cell[2]))
    return sorted(out)


def build(mc):
    index = {"minecraft": mc}
    with zipfile.ZipFile(CACHE / "fabric-loom" / mc / "minecraft-client.jar") as z:
        names = z.namelist()
        strip = lambda prefix, ext: sorted(n[len(prefix):-len(ext)] for n in names if n.startswith(prefix) and n.endswith(ext))
        lang = json.loads(z.read("assets/minecraft/lang/en_us.json"))
        index["blocks"] = strip("assets/minecraft/blockstates/", ".json") + ["air"]
        index["models"] = strip("assets/minecraft/models/", ".json")
        index["textures"] = strip("assets/minecraft/textures/", ".png")
        items = set(strip("assets/minecraft/items/", ".json"))
        named = {m.group(2) for k in lang if (m := re.match(r"^(item|block)\.minecraft\.([a-z0-9_]+)$", k))}
        index["items"] = sorted(items or named | {m[5:] for m in index["models"] if m.startswith("item/")}) + ["air"]
        index["entities"] = sorted(m.group(1) for k in lang if (m := re.match(r"^entity\.minecraft\.([a-z0-9_]+)$", k)))
        index["needs"] = needs({n: json.loads(z.read(f"assets/minecraft/models/{n}.json")) for n in index["models"]})
        tags = {}
        add_tags(z, tags)
        index["tags"] = {k: sorted(v) for k, v in sorted(tags.items())}
    if mc.startswith("1."):
        index["client_classes"] = client_classes(mc)
    index["loader_tags"] = {}
    for loader, jars in loader_jars(mc).items():
        tags = {}
        for jar in jars:
            with zipfile.ZipFile(jar) as z:
                add_tags(z, tags)
        if tags:
            index["loader_tags"][loader] = {k: sorted(v) for k, v in sorted(tags.items())}
    OUT.mkdir(exist_ok=True)
    raw = io.BytesIO()
    with gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as g:
        g.write(json.dumps(index, separators=(",", ":")).encode())
    (OUT / f"{mc}.json.gz").write_bytes(raw.getvalue())
    print(mc, {k: len(v) for k, v in index.items() if isinstance(v, (list, dict))}, {k: sum(map(len, v.values())) for k, v in index["loader_tags"].items()}, len(raw.getvalue()), "bytes")


if __name__ == "__main__":
    for version in sys.argv[1:]:
        build(version)

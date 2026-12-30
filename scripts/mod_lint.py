#!/usr/bin/env python3
"""Static checks of a built mod jar: recipes, loot, tags, models, textures, sounds, sided code and mixins. No game is started.

  python -I mod_lint.py JAR [JAR ...] [--root MOD] [--mode report|block] [--errors-only]
  python -I mod_lint.py --built MOD [--mode ...]          the newest built jar of every module of a mod

It reads the jar because that is what players get: generated files, version folders and renamed names are all in it.
An ERROR is something that breaks in game. A WARN needs a look. A finding that is right as it is goes in .github/mod.json with its reason:
  "mod_lint": {"ignore": [{"match": "regex on the finding", "reason": "why it is fine"}]}
"""
import argparse
import collections
import functools
import gzip
import json
import os
import re
import sys
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import zfight  # noqa: E402
from classfile import DESC, ClassFile  # noqa: E402

VANILLA = HERE.parent / "vanilla"
JAR_NAME = re.compile(r"-(fabric|neoforge|forge)-(?:mc)?(\d+(?:\.\d+)+)-(.+)\.jar$")
SKIP_JAR = re.compile(r"-(sources|dev|api|javadoc|slim|all|dev-shadow)\.jar$|-api-")
ID = re.compile(r"^(#?)([a-z0-9_.-]+):([a-z0-9_./-]+)$")
CLIENT = ("net/minecraft/client/", "com/mojang/blaze3d/", "com/mojang/realmsclient/")
# Own classes that are client code by their place or name. Reaching one from common code is normal; loading it on a server is not.
CLIENT_PLACE = re.compile(r"(^|/)(client|screens?|gui|render(er|ing)?|jei|rei|emi|bei|jade|smwti|viewers?)(/|$)|Client[A-Z]?|Screen|Renderer|(Jei|Rei|Emi|Bei|Jade)[A-Z]\w*$", re.I)
CONDITIONS = ("conditions", "neoforge:conditions", "forge:conditions", "fabric:load_conditions", "forge:condition")
TAG_NAMESPACES = {"c", "forge", "neoforge", "fabric"}
PLURAL = {"recipes": "recipe", "loot_tables": "loot_table", "advancements": "advancement", "structures": "structure", "functions": "function",
          "predicates": "predicate", "item_modifiers": "item_modifier", "tags/items": "tags/item", "tags/blocks": "tags/block",
          "tags/fluids": "tags/fluid", "tags/entity_types": "tags/entity_type"}
SHAPED, SHAPELESS = "minecraft:crafting_shaped", "minecraft:crafting_shapeless"
FABRIC_NAME = re.compile(r"net/minecraft/class_(\d+)")
COOKING = {"minecraft:smelting", "minecraft:blasting", "minecraft:smoking", "minecraft:campfire_cooking"}
OTHER_LOADER = {"neoforge": ("net/minecraftforge/", "net/fabricmc/"), "forge": ("net/neoforged/", "net/fabricmc/"),
                "fabric": ("net/neoforged/", "net/minecraftforge/")}


def version(mc):
    return tuple(int(x) for x in mc.split("."))


@functools.lru_cache(None)
def vanilla(mc):
    path = VANILLA / f"{mc}.json.gz"
    if not path.is_file():
        # A patch release (26.4.1) uses the names of the version it patches.
        older = [p.name[:-8] for p in VANILLA.glob("*.json.gz") if mc.startswith(p.name[:-8] + ".")]
        if not older:
            sys.exit(f"no vanilla index for {mc}: run scripts/vanilla_index.py {mc} and commit vanilla/{mc}.json.gz")
        path = VANILLA / f"{max(older, key=len)}.json.gz"
    data = json.loads(gzip.decompress(path.read_bytes()))
    for key in ("items", "blocks", "models", "textures", "entities"):
        data[key] = set(data[key])
    data["tags"] = {k: set(v) for k, v in data["tags"].items()}
    data["loader_tags"] = {l: {k: set(v) for k, v in t.items()} for l, t in data["loader_tags"].items()}
    return data


def split(name, default="minecraft"):
    ns, sep, path = name.partition(":")
    return (ns, path) if sep else (default, name)


def strings(node, skip=()):
    """(key, string) for every string below node, not entering the keys in skip."""
    if isinstance(node, dict):
        for k, v in node.items():
            if k not in skip:
                for key, s in strings(v, skip):
                    yield key or k, s
    elif isinstance(node, list):
        for v in node:
            yield from strings(v, skip)
    elif isinstance(node, str):
        yield None, node


class Lint:
    def __init__(self, jar, loader, mc, not_blocks=(), also=()):
        self.not_blocks, self.also = set(not_blocks), set(also)
        named = JAR_NAME.search(Path(jar).name)
        self.file_version = named.group(3) if named else None
        self.zip = zipfile.ZipFile(jar)
        self.names = {n for n in self.zip.namelist() if not n.endswith("/")}
        self.loader, self.mc, self.new = loader, mc, version(mc) >= (1, 21)
        self.v26 = version(mc) >= (1, 21, 4)
        self.vanilla = vanilla(mc)
        self.found = []
        self.json = {}
        self.read_all()
        self.namespaces = {n.split("/")[1] for n in self.names if n.startswith("assets/") and n.count("/") > 1} - {"minecraft", "c", "forge", "neoforge", "fabric"}
        self.metadata()
        self.namespaces -= self.requires - self.provides  # files for a required mod's namespace do not make its other ids ours
        self.collect_ids()

    def error(self, text):
        self.found.append(("ERROR", text))

    def warn(self, text):
        self.found.append(("WARN", text))

    # --- reading

    def read_all(self):
        for name in sorted(self.names):
            if re.match(r"(assets|data)/[^/]+/[^/]+/", name) and not re.fullmatch(r"[a-z0-9_./-]+", name):
                self.error(f"{name}: Minecraft ignores a file whose path has anything but a-z, 0-9, _, -, . and /")
            if not name.endswith((".json", ".mcmeta")) or not (name.startswith(("assets/", "data/")) or "/" not in name):
                continue
            twice = []

            def pairs(items):
                keys = [k for k, _ in items]
                twice.extend(k for k, n in collections.Counter(keys).items() if n > 1)
                return dict(items)
            try:
                self.json[name] = json.loads(self.zip.read(name).decode("utf-8-sig"), object_pairs_hook=pairs)
            except ValueError as e:
                self.error(f"{name} is not valid JSON: {e}")
            if twice:
                self.warn(f"{name} has the same key twice: {', '.join(sorted(set(twice))[:4])}")

    def metadata(self):
        """Mod ids this jar provides and requires, and its mixin configs."""
        self.provides, self.requires, self.mixins, self.entrypoints = set(), set(), {}, []
        if self.loader == "fabric":
            meta = self.json.get("fabric.mod.json", {})
            self.provides.add(meta.get("id"))
            self.requires |= set(meta.get("depends", {}))
            for m in meta.get("mixins", []):
                name, side = (m, "*") if isinstance(m, str) else (m.get("config"), m.get("environment", "*"))
                self.mixins[name] = side
            for kind in ("main", "server"):
                for e in meta.get("entrypoints", {}).get(kind, []):
                    self.entrypoints.append((e if isinstance(e, str) else e.get("value", "")).split("::")[0].replace(".", "/"))
            return
        toml = next((n for n in ("META-INF/neoforge.mods.toml", "META-INF/mods.toml") if n in self.names and (n != "META-INF/mods.toml" or self.loader == "forge" or not self.new)), None)
        if not toml:
            self.error("the jar has no mods.toml for its loader")
            return
        text = re.sub(r"(?m)^\s*#.*$", "", self.zip.read(toml).decode("utf-8", "replace"))
        for block in re.split(r"(?m)^\s*(?=\[\[)", text):
            mod = re.search(r"""(?m)^\s*modId\s*=\s*["']([^"']+)""", block)
            if block.startswith("[[mods]]") and mod:
                self.provides.add(mod.group(1))
            elif block.startswith("[[dependencies") and mod and re.search(r"""mandatory\s*=\s*true|type\s*=\s*["']required""", block):
                self.requires.add(mod.group(1))
            elif block.startswith("[[mixins]]"):
                config = re.search(r"""config\s*=\s*["']([^"']+)""", block)
                if config:
                    self.mixins[config.group(1)] = "*"
        if "META-INF/MANIFEST.MF" in self.names:
            manifest = self.zip.read("META-INF/MANIFEST.MF").decode("utf-8", "replace").replace("\r\n ", "").replace("\n ", "")
            m = re.search(r"(?m)^MixinConfigs:\s*(.+?)\s*$", manifest)
            if m:
                self.mixins.update({c.strip(): "*" for c in m.group(1).split(",")})

    def files(self, folder, ext):
        """{'ns:path'} of every file below assets/<ns>/<folder>/."""
        pattern = re.compile(rf"^assets/([^/]+)/{folder}/(.+){re.escape(ext)}$")
        return {f"{m.group(1)}:{m.group(2)}" for n in self.names if (m := pattern.match(n))}

    def collect_ids(self):
        self.states, self.models = self.files("blockstates", ".json"), self.files("models", ".json")
        self.textures, self.item_defs = self.files("textures", ".png"), self.files("items", ".json")
        self.lang = {}
        for name, data in self.json.items():
            if re.match(r"^assets/[^/]+/lang/en_us\.json$", name) and isinstance(data, dict):
                self.lang.update(data)
        self.lang_items, self.lang_blocks, self.other = set(), set(), set()
        for key, text in self.lang.items():
            if "%" in str(text):
                continue  # "%s Slab" is a pattern the code fills in, not the name of an item
            m = re.match(r"^([a-z_]+)\.([a-z0-9_-]+)\.([a-z0-9_/]+)$", key)
            if m and m.group(2) in self.namespaces:
                {"item": self.lang_items, "block": self.lang_blocks}.get(m.group(1), self.other).add(f"{m.group(2)}:{m.group(3)}")
        self.items = self.lang_items | self.lang_blocks | self.states | self.item_defs | {m.replace(":item/", ":", 1) for m in self.models if ":item/" in m}
        self.tags = collections.defaultdict(set)
        for name in self.names:
            m = re.match(r"^data/([^/]+)/tags/(item|items|block|blocks|fluid|fluids|entity_type|entity_types)/(.+)\.json$", name)
            if m and m.group(2) == (m.group(2).rstrip("s") if self.new else m.group(2).rstrip("s") + "s"):
                self.tags[m.group(2).rstrip("s")].add(f"{m.group(1)}:{m.group(3)}")

    # --- data

    def check_folders(self):
        """A file in the other version's folder name is silently ignored by the game."""
        wrong = collections.Counter()
        for name in self.names:
            if not name.startswith("data/"):
                continue
            _, ns, rest = name.split("/", 2)
            for plural, single in PLURAL.items():
                bad, good = (plural, single) if self.new else (single, plural)
                if rest.startswith(bad + "/") and f"data/{ns}/{good}/{rest[len(bad) + 1:]}" not in self.names:
                    wrong[f"data/{ns}/{bad}", good] += 1
        for (folder, good), n in sorted(wrong.items()):
            self.error(f"{folder}/ holds {n} file(s) that Minecraft {self.mc} ignores; its folder is {good}/")

    def item_problem(self, name):
        ns, path = split(name)
        if ns == "minecraft":
            return None if path in self.vanilla["items"] else f"item {name} does not exist in Minecraft {self.mc}"
        if ns in self.namespaces or ns in self.provides:
            return None if f"{ns}:{path}" in self.items else f"item {name} is not in this mod"
        if ns in self.requires:
            return None
        return f"item {name} is from {ns}, which is not a required mod, and there is no load condition"

    def tag_problem(self, name, kind="item"):
        """(level, text) or None."""
        ns, path = split(name.lstrip("#"))
        full = f"{ns}:{path}"
        if full in self.tags[kind] or full in self.vanilla["tags"].get(kind, ()):
            return None
        if ns in TAG_NAMESPACES:
            loader_tags = self.vanilla["loader_tags"].get(self.loader)
            if not loader_tags or full in loader_tags.get(kind, ()):
                return None
            return "warn", f"{kind} tag #{full} is not in {self.loader} {self.mc} or this mod"
        if ns == "minecraft" or ns in self.namespaces:
            return "error", f"{kind} tag #{full} does not exist"
        if ns in self.requires:
            return None
        return "error", f"{kind} tag #{full} is from {ns}, which is not a required mod, and there is no load condition"

    def report(self, name, problem, kind="item"):
        if isinstance(problem, tuple):
            (self.error if problem[0] == "error" else self.warn)(f"{name}: {problem[1]}")
        elif problem:
            self.error(f"{name}: {problem}")

    def ingredient(self, name, node, guarded):
        if isinstance(node, list):
            for n in node:
                self.ingredient(name, n, guarded)
        elif isinstance(node, str):
            if not self.v26:
                self.error(f"{name}: ingredient \"{node}\" must be an object with item or tag before 1.21.2")
            elif not guarded:
                self.report(name, self.tag_problem(node) if node.startswith("#") else self.item_problem(node))
        elif isinstance(node, dict):
            special = [k for k in node if k.endswith("type")]
            if self.v26 and not special and ("item" in node or "tag" in node):
                self.error(f"{name}: ingredient {json.dumps(node)[:80]} uses the old object form; Minecraft {self.mc} needs a plain id or #tag")
            elif not guarded and not special:
                if isinstance(node.get("item"), str):
                    self.report(name, self.item_problem(node["item"]))
                if isinstance(node.get("tag"), str):
                    self.report(name, self.tag_problem(node["tag"]))

    def check_recipes(self):
        folder = "recipe" if self.new else "recipes"
        for name, data in self.json.items():
            if not re.match(rf"^data/[^/]+/{folder}/", name):
                continue
            if not isinstance(data, dict) or not isinstance(data.get("type"), str):
                if not (isinstance(data, dict) and any(c in data for c in CONDITIONS)):
                    self.error(f"{name}: a recipe needs a type")
                continue
            guarded = any(c in data for c in CONDITIONS)
            kind = ":".join(split(data["type"]))
            ns = kind.split(":")[0]
            if ns not in self.namespaces | self.provides | self.requires | {"minecraft", "neoforge", "forge", "fabric"} and not guarded:
                self.error(f"{name}: recipe type {kind} is from {ns}, which is not a required mod, and there is no load condition")
                continue
            if kind == SHAPED:
                self.shaped(name, data)
                for node in data.get("key", {}).values():
                    self.ingredient(name, node, guarded)
            elif kind == SHAPELESS:
                parts = data.get("ingredients", [])
                if not 1 <= len(parts) <= 9:
                    self.error(f"{name}: {len(parts)} ingredients; a crafting grid holds 1 to 9")
                for node in parts:
                    self.ingredient(name, node, guarded)
            elif kind in COOKING or kind == "minecraft:stonecutting":
                self.ingredient(name, data.get("ingredient"), guarded)
            else:
                self.custom(name, data, guarded)
                continue
            self.result(name, kind, data.get("result"), guarded)

    def shaped(self, name, data):
        pattern, keys = data.get("pattern", []), set(data.get("key", {}))
        if not pattern or len(pattern) > 3 or len({len(row) for row in pattern}) != 1 or len(pattern[0]) > 3:
            self.error(f"{name}: pattern rows must be equal and at most 3 by 3")
        used = set("".join(pattern)) - {" "}
        if used - keys:
            self.error(f"{name}: pattern uses {sorted(used - keys)} with no key")
        if keys - used:
            self.error(f"{name}: key {sorted(keys - used)} is not in the pattern")

    def result(self, name, kind, node, guarded):
        if isinstance(node, dict):
            field, old = ("id", "item") if self.new else ("item", "id")
            if field not in node:
                self.error(f"{name}: the result needs \"{field}\" in Minecraft {self.mc}" + (f", it has \"{old}\"" if old in node else ""))
                node = node.get(old)
            else:
                node = node[field]
        elif node is None:
            self.error(f"{name}: no result")
        elif self.new and isinstance(node, str) and not self.v26:
            self.error(f"{name}: the result must be an object with id")
        if isinstance(node, str) and not guarded:
            self.report(name, self.item_problem(node))

    def known(self, full):
        ns, path = split(full)
        if ns == "minecraft":
            v = self.vanilla
            return path in v["items"] or path in v["blocks"] or path in v["entities"] or path in ("water", "lava", "empty", "flowing_water", "flowing_lava")
        return f"{ns}:{path}" in self.items or f"{ns}:{path}" in self.other or f"{ns}:{path}" in self.lang_fluids()

    @functools.lru_cache(None)
    def lang_fluids(self):
        return {f"{m.group(2)}:{m.group(3)}" for k in self.lang if (m := re.match(r"^(fluid|fluid_type|entity)\.([a-z0-9_-]+)\.([a-z0-9_]+)$", k))}

    def custom(self, name, data, guarded):
        """Recipes of a mod's own types: the fields are unknown, so any id in it is checked against everything known by that name."""
        if guarded:
            return
        for key, text in strings(data, {*CONDITIONS, "type", "group", "category", "components", "nbt", "sound", "effect", "texture", "model"}):
            m = ID.match(text)
            if not m:
                continue
            tag, ns, path = m.groups()
            if tag or key == "tag" or key == "fluid_tag":
                kinds = ["fluid"] if "fluid" in (key or "") else ["item", "fluid", "block"]
                problems = [self.tag_problem(text, k) for k in kinds]
                if all(problems):
                    self.report(name, problems[0])
            elif ns in self.namespaces | {"minecraft"}:
                if not self.known(f"{ns}:{path}"):
                    self.warn(f"{name}: {key or 'value'} {text} is not a known item, block, fluid or entity")
            elif ns not in self.requires | self.provides | TAG_NAMESPACES:
                self.error(f"{name}: {text} is from {ns}, which is not a required mod, and there is no load condition")

    def check_loot_and_tags(self):
        folder = "loot_table" if self.new else "loot_tables"
        for name, data in self.json.items():
            if re.match(rf"^data/[^/]+/{folder}/", name) and isinstance(data, dict) and not any(c in data for c in CONDITIONS):
                for entry in self.loot_entries(data):
                    kind, target = split(entry.get("type", ""))[1], entry.get("name")
                    if kind == "item" and isinstance(target, str):
                        self.report(name, self.item_problem(target))
                    elif kind == "tag" and isinstance(target, str):
                        self.report(name, self.tag_problem(target))
            m = re.match(r"^data/([^/]+)/tags/(items?|blocks?)/(.+)\.json$", name)
            if m and isinstance(data, dict):
                kind = m.group(2).rstrip("s")
                for value in data.get("values", []):
                    if isinstance(value, dict):
                        if value.get("required") is False:
                            continue
                        value = value.get("id", "")
                    if value.startswith("#"):
                        problem = self.tag_problem(value, kind)
                        if problem:
                            self.error(f"{name}: {problem[1].replace(', and there is no load condition', '')}; one missing entry drops the whole tag (use required: false)")
                        continue
                    ns, path = split(value)
                    if ns == "minecraft" and path not in self.vanilla[kind + "s"]:
                        self.error(f"{name}: {value} does not exist in Minecraft {self.mc}; it drops the whole tag")
                    elif ns in self.namespaces and f"{ns}:{path}" not in self.items:
                        self.warn(f"{name}: {value} is not a known {kind} of this mod")
                    elif ns not in self.namespaces | self.requires | self.provides | {"minecraft"}:
                        self.error(f"{name}: {value} is from {ns}, which is not a required mod; it drops the whole tag (use required: false)")
        own = {n.split(":", 1)[0] for n in self.states} & self.namespaces
        missing = sorted(s for s in self.states if split(s)[0] in own and f"data/{split(s)[0]}/{folder}/blocks/{split(s)[1]}.json" not in self.names)
        if missing:
            self.warn(f"{len(missing)} block(s) with no loot table, so they drop nothing unless the code handles it: {', '.join(missing[:12])}{' ...' if len(missing) > 12 else ''}")

    def loot_entries(self, node):
        if isinstance(node, dict):
            if "type" in node and "name" in node:
                yield node
            for v in node.values():
                yield from self.loot_entries(v)
        elif isinstance(node, list):
            for v in node:
                yield from self.loot_entries(v)

    # --- assets

    def has(self, name, own, theirs):
        """True when it exists or belongs to a mod this jar cannot see."""
        ns, path = split(name)
        if ns == "minecraft":
            return path in self.vanilla[theirs] or f"minecraft:{path}" in own
        return f"{ns}:{path}" in own or ns not in self.namespaces

    def model_refs(self, node):
        if isinstance(node, dict):
            for k, v in node.items():
                if k in ("model", "base") and isinstance(v, str):
                    yield v
                else:
                    yield from self.model_refs(v)
        elif isinstance(node, list):
            for v in node:
                yield from self.model_refs(v)

    def only_named(self, name):
        """Whether en_us has a name for it and nothing else in the jar mentions it: a left-over name, not a block or item without files."""
        path = split(name)[1]
        word = re.compile(rf"(?<![a-z0-9_]){re.escape(path)}(?![a-z0-9_])")
        return not any(word.search(n) or word.search(json.dumps(d)) for n, d in self.json.items() if "/lang/" not in n) and path.encode() not in self.code()

    def unused_model(self, name, refs):
        """Whether nothing in the jar names this model or its folder. The game never loads such a file."""
        ns, path = split(name)
        folder = path.rsplit("/", 1)[0] + "/"
        code = self.code()
        return f"{ns}:{path}" not in refs and path.encode() not in code and (folder in ("item/", "block/") or folder.split("/", 1)[1].encode() not in code)

    def strings(self, data):
        if isinstance(data, str):
            yield data
        elif isinstance(data, (dict, list)):
            for x in data.values() if isinstance(data, dict) else data:
                yield from self.strings(x)

    def code(self):
        if not hasattr(self, "_code"):
            self._code = b"\0".join(self.zip.read(n) for n in sorted(self.names) if n.endswith(".class"))
        return self._code

    def check_models(self):
        leaves = set()
        for name, data in self.json.items():
            if re.match(r"^assets/[^/]+/(blockstates|items)/", name) and split_ns(name) in self.namespaces | {"minecraft"}:
                if not self.v26 and "/items/" in name:
                    continue
                for ref in sorted(set(self.model_refs(data))):
                    if not self.has(ref, self.models, "models"):
                        self.error(f"{name}: model {ref} does not exist")
                    leaves.add(":".join(split(ref)))
        if not self.v26:
            leaves |= {m for m in self.models if ":item/" in m and m.replace(":item/", ":", 1) in self.lang_items | self.lang_blocks}
        refs = leaves | {":".join(split(x)) for n, d in self.json.items() if "/models/" in n for x in self.strings(d)}
        for name, data in self.json.items():
            m = re.match(r"^assets/([^/]+)/models/(.+)\.json$", name)
            if not m or not isinstance(data, dict) or m.group(1) not in self.namespaces | {"minecraft"}:
                continue
            parent = data.get("parent")
            if isinstance(parent, str) and "builtin/" not in parent and not self.has(parent, self.models, "models"):
                self.error(f"{name}: parent {parent} does not exist")
            for var, value in (data.get("textures") or {}).items():
                value = value.get("sprite", "") if isinstance(value, dict) else value
                if isinstance(value, str) and value and not value.startswith("#") and not self.has(value, self.textures, "textures"):
                    if self.unused_model(f"{m.group(1)}:{m.group(2)}", refs):
                        self.warn(f"{name}: texture {value} ({var}) does not exist, and nothing uses this model")
                    else:
                        self.error(f"{name}: texture {value} ({var}) does not exist")
        flicker = {}
        for name, data in self.json.items():
            if re.match(r"^assets/[^/]+/models/.+\.json$", name) and isinstance(data, dict) and isinstance(data.get("elements"), list):
                try:
                    n = flickering(json.dumps(data["elements"]))
                except (KeyError, TypeError, ValueError, ZeroDivisionError):
                    continue  # rotations in another shape than one axis and angle
                if n:
                    flicker[name.split("/models/")[1][:-5]] = n
        if flicker:
            shown = [f"{k} ({v})" for k, v in sorted(flicker.items(), key=lambda x: (-x[1], x[0]))]
            self.warn(f"{len(flicker)} model(s) with visible faces in the same plane, which flicker when their textures differ: {', '.join(shown[:12])}{' ...' if len(shown) > 12 else ''}")
        for leaf in sorted(leaves):
            missing = self.unset(leaf)
            if missing:
                self.error(f"model {leaf} never sets texture #{', #'.join(sorted(missing))}")
        self.check_definitions()

    def unset(self, name):
        """Texture variables this model uses and nobody sets."""
        textures, used, at, seen = {}, None, name, set()
        while at not in seen:
            seen.add(at)
            ns, path = split(at)
            data = self.json.get(f"assets/{ns}/models/{path}.json")
            if data is None:
                if ns == "minecraft":
                    used = set(self.vanilla["needs"].get(path, ())) if used is None else used & set()
                else:
                    return set()  # another mod's parent
                break
            if data.get("loader") or data.get("neoforge:loader") or data.get("fabric:type"):
                return set()
            for k, v in (data.get("textures") or {}).items():
                textures.setdefault(k, v)
            if used is None and "elements" in data:
                used = {str(f.get("texture", "")).lstrip("#") for e in data["elements"] for f in e.get("faces", {}).values()}
            if not isinstance(data.get("parent"), str):
                break
            at = data["parent"]
        out = set()
        for var in used or ():
            chain = set()
            while var not in chain:
                chain.add(var)
                value = textures.get(var)
                if value is None:
                    out.add(var)
                elif isinstance(value, str) and value.startswith("#"):
                    var = value[1:]
        return out

    def check_definitions(self):
        for item in sorted(self.lang_items - self.not_blocks):
            ns, path = split(item)
            if item not in self.item_defs and f"{ns}:item/{path}" not in self.models and self.only_named(item):
                self.warn(f"en_us names item {item}, which nothing else in the jar mentions")
            elif self.v26 and item not in self.item_defs:
                self.error(f"item {item} has no assets/{ns}/items/{path}.json, so it shows the missing texture")
            elif not self.v26 and f"{ns}:item/{path}" not in self.models:
                self.error(f"item {item} has no assets/{ns}/models/item/{path}.json, so it shows the missing texture")
        for block in sorted(self.lang_blocks - self.states - self.not_blocks):
            if self.only_named(block):
                self.warn(f"en_us names block {block}, which nothing else in the jar mentions")
            else:
                self.error(f"block {block} has no blockstates/{split(block)[1]}.json")
        unnamed = sorted((self.item_defs if self.v26 else set()) - self.lang_items - self.lang_blocks)
        if self.lang and unnamed:
            self.warn(f"{len(unnamed)} item(s) with no en_us name: {', '.join(unnamed[:12])}{' ...' if len(unnamed) > 12 else ''}")
        for name, data in self.json.items():
            m = re.match(r"^assets/([^/]+)/equipment/(.+)\.json$", name)
            if m and self.v26:
                if not isinstance(data, dict) or not data.get("layers"):
                    self.error(f"{name} has no layers")
                    continue
                for layer, entries in data["layers"].items():
                    for entry in entries:
                        ns, path = split(entry.get("texture", ""))
                        if not self.has(f"{ns}:entity/equipment/{layer}/{path}", self.textures, "textures"):
                            self.error(f"{name}: texture {ns}:entity/equipment/{layer}/{path} does not exist")

    def check_sounds(self):
        files = self.files("sounds", ".ogg")
        for name, data in self.json.items():
            m = re.match(r"^assets/([^/]+)/sounds\.json$", name)
            if not m or not isinstance(data, dict):
                continue
            for event, body in data.items():
                sounds = body.get("sounds", []) if isinstance(body, dict) else []
                if not sounds:
                    self.warn(f"{name}: {event} has no sounds")
                for s in sounds:
                    entry = s if isinstance(s, dict) else {"name": s}
                    ns, path = split(entry.get("name", ""))
                    if entry.get("type") != "event" and ns in self.namespaces and f"{ns}:{path}" not in files:
                        self.error(f"{name}: {event} plays {ns}:{path}, which does not exist")

    def check_metadata(self):
        if "pack.mcmeta" not in self.names and (self.loader == "forge" or (self.loader, self.mc) == ("neoforge", "1.20.1")):
            self.error("there is no pack.mcmeta, so the loader skips the mod's assets and data")
        toml = "" if self.loader == "fabric" else next((self.zip.read(n).decode("utf-8", "replace") for n in ("META-INF/neoforge.mods.toml", "META-INF/mods.toml") if n in self.names), "")
        if self.loader == "fabric":
            told = self.json.get("fabric.mod.json", {}).get("version")
        else:
            mods = re.search(r"(?ms)^\s*\[\[mods\]\](.*?)(?=^\s*\[|\Z)", toml)
            found = re.search(r"""(?m)^\s*version\s*=\s*["']([^"']+)""", mods.group(1)) if mods else None
            told = found.group(1) if found else None
        if told and self.file_version and re.fullmatch(r"\d{4}\.\d+\.\d+", self.file_version) and told not in (self.file_version, "${file.jarVersion}"):
            self.error(f"the mod says it is {told}, the file is {self.file_version}")
        if self.loader == "forge" and self.mc == "1.20.1" and "neoforge" in self.also:
            for block in re.split(r"(?m)^\s*(?=\[\[)", toml):
                low = re.search(r"""versionRange\s*=\s*["'][\[(]([\d.]+)""", block)
                if re.search(r"""modId\s*=\s*["']forge["']""", block) and low and version(low.group(1)) > (47, 1):
                    self.error(f"NeoForge 1.20.1 runs this jar as Forge 47.1, but it asks for Forge {low.group(1)}")
            for name in self.names:
                if name.endswith(".class"):
                    data = self.zip.read(name)
                    context = "(Lnet/minecraftforge/fml/javafmlmod/FMLJavaModLoadingContext;)V"
                    if b"Lnet/minecraftforge/fml/common/Mod;" in data and context.encode() in data and any(m[1:3] == ("<init>", context) for m in ClassFile(data).members):
                        self.error(f"{name[:-6]} takes FMLJavaModLoadingContext, which NeoForge 1.20.1, where this jar also runs, does not pass in")
        if self.loader == "neoforge" and self.v26 and "META-INF/neoforge.mods.toml" in self.names:
            if re.search(r"(?m)^\s*logoFile\s*=", self.zip.read("META-INF/neoforge.mods.toml").decode("utf-8", "replace")):
                self.error("neoforge.mods.toml uses logoFile, a startup warning screen on 26.x; use iconFile or bannerFile")

    # --- code

    def check_code(self):
        classes = {}
        rename = None
        if self.loader == "fabric" and not self.v26:
            # Fabric jars for 1.x call Screen net/minecraft/class_437. Moving the client-only ones to net/minecraft/client/ lets the checks below see them.
            client = set(vanilla(self.mc)["client_classes"])
            rename = lambda text: FABRIC_NAME.sub(lambda n: f"net/minecraft/client/class_{n[1]}" if int(n[1]) in client else n[0], text)
        for name in self.names:
            if name.endswith(".class") and not name.startswith("META-INF/"):
                try:
                    c = ClassFile(self.zip.read(name), rename)
                except (ValueError, IndexError, TypeError):
                    self.warn(f"{name} could not be read")
                    continue
                classes[c.name] = c
        refs = {n: c.refs() for n, c in classes.items()}
        self.check_loader_code(classes, refs)
        self.check_names(classes, refs)
        roots, client_mixins = self.check_mixins(classes)
        self.bus = set()
        for e in self.entrypoints:
            roots.setdefault(e, "server entrypoint")
        for name, c in classes.items():
            for kind, values in c.annotations:
                short, side = kind.rsplit("/", 1)[-1].rsplit("$", 1)[-1], values.get("dist", values.get("value"))
                sides = side if isinstance(side, list) else [side]
                if short == "Mod" and "CLIENT" not in sides:
                    roots.setdefault(name, "@Mod class")
                elif short in ("EventBusSubscriber", "SubscribeEvent") and "CLIENT" not in (values.get("value") or []):
                    roots.setdefault(name, "event subscriber for both sides")
                    self.bus.add(name)
        self.check_sides(classes, refs, roots, client_mixins)

    def check_sides(self, classes, refs, roots, client_mixins):
        def direct(name):
            return sorted(r for r in refs[name] if r.startswith(CLIENT))

        def signatures(name):
            return sorted({t for _, _, d, *_ in classes[name].members for t in DESC.findall(d) if t.startswith(CLIENT)})
        from_, queue = {r: None for r in roots if r in classes}, [r for r in roots if r in classes]
        while queue:
            at = queue.pop()
            for r in refs[at]:
                if r in classes and r not in from_ and r not in client_mixins and not CLIENT_PLACE.search(r):
                    from_[r] = at
                    queue.append(r)
        def is_client(name):
            """Whether this class of ours is a client class by what it extends."""
            while name in classes:
                name = classes[name].supers[0]
            return name.startswith(CLIENT)

        def client_parents(name):
            out = set()
            while name in classes:
                name = classes[name].supers[0]
                out.add(name)
            return out
        def read_by_bus(c):
            """Client types an event bus loads from a class it is given: Forge 1.x reads its public methods, the others read all of them."""
            public = self.loader == "forge" and self.mc.startswith("1.")
            return sorted({t for kind, _, d, _, is_public in c.members if kind == "method" and (is_public or not public) for t in DESC.findall(d) if t.startswith(CLIENT)})

        def for_client(c):
            """Whether most of the events a class listens to are client events. Such a class is registered on the client only."""
            events = [d for _, _, d, notes, _ in c.members if any(k.endswith("/SubscribeEvent") for k, _ in notes)]
            return sum(bool(re.search(r"/client/|\$Client|/Client", d)) for d in events) * 2 > len(events)

        for name in sorted(from_):
            c = classes[name]
            if any(k.endswith(("/OnlyIn", "/Environment")) for k, _ in c.annotations):
                continue
            who = f"{name.replace('/', '.')} ({roots[name]})" if name in roots else f"{name.replace('/', '.')} (used by {from_[name].replace('/', '.')})"
            shown, used = signatures(name), direct(name)
            # An event bus reads every method of a class it is given, which loads the types they name.
            on_bus = name in self.bus or any(k.endswith("/SubscribeEvent") for m in c.members for k, _ in m[3])
            # The verifier loads both sides of an assignment, so handing our own Screen to a method that wants a Screen loads Screen.
            wanted = {t for _, _, d in c.calls() if d.startswith("(") for t in DESC.findall(d.split(")")[0]) if t.startswith(CLIENT)}
            passed = sorted(r for r in refs[name] if r in classes and wanted & client_parents(r))
            if is_client(name):
                self.warn(f"{who} is a client class outside a client package; check that no common code loads it")
            elif on_bus and read_by_bus(c) and (name in roots or not for_client(c)):
                self.error(f"{who} listens to events and has client classes in its method types: {self.short(read_by_bus(c))}. A dedicated server crashes when the event bus reads it; move that code to a client-only class")
            elif passed:
                self.error(f"{who} passes our client classes to Minecraft: {self.short(passed)}. The JVM loads them to verify this class, which crashes a dedicated server; call them through a client-only class")
            elif used or shown:
                self.warn(f"{who} uses client classes: {self.short(used or shown)}. Safe only while that code never runs on a server")

    @staticmethod
    def short(names):
        return ", ".join(n.rsplit("/", 1)[-1] for n in names[:4]) + (" ..." if len(names) > 4 else "")

    def check_mixins(self, classes):
        """Returns ({common mixin: why}, {client mixins})."""
        roots, client = {}, set()
        for config in sorted(n for n in self.json if "/" not in n and n.endswith(".json") and "mixins" in n):
            if config not in self.mixins:
                self.error(f"{config} is in the jar but nothing registers it, so its mixins never load")
        for config, side in self.mixins.items():
            data = self.json.get(config)
            if not isinstance(data, dict):
                self.error(f"mixin config {config} is registered but not in the jar")
                continue
            if not data.get("minVersion") and not data.get("requiredFeatures"):
                self.error(f"{config} has no minVersion, which logs an error at startup")
            package = data.get("package", "").replace(".", "/")
            listed = set()
            for part in ("mixins", "client", "server"):
                for m in data.get(part, []):
                    full = f"{package}/{m.replace('.', '/')}"
                    listed.add(full)
                    if full not in classes:
                        self.error(f"{config} lists {m}, which is not in the jar")
                    elif part == "client" or side == "client":
                        client.add(full)
                    else:
                        targets = [t for k, v in classes[full].annotations if k.endswith("/Mixin")
                                   for t in [*(DESC.findall(" ".join(x for x in v.get("value", []) if isinstance(x, str)))),
                                             *(x.replace(".", "/") for x in v.get("targets", []) if isinstance(x, str))]]
                        if any(t.startswith(CLIENT) for t in targets):
                            self.error(f"{config} lists {m} for both sides, but it changes a client class; move it to \"client\"")
                            client.add(full)
                        else:
                            roots[full] = "mixin for both sides"
            for name, c in classes.items():
                if package and name.startswith(package + "/") and name not in listed and any(k.endswith("/Mixin") for k, _ in c.annotations):
                    if not any(name.startswith(d.get("package", "?").replace(".", "/") + "/") and name[len(d["package"]) + 1:].replace("/", ".") in
                               [*d.get("mixins", []), *d.get("client", []), *d.get("server", [])] for d in map(self.json.get, self.mixins) if isinstance(d, dict)):
                        self.warn(f"mixin {name.replace('/', '.')} is not listed in {config}, so it never loads")
        return roots, client

    def check_loader_code(self, classes, refs):
        banned = OTHER_LOADER[self.loader]
        if self.mc == "1.20.1" and self.loader == "neoforge":
            banned = ("net/neoforged/neoforge/", "net/fabricmc/")
        hits = collections.defaultdict(list)
        for name in sorted(classes):
            for prefix in banned:
                if any(r.startswith(prefix) for r in refs[name]):
                    hits[prefix].append(name.replace("/", "."))
        for prefix, names in hits.items():
            self.warn(f"{len(names)} class(es) use another loader's code ({prefix.rstrip('/')}): {', '.join(names[:4])}{' ...' if len(names) > 4 else ''}")

    def check_names(self, classes, refs):
        """The jar must use the names the real game has, not the ones the dev run has."""
        if self.loader == "fabric":
            named = {r for rs in refs.values() for r in rs if r.startswith("net/minecraft/")}
            inter = {r for r in named if r.startswith("net/minecraft/class_")}
            if self.mc.startswith("26") and inter:
                self.error(f"uses intermediary names ({sorted(inter)[0]}), which Minecraft {self.mc} does not have")
            elif not self.mc.startswith("26") and len(named) > 3 and len(inter) < len(named) / 2:
                self.error(f"was not remapped: {len(named) - len(inter)} of {len(named)} Minecraft classes have development names")
        elif self.mc == "1.20.1":
            calls = {(o, n) for c in classes.values() for o, n, _ in c.calls() if o.startswith("net/minecraft/") and not n.startswith("<")}
            srg = {x for x in calls if re.match(r"^[mf]_\d+_$", x[1])}
            if len(calls) > 5 and len(srg) < len(calls) / 2:
                self.error(f"was not reobfuscated: only {len(srg)} of {len(calls)} Minecraft members have real-game names, so 1.20.1 crashes with NoSuchMethodError")

    def run(self):
        for step in (self.check_metadata, self.check_folders, self.check_recipes, self.check_loot_and_tags, self.check_models, self.check_sounds, self.check_code):
            step()
        return sorted(set(self.found))


@functools.lru_cache(None)
def flickering(elements):
    """Clashing faces of a model; the same model is in the jar of every build."""
    return sum(1 for _ in zfight.clashes(json.loads(elements)))


def split_ns(name):
    return name.split("/")[1]


def settings(root):
    path = root / ".github" / "mod.json" if root else None
    return json.loads(path.read_text(encoding="utf-8")) if path and path.is_file() else {}


def ignores(root):
    rules = settings(root).get("mod_lint", {}).get("ignore", [])
    for r in rules:
        if not r.get("reason", "").strip():
            sys.exit(f"mod_lint ignore \"{r.get('match')}\" has no reason")
    return [re.compile(r["match"]) for r in rules]


def lint_jar(jar, root=None, target=None):
    """(findings, ignored count) of one jar."""
    m = JAR_NAME.search(Path(jar).name)
    if target is None and not m:
        sys.exit(f"{Path(jar).name} is not named <mod>-<loader>-mc<minecraft>-<version>.jar")
    loader, mc = target or (m.group(1), m.group(2))
    if any(re.fullmatch(rf"(?:.*/)?(?:{loader}-{re.escape(mc)}|mc{re.escape(mc)}/{loader})", d) for d in settings(root).get("jar_from", {})):
        return [("NOTE", "NOT CHECKED: players get another build's jar instead of this one")], 0
    config = settings(root)
    found = Lint(jar, loader, mc, config.get("asset_lint", {}).get("not_blocks", []), config.get("curseforge", {}).get("also_loaders", {}).get(f"{loader}-{mc}", [])).run()
    skip = ignores(root)
    kept = [f for f in found if not any(p.search(f[1]) for p in skip)]
    return kept, len(found) - len(kept)


def built(root):
    """The newest shippable jar of every module of a mod."""
    best = {}
    for pattern in ("*/build/libs/*.jar", "versions/*/*/build/libs/*.jar", "build/release/*.jar", "versions/*/build/libs/*.jar"):
        for p in root.glob(pattern):
            m = JAR_NAME.search(p.name)
            if m and not SKIP_JAR.search(p.name) and re.fullmatch(r"\d{4}\.\d+\.\d+", m.group(3)):
                key = m.group(1), m.group(2)
                if key == ("neoforge", "1.20.1"):
                    continue  # NeoForge 1.20.1 runs the Forge jar, which is the one that ships
                if key not in best or version(m.group(3)) > version(JAR_NAME.search(best[key].name).group(3)):
                    best[key] = p
    return [best[k] for k in sorted(best)]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("jars", nargs="*", type=Path)
    ap.add_argument("--built", type=Path, metavar="MOD")
    ap.add_argument("--root", type=Path, help="the mod's folder, for its ignore list")
    ap.add_argument("--mode", choices=["report", "block"], default="block")
    ap.add_argument("--errors-only", action="store_true")
    args = ap.parse_args()
    root = args.root or args.built
    jars = args.jars or (built(args.built) if args.built else [])
    if not jars:
        sys.exit("no jars to check")
    errors, lines = 0, collections.OrderedDict()
    for jar in jars:
        found, skipped = lint_jar(jar, root)
        errors += sum(level == "ERROR" for level, _ in found)
        label = "-".join(JAR_NAME.search(jar.name).groups()[:2])
        print(f"{jar.name}: {sum(l == 'ERROR' for l, _ in found)} error(s), {sum(l == 'WARN' for l, _ in found)} warning(s)" + (f", {skipped} ignored" if skipped else ""))
        for f in found:
            lines.setdefault(f, []).append(label)
    for (level, text), where in sorted(lines.items(), key=lambda x: x[0]):
        if level != "WARN" or not args.errors_only:
            print(f"{level}: {text} [{', '.join(where)}]")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary and errors:
        shown = [f"- {t} ({', '.join(w)})" for (l, t), w in sorted(lines.items(), key=lambda x: x[0]) if l == "ERROR"]
        with open(summary, "a", encoding="utf-8") as out:
            out.write(f"### Jar checks: {errors} error(s)\n" + "\n".join(shown[:60]) + ("\n- ..." if len(shown) > 60 else "") + "\n\n")
    if errors and args.mode == "report":
        print("report only: these do not fail the build yet")
    sys.exit(1 if errors and args.mode == "block" else 0)


if __name__ == "__main__":
    main()

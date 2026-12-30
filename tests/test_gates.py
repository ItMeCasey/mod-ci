import json
import struct
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import log_gate  # noqa: E402
import maven_jars  # noqa: E402
import mod_lint  # noqa: E402


def class_bytes(name, sup="java/lang/Object", methods=(), refs=(), calls=(), note=None):
    """A tiny .class file: enough constant pool, members and one annotation for the sided checks."""
    pool, index = [], {}

    def add(key, data, size=1):
        if key not in index:
            pool.append(data)
            index[key] = len(pool)
        return index[key]

    def utf(s):
        return add(("u", s), b"\x01" + struct.pack(">H", len(s)) + s.encode())

    def cls(s):
        return add(("c", s), b"\x07" + struct.pack(">H", utf(s)))
    this, parent = cls(name), cls(sup)
    for r in refs:
        cls(r)
    for owner, member, desc in calls:
        nat = add(("n", member, desc), b"\x0c" + struct.pack(">HH", utf(member), utf(desc)))
        add(("m", owner, member, desc), b"\x0a" + struct.pack(">HH", cls(owner), nat))
    body = b""
    for member, desc in methods:
        body += struct.pack(">HHHH", 1, utf(member), utf(desc), 0)
    attrs = struct.pack(">H", 0)
    if note:
        data = struct.pack(">HHH", 1, utf(f"L{note};"), 0)
        attrs = struct.pack(">HHI", 1, utf("RuntimeVisibleAnnotations"), len(data)) + data
    head = b"\xca\xfe\xba\xbe" + struct.pack(">HHH", 0, 65, len(pool) + 1) + b"".join(pool)
    return head + struct.pack(">HHHHH", 0x21, this, parent, 0, 0) + struct.pack(">H", len(methods)) + body + attrs


TOML = '[[mods]]\nmodId="demo"\n[[dependencies.demo]]\nmodId="barelycore"\ntype="required"\n'


class JarChecks(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def lint(self, files, mc="26.3", loader="neoforge", settings=None):
        jar = self.root / f"demo-{loader}-mc{mc}-2026.12.1.jar"
        base = {"META-INF/neoforge.mods.toml": TOML, "assets/demo/lang/en_us.json": {"item.demo.gear": "Gear"},
                "assets/demo/items/gear.json": {"model": {"type": "minecraft:model", "model": "demo:item/gear"}},
                "assets/demo/models/item/gear.json": {"parent": "item/generated", "textures": {"layer0": "demo:item/gear"}},
                "assets/demo/textures/item/gear.png": b"png"}
        with zipfile.ZipFile(jar, "w") as z:
            for name, data in {**base, **files}.items():
                if data is not None:
                    z.writestr(name, json.dumps(data) if isinstance(data, dict) else data)
        if settings:
            (self.root / ".github").mkdir(exist_ok=True)
            (self.root / ".github" / "mod.json").write_text(json.dumps(settings))
        return [f"{level}: {text}" for level, text in mod_lint.lint_jar(jar, self.root)[0]]

    def test_metadata_version_differs_from_the_file(self):
        self.assertEqual(self.lint({"META-INF/neoforge.mods.toml": TOML.replace('modId="demo"\n', 'modId="demo"\nversion="2026.12.1"\n', 1)}), [])
        found = self.lint({"META-INF/neoforge.mods.toml": TOML.replace('modId="demo"\n', 'modId="demo"\nversion="2026.11.9"\n', 1)})
        self.assertEqual(found, ["ERROR: the mod says it is 2026.11.9, the file is 2026.12.1"])

    def test_forge_1_20_1_jar_that_neoforge_runs_too(self):
        toml = TOML + '[[dependencies.demo]]\nmodId="forge"\nversionRange="[47.3.10,)"\n'
        files = {"META-INF/neoforge.mods.toml": None, "META-INF/mods.toml": toml, "pack.mcmeta": "{}"}
        shared = {"id": "demo", "curseforge": {"also_loaders": {"forge-1.20.1": ["neoforge"]}}}
        self.assertFalse([x for x in self.lint(files, "1.20.1", "forge", {"id": "demo"}) if "NeoForge 1.20.1" in x])
        self.assertTrue([x for x in self.lint(files, "1.20.1", "forge", shared) if "asks for Forge 47.3.10" in x])
        files["META-INF/mods.toml"] = toml.replace("47.3.10", "47")
        self.assertFalse([x for x in self.lint(files, "1.20.1", "forge", shared) if "NeoForge 1.20.1" in x])

    def test_forge_1_20_1_constructor_that_neoforge_cannot_call(self):
        context = "(Lnet/minecraftforge/fml/javafmlmod/FMLJavaModLoadingContext;)V"
        files = {"META-INF/neoforge.mods.toml": None, "META-INF/mods.toml": TOML, "pack.mcmeta": "{}"}
        shared = {"id": "demo", "curseforge": {"also_loaders": {"forge-1.20.1": ["neoforge"]}}}
        for method, bad in (("<init>", True), ("register", False)):
            files["demo/Demo.class"] = class_bytes("demo/Demo", methods=[(method, context)], note="net/minecraftforge/fml/common/Mod")
            self.assertEqual(bool([x for x in self.lint(files, "1.20.1", "forge", shared) if "FMLJavaModLoadingContext" in x]), bad)

    def test_neoforge_1_20_1_needs_pack_mcmeta(self):
        files = {"META-INF/neoforge.mods.toml": None, "META-INF/mods.toml": TOML}
        self.assertTrue([x for x in self.lint(files, "1.20.1") if "no pack.mcmeta" in x])

    def recipe(self, data, **kw):
        folder = "recipes" if kw.get("mc") == "1.20.1" else "recipe"
        return self.lint({f"data/demo/{folder}/x.json": data}, **kw)

    def shapeless(self, ingredient, result=None, **more):
        return {"type": "minecraft:crafting_shapeless", "ingredients": [ingredient], "result": result or {"id": "demo:gear"}, **more}

    def one(self, found, text):
        self.assertEqual(len(found), 1, found)
        self.assertIn(text, found[0])

    def test_clean(self):
        self.assertEqual(self.recipe(self.shapeless("minecraft:stone")), [])
        self.assertEqual(self.recipe(self.shapeless("#c:ingots/iron")), [])
        self.assertEqual(self.recipe(self.shapeless({"item": "minecraft:stone"}), mc="1.21.1"), [])

    def test_recipe_formats_by_version(self):
        self.one(self.recipe(self.shapeless("minecraft:stone"), mc="1.21.1"), "must be an object")
        self.one(self.recipe(self.shapeless({"item": "minecraft:stone"})), "old object form")
        self.one(self.recipe(self.shapeless("minecraft:stone", {"item": "demo:gear"})), 'the result needs "id"')

    def test_recipe_names(self):
        self.one(self.recipe(self.shapeless("minecraft:ston")), "does not exist in Minecraft 26.3")
        self.one(self.recipe(self.shapeless("demo:cog")), "is not in this mod")
        self.one(self.recipe(self.shapeless("#demo:gears")), "tag #demo:gears does not exist")

    def test_other_mods_need_a_condition(self):
        self.one(self.recipe(self.shapeless("other:rod")), "no load condition")
        self.one(self.recipe({"type": "demo:pressing", "input": "other:rod", "result": "demo:gear"}), "no load condition")
        self.assertEqual(self.recipe(self.shapeless("other:rod", **{"neoforge:conditions": [{"type": "neoforge:mod_loaded", "modid": "other"}]})), [])
        self.assertEqual(self.recipe(self.shapeless("barelycore:wrench")), [])

    def test_pattern_and_key(self):
        found = self.recipe({"type": "minecraft:crafting_shaped", "pattern": ["AB"], "key": {"A": "minecraft:stone", "C": "minecraft:dirt"}, "result": {"id": "demo:gear"}})
        self.assertEqual(len(found), 2, found)

    def test_folder_of_another_version(self):
        self.one(self.lint({"data/demo/recipes/x.json": self.shapeless("minecraft:stone")}), "its folder is recipe/")

    def test_models(self):
        self.one(self.lint({"assets/demo/textures/item/gear.png": None}), "texture demo:item/gear (layer0) does not exist")
        self.one(self.lint({"assets/demo/models/item/gear.json": None}), "model demo:item/gear does not exist")
        self.one(self.lint({"assets/demo/items/gear.json": None}), "has no assets/demo/items/gear.json")
        block = {"assets/demo/lang/en_us.json": {"item.demo.gear": "Gear", "block.demo.box": "Box"}, "data/demo/loot_table/blocks/box.json": {}}
        self.one(self.lint(block), "block demo:box has no blockstates/box.json")
        cube = {**block, "assets/demo/blockstates/box.json": {"variants": {"": {"model": "demo:block/box"}}}}
        self.one(self.lint({**cube, "assets/demo/models/block/box.json": {"parent": "block/cube_all"}}), "never sets texture #all")

    def test_file_name_minecraft_rejects(self):
        self.assertTrue(any("New_Gear.png: Minecraft ignores" in f for f in self.lint({"assets/demo/textures/item/New_Gear.png": b"png"})))
        self.assertFalse(any("Minecraft ignores" in f for f in self.lint({"assets/demo/README.md": b"x"})))

    def test_names_and_models_nothing_uses(self):
        lang = {"item.demo.gear": "Gear", "item.demo.plate": "%s Plate", "block.demo.old_box": "Old Box"}
        self.assertEqual(self.lint({"assets/demo/lang/en_us.json": lang}), ["WARN: en_us names block demo:old_box, which nothing else in the jar mentions"])
        # the code registers it, so its files are missing
        code = {"demo/Blocks.class": class_bytes("demo/Blocks", refs=["old_box"])}
        self.one(self.lint({"assets/demo/lang/en_us.json": lang, **code}), "ERROR: block demo:old_box has no blockstates/old_box.json")
        part = {"assets/demo/models/item/part/rod.json": {"parent": "minecraft:item/generated", "textures": {"layer0": "demo:item/none"}}}
        self.one(self.lint(part), "WARN: assets/demo/models/item/part/rod.json: texture demo:item/none (layer0) does not exist, and nothing uses this model")
        self.one(self.lint({**part, "demo/Parts.class": class_bytes("demo/Parts", refs=["part/"])}), "ERROR: assets/demo/models/item/part/rod.json")

    def test_old_fabric_names(self):
        # class_437 is Screen: a server class that passes our own screen to the game makes the server load Screen
        screen = class_bytes("demo/MainScreen", sup="net/minecraft/class_437")
        def init(*calls, refs=()):
            return {"fabric.mod.json": {"id": "demo", "entrypoints": {"main": ["demo.Main"]}}, "META-INF/neoforge.mods.toml": None, "demo/MainScreen.class": screen,
                    "demo/Main.class": class_bytes("demo/Main", refs=refs, calls=calls)}
        self.one([f for f in self.lint(init(("net/minecraft/class_310", "method_1507", "(Lnet/minecraft/class_437;)V"), refs=["demo/MainScreen"]), mc="1.21.1", loader="fabric") if f.startswith("ERROR")],
                 "passes our client classes to Minecraft: MainScreen")
        self.assertEqual([f for f in self.lint(init(), mc="1.21.1", loader="fabric") if f.startswith(("ERROR", "NOTE"))], [])

    def test_forge_needs_a_pack_file(self):
        self.assertTrue(any("no pack.mcmeta" in f for f in self.lint({}, loader="forge")))
        self.assertFalse(any("no pack.mcmeta" in f for f in self.lint({"pack.mcmeta": {}}, loader="forge")))

    def test_faces_in_the_same_plane(self):
        def model(top):
            box = lambda a, b: {"from": a, "to": b, "faces": {"up": {"texture": "#layer0"}}}
            return {"assets/demo/models/item/gear.json": {"textures": {"layer0": "demo:item/gear"}, "elements": [box([0, 0, 0], [8, 8, 8]), box([4, 0, 4], [12, top, 12])]}}
        self.one(self.lint(model(8)), "faces in the same plane")
        self.assertEqual(self.lint(model(9)), [])

    def test_jar_that_players_never_get(self):
        broken = {"assets/demo/textures/item/gear.png": None}
        self.assertEqual(self.lint(broken, settings={"id": "demo", "jar_from": {"neoforge-26.3": "forge-26.3"}}), ["NOTE: NOT CHECKED: players get another build's jar instead of this one"])
        self.assertEqual(len(self.lint(broken, settings={"id": "demo", "jar_from": {"neoforge-26.2": "forge-26.2"}})), 1)

    def test_ignore_needs_a_reason(self):
        rule = {"match": "other:rod"}
        with self.assertRaises(SystemExit):
            self.recipe(self.shapeless("other:rod"), settings={"id": "demo", "mod_lint": {"ignore": [rule]}})
        self.assertEqual(self.recipe(self.shapeless("other:rod"), settings={"id": "demo", "mod_lint": {"ignore": [{**rule, "reason": "x"}]}}), [])

    def test_sided_event_class(self):
        gui = "(Lnet/minecraft/client/gui/GuiGraphics;)V"
        files = {"demo/Hooks.class": class_bytes("demo/Hooks", methods=[("lambda$draw$0", gui)], note="net/neoforged/fml/common/EventBusSubscriber")}
        self.one(self.lint(files), "A dedicated server crashes when the event bus reads it")

    def test_sided_screen_passed_from_common_code(self):
        files = {"demo/Main.class": class_bytes("demo/Main", refs=["demo/Init"], note="net/neoforged/fml/common/Mod"),
                 "demo/Init.class": class_bytes("demo/Init", refs=["demo/client/Panel"],
                                                calls=[("net/minecraft/client/Minecraft", "setScreen", "(Lnet/minecraft/client/gui/screens/Screen;)V")]),
                 "demo/client/Panel.class": class_bytes("demo/client/Panel", sup="net/minecraft/client/gui/screens/Screen")}
        self.one(self.lint(files), "passes our client classes to Minecraft: Panel")
        # the same call behind a client-only class is right
        files["demo/Init.class"] = class_bytes("demo/Init", refs=["demo/client/Open"])
        files["demo/client/Open.class"] = class_bytes("demo/client/Open", refs=["demo/client/Panel"])
        self.assertEqual(self.lint(files), [])

    def test_mixins(self):
        config = {"package": "demo.mixin", "minVersion": "0.8", "mixins": ["A"]}
        classes = {"demo/mixin/A.class": class_bytes("demo/mixin/A")}
        self.one(self.lint({"demo.mixins.json": config, **classes}), "nothing registers it")
        toml = {"META-INF/neoforge.mods.toml": TOML + '[[mixins]]\nconfig="demo.mixins.json"\n'}
        self.assertEqual(self.lint({**toml, "demo.mixins.json": config, **classes}), [])
        self.one(self.lint({**toml, "demo.mixins.json": config}), "lists A, which is not in the jar")
        self.one(self.lint({**toml, "demo.mixins.json": {**config, "minVersion": None}, **classes}), "has no minVersion")


class MavenJars(unittest.TestCase):
    def test_newest_of_each_build(self):
        self.assertEqual(maven_jars.newest(["26.3-forge-2026.12.9", "26.3-forge-2026.12.10", "1.21.1-neoforge-2026.11.2", "maven"]),
                         {("forge", "26.3"): "2026.12.10", ("neoforge", "1.21.1"): "2026.11.2"})


class LogGate(unittest.TestCase):
    def gate(self, text, expected=()):
        noise = log_gate.rules(json.loads((log_gate.HERE / "log_ignore.json").read_text(encoding="utf-8")), "x")
        return log_gate.problems(text, noise, log_gate.rules(expected, "x"), ["demo"])

    def test_clean_and_noise(self):
        self.assertEqual(self.gate("[12:00:00] [main/INFO] [demo/]: hello\n[12:00:00] [Server thread/WARN] [minecraft/Commands]: Ambiguity between arguments [a] and [b]"), [])

    def test_our_mod_is_never_noise(self):
        [p] = self.gate("[12:00:00] [Render thread/WARN] [minecraft/X]: Unable to play empty soundEvent: minecraft:x from demo:gear")
        self.assertTrue(p[1])

    def test_self_test_results_are_not_part_of_the_line_above(self):
        slow = "[12:00:00] [Server thread/WARN] [minecraft/MinecraftServer]: Can't keep up! Is the server overloaded? Running 2024ms or 40 ticks behind"
        self.assertEqual(self.gate(slow + "\nSELFTEST PASS demo:cow drops meat"), [])
        [p] = self.gate("[12:00:00] [Server thread/WARN] [demo/]: broke\nSELFTEST PASS demo:cow drops meat")
        self.assertEqual((p[0], p[2], p[4]), ("WARN", "broke", []))

    def test_update_site_out_of_reach(self):
        line = "[12:00:00] [Forge Version Check/WARN] [ne.mi.fm.VersionChecker/]: Failed to process update information\n"
        self.assertEqual(self.gate(line + "java.net.http.HttpConnectTimeoutException: HTTP connect timed out"), [])
        self.assertEqual(len(self.gate(line + "com.google.gson.JsonSyntaxException: not an object")), 1)

    def test_only_another_mods_content_is_noise(self):
        for what, count in (("evilcraft:broom", 0), ("demo:broom", 1), ("minecraft:broom", 1), ("heirloomfields:broom", 1)):
            for line in (f"Missing textures in model {what}#inventory:", f"Unused frames in sprite {what}: [2, 3]", f"Unknown recipe category: {what}/x",
                         f"Unresolved texture references in {what}:", f"Missing texture references in model {what}:", f"Condition 1 for property x on Block{{{what}}} is always true",
                         f"Recipe ResourceKey[minecraft:recipe / {what}] has null recipe book category, using fallback CRAFTING_MISC."):
                self.assertEqual(len(self.gate("[12:00:00] [Render thread/WARN] [minecraft/X]: " + line)), count, line)

    def test_emi_about_other_mods(self):
        def emi(text):
            return len(self.gate("[12:00:00] [Thread-1/ERROR] [EMI/]: [EMI] " + text))
        missing = " not present in recipe manager. Consider prefixing its path with '/' if it is synthetic."
        for text, count in (("Untranslated tag #mekanism:alloys", 0), ("Untranslated tag #forge:brine", 0), ("Untranslated tag #demo:juice", 1), ("Untranslated tag #c:juice", 0),
                            ("Recipe emi:brewing/item/x" + missing, 0), ("Recipe demo:imported/x" + missing, 1), ("Recipe heirloomfields:info/x" + missing, 1),
                            ("2 recipes loaded with the same id: jei:/mekanism/x", 0), ("2 recipes loaded with the same id: jei:/demo/x", 1)):
            self.assertEqual(emi(text), count, text)

    def test_shared_tags_the_mod_adds_to(self):
        noise = log_gate.rules(json.loads((log_gate.HERE / "log_ignore.json").read_text(encoding="utf-8")), "x")
        for tag, count in (("c:juice", 1), ("c:juice/apple", 0), ("c:tea", 0)):
            line = f"[12:00:00] [Thread-1/ERROR] [EMI/]: [EMI] Untranslated tag #{tag}"
            self.assertEqual(len(log_gate.problems(line, noise, (), ["demo"], {"c:juice"})), count, tag)

    def test_loading_warnings_of_other_mods(self):
        head = "[12:00:00] [Render thread/WARN] [net.neoforged.neoforge.client.loading.ClientModLoader/LOADING]: "
        line = head + "Mod %s uses the deprecated `logoFile` property; change to `bannerFile` and/or (for square icons) `iconFile`"
        self.assertEqual(self.gate(head + "Mods loaded with 3 warning(s)\n" + line % "wthit"), [])
        for mod in ("demo", "barelycore"):
            self.assertEqual(len(self.gate(line % mod)), 1)

    def test_slow_loading_of_other_mods(self):
        for mod, count in (("waila", 0), ("demo", 1)):
            self.assertEqual(len(self.gate(f"[12:00:00] [main/WARN] [ne.mi.fm.DeferredWorkQueue/LOADING]: Mod '{mod}' took 1.471 s to run a deferred task.")), count)

    def test_only_the_known_empty_height_range(self):
        line = "[12:00:00] [Worker-Main-6/WARN] [minecraft/UniformHeight]: Empty height range: "
        self.assertEqual(self.gate(line + "[25 absolute--8 absolute]"), [])
        self.assertEqual(len(self.gate(line + "[40 absolute-10 absolute]")), 1)

    def test_mixins_for_absent_mods(self):
        line = "[12:00:00] [main/WARN] [mixin/]: @Mixin target xaero.map.gui.GuiMap was not found %s.mixins.json:compat.Map"
        self.assertEqual(self.gate(line % "create"), [])
        self.assertEqual(len(self.gate(line % "demo")), 1)

    def test_formats(self):
        for line in ("[23Dec2026 10:05:25.657] [modloading-worker-0/ERROR] [net.x.Y/LOADING]: broke",
                     "[12:00:00] [main/ERROR] (FabricLoader/Mixin) broke", "\x1b[31m[12:00:00] [main/ERROR] [x/]: broke\x1b[m"):
            [p] = self.gate(line)
            self.assertEqual((p[0], p[2]), ("ERROR", "broke"))

    def test_repeats_are_one_problem(self):
        text = "\n".join(f"[12:00:00] [Worker/WARN] [minecraft/ModelManager]: Missing model for variant: 'Block{{demo:juice}}[level={i}]'" for i in range(16))
        [p] = self.gate(text)
        self.assertEqual(p[3], 16)

    def test_deprecation_at_info_and_in_detail(self):
        self.assertEqual(self.gate("[12:00:00] [main/INFO] [x/]: Mod demo uses the deprecated `logoFile` property")[0][0], "DEPRECATED")
        self.assertEqual(self.gate("[12:00:00] [main/INFO] [x/]: Loading warnings encountered:\n - Mod demo uses the deprecated `logoFile` property")[0][0], "DEPRECATED")

    def test_crash_even_at_info(self):
        self.assertEqual(self.gate("[12:00:00] [main/INFO] [x/]: Crash report saved to: y")[0][0], "CRASH")

    def test_expected(self):
        line = "[12:00:00] [main/ERROR] [demo/]: skipped demo_broken:bad"
        self.assertEqual(self.gate(line, [{"match": "demo_broken:", "reason": "the self test loads it"}]), [])
        with self.assertRaises(SystemExit):
            self.gate(line, [{"match": "demo_broken:"}])


if __name__ == "__main__":
    unittest.main()

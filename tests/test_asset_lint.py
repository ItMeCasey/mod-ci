import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import asset_lint  # noqa: E402


class AssetLint(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.write(".github/mod.json", json.dumps({"id": "demo", "name": "Demo"}))
        self.write("neoforge-26.4/gradle.properties", "")
        self.write("neoforge-26.4/build.gradle", "resources.srcDir '../version-26.4/src/main/resources'\n")

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, path, text):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    def asset(self, path, data):
        self.write(f"version-26.4/src/main/resources/assets/demo/{path}", json.dumps(data))

    def test_clean_mod(self):
        self.asset("lang/en_us.json", {"block.demo.press": "Press", "block.demo.press.tooltip": "x"})
        self.asset("blockstates/press.json", {"variants": {}})
        self.assertEqual(asset_lint.lint(self.root), {})

    def test_block_and_fluid_without_blockstate(self):
        self.asset("lang/en_us.json", {"block.demo.press": "Press"})
        self.write("version-26.4/src/main/java/demo/Demo.java",
                   'BarelyCoreFluids.registerWithoutBucket(ModInfo.ID, "juice", 0x1);\n')
        errors = list(asset_lint.lint(self.root))
        self.assertEqual(len(errors), 2)
        self.assertIn("demo:juice", errors[0])
        self.assertIn("demo:press", errors[1])

    def test_ignored_name(self):
        self.write(".github/mod.json", json.dumps({"id": "demo", "asset_lint": {"not_blocks": ["demo:part"]}}))
        self.asset("lang/en_us.json", {"block.demo.part": "Part"})
        self.assertEqual(asset_lint.lint(self.root), {})

    def test_equipment_without_layers(self):
        self.asset("equipment/powered.json", {"layers": {}})
        [error] = asset_lint.lint(self.root)
        self.assertIn("has no layers", error)

    def test_logo_file_only_on_26(self):
        toml = "src/main/templates/META-INF/neoforge.mods.toml"
        self.write(f"neoforge-26.4/{toml}", '[[mods]]\nlogoFile="a.png"\n')
        self.write(f"neoforge-1.21.1/{toml}", '[[mods]]\nlogoFile="a.png"\n')
        self.write("neoforge-1.21.1/gradle.properties", "")
        [(error, modules)] = asset_lint.lint(self.root).items()
        self.assertIn("logoFile", error)
        self.assertEqual(modules, ["neoforge-26.4"])


if __name__ == "__main__":
    unittest.main()

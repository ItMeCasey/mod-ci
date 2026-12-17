import sys, tempfile, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import description_lint as dl


def labels(text):
    return [kind for _, kind, _ in dl.lint(text)]


class Lint(unittest.TestCase):
    def test_clean_description_passes(self):
        text = "**A crafting table that remembers.**\n\nRequires Barely Core.\n"
        self.assertEqual(dl.lint(text), [])

    def test_loader_names_are_caught(self):
        self.assertIn("loader name", labels("Works on NeoForge and Forge."))
        self.assertIn("loader name", labels("A Fabric port."))

    def test_forge_energy_is_allowed(self):
        self.assertEqual(dl.lint("Takes Forge Energy from any cable."), [])

    def test_versions_are_caught(self):
        self.assertIn("version number", labels("Minecraft 1.21.1 only."))
        self.assertIn("version number", labels("Works on 26.3 and later."))

    def test_install_and_test_notes_are_caught(self):
        self.assertIn("install or test note", labels("Install it in mods/."))
        self.assertIn("install or test note", labels("Tested on a server."))
        self.assertIn("install or test note", labels("42 tests pass."))

    def test_personal_paths_are_caught(self):
        self.assertIn("personal path or old account", labels(r"See C:\Users\casey\x"))
        self.assertIn("personal path or old account", labels("Source: github.com/Drakma/x"))

    def test_long_summary_is_caught(self):
        summary = "**" + " ".join(["word"] * 61) + "**"
        self.assertIn("summary too long", labels(summary))

    def test_missing_file_is_not_a_problem(self):
        missing = Path(tempfile.gettempdir()) / "no-such-description-xyz.md"
        self.assertEqual(dl.main([str(missing), "--mode", "block"]), 0)

    def test_block_mode_fails_and_warn_mode_passes(self):
        with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8") as handle:
            handle.write("Works on NeoForge.\n")
        self.assertEqual(dl.main([handle.name, "--mode", "warn"]), 0)
        self.assertEqual(dl.main([handle.name, "--mode", "block"]), 1)


if __name__ == "__main__":
    unittest.main()

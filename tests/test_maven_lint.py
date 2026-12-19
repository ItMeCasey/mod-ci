import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import maven_lint


class MavenLintTests(unittest.TestCase):
    def check_file(self, content, name="build.gradle"):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "neoforge-26.3" / name
            p.parent.mkdir(parents=True)
            p.write_text(content, encoding="utf-8")
            return maven_lint.lint_root(d)

    def test_clean_file_passes(self):
        errors, warnings = self.check_file(
            "repositories { maven { url = 'https://itmecasey.com/maven' } }\n"
            "dependencies { implementation 'com.itmecasey:barelycore:26.3-neoforge-2026.12.11' }\n"
        )
        self.assertEqual(errors, [])
        self.assertEqual(warnings, [])

    def test_local_maven_blocks(self):
        errors, _ = self.check_file("maven { url = file('../../BarelyCore/local-maven') }\n")
        self.assertTrue(errors)
        self.assertIn("local-maven", errors[0][2])

    def test_worktree_path_blocks(self):
        errors, _ = self.check_file("new File(System.getProperty('user.home'), '.claude/worktrees/BarelyCore/foo')\n")
        self.assertTrue(errors)

    def test_barelycore_local_jar_blocks(self):
        errors, _ = self.check_file("implementation files('libs/barelycore-26.3-neoforge-2026.12.8.jar')\n")
        self.assertTrue(errors)
        self.assertIn("barelycore", errors[0][2])

    def test_maven_local_allowed(self):
        errors, warnings = self.check_file("pluginManagement { repositories { mavenLocal() } }\n", "settings.gradle.kts")
        self.assertEqual(errors, [])
        self.assertEqual(warnings, [])

    def test_legacy_libs_blocks_by_default_and_warns_in_warn_mode(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "build.gradle"
            p.write_text("compileOnly files('libs/bei-api-26.3-neoforge-2026.11.7.jar')\n", encoding="utf-8")
            errors, warnings = maven_lint.lint_root(d)
            self.assertEqual(errors, [])
            self.assertEqual(len(warnings), 1)
            self.assertEqual(maven_lint.main([d]), 1)
            self.assertEqual(maven_lint.main([d, "--libs-mode", "warn"]), 0)
            self.assertEqual(maven_lint.main([d, "--libs-mode", "block"]), 1)

    def test_filetree_devlibs_allowed_but_libs_and_flatdir_blocked(self):
        errors, warnings = self.check_file("fileTree('devlibs').matching { include '*.jar' }\n")
        self.assertEqual(errors, [])
        self.assertEqual(warnings, [])
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "build.gradle"
            p.write_text("implementation fileTree('libs').matching { include 'arcdriller-*.jar' }\n", encoding="utf-8")
            self.assertEqual(maven_lint.main([d]), 1)
            self.assertEqual(maven_lint.main([d, "--libs-mode", "warn"]), 0)
            p.write_text("flatDir { dirs 'libs' }\n", encoding="utf-8")
            self.assertEqual(maven_lint.main([d]), 1)
            self.assertEqual(maven_lint.main([d, "--libs-mode", "warn"]), 0)

    def test_commented_out_local_maven_ignored(self):
        errors, warnings = self.check_file("// removed ../../BarelyCore/local-maven workaround\n")
        self.assertEqual(errors, [])
        self.assertEqual(warnings, [])


if __name__ == "__main__":
    unittest.main()

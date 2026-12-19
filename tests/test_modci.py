import argparse, io, json, subprocess, sys, tarfile, tempfile, unittest, zipfile
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import modci


def mod(dir_):
    loader, mc = modci.module_info({}, dir_)
    return {"dir": dir_, "loader": loader, "mc": mc, "java": modci.default_java(mc)}


MODS = [mod(d) for d in ["neoforge-26.3", "forge-26.3", "fabric-26.2", "forge-1.20.1"]]
ALL = {m["dir"] for m in MODS}


class Paths(unittest.TestCase):
    def check_path(self, path, expected):
        self.assertEqual(modci.modules_for(path, MODS), expected, path)

    def test_module(self):
        self.check_path("forge-26.3/src/main/java/A.java", {"forge-26.3"})
        self.check_path("forge-26.3/run/x", set())

    def test_version_dirs(self):
        self.check_path("version-26.3/src/main/A.java", {"neoforge-26.3", "forge-26.3"})
        self.check_path("version-26/src/main/A.java", {"neoforge-26.3", "forge-26.3", "fabric-26.2"})

    def test_shared_and_unknown(self):
        self.check_path("common/src/main/A.java", ALL)
        self.check_path(".github/mod.json", set())
        self.check_path("something/new", ALL)

    def test_no_build(self):
        for p in ["docs/a.md", "README.md", "PROJECT_STATUS.md", "branding/icon.png", ".github/workflows/build.yml", "LICENSE"]:
            self.check_path(p, set())

    def test_jdks_for(self):
        self.assertEqual(modci.jdks_for("forge", 25), ["8", "25"])
        self.assertEqual(modci.jdks_for("neoforge", 21), ["21"])
        self.assertEqual(modci.jdks_for("fabric", 17), ["17"])

    def test_java(self):
        self.assertEqual([modci.default_java(v) for v in ["1.20.1", "1.21.1", "26.3"]], [17, 21, 25])


class Layouts(unittest.TestCase):
    def test_versions_layout(self):
        cfg = {"layout": "versions/mc{mc}/{loader}"}
        self.assertEqual(modci.module_info(cfg, "versions/mc26.3/neoforge"), ("neoforge", "26.3"))
        mods = [{"dir": "versions/mc26.3/neoforge", "mc": "26.3"}, {"dir": "versions/mc1.20.1/forge", "mc": "1.20.1"}]
        self.assertEqual(modci.modules_for("versions/mc26.3/neoforge/src/A.java", mods), {"versions/mc26.3/neoforge"})
        self.assertEqual(modci.modules_for("shared-core/A.java", mods), {m["dir"] for m in mods})

    def test_single(self):
        mods = modci.modules(Path("."), {"single": {"java": [21, 25]}})
        self.assertEqual(mods[0]["java"], 25)
        self.assertEqual(modci.modules_for("versions/fabric-26_3/src/A.java", mods), {"."})
        self.assertEqual(modci.modules_for("README.md", mods), set())

    def test_subproject(self):
        self.assertEqual(modci.modules_for("barelycables/forge-26.3/src/A.java", MODS, ["barelycables"]), {"forge-26.3"})

    def test_notes_from_changelog(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "CHANGELOG.md").write_text("# Log\n\n## 2026.12.2\n- new thing\n\n## 2026.12.1\n- old\n")
            out = Path(d) / "notes.md"
            modci.notes(Path(d), argparse.Namespace(version="2026.12.2", out=str(out)))
            self.assertEqual(out.read_text(), "- new thing\n")


class Repo(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / ".github").mkdir()
        (self.root / ".github/mod.json").write_text(json.dumps({"id": "demo", "name": "Demo", "curseforge": {
            "project_id": 1, "requires": ["barely-core"], "requires_by_loader": {"fabric": ["fabric-api"]}}}))
        for d, v in [("neoforge-26.3", "2026.12.2"), ("forge-26.3", "2026.12.1")]:
            (self.root / d).mkdir()
            (self.root / d / "gradle.properties").write_text(f"mod_version={v}\n")

    def tearDown(self):
        self.tmp.cleanup()

    def test_release_picks_only_the_tag(self):
        out = subprocess.run([sys.executable, modci.__file__, "--root", str(self.root), "plan", "release", "--tag", "v2026.12.1"], capture_output=True, text=True)
        self.assertIn("forge-26.3", out.stdout)
        self.assertNotIn("neoforge-26.3", out.stdout)

    def test_release_with_no_match_fails(self):
        out = subprocess.run([sys.executable, modci.__file__, "--root", str(self.root), "plan", "release", "--tag", "v2026.12.9"], capture_output=True, text=True)
        self.assertNotEqual(out.returncode, 0)

    def jar(self, names):
        libs = self.root / "neoforge-26.3/build/libs"
        libs.mkdir(parents=True)
        with zipfile.ZipFile(libs / "demo-2026.12.2.jar", "w") as z:
            for n in names:
                z.writestr(n, "x")
        with zipfile.ZipFile(libs / "demo-2026.12.2-sources.jar", "w") as z:
            z.writestr("a", "x")

    def test_collect_renames(self):
        self.jar(["com/x/Mod.class"])
        modci.collect(self.root, argparse.Namespace(dir="neoforge-26.3", out=str(self.root / "dist")))
        self.assertTrue((self.root / "dist/demo-neoforge-mc26.3-2026.12.2.jar").is_file())

    def test_collect_refuses_dev_tools(self):
        self.jar(["com/x/dev/SelfTest.class"])
        with self.assertRaises(SystemExit):
            modci.collect(self.root, argparse.Namespace(dir="neoforge-26.3", out=str(self.root / "dist")))

    def test_collect_strips_self_tests(self):
        self.jar(["com/x/Mod.class", "com/x/SelfTest.class", "com/x/SelfTest$1.class"])
        path = self.root / ".github/mod.json"
        cfg = json.loads(path.read_text())
        cfg["strip_from_jar"] = r"(^|/)SelfTest(\$[^/]*)?\.class$"
        path.write_text(json.dumps(cfg))
        modci.collect(self.root, argparse.Namespace(dir="neoforge-26.3", out=str(self.root / "dist")))
        with zipfile.ZipFile(self.root / "dist/demo-neoforge-mc26.3-2026.12.2.jar") as z:
            self.assertEqual(z.namelist(), ["com/x/Mod.class"])

    def run_selftest(self, outputs):
        path = self.root / ".github/mod.json"
        cfg = json.loads(path.read_text())
        cfg["selftest"] = {"task": "runServer"}
        path.write_text(json.dumps(cfg))
        calls = []
        def fake(command, folder, env, wanted, timeout):
            out = outputs[len(calls)]
            calls.append(command)
            return wanted in out, False, out
        real, sleep = modci.run_until, modci.time.sleep
        modci.run_until, modci.time.sleep = fake, lambda s: None
        try:
            modci.selftest(self.root, argparse.Namespace(dir="neoforge-26.3"))
        finally:
            modci.run_until, modci.time.sleep = real, sleep
        return len(calls)

    def test_selftest_retries_an_asset_timeout(self):
        self.assertEqual(self.run_selftest(["Failed to get asset: x", "SELFTEST DONE failures=0"]), 2)

    def test_selftest_does_not_retry_a_real_failure(self):
        with self.assertRaises(SystemExit):
            self.run_selftest(["SELFTEST FAIL chest\nSELFTEST DONE failures=1", "SELFTEST DONE failures=0"])

    def test_upload_plan(self):
        names = ["26.3", "Fabric", "NeoForge", "Client", "Server", "Java 25"]
        versions = [{"name": n, "id": i} for i, n in enumerate(names)]
        jars = [Path(f"demo-{l}-mc26.3-2026.12.2.jar") for l in ["fabric", "neoforge"]]
        plan = modci.upload_plan(modci.config(self.root), jars, "2026.12.2", versions)
        self.assertEqual(plan[0][1]["gameVersions"], [0, 1, 3, 4, 5])
        self.assertEqual([p["slug"] for p in plan[0][1]["relations"]["projects"]], ["barely-core", "fabric-api"])
        self.assertEqual([p["slug"] for p in plan[1][1]["relations"]["projects"]], ["barely-core"])

    def test_minecraft_versions_skip_other_products(self):
        versions = [{"name": "26.4", "id": 1, "gameVersionTypeID": 9}, {"name": "26.4", "id": 2, "gameVersionTypeID": 7},
                    {"name": "Fabric", "id": 3, "gameVersionTypeID": 5}]
        types = [{"id": 9, "slug": "bukkit"}, {"id": 7, "slug": "minecraft-26-4"}, {"id": 5, "slug": "modloader"}]
        self.assertEqual([v["id"] for v in modci.minecraft_versions(versions, types)], [2, 3])

    def publish_with(self, body, fail_on=None):
        """Runs publish for two jars against a fake CurseForge and a fake gh; returns (uploaded names, release notes)."""
        dist = self.root / "dist"
        dist.mkdir(exist_ok=True)
        names = ["demo-fabric-mc26.3-2026.12.2.jar", "demo-neoforge-mc26.3-2026.12.2.jar"]
        for n in names:
            (dist / n).write_bytes(b"jar")
        (self.root / "notes.md").write_text("notes")
        cfg = json.loads((self.root / ".github" / "mod.json").read_text())
        cfg.setdefault("curseforge", {})["project_id"] = 1
        (self.root / ".github" / "mod.json").write_text(json.dumps(cfg))
        state, uploaded = {"body": body}, []
        def fake_gh(*args, text=None):
            if args[1] == "view":
                return subprocess.CompletedProcess([], 0, state["body"] + "\n", "")
            state["body"] = text.rstrip("\n")
            return subprocess.CompletedProcess([], 0, "", "")
        def fake_request(url, data=None, headers=None):
            if url.endswith("/game/version-types"):
                return [{"id": 1, "slug": "minecraft-26-3"}]
            if url.endswith("/game/versions"):
                return [{"name": n, "id": i, "gameVersionTypeID": 1} for i, n in enumerate(["26.3", "Fabric", "NeoForge", "Client", "Server", "Java 25"])]
            name = names[0] if names[0].encode() in data else names[1]
            if name == fail_on:
                sys.exit("CurseForge answered 500")
            uploaded.append(name)
            return {"id": 100 + len(uploaded)}
        real = modci.gh, modci.request
        modci.gh, modci.request = fake_gh, fake_request
        try:
            args = argparse.Namespace(jars=str(dist), version="2026.12.2", changelog=str(self.root / "notes.md"), release_type="beta", dry_run=False, record="v2026.12.2")
            if fail_on:
                with self.assertRaises(SystemExit):
                    modci.publish(self.root, args)
            else:
                modci.publish(self.root, args)
        finally:
            modci.gh, modci.request = real
        return uploaded, state["body"]

    def test_a_rerun_after_a_failure_uploads_only_the_rest(self):
        uploaded, body = self.publish_with("Changes:", fail_on="demo-neoforge-mc26.3-2026.12.2.jar")
        self.assertEqual(uploaded, ["demo-fabric-mc26.3-2026.12.2.jar"])
        self.assertIn("curseforge-uploaded: demo-fabric-mc26.3-2026.12.2.jar 101", body)
        uploaded, body = self.publish_with(body)
        self.assertEqual(uploaded, ["demo-neoforge-mc26.3-2026.12.2.jar"])
        uploaded, _ = self.publish_with(body)
        self.assertEqual(uploaded, [])

    def test_nothing_is_uploaded_if_the_record_cannot_be_read(self):
        real = modci.gh
        modci.gh = lambda *a, **k: subprocess.CompletedProcess([], 1, "", "HTTP 502")
        try:
            with self.assertRaises(SystemExit):
                modci.Record("v2026.12.2")
        finally:
            modci.gh = real

    def test_verify_release_jars(self):
        for d in ["neoforge-26.3", "fabric-26.3"]:
            (self.root / d).mkdir(exist_ok=True)
            (self.root / d / "gradle.properties").write_text("mod_version=2099.1.1\n")
        dist = self.root / "verify"
        dist.mkdir()
        (dist / "demo-neoforge-mc26.3-2099.1.1.jar").write_bytes(b"jar")
        args = argparse.Namespace(jars=str(dist), version="2099.1.1")
        with self.assertRaises(SystemExit):
            modci.verify(self.root, args)
        (dist / "demo-fabric-mc26.3-2099.1.1.jar").write_bytes(b"jar")
        modci.verify(self.root, args)

    def test_requires_by_build(self):
        cfg = {"id": "demo", "name": "Demo", "curseforge": {"requires": ["core"], "requires_by_build": {"neoforge-26.3": ["effects"]}}}
        names = ["26.3", "26.2", "Forge", "NeoForge", "Client", "Server", "Java 25"]
        versions = [{"name": n, "id": i} for i, n in enumerate(names)]
        jars = [Path(f"demo-{b}-2026.12.2.jar") for b in ["forge-mc26.3", "neoforge-mc26.2", "neoforge-mc26.3"]]
        plan = modci.upload_plan(cfg, jars, "2026.12.2", versions)
        slugs = {jar.name: [p["slug"] for p in meta["relations"]["projects"]] for jar, meta in plan}
        self.assertEqual(slugs, {"demo-forge-mc26.3-2026.12.2.jar": ["core"], "demo-neoforge-mc26.2-2026.12.2.jar": ["core"],
                                 "demo-neoforge-mc26.3-2026.12.2.jar": ["core", "effects"]})

    def test_module_jar_name(self):
        self.assertEqual(modci.module_jar_name({"id": "demo"}, "forge-1.20.1", "2026.12.2"), "demo-forge-mc1.20.1-2026.12.2.jar")

    def test_maven_upload(self):
        dist = self.root / "dist"
        dist.mkdir()
        (dist / "demo-neoforge-mc26.3-2026.12.2.jar").write_bytes(b"jar")
        calls = []
        def fake(command, data=None):
            calls.append(command)
            return subprocess.CompletedProcess([], 0, b"no", b"")
        real, modci.ssh = modci.ssh, fake
        try:
            modci.maven(self.root, argparse.Namespace(jars=str(dist), version="2026.12.2", dry_run=False, api=False))
        finally:
            modci.ssh = real
        self.assertEqual(calls, ["exists demo 26.3-neoforge-2026.12.2", "put demo 26.3-neoforge-2026.12.2"])

    def jar_from_dist(self):
        path = self.root / ".github/mod.json"
        cfg = json.loads(path.read_text())
        cfg["jar_from"] = {"neoforge-1.20.1": "forge-1.20.1"}
        path.write_text(json.dumps(cfg))
        dist = self.root / "dist"
        dist.mkdir()
        (dist / "demo-forge-mc1.20.1-2026.12.2.jar").write_bytes(b"reobfuscated")
        (dist / "demo-neoforge-mc1.20.1-2026.12.2.jar").write_bytes(b"development names")
        return dist

    def test_jar_from_replaces_the_jar(self):
        dist = self.jar_from_dist()
        modci.main(["--root", str(self.root), "jar-from", str(dist), "--version", "2026.12.2"])
        self.assertEqual((dist / "demo-neoforge-mc1.20.1-2026.12.2.jar").read_bytes(), b"reobfuscated")

    def test_jar_from_needs_the_source_jar(self):
        dist = self.jar_from_dist()
        (dist / "demo-forge-mc1.20.1-2026.12.2.jar").unlink()
        with self.assertRaises(SystemExit):
            modci.main(["--root", str(self.root), "jar-from", str(dist), "--version", "2026.12.2"])

    def test_maven_gets_the_jar_from_the_other_module(self):
        dist = self.jar_from_dist()
        put = {}
        def fake(command, data=None):
            if data:
                with tarfile.open(fileobj=io.BytesIO(data)) as tar:
                    for m in tar:
                        if m.name.endswith(".jar"):
                            put[m.name] = tar.extractfile(m).read()
            return subprocess.CompletedProcess([], 0, b"no", b"")
        real, modci.ssh = modci.ssh, fake
        try:
            modci.maven(self.root, argparse.Namespace(jars=str(dist), version="2026.12.2", dry_run=False, api=False))
        finally:
            modci.ssh = real
        self.assertEqual(put, {"demo-1.20.1-forge-2026.12.2.jar": b"reobfuscated", "demo-1.20.1-neoforge-2026.12.2.jar": b"reobfuscated"})

    def test_workflow_applies_jar_from_before_anything_is_published(self):
        text = (Path(__file__).resolve().parents[1] / ".github/workflows/release.yml").read_text(encoding="utf-8")
        swap = text.index("modci.py jar-from dist")
        for later in ["gh release create", "modci.py maven dist", "modci.py publish dist"]:
            self.assertLess(swap, text.index(later), later)

    def test_workflow_runs_maven_preflight_and_fails_on_missing_secrets(self):
        text = (Path(__file__).resolve().parents[1] / ".github/workflows/release.yml").read_text(encoding="utf-8")
        self.assertIn("modci.py maven-preflight", text)
        self.assertNotIn("::warning::The MAVEN_SSH_* secrets are not set", text)
        self.assertIn("::error::The MAVEN_SSH_* secrets are not set", text)

    def test_collect_api_jar_supports_both_naming_styles(self):
        path = self.root / ".github/mod.json"
        cfg = json.loads(path.read_text())
        cfg["maven_api"] = {"artifact": "demo-api", "package": "com/x/api/"}
        path.write_text(json.dumps(cfg))
        for api_name in ("demo-2026.12.2-api.jar", "demo-api-neoforge-mc26.3-2026.12.2.jar"):
            dist = self.root / f"dist-{api_name}"
            if dist.exists():
                for f in dist.iterdir():
                    f.unlink()
            api_dir = self.root / f"dist-{api_name}-api"
            if api_dir.exists():
                for f in api_dir.iterdir():
                    f.unlink()
            libs = self.root / "neoforge-26.3/build/libs"
            if libs.exists():
                for f in libs.iterdir():
                    f.unlink()
            else:
                libs.mkdir(parents=True)
            with zipfile.ZipFile(libs / "demo-2026.12.2.jar", "w") as z:
                z.writestr("com/x/Mod.class", "x")
            with zipfile.ZipFile(libs / "demo-2026.12.2-sources.jar", "w") as z:
                z.writestr("a", "x")
            with zipfile.ZipFile(libs / api_name, "w") as z:
                z.writestr("com/x/api/Api.class", "x")
            with zipfile.ZipFile(libs / "demo-api-neoforge-mc26.3-2026.12.2-sources.jar", "w") as z:
                z.writestr("a", "x")
            modci.collect(self.root, argparse.Namespace(dir="neoforge-26.3", out=str(dist)))
            self.assertTrue((api_dir / "demo-neoforge-mc26.3-2026.12.2.jar").is_file(), api_name)

    def test_maven_preflight_checks_artifacts_and_env(self):
        path = self.root / ".github/mod.json"
        cfg = json.loads(path.read_text())
        cfg["maven"] = False
        path.write_text(json.dumps(cfg))
        modci.maven_preflight(self.root, argparse.Namespace(dry_run=False))

        cfg.pop("maven")
        cfg["maven_api"] = {"artifact": "demo-api", "package": "com/x/api/"}
        path.write_text(json.dumps(cfg))
        old_env = {k: modci.os.environ.pop(k, None) for k in ("MAVEN_SSH_TARGET", "MAVEN_SSH_KEY_FILE")}
        try:
            with self.assertRaises(SystemExit):
                modci.maven_preflight(self.root, argparse.Namespace(dry_run=False))
            modci.os.environ["MAVEN_SSH_TARGET"] = "mavenci@example"
            modci.os.environ["MAVEN_SSH_KEY_FILE"] = "key"
            calls = []
            def ok_ssh(command, data=None):
                calls.append(command)
                return subprocess.CompletedProcess([], 0, b"no", b"")
            real, modci.ssh = modci.ssh, ok_ssh
            try:
                modci.maven_preflight(self.root, argparse.Namespace(dry_run=False))
                self.assertEqual(calls, ["exists demo 0.0-neoforge-2000.1.1", "exists demo-api 0.0-neoforge-2000.1.1"])
                modci.ssh = lambda command, data=None: subprocess.CompletedProcess([], 2, b"", b"bad artifact")
                with self.assertRaises(SystemExit) as ctx:
                    modci.maven_preflight(self.root, argparse.Namespace(dry_run=False))
                self.assertIn("imc-maven-allow", str(ctx.exception))
            finally:
                modci.ssh = real
        finally:
            for k, v in old_env.items():
                if v is not None:
                    modci.os.environ[k] = v
                else:
                    modci.os.environ.pop(k, None)

    def test_upload_plan_refuses_foreign_jar(self):
        with self.assertRaises(SystemExit):
            modci.upload_plan(modci.config(self.root), [Path("other.jar")], "2026.12.2", [])


class AlsoLoaders(unittest.TestCase):
    def test_one_file_tagged_for_a_second_loader(self):
        names = ["1.20.1", "Forge", "NeoForge", "Client", "Server", "Java 17"]
        versions = [{"id": i, "name": n} for i, n in enumerate(names)]
        cfg = {"id": "demo", "name": "Demo", "curseforge": {"also_loaders": {"forge-1.20.1": ["neoforge"]}}}
        [(_, meta)] = modci.upload_plan(cfg, [Path("demo-forge-mc1.20.1-2026.12.2.jar")], "2026.12.2", versions)
        self.assertEqual(meta["gameVersions"], [0, 1, 2, 3, 4, 5])
        self.assertIn("Forge and NeoForge 1.20.1", meta["displayName"])

    def test_upload_plan_dedupes_identical_jars(self):
        names = ["26.1.2", "26.2", "NeoForge", "Client", "Server", "Java 25"]
        versions = [{"id": i, "name": n} for i, n in enumerate(names)]
        cfg = {"id": "demo", "name": "Demo", "curseforge": {}}
        with tempfile.TemporaryDirectory() as d:
            j1 = Path(d) / "demo-neoforge-mc26.1.2-2026.12.2.jar"
            j2 = Path(d) / "demo-neoforge-mc26.2-2026.12.2.jar"
            j1.write_bytes(b"identical-jar-bytes")
            j2.write_bytes(b"identical-jar-bytes")
            planned = modci.upload_plan(cfg, [j1, j2], "2026.12.2", versions)
        self.assertEqual(len(planned), 1)
        _, meta = planned[0]
        self.assertEqual(meta["gameVersions"], [0, 2, 3, 4, 5, 1])
        self.assertEqual(meta["displayName"], "Demo 2026.12.2 (NeoForge 26.1.2, NeoForge 26.2)")


if __name__ == "__main__":
    unittest.main()

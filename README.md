# mod-ci

The build and release CI for ItMeCasey Studios Minecraft mods. Mods call these workflows, so a CI fix is made once, here.

## What a mod needs

1. Modules in top-level folders named `<loader>-<minecraft>` (`neoforge-26.3`, `forge-1.20.1`), each with its own `gradlew` and a
   `mod_version=YYYY.M.n` in `gradle.properties`. Shared code goes in `common/`, `version-<mc>/` or similar.
2. `.github/mod.json`:

   ```json
   {
     "id": "examplemod",
     "name": "Example Mod",
     "curseforge": {
       "project_id": 123456,
       "requires": ["barely-core"],
       "requires_by_loader": {"fabric": ["fabric-api"]}
     },
     "selftest": {"task": "runServer", "args": ["-PdevTools"], "env": {"MOD_SELFTEST": "1"}, "timeout": 600}
   }
   ```

   Optional: `"checks": ["python scripts/validate.py"]` runs before any build, `"java": {"forge-1.20.1": 17}` overrides a module's JDK,
   and `selftest` also takes `before` (shell commands run in the module folder), `files` (written under `run/`), `server_properties`
   `skip` (module names) and `modules` (per-module overrides, such as `{"forge-1.21.1": {"args": ["-PselfTest", "-PdevTools"]}}`).
   `"before_build": ["..."]` runs shell commands in each module folder before Gradle, with `$MODULE`, `$LOADER` and `$MC` set.
   `"jar_from": {"neoforge-1.20.1": "forge-1.20.1"}` ships one module's jar as another's (GitHub release, Maven and CurseForge), and
   `"curseforge": {"also_loaders": {"forge-1.20.1": ["neoforge"]}}` tags one file for a second loader instead.
   Under `curseforge`, `"requires_by_build": {"neoforge-26.3": ["arc-effects"]}` adds a required dependency to one loader and Minecraft
   version only (`optional_by_build` is the same for optional ones).

   More options: `"strip_from_jar": "<regex>"` removes matching entries (self-test classes in the main source set) from the player jar;
   `"layout": "versions/mc{mc}/{loader}"` for modules in other folders; `"single": {"java": [21, 25], "tasks": [...]}` for a mod that builds
   from one root Gradle project into `build/release/` (when `versions/<loader>-<mc>` subprojects exist, each target runs as its own parallel
   job with `-Ptarget=<subproject>` and `releaseJar_<subproject>`, and `shared/<subdir>` edits rebuild only referencing targets; optional
   `"target_task"` template supports `{target}`, `{loader}`, and `{mc}`); `"tasks"`, `"after_build"`, `"after_collect"`, `"subprojects"`,
   `"jar_suffix"`; and `"maven_api": {"artifact": "bei-api", "package": "com/itmecasey/bei/api/"}` to publish an API jar too.

   Leave `selftest` out if the mod has none. The self test passes when the server prints `SELFTEST DONE failures=0`.
3. Two caller workflows, pinned to a tag of this repo (see `templates/`).
4. Repository secrets `CURSEFORGE_TOKEN`, `IMC_MAVEN_USER`, `IMC_MAVEN_PASSWORD`, `MAVEN_SSH_KEY`, `MAVEN_SSH_TARGET`, `MAVEN_SSH_KNOWN_HOSTS`.

## What it does

- **Push or pull request:** builds, unit-tests and self-tests only the modules whose code changed. Docs and branding changes build nothing.
- **Tag `v<version>`:** builds the modules whose `mod_version` equals the tag in parallel (`fail-fast: false`, so one broken loader does not cancel the rest), makes a GitHub prerelease and uploads
  `<id>-<loader>-mc<minecraft>-<version>.jar` for each to CurseForge as beta.
- **Per-jar tracking:** `plan`, `github-release`, `maven`, and `publish` append Markdown status tables to `$GITHUB_STEP_SUMMARY` showing every jar's build, release, Maven coordinate, and CurseForge status.
- **The same tag** also puts each jar (plus its `-javadoc.jar`, and `-sources.jar` when `"maven_sources": true`) on our private Maven as `com.itmecasey:<id>:<minecraft>-<loader>-<version>`, and any `maven_api` jar under `maven_api.artifact` with both `-sources.jar` and `-javadoc.jar` scoped strictly to `maven_api.package` (wired automatically by `gradle/javadoc.init.gradle`). A version already there is never overwritten. `"maven_dependencies": ["group:artifact"]` lists a bundled library in the POM of each module that `include`s it, at that version, so mods that depend on this one get it without declaring it. `"maven": false` in `mod.json` switches Maven off (`"maven_javadoc": false` switches off full-mod Javadoc).
- **No Maven Central:** with the login to our Maven, `gradle/mirror.init.gradle` points every Maven Central entry (also the ones Loom and other plugins add) at https://itmecasey.com/maven, and `scripts/block_central.sh` closes the addresses of Central and Google's copy on the runner. A library we have not mirrored fails the build by name: mirror it with `Mod-Playbook/maven/mirror.py`. Forks have no login and use Google's copy.
- **Asset checks:** `asset_lint.py` runs on the same events and fails on a block or Core fluid without a blockstate, an equipment asset with no layers, and `logoFile` on NeoForge 26.x. A `block.` lang key that is not a block goes in `.github/mod.json` as `"asset_lint": {"not_blocks": ["<id>:<name>"]}`. Run it locally with `python -I scripts/asset_lint.py <mod folder>`.
- **Jar checks:** `mod_lint.py` reads each built jar and reports recipes, loot tables and tags that name missing things or use another Minecraft version's format, files in a folder the version ignores, other mods' ids with no load condition, missing models, textures, sounds and names, model faces that z-fight, client code a dedicated server would load, mixins that never load, and names the real game does not have. `vanilla/<minecraft>.json.gz` holds the vanilla names it checks against; `scripts/vanilla_index.py <minecraft>` makes one for a new version. A finding that is right goes in `mod.json` with its reason: `"mod_lint": {"ignore": [{"match": "<regex>", "reason": "..."}]}`. Run it with `python -I scripts/mod_lint.py --built <mod folder>`.
- **Log gate:** after a passing self test, `log_gate.py` lists every warning, error and deprecation in the log. Noise from Minecraft and the loaders is in `scripts/log_ignore.json`, each entry with its reason. What a mod logs on purpose goes in `mod.json`: `"log_gate": {"expected": [{"match": "<regex>", "reason": "..."}]}`.
- **`gates: report` or `block`:** both print problems and pass by default in GitHub Actions unless `gates: block` is passed to make them fail the CI build.
- **Maven checks:** `maven_lint.py` runs on pushes, pull requests, and releases (blocking `local-maven`, worktree/local paths, and local `barelycore` jar dependencies; warning on legacy `libs/` internal jars). `maven-preflight` runs in `plan` before building any release module, verifying `MAVEN_SSH_*` secrets and the droplet allowlist (`/etc/imc-maven-artifacts`) for both the mod artifact and `maven_api.artifact`. Missing `MAVEN_SSH_*` secrets fail the release unless `"maven": false` is set in `.github/mod.json`.
- **Manual build or release run:** pass `targets` (comma-separated, e.g. `forge-26.3`, `forge`, or `26.3`) to build or release just a subset of loaders/versions; on a release with `targets`, the existing GitHub release asset(s) are replaced (`--clobber`) while leaving untouched jars alone (and `jar_from` source modules are automatically included). Tick `dry_run` to check the upload plan against CurseForge without building or uploading. Put a tag in
  `from_release` to upload the jars already on that GitHub release, without building them again (add `dry_run` to only look, or `targets` to upload only selected jars).
- **A failed upload run can just be run again:** each file that reaches CurseForge is recorded in the GitHub release's notes (as an
  HTML comment) and skipped next time. The CurseForge game version ids are resolved before the builds start. A 26.4 file is also listed for 26.4.1.

## JDKs

CI builds on the exact Temurin builds pinned in `gradle/jdks.json`, served from this repo's `jdks-*` releases and cached between runs.
Every Monday `jdk-check` compares them with Temurin's latest; if there is something newer it publishes it, test-builds a mod on it
and opens a pull request (or an issue with the branch link). Nothing changes until that is merged and a new mod-ci tag is pushed.

## Changing it

Run `python -m unittest discover -s tests`, push, tag the next `vYYYY.M.n`, then bump the tag in the mods that should get it.
Never move a tag.

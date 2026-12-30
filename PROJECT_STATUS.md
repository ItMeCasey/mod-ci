# Project Status
<!-- status-format: 1 -->
Updated: 2026-12-30
Summary: Shared build, test and release CI for all ItMeCasey Studios Minecraft mods, including automatic Maven Javadoc and API sources/javadoc publishing.
Spend: none

## Shared CI
- [x] Reusable build and release workflows (w:3)
- [x] CurseForge upload and dry run (w:2)
- [x] Private Maven upload on release tags (w:2)
- [x] Automatic `-javadoc.jar` and `maven_api` `-sources.jar` / `-javadoc.jar` publishing (w:2)
- [x] Jar checks (`mod_lint.py`), log gate (`log_gate.py`), and `left-out` release check integrated into CI (w:3)
- [x] First real tagged release through mod-ci, including the Maven upload (w:1)
- [x] Pinned, cached JDKs with a weekly Temurin update check (w:2)
- [x] Self test never prints while Python shuts down (exit code 134) (w:1)

## Migration
- [x] 20 mods with <loader>-<minecraft> module folders (w:5)
- [x] AeroFlux, BEI, SMWTI, Skyblock Resources (versions/ folder layout) (w:3)
- [x] BarelyCore (API check, API list) and BarelyPowered (nested Barely Cables jar) (w:3)
- [x] 8 single-build mods (w:4)
- [x] Self-test classes kept out of the player jars of the six mods that shipped them (w:2)

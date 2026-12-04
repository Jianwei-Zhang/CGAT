# Installation and coordinated updates

## Sources: docs first, GitHub Release on failure

- Primary: `https://riceome.hzau.edu.cn/cgat/`.
- Fallback: `https://github.com/Jianwei-Zhang/CGAT/releases/latest`.
- Repository skill source: `https://github.com/Jianwei-Zhang/CGAT/tree/master/GPM2.0/server/skills/gpm-server`.

Always install and update `skills/gpm-server/` from the **same verified Server source
archive** as the companion tools. Never mix current repository skill files with an older
Release runtime and call them an aligned release.

`scripts/official_download.py` queries docs `build-info.json` and its relative
`releaseAssetManifest` first, falling back to the GitHub Release API only on failure. It
verifies tag, asset name, byte size, SHA-256, and per-file `SOURCE.json` hashes across
both mirrors; a blocked GitHub endpoint never blocks docs-only operation, and a mirror
mismatch never bypasses verification. Newer installed builds are never downgraded, and
same-version asset refreshes are detected via `SOURCE.json` file digests. Strict HTTPS
origin allowlists, bounded sizes, and safe tar member checks apply; no tokens, SSH keys,
agent configs, `local/` notes, or project sequences are read or uploaded.

## First install and path binding

Ask for an existing Server tools path first. When absent, confirm `~/bin/GPM_Server` (or
a user-chosen non-existing path) and run `bash "$SKILL/scripts/install_tools.sh"`. It
confirms destination and download, verifies the archive, binds this skill, and asks
separately before running `install.sh` (`cgat-server` environment, including disclosing
first-time micromamba Bash startup initialization if no conda/mamba manager exists).

For an existing Server installation, bind and register this skill explicitly once:

```bash
bash "$SKILL/scripts/server_tools_path.sh" --set /actual/absolute/path/to/GPM_Server
```

Registration is recorded in `TOOLS/.gpm-server-skills.json` without scanning agent
directories or editing shell startup files. Keep project workspaces outside `~/bin/GPM_Server`.

## Single non-interactive update command

```bash
bash "$SKILL/scripts/update.sh"
# Or: bash /actual/GPM_Server/update.sh
```

Run from inside the target project workspace (or a child directory) to align tools,
registered skill copies, and that project's `.lib/` runtime together (legacy `.prepare_lib/`
and `.runtime/prepared/` remain compatibility read/migration paths only). Outside a
project, only tools and registered skills are updated; sibling projects are never scanned.

Key update guarantees:
- **No flags (`--check` / `--yes` rejected)**: Reports `Already up to date` when aligned,
  otherwise backs up originals and applies updates without a Y/N prompt (closed stdin safe).
- **Startup self-alignment**: `run.sh` and generated `run_all.sh` align a stopped
  workspace's `.lib/` from the verified local tools installation first (healing offline
  compute-node workspaces without a second download), check online updates when reachable
  (logging offline notices to `.runtime/run_all/update-check.log` or `.run_all/update-check.log`),
  and `exec` fresh runner code. Git/development checkouts and `--help` skip network checks.
- **State preservation**: Preserves skill `local/` trees, user repeat libraries under
  `$SERVER/local/library/`, frozen project annotation snapshots (`03_lgz/06_annotations/`),
  bindings, inputs, `05_final/` & `07_delivery/` outputs, MUMmer caches, logs, custom
  scripts, and the `cgat-server` environment. Byte-recognized generated `run_all.sh`
  launchers are backed up and upgraded; locally modified official files halt the update.
- **Dependency lock changes**: Code-only updates stop if `cgat-server` conda/refinement
  specs changed and the shared environment is not yet updated; run `bash "$SERVER/install.sh"`
  (and `bash "$SERVER/install.sh" --telomere-tools all` when telomere tool locks changed)
  only after stopping jobs and confirming environment scope.
- **Stop jobs & rollback**: Stop affected jobs on **all nodes** before updating. Backups
  are written to `.run_all/server-update-*/` under the workspace (or tools root), with
  atomic rollback via `python3 /actual/GPM_Server/tools/update_server.py --rollback /abs/backup`.
  Reload the agent session after a skill update and revalidate `local/notes.md` scope.

## Legacy installations lacking `update.sh`

Never unpack over an existing tools directory. Install and bind this skill first, then
stage a verified candidate outside agent discovery roots:

```bash
python3 "$SKILL/scripts/official_update.py" check --installed "$SKILL" > /tmp/gpm-update-plan.json
python3 "$SKILL/scripts/official_update.py" stage \
  --plan /tmp/gpm-update-plan.json --installed "$SKILL" --out /new/staging-dir
```

After reviewing the staged report and confirming with the user, run the one-time adoption
from the target project: `python3 /new/staging-dir/GPM_Server/tools/update_server.py /actual/old/GPM_Server`.
Subsequent updates use `update.sh` directly. Offline `stage_skill_update.py` remains
available for staging trusted local bundles while preserving `local/` without activating.

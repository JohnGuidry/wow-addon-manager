# Remote cron updater

Self-contained, stdlib-only updater for running addon updates on a remote
Linux gaming box (e.g. a Steam/Proton WoW install) from a scheduler such as a
cron job. It does not use WAM's registry or config.

- `wow-addon-update.py` runs on the scheduling host. It pipes the remote
  script to `ssh <host> python3 -` and relays the report. Host: `--host
  <alias>`, else `$WAM_SSH_HOST`, else the first line of
  `wow-addon-update.host` next to the script (git-ignored). `--dry-run` checks
  without installing.
- `wow-addon-update-remote.py` runs on the gaming box.

## Installing new addons (no CurseForge app)

```
wow-addon-update.py --flavor _forever_ --install owner/repo[@tag-prefix][#asset-stem] [--install ...]
```

Installs from the newest stable GitHub release with the same gates as
updates, records which folders the package owns, and the daily update keeps it
current from then on. `@tag-prefix` selects one package in a monorepo that
publishes several (tags `<prefix>/vX.Y.Z`); `#asset-stem` picks one zip when a
release has several. New folders can be added while the game runs (they load
on the next game start); replacing existing ones while it runs is refused.

Example — CurseForge meta packages such as "Spoken: English" only list other
projects as dependencies for the CurseForge app to fetch. The same files are
GitHub releases, so install the members directly:

```
S=rusty-key/spoken-wow
wow-addon-update.py --flavor _forever_ --install $S@spoken --install $S@quests-audio \
  --install $S@places-audio --install $S@readables-audio --install $S@bosses-audio
```

## Updating (default, cron)

Each update run, nothing assumed:
1. Discovers every `World of Warcraft` install under `$HOME` (`.build.info`),
   its flavor dirs (`.flavor.info`), and the required Interface code derived
   from the client version (1.60.1 -> 16001).
2. Inventories the addons currently installed (from `.toc`s). Folders owned
   by an `--install`ed package are grouped by its record; others by name
   (`Pkg_X` with `Pkg`). A package whose folders were all deleted is forgotten.
3. Resolves a GitHub release source per addon (`.toc` X-Website, then
   `curseforge-mirror/<slug>`, then repo search); cached in
   `~/.local/state/wow-addon-update/state.json`.
4. Gates downloads: real zip, size == release asset, package folder present,
   a `.toc` lists the client's Interface code.
5. Updates only currently installed folders (never adds/re-adds), backs up the
   old ones (last 3 kept), and stages instead of swapping while that flavor's
   `Wow.exe` is running. Never launches the game.

Exit codes: 0 ok, 1 fatal, 3 some addon failed, 255 ssh failed.

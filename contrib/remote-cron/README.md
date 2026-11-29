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

Each run, nothing assumed:
1. Discovers every `World of Warcraft` install under `$HOME` (`.build.info`),
   its flavor dirs (`.flavor.info`), and the required Interface code derived
   from the client version (1.60.1 -> 16001).
2. Inventories the addons currently installed (from `.toc`s); `Pkg_X` folders
   are grouped with `Pkg`.
3. Resolves a GitHub release source per addon (`.toc` X-Website, then
   `curseforge-mirror/<slug>`, then repo search); cached in
   `~/.local/state/wow-addon-update/state.json`.
4. Gates downloads: real zip, size == release asset, package folder present,
   a `.toc` lists the client's Interface code.
5. Updates only currently installed folders (never adds/re-adds), backs up the
   old ones (last 3 kept), and stages instead of swapping while that flavor's
   `Wow.exe` is running. Never launches the game.

Exit codes: 0 ok, 1 fatal, 3 some addon failed, 255 ssh failed.

#!/usr/bin/env python3
"""
wow-addon-update.py — local wrapper for the wow-addon-update cron job.

Pipes wow-addon-update-remote.py to the gaming host over SSH stdin and relays
its report. SSH host: --host <alias>, else $WAM_SSH_HOST, else the first line
of wow-addon-update.host next to this script. The remote program discovers the WoW installs + currently
installed addons each run (nothing hardcoded), updates them from GitHub
releases / curseforge-mirror, and stages instead of swapping while the game is
running. Pass --dry-run to check without installing.

Exit: 0 ok, 1 fatal, 3 some addon failed, 255 ssh failed.
"""
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REMOTE = os.path.join(HERE, "wow-addon-update-remote.py")


def ssh_host():
    if "--host" in sys.argv:
        return sys.argv[sys.argv.index("--host") + 1]
    if os.environ.get("WAM_SSH_HOST"):
        return os.environ["WAM_SSH_HOST"]
    try:
        with open(os.path.join(HERE, "wow-addon-update.host")) as f:
            return f.readline().strip() or None
    except OSError:
        return None


def main():
    host = ssh_host()
    if not host:
        print("FATAL: no SSH host (use --host, $WAM_SSH_HOST or wow-addon-update.host)")
        sys.exit(1)
    program = open(REMOTE).read()
    if "--dry-run" in sys.argv:
        program = program.replace('DRY_RUN = "--dry-run" in sys.argv',
                                  "DRY_RUN = True  # forced by wrapper")
    try:
        p = subprocess.run(["ssh", "-o", "ConnectTimeout=15", "-o", "BatchMode=yes",
                            host, "python3", "-"],
                           input=program.encode(), stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, timeout=1800)
    except subprocess.TimeoutExpired:
        print("FATAL: remote run timed out after 1800s")
        sys.exit(1)
    except Exception as e:
        print("FATAL: ssh failed: %s" % e)
        sys.exit(255)
    out = p.stdout.decode(errors="replace").strip()
    print(out or "(no remote output)")
    sys.exit(p.returncode)


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""
wow-addon-update.py — local wrapper for the wow-addon-update cron job.

Pipes wow-addon-update-remote.py to the gaming host over SSH stdin, passes the
arguments through, and streams its report. SSH host: --host <alias>, else
$WAM_SSH_HOST, else the first line of wow-addon-update.host next to this script.

  wow-addon-update.py                    update installed addons (cron default)
  wow-addon-update.py --dry-run          check only
  wow-addon-update.py --install owner/repo[@tag-prefix][#asset-stem] [--install ...]
                      [--flavor _forever_]
                                         install new addons from GitHub releases;
                                         the daily update keeps them current

Exit: 0 ok, 1 fatal, 3 some addon failed, 255 ssh failed.
"""
import os
import shlex
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REMOTE = os.path.join(HERE, "wow-addon-update-remote.py")


def split_args(argv):
    host, rest, i = None, [], 0
    while i < len(argv):
        if argv[i] == "--host" and i + 1 < len(argv):
            host = argv[i + 1]
            i += 2
            continue
        rest.append(argv[i])
        i += 1
    return host, rest


def ssh_host(cli_host):
    if cli_host:
        return cli_host
    if os.environ.get("WAM_SSH_HOST"):
        return os.environ["WAM_SSH_HOST"]
    try:
        with open(os.path.join(HERE, "wow-addon-update.host")) as f:
            return f.readline().strip() or None
    except OSError:
        return None


def main():
    cli_host, args = split_args(sys.argv[1:])
    host = ssh_host(cli_host)
    if not host:
        print("FATAL: no SSH host (use --host, $WAM_SSH_HOST or wow-addon-update.host)")
        sys.exit(1)
    timeout = 7200 if "--install" in args else 3600
    cmd = ["ssh", "-o", "ConnectTimeout=15", "-o", "BatchMode=yes",
           "-o", "ServerAliveInterval=30", host, "python3", "-"] + [shlex.quote(a) for a in args]
    try:
        p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT)
        p.stdin.write(open(REMOTE, "rb").read())
        p.stdin.close()
        got = False
        for line in iter(p.stdout.readline, b""):
            got = True
            sys.stdout.write(line.decode(errors="replace"))
            sys.stdout.flush()
        rc = p.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        p.kill()
        print("FATAL: remote run timed out after %ds" % timeout)
        sys.exit(1)
    except Exception as e:
        print("FATAL: ssh failed: %s" % e)
        sys.exit(255)
    if not got:
        print("(no remote output)")
    sys.exit(rc)


if __name__ == "__main__":
    main()

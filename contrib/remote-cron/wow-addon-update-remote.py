#!/usr/bin/env python3
"""
wow-addon-update-remote.py — executes on the gaming host via `ssh <host> python3 -`.

Nothing about the user's setup is assumed or hardcoded. Every run:
  1. DISCOVER installs: find every "World of Warcraft" dir under $HOME that has
     a .build.info, then every flavor dir (_forever_, _retail_, ...) in it that
     has a .flavor.info + Interface/AddOns. The flavor's required Interface code
     is derived from .build.info (e.g. 1.60.1 -> 16001, 12.1.5 -> 120105).
  2. INVENTORY what is actually installed in each AddOns dir right now (folders
     with a matching .toc; Blizzard_* skipped). Folders named <Pkg>_<x> whose
     <Pkg> is also installed are grouped into one package (Details + plugins).
  3. RESOLVE a download source per package (cached in state, re-validated each
     run): GitHub URL in the .toc X-Website -> curseforge-mirror/<curseforge
     slug> -> curseforge-mirror/<folder> -> GitHub repo search. A repo only
     counts if its latest release has a zip asset named after the package.
  4. COMPARE: same release asset as the one last installed -> up to date (no
     download). Unknown -> download and compare file contents with what is
     installed (identical -> up to date, baseline recorded).
  5. GATE every download: real zip, byte size == release asset size, contains
     the package folder, a .toc for it lists the flavor's Interface code.
  6. INSTALL only folders that are installed now (never re-adds removed
     addons or adds new ones — those are reported as "available"). Old folders
     go to a timestamped backup. If that flavor's Wow.exe is running, the update
     is STAGED instead and installed on the next run with the game closed.

Never launches the game. Report on stdout. Exit 0 ok, 1 fatal, 3 some failures.
"""
import hashlib
import json
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime

DRY_RUN = "--dry-run" in sys.argv
HOME = os.path.expanduser("~")
STATE_DIR = os.path.join(HOME, ".local/state/wow-addon-update")
STATE_FILE = os.path.join(STATE_DIR, "state.json")
WORK_ROOT = os.path.join(HOME, "Projects/wow-addons-staging/auto")
KEEP_BACKUPS = 3
UA = "Mozilla/5.0 (X11; Linux x86_64) wow-addon-update/2.0"

# flavor keywords seen in release asset names; product code -> its own keywords
FLAVOR_WORDS = {"forever", "retail", "mainline", "classic", "vanilla", "era",
                "bc", "tbc", "wrath", "wotlk", "cata", "mists", "mop"}
PRODUCT_WORDS = {"wowf": {"forever"}, "wow": {"retail", "mainline"},
                 "wow_classic_era": {"classic", "vanilla", "era"},
                 "wow_classic": {"mists", "mop"}}

out_lines = []


def say(s=""):
    out_lines.append(s)
    print(s, flush=True)


# ---------------------------------------------------------------- helpers
def http_json(url):
    req = urllib.request.Request(url, headers={
        "User-Agent": UA, "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def gh_latest(repo):
    try:
        return http_json("https://api.github.com/repos/%s/releases/latest" % repo)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise


def read_info(path):
    """Blizzard .build.info / .flavor.info: pipe table, header 'Name!TYPE:n'."""
    with open(path, errors="replace") as f:
        rows = [l.rstrip("\r\n") for l in f if l.strip()]
    hdr = [c.split("!")[0] for c in rows[0].split("|")]
    return [dict(zip(hdr, r.split("|"))) for r in rows[1:]]


def interface_code(version):
    m = re.match(r"(\d+)\.(\d+)\.(\d+)", version or "")
    if not m:
        return None
    a, b, c = map(int, m.groups())
    return str(a * 10000 + b * 100 + c)


def toc_meta(path):
    meta = {}
    with open(path, errors="replace") as f:
        for line in f:
            m = re.match(r"\s*##\s*([^:]+):\s*(.*)", line.rstrip("\r\n"))
            if m:
                meta.setdefault(m.group(1).strip().lower(), m.group(2).strip())
    return meta


def tocs_for(folder_path, name):
    """All .toc files belonging to addon folder `name` (Name.toc, Name_X.toc, Name-X.toc)."""
    res = []
    for fn in os.listdir(folder_path):
        if fn.lower().endswith(".toc") and re.match(
                re.escape(name) + r"([_-].*)?\.toc$", fn, re.I):
            res.append(os.path.join(folder_path, fn))
    return sorted(res)


def best_toc(tocs, iface):
    """The .toc this client actually loads: one listing its interface code."""
    for t in tocs:
        codes = re.split(r"[,\s]+", toc_meta(t).get("interface", ""))
        if iface in codes:
            return t, True
    return (tocs[0] if tocs else None), False


def tree_hash(root):
    h = hashlib.sha256()
    for d, dirs, files in os.walk(root):
        dirs.sort()
        for fn in sorted(files):
            p = os.path.join(d, fn)
            h.update(os.path.relpath(p, root).replace(os.sep, "/").encode())
            with open(p, "rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    h.update(chunk)
    return h.hexdigest()


def running_flavors():
    """Flavor dir names (e.g. _forever_) whose Wow*.exe is running."""
    found = set()
    me = os.getpid()
    for pid in os.listdir("/proc"):
        if not pid.isdigit() or int(pid) == me:
            continue
        try:
            with open("/proc/%s/cmdline" % pid, "rb") as f:
                cmd = f.read().replace(b"\0", b" ").decode(errors="replace")
        except OSError:
            continue
        m = re.search(r"[\\/](_[A-Za-z0-9]+_)[\\/]Wow[A-Za-z0-9-]*\.exe", cmd, re.I)
        if m and not re.search(r"\b(fish|bash|sh|python3?|pgrep|ssh)\b", cmd.split()[0]):
            found.add(m.group(1).lower())
    return found


# ---------------------------------------------------------------- discovery
def discover():
    installs = []
    roots = set()
    for d, dirs, _ in os.walk(HOME):
        depth = d[len(HOME):].count(os.sep)
        if depth > 13:
            dirs[:] = []
            continue
        # don't descend into huge irrelevant trees
        dirs[:] = [x for x in dirs if x not in (".cache", "node_modules", ".git",
                                                 "Music", "Pictures", "Videos")]
        if os.path.basename(d) == "World of Warcraft" and \
                os.path.isfile(os.path.join(d, ".build.info")):
            roots.add(os.path.realpath(d))
            dirs[:] = []
    for root in sorted(roots):
        try:
            builds = {r.get("Product"): r.get("Version") for r in
                      read_info(os.path.join(root, ".build.info"))}
        except Exception as e:
            say("WARN: unreadable .build.info in %s: %s" % (root, e))
            continue
        for fl in sorted(os.listdir(root)):
            fdir = os.path.join(root, fl)
            addons = os.path.join(fdir, "Interface", "AddOns")
            finfo = os.path.join(fdir, ".flavor.info")
            if not (re.match(r"^_.+_$", fl) and os.path.isdir(addons)
                    and os.path.isfile(finfo)):
                continue
            try:
                prod = read_info(finfo)[0].get("Product Flavor")
            except Exception:
                prod = None
            ver = builds.get(prod)
            installs.append({"root": root, "flavor": fl, "product": prod,
                             "version": ver, "iface": interface_code(ver),
                             "addons": addons})
    return installs


def inventory(inst):
    folders = {}
    for name in sorted(os.listdir(inst["addons"])):
        p = os.path.join(inst["addons"], name)
        if not os.path.isdir(p) or name.lower().startswith("blizzard_"):
            continue
        tocs = tocs_for(p, name)
        if not tocs:
            continue
        t, ok = best_toc(tocs, inst["iface"])
        meta = toc_meta(t)
        folders[name] = {"path": p, "meta": meta, "loads": ok}
    # group: Pkg_X belongs to Pkg if Pkg installed
    pkgs = {}
    for name in folders:
        parent = next((q for q in folders if q != name and
                       name.lower().startswith(q.lower() + "_")), None)
        pkgs.setdefault(parent or name, []).append(name)
    return folders, pkgs


# ---------------------------------------------------------------- sources
def pick_asset(rel, pkg, product):
    mine = PRODUCT_WORDS.get(product, set())
    zips = [a for a in rel.get("assets", []) if a["name"].lower().endswith(".zip")
            and a["name"].lower().startswith(pkg.lower())]
    def words(a):
        return set(re.split(r"[-_. ]+", a["name"].lower()[:-4])) & FLAVOR_WORDS
    own = [a for a in zips if words(a) & mine]
    if own:
        return own[0]
    neutral = [a for a in zips if not words(a)]
    return neutral[0] if neutral else None


def resolve(pkg, meta, product, cache):
    tried = []
    cands = []
    if cache.get(pkg):
        cands.append(cache[pkg])
    site = meta.get("x-website", "")
    m = re.search(r"github\.com/([^/\s]+/[^/\s#?]+)", site)
    if m:
        cands.append(m.group(1).removesuffix(".git"))
    m = re.search(r"curseforge\.com/wow/addons/([^/\s?#]+)", site)
    if m:
        cands.append("curseforge-mirror/" + m.group(1).lower())
    cands.append("curseforge-mirror/" + pkg.lower())
    for repo in dict.fromkeys(cands):
        tried.append(repo)
        rel = gh_latest(repo)
        if rel and pick_asset(rel, pkg, product):
            return repo, rel, tried
    try:
        q = urllib.parse.quote("%s in:name" % pkg)
        res = http_json("https://api.github.com/search/repositories?q=%s"
                        "&sort=updated&per_page=6" % q)
        for item in res.get("items", []):
            repo = item["full_name"]
            if repo in tried:
                continue
            tried.append(repo)
            rel = gh_latest(repo)
            if rel and pick_asset(rel, pkg, product):
                return repo, rel, tried
    except Exception as e:
        tried.append("search failed: %s" % e)
    return None, None, tried


# ---------------------------------------------------------------- main
def main():
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    say("== WOW ADDON UPDATE (remote) %s on %s%s ==" % (
        stamp, os.uname().nodename, " [DRY RUN]" if DRY_RUN else ""))
    os.makedirs(STATE_DIR, exist_ok=True)
    try:
        state = json.load(open(STATE_FILE))
    except Exception:
        state = {}
    state.setdefault("sources", {})
    state.setdefault("installed", {})
    state.setdefault("staged", {})

    installs = discover()
    if not installs:
        say("FATAL: no WoW install (World of Warcraft dir with .build.info) found under %s" % HOME)
        return 1
    running = running_flavors()
    failures = 0
    summary = []

    for inst in installs:
        folders, pkgs = inventory(inst)
        key_prefix = "%s|%s" % (inst["root"], inst["flavor"])
        say("")
        say("## %s  (%s %s, Interface %s)%s" % (
            inst["flavor"], inst["product"], inst["version"], inst["iface"],
            "  [GAME RUNNING]" if inst["flavor"].lower() in running else ""))
        say("   AddOns: %s" % inst["addons"])
        if not pkgs:
            say("   no addons installed — nothing to do")
            continue
        for pkg in sorted(pkgs, key=str.lower):
            names = sorted(pkgs[pkg], key=str.lower)
            meta = folders[pkg]["meta"]
            cur_ver = meta.get("version", "?")
            label = "%s %s (%d folder%s)" % (pkg, cur_ver, len(names),
                                              "" if len(names) == 1 else "s")
            skey = "%s|%s" % (key_prefix, pkg)
            try:
                repo, rel, tried = resolve(pkg, meta, inst["product"], state["sources"])
                if not repo:
                    say("   ? %s: no automatic source found (tried %s) — update manually"
                        % (label, ", ".join(tried)))
                    summary.append((inst["flavor"], pkg, "no-source"))
                    continue
                state["sources"][pkg] = repo
                asset = pick_asset(rel, pkg, inst["product"])
                akey = "%s#%s#%s" % (repo, asset["id"], asset["updated_at"])
                staged = state["staged"].get(skey)
                if state["installed"].get(skey) == akey:
                    say("   = %s: up to date (%s %s)" % (label, repo, rel.get("tag_name")))
                    summary.append((inst["flavor"], pkg, "up-to-date"))
                    continue

                work = os.path.join(WORK_ROOT, "%s-%s" % (inst["flavor"].strip("_"), pkg))
                xdir = os.path.join(work, "x")
                if staged and staged.get("akey") == akey and os.path.isdir(xdir):
                    say("   . %s: using staged %s" % (label, asset["name"]))
                else:
                    shutil.rmtree(work, ignore_errors=True)
                    os.makedirs(xdir)
                    zpath = os.path.join(work, asset["name"])
                    req = urllib.request.Request(asset["browser_download_url"],
                                                 headers={"User-Agent": UA})
                    with urllib.request.urlopen(req, timeout=600) as r, open(zpath, "wb") as f:
                        shutil.copyfileobj(r, f, 1 << 20)
                    size = os.path.getsize(zpath)
                    if size != asset["size"]:
                        raise RuntimeError("size %d != release asset %d" % (size, asset["size"]))
                    if not zipfile.is_zipfile(zpath):
                        raise RuntimeError("download is not a zip archive")
                    with zipfile.ZipFile(zpath) as z:
                        for n in z.namelist():
                            if n.startswith("/") or ".." in n.split("/"):
                                raise RuntimeError("unsafe path in zip: %s" % n)
                        z.extractall(xdir)
                    os.remove(zpath)

                new_folders = sorted(d for d in os.listdir(xdir)
                                     if os.path.isdir(os.path.join(xdir, d)))
                if pkg not in new_folders:
                    raise RuntimeError("zip lacks folder %s (has %s)" % (pkg, new_folders))
                nt, ok = best_toc(tocs_for(os.path.join(xdir, pkg), pkg), inst["iface"])
                if not ok:
                    raise RuntimeError("no .toc in new %s lists Interface %s — wrong flavor"
                                       % (pkg, inst["iface"]))
                new_ver = toc_meta(nt).get("version", "?")
                to_install = [n for n in names if n in new_folders]
                missing = [n for n in names if n not in new_folders]
                extra = [n for n in new_folders if n not in names]

                changed = [n for n in to_install if tree_hash(os.path.join(xdir, n))
                           != tree_hash(os.path.join(inst["addons"], n))]
                if not changed:
                    say("   = %s: up to date (identical to %s %s)" % (
                        label, repo, rel.get("tag_name")))
                    if not DRY_RUN:
                        state["installed"][skey] = akey
                        state["staged"].pop(skey, None)
                        shutil.rmtree(work, ignore_errors=True)
                    summary.append((inst["flavor"], pkg, "up-to-date"))
                    continue

                notes = ""
                if extra:
                    notes += "; available but NOT installed (not added): %s" % ", ".join(extra)
                if missing:
                    notes += "; installed but no longer in package (left as-is): %s" % ", ".join(missing)

                if DRY_RUN:
                    say("   ^ %s -> %s: update available, %d/%d folders changed [dry run, not installed]%s"
                        % (label, new_ver, len(changed), len(to_install), notes))
                    summary.append((inst["flavor"], pkg, "available"))
                    continue
                if inst["flavor"].lower() in running:
                    state["staged"][skey] = {"akey": akey, "at": stamp}
                    say("   ~ %s -> %s: STAGED (game running); installs next run%s"
                        % (label, new_ver, notes))
                    summary.append((inst["flavor"], pkg, "staged"))
                    continue

                bdir = os.path.join(WORK_ROOT, "backup-" + stamp, inst["flavor"])
                os.makedirs(bdir, exist_ok=True)
                for n in to_install:
                    dst = os.path.join(inst["addons"], n)
                    if os.path.exists(dst):
                        shutil.move(dst, os.path.join(bdir, n))
                    shutil.move(os.path.join(xdir, n), dst)
                # post-install verify
                vt, vok = best_toc(tocs_for(os.path.join(inst["addons"], pkg), pkg), inst["iface"])
                if not vok:
                    raise RuntimeError("post-install .toc check failed for %s" % pkg)
                state["installed"][skey] = akey
                state["staged"].pop(skey, None)
                shutil.rmtree(work, ignore_errors=True)
                say("   + %s -> %s: UPDATED %d folder%s from %s %s (backup: %s)%s" % (
                    label, toc_meta(vt).get("version", "?"), len(to_install),
                    "" if len(to_install) == 1 else "s", repo, rel.get("tag_name"), bdir, notes))
                summary.append((inst["flavor"], pkg, "updated"))
            except Exception as e:
                failures += 1
                say("   ! %s: FAILED — %s" % (label, e))
                summary.append((inst["flavor"], pkg, "failed"))

    # prune old backups
    if os.path.isdir(WORK_ROOT):
        bks = sorted(d for d in os.listdir(WORK_ROOT) if d.startswith("backup-"))
        for d in bks[:-KEEP_BACKUPS]:
            shutil.rmtree(os.path.join(WORK_ROOT, d), ignore_errors=True)

    state["last_run"] = stamp
    if not DRY_RUN:
        tmp = STATE_FILE + ".tmp"
        json.dump(state, open(tmp, "w"), indent=1)
        os.replace(tmp, STATE_FILE)

    counts = {}
    for _, _, s in summary:
        counts[s] = counts.get(s, 0) + 1
    say("")
    say("SUMMARY: " + (", ".join("%s=%d" % kv for kv in sorted(counts.items())) or "nothing"))
    return 3 if failures else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        print("FATAL: %s" % e)
        sys.exit(1)

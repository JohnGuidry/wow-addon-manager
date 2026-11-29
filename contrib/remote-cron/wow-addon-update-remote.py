#!/usr/bin/env python3
"""
wow-addon-update-remote.py — executes on the gaming host via `ssh <host> python3 - [args]`.

Nothing about the user's setup is assumed or hardcoded.

UPDATE (default) — every run:
  1. DISCOVER installs: every "World of Warcraft" dir under $HOME with a
     .build.info, and each flavor dir in it (_forever_, _retail_, ...) with a
     .flavor.info + Interface/AddOns. The flavor's required Interface code is
     derived from .build.info (1.60.1 -> 16001, 12.1.5 -> 120105).
  2. INVENTORY the addons installed right now (.toc present; Blizzard_* skipped).
     Folders owned by a package installed with --install are grouped by that
     record; the rest are grouped by name (Pkg_X belongs to Pkg if Pkg exists).
     A recorded package whose folders were all deleted is forgotten.
  3. RESOLVE a source per package: the install record (repo + release tag
     prefix + asset stem), else a cached/discovered GitHub repo (.toc
     X-Website -> curseforge-mirror/<slug> -> curseforge-mirror/<folder> ->
     repo search) whose latest release has a zip named after the package.
  4. COMPARE: same release asset as last installed -> up to date. Unknown ->
     download and compare file contents (identical -> up to date, baseline).
  5. GATE every download: real zip, byte size == release asset size, safe
     paths, a .toc in the package lists the flavor's Interface code.
  6. INSTALL only folders installed now (never re-adds removed folders, never
     adds new ones — reported as "available"). Old folders go to a timestamped
     backup. If that flavor's Wow.exe is running, the update is STAGED and
     installed on the next run with the game closed.

INSTALL — `--install SPEC [--install SPEC ...] [--flavor _forever_]`
  SPEC = owner/repo | https://github.com/owner/repo  [@tag-prefix] [#asset-stem]
  @tag-prefix picks the newest release whose tag is `<prefix>/...` (monorepos
  that publish several packages); #asset-stem picks one zip when a release has
  several. Same gates as updates. Every folder in the zip is installed and the
  package is recorded so the daily update keeps it current. New folders go in
  even while the game runs (they load on the next game start); replacing
  existing folders while it runs is refused.

Never launches the game. --dry-run: report only. Exit 0 ok, 1 fatal, 3 failures.
"""
import hashlib
import json
import os
import re
import shutil
import sys
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime

ARGS = sys.argv[1:]
DRY_RUN = "--dry-run" in ARGS
HOME = os.path.expanduser("~")
STATE_DIR = os.path.join(HOME, ".local/state/wow-addon-update")
STATE_FILE = os.path.join(STATE_DIR, "state.json")
WORK_ROOT = os.path.join(HOME, "Projects/wow-addons-staging/auto")
KEEP_BACKUPS = 3
UA = "Mozilla/5.0 (X11; Linux x86_64) wow-addon-update/2.1"

FLAVOR_WORDS = {"forever", "retail", "mainline", "classic", "vanilla", "era",
                "bc", "tbc", "wrath", "wotlk", "cata", "mists", "mop"}
PRODUCT_WORDS = {"wowf": {"forever"}, "wow": {"retail", "mainline"},
                 "wow_classic_era": {"classic", "vanilla", "era"},
                 "wow_classic": {"mists", "mop"}}


def say(s=""):
    print(s, flush=True)


def opt_values(name):
    return [ARGS[i + 1] for i, a in enumerate(ARGS) if a == name and i + 1 < len(ARGS)]


# ---------------------------------------------------------------- helpers
def http_json(url):
    req = urllib.request.Request(url, headers={
        "User-Agent": UA, "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def gh_latest(repo, tag_prefix=None):
    """Newest stable release; with tag_prefix, the newest whose tag is <prefix>/..."""
    try:
        if not tag_prefix:
            return http_json("https://api.github.com/repos/%s/releases/latest" % repo)
        for page in range(1, 11):
            rels = http_json("https://api.github.com/repos/%s/releases?per_page=100&page=%d"
                             % (repo, page))
            if not rels:
                return None
            hits = [r for r in rels if not r["draft"] and not r["prerelease"]
                    and r["tag_name"].startswith(tag_prefix + "/")]
            if hits:
                return max(hits, key=lambda r: r["published_at"])
        return None
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise


def asset_stem(name):
    """'SpokenQuestsAudioAll-2.5.0.zip' -> 'SpokenQuestsAudioAll'."""
    base = name[:-4] if name.lower().endswith(".zip") else name
    return re.sub(r"[-_]v?\d[\w.+-]*$", "", base) or base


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


def folder_loads(path, iface):
    return best_toc(tocs_for(path, os.path.basename(path)), iface)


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


def human(n):
    for u in ("B", "KB", "MB", "GB"):
        if n < 1024 or u == "GB":
            return ("%d B" % n) if u == "B" else ("%.1f %s" % (n, u))
        n /= 1024.0


# ---------------------------------------------------------------- discovery
def discover():
    installs, roots = [], set()
    for d, dirs, _ in os.walk(HOME):
        if d[len(HOME):].count(os.sep) > 13:
            dirs[:] = []
            continue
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
                             "addons": addons, "key": "%s|%s" % (root, fl)})
    return installs


def installed_folders(inst):
    out = {}
    for name in sorted(os.listdir(inst["addons"])):
        p = os.path.join(inst["addons"], name)
        if not os.path.isdir(p) or name.lower().startswith("blizzard_"):
            continue
        tocs = tocs_for(p, name)
        if tocs:
            t, ok = best_toc(tocs, inst["iface"])
            out[name] = {"path": p, "meta": toc_meta(t), "loads": ok}
    return out


def group(inst, folders, state):
    """-> list of pkg dicts {name, folders, meta, record}; forgets dead records."""
    pkgs, claimed = [], set()
    recs = state["packages"].get(inst["key"], {})
    for pname in sorted(list(recs), key=str.lower):
        rec = recs[pname]
        present = [f for f in rec["folders"] if f in folders]
        if not present:
            say("   - %s: all its folders were removed — forgetting it" % pname)
            if not DRY_RUN:
                del recs[pname]
            continue
        claimed.update(present)
        pkgs.append({"name": pname, "folders": present, "record": rec,
                     "meta": folders[present[0]]["meta"]})
    rest = [n for n in folders if n not in claimed]
    byparent = {}
    for n in rest:
        parent = next((q for q in rest if q != n and n.lower().startswith(q.lower() + "_")), None)
        byparent.setdefault(parent or n, []).append(n)
    for pname, names in byparent.items():
        pkgs.append({"name": pname, "folders": sorted(names, key=str.lower),
                     "record": None, "meta": folders[pname]["meta"]})
    return sorted(pkgs, key=lambda p: p["name"].lower())


# ---------------------------------------------------------------- sources
def pick_asset(rel, product, prefix_name=None, stem=None):
    zips = [a for a in rel.get("assets", []) if a["name"].lower().endswith(".zip")]
    if stem:
        hit = [a for a in zips if asset_stem(a["name"]).lower() == stem.lower()]
        return hit[0] if hit else None
    if prefix_name:
        zips = [a for a in zips if a["name"].lower().startswith(prefix_name.lower())]
    mine = PRODUCT_WORDS.get(product, set())

    def words(a):
        return set(re.split(r"[-_. ]+", a["name"].lower()[:-4])) & FLAVOR_WORDS
    own = [a for a in zips if words(a) & mine]
    if own:
        return own[0]
    neutral = [a for a in zips if not words(a)]
    if prefix_name:
        return neutral[0] if neutral else None
    return neutral[0] if len(neutral) == 1 else None


def resolve(pkg, product, cache):
    """-> (source dict, release, asset, tried)"""
    rec = pkg["record"]
    if rec:
        rel = gh_latest(rec["repo"], rec.get("tag_prefix"))
        asset = pick_asset(rel, product, stem=rec["asset_stem"]) if rel else None
        return rec, rel, asset, [rec["repo"] + ("@" + rec["tag_prefix"] if rec.get("tag_prefix") else "")]
    name, meta, tried = pkg["name"], pkg["meta"], []
    cands = [cache[name]] if cache.get(name) else []
    site = meta.get("x-website", "")
    m = re.search(r"github\.com/([^/\s]+/[^/\s#?]+)", site)
    if m:
        cands.append(m.group(1).removesuffix(".git"))
    m = re.search(r"curseforge\.com/wow/addons/([^/\s?#]+)", site)
    if m:
        cands.append("curseforge-mirror/" + m.group(1).lower())
    cands.append("curseforge-mirror/" + name.lower())
    for repo in dict.fromkeys(cands):
        tried.append(repo)
        rel = gh_latest(repo)
        a = pick_asset(rel, product, prefix_name=name) if rel else None
        if a:
            return {"repo": repo}, rel, a, tried
    try:
        q = urllib.parse.quote("%s in:name" % name)
        res = http_json("https://api.github.com/search/repositories?q=%s&sort=updated&per_page=6" % q)
        for item in res.get("items", []):
            repo = item["full_name"]
            if repo in tried:
                continue
            tried.append(repo)
            rel = gh_latest(repo)
            a = pick_asset(rel, product, prefix_name=name) if rel else None
            if a:
                return {"repo": repo}, rel, a, tried
    except Exception as e:
        tried.append("search failed: %s" % e)
    return None, None, None, tried


def fetch(asset, work):
    """Download + gate + extract into work/x. Reuses a staged extract of the same asset."""
    xdir = os.path.join(work, "x")
    marker = os.path.join(work, "asset.json")
    try:
        if json.load(open(marker)) == [asset["id"], asset["updated_at"]] and os.path.isdir(xdir):
            return xdir, True
    except Exception:
        pass
    shutil.rmtree(work, ignore_errors=True)
    os.makedirs(xdir)
    zpath = os.path.join(work, asset["name"])
    req = urllib.request.Request(asset["browser_download_url"], headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=600) as r, open(zpath, "wb") as f:
        shutil.copyfileobj(r, f, 4 << 20)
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
    json.dump([asset["id"], asset["updated_at"]], open(marker, "w"))
    return xdir, False


def zip_folders(xdir, iface):
    """-> (addon folders in the extract, those whose .toc lists iface)"""
    names = sorted(d for d in os.listdir(xdir) if os.path.isdir(os.path.join(xdir, d)))
    addons = [n for n in names if tocs_for(os.path.join(xdir, n), n)]
    ok = [n for n in addons if folder_loads(os.path.join(xdir, n), iface)[1]]
    return addons, ok


def akey_of(src, asset):
    return "%s@%s#%s#%s" % (src["repo"], src.get("tag_prefix") or "",
                            asset["id"], asset["updated_at"])


# ---------------------------------------------------------------- update
def update_pkg(inst, pkg, state, running, stamp):
    n_f = len(pkg["folders"])
    label = "%s %s (%d folder%s)" % (pkg["name"], pkg["meta"].get("version", "?"),
                                      n_f, "" if n_f == 1 else "s")
    skey = "%s|%s" % (inst["key"], pkg["name"])
    src, rel, asset, tried = resolve(pkg, inst["product"], state["sources"])
    if not asset:
        say("   ? %s: no automatic source found (tried %s) — update manually"
            % (label, ", ".join(tried)))
        return "no-source"
    if not pkg["record"]:
        state["sources"][pkg["name"]] = src["repo"]
    akey = akey_of(src, asset)
    if state["installed"].get(skey) == akey:
        say("   = %s: up to date (%s %s)" % (label, src["repo"], rel["tag_name"]))
        return "up-to-date"
    # (a dry run still downloads to compare contents; the extract is reused by the real run)
    work = os.path.join(WORK_ROOT, "%s-%s" % (inst["flavor"].strip("_"), pkg["name"]))
    xdir, reused = fetch(asset, work)
    if reused:
        say("   . %s: using staged %s" % (label, asset["name"]))
    zf, zok = zip_folders(xdir, inst["iface"])
    to_install = [n for n in pkg["folders"] if n in zf]
    if not to_install:
        raise RuntimeError("zip has none of the installed folders (has %s)" % ", ".join(zf))
    if not any(n in zok for n in to_install):
        raise RuntimeError("no .toc in the new package lists Interface %s — wrong flavor"
                           % inst["iface"])
    missing = [n for n in pkg["folders"] if n not in zf]
    extra = [n for n in zf if n not in pkg["folders"]]
    main = next(n for n in to_install if n in zok)
    new_ver = toc_meta(folder_loads(os.path.join(xdir, main), inst["iface"])[0]).get(
        "version", rel["tag_name"])
    changed = [n for n in to_install if tree_hash(os.path.join(xdir, n))
               != tree_hash(os.path.join(inst["addons"], n))]
    if not changed:
        say("   = %s: up to date (identical to %s %s)" % (label, src["repo"], rel["tag_name"]))
        if not DRY_RUN:
            state["installed"][skey] = akey
            shutil.rmtree(work, ignore_errors=True)
        return "up-to-date"
    notes = ""
    if extra:
        notes += "; available but NOT installed (not added): %s" % ", ".join(extra)
    if missing:
        notes += "; installed but no longer in package (left as-is): %s" % ", ".join(missing)
    if DRY_RUN:
        say("   ^ %s -> %s: update available, %d/%d folders changed [dry run]%s"
            % (label, new_ver, len(changed), len(to_install), notes))
        return "available"
    if inst["flavor"].lower() in running:
        say("   ~ %s -> %s: STAGED (game running); installs next run%s" % (label, new_ver, notes))
        return "staged"
    bdir = os.path.join(WORK_ROOT, "backup-" + stamp, inst["flavor"])
    os.makedirs(bdir, exist_ok=True)
    for n in to_install:
        dst = os.path.join(inst["addons"], n)
        if os.path.exists(dst):
            shutil.move(dst, os.path.join(bdir, n))
        shutil.move(os.path.join(xdir, n), dst)
    if not folder_loads(os.path.join(inst["addons"], main), inst["iface"])[1]:
        raise RuntimeError("post-install .toc check failed for %s" % main)
    state["installed"][skey] = akey
    shutil.rmtree(work, ignore_errors=True)
    say("   + %s -> %s: UPDATED %d folder%s from %s %s (backup: %s)%s" % (
        label, new_ver, len(to_install), "" if len(to_install) == 1 else "s",
        src["repo"], rel["tag_name"], bdir, notes))
    return "updated"


def run_update(installs, state, running, stamp):
    failures, summary = 0, []
    for inst in installs:
        say("")
        say("## %s  (%s %s, Interface %s)%s" % (
            inst["flavor"], inst["product"], inst["version"], inst["iface"],
            "  [GAME RUNNING]" if inst["flavor"].lower() in running else ""))
        say("   AddOns: %s" % inst["addons"])
        pkgs = group(inst, installed_folders(inst), state)
        if not pkgs:
            say("   no addons installed — nothing to do")
            continue
        for pkg in pkgs:
            try:
                summary.append(update_pkg(inst, pkg, state, running, stamp))
            except Exception as e:
                failures += 1
                say("   ! %s: FAILED — %s" % (pkg["name"], e))
                summary.append("failed")
    return failures, summary


# ---------------------------------------------------------------- install
def parse_spec(spec):
    s = spec.strip()
    stem = prefix = None
    if "#" in s:
        s, stem = s.split("#", 1)
    if "@" in s:
        s, prefix = s.split("@", 1)
    m = re.match(r"(?:https?://github\.com/)?([\w.-]+/[\w.-]+)", s)
    if not m:
        raise ValueError("bad spec %r (want owner/repo[@tag-prefix][#asset-stem])" % spec)
    return m.group(1).removesuffix(".git"), prefix or None, stem or None


def run_install(installs, state, running, stamp):
    want_flavor = (opt_values("--flavor") or [None])[0]
    failures, summary = 0, []
    for spec in opt_values("--install"):
        say("")
        try:
            repo, prefix, stem = parse_spec(spec)
            rel = gh_latest(repo, prefix)
            if not rel:
                raise RuntimeError("no stable release in %s%s" % (
                    repo, " with tag %s/..." % prefix if prefix else ""))
            cands = [i for i in installs if not want_flavor or i["flavor"] == want_flavor]
            if not cands:
                raise RuntimeError("flavor %s not found (have %s)" % (
                    want_flavor, ", ".join(i["flavor"] for i in installs)))
            asset = None
            for i in cands:
                asset = pick_asset(rel, i["product"], stem=stem)
                if asset:
                    break
            if not asset:
                zips = [a["name"] for a in rel["assets"] if a["name"].lower().endswith(".zip")]
                raise RuntimeError("can't pick one zip from release %s: %s — add #<asset-stem>"
                                   % (rel["tag_name"], ", ".join(zips) or "no zips"))
            pname = asset_stem(asset["name"])
            say("## install %s  <- %s %s, %s (%s)" % (pname, repo, rel["tag_name"],
                                                       asset["name"], human(asset["size"])))
            already = [i["flavor"] for i in cands if pname in state["packages"].get(i["key"], {})]
            if already:
                say("   = already installed and tracked in %s — the daily update keeps it current"
                    % ", ".join(already))
                summary.append("already-installed")
                continue
            if DRY_RUN:
                say("   [dry run] would download, verify and install into: %s"
                    % ", ".join(i["flavor"] for i in cands))
                summary.append("would-install")
                continue
            work = os.path.join(WORK_ROOT, "install-" + pname)
            xdir, _ = fetch(asset, work)
            targets = []
            for i in cands:
                zf, zok = zip_folders(xdir, i["iface"])
                if zok:
                    targets.append((i, zf, zok))
            if not targets:
                allf = sorted(os.listdir(xdir))
                raise RuntimeError("no folder's .toc lists Interface %s (zip has: %s)" % (
                    "/".join(i["iface"] for i in cands), ", ".join(allf)))
            if len(targets) > 1:
                raise RuntimeError("package fits several flavors (%s) — rerun with --flavor"
                                   % ", ".join(t[0]["flavor"] for t in targets))
            inst, zf, zok = targets[0]
            present = [n for n in zf if os.path.exists(os.path.join(inst["addons"], n))]
            if present and inst["flavor"].lower() in running:
                raise RuntimeError("game running and %s already exist — close the game and rerun"
                                   % ", ".join(present))
            bdir = os.path.join(WORK_ROOT, "backup-" + stamp, inst["flavor"])
            for n in zf:
                dst = os.path.join(inst["addons"], n)
                if os.path.exists(dst):
                    os.makedirs(bdir, exist_ok=True)
                    shutil.move(dst, os.path.join(bdir, n))
                shutil.move(os.path.join(xdir, n), dst)
            shutil.rmtree(work, ignore_errors=True)
            src = {"repo": repo, "tag_prefix": prefix, "asset_stem": pname,
                   "folders": zf, "installed_at": stamp}
            state["packages"].setdefault(inst["key"], {})[pname] = src
            state["installed"]["%s|%s" % (inst["key"], pname)] = akey_of(src, asset)
            say("   + installed into %s (%d folder%s):" % (inst["flavor"], len(zf),
                                                          "" if len(zf) == 1 else "s"))
            for n in zf:
                t, ok = folder_loads(os.path.join(inst["addons"], n), inst["iface"])
                say("     %-28s %s%s" % (n, toc_meta(t).get("version", ""),
                                         "" if ok else "  (no Interface %s .toc)" % inst["iface"]))
            if present:
                say("     replaced existing (backup: %s): %s" % (bdir, ", ".join(present)))
            if inst["flavor"].lower() in running:
                say("     game is running: new addons load on the next game start (not /reload)")
            summary.append("installed")
        except Exception as e:
            failures += 1
            say("   ! %s: FAILED — %s" % (spec, e))
            summary.append("failed")
    return failures, summary


# ---------------------------------------------------------------- main
def main():
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    mode = "INSTALL" if "--install" in ARGS else "UPDATE"
    say("== WOW ADDON %s (remote) %s on %s%s ==" % (
        mode, stamp, os.uname().nodename, " [DRY RUN]" if DRY_RUN else ""))
    os.makedirs(STATE_DIR, exist_ok=True)
    try:
        state = json.load(open(STATE_FILE))
    except Exception:
        state = {}
    for k in ("sources", "installed", "packages"):
        state.setdefault(k, {})
    state.pop("staged", None)  # staging is tracked by asset.json markers in WORK_ROOT
    installs = discover()
    if not installs:
        say("FATAL: no WoW install (World of Warcraft dir with .build.info) found under %s" % HOME)
        return 1
    running = running_flavors()
    if mode == "INSTALL":
        failures, summary = run_install(installs, state, running, stamp)
    else:
        failures, summary = run_update(installs, state, running, stamp)
    if os.path.isdir(WORK_ROOT):
        bks = sorted(d for d in os.listdir(WORK_ROOT) if d.startswith("backup-"))
        for d in bks[:-KEEP_BACKUPS]:
            shutil.rmtree(os.path.join(WORK_ROOT, d), ignore_errors=True)
    if not DRY_RUN:
        state["last_run"] = stamp
        tmp = STATE_FILE + ".tmp"
        json.dump(state, open(tmp, "w"), indent=1)
        os.replace(tmp, STATE_FILE)
    counts = {}
    for s in summary:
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

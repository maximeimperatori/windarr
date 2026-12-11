#!/usr/bin/env -S python3 -IB
"""Scenario tests for windarr, against fake Sonarr/Radarr/qBittorrent/Jellyfin/Seerr APIs. No real
app, state file, push or download is touched; test files go in a temporary folder.

  tests/test_windarr.py               test ../src/windarr
  tests/test_windarr.py --base REV    also run them on windarr as of git REV (e.g. HEAD~1): the
                                         tests failing there show which bugs a change fixes
  tests/test_windarr.py --base PATH   the same with another copy (a package folder, or an old
                                         single-file script)
  -v                                     details for passing tests too

Exit code 1 when a test fails on the version under test. Its modules are imported from a copy, under
a name of its own (main() doesn't run, no bytecode is written), and seen through a Facade: one
namespace, as the tests were written for the single-file script; os.path.ismount is faked so the
temporary folders pass for mounted volumes. Written for the 2026-11-27 review: cleanup's re-grab protection, ghost settling,
the import retry throttle, shared-title moves, window reshuffles (kept/dropped downloads, too-big
and young ghosts), deferred state on a failing call, the unreadable-volume guard, Jellyfin id
refetch. A dry run (windarr --dry-run) reaches little of this: add a scenario here when
changing these paths."""
import argparse
import ast
import contextlib
import fcntl
import glob
import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import signal
import subprocess
import urllib.request
import sys
import tempfile
import time

sys.dont_write_bytecode = True      # before loading windarr: no __pycache__ in the repo
HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
ap.add_argument("--base", help="git revision (or file) of windarr to compare with")
ap.add_argument("-v", action="store_true", help="details for passing tests too")
args = ap.parse_args()
NEW = os.path.join(REPO, "src", "windarr")
WORK = tempfile.mkdtemp(prefix="windarr-tests-")
os.environ["NOTIFY_ON_FAIL_CONFIG"] = os.path.join(WORK, "no-notify-on-fail-config")   # (doesn't exist)
os.environ.pop("NTFY_URL", None)
BASE = None
if args.base:
    if os.path.exists(args.base):
        BASE = args.base
    else:
        tar = subprocess.run(["git", "-C", REPO, "archive", args.base, "src/windarr"], capture_output=True)
        if tar.returncode == 0:         # a revision with the package
            out = os.path.join(WORK, "base-rev")
            os.makedirs(out)
            subprocess.run(["tar", "-x", "-C", out], input=tar.stdout, check=True)
            BASE = os.path.join(out, "src", "windarr")
        else:                           # before the package: the single-file script
            BASE = os.path.join(WORK, "windarr.base")

            def show(name):
                return subprocess.run(["git", "-C", REPO, "show", f"{args.base}:{name}"], capture_output=True, text=True)
            r = show("windarr")
            if r.returncode:
                r = show("arr-window")      # a revision from before the rename (2026-11-29)
            r.check_returncode()
            with open(BASE, "w") as f:
                f.write(r.stdout)


def ntfy_section(aw):
    """The built-in ntfy notifier's config section in the version under test."""
    return "[notifiers.ntfy]\n" if getattr(aw, "CONFIG_FORMAT", 1) >= 2 else "[ntfy]\n"


def forbid(*a, **k):
    raise AssertionError("a test reached a real API, the state file or ntfy")


class Facade:
    """A package's modules as one namespace, as the tests were written for the single-file script:
    reading a name gets it from the module that defines it, and setting it sets it there (so a
    function the tests replace is replaced where windarr calls it). Names no module defines are
    kept here."""
    def __init__(self, modules):
        where = {}
        for m in modules:
            for n in ast.parse(open(m.__file__).read()).body:
                if isinstance(n, (ast.FunctionDef, ast.ClassDef)):
                    names = [n.name]
                elif isinstance(n, (ast.Assign, ast.AnnAssign)):
                    names = [t.id for t in (n.targets if isinstance(n, ast.Assign) else [n.target]) if isinstance(t, ast.Name)]
                else:
                    names = []
                for x in names:
                    where.setdefault(x, m)
        object.__setattr__(self, "_where", where)
        object.__setattr__(self, "_own", {})
        # each module by its name in the package ("util", "clients", "notifiers.ntfy"): for names two
        # modules define (available, build)
        object.__setattr__(self, "_mods", {m.__name__.split(".", 1)[1]: m for m in modules if "." in m.__name__})

    def __getattr__(self, name):
        if name in self._own:
            return self._own[name]
        if name not in self._where:
            raise AttributeError(name)
        return getattr(self._where[name], name)

    def __setattr__(self, name, value):
        if name in self._where:
            setattr(self._where[name], name, value)
        else:
            self._own[name] = value

    def __dir__(self):
        return sorted(set(self._where) | set(self._own))


def load(path, name):
    """windarr at `path`: a package folder (seen through a Facade) or an old single-file script."""
    if os.path.isdir(path):
        pkgs = os.path.join(WORK, "pkgs")
        shutil.copytree(path, os.path.join(pkgs, name), ignore=shutil.ignore_patterns("__pycache__"))
        if pkgs not in sys.path:
            sys.path.insert(0, pkgs)
        modules = []
        for dp, _, fs in sorted(os.walk(os.path.join(pkgs, name))):
            for f in sorted(fs):
                if f.endswith(".py") and f != "__main__.py":          # (__main__ would run windarr)
                    rel = os.path.relpath(os.path.join(dp, f), pkgs)[:-3].replace(os.sep, ".")
                    modules.append(importlib.import_module(rel.removesuffix(".__init__")))
        return Facade(modules)
    loader = importlib.machinery.SourceFileLoader(name, path)
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class Fake:
    def __init__(self, aw, name, routes=None):
        self.aw, self.name, self.routes, self.calls = aw, name, routes or {}, []

    def call(self, method, path, params=None, body=None, form=None, timeout=30):
        self.calls.append((method, path, params, body, form))
        if (method, path) not in self.routes:
            raise AssertionError(f"unexpected {self.name} {method} {path}")
        h = self.routes[(method, path)]
        return h(params or {}, body, form) if callable(h) else h

    def get(self, path, timeout=30, **params):
        return self.call("GET", path, params or None)


def apis(aw, **routes):
    A = {k: Fake(aw, k, routes.get(k)) for k in ("sonarr", "radarr", "qbit", "jf", "seerr")}
    if hasattr(aw, "CLIENTS"):   # the client adapters, on the fake qBittorrent (A["qbit"] keeps its calls)
        A["clients"] = {"QBittorrent": aw.QBittorrent(A["qbit"]), "Sabnzbd": aw.SABnzbd()}
        A["torrent"], A["usenet"] = A["clients"]["QBittorrent"], A["clients"]["Sabnzbd"]
    A["cfg"] = {"sonarr": [{"isDefault": True, "activeDirectory": "/Volumes/Media/Series",
                            "activeProfileId": 7}],
                "radarr": [{"isDefault": True, "activeDirectory": "/Volumes/Media/Movies",
                            "activeProfileId": 7}]}
    return A


def full(A, users=None):
    """A as make_apis() builds it, from fake apps (apis()): the shared ones of `A`, and under
    "users" each user's own Sonarr/Radarr, from `users`: {label: a flat A whose sonarr and radarr are
    theirs} (default: alice's are A's). Server ids are 1, 2, ... in that order."""
    F = {k: v for k, v in A.items() if k not in ("sonarr", "radarr")}
    F["users"] = {label: {"sonarr": U.get("sonarr"), "radarr": U.get("radarr"), "sonarr_id": i, "radarr_id": i}
                  for i, (label, U) in enumerate((users or {"alice": A}).items(), 1)}
    return F


def gather(aw, A, st, label="alice"):
    """What a run gathers for one user whose instances are A's (a flat A, apis()): the shared data
    (gather_shared: Jellyfin asked for that user alone), then theirs (gather_user)."""
    F = full(A, {label: A})
    with only_users(aw, label):
        shared = aw.gather_shared(F, st)
        return aw.gather_user(aw.user_view(F, label), shared, label)


def scanned(aw, A, d, st):
    """What run() does once before the windows: scan the torrent client (client_stalled), whose
    answer every window then reads."""
    if hasattr(aw, "client_stalled"):
        aw.client_stalled(A, d, st, False)
        d.setdefault("_stall_stuck", False)
        d.setdefault("_progress", {})


def windowed(aw):
    """aw.window as run() calls it: after its scan of the torrent client (scanned)."""
    def window(A, d, st, *a):
        scanned(aw, A, d, st)
        return aw.window(A, d, st, *a)
    return window


def seerr_user(name, server, admin=False):
    """A Seerr user (GET /user/{id}) on SeerrNG, set up for an instance per user: their request
    destinations are their own servers (id `server`, Sonarr and Radarr)."""
    return {"jellyfinUsername": name, "displayName": name, "permissions": 2 if admin else 0,
            "requestServices": [] if admin else [f"sonarr:{server}", f"radarr:{server}"]}


def mine(d, label="alice"):
    """A user's data as gather_user() makes it: d with whose it is."""
    return dict(d, user=label)


@contextlib.contextmanager
def only_users(aw, *labels):
    """Only these users for a while: a setup check fixture that has no tag for the others would
    report them (a user needs a tag)."""
    saved = aw.USERS
    aw.USERS = {k: v for k, v in saved.items() if k in labels}
    try:
        yield
    finally:
        aw.USERS = saved


def run_quiet(fn, *a):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        try:
            res, err = fn(*a), None
        except Exception as e:
            res, err = None, e
    return res, err, out.getvalue()


def owners(aw, cats):
    """What cleanup_downloads/resume_errored take as Sonarr's/Radarr's torrents in `aw`'s version:
    arr_owners()'s (categories, directories), or a set of categories before it."""
    return None if cats is None else ((set(cats), ()) if hasattr(aw, "arr_owned") else set(cats))


def iso(ts):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


results = []
ApiErr = RuntimeError                 # (set per version below: what it raises for an app's error answer)


def check(version, test, cond, detail=""):
    results.append((version, test, bool(cond), detail))


# ------------------------------------------------------------------ cleanup (fixes 6, 7)
def t_cleanup(aw, ver):
    vol = os.path.join(WORK, ver, "vol") + "/"
    tdir = os.path.join(vol, "Downloads/complete/t1")
    os.makedirs(tdir, exist_ok=True)
    open(os.path.join(tdir, "ep.mkv"), "w").write("x")
    now = time.time()
    H = "A" * 40
    fpath = lambda v: os.path.join(tdir, "ep.mkv") if v == "disk" else "/nonexistent/ep.mkv"

    def scenario(name, *, completion=3600, sonarr_hist=None, radarr_hist=None, sonarr_err=False,
                 st=None, expect_deleted, expect_push=None, repeat=False, ep_file=False, queue=None,
                 managed=frozenset(), ep_mon=True,
                 movie_file=False):
        sent = []
        aw.notify = lambda title, body, urgent=False: sent.append(body)

        def shist(p, b, f):
            if sonarr_err:
                raise ApiErr("Sonarr GET /history: HTTP 500")
            return {"records": sonarr_hist or []}
        A = apis(aw, sonarr={("GET", "/history"): shist,
                             ("GET", "/episode"): [{"id": 101, "hasFile": bool(ep_file), "monitored": ep_mon,
                                                    "episodeFile": {"path": fpath(ep_file)}}]},
                 radarr={("GET", "/history"): {"records": radarr_hist or []}},
                 qbit={("GET", "/torrents/files"): [{"name": "t1/ep.mkv", "priority": 1}],
                       ("POST", "/torrents/delete"): None})
        st = st if st is not None else {}
        for _ in range(2 if repeat else 1):
            t = {"hash": H.lower(), "content_path": tdir, "progress": 1, "state": "stalledUP",
                 "completion_on": now - completion, "save_path": os.path.join(vol, "Downloads/complete"),
                 "name": "Show S01E01", "category": "tv-sonarr"}
            d = {"queue": list(queue or []), "rqueue": [], "_torrents": [t], "series": [{"id": 10}],
                 "movies": [{"id": 7, "hasFile": bool(movie_file), "movieFile": {"path": fpath(movie_file)}}]}
            if "cleanup_downloads" in dir(aw) and aw.cleanup_downloads.__code__.co_varnames[2] == "st":
                if "managed" in aw.cleanup_downloads.__code__.co_varnames:
                    res, err, out = run_quiet(aw.cleanup_downloads, A, d, st, vol, False, "alice", owners(aw, {"tv-sonarr"}), managed)
                else:
                    res, err, out = run_quiet(aw.cleanup_downloads, A, d, st, vol, False, "alice")
            else:
                res, err, out = run_quiet(aw.cleanup_downloads, A, d, vol, False, "alice")
        deleted = any(c[0] == "POST" and c[1] == "/torrents/delete" for c in A["qbit"].calls)
        ok = err is None and deleted == expect_deleted
        if expect_push is not None:
            ok = ok and len(sent) == expect_push
        check(ver, f"cleanup: {name}", ok, f"err={err} deleted={deleted} pushes={len(sent)} {sent[:1]}")

    grab = lambda *ages: [{"eventType": "grabbed", "date": iso(now - a), "seriesId": 10, "episodeId": 101}
                          for a in ages]
    mgrab = lambda age: [{"eventType": "grabbed", "date": iso(now - age), "movieId": 7}]
    scenario("recent Sonarr re-grab, finished 1 h ago: kept, no push", sonarr_hist=grab(3600),
             expect_deleted=False, expect_push=0)
    scenario("recent Sonarr re-grab, finished 4 h ago: kept, one push over two runs", completion=4 * 3600,
             sonarr_hist=grab(4 * 3600), expect_deleted=False, expect_push=1, repeat=True)
    scenario("recent Radarr re-grab: kept", radarr_hist=mgrab(3600), expect_deleted=False)
    scenario("Sonarr history fails, finished 1 h ago: kept", sonarr_err=True, expect_deleted=False)
    scenario("Sonarr history fails, finished 4 days ago: still kept (run() pushes if lookups keep failing)", sonarr_err=True,
             completion=4 * 86400, expect_deleted=False)
    scenario("imported then watched (newest event an import): deleted",
             sonarr_hist=[{"eventType": "downloadFolderImported", "date": iso(now - 3600)}], expect_deleted=True)
    scenario("grab older than 3 days: deleted", sonarr_hist=grab(4 * 86400), expect_deleted=True)
    scenario("re-grabbed again 1 h ago, first re-grab 4 days ago: deleted", sonarr_hist=grab(3600, 4 * 86400),
             expect_deleted=True)
    scenario("grab without a date (treated as old): deleted",
             sonarr_hist=[{"eventType": "grabbed", "seriesId": 10, "episodeId": 101}], expect_deleted=True)
    scenario("ghost we imported (ghosts_done), grab newest: deleted", sonarr_hist=grab(3600),
             st={"ghosts_done": {H: int(now)}}, expect_deleted=True)
    scenario("duplicate re-grab, episode already has a file: deleted", sonarr_hist=grab(3600), ep_file="disk",
             expect_deleted=True)
    scenario("re-grab, Sonarr still lists a file that's gone from disk: kept", sonarr_hist=grab(3600),
             ep_file="gone", expect_deleted=False)
    scenario("duplicate re-grab, episode queued in another download: deleted", sonarr_hist=grab(3600),
             queue=[{"id": 5, "downloadId": "E" * 40, "episodeId": 101, "seriesId": 10}], expect_deleted=True)
    scenario("window's series: re-grab for an episode the window doesn't want: deleted", sonarr_hist=grab(3600),
             managed={10}, ep_mon=False, expect_deleted=True)
    scenario("window's series: re-grab for a wanted episode: kept", sonarr_hist=grab(3600), managed={10},
             expect_deleted=False)
    scenario("no-window series: re-grab for an unmonitored episode (to rewatch): kept", sonarr_hist=grab(3600),
             ep_mon=False, expect_deleted=False)
    scenario("window's series: release picked by hand (interactive search) for an unwanted episode: kept",
             sonarr_hist=[dict(r, data={"releaseSource": "InteractiveSearch"}) for r in grab(3600)],
             managed={10}, ep_mon=False, expect_deleted=False)
    scenario("re-grab for a series no longer in Sonarr: deleted", sonarr_hist=[dict(r, seriesId=99) for r in grab(3600)],
             expect_deleted=True)
    scenario("Radarr re-grab, movie already has a file: deleted", radarr_hist=mgrab(3600), movie_file="disk",
             expect_deleted=True)
    scenario("Radarr re-grab, Radarr still lists a file that's gone from disk: kept", radarr_hist=mgrab(3600),
             movie_file="gone", expect_deleted=False)


# ------------------------------------------------------------------ ghost done detection
def t_ghost_done(aw, ver):
    vol = os.path.join(WORK, ver, "gvol") + "/"
    tdir = os.path.join(vol, "Downloads/complete/g1")
    lib = os.path.join(vol, "Series/S/Season 1")
    os.makedirs(os.path.join(tdir, "Sample"), exist_ok=True)
    os.makedirs(lib, exist_ok=True)
    for f in ("e1.mkv", "e2.mkv", "e1.nfo", "Sample/e1-sample.mkv", "Featurette.mkv"):
        open(os.path.join(tdir, f), "w").write("x")

    def link(n):
        if not os.path.exists(os.path.join(lib, n)):
            os.link(os.path.join(tdir, n), os.path.join(lib, n))
    link("e1.mkv")                                           # E1 imported (hardlink)
    H = "B" * 40

    def ep(i, has, mon=True):
        return {"id": i, "hasFile": has, "monitored": mon,
                "episodeFile": {"path": os.path.join(lib, f"e{i - 100}.mkv")} if has else None}

    def run_ghost(files, grabbed, eps, st):
        A = apis(aw, qbit={("GET", "/torrents/files"): [{"name": f"g1/{f}", "priority": 1} for f in files]},
                 sonarr={("GET", "/history"): {"records": [{"eventType": "grabbed", "id": 9, "seriesId": 10,
                                                            "episodeId": i} for i in grabbed]},
                         ("GET", "/episode"): eps})
        t = {"hash": H, "content_path": tdir, "progress": 1, "state": "stalledUP", "added_on": 0,
             "save_path": os.path.join(vol, "Downloads/complete"), "name": "S S01", "size": 2}
        d = {"queue": [], "rqueue": [], "_torrents": [t]}
        _, err, _ = run_quiet(aw.add_ghost_downloads, A, d, st, vol, [{"id": 10}])
        return d, err

    def known():
        return {"ghosts": {H: {"tries": 1}}, "ghosts_done": {}}

    st = known()
    d, err = run_ghost(["e1.mkv", "e1.nfo", "Sample/e1-sample.mkv"], [101], [ep(101, True)], st)
    check(ver, "ghost: imported mkv + unimported nfo/sample counts as done", err is None and H in st["ghosts_done"]
          and not d["queue"], f"err={err} done={list(st['ghosts_done'])} q={len(d['queue'])}")
    st = known()
    d, err = run_ghost(["e1.mkv", "Featurette.mkv"], [101], [ep(101, True)], st)
    check(ver, "ghost: imported episode + an extra no episode matches counts as done",
          err is None and H in st["ghosts_done"], f"err={err} q={len(d['queue'])}")
    st = known()
    d, err = run_ghost(["e1.mkv", "e2.mkv"], [101, 102], [ep(101, True), ep(102, False)], st)
    check(ver, "ghost: pack partly linked from an earlier import isn't done before its other episode is",
          err is None and H not in st["ghosts_done"] and len(d["queue"]) == 2, f"err={err} done={st['ghosts_done']}")
    st = dict(known(), deferred=[102])
    d, err = run_ghost(["e1.mkv", "e2.mkv"], [101, 102], [ep(101, True), ep(102, False, mon=False)], st)
    check(ver, "ghost: ...also while its missing episode is deferred (unmonitored, still wanted)",
          err is None and H not in st["ghosts_done"], f"err={err}")
    st = {}   # a new re-grab whose wanted episodes all have files already: nothing to import
    d, err = run_ghost(["e1.mkv", "Featurette.mkv"], [101], [ep(101, True)], st)
    check(ver, "ghost: a re-grab with nothing left to import isn't a ghost",
          err is None and not d["queue"] and H not in st.get("ghosts", {}), f"err={err} q={len(d['queue'])}")
    st = {}
    d, err = run_ghost(["e1.mkv", "e2.mkv"], [101, 102], [ep(101, True), ep(102, False)], st)
    check(ver, "ghost: first sighting is detected", err is None and len(d["queue"]) == 2 and H in st.get("ghosts", {}),
          f"err={err} q={len(d['queue'])}")
    st = known()   # a pack with a watched (deleted, unmonitored) episode and the wanted one imported
    os.makedirs(os.path.join(vol, "x"), exist_ok=True)
    d, err = run_ghost(["e2.mkv", "e1.nfo"], [101, 102], [ep(101, False, mon=False), ep(102, False)], st)
    check(ver, "ghost: (control) wanted episode not imported yet: not done", err is None and H not in st["ghosts_done"],
          f"err={err}")
    st = known()   # its series left this user's window (no-window tag): not settled here
    A = apis(aw, qbit={("GET", "/torrents/files"): [{"name": "g1/e2.mkv", "priority": 1}]},
             sonarr={("GET", "/history"): {"records": [{"eventType": "grabbed", "id": 9, "seriesId": 10,
                                                        "episodeId": 102}]}})
    t = {"hash": H, "content_path": tdir, "progress": 1, "state": "stalledUP", "added_on": 0,
         "save_path": os.path.join(vol, "Downloads/complete"), "name": "S S01", "size": 2}
    d = {"queue": [], "rqueue": [], "_torrents": [t]}
    _, err, _ = run_quiet(aw.add_ghost_downloads, A, d, st, vol, [{"id": 11}])
    check(ver, "ghost: grabs for a series that left the window: forgotten, not settled", err is None
          and H not in st["ghosts_done"] and H not in st["ghosts"] and not d["queue"],
          f"err={err} done={st['ghosts_done']} ghosts={st['ghosts']}")
    link("e2.mkv")
    for f, size in (("S.S01E05.Sample.mkv", 1000), ):
        open(os.path.join(tdir, f), "w").write("x")
    A = apis(aw, qbit={("GET", "/torrents/files"): [{"name": "g1/e1.mkv", "priority": 1, "size": 1000},
                                                     {"name": "g1/S.S01E05.Sample.mkv", "priority": 1, "size": 1000}]},
             sonarr={("GET", "/history"): {"records": [{"eventType": "grabbed", "id": 9, "seriesId": 10, "episodeId": i}
                                                       for i in (101, 105)]},
                     ("GET", "/episode"): [ep(101, True), ep(105, False)]})
    t = {"hash": H, "content_path": tdir, "progress": 1, "state": "stalledUP", "added_on": 0,
         "save_path": os.path.join(vol, "Downloads/complete"), "name": "S S01", "size": 2}
    st = known()
    d = {"queue": [], "rqueue": [], "_torrents": [t]}
    _, err, _ = run_quiet(aw.add_ghost_downloads, A, d, st, vol, [{"id": 10}])
    check(ver, "ghost: an episode titled 'Sample' (full size) keeps a pack ghost open until it's imported",
          err is None and H not in st["ghosts_done"], f"err={err} done={st['ghosts_done']}")
    A = apis(aw, qbit={("GET", "/torrents/files"): [{"name": "g1/Featurette.mkv", "priority": 1}]},   # (not linked)
             sonarr={("GET", "/history"): lambda p, b, f: (_ for _ in ()).throw(aw.Outage("timed out"))})
    d = {"queue": [], "rqueue": [], "_torrents": [t]}
    res, err, _ = run_quiet(aw.add_ghost_downloads, A, d, {}, vol, [{"id": 10}])
    check(ver, "ghost: a history timeout makes the window wait a run", err is None and res is True and not d["queue"],
          f"err={err!r} res={res}")
    st = known()   # every video file linked, but its grab also named E3, which the pack lacks: done
    d, err = run_ghost(["e1.mkv", "e2.mkv"], [101, 102, 103], [ep(101, True), ep(102, True), ep(103, False)], st)
    check(ver, "ghost: fully linked, though its grab named an episode the pack lacks: done",
          err is None and H in st["ghosts_done"], f"err={err} done={st['ghosts_done']} q={len(d['queue'])}")
    st = known()
    d, err = run_ghost(["e2.mkv", "Featurette.mkv"], [101, 102], [ep(101, False, mon=False), ep(102, True)], st)
    check(ver, "ghost: pack with a watched episode is done once the wanted one is imported",
          err is None and H in st["ghosts_done"], f"err={err}")


# ------------------------------------------------------------------ lookup flags, file names
def t_lookup_and_media(aw, ver):
    old = [{"eventType": "grabbed", "date": iso(time.time() - 10 * 86400), "seriesId": 10, "episodeId": 101}]
    A = apis(aw, sonarr={("GET", "/history"): {"records": old}}, radarr={("GET", "/history"): {"records": []}})
    d = {"queue": [], "rqueue": [], "movies": [], "series": [{"id": 10}]}
    res, err, _ = run_quiet(aw.waiting_grab, A, d, "F" * 40)
    check(ver, "lookup: a successful lookup of an old grab counts as working",
          err is None and res == "" and d.get("_lookup_ok") and not d.get("_lookup_error"), f"err={err} d={d}")

    def boom(p, b, f):
        raise ApiErr("Sonarr GET /history: HTTP 500")
    A = apis(aw, sonarr={("GET", "/history"): boom})
    d = {"queue": [], "rqueue": [], "movies": [], "series": []}
    res, err, _ = run_quiet(aw.waiting_grab, A, d, "F" * 40)
    check(ver, "lookup: a failed lookup is noted and keeps the torrent",
          err is None and res is None and d.get("_lookup_error") and not d.get("_lookup_ok"), f"err={err} d={d}")
    calls = []

    def hang(p, b, f):
        calls.append(1)
        raise aw.Outage("Sonarr unreachable: timed out")
    A = apis(aw, sonarr={("GET", "/history"): hang})
    d = {"queue": [], "rqueue": [], "movies": [], "series": []}
    r1, err1, _ = run_quiet(aw.waiting_grab, A, d, "F" * 40)
    r2, err2, _ = run_quiet(aw.waiting_grab, A, d, "E" * 40)
    check(ver, "lookup: a timeout counts as a failure, and the app isn't asked again that run",
          err1 is None and err2 is None and r1 is None and r2 is None and d.get("_lookup_error") and len(calls) == 1,
          f"err={err1, err2} res={r1, r2} calls={len(calls)} d={d}")
    cases = {"g1/sample.mkv": False, "g1/Sample.mkv": False, "Sample/x.mkv": False, "show-sample.mkv": False,
             "sample1.mkv": False, "Show - S03E07 - Sample Size.mkv": True, "The.Sample.S01E01.mkv": True,
             "Show.S01E02.Sample.Day.mkv": True, "g1/Show.S01E01.1080p.mkv": True, "e1.nfo": False,
             "VIDEO_TS/VTS_01_1.VOB": False, "x.divx": True}
    bad = {n: aw.is_media(n) for n, want in cases.items() if aw.is_media(n) != want}
    if "largest" in aw.is_media.__code__.co_varnames:   # sample by name AND size
        for args, want in ((("Show.S01E05.Sample.mkv", 900, 1000), True), (("x-sample.mkv", 50, 1000), False),
                           (("Sample/x.mkv", 40, 1000), False)):
            if aw.is_media(*args) != want:
                bad[args] = aw.is_media(*args)
    check(ver, "files: samples are skipped, episodes with 'sample' in the title aren't", not bad, f"wrong: {bad}")


# ------------------------------------------------------------------ settings of other apps
def t_setup(aw, ver):
    saved = {k: getattr(aw, k) for k in ("SAB_INI", "STATE_PATH", "load_state", "save_state", "run")
             if hasattr(aw, k)}
    try:
        with only_users(aw, "alice", "bob"):   # (carol has no tag in its fixture)
            _t_setup(aw, ver)
    finally:
        for k, v in saved.items():
            setattr(aw, k, v)   # (later tests keep the harness's guards)


def _t_setup(aw, ver):
    if not hasattr(aw, "SetupProblem"):
        return check(ver, "setup: wrong settings stop the run, alert once", False, "no check_setup")
    ini = os.path.join(WORK, ver + "-sabnzbd.ini")
    os.makedirs(os.path.dirname(ini), exist_ok=True)
    with open(ini, "w") as f:
        f.write("[misc]\ncomplete_dir = /Volumes/Media/Downloads/complete\n[categories]\n"
                + "".join(f"[[{u}-{k}]]\nname = {u}-{k}\ndir = /Volumes/{u.capitalize()}/Downloads/complete\n"
                          for u in ("alice", "bob") for k in ("tv", "movies")))
    aw.SAB_INI = ini
    cfg = {"hard": True, "unmon": True, "path": "/Volumes/Alice/Downloads", "search_off": True}

    def clients(catfield, prefix, u):   # (each user's own instance: its clients are theirs, no tags)
        return [{"name": f"qBittorrent ({u})", "implementation": "QBittorrent", "protocol": "torrent", "enable": True,
                 "tags": [], "fields": [{"name": catfield, "value": f"{prefix}-{u}"}]},
                {"name": f"SABnzbd ({u})", "implementation": "Sabnzbd", "protocol": "usenet", "enable": True, "tags": [],
                 "fields": [{"name": catfield, "value": f"{u}-{'tv' if catfield == 'tvCategory' else 'movies'}"}]}]

    def cats(p, b, f):
        c = {}
        for u in ("alice", "bob"):
            base = cfg["path"] if u == "alice" else "/Volumes/Bob/Downloads"
            for prefix in ("tv-sonarr", "radarr"):
                c[f"{prefix}-{u}"] = {"savePath": base + "/complete", "download_path": base + "/incomplete"}
        return c
    mm = lambda noun: (lambda p, b, f: {"copyUsingHardlinks": cfg["hard"],
                                        f"autoUnmonitorPreviouslyDownloaded{noun}": cfg["unmon"]})
    prefs = {"use_category_paths_in_manual_mode": True, "temp_path_enabled": True,
             "save_path": "/Volumes/Media/Downloads/complete",
             "temp_path": "/Volumes/Media/Downloads/incomplete"}
    A = apis(aw, qbit={("GET", "/app/preferences"): lambda p, b, f: dict(prefs),
                       ("GET", "/torrents/categories"): cats},
             # (SeerrNG, routing set up: each user may request to their own servers only, ids 1 and 2)
             seerr={("GET", "/user/3"): seerr_user("alice", 1), ("GET", "/user/2"): seerr_user("bob", 2),
                    ("GET", "/user/1"): seerr_user("carol", 3)})
    own = {}
    for u in ("alice", "bob"):
        U = u.capitalize()
        own[u] = apis(aw, sonarr={("GET", "/config/mediamanagement"): mm("Episodes"), ("GET", "/queue"): {"records": []},
                                  ("GET", "/rootfolder"): [{"path": f"/Volumes/{U}/Series"}],
                                  ("GET", "/config/downloadclient"): {"enableCompletedDownloadHandling": True},
                                  ("GET", "/downloadclient"): clients("tvCategory", "tv-sonarr", u)},
                      radarr={("GET", "/config/mediamanagement"): mm("Movies"), ("GET", "/queue"): {"records": []},
                              ("GET", "/config/downloadclient"): {"enableCompletedDownloadHandling": True},
                              ("GET", "/downloadclient"): clients("movieCategory", "radarr", u),
                              ("GET", "/rootfolder"): [{"path": f"/Volumes/{U}/Movies"}]})
    F = full(A, own)
    A["cfg"].update({app: [{"id": i, "name": f"{app.capitalize()} {u}", "requestButtonLabel": u}
                           for i, u in ((1, "Alice"), (2, "Bob"))] for app in ("sonarr", "radarr")})

    def run_check(st, *outages):
        for x in A["cfg"]["sonarr"]:
            x["preventSearch"] = cfg["search_off"]
        return run_quiet(aw.check_setup, F, st, False, *outages)
    st = {}
    probs, err, out = run_check(st)
    check(ver, "setup: the current settings raise nothing", err is None and probs == {} and not st["setup_problems"],
           f"err={err} problems={probs} out={out}")

    # SeerrNG's Download Recovery job (Seerr's settings: jobs["download-recovery"]): a problem while it's
    # on and windarr cleans the queues itself (stall_hours, blocked_import_hours, block_fakes); none on
    # stock Seerr (no such key), with the job off, or with windarr's three off; whatever the number of
    # users, under one key
    saved_dl = {k: getattr(aw, k) for k in ("STALL", "BLOCKED", "BLOCK_FAKES")}
    got = {}

    def recovery(job, stall=24 * 3600, blocked=6 * 3600, fakes=False, users=None):
        aw.STALL, aw.BLOCKED, aw.BLOCK_FAKES = stall, blocked, fakes
        A["cfg"]["jobs"] = {"availability-sync": {"schedule": "0 0 5 * * *"}}
        if job is not None:
            A["cfg"]["jobs"]["download-recovery"] = job
        try:
            if users:
                with only_users(aw, *users):
                    p, e, _ = run_check({})
            else:
                p, e, _ = run_check({})
        finally:
            A["cfg"].pop("jobs", None)
            for k, v in saved_dl.items():
                setattr(aw, k, v)
        return None if e is not None else sorted(p)
    on = {"schedule": "0 */5 * * * *", "enabled": True}
    got["on"] = recovery(on)
    got["on, no enabled key"] = recovery({"schedule": "0 */5 * * * *"})
    got["on, one user"] = recovery(on, users=("alice",))
    got["on, only block_fakes"] = recovery(on, stall=0, blocked=0, fakes=True)
    got["on, a job that isn't a dict"] = recovery("0 */5 * * * *")
    got["on, only blocked imports"] = recovery(on, stall=0, fakes=False)
    got["stock Seerr"] = recovery(None)
    got["off"] = recovery({"schedule": "0 */5 * * * *", "enabled": False})
    got["windarr's off"] = recovery(on, stall=0, blocked=0, fakes=False)
    key = ["seerr:download-recovery"]
    aw.STALL = 24 * 3600
    A["cfg"]["jobs"] = {"download-recovery": on}
    msg = (run_check({})[0] or {}).get("seerr:download-recovery", "")
    A["cfg"].pop("jobs")
    for k, v in saved_dl.items():
        setattr(aw, k, v)
    check(ver, "setup: SeerrNG's Download Recovery job on while windarr removes stalled downloads or blocked imports "
               "is a problem (one key); not on stock Seerr, with the job off, or with only block_fakes on",
          got == {"on": key, "on, no enabled key": key, "on, one user": key, "on, only block_fakes": [],
                  "on, a job that isn't a dict": key,
                  "on, only blocked imports": key, "stock Seerr": [], "off": [], "windarr's off": []}
          and "Settings > Jobs & Cache > Download Recovery" in msg and "stall_hours = 0" in msg
          and "blocked_import_hours = 0" in msg and "block_fakes" not in msg and "[downloads]" in msg,
          f"{got}\n{msg}")
    cfg.update(hard=False, path="/Volumes/Media/Downloads", search_off=False)
    st["setup_checked"] -= aw.SETUP_CHECK_EVERY   # an hour later: due
    probs, err, _ = run_check(st)
    probs2, err2, _ = run_check(st)     # not due, but checked again every run while something is wrong
    real_prefs = A["qbit"].routes[("GET", "/app/preferences")]

    def down(p, b, f):
        raise aw.Outage("qBittorrent unreachable")
    A["qbit"].routes[("GET", "/app/preferences")] = down
    outs = []                               # the client down while something is wrong: still wrong (kept), and
    probs_out, err_out, _ = run_check(st, outs)   # the outage goes to run() (for main()'s outage clock)
    A["qbit"].routes[("GET", "/app/preferences")] = real_prefs
    down_after = st.get("setup_down")   # (both users unchecked: due again next run)
    st["setup_problems"], st["setup_down"] = {}, []
    probs3, _, _ = run_check(st)        # (fine and not due: not checked)
    want = {"sonarr:alice:hardlinks", "radarr:alice:hardlinks", "sonarr:bob:hardlinks", "radarr:bob:hardlinks",
            "seerr:search:alice", "seerr:search:bob"}
    check(ver, "setup: wrong settings found in both apps of every user's, rechecked every run while wrong; an outage "
               "meanwhile keeps the problems and is handed over",
           err is None and len(probs) == 8 and want <= set(probs) and probs2 == probs and probs3 == {}
           and err_out is None and probs_out == probs and down_after == ["alice", "bob"]
           and len(outs) == 2 and all(isinstance(x, aw.Outage) for x in outs)
           and "Sonarr (bob)" in probs["sonarr:bob:hardlinks"]
           and all(len(m) <= 195 for m in probs.values()), f"err={err} problems={list(probs)} {probs3} out={probs_out} {err_out!r}")

    # Seerr answering with an error isn't "user missing" (the check raises: last result stands); a 404 is
    cfg.update(hard=True, path="/Volumes/Alice/Downloads", search_off=True)
    st = {}
    A["seerr"].routes[("GET", "/user/3")] = err500 = lambda p, b, f: (_ for _ in ()).throw(ApiErr("HTTP 500"))
    probs, err, _ = run_check(st)
    A["seerr"].routes[("GET", "/user/3")] = lambda p, b, f: (_ for _ in ()).throw(ApiErr("Seerr: HTTP 404"))
    probs404, err404, _ = run_check(st)
    A["seerr"].routes[("GET", "/user/3")] = seerr_user("alice", 1)
    check(ver, "setup: a Seerr error is no problem found (the check fails), a 404 is one",
          isinstance(err, RuntimeError) and probs is None and err404 is None and list(probs404) == ["seerr:user:alice"],
          f"err={err!r} probs={probs} 404={probs404} {err404!r}")
    # a root folder that is the user's space itself; a user's instance with no root folder in their
    # space (another user's, say) is a problem; a user without a Radarr of their own is fine; a Seerr
    # user's Jellyfin name in another case is the same name
    S_alice = own["alice"]["sonarr"]
    roots = S_alice.routes[("GET", "/rootfolder")]
    S_alice.routes[("GET", "/rootfolder")] = [{"path": "/Volumes/Alice"}]
    probs_top, err_top, _ = run_check({})
    S_alice.routes[("GET", "/rootfolder")] = [{"path": "/Volumes/Bob/Series"}]
    probs_root, err_root, _ = run_check({})
    S_alice.routes[("GET", "/rootfolder")] = roots
    F["users"]["bob"]["radarr"] = None           # (and so his request destinations: his Sonarr alone)
    A["seerr"].routes[("GET", "/user/2")] = dict(seerr_user("bob", 2), requestServices=["sonarr:2"])
    probs_one, err_one, _ = run_check({})
    F["users"]["bob"]["radarr"] = own["bob"]["radarr"]
    A["seerr"].routes[("GET", "/user/2")] = seerr_user("bob", 2)
    A["seerr"].routes[("GET", "/user/3")] = dict(seerr_user("alice", 1), jellyfinUsername="Alice")
    probs_case, err_case, _ = run_check({})
    A["seerr"].routes[("GET", "/user/3")] = seerr_user("alice", 1)
    check(ver, "setup: a root folder can be the user's space itself", err_top is None and probs_top == {},
          f"err={err_top!r} problems={probs_top}")
    check(ver, "setup: a user's instance needs a root folder in their space; one app of their own is enough",
          err_root is None and list(probs_root) == ["sonarr:alice:root"] and err_one is None and probs_one == {},
          f"root: {probs_root} {err_root!r}; one app: {probs_one} {err_one!r}")
    check(ver, "setup: a Seerr user's Jellyfin name may differ in case", err_case is None and probs_case == {},
          f"err={err_case!r} problems={probs_case}")
    # relative folders: qBittorrent's under its default save folder, SABnzbd's under complete_dir;
    # SABnzbd category names in any case
    with open(ini, "w") as f:
        f.write("[misc]\ncomplete_dir = /Volumes/Bob/Downloads\n[categories]\n"
                "[[Alice-TV]]\ndir = /Volumes/Alice/Downloads/complete\n[[alice-movies]]\n"
                "dir = /Volumes/Alice/Downloads/complete\n[[bob-tv]]\ndir = complete\n[[bob-movies]]\ndir = \"\"\n")
    sab = aw.sab_category_dirs()
    prefs["save_path"] = "/Volumes/Alice/Downloads"
    real_cats = A["qbit"].routes[("GET", "/torrents/categories")]
    A["qbit"].routes[("GET", "/torrents/categories")] = lambda p, b, f: dict(
        real_cats(p, b, f), **{"tv-sonarr-alice": {"savePath": "complete", "download_path": "/Volumes/Alice/Downloads/incomplete"}})
    probs, err, out = run_check({})
    A["qbit"].routes[("GET", "/torrents/categories")] = real_cats
    check(ver, "setup: relative folders and SABnzbd's category case are understood",
          err is None and probs == {} and sab.get("alice-tv") == "/Volumes/Alice/Downloads/complete"
          and sab.get("bob-tv") == "/Volumes/Bob/Downloads/complete" and sab.get("bob-movies") == "/Volumes/Bob/Downloads",
          f"err={err} problems={probs} sab={sab}")

    # run(): a check error while a problem is known stops the run as that error (its own alert); with
    # nothing known wrong, the run goes on (past the check: gather is reached)
    real = {k: getattr(aw, k) for k in ("make_apis", "check_setup", "gather_shared")}
    try:
        aw.make_apis = lambda: F

        def broken(*a):
            raise ApiErr("Seerr: HTTP 500")

        def reached(*a):
            raise LookupError("gather reached")
        aw.check_setup, aw.gather_shared = broken, reached
        args = type("Args", (), {"release": False, "undrop": None, "dry_run": False, "verbose": False})()
        _, e1, _ = run_quiet(aw.run, args, {"setup_problems": {"sonarr:hardlinks": "x"}})
        _, e2, _ = run_quiet(aw.run, args, {})
    finally:
        for k, v in real.items():
            setattr(aw, k, v)
    check(ver, "setup: a failing check stops the run if a problem is known, else the run goes on",
          isinstance(e1, RuntimeError) and "500" in str(e1) and isinstance(e2, LookupError), f"e1={e1!r} e2={e2!r}")

    # the whole path: run() stops before changing anything, main() alerts once per distinct set
    store, lines = {}, []
    aw.STATE_PATH = os.path.join(WORK, ver + "-state", "state.json")
    aw.load_state, aw.save_state = (lambda *a: json.loads(json.dumps(store))), (lambda st: store.update(st) or None)
    real_run, real_argv = aw.run, sys.argv
    sys.argv = ["windarr"]
    seq = [{"sonarr:hardlinks": "Sonarr: hardlinks off"}, {"sonarr:hardlinks": "Sonarr: hardlinks off"},
           {"sonarr:hardlinks": "Sonarr: hardlinks off", "seerr:search": "Seerr: search on"}, {}]
    rcs = []
    try:
        for probs in seq:
            def fake_run(args, st, probs=probs):
                if probs:
                    raise aw.SetupProblem(probs)
            aw.run = fake_run
            rc, err, out = run_quiet(aw.main)
            rcs.append(rc)
            lines.append(out)
    finally:
        aw.run, sys.argv = real_run, real_argv
    check(ver, "setup: a wrong setting fails the run and alerts once per distinct set, then 'recovered'",
           rcs == [1, 0, 1, 0] and "Traceback" not in "".join(lines) and "- Sonarr: hardlinks off" in lines[0]
           and not lines[1] and "recovered" in lines[3], f"rcs={rcs} out={lines}")


# ------------------------------------------------------------------ retry throttle (fix 2)
def t_throttle(aw, ver):
    G, X = "C" * 40, "D" * 40
    st = {"manual_import": {G: time.time(), X: time.time()}, "ghosts": {G: {"tries": 1}}}
    d = {"queue": [], "rqueue": [], "series": []}
    _, err, _ = run_quiet(aw.unblock_imports, apis(aw), d, st, "/Volumes/Alice/", False, "alice")
    check(ver, "throttle: another user's known ghost keeps its retry timer",
          err is None and G in st["manual_import"] and X not in st["manual_import"], f"err={err} {list(st['manual_import'])}")


def t_prune(aw, ver):
    now = time.time()

    def ep(i, season, mon, days_ago):
        return {"id": i, "seasonNumber": season, "episodeNumber": 1, "monitored": mon, "hasFile": False,
                "airDateUtc": iso(now - days_ago * 86400)}

    def case(status, eps):
        """One empty alice show (id 60), first seen empty long ago: is it removed?"""
        show = {"id": 60, "tvdbId": 600, "title": "X", "year": 2020, "path": "/Volumes/Alice/Series/X",
                "tags": [1], "statistics": {"episodeFileCount": 0}, "status": status, "monitorNewItems": "all"}
        d = {"series": [show], "movies": [], "queue": [], "rqueue": [], "_eps": {60: eps}, "user": "alice"}
        st = {"prune_seen": {"series:60": now - aw.PRUNE_AFTER - 60}, "deferred": [], "paused_upgrades": []}
        A = apis(aw, sonarr={("DELETE", "/series/60"): None},
                 seerr={("GET", "/media"): {"results": [], "pageInfo": {"results": 0}}})
        _, err, _ = run_quiet(aw.prune_empty, A, d, st, False, {})
        return err, any(c[:2] == ("DELETE", "/series/60") for c in A["sonarr"].calls)

    # an ended show, everything deleted, only the specials from the request still monitored
    err, gone = case("ended", [ep(1, 0, True, 5000), ep(2, 1, False, 5000)])
    check(ver, "prune: monitored specials alone don't keep an empty show", err is None and gone, f"err={err!r}")
    # a monitored regular episode still keeps it
    err, gone = case("ended", [ep(1, 0, True, 5000), ep(2, 1, True, 10)])
    check(ver, "prune: show with a monitored episode is kept", err is None and not gone, f"err={err!r}")
    # a running show that monitors new seasons: kept
    err, gone = case("continuing", [ep(1, 3, False, 40)])
    check(ver, "prune: running show monitoring new seasons is kept", err is None and not gone, f"err={err!r}")


# ------------------------------------------------------------------ carol as a user (2026-11-29)
def t_users(aw, ver):
    if "carol" not in aw.USERS:
        return check(ver, "users: carol has a window", False, "carol not in USERS")
    now = time.time()
    old = iso(now - 30 * 86400)

    # every show keeps its next 3 unwatched episodes ready, and nothing past them is fetched
    def ahead(name, played=(), on_disk=()):
        vol, d, st = window_setup(aw, ver, name, 100e9, [], [], [(100 + n, n, True) for n in range(1, 7)])
        for e in d["_eps"][10]:
            if e["id"] in on_disk:
                path = vol + f"Series/S/e{e['episodeNumber']}.mkv"
                open(path, "w").close()
                e.update(hasFile=True, episodeFile={"id": e["id"], "path": path, "size": 1e9})
        d["played"]["alice"] = [vol + "Series/S/" + p for p in played]
        A = apis(aw, sonarr={("PUT", "/episode/monitor"): None, ("POST", "/command"): None})
        cfg = {"volume": vol, "jellyfin_user": "alice", "seerr_id": 3}
        _, err, out = run_quiet(windowed(aw), A, d, st, False, "alice", cfg, set(), [], None)
        return err, st, out
    err, st, out = ahead("a1")
    check(ver, "users: with plenty of room, only the next 3 episodes are fetched",
          err is None and set(st["deferred"]) == {104, 105, 106}, f"err={err!r} deferred={st.get('deferred')}\n{out}")
    err, st, out = ahead("a2", played=["e1.mkv"], on_disk=(101,))
    check(ver, "users: once one is watched, the next one joins (still 3 ahead)",
          err is None and set(st["deferred"]) == {105, 106}, f"err={err!r} deferred={st.get('deferred')}\n{out}")
    err, st, out = ahead("a3", on_disk=(104,))
    check(ver, "users: an episode past the next 3 already on disk stays, upgrades paused",
          err is None and 104 in st.get("paused_upgrades", []) and "delete" not in out
          and {105, 106} <= set(st["deferred"]),
          f"err={err!r} deferred={st.get('deferred')} paused={st.get('paused_upgrades')}\n{out}")

    # the margin a user's entry sets
    for name, cfg_margin, want in (("m1", None, 70e9 - aw.MARGIN), ("m2", 60e9, 10e9)):
        vol, d, st = window_setup(aw, ver, name, 70e9, [], [], [(101, 1, True)])
        cfg = {"volume": vol, "jellyfin_user": "alice", "seerr_id": 3}
        if cfg_margin:
            cfg["margin"] = cfg_margin
        report = []
        A = apis(aw, sonarr={("PUT", "/episode/monitor"): None, ("POST", "/command"): None})
        _, err, out = run_quiet(windowed(aw), A, d, st, False, "alice", cfg, set(), report, None)
        check(ver, f"users: window keeps the user's margin free ({name})",
              err is None and report and abs(report[0][2] - want) < 1, f"err={err!r} report={report[:1]}")

    # Seerr requests in a user's instance: a series is the window's; one tagged no-window is searched
    d = {"series": [{"id": 1, "tvdbId": 11, "title": "Mine", "path": "/Volumes/Media/Series/Mine", "tags": []},
                    {"id": 2, "tvdbId": 12, "title": "Else", "path": "/Volumes/Media/Series/Else", "tags": [9]}],
         "user": "carol", "tags": {"no-window": 9}, "requests": [{"id": i, "type": "tv", "status": 2, "media": {"tvdbId": tv},
                                     "requestedBy": {"id": 1, "displayName": "carol"}, "updatedAt": old}
                                    for i, tv in ((1, 11), (2, 12))]}
    A = apis(aw, sonarr={("POST", "/command"): None})
    _, err, out = run_quiet(aw.handle_requests, A, d, {}, False, False)
    searched = [c[3].get("seriesId") for c in A["sonarr"].calls]
    check(ver, "users: new request: a series left to its window, a no-window one searched",
          err is None and searched == [2], f"err={err!r} searched={searched}")

    # whose requests define a show's seasons
    t0 = aw.parse_ts(old)
    s = {"tvdbId": 1000}
    eps = [{"seasonNumber": n, "airDateUtc": iso(now - (400 - n) * 86400)} for n in (1, 2, 3)]
    def seasons(reqs, user="carol"):
        return aw.requested_seasons({"tv_requests": {1000: reqs}}, s, eps, user)
    check(ver, "users: every request in my instance sets my seasons, whoever made it",
          seasons([("alice", t0, {1}, 5)]) == {1} and seasons([("carol", t0, {2}, 6), (None, t0, {3}, 7)]) == {2, 3}
          and seasons([]) is None,
          f"{seasons([('alice', t0, {1}, 5)])} {seasons([('carol', t0, {2}, 6), (None, t0, {3}, 7)])}")

    # cleanup only touches the categories Sonarr/Radarr use; none known yet: nothing
    vol = os.path.join(WORK, ver, "cat") + "/"
    os.makedirs(vol + "Downloads/complete", exist_ok=True)
    t = {"hash": "abc", "content_path": vol + "Downloads/complete/x", "progress": 1, "state": "stalledUP",
         "completion_on": now - 86400, "save_path": vol + "Downloads/complete", "name": "x", "category": "prowlarr"}
    for cats in ({"tv-sonarr"}, None):
        d = {"queue": [], "rqueue": [], "_torrents": [dict(t, category="prowlarr" if cats else "tv-sonarr")],
             "series": [], "movies": []}
        A = apis(aw)
        _, err, out = run_quiet(aw.cleanup_downloads, A, d, {}, vol, False, "carol", owners(aw, cats))
        check(ver, f"users: cleanup leaves torrents outside Sonarr's/Radarr's categories ({cats})",
              err is None and not A["qbit"].calls, f"err={err!r} calls={A['qbit'].calls}")

    # Seerr labels: a title in the user's space keeps its requests (label reset); one outside it, or
    # gone from their Sonarr, is cleared
    d = {"user": "carol", "series": [{"id": 1, "tvdbId": 21, "title": "Mine", "path": "/Volumes/Media/Series/Mine",
                     "statistics": {"episodeFileCount": 0}},
                    {"id": 2, "tvdbId": 22, "title": "Else", "path": "/Volumes/Other/Else",
                     "statistics": {"episodeFileCount": 0}}],
         "movies": [], "requests": [],
         "_seerr_media": [{"id": 31, "mediaType": "tv", "tvdbId": 21, "status": 7, "updatedAt": old},
                          {"id": 32, "mediaType": "tv", "tvdbId": 22, "status": 7, "updatedAt": old},
                          {"id": 33, "mediaType": "tv", "tvdbId": 23, "status": 7, "updatedAt": old}]}
    A = apis(aw, seerr={("POST", "/media/31/unknown"): None, ("DELETE", "/media/32"): None,
                        ("DELETE", "/media/33"): None})
    _, err, out = run_quiet(aw.tidy_seerr_deleted, A, d, False, {})
    got = sorted((c[0], c[1]) for c in A["seerr"].calls)
    check(ver, "users: Seerr labels: reset on a user's volume, cleared elsewhere or once gone",
          err is None and got == [("DELETE", "/media/32"), ("DELETE", "/media/33"), ("POST", "/media/31/unknown")],
          f"err={err!r} calls={got}")

    # setup: every enabled client of a user's instance is theirs (tagged or not), checked against their
    # space; the categories cleanup may touch are kept
    saved_ini = aw.SAB_INI
    ini = os.path.join(WORK, ver + "-sab2.ini")
    with open(ini, "w") as f:
        f.write("[misc]\ncomplete_dir = /Volumes/Media/Downloads/complete\n[categories]\n"
                "[[tv]]\nname = tv\ndir = \n[[movies]]\nname = movies\ndir = \n")
    aw.SAB_INI = ini
    try:
        for save, want_problem in (("/Volumes/Media/Downloads/complete", False),
                                   ("/Volumes/Alice/Downloads/complete", True)):
            def clients(catfield, cat, sabcat):
                return [{"implementation": "QBittorrent", "protocol": "torrent", "enable": True, "tags": [],
                         "fields": [{"name": catfield, "value": cat},
                                    {"name": catfield.replace("Category", "ImportedCategory"), "value": cat + "-done"}]},
                        {"implementation": "Sabnzbd", "protocol": "usenet", "enable": True, "tags": [], "fields": [{"name": catfield, "value": sabcat}]}]
            common = lambda noun: {("GET", "/config/mediamanagement"): {"copyUsingHardlinks": True,
                                                                        f"autoUnmonitorPreviouslyDownloaded{noun}": True},
                                   ("GET", "/config/downloadclient"): {"enableCompletedDownloadHandling": True},
                                   ("GET", "/tag"): [{"label": "carol", "id": 6}], ("GET", "/queue"): {"records": []}}
            A = apis(aw, qbit={("GET", "/app/preferences"): {"use_category_paths_in_manual_mode": True,
                                                             "save_path": "/Volumes/Media/Downloads/complete"},
                               ("GET", "/torrents/categories"): {c: {"savePath": save} for c in ("tv-sonarr", "radarr")}},
                     sonarr={**common("Episodes"), ("GET", "/downloadclient"): clients("tvCategory", "tv-sonarr", "tv"),
                             ("GET", "/rootfolder"): [{"path": "/Volumes/Media/Series"}]},
                     radarr={**common("Movies"), ("GET", "/downloadclient"): clients("movieCategory", "radarr", "movies"),
                             ("GET", "/rootfolder"): [{"path": "/Volumes/Media/Movies"}]},
                     seerr={("GET", f"/user/{c['seerr_id']}"): {"jellyfinUsername": c["jellyfin_user"]}
                            for c in aw.USERS.values()})
            A["cfg"]["sonarr"][0]["preventSearch"] = True
            st = {}
            with only_users(aw, "carol"):
                probs, err, out = run_quiet(aw.check_setup, full(A, {"carol": A}), st, False)
            ok = err is None and bool(probs) == want_problem and (not want_problem or "qbit:tv-sonarr" in probs)
            check(ver, f"users: setup check takes the clients of a user's instance as theirs "
                       f"({'wrong folder' if want_problem else 'fine'})",
                  ok and st.get("arr_categories") == ["radarr", "radarr-done", "tv-sonarr", "tv-sonarr-done"],
                  f"err={err!r} problems={probs} cats={st.get('arr_categories')}")
        # a client tagged for something (an old user tag): still the user's, its folder checked too
        with open(ini, "w") as f:
            f.write("[misc]\ncomplete_dir = /Volumes/Alice/Downloads/complete\n[categories]\n"
                    "[[tv]]\nname = tv\ndir = \n[[movies]]\nname = movies\ndir = \n")
        for app in ("sonarr", "radarr"):
            for c in A[app].routes[("GET", "/downloadclient")]:
                if c["implementation"] == "QBittorrent":
                    c["tags"] = [6]
        A["qbit"].routes[("GET", "/torrents/categories")] = {c: {"savePath": "/Volumes/Media/Downloads/complete"}
                                                           for c in ("tv-sonarr", "radarr")}
        with only_users(aw, "carol"):
            probs, err, out = run_quiet(aw.check_setup, full(A, {"carol": A}), {}, False)
        check(ver, "users: setup check: tags on a client don't matter, every client is checked",
              err is None and "sab:tv" in (probs or {}) and "sab:movies" in (probs or {}),
              f"err={err!r} problems={probs}")
    finally:
        aw.SAB_INI = saved_ini


# ------------------------------------------------------------------ making room (2026-11-29)
def t_room(aw, ver):
    """Show A has E1-E8 on disk (2 GB each), show B is new (E1-E6 missing, ~3 GB each)."""
    now = time.time()

    def setup(name, free):
        vol = os.path.join(WORK, ver, name) + "/"
        eps = {10: [], 11: []}
        for n in range(1, 9):
            path = vol + f"Series/A/e{n}.mkv"
            os.makedirs(os.path.dirname(path), exist_ok=True)
            open(path, "w").close()
            eps[10].append({"id": 100 + n, "seasonNumber": 1, "episodeNumber": n, "monitored": True, "hasFile": True,
                            "airDateUtc": iso(now - 400 * 86400),
                            "episodeFile": {"id": 900 + n, "path": path, "size": 2e9}})
        os.makedirs(vol + "Series/B", exist_ok=True)
        for n in range(1, 7):
            eps[11].append({"id": 200 + n, "seasonNumber": 1, "episodeNumber": n, "monitored": True, "hasFile": False,
                            "airDateUtc": iso(now - 400 * 86400)})
        series = [{"id": sid, "tags": [1], "path": vol + "Series/" + t, "title": t, "runtime": 50,
                   "qualityProfileId": 9, "tvdbId": sid, "monitored": True, "seasons": []}
                  for sid, t in ((10, "A"), (11, "B"))]
        d = {"series": series, "tags": {"alice": 1}, "rtags": {}, "queue": [], "rqueue": [], "movies": [],
             "requests": [], "roots": [{"path": vol + "Series", "freeSpace": free}], "played": {"alice": []},
             "tv_requests": {}, "_eps": eps, "_torrents": [], "deleted": [], "deleted_until": iso(now)}
        st = {"searched": {}, "deferred": []}
        routes = {("PUT", "/episode/monitor"): None, ("POST", "/command"): None}
        routes.update({("DELETE", f"/episodefile/{900 + n}"): None for n in range(1, 9)})
        A = apis(aw, sonarr=routes)
        cfg = {"volume": vol, "jellyfin_user": "alice", "seerr_id": 3}
        _, err, out = run_quiet(windowed(aw), A, d, st, False, "alice", cfg, set(), [], None)
        deleted = sorted(int(c[1].rsplit("/", 1)[1]) - 900 for c in A["sonarr"].calls if c[0] == "DELETE")
        return err, deleted, st, out
    # room for B's first 3 but not more: nothing of A is deleted, B's E4-E6 wait
    err, deleted, st, out = setup("r1", 15e9)
    check(ver, "room: past the next 3, nothing on disk is deleted for a new show",
          err is None and not deleted and {204, 205, 206} <= set(st["deferred"]),
          f"err={err!r} deleted A E{deleted} deferred={st.get('deferred')}\n{out}")
    # A has its next 3 on disk and E4 downloading (8 GB, past the next 3); B has E1-E5 on disk. Too
    # little room for both: the download goes, none of B's files is deleted for it
    vol = os.path.join(WORK, ver, "rq") + "/"
    eps = {10: [], 11: []}
    for sid, t, n_files in ((10, "A", 3), (11, "B", 5)):
        for n in range(1, (5 if sid == 10 else 6)):
            e = {"id": sid * 10 + n, "seasonNumber": 1, "episodeNumber": n, "monitored": True, "hasFile": False,
                 "airDateUtc": iso(now - 400 * 86400)}
            if n <= n_files:
                path = vol + f"Series/{t}/e{n}.mkv"
                os.makedirs(os.path.dirname(path), exist_ok=True)
                open(path, "w").close()
                e.update(hasFile=True, episodeFile={"id": 900 + sid * 10 + n, "path": path, "size": 2e9})
            eps[sid].append(e)
    q = {"id": 1, "downloadId": "QQQ", "seriesId": 10, "episodeId": 104, "size": 8e9, "sizeleft": 8e9,
         "title": "A E4", "outputPath": "/elsewhere/QQQ", "trackedDownloadState": "downloading", "protocol": "usenet"}
    d = {"series": [{"id": sid, "tags": [1], "path": vol + "Series/" + t, "title": t, "runtime": 50,
                     "qualityProfileId": 9, "tvdbId": sid, "monitored": True, "seasons": []}
                    for sid, t in ((10, "A"), (11, "B"))],
         "tags": {"alice": 1}, "rtags": {}, "queue": [q], "rqueue": [], "movies": [], "requests": [],
         "roots": [{"path": vol + "Series", "freeSpace": 7e9}], "played": {"alice": []}, "tv_requests": {},
         "_eps": eps, "_torrents": [], "deleted": [], "deleted_until": iso(now)}
    routes = {("PUT", "/episode/monitor"): None, ("POST", "/command"): None, ("DELETE", "/queue/1"): None}
    routes.update({("DELETE", f"/episodefile/{900 + i}"): None for i in range(100, 130)})
    A = apis(aw, sonarr=routes)
    cfg = {"volume": vol, "jellyfin_user": "alice", "seerr_id": 3}
    _, err, out = run_quiet(windowed(aw), A, d, {"searched": {}, "deferred": []}, False, "alice", cfg, set(), [], None)
    dels = [c[1] for c in A["sonarr"].calls if c[0] == "DELETE"]
    check(ver, "room: a download past the next 3 never gets a file deleted for it (it goes instead)",
          err is None and dels == ["/queue/1"], f"err={err!r} deletes={dels}\n{out}")
    # a grab by hand from a later season stays while there's room
    def later_season(name, free):
        vol, d, st = window_setup(aw, ver, name, free, [], [], [(100 + n, n, True) for n in range(1, 6)])
        d["_eps"][10].append({"id": 201, "seasonNumber": 2, "episodeNumber": 1, "monitored": False, "hasFile": False,
                              "airDateUtc": iso(now - 300 * 86400)})
        d["queue"] = [{"id": 7, "downloadId": "MMM", "seriesId": 10, "episodeId": 201, "size": 2e9, "sizeleft": 2e9,
                       "title": "S S02E01", "outputPath": "/elsewhere/MMM", "trackedDownloadState": "downloading",
                       "protocol": "usenet"}]
        A = apis(aw, sonarr={("PUT", "/episode/monitor"): None, ("POST", "/command"): None,
                             ("DELETE", "/queue/7"): None})
        cfg = {"volume": vol, "jellyfin_user": "alice", "seerr_id": 3}
        _, err, out = run_quiet(windowed(aw), A, d, st, False, "alice", cfg, set(), [], None)
        return err, [c for c in A["sonarr"].calls if c[0] == "DELETE"], out
    err, dels, out = later_season("r3", 50e9)
    check(ver, "room: a grab by hand from a later season stays while there's room",
          err is None and not dels, f"err={err!r} deletes={dels}\n{out}")
    # no free space: B's first episodes still push out A's furthest-ahead files
    err, deleted, st, out = setup("r2", 1e9)
    check(ver, "room: a new show's first episodes still make room, furthest ahead first",
          err is None and deleted and min(deleted) > 4 and 8 in deleted,
          f"err={err!r} deleted A E{deleted} deferred={st.get('deferred')}\n{out}")


# ------------------------------------------------------------------ Sonarr or Radarr only (2026-11-29)
def t_one_app(aw, ver):
    now = time.time()
    vol = os.path.join(WORK, ver, "oneapp") + "/"
    os.makedirs(vol + "Movies/M", exist_ok=True)
    open(vol + "Movies/M/m.mkv", "w").close()
    movie = {"id": 7, "title": "M", "year": 2020, "path": vol + "Movies/M", "tags": [5], "monitored": True,
             "hasFile": True, "movieFile": {"path": vol + "Movies/M/m.mkv"}, "sizeOnDisk": 2e9}
    # Radarr only: gathering, then a window for a user with only a Radarr tag
    A = apis(aw, radarr={("GET", "/queue"): {"records": []}, ("GET", "/movie"): [movie],
                         ("GET", "/tag"): [{"label": "alice", "id": 5}],
                         ("GET", "/rootfolder"): [{"path": vol + "Movies", "freeSpace": 50e9}]},
             seerr={("GET", "/request"): {"results": [], "pageInfo": {"results": 0}}},
             qbit={("GET", "/torrents/info"): []})
    A["sonarr"] = None
    saved_users, saved_shared = aw.USERS, aw.SHARED_VOLUME
    aw.USERS, aw.SHARED_VOLUME = {"alice": {"volume": vol, "downloads": (vol + "Downloads/",),
                                            "jellyfin_user": "alice", "seerr_id": 3}}, None
    try:
        d, err, out = run_quiet(gather, aw, A, {})
    finally:
        aw.USERS, aw.SHARED_VOLUME = saved_users, saved_shared
    check(ver, "one app: Radarr only: gathering works (free space from Radarr's root folders)",
          err is None and d["series"] == [] and d["movies"] == [movie] and d["roots"][0]["freeSpace"] == 50e9,
          f"err={err!r}")
    if err is None:
        report = []
        cfg = {"volume": vol, "jellyfin_user": "alice", "seerr_id": 3}
        _, err, out = run_quiet(windowed(aw), A, dict(d, _torrents=[]), {}, False, "alice", cfg, set(), report, None)
        check(ver, "one app: Radarr only: a user with only a Radarr tag gets a window", err is None and report,
              f"err={err!r} report={report}\n{out}")
        for fn, args in (("handle_requests", (A, d, {}, False, False)), ("tidy_seerr_deleted", (A, dict(d, _seerr_media=[]), False, {})),
                         ("prune_empty", (A, d, {}, False, {})), ("fix_season_flags", (A, d, {}, False)),
                         ("monitor_later_seasons", (A, d, {}, False))):
            _, err, out = run_quiet(getattr(aw, fn), *args)
            check(ver, f"one app: Radarr only: {fn} doesn't need Sonarr", err is None, f"err={err!r}\n{out}")
    # Radarr only: the setup check looks at Radarr alone (no Sonarr settings, no Seerr Sonarr search)
    A = apis(aw, qbit={("GET", "/app/preferences"): {"use_category_paths_in_manual_mode": True,
                                                     "save_path": vol + "Downloads/complete"},
                       ("GET", "/torrents/categories"): {"radarr": {"savePath": vol + "Downloads/complete"}}},
             radarr={("GET", "/config/mediamanagement"): {"copyUsingHardlinks": True,
                                                          "autoUnmonitorPreviouslyDownloadedMovies": True},
                     ("GET", "/config/downloadclient"): {"enableCompletedDownloadHandling": True},
                     ("GET", "/downloadclient"): [{"implementation": "QBittorrent", "protocol": "torrent", "enable": True, "tags": [],
                                                   "fields": [{"name": "movieCategory", "value": "radarr"}]}],
                     ("GET", "/rootfolder"): [{"path": vol + "Movies"}], ("GET", "/tag"): [{"label": "alice", "id": 5}],
                     ("GET", "/queue"): {"records": []}},
             seerr={("GET", f"/user/{c['seerr_id']}"): {"jellyfinUsername": c["jellyfin_user"]} for c in aw.USERS.values()})
    A["sonarr"], A["cfg"] = None, {"radarr": A["cfg"]["radarr"]}
    saved_users, saved_ini = aw.USERS, aw.SAB_INI
    aw.USERS, aw.SAB_INI = {"alice": dict(aw.USERS["alice"], volume=vol, downloads=(vol + "Downloads/",))}, None
    try:
        st = {}
        probs, err, out = run_quiet(aw.check_setup, full(A), st, False)
        check(ver, "one app: Radarr only: the setup check needs no Sonarr", err is None and probs == {}
              and st.get("arr_categories") == ["radarr"], f"err={err!r} problems={probs}")
    finally:
        aw.USERS, aw.SAB_INI = saved_users, saved_ini
    # Sonarr only: gathering
    A = apis(aw, sonarr={("GET", "/series"): [], ("GET", "/tag"): [], ("GET", "/queue"): {"records": []},
                         ("GET", "/rootfolder"): [{"path": vol + "Series", "freeSpace": 50e9}]},
             seerr={("GET", "/request"): {"results": [], "pageInfo": {"results": 0}}},
             qbit={("GET", "/torrents/info"): []},
             jf={("GET", "/Users"): [{"Name": "alice", "Id": "u"}], ("GET", "/Users/u/Items"): {"Items": []}})
    A["radarr"] = None
    d, err, out = run_quiet(gather, aw, A, {})
    check(ver, "one app: Sonarr only: gathering works", err is None and d["movies"] == [] and d["rqueue"] == [],
          f"err={err!r}")


# ------------------------------------------------------------------ config file (2026-11-29)
def t_config(aw, ver):
    if not hasattr(aw, "real_load_config"):
        return check(ver, "config: settings come from a config file", False, "no load_config")
    load_config = aw.real_load_config
    names = ("USERS", "SEERR_URL", "SEERR_SETTINGS", "JELLYFIN_URL", "QBIT_URL", "SAB_INI", "NTFY_URL", "SHARED_VOLUME",
             "LOW_SPACE_ALERT", "LOW_SPACE_CLEAR", "MARGIN", "AHEAD", "AHEAD_HOURS", "NEXT_SEASON_AT", "FUTURE_DAYS", "PRUNE_AFTER",
             "EST_PER_MIN", "EST_PER_MIN_DEFAULT")
    saved = {k: getattr(aw, k) for k in names}
    try:
        example = os.path.join(REPO, "config.example.toml")
        _, err, _ = run_quiet(load_config, example)
        check(ver, "config: config.example.toml loads", err is None and sorted(aw.USERS) == ["alice", "bob"]
              and aw.USERS["alice"]["volume"] == "/Volumes/Alice/" and aw.AHEAD is None and aw.AHEAD_HOURS == 3
              and aw.USERS["alice"].get("sonarr") == "Sonarr Alice" and aw.USERS["bob"].get("radarr") == "Radarr Bob"
              and aw.MARGIN == 5e9
              and aw.PRUNE_AFTER == 7 * 86400 and aw.EST_PER_MIN_DEFAULT == 60e6 and aw.FUTURE_DAYS == 7
              and aw.FOLLOW_SEASONS is False,
              f"err={err!r} users={aw.USERS}")
        path = os.path.join(WORK, ver + "-config.toml")
        with open(path, "w") as f:
            f.write('[users.x]\nvolume = "/Volumes/X"\ndownloads = "/Volumes/X/Downloads"\njellyfin_user = "x"\nseerr_id = 4\nmargin_gb = 60\n'
                    '[seerr]\nsettings = "~/s.json"\n' + ntfy_section(aw) + 'url = "https://ntfy.sh/t"\n'
                    '[window]\nahead = 5\n[prune]\nafter_days = 0\n[size_estimates]\nprofiles = { 7 = 250 }\n')
        _, err, _ = run_quiet(load_config, path)
        check(ver, "config: values and units (GB, days, MB/min, a trailing / on volumes, ~ expanded)",
              err is None and aw.USERS == {"x": {"volume": "/Volumes/X/", "downloads": ("/Volumes/X/Downloads/",),
                                                 "jellyfin_user": "x", "seerr_id": 4, "margin": 60e9,
                                                 "sonarr": None, "radarr": None}}
              and aw.AHEAD == 5 and aw.PRUNE_AFTER == 0 and aw.EST_PER_MIN == {7: 250e6}
              and aw.SEERR_SETTINGS == os.path.expanduser("~/s.json") and aw.NTFY_URL == "https://ntfy.sh/t",
              f"err={err!r} users={aw.USERS} ahead={aw.AHEAD}")
        with open(path, "w") as f:
            f.write('[users.x]\nvolume = "/Volumes/X"\ndownloads = "/Volumes/X/Downloads"\njellyfin_user = "x"\nseerr_id = 4\nmargn_gb = 60\n'
                    '[seerr]\nsettings = "s"\n')
        _, err, _ = run_quiet(load_config, path)
        check(ver, "config: a typo is refused, not ignored", isinstance(err, aw.ConfigError) and "margn_gb" in str(err),
              f"err={err!r}")
        # several users: each names their own Sonarr/Radarr (by name or id); a 0.6 config (none of them
        # does) is refused with a pointer to the migration notes; one user may leave them out
        user = '[users.{0}]\nvolume = "/Volumes/{0}"\ndownloads = "/Volumes/{0}/dl"\njellyfin_user = "{0}"\nseerr_id = {1}\n'
        errs = []
        for text in (user.format("a", 1) + user.format("b", 2),
                     user.format("a", 1) + 'sonarr = "Sonarr A"\n' + user.format("b", 2),
                     user.format("a", 1) + 'sonarr = "Sonarr A"\nradarr = 3\n' + user.format("b", 2) + 'radarr = "Radarr B"\n',
                     user.format("a", 1) + 'sonarr = true\n' + user.format("b", 2) + 'sonarr = "S"\n'):
            with open(path, "w") as f:
                f.write(text + '[seerr]\nsettings = "s"\n')
            errs.append(run_quiet(load_config, path)[1])
        check(ver, "config: several users need their own servers; a shared-instance config points at the migration notes",
              isinstance(errs[0], aw.ConfigError) and "Migrating from 0.6" in str(errs[0])
              and isinstance(errs[1], aw.ConfigError) and "[users.b]" in str(errs[1]) and errs[2] is None
              and aw.USERS["a"]["sonarr"] == "Sonarr A" and aw.USERS["a"]["radarr"] == 3 and aw.USERS["b"]["sonarr"] is None
              and isinstance(errs[3], aw.ConfigError) and getattr(aw, "CONFIG_FORMAT", 0) == 3, f"errs={errs!r}")
    finally:
        for k, v in saved.items():
            setattr(aw, k, v)


# ------------------------------------------------------------------ review of the config change (2026-11-29)
def t_review5(aw, ver):
    if not hasattr(aw, "real_load_config"):
        return check(ver, "review 5: config file", False, "no load_config")
    load_config = aw.real_load_config
    names = ("USERS", "SEERR_URL", "SEERR_SETTINGS", "JELLYFIN_URL", "QBIT_URL", "SAB_INI", "NTFY_URL", "SHARED_VOLUME",
             "LOW_SPACE_ALERT", "LOW_SPACE_CLEAR", "MARGIN", "AHEAD", "AHEAD_HOURS", "NEXT_SEASON_AT", "FUTURE_DAYS", "PRUNE_AFTER",
             "EST_PER_MIN", "EST_PER_MIN_DEFAULT", "STATE_PATH", "load_state", "save_state", "run", "load_config")
    saved = {k: getattr(aw, k) for k in names}
    path = os.path.join(WORK, ver + "-review5.toml")
    user = '[users.{0}]\nvolume = "{1}"\ndownloads = "{1}/Downloads"\njellyfin_user = "{0}"\nseerr_id = {2}\nsonarr = "S{0}"\n'
    seerr = '[seerr]\nsettings = "s.json"\n'

    def try_config(text):
        with open(path, "w") as f:
            f.write(text)
        return run_quiet(load_config, path)[1]
    try:
        err = try_config(user.format("a", "/Volumes/X", 1) + user.format("b", "/Volumes/X/", 2) + seerr)
        check(ver, "review 5: two users on the same volume are refused",
              isinstance(err, aw.ConfigError) and "contain one another" in str(err), f"err={err!r}")
        err = try_config(user.format("a", "/Volumes/X", 1) + user.format("b", "/Volumes/Y", 1) + seerr)
        check(ver, "review 5: two users with the same seerr_id are refused",
              isinstance(err, aw.ConfigError) and "seerr_id" in str(err), f"err={err!r}")
        err = try_config(user.format("a", "/Volumes/X", 1) + seerr + '[shared_volume]\npath = "/Volumes/X"\nalert_below_gb = 80\n')
        check(ver, "review 5: a low-space push that would flap (clear below alert) is refused",
              isinstance(err, aw.ConfigError) and "clear_above_gb" in str(err), f"err={err!r}")
        nof = os.path.join(WORK, ver + "-nof-config")
        with open(nof, "w") as f:
            f.write("# notify-on-fail\nNTFY_URL=https://ntfy.sh/first\nNTFY_URL=https://ntfy.sh/topic\n")
        os.environ["NOTIFY_ON_FAIL_CONFIG"] = nof
        try:
            err = try_config(user.format("a", "/Volumes/X", 1) + seerr)
            check(ver, "review 5: without ntfy's url in the config, the topic comes from notify-on-fail's config",
                  err is None and aw.NTFY_URL == "https://ntfy.sh/topic", f"err={err!r} url={aw.NTFY_URL}")
        finally:
            os.environ["NOTIFY_ON_FAIL_CONFIG"] = os.path.join(WORK, "no-notify-on-fail-config")

        # a config problem alerts once (not every run), and "recovered" once it's fixed
        store, lines, rcs = {}, [], []
        aw.STATE_PATH = os.path.join(WORK, ver + "-r5state", "state.json")
        aw.load_state, aw.save_state = (lambda *a: json.loads(json.dumps(store))), (lambda st: store.update(st) or None)
        real_argv = sys.argv
        sys.argv = ["windarr"]
        try:
            for broken in (True, True, False):
                def cfg(p, broken=broken):
                    if broken:
                        raise aw.ConfigError("config.toml: [users.a]: unknown key(s) magin_gb")
                aw.load_config, aw.run = cfg, (lambda args, st: None)
                rc, err, out = run_quiet(aw.main)
                rcs.append(rc)
                lines.append(out)
        finally:
            sys.argv = real_argv
        check(ver, "review 5: a config problem alerts once, then 'recovered'",
              rcs == [1, 0, 0] and "magin_gb" in lines[0] and not lines[1] and "recovered" in lines[2],
              f"rcs={rcs} out={lines}")
    finally:
        for k, v in saved.items():
            setattr(aw, k, v)

    # Seerr with servers for an app but none the default: an error, not that app dropped quietly
    ok = aw.default_server([]) is None and aw.default_server([{"isDefault": True, "id": 1}])["id"] == 1
    try:
        aw.default_server([{"isDefault": False}, {"isDefault": True, "is4k": True}], "Sonarr")
        refused = False
    except (RuntimeError, getattr(aw, "SetupProblem", RuntimeError)) as e:
        refused = "Sonarr" in str(e)
    check(ver, "review 5: Seerr servers but no default one is an error; no servers at all is fine", ok and refused, "")
    settings = os.path.join(WORK, ver + "-seerr.json")
    with open(settings, "w") as f:
        json.dump({"sonarr": [{"isDefault": False, "hostname": "h", "port": 1, "apiKey": "k"}], "radarr": [],
                   "main": {"apiKey": "k"}, "jellyfin": {"apiKey": "k"}}, f)
    real_settings, aw.SEERR_SETTINGS = aw.SEERR_SETTINGS, settings
    try:
        with only_users(aw, "alice"):   # (one user: Seerr's default servers)
            _, err, _ = run_quiet(aw.real_make_apis)
    finally:
        aw.SEERR_SETTINGS = real_settings
    check(ver, "review 5: make_apis refuses a Sonarr list without a default server (a setup problem)",
          isinstance(err, getattr(aw, "SetupProblem", ())) and "default" in str(err), f"err={err!r}")

    # free space from Radarr's root folders too (a user with only a Radarr root on their volume)
    A = apis(aw, sonarr={("GET", "/series"): [], ("GET", "/tag"): [], ("GET", "/queue"): {"records": []},
                         ("GET", "/rootfolder"): [{"path": "/Volumes/Alice/Series", "freeSpace": 1}]},
             radarr={("GET", "/queue"): {"records": []}, ("GET", "/movie"): [], ("GET", "/tag"): [],
                     ("GET", "/rootfolder"): [{"path": "/Volumes/Bob/Movies", "freeSpace": 2}]},
             seerr={("GET", "/request"): {"results": [], "pageInfo": {"results": 0}}},
             qbit={("GET", "/torrents/info"): []})
    with only_users(aw, "alice", "bob"):
        d, err, _ = run_quiet(aw.root_folders, A["sonarr"], A["radarr"])
    check(ver, "review 5: free space comes from Sonarr's and Radarr's root folders",
          err is None and [r["path"] for r in d] == ["/Volumes/Alice/Series", "/Volumes/Bob/Movies"], f"err={err!r}")

    # the manual commands without Sonarr say so instead of crashing
    A = apis(aw)
    A["sonarr"] = None
    _, e1, o1 = run_quiet(aw.release, A, {"deferred": [1, 2]}, False)
    _, e2, o2 = run_quiet(aw.undrop_cli, A, {"dropped": {"5": {"title": "X", "user": "alice", "eps": [1]}}}, "X", False)
    check(ver, "review 5: --release and --undrop without Sonarr explain instead of crashing",
          e1 is None and e2 is None and "no Sonarr" in o1 and "no Sonarr" in o2, f"e1={e1!r} e2={e2!r}")


# ------------------------------------------------------------------ review of review 5's fixes (2026-11-29)
def t_review6(aw, ver):
    if not hasattr(aw, "real_load_config") or not hasattr(aw, "root_folders"):
        return check(ver, "review 6: config and root folders", False, "not in this version")
    load_config = aw.real_load_config
    names = ("USERS", "SEERR_URL", "SEERR_SETTINGS", "JELLYFIN_URL", "QBIT_URL", "SAB_INI", "NTFY_URL", "SHARED_VOLUME",
             "LOW_SPACE_ALERT", "LOW_SPACE_CLEAR", "MARGIN", "AHEAD", "AHEAD_HOURS", "NEXT_SEASON_AT", "FUTURE_DAYS", "PRUNE_AFTER",
             "EST_PER_MIN", "EST_PER_MIN_DEFAULT", "STATE_PATH", "load_state", "save_state", "run", "load_config")
    saved = {k: getattr(aw, k) for k in names}
    path = os.path.join(WORK, ver + "-review6.toml")
    user = '[users.{0}]\nvolume = "{1}"\ndownloads = "{1}/Downloads"\njellyfin_user = "{2}"\nseerr_id = {3}\nsonarr = "S{0}"\n'
    seerr = '[seerr]\nsettings = "s.json"\n'

    def try_config(text):
        with open(path, "w") as f:
            f.write(text)
        return run_quiet(load_config, path)[1]
    try:
        err = try_config(user.format("a", "/Volumes/Media", "a", 1) + user.format("b", "/Volumes/media", "b", 2) + seerr)
        if sys.platform == "darwin":
            check(ver, "review 6: volumes differing only in case are the same volume (macOS)",
                  isinstance(err, aw.ConfigError) and "contain one another" in str(err), f"err={err!r}")
        else:
            check(ver, "review 6: volumes differing only in case are two volumes (Linux)", err is None, f"err={err!r}")
        err = try_config(user.format("a", "/Volumes/A", "x", 1) + user.format("b", "/Volumes/B", "x", 2) + seerr)
        check(ver, "review 6: two users with the same Jellyfin account are refused",
              isinstance(err, aw.ConfigError) and "jellyfin_user" in str(err), f"err={err!r}")
        before = dict(aw.USERS)
        err = try_config(user.format("z", "/Volumes/Z", "z", 9) + seerr + '[shared_volume]\npath = "/Volumes/Z"\nalert_below_gb = 80\n')
        check(ver, "review 6: a refused config changes no setting",
              isinstance(err, aw.ConfigError) and "clear_above_gb" in str(err) and aw.USERS == before,
              f"err={err!r} users={aw.USERS}")
        nof = os.path.join(WORK, ver + "-nof6")
        with open(nof, "w") as f:
            f.write("NTFY_URL=https://ntfy.sh/topic\n")
        os.environ["NOTIFY_ON_FAIL_CONFIG"] = nof
        try:
            err = try_config(user.format("a", "/Volumes/A", "a", 1) + seerr + ntfy_section(aw) + 'url = ""\n')
            check(ver, "review 6: ntfy's url = \"\" turns pushes off (no fallback)", err is None and aw.NTFY_URL is None,
                  f"err={err!r} url={aw.NTFY_URL}")
        finally:
            os.environ["NOTIFY_ON_FAIL_CONFIG"] = os.path.join(WORK, "no-notify-on-fail-config")

        # by hand, a config problem is always said and doesn't use up the scheduled job's alert, and
        # it leaves an ongoing outage's state alone
        store = {"outage_since": time.time() - 3600, "outage_alerted": True}
        aw.STATE_PATH = os.path.join(WORK, ver + "-r6state", "state.json")
        aw.load_state, aw.save_state = (lambda *a: json.loads(json.dumps(store))), (lambda st: store.update(st) or None)

        def broken(p):
            raise aw.ConfigError("config.toml: [users.a]: unknown key(s) magin_gb")
        aw.load_config, aw.run = broken, (lambda args, st: None)
        real_argv, rcs, outs = sys.argv, [], []
        try:
            for argv in (["windarr", "--release"], ["windarr"], ["windarr"]):
                sys.argv = argv
                rc, err, out = run_quiet(aw.main)
                rcs.append(rc)
                outs.append(out)
        finally:
            sys.argv = real_argv
        check(ver, "review 6: by hand a config problem is said (rc 1); the job still alerts it once",
              rcs == [1, 1, 0] and "magin_gb" in outs[0] and "magin_gb" in outs[1] and not outs[2], f"rcs={rcs} out={outs}")
        check(ver, "review 6: a config problem leaves an ongoing outage's state alone",
              store.get("outage_alerted") is True, f"store={store}")
    finally:
        for k, v in saved.items():
            setattr(aw, k, v)

    # Radarr's root folders only for volumes Sonarr's don't cover
    S = apis(aw, sonarr={("GET", "/rootfolder"): [{"path": "/Volumes/Alice/Series", "freeSpace": 1},
                                                  {"path": "/Volumes/Bob/Series", "freeSpace": 1},
                                                  {"path": "/Volumes/Media/Series", "freeSpace": 1}]})["sonarr"]
    R = apis(aw)["radarr"]      # no routes: any call is an error
    roots, err, _ = run_quiet(aw.root_folders, S, R)
    check(ver, "review 6: Radarr isn't asked when Sonarr's root folders cover every volume",
          err is None and len(roots) == 3 and not R.calls, f"err={err!r} calls={R.calls}")
    sonarr_roots = [{"path": "/Volumes/Alice/Series", "freeSpace": 1}, {"path": "/Volumes/Bob/Series"}]
    S = apis(aw, sonarr={("GET", "/rootfolder"): sonarr_roots})["sonarr"]
    R = apis(aw, radarr={("GET", "/rootfolder"): [{"path": "/Volumes/Alice/Movies", "freeSpace": 2},
                                                  {"path": "/Volumes/Bob/Movies", "freeSpace": 2}]})["radarr"]
    roots, err, _ = run_quiet(aw.root_folders, S, R)
    check(ver, "review 6: a volume Sonarr has no free-space info for gets Radarr's root folder (and only that one)",
          err is None and [r["path"] for r in roots] == ["/Volumes/Alice/Series", "/Volumes/Bob/Series", "/Volumes/Bob/Movies"]
          and len(sonarr_roots) == 2, f"err={err!r} roots={roots}")

    # review 7: Seerr service problems are setup problems, keyed per app; a dry run prints them plainly
    probs = []
    for servers in ({"sonarr": [{"isDefault": False}], "radarr": []}, {"sonarr": [], "radarr": [{"isDefault": False}]},
                    {"sonarr": [], "radarr": []}):
        settings = os.path.join(WORK, ver + "-seerr7.json")
        with open(settings, "w") as f:
            json.dump(dict(servers, main={"apiKey": "k"}, jellyfin={"apiKey": "k"}), f)
        real_settings, aw.SEERR_SETTINGS = aw.SEERR_SETTINGS, settings
        try:
            with only_users(aw, "alice"):   # (one user: Seerr's default servers)
                _, err, _ = run_quiet(aw.real_make_apis)
        finally:
            aw.SEERR_SETTINGS = real_settings
        probs.append(getattr(err, "sig", None) if isinstance(err, aw.SetupProblem) else repr(err))
    check(ver, "review 7: Seerr without a default (per app) or without any server is a setup problem",
          len(set(probs)) == 3 and all(str(x).startswith("setup: seerr:") for x in probs), f"{probs}")
    saved = {k: getattr(aw, k) for k in ("STATE_PATH", "load_state", "save_state", "run", "load_config")}
    aw.STATE_PATH = os.path.join(WORK, ver + "-r7state", "state.json")
    aw.load_state, aw.save_state = (lambda *a: {}), (lambda st: None)
    aw.load_config = lambda p: None

    def setup_problem(args, st):
        raise aw.SetupProblem({"seerr:no-server": "Seerr has no Sonarr or Radarr server"})
    aw.run, real_argv = setup_problem, sys.argv
    sys.argv = ["windarr", "--dry-run"]
    try:
        rc, err, out = run_quiet(aw.main)
    finally:
        sys.argv = real_argv
        for k, v in saved.items():
            setattr(aw, k, v)
    check(ver, "review 7: a dry run prints a setup problem from make_apis without a traceback",
          err is None and rc == 1 and "Seerr has no Sonarr" in out and "Traceback" not in out, f"rc={rc} err={err!r} out={out}")

    # review 7: Jellyfin user names ignore case; defaults don't leak from an earlier load
    load_config = aw.real_load_config
    names = ("USERS", "SEERR_URL", "SEERR_SETTINGS", "JELLYFIN_URL", "QBIT_URL", "SAB_INI", "NTFY_URL", "SHARED_VOLUME",
             "LOW_SPACE_ALERT", "LOW_SPACE_CLEAR", "MARGIN", "AHEAD", "AHEAD_HOURS", "NEXT_SEASON_AT", "FUTURE_DAYS", "PRUNE_AFTER",
             "EST_PER_MIN", "EST_PER_MIN_DEFAULT")
    saved = {k: getattr(aw, k) for k in names}
    path = os.path.join(WORK, ver + "-review7.toml")
    try:
        with open(path, "w") as f:
            f.write('[users.a]\nvolume = "/Volumes/A"\ndownloads = "/Volumes/A/Downloads"\njellyfin_user = "Alice"\nseerr_id = 1\n'
                    'sonarr = "Sa"\n[users.b]\nvolume = "/Volumes/B"\ndownloads = "/Volumes/B/Downloads"\njellyfin_user = "alice"\n'
                    'seerr_id = 2\nsonarr = "Sb"\n[seerr]\nsettings = "s"\n')
        _, err, _ = run_quiet(load_config, path)
        check(ver, "review 7: the same Jellyfin user in another case is refused",
              isinstance(err, aw.ConfigError) and "jellyfin_user" in str(err), f"err={err!r}")
        with open(path, "w") as f:
            f.write('[users.a]\nvolume = "/Volumes/A"\ndownloads = "/Volumes/A/Downloads"\njellyfin_user = "a"\nseerr_id = 1\n[seerr]\nsettings = "s"\n'
                    '[shared_volume]\npath = "/Volumes/A"\nalert_below_gb = 80\nclear_above_gb = 90\n[window]\nahead = 5\n')
        _, e1, _ = run_quiet(load_config, path)
        with open(path, "w") as f:
            f.write('[users.a]\nvolume = "/Volumes/A"\ndownloads = "/Volumes/A/Downloads"\njellyfin_user = "a"\nseerr_id = 1\n[seerr]\nsettings = "s"\n'
                    '[shared_volume]\npath = "/Volumes/A"\n')
        _, e2, _ = run_quiet(load_config, path)
        check(ver, "review 7: a later load uses the built-in defaults, not the earlier config's",
              e1 is None and e2 is None and aw.LOW_SPACE_ALERT == 50e9 and aw.LOW_SPACE_CLEAR == 60e9
              and aw.AHEAD is None and aw.AHEAD_HOURS == 3,
              f"e1={e1!r} e2={e2!r} alert={aw.LOW_SPACE_ALERT} ahead={aw.AHEAD}")
    finally:
        for k, v in saved.items():
            setattr(aw, k, v)


# ------------------------------------------------------------------ any download client (2026-11-29)
def t_clients(aw, ver):
    if not hasattr(aw, "in_folders"):
        return check(ver, "clients: download folders in the config", False, "not in this version")
    # config: one or more download folders, on the user's volume
    load_config = aw.real_load_config
    names = ("USERS", "SEERR_URL", "SEERR_SETTINGS", "JELLYFIN_URL", "QBIT_URL", "SAB_INI", "NTFY_URL", "SHARED_VOLUME",
             "LOW_SPACE_ALERT", "LOW_SPACE_CLEAR", "MARGIN", "AHEAD", "AHEAD_HOURS", "NEXT_SEASON_AT", "FUTURE_DAYS", "PRUNE_AFTER",
             "EST_PER_MIN", "EST_PER_MIN_DEFAULT")
    saved = {k: getattr(aw, k) for k in names}
    path = os.path.join(WORK, ver + "-clients.toml")
    try:
        results = []
        for dl in ('', 'downloads = "/Volumes/Other/Downloads"\n', 'downloads = []\n',
                   'downloads = ["/Volumes/A/Downloads/complete", "/Volumes/A/Downloads/incomplete/"]\n'):
            with open(path, "w") as f:
                f.write('[users.a]\nvolume = "/Volumes/A"\n' + dl + 'jellyfin_user = "a"\nseerr_id = 1\n[seerr]\nsettings = "s"\n')
            _, err, _ = run_quiet(load_config, path)
            results.append(err)
        with open(path, "w") as f:
            f.write('[users.a]\nvolume = "/Volumes/A"\ndownloads = "/volumes/a/Downloads"\njellyfin_user = "a"\n'
                    'seerr_id = 1\n[seerr]\nsettings = "s"\n')
        _, err_case, _ = run_quiet(load_config, path)
        results.append(err_case)
        check(ver, "clients: download folders are required, on the user's volume (exactly), one or several",
              all(isinstance(e, aw.ConfigError) for e in results[:3]) and results[3] is None
              and isinstance(results[4], aw.ConfigError)
              and aw.USERS["a"]["downloads"] == ("/Volumes/A/Downloads/complete/", "/Volumes/A/Downloads/incomplete/"),
              f"{results} {aw.USERS}")
    finally:
        for k, v in saved.items():
            setattr(aw, k, v)

    # setup: any client will do (no qBittorrent needed: it isn't even asked); none at all is a problem;
    # a queued download outside the user's folders is one too, whatever the client
    def setup(clients, queue):
        A = apis(aw, sonarr={("GET", "/config/mediamanagement"): {"copyUsingHardlinks": True,
                                                                 "autoUnmonitorPreviouslyDownloadedEpisodes": True},
                             ("GET", "/config/downloadclient"): {"enableCompletedDownloadHandling": True},
                             ("GET", "/downloadclient"): clients, ("GET", "/rootfolder"): [{"path": "/Volumes/Alice/Series"}],
                             ("GET", "/tag"): [{"label": "alice", "id": 1}], ("GET", "/queue"): {"records": queue}},
                 seerr={("GET", f"/user/{c['seerr_id']}"): {"jellyfinUsername": c["jellyfin_user"]} for c in aw.USERS.values()})
        A["radarr"], A["cfg"] = None, {"sonarr": [{"isDefault": True, "preventSearch": True}]}
        saved_ini, aw.SAB_INI = aw.SAB_INI, None
        st = {}
        try:
            with only_users(aw, "alice"):
                probs, err, out = run_quiet(aw.check_setup, full(A), st, False)
        finally:
            aw.SAB_INI = saved_ini
        return probs, err, out, st, A
    deluge = [{"name": "Deluge", "implementation": "Deluge", "protocol": "torrent", "enable": True, "tags": [],
                     "fields": [{"name": "tvCategory", "value": "tv"}]}]
    probs, err, out, st, A = setup(deluge, [])
    check(ver, "clients: a Deluge user passes; qBittorrent isn't asked; its folder can't be checked (said once)",
          err is None and probs == {} and not A["qbit"].calls and st.get("clients_in_use") == ["Deluge"]
          and st.get("torrents_in_use") is True and st.get("torrent_clients_without_adapter") == ["sonarr:Deluge"]
          and "Deluge" in out,
          f"err={err!r} problems={probs} out={out}")
    if hasattr(aw, "build"):        # (the plugin version)
        class Plugin:
            kind, name = "torrent", "Deluge"

            def begin_check(self):
                pass

            def covers(self, c):
                return True

            def check(self, label, cfg, cat, problems):
                pass
        qb = {"name": "qBittorrent", "implementation": "QBittorrent", "protocol": "torrent", "enable": True,
              "tags": [], "fields": [{"name": "host", "value": "localhost"}, {"name": "port", "value": 8080},
                                     {"name": "tvCategory", "value": "tv-qb"}]}
        real = apis

        def with_plugin(aw_, **routes):
            A = real(aw_, **routes)
            A["clients"]["Deluge"] = Plugin()
            A["qbit"].routes.update({("GET", "/app/preferences"): {"use_category_paths_in_manual_mode": True,
                                                                    "save_path": "/Volumes/Alice/Downloads/"},
                                     ("GET", "/torrents/categories"): {"tv-qb": {"savePath": "/Volumes/Alice/Downloads/tv"}}})
            return A
        globals()["apis"] = with_plugin
        try:
            probs, err, out, st, A = setup([qb] + deluge, [])
        finally:
            globals()["apis"] = real
        check(ver, "clients: one torrent adapter is used; another adapter's torrent client counts as one without "
                   "an adapter (its re-grabs are pushed)",
              err is None and st.get("torrent_clients_without_adapter") == ["sonarr:Deluge"]
              and st.get("arr_categories") == ["tv-qb"]
              and st.get("adapters_in_use") == {"torrent": "QBittorrent", "usenet": None}, f"err={err!r} st={st}")
        remote = dict(qb, fields=[{"name": "host", "value": "nas.local"}, {"name": "port", "value": 8080},
                                  {"name": "tvCategory", "value": "tv-qb"}])

        def with_plugin_only(aw_, **routes):   # (no local qBittorrent: the adapter mustn't ask it)
            A = real(aw_, **routes)
            A["clients"]["Deluge"] = Plugin()
            return A
        globals()["apis"] = with_plugin_only
        try:
            probs, err, out, st, A = setup([remote] + deluge, [])
        finally:
            globals()["apis"] = real
        A2 = {"clients": A["clients"]}
        aw.client_adapters(A2, st)
        check(ver, "clients: the adapter used is one that covers a client in use (a remote qBittorrent isn't: "
                   "the Deluge adapter is used)",
              err is None and st.get("adapters_in_use") == {"torrent": "Deluge", "usenet": None}
              and st.get("torrent_clients_without_adapter") == ["sonarr:qBittorrent"] and st.get("arr_categories") == ["tv"]
              and isinstance(A2["torrent"], Plugin) and A2["usenet"] is None and not A["qbit"].calls
              and st.get("setup_unchecked") == ["qBittorrent"], f"err={err!r} st={st} qbit calls={A['qbit'].calls}")
    probs, err, out, st, A = setup([], [])
    check(ver, "clients: a user without any download client is a setup problem",
          err is None and "sonarr:alice:client" in (probs or {}), f"err={err!r} problems={probs}")
    # a download outside its user's folders is pushed once (any client; not a setup problem)
    sent = []
    aw.notify = lambda title, body, urgent=False: sent.append(body)
    try:
        q = {"downloadId": "Q1", "seriesId": 10, "title": "S.E01", "outputPath": "/Volumes/Media/Downloads/complete/S.E01.mkv"}
        d = {"series": [{"id": 10, "path": "/Volumes/Alice/Series/S"}], "queue": [q,
             dict(q, downloadId="Q2", outputPath="/Volumes/Alice/Downloads/complete/S.E02.mkv")], "rqueue": [],
             "user": "alice"}
        st = {}
        _, e1, _ = run_quiet(aw.misplaced_downloads, d, st, False)
        _, e2, _ = run_quiet(aw.misplaced_downloads, d, st, False)
        first = list(sent)
        # a failed download (SABnzbd leaves it in its unfinished folder) isn't misplaced
        failed = [dict(q, downloadId="F1", status="failed", outputPath="/Users/x/.incomplete/S.E03"),
                  dict(q, downloadId="F2", trackedDownloadState="failedPending", outputPath="/Users/x/.incomplete/S.E04"),
                  dict(q, downloadId="F3", protocol="usenet", status="warning", outputPath="/Users/x/.incomplete/S.E05"),
                  dict(q, downloadId="F4", protocol="usenet", status="downloading", outputPath="/Users/x/.incomplete/S.E06")]
        n_before = len(sent)
        _, e3, _ = run_quiet(aw.misplaced_downloads, dict(d, queue=failed), {}, False)
        failed_ok = e3 is None and len(sent) == n_before
        # a completed usenet download outside the user's folders still is misplaced
        _, e4, _ = run_quiet(aw.misplaced_downloads, dict(d, queue=[dict(q, downloadId="U1", protocol="usenet",
                             status="completed", outputPath="/Volumes/Media/Downloads/complete/S.E07")]), {}, False)
        usenet_ok = e4 is None and len(sent) == n_before + 1 and "S.E01" in sent[-1]
    finally:
        aw.notify = lambda title, body, urgent=False: None
    check(ver, "clients: a download outside its user's download folders is pushed once (any client)",
          e1 is None and e2 is None and len(first) == 1 and "S.E01" in first[0] and "S.E02" not in first[0], f"sent={first}")
    check(ver, "clients: a failed download, or a usenet one not complete yet, isn't pushed as misplaced", failed_ok,
          f"sent={sent}")
    check(ver, "clients: a completed usenet download outside its user's folders is pushed", usenet_ok, f"sent={sent}")
    # with an adapter, a torrent it doesn't list (another client, another instance) counts by the queue
    vol2 = os.path.join(WORK, ver, "mixed") + "/"
    d = {"series": [{"id": 10, "path": vol2 + "Series/S"}], "rqueue": [], "_torrents": [],
         "queue": [{"downloadId": "T2", "seriesId": 10, "protocol": "torrent", "size": 8e9, "sizeleft": 2e9}]}
    total, err, _ = run_quiet(aw.inflight_bytes, apis(aw), d, vol2)
    check(ver, "clients: a torrent the adapter doesn't list is counted from the queue", err is None and total == 6e9,
          f"err={err!r} total={total}")
    # failed leftovers: each once even with nested download folders; hidden folders aren't read
    top = os.path.join(WORK, ver, "dl2") + "/"
    os.makedirs(top + "complete/_FAILED_two", exist_ok=True)
    os.makedirs(top + ".Spotlight-V100/_FAILED_hidden", exist_ok=True)
    old = time.time() - aw.FAILED_AGE - 60
    os.utime(top + "complete/_FAILED_two", (old, old))
    found, err, _ = run_quiet(aw.SABnzbd().leftovers, [top, top + "complete/"])
    check(ver, "clients: failed leftovers are found once with nested folders, hidden folders skipped",
          err is None and len(found) == 1 and found[0].endswith("_FAILED_two"), f"err={err!r} found={found}")

    # without qBittorrent: no torrent calls, and in-flight bytes come from the queue
    vol = os.path.join(WORK, ver, "noqbit") + "/"
    d = {"series": [{"id": 10, "path": vol + "Series/S"}], "queue": [
            {"downloadId": "T1", "seriesId": 10, "protocol": "torrent", "size": 10e9, "sizeleft": 4e9}], "rqueue": []}
    A = apis(aw)
    A["qbit"] = A["torrent"] = None
    total, err, _ = run_quiet(aw.inflight_bytes, A, d, vol)
    check(ver, "clients: without qBittorrent, in-flight bytes come from Sonarr's queue",
          err is None and total == 6e9 and aw.torrents(A, d) is None, f"err={err!r} total={total}")

    # failed SABnzbd leftovers are found in the user's download folders (and one level down)
    top = os.path.join(WORK, ver, "dl") + "/"
    os.makedirs(top + "complete/_FAILED_job", exist_ok=True)
    old = time.time() - aw.FAILED_AGE - 60
    os.utime(top + "complete/_FAILED_job", (old, old))
    _, err, out = run_quiet(aw.cleanup_downloads, apis(aw), {"queue": [], "rqueue": [], "_torrents": []}, {},
                            os.path.join(WORK, ver) + "/", False, "alice", set(), frozenset(), (top,))
    check(ver, "clients: failed SABnzbd leftovers in a download folder's subfolder are removed",
          err is None and not os.path.exists(top + "complete/_FAILED_job"), f"err={err!r}\n{out}")
    # empty _UNPACK_ folders (nested empty folders too) go once old; one with a file, or young, stays
    top = os.path.join(WORK, ver, "unpack") + "/"
    for n in ("_UNPACK_empty/sub", "_UNPACK_busy", "_UNPACK_young"):
        os.makedirs(top + "complete/" + n, exist_ok=True)
    open(top + "complete/_UNPACK_busy/part.mkv", "w").close()
    old = time.time() - aw.FAILED_AGE - 60
    for n in ("_UNPACK_empty/sub", "_UNPACK_empty", "_UNPACK_busy/part.mkv", "_UNPACK_busy"):
        os.utime(top + "complete/" + n, (old, old))
    saved_idle = aw.sab_idle
    try:
        aw.sab_idle = lambda: False    # SABnzbd busy (or can't be asked): no _UNPACK_ folder goes
        _, err0, _ = run_quiet(aw.cleanup_downloads, apis(aw), {"queue": [], "rqueue": [], "_torrents": []}, {},
                               os.path.join(WORK, ver) + "/", False, "alice", set(), frozenset(), (top,))
        busy_left = sorted(os.listdir(top + "complete"))
        aw.sab_idle = lambda: True
        _, err, out = run_quiet(aw.cleanup_downloads, apis(aw), {"queue": [], "rqueue": [], "_torrents": []}, {},
                                os.path.join(WORK, ver) + "/", False, "alice", set(), frozenset(), (top,))
    finally:
        aw.sab_idle = saved_idle
    check(ver, "clients: while SABnzbd is busy (or can't be asked), no _UNPACK_ folder is removed",
          err0 is None and busy_left == ["_UNPACK_busy", "_UNPACK_empty", "_UNPACK_young"], f"{err0!r} {busy_left}")
    left = sorted(os.listdir(top + "complete"))
    check(ver, "clients: empty old _UNPACK_ folders are removed; one with files, or young, stays",
          err is None and left == ["_UNPACK_busy", "_UNPACK_young"] and "leftover _UNPACK_empty (0.0 GB)" in out,
          f"err={err!r} left={left}\n{out}")
    # from the review: Finder's files don't count (and go with it); a change deep inside makes it
    # young; an unreadable one and a link are left alone, and nothing raises
    top = os.path.join(WORK, ver, "unpack2") + "/"
    c = top + "complete/"
    for n in ("_UNPACK_finder", "_UNPACK_deep/a/b", "_UNPACK_locked/x", "real_target"):
        os.makedirs(c + n, exist_ok=True)
    open(c + "_UNPACK_finder/.DS_Store", "w").close()
    open(c + "_UNPACK_finder/._x", "w").close()
    os.symlink(c + "real_target", c + "_FAILED_link")
    old = time.time() - aw.FAILED_AGE - 60
    for n in ("_UNPACK_finder/.DS_Store", "_UNPACK_finder/._x", "_UNPACK_finder", "_UNPACK_deep", "_UNPACK_deep/a",
              "_UNPACK_locked/x", "_UNPACK_locked", "real_target"):
        os.utime(c + n, (old, old))
    os.chmod(c + "_UNPACK_locked", 0)
    saved_idle, aw.sab_idle = aw.sab_idle, (lambda: True)
    try:
        _, err, out = run_quiet(aw.cleanup_downloads, apis(aw), {"queue": [], "rqueue": [], "_torrents": []}, {},
                                os.path.join(WORK, ver) + "/", False, "alice", set(), frozenset(), (top,))
    finally:
        os.chmod(c + "_UNPACK_locked", 0o755)
        aw.sab_idle = saved_idle
    left = sorted(os.listdir(c))
    check(ver, "clients: unpack cleanup: Finder files ignored, recent change deep inside, unreadable and links kept",
          err is None and left == ["_FAILED_link", "_UNPACK_deep", "_UNPACK_locked", "real_target"],
          f"err={err!r} left={left}\n{out}")
    # a folder judged empty that gets a file before it's removed stays (rmdir refuses it)
    p = c + "_UNPACK_race/sub"
    os.makedirs(p, exist_ok=True)
    open(p + "/part.mkv", "w").close()
    gone, err, _ = run_quiet(aw.remove_empty_tree, c + "_UNPACK_race")
    check(ver, "clients: removing an empty folder stops at a file written into it meanwhile",
          err is None and gone is False and os.path.exists(p + "/part.mkv"), f"err={err!r} gone={gone}")
    # second review: SABnzbd's remove() never deletes an _UNPACK_ folder whole, even one leftovers()
    # judged empty before a file arrived; a _FAILED_ one goes whole
    os.makedirs(c + "_FAILED_job/x", exist_ok=True)
    open(c + "_FAILED_job/x/a.rar", "w").close()
    sab = aw.SABnzbd()
    saved_idle, aw.sab_idle = aw.sab_idle, (lambda: True)
    try:
        r1, e1, _ = run_quiet(sab.remove, c + "_UNPACK_race")
        r2, e2, _ = run_quiet(sab.remove, c + "_FAILED_job")
        os.makedirs(c + "_UNPACK_idle2", exist_ok=True)
        aw.sab_idle = lambda: False    # busy by the time it's removed: it stays
        r0, e0, _ = run_quiet(sab.remove, c + "_UNPACK_idle2")
    finally:
        aw.sab_idle = saved_idle
    check(ver, "clients: SABnzbd's remove() asks again: busy by then, an empty _UNPACK_ folder stays",
          e0 is None and r0 is False and os.path.isdir(c + "_UNPACK_idle2"), f"{e0!r} {r0}")
    check(ver, "clients: SABnzbd's remove(): an _UNPACK_ folder with a file stays, a _FAILED_ one goes whole",
          e1 is None and r1 is False and os.path.exists(p + "/part.mkv") and e2 is None and r2 is True
          and not os.path.exists(c + "_FAILED_job"), f"{e1!r} {r1} {e2!r} {r2}")

    # a plugin's leftovers(): Outage skips the cleanup (the window goes on); one that can't be removed
    # is pushed once; one remove() declines waits quietly; without remove() it goes whole; a link
    # counts as nothing freed
    class Plug:
        kind, name = "usenet", "Plug"

        def __init__(self, paths, down=False, has_remove=True):
            self.paths, self.down = paths, down
            if not has_remove:
                self.remove = None

        def leftovers(self, folders):
            if self.down:
                raise aw.Outage("Plug unreachable")
            return list(self.paths)

        def remove(self, path):
            if path.endswith("busy"):
                return False
            if path.endswith("stuck"):
                raise PermissionError("denied")
            return aw.remove_whole(path)

    top = os.path.join(WORK, ver, "plug") + "/"
    os.makedirs(top + "busy", exist_ok=True)
    os.makedirs(top + "stuck", exist_ok=True)
    os.makedirs(top + "whole/sub", exist_ok=True)
    with open(top + "whole/sub/f", "w") as f:
        f.write("x" * 1000)
    os.makedirs(top + "target", exist_ok=True)
    with open(top + "target/big", "w") as f:
        f.write("x" * 5000)
    os.symlink(top + "target", top + "link")
    whole_bytes = aw.tree_bytes(top + "whole")
    sent = []
    aw.notify = lambda title, body, urgent=False: sent.append(title)
    try:
        A = {"usenet": Plug([top + "busy", top + "stuck", top + "whole", top + "link"])}
        st = {}
        f1, e1, out1 = run_quiet(aw.remove_leftovers, A, st, (top,), False, "alice")
        f2, e2, out2 = run_quiet(aw.remove_leftovers, {"usenet": Plug([top + "stuck"])}, st, (top,), False, "alice")
        f3, e3, out3 = run_quiet(aw.remove_leftovers, {"usenet": Plug([], down=True)}, st, (top,), False, "alice")
        os.makedirs(top + "plain/sub", exist_ok=True)
        f4, e4, _ = run_quiet(aw.remove_leftovers, {"usenet": Plug([top + "plain"], has_remove=False)}, st, (top,),
                              False, "alice")
    finally:
        aw.notify = lambda title, body, urgent=False: None
    left = sorted(os.listdir(top))
    check(ver, "clients: leftovers: declined waits, stuck pushed once, whole and links removed (a link frees 0)",
          e1 is None and e2 is None and left == ["busy", "stuck", "target"] and f1 == whole_bytes > 0 and len(sent) == 1
          and "busy" not in out1 and "can't remove" in out1 and "can't remove" not in out2,
          f"{e1!r} {e2!r} left={left} f1={f1} sent={sent}\n{out1}\n{out2}")
    # third review: a _FAILED_ folder that can't be read all the way down is returned (and pushed
    # once its removal fails), a folder that can't be removed raises rather than looking "in use",
    # and a link inside an _UNPACK_ folder is content
    top = os.path.join(WORK, ver, "unread") + "/"
    os.makedirs(top + "_FAILED_x/locked", exist_ok=True)
    old = time.time() - aw.FAILED_AGE - 60
    os.utime(top + "_FAILED_x", (old, old))
    os.chmod(top + "_FAILED_x/locked", 0)
    try:
        found, e5, _ = run_quiet(aw.SABnzbd().leftovers, [top])
    finally:
        os.chmod(top + "_FAILED_x/locked", 0o755)
    os.makedirs(top + "ro/_UNPACK_y", exist_ok=True)
    os.chmod(top + "ro", 0o555)
    try:
        r6, e6, _ = run_quiet(aw.remove_empty_tree, top + "ro/_UNPACK_y")
    finally:
        os.chmod(top + "ro", 0o755)
    os.makedirs(top + "_UNPACK_l", exist_ok=True)
    os.symlink(top + "ro", top + "_UNPACK_l/sub")
    st7 = aw.tree_state(top + "_UNPACK_l")
    check(ver, "clients: an unreadable _FAILED_ is returned; a folder that can't be removed raises; a link is content",
          e5 is None and found == [os.path.realpath(top + "_FAILED_x")] and isinstance(e6, PermissionError) and st7[1] is True,
          f"{e5!r} found={found} {e6!r} r6={r6} st7={st7}")
    # fourth review: a stuck leftover stays remembered through a run that doesn't try it (no second
    # push); a subfolder vanishing mid-walk isn't "unreadable"; sab_idle fails closed
    sent = []
    top = os.path.join(WORK, ver, "stuck2") + "/"
    os.makedirs(top + "stuck", exist_ok=True)
    aw.notify = lambda title, body, urgent=False: sent.append(title)
    try:
        st = {}
        run_quiet(aw.remove_leftovers, {"usenet": Plug([top + "stuck"])}, st, (top,), False, "alice")
        run_quiet(aw.remove_leftovers, {"usenet": Plug([])}, st, (top,), False, "alice")   # not offered
        run_quiet(aw.remove_leftovers, {"usenet": Plug([top + "stuck"])}, st, (top,), False, "alice")
        os.rmdir(top + "stuck")        # gone: forgotten
        run_quiet(aw.remove_leftovers, {"usenet": Plug([])}, st, (top,), False, "alice")
    finally:
        aw.notify = lambda title, body, urgent=False: None
    check(ver, "clients: a stuck leftover is pushed once, also when a run in between doesn't offer it; gone, forgotten",
          len(sent) == 1 and st["stuck_leftovers"] == {}, f"sent={sent} st={st}")
    vt = os.path.join(WORK, ver, "vanish") + "/"
    os.makedirs(vt + "a/b", exist_ok=True)
    real_walk = os.walk

    def walk_vanishing(p, *a, **k):
        for root, dirs, fs in real_walk(p, *a, **k):
            if root.rstrip("/").endswith("vanish"):
                shutil.rmtree(vt + "a")      # gone between listing and descending
            yield root, dirs, fs
    os.walk = walk_vanishing
    try:
        s8, e8, _ = run_quiet(aw.tree_state, vt)
    finally:
        os.walk = real_walk
    saved_misc, saved_open = aw.sab_misc, urllib.request.urlopen
    answers = {"queue": {"queue": {"noofslots_total": 0}}, "history": {"history": {}}}   # no ppslots

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False
    aw.sab_misc = lambda: {"api_key": "k", "port": "8080", "host": "0.0.0.0"}
    urllib.request.urlopen = lambda url, timeout=0, context=None: Resp(json.dumps(
        answers["queue" if "mode=queue" in url else "history"]).encode())
    try:
        i1, e9, _ = run_quiet(aw.sab_idle)
        answers["history"] = {"history": {"ppslots": 0}}
        i2, _, _ = run_quiet(aw.sab_idle)
        answers["history"] = {"history": {"ppslots": 1}}
        i3, _, _ = run_quiet(aw.sab_idle)
    finally:
        aw.sab_misc, urllib.request.urlopen = saved_misc, saved_open
    check(ver, "clients: a vanished subfolder isn't unreadable; SABnzbd idle only with both counts at 0",
          e8 is None and s8[0] is not None and e9 is None and (i1, i2, i3) == (False, True, False),
          f"s8={s8} {e8!r} idle={(i1, i2, i3)} {e9!r}")
    check(ver, "clients: leftovers: the client down skips the cleanup without failing the run; no remove(): whole",
          e3 is None and f3 == 0 and "not checked this run" in out3 and e4 is None, f"{e3!r} {e4!r}\n{out3}")


# ------------------------------------------------------------------ client adapters (2026-11-29)
def t_adapters(aw, ver):
    if not hasattr(aw, "CLIENTS"):
        return check(ver, "adapters: download client adapters", False, "not in this version")
    # run() picks the adapters of the clients in use
    picked = []
    if hasattr(aw, "build"):            # (the plugin version: the setup check records the adapters used)
        states = ({"adapters_in_use": {"torrent": None, "usenet": None}},
                  {"adapters_in_use": {"torrent": "QBittorrent", "usenet": "Sabnzbd"}}, {})
        expected = [(None, None), ("qBittorrent", "SABnzbd"), (None, None)]
    else:
        states = ({"clients_in_use": ["Deluge"]}, {"clients_in_use": ["QBittorrent", "Sabnzbd"]}, {})
        expected = [(None, None), ("qBittorrent", "SABnzbd"), ("qBittorrent", "SABnzbd")]
    for st in states:
        A = apis(aw)
        aw.client_adapters(A, st)
        picked.append((A["torrent"] and A["torrent"].name, A["usenet"] and A["usenet"].name))
    check(ver, "adapters: only the adapters the setup check found in use (none before it got through)",
          picked == expected, f"{picked}")

    # make_apis builds an adapter for every entry in CLIENTS
    class Extra:
        kind, name = "torrent", "Extra"

        @classmethod
        def create(cls, options=None):
            x = cls()
            x.options = options
            return x
    settings = os.path.join(WORK, ver + "-seerr-clients.json")
    with open(settings, "w") as f:
        json.dump({"sonarr": [{"isDefault": True, "hostname": "h", "port": 1, "apiKey": "k"}], "radarr": [],
                   "main": {"apiKey": "k"}, "jellyfin": {"apiKey": "k"}}, f)
    real_settings, aw.SEERR_SETTINGS = aw.SEERR_SETTINGS, settings
    real_options = getattr(aw, "CLIENT_OPTIONS", None)
    aw.CLIENT_OPTIONS = {"Extra": {"url": "http://x"}}
    aw.CLIENTS["Extra"] = Extra
    try:
        with only_users(aw, "alice"):   # (one user: Seerr's default servers)
            A2, err, _ = run_quiet(aw.real_make_apis)
    finally:
        aw.SEERR_SETTINGS, aw.CLIENT_OPTIONS = real_settings, real_options
        aw.CLIENTS.pop("Extra")
    check(ver, "adapters: make_apis builds every adapter listed in CLIENTS",
          err is None and isinstance(A2["clients"].get("Extra"), Extra) and "QBittorrent" in A2["clients"], f"err={err!r}")
    check(ver, "adapters: an adapter gets its [clients.<name>] settings",
          err is None and A2["clients"]["Extra"].options == {"url": "http://x"},
          f"err={err!r} options={getattr(A2['clients'].get('Extra') if A2 else None, 'options', None)}")

    # another torrent client is one class: its torrents (qBittorrent's shape) and delete() are used
    class Other:
        kind, name, partial_suffix = "torrent", "Other", ".part"

        def __init__(self, rows):
            self.rows, self.deleted, self.checked = rows, [], []

        def begin_check(self):
            pass

        def torrents(self):
            return self.rows

        def files(self, h):
            return [{"name": "t1/ep.mkv", "size": 1, "priority": 1}]

        def delete(self, hashes):
            self.deleted += list(hashes)

        def resume(self, h):
            pass

        def check(self, label, cfg, cat, problems):
            self.checked.append((label, cat))
    vol = os.path.join(WORK, ver, "other") + "/"
    os.makedirs(vol + "Downloads/t1", exist_ok=True)
    open(vol + "Downloads/t1/ep.mkv", "w").close()   # one link: not in the library anymore
    row = {"hash": "abc1", "content_path": vol + "Downloads/t1", "progress": 1, "state": "stalledUP", "category": "tv",
           "completion_on": time.time() - 86400, "save_path": vol + "Downloads", "name": "Show S01E01"}
    other = Other([row])
    A = apis(aw, sonarr={("GET", "/history"): {"records": [{"eventType": "downloadFolderImported",
                                                            "date": iso(time.time() - 3600)}]}},
             radarr={("GET", "/history"): {"records": []}})
    A["torrent"] = other
    d = {"queue": [], "rqueue": [], "series": [], "movies": []}
    _, err, out = run_quiet(aw.cleanup_downloads, A, d, {}, vol, False, "alice", owners(aw, {"tv"}))
    check(ver, "adapters: another torrent client's adapter is used for cleanup (no qBittorrent call)",
          err is None and other.deleted == ["abc1"] and not A["qbit"].calls, f"err={err!r} deleted={other.deleted}\n{out}")

    # without an adapter: a stuck re-grab is found from Sonarr's history alone, pushed once
    now = time.time()
    grab = {"eventType": "grabbed", "date": iso(now - 4 * 3600), "downloadId": "H1", "seriesId": 10, "episodeId": 101,
            "sourceTitle": "Show.S01E01.1080p", "data": {"downloadClientName": "Deluge", "protocol": "2"}}

    def history(p, b, f):
        if p.get("downloadId") == "H1":
            return {"records": [grab, {"eventType": "downloadFolderImported", "date": iso(now - 86400)},
                                dict(grab, date=iso(now - 90000))]}
        return {"records": [{"eventType": "downloadFolderImported", "date": iso(now - 60)}]}
    sent = []
    aw.notify = lambda title, body, urgent=False: sent.append(body)
    try:
        A = apis(aw, sonarr={("GET", "/history/since"): [grab, dict(grab, downloadId="H2"),
                                                         dict(grab, downloadId="H3", date=iso(now - 3600))],
                             ("GET", "/history"): history,
                             ("GET", "/episode"): [{"id": 101, "hasFile": False, "monitored": True}]})
        A["radarr"], A["torrent"] = None, None
        d = {"queue": [], "rqueue": [], "series": [{"id": 10}], "movies": []}
        st = {"torrent_clients_without_adapter": ["sonarr:Deluge"]}
        _, err, out = run_quiet(aw.stuck_regrabs, A, d, st, False)
        _, err2, _ = run_quiet(aw.stuck_regrabs, A, dict(d), st, False)
    finally:
        aw.notify = lambda title, body, urgent=False: None
    check(ver, "adapters: without one, a re-grab Sonarr won't import is pushed once, 3 h after the grab "
               "(a first grab, or a younger one, isn't)",
          err is None and err2 is None and len(sent) == 1 and "Show.S01E01" in sent[0]
          and not any(":H3:" in k for k in st.get("stuck_seen", {})),
          f"err={err!r} sent={sent} seen={st.get('stuck_seen')}")

    # a grab sent to a client with an adapter isn't judged here (the windows handle it)
    sent = []
    aw.notify = lambda title, body, urgent=False: sent.append(body)
    try:
        q_grab = dict(grab, downloadId="H5", data={"downloadClientName": "qBittorrent", "protocol": "2"})
        A = apis(aw, sonarr={("GET", "/history/since"): [q_grab], ("GET", "/history"): history,
                             ("GET", "/episode"): [{"id": 101, "hasFile": False, "monitored": True}]})
        A["radarr"] = None
        _, err, _ = run_quiet(aw.stuck_regrabs, A, {"queue": [], "rqueue": [], "series": [{"id": 10}], "movies": []},
                              {"torrent_clients_without_adapter": ["sonarr:Deluge"]}, False)
    finally:
        aw.notify = lambda title, body, urgent=False: None
    check(ver, "adapters: a grab sent to a client with an adapter isn't judged by the history check",
          err is None and not sent and not [c for c in A["sonarr"].calls if c[1] == "/history"], f"sent={sent}")

    # the same release grabbed again later is judged again: a first grab (fine) becomes a stuck re-grab
    first = dict(grab, downloadId="H4", date=iso(now - 50 * 3600))
    again = dict(first, date=iso(now - 4 * 3600))
    events = {"H4": [first]}

    def history4(p, b, f):
        return {"records": events.get(p.get("downloadId"), [])}
    sent = []
    aw.notify = lambda title, body, urgent=False: sent.append(body)
    try:
        A = apis(aw, sonarr={("GET", "/history/since"): lambda p, b, f: [events["H4"][0]], ("GET", "/history"): history4,
                             ("GET", "/episode"): [{"id": 101, "hasFile": False, "monitored": True}]})
        A["radarr"], A["torrent"] = None, None
        st = {"torrent_clients_without_adapter": ["sonarr:Deluge"]}
        run_quiet(aw.stuck_regrabs, A, {"queue": [], "rqueue": [], "series": [{"id": 10}], "movies": []}, st, False)
        events["H4"] = [again, {"eventType": "downloadFolderImported", "date": iso(now - 40 * 3600)}, first]
        run_quiet(aw.stuck_regrabs, A, {"queue": [], "rqueue": [], "series": [{"id": 10}], "movies": []}, st, False)
    finally:
        aw.notify = lambda title, body, urgent=False: None
    check(ver, "adapters: a later re-grab of a download id judged before is judged again",
          len(sent) == 1 and "Show.S01E01" in sent[0], f"sent={sent} seen={st.get('stuck_seen')}")


# ------------------------------------------------------------------ review of b72a2d6 (2026-11-29)
def t_review9(aw, ver):
    if not hasattr(aw, "misplaced_downloads") or not hasattr(aw.QBittorrent, "covers"):
        return check(ver, "review 9: adapters", False, "not in this version")
    now = time.time()
    # a torrent the adapter lists, with its files on another volume, takes 0 here (not the queue's numbers)
    vol = os.path.join(WORK, ver, "r9") + "/"
    d = {"series": [{"id": 10, "path": vol + "Series/S"}], "rqueue": [],
         "queue": [{"downloadId": "AA", "seriesId": 10, "protocol": "torrent", "size": 8e9, "sizeleft": 0}],
         "_torrents": [{"hash": "aa", "content_path": "/Volumes/Elsewhere/Downloads/x", "save_path": "/Volumes/Elsewhere"}]}
    total, err, _ = run_quiet(aw.inflight_bytes, apis(aw), d, vol)
    check(ver, "review 9: a listed torrent on another volume takes no space on this one", err is None and total == 0,
          f"err={err!r} total={total}")

    # qBittorrent entries: the adapter's own address (localhost and 127.0.0.1 alike), not a second instance
    q = aw.QBittorrent(None, "http://localhost:8383")
    entry = lambda host, port, base="": {"fields": [{"name": "host", "value": host}, {"name": "port", "value": port},
                                                    {"name": "urlBase", "value": base}]}
    check(ver, "review 9: a qBittorrent entry is the adapter's only at its address",
          q.covers(entry("localhost", 8383)) and q.covers(entry("127.0.0.1", 8383)) and not q.covers(entry("localhost", 8384))
          and not q.covers(entry("nas", 8383)) and not q.covers(entry("localhost", 8383, "/qbit")), "")

    # a season pack re-grab (a record per episode, dates a second apart) is one report
    recs = [{"eventType": "grabbed", "date": iso(now - 4 * 3600 - i), "downloadId": "PK", "seriesId": 10,
             "episodeId": 100 + i, "sourceTitle": "Show.S01.1080p", "data": {"downloadClientName": "T", "protocol": "2"}}
            for i in range(1, 4)]
    sent = []
    aw.notify = lambda title, body, urgent=False: sent.append(body)
    try:
        A = apis(aw, sonarr={("GET", "/history/since"): recs,
                             ("GET", "/history"): {"records": recs + [{"eventType": "downloadFolderImported",
                                                                       "date": iso(now - 86400)}]},
                             ("GET", "/episode"): [{"id": 100 + i, "hasFile": False, "monitored": True} for i in range(1, 4)]})
        A["radarr"], A["torrent"] = None, None
        _, err, _ = run_quiet(aw.stuck_regrabs, A, {"queue": [], "rqueue": [], "series": [{"id": 10}], "movies": []},
                              {"torrent_clients_without_adapter": ["sonarr:T"]}, False)
    finally:
        aw.notify = lambda title, body, urgent=False: None
    check(ver, "review 9: a re-grabbed season pack is reported once, not once per episode",
          err is None and len(sent) == 1 and sent[0].count("Show.S01.1080p") == 1, f"err={err!r} sent={sent}")

    # a misplaced download that drops out of the queue for a run isn't pushed again when it's back
    sent = []
    aw.notify = lambda title, body, urgent=False: sent.append(body)
    try:
        q1 = {"downloadId": "M1", "seriesId": 10, "title": "S.E01", "outputPath": "/Volumes/Media/Downloads/x"}
        data = {"series": [{"id": 10, "path": "/Volumes/Alice/Series/S"}], "queue": [q1], "rqueue": [], "user": "alice"}
        st = {}
        for queue in ([q1], [], [q1]):
            run_quiet(aw.misplaced_downloads, dict(data, queue=queue), st, False)
    finally:
        aw.notify = lambda title, body, urgent=False: None
    check(ver, "review 9: a misplaced download is pushed once, also after a gap in the queue", len(sent) == 1, f"sent={sent}")

    # the setup check runs right away when its newest result is missing (an upgrade)
    st = {"setup_checked": now, "arr_categories": [], "clients_in_use": []}
    A = apis(aw)   # (no routes: if it checks, it fails right away)
    probs, err, _ = run_quiet(aw.check_setup, full(A), st, False)
    check(ver, "review 9: a missing torrent_clients_without_adapter makes the setup check due",
          err is not None or probs, f"err={err!r} problems={probs}")


# ------------------------------------------------------------------ window (fixes 3, 5, 9)
def t_plugins(aw, ver):
    """Adapters other packages add: found through entry points, set up in [clients.<name>]."""
    if not hasattr(aw, "available"):
        return check(ver, "plugins: adapters from other packages (entry points)", False, "no clients.available")
    mod = next(m for m in (aw._mods.get("util"), aw._mods.get("clients")) if m is not None and hasattr(m, "metadata"))
    # (the module that lists entry points: util.load_plugins; clients before it: its `metadata` is replaced below)

    class Adapter:                         # the methods every adapter has
        def begin_check(self): pass
        def covers(self, client): return True
        def check(self, label, cfg, cat, problems): pass

    class Plugin(Adapter):
        kind, name, partial_suffix = "torrent", "Deluge", ".part"
        def torrents(self): return []
        def files(self, h): return []
        def delete(self, hashes): pass
        def resume(self, h): pass

        @classmethod
        def create(cls, options):
            x = cls()
            x.options = options
            return x

    class Failing(Adapter):
        kind, name = "usenet", "Failing"
        def leftovers(self, folders): return []

        @classmethod
        def create(cls, options):
            raise KeyError("url")

    class Incomplete(Adapter):             # a torrent adapter without delete(), name and partial_suffix
        kind = "torrent"
        def torrents(self): return []
        def files(self, h): return []
        def resume(self, h): pass

        @classmethod
        def create(cls, options):
            return cls()

    class EP:
        def __init__(self, name, value, obj=None, error=None):
            self.name, self.value, self.obj, self.error = name, value, obj, error

        def load(self):
            if self.error:
                raise self.error
            return self.obj

    eps = [EP("Deluge", "windarr_deluge:Deluge", Plugin),
           EP("QBittorrent", "other:QB", object),          # a built-in's name: the built-in stays
           EP("Broken", "broken:Adapter", error=ImportError("No module named 'broken'")),
           EP("NotOne", "notone:thing", object),
           EP("Half", "half:Half", Incomplete),
           EP("Failing", "failing:Failing", Failing)]

    class Metadata:
        @staticmethod
        def entry_points(group):
            return eps if group == "windarr.clients" else []
    names = ("USERS", "SEERR_URL", "SEERR_SETTINGS", "JELLYFIN_URL", "QBIT_URL", "SAB_INI", "NTFY_URL", "SHARED_VOLUME",
             "LOW_SPACE_ALERT", "LOW_SPACE_CLEAR", "MARGIN", "AHEAD", "AHEAD_HOURS", "NEXT_SEASON_AT", "FUTURE_DAYS", "PRUNE_AFTER",
             "EST_PER_MIN", "EST_PER_MIN_DEFAULT", "CLIENT_OPTIONS", "log", "notify")
    saved = {k: getattr(aw, k) for k in names}
    real_metadata, mod.metadata = mod.metadata, Metadata
    logged = []
    aw.log = lambda msg, dry=False: logged.append(msg)
    pushed = []
    aw.notify = lambda title, body, urgent=False: pushed.append(body)
    try:
        found, broken = aw.available()
        check(ver, "plugins: an installed adapter is found, a built-in's name stays built-in, one that can't be "
                   "loaded, isn't an adapter or lacks a method is left out",
              found.get("Deluge") is Plugin and found.get("QBittorrent") is aw.CLIENTS["QBittorrent"]
              and sorted(broken) == ["Broken", "Half", "NotOne"] and "Broken" not in found and not logged
              and "delete, name, partial_suffix" in broken["Half"], f"found={found} broken={broken} logged={logged}")
        built, problems = aw.build({"Deluge": {"url": "u"}, "Delugee": {"url": "u"}})
        check(ver, "plugins: build() gives each adapter its settings; one whose create() fails, and settings no "
                   "installed adapter is for (a typo), are problems, not a crash",
              built["Deluge"].options == {"url": "u"} and "QBittorrent" in built and "Failing" not in built
              and sorted(problems) == ["Broken", "Delugee", "Failing", "Half", "NotOne"]
              and "KeyError" in problems["Failing"], f"built={built} problems={problems}")
        st = {}
        aw.report(st, problems, False)
        first = (list(logged), list(pushed))
        aw.report(st, problems, False)
        again = (len(logged), len(pushed))
        aw.report(st, {}, False)
        check(ver, "plugins: an adapter problem is logged and pushed once, and forgotten once it's gone",
              len(first[0]) == 5 and len(first[1]) == 5 and again == (5, 5) and "adapter_problems" not in st,
              f"first={first} again={again} st={st}")
        logged.clear()
        pushed.clear()
        path = os.path.join(WORK, ver + "-plugin-config.toml")

        def load(extra):
            with open(path, "w") as f:
                f.write('[users.x]\nvolume = "/Volumes/X"\ndownloads = "/Volumes/X/Downloads"\njellyfin_user = "x"\n'
                        'seerr_id = 4\n[seerr]\nsettings = "s"\n' + extra)
            return run_quiet(aw.real_load_config, path)[1]
        err = load('[clients.Deluge]\nurl = "http://localhost:9091"\n')
        check(ver, "plugins: [clients.<name>] holds that adapter's settings",
              err is None and aw.CLIENT_OPTIONS == {"Deluge": {"url": "http://localhost:9091"}},
              f"err={err!r} options={aw.CLIENT_OPTIONS}")
        err = load('[clients.Delugee]\nurl = "x"\n[clients.Broken]\nurl = "x"\n')
        check(ver, "plugins: [clients.<name>] for an adapter that isn't there or can't be loaded doesn't stop "
                   "windarr (build() reports it)", err is None and sorted(aw.CLIENT_OPTIONS) == ["Broken", "Delugee"],
              f"err={err!r}")
        if getattr(aw, "CONFIG_FORMAT", 1) >= 2:   # (the built-in plugins' sections under their group)
            err = load('[clients.QBittorrent]\nurl = "http://localhost:8383/"\n[clients.Sabnzbd]\nconfig = "~/s.ini"\n'
                       '[notifiers.ntfy]\nurl = "https://ntfy.example/t"\n')
            check(ver, "plugins: the built-in plugins are set up in [clients.QBittorrent], [clients.Sabnzbd] and "
                       "[notifiers.ntfy]",
                  err is None and aw.QBIT_URL == "http://localhost:8383" and aw.SAB_INI == os.path.expanduser("~/s.ini")
                  and aw.NTFY_URL == "https://ntfy.example/t" and aw.CLIENT_OPTIONS == {} and aw.NOTIFIER_OPTIONS == {},
                  f"err={err!r} {aw.QBIT_URL} {aw.SAB_INI} {aw.CLIENT_OPTIONS} {aw.NOTIFIER_OPTIONS}")
            errs = [load('[qbittorrent]\nurl = "x"\n[ntfy]\nurl = "y"\n'), load('[clients.QBittorrent]\nurl = "x"\nport = 1\n'),
                    load('[clients.qbittorrent]\nurl = "x"\n')]
            check(ver, "plugins: an old section is refused with where it went; a built-in's typo and wrong letter case "
                       "are refused",
                  all(isinstance(e, aw.ConfigError) for e in errs) and "[qbittorrent] is called [clients.QBittorrent] now"
                  in str(errs[0]) and "[ntfy] is called [notifiers.ntfy] now" in str(errs[0]) and "port" in str(errs[1])
                  and "[clients.QBittorrent]" in str(errs[2]), f"{errs}")
        else:
            err = load('[clients.QBittorrent]\nurl = "x"\n')
            check(ver, "plugins: a built-in adapter's settings stay in its own section",
                  isinstance(err, aw.ConfigError) and "[qbittorrent]" in str(err), f"err={err!r}")
        err = load('[clients]\nurl = "x"\n')
        check(ver, "plugins: [clients] without an adapter's name is refused", isinstance(err, aw.ConfigError), f"err={err!r}")
        err = load('')
        check(ver, "plugins: without [clients], no adapter settings", err is None and aw.CLIENT_OPTIONS == {},
              f"err={err!r} options={aw.CLIENT_OPTIONS}")
    finally:
        mod.metadata = real_metadata
        for k, v in saved.items():
            setattr(aw, k, v)


def t_folders(aw, ver):
    """A user's folder (any folder, e.g. on a disk shared with others) and a size cap (cap_gb), besides
    a volume of their own."""
    if not hasattr(aw, "folder_bytes"):
        return check(ver, "folders: a folder with a size cap instead of a volume", False, "not in this version")
    names = ("USERS", "SEERR_URL", "SEERR_SETTINGS", "JELLYFIN_URL", "QBIT_URL", "SAB_INI", "NTFY_URL", "SHARED_VOLUME",
             "LOW_SPACE_ALERT", "LOW_SPACE_CLEAR", "MARGIN", "AHEAD", "AHEAD_HOURS", "NEXT_SEASON_AT", "FUTURE_DAYS", "PRUNE_AFTER",
             "EST_PER_MIN", "EST_PER_MIN_DEFAULT", "CLIENT_OPTIONS")
    saved = {k: getattr(aw, k) for k in names}
    path = os.path.join(WORK, ver + "-folders.toml")

    def load(user):
        with open(path, "w") as f:
            f.write('[users.x]\n' + user + 'downloads = "/srv/x/dl"\njellyfin_user = "x"\nseerr_id = 4\n'
                    '[seerr]\nsettings = "s"\n')
        return run_quiet(aw.real_load_config, path)[1]
    try:
        err = load('folder = "/srv/x"\ncap_gb = 500\n')
        check(ver, "folders: folder and cap_gb in the config",
              err is None and aw.USERS["x"] == {"volume": "/srv/x/", "downloads": ("/srv/x/dl/",), "jellyfin_user": "x",
                                                "seerr_id": 4, "mount": False, "cap": 500e9, "sonarr": None,
                                                "radarr": None}, f"err={err!r} {aw.USERS}")
        err = load('volume = "/srv/x"\ncap_gb = 100\n')
        check(ver, "folders: a volume can have a cap too (and must still be mounted)",
              err is None and aw.USERS["x"].get("cap") == 100e9 and "mount" not in aw.USERS["x"], f"err={err!r} {aw.USERS}")
        errs = [load('folder = "/srv/x"\nvolume = "/srv/x"\n'), load(''), load('folder = "/srv/x"\ncap_gb = 0\n')]
        check(ver, "folders: volume and folder both, neither, or a cap of 0 GB are refused",
              all(isinstance(e, aw.ConfigError) for e in errs), f"{errs}")
    finally:
        for k, v in saved.items():
            setattr(aw, k, v)

    # folder_bytes: a hardlinked file counts once
    base = os.path.join(WORK, ver, "fb")
    os.makedirs(base + "/lib")
    os.makedirs(base + "/dl")
    with open(base + "/dl/a.mkv", "wb") as f:
        f.write(b"x" * 300000)
    os.link(base + "/dl/a.mkv", base + "/lib/a.mkv")
    with open(base + "/lib/b.mkv", "wb") as f:
        f.write(b"y" * 500000)
    want = sum(os.lstat(base + p).st_blocks * 512 for p in ("/dl/a.mkv", "/lib/b.mkv"))
    os.makedirs(base + "/.Spotlight-V100/x")
    with open(base + "/.Spotlight-V100/x/idx", "wb") as f:
        f.write(b"z" * 100000)
    os.makedirs(base + "/lib/Show")
    with open(base + "/lib/Show/e1.mkv", "wb") as f:
        f.write(b"w" * 200000)
    os.chmod(base + "/.Spotlight-V100", 0)        # (a system folder this job can't read)
    try:
        got, err, _ = run_quiet(aw.folder_bytes, base)
        os.chmod(base + "/lib/Show", 0)           # (a media folder it can't read: its files would go uncounted)
        _, err_media, _ = run_quiet(aw.folder_bytes, base)
    finally:
        os.chmod(base + "/.Spotlight-V100", 0o755)
        os.chmod(base + "/lib/Show", 0o755)
    want += os.lstat(base + "/lib/Show/e1.mkv").st_blocks * 512
    if os.geteuid() != 0:                         # (root reads them anyway)
        check(ver, "folders: a folder's size counts a hardlinked file once, and leaves out the system folders "
                   "it can't read; another unreadable folder is an error",
              err is None and got == want and isinstance(err_media, PermissionError),
              f"got {got}, want {want}, err={err!r} err_media={err_media!r}")

    # space_problem: a folder gets its marker the first time (once its root folders exist), and is
    # missing once the marker is gone; a volume must be mounted
    real_ismount = os.path.ismount
    marker = os.path.join(base, aw.FOLDER_MARKER)
    cfg = {"volume": base + "/", "mount": False}
    try:
        os.path.ismount = lambda p: False
        st = {}
        no_roots = aw.space_problem(cfg, st, [base + "/tv"])                 # (a root folder that doesn't exist)
        dry = aw.space_problem(cfg, st, [base + "/lib"], dry=True)
        dry_made = os.path.exists(marker)
        first = run_quiet(aw.space_problem, cfg, st, [base + "/lib"])[0]
        made = os.path.isfile(marker) and st.get("folder_markers") == [base + "/"]
        os.remove(marker)
        gone = aw.space_problem(cfg, st, [base + "/lib"])
        remade = os.path.exists(marker)
        open(marker, "w").close()
        st2 = {}
        reset = aw.space_problem(cfg, st2, [])                               # (the state was deleted)
        vol = aw.space_problem({"volume": base + "/"}, {}, [base + "/lib"])
        os.remove(marker)
        os.chmod(base, 0o300)                     # (can't list it: the caller reports that, not "gone")
        try:
            unreadable = aw.space_problem(cfg, st, [base + "/lib"])
        finally:
            os.chmod(base, 0o755)
        open(marker, "w").close()
        # a folder it can read but not write: a clear message, not a crash
        ro = os.path.join(WORK, ver, "fb-ro")
        os.makedirs(ro + "/lib")
        os.chmod(ro, 0o555)
        try:
            readonly, ro_err, _ = run_quiet(aw.space_problem, {"volume": ro + "/", "mount": False}, {}, [ro + "/lib"])
        finally:
            os.chmod(ro, 0o755)
    finally:
        os.path.ismount = real_ismount
    if os.geteuid() != 0:
        check(ver, "folders: a folder windarr can't write its marker in is a clear problem, not a crash",
              ro_err is None and readonly and "can't make" in readonly, f"{readonly!r} {ro_err!r}")
    check(ver, "folders: windarr makes a folder's marker the first time (once its root folders exist, not in a "
               "dry run) and remembers it",
          no_roots and dry is None and not dry_made and first is None and made, f"{no_roots!r} {dry!r} {dry_made} {first!r} {st}")
    check(ver, "folders: once the marker was there, a folder without it is missing (not made again); a volume "
               "must be mounted",
          gone and "is gone" in gone and not remade and reset is None and st2.get("folder_markers") == [base + "/"]
          and vol and "not mounted" in vol and (unreadable is None or os.geteuid() == 0),
          f"{gone!r} {remade} {reset!r} {st2} {vol!r} {unreadable!r}")

    # the window: a cap leaves room for one 3 GB episode (9 GB under the cap, minus the 5 GB margin)
    real_ismount = os.path.ismount
    os.path.ismount = lambda p: False     # (a folder: never asked)
    try:
        runs = {}
        for name, cap, known in (("nocap", None, False), ("cap", 9e9, False), ("gone", 9e9, True)):
            vol, d, st = window_setup(aw, ver, "f-" + name, 100e9, [], [], [(101, 1, True), (102, 2, True), (103, 3, True)])
            if known:                      # (windarr made its marker before; it's gone now)
                st["folder_markers"] = [vol]
            A = apis(aw, sonarr={("PUT", "/episode/monitor"): None, ("POST", "/command"): None})
            cfg = {"volume": vol, "jellyfin_user": "alice", "seerr_id": 3, "mount": False}
            if cap:
                cfg["cap"] = cap
            _, err, out = run_quiet(windowed(aw), A, d, st, False, "alice", cfg, set(), [], None)
            searched = sorted(i for c in A["sonarr"].calls if c[0] == "POST" for i in (c[3] or {}).get("episodeIds") or [])
            seasons = [(c[3] or {}).get("seasonNumber") for c in A["sonarr"].calls
                       if c[0] == "POST" and (c[3] or {}).get("name") == "SeasonSearch"]
            runs[name] = (err, searched or seasons and f"season {seasons}", sorted(st["deferred"]), len(A["sonarr"].calls))
    finally:
        os.path.ismount = real_ismount
    check(ver, "folders: without a cap all 3 next episodes are fetched (the whole season: a season search); "
               "with a cap only what fits under it",
          runs["nocap"][0] is None and runs["nocap"][1] == "season [1]" and runs["nocap"][2] == []
          and runs["cap"][0] is None and runs["cap"][1] == [101] and runs["cap"][2] == [102, 103], f"{runs}")
    # over the cap: 2 GB too much on disk -> free below 0
    os.path.ismount = lambda p: False
    try:
        vol, d, st = window_setup(aw, ver, "f-over", 100e9, [], [], [(101, 1, True)])
        open(os.path.join(vol, aw.FOLDER_MARKER), "w").close()
        with open(vol + "Series/S/extra.bin", "wb") as f:
            f.truncate(0)
            f.write(b"\0" * 4096)
        used = aw.folder_bytes(vol)
        report = []
        cfg = {"volume": vol, "jellyfin_user": "alice", "seerr_id": 3, "mount": False, "cap": used - 2e9}
        A = apis(aw, sonarr={("PUT", "/episode/monitor"): None, ("POST", "/command"): None})
        _, err, out = run_quiet(windowed(aw), A, d, st, False, "alice", cfg, set(), report, None)
    finally:
        os.path.ismount = real_ismount
    check(ver, "folders: over the cap, free space is below 0 (not 0), so the window gives it back",
          err is None and report and abs(report[0][1] - (-2e9)) < 1e6 and report[0][-1] == cfg["cap"]
          and "(cap " in run_quiet(aw.print_report, report)[2], f"err={err!r} report={report and report[0][:3]}")
    check(ver, "folders: a folder whose marker is gone (drive not mounted?) stops before acting",
          isinstance(runs["gone"][0], RuntimeError) and runs["gone"][3] == 0, f"{runs['gone']}")


def t_notifiers(aw, ver):
    """Notifiers: ntfy built in, others from installed packages ([notifiers.<name>]); main() pushes
    the problems it alerts itself, and exits 1 only when that push didn't go out."""
    if not hasattr(aw, "_mods") or "notifiers" not in aw._mods:
        return check(ver, "notifiers: pushes go through notifier plugins", False, "not in this version")
    N, U = aw._mods["notifiers"], aw._mods["util"]

    class Gotify:
        name = "gotify"

        def __init__(self, options):
            self.options, self.sent = options, []

        @classmethod
        def create(cls, options):
            return cls(options)

        def send(self, title, body, urgent=False):
            self.sent.append((title, body))

    class EP:
        def __init__(self, name, obj):
            self.name, self.value, self.obj = name, f"{name}:{name}", obj

        def load(self):
            return self.obj

    class Old:                             # a send() without urgent
        name = "old"

        @classmethod
        def create(cls, options):
            return cls()

        def send(self, title, body):
            pass

    class EPBoom(EP):
        def load(self):
            raise AssertionError("an unconfigured notifier was loaded")

    class Metadata:
        @staticmethod
        def entry_points(group):
            return ([EP("gotify", Gotify), EP("bad", object), EP("old", Old), EPBoom("unused", None)]
                    if group == "windarr.notifiers" else [])
    saved = {k: getattr(aw, k) for k in ("NTFY_URL", "NOTIFIERS", "PUSHES_ON", "notify", "log")}
    real_metadata, U.metadata = U.metadata, Metadata
    logged = []
    aw.log = lambda msg, dry=False: logged.append(msg)
    try:
        aw.NTFY_URL = None
        none, p0 = N.build({})
        aw.NTFY_URL = "https://ntfy.sh/t"
        only_ntfy, p1 = N.build({})
        both, p2 = N.build({"gotify": {"url": "http://g"}, "pushover": {}, "bad": {}, "old": {}})
        check(ver, "notifiers: ntfy when it has a URL; an installed notifier only with its section; a missing or "
                   "broken one is a problem",
              none == [] and not p0 and [n.name for n in only_ntfy] == ["ntfy"] and not p1
              and sorted(n.name for n in both) == ["gotify", "ntfy"] and sorted(p2) == ["bad", "old", "pushover"]
              and "urgent" in p2["old"]   # ("unused" isn't even loaded)
              and [n for n in both if n.name == "gotify"][0].options == {"url": "http://g"}, f"{both} {p2}")

        class Failing:
            name = "failing"

            def send(self, title, body, urgent=False):
                raise OSError("unreachable")
        g = Gotify({})
        aw.UNSENT.clear()
        aw.PUSHES_ON = True
        aw.NOTIFIERS = [Failing(), g]
        sent = aw.real_notify("t", "b")
        unsent_after_sent = list(aw.UNSENT)
        aw.NOTIFIERS = [Failing()]
        not_sent = aw.real_notify("t2", "b")
        unsent = list(aw.UNSENT)
        aw.UNSENT.clear()
        aw.PUSHES_ON, aw.NOTIFIERS = False, []
        off = aw.real_notify("t3", "b")
        check(ver, "notifiers: every notifier gets the push; one failing is logged, the others still send; a push "
                   "none got is remembered (main() exits 1 for it), unless no notifier is set up (pushes off)",
              sent is True and not_sent is False and g.sent == [("t", "b")] and any("failing push failed" in m for m in logged)
              and unsent_after_sent == [] and unsent == [("t2", "b")] and off is False and aw.UNSENT == [],
              f"{sent} {not_sent} {g.sent} {logged} {unsent} {aw.UNSENT}")
        aw.UNSENT.clear()
    finally:
        U.metadata = real_metadata
        for k, v in saved.items():
            setattr(aw, k, v)

    # main(): a problem it alerts is pushed by windarr itself; exit 1 only when that push didn't go out
    store, pushes, rcs = {}, [], []
    names = ("STATE_PATH", "load_state", "save_state", "run", "notify", "load_config", "NOTIFIERS", "PUSHES_ON")
    saved = {k: getattr(aw, k) for k in names}
    aw.STATE_PATH = os.path.join(WORK, ver + "-nstate", "state.json")
    aw.load_state, aw.save_state = (lambda *a: json.loads(json.dumps(store))), (lambda st: store.update(st) or None)
    aw.load_config = lambda p: None
    real_argv = sys.argv
    sys.argv = ["windarr"]
    try:
        for i, works in enumerate((True, False)):
            def fake_run(args, st, i=i):
                raise aw.SetupProblem({f"sonarr:x{i}": f"Sonarr: problem {i}"})
            aw.run = fake_run
            aw.notify = lambda title, body, urgent=False, works=works: pushes.append((title, body)) or works
            rc, err, out = run_quiet(aw.main)
            rcs.append(rc)
    finally:
        sys.argv = real_argv
        for k, v in saved.items():
            setattr(aw, k, v)
    check(ver, "notifiers: main() pushes a setup problem itself (exit 0, notify-on-fail stays quiet); exit 1 when "
               "the push didn't go out",
          rcs == [0, 1] and len(pushes) == 2 and pushes[0][0] == "windarr: setup problem" and "problem 0" in pushes[0][1],
          f"rcs={rcs} pushes={pushes}")
    store.clear()
    pushes.clear()
    saved = {k: getattr(aw, k) for k in names}
    aw.STATE_PATH = os.path.join(WORK, ver + "-nstate2", "state.json")
    aw.load_state, aw.save_state = (lambda *a: json.loads(json.dumps(store))), (lambda st: store.update(st) or None)
    aw.load_config = lambda p: None
    aw.notify = lambda title, body, urgent=False: pushes.append(title) or True
    real_argv = sys.argv
    try:
        def failing(args, st):
            raise aw.SetupProblem({"sonarr:y": "Sonarr: y"})
        aw.run = failing
        sys.argv = ["windarr", "--release"]
        rc_hand, _, out_hand = run_quiet(aw.main)
        hand_state = dict(store)
        sys.argv = ["windarr"]
        rc_job, _, _ = run_quiet(aw.main)

        def unsent(args, st):
            aw.UNSENT.append(("windarr: a download won't be imported", "Show S1E2 is for alice but..."))
            aw.log("20 other lines")              # (the run goes on logging)
        aw.run = unsent
        rc_unsent, _, out_unsent = run_quiet(aw.main)
        # a config problem: pushed by windarr itself through ntfy, when a topic is known without the config
        def broken(p):
            raise aw.ConfigError("config.toml: [users.a]: unknown key(s) magin_gb")
        aw.load_config, aw.run = broken, (lambda args, st: None)
        store.clear()
        os.environ["NTFY_URL"] = "https://ntfy.example/t"
        try:
            rc_cfg, _, _ = run_quiet(aw.main)
            cfg_notifiers = [type(n).__name__ for n in aw.NOTIFIERS]
        finally:
            os.environ.pop("NTFY_URL", None)
    finally:
        sys.argv = real_argv
        for k, v in saved.items():
            setattr(aw, k, v)
        aw.UNSENT.clear()
    check(ver, "notifiers: by hand a problem is said (exit 1), not pushed or remembered: the scheduled job still "
               "pushes it once; a push in a run that no notifier got exits 1",
          rc_hand == 1 and "Sonarr: y" in out_hand and "last_error" not in hand_state and rc_job == 0
          and pushes[:1] == ["windarr: setup problem"] and rc_unsent == 1
          and out_unsent.splitlines()[-1].endswith("- windarr: a download won't be imported: Show S1E2 is for alice but...")
          and rc_cfg == 0 and pushes[1:] == ["windarr: config problem"] and cfg_notifiers == ["Ntfy"],
          f"{rc_hand} {hand_state} {rc_job} {pushes} {rc_unsent} {out_unsent[-300:]!r} {rc_cfg} {cfg_notifiers}")


def window_setup(aw, ver, name, free, queue, searched, eps_spec):
    vol = os.path.join(WORK, ver, name) + "/"
    os.makedirs(vol + "Series/S", exist_ok=True)
    now = time.time()
    eps = [{"id": i, "seasonNumber": 1, "episodeNumber": n, "monitored": mon, "hasFile": False,
            "airDateUtc": iso(now - 400 * 86400)} for i, n, mon in eps_spec]
    d = {"series": [{"id": 10, "tags": [1], "path": vol + "Series/S", "title": "S", "runtime": 50,
                     "qualityProfileId": 9, "tvdbId": 1000, "monitored": True, "seasons": []}],
         "tags": {"alice": 1}, "rtags": {}, "queue": queue, "rqueue": [], "movies": [], "requests": [],
         "roots": [{"path": vol + "Series", "freeSpace": free}], "played": {"alice": []}, "tv_requests": {},
         "_eps": {10: eps}, "_torrents": [], "deleted": [], "deleted_until": iso(now)}
    st = {"searched": {str(i): now for i in searched}, "deferred": []}
    return vol, d, st


def t_window(aw, ver):
    real_ismount = os.path.ismount
    os.path.ismount = lambda p: True
    try:
        # fix 3: oversized A (E1) is dropped; B (E2) fits again at the estimate and must be kept
        q = lambda qid, dl, ep, size: {"id": qid, "downloadId": dl, "seriesId": 10, "episodeId": ep, "size": size,
                                        "sizeleft": size, "title": dl, "outputPath": "/elsewhere/" + dl,
                                        "trackedDownloadState": "downloading", "protocol": "usenet"}
        vol, d, st = window_setup(aw, ver, "w3", 11.5e9, [q(1, "AAA", 101, 9e9), q(2, "BBB", 102, 3e9)],
                                  [101, 102], [(101, 1, True), (102, 2, True), (103, 3, True)])
        A = apis(aw, sonarr={("DELETE", "/queue/1"): None, ("DELETE", "/queue/2"): None,
                             ("PUT", "/episode/monitor"): None, ("POST", "/command"): None})
        cfg = {"volume": vol, "jellyfin_user": "alice", "seerr_id": 3}
        _, err, out = run_quiet(windowed(aw), A, d, st, False, "alice", cfg, set(), [], None)
        dels = {c[1]: c[2] for c in A["sonarr"].calls if c[0] == "DELETE"}
        searches = [c[3] for c in A["sonarr"].calls if c[0] == "POST"]
        check(ver, "window: oversized A blocklisted, fitting B kept, E2 not searched",
              err is None and dels.get("/queue/1", {}).get("blocklist") == "true" and "/queue/2" not in dels
              and not any(102 in (s.get("episodeIds") or []) for s in searches) and 103 in st["deferred"],
              f"err={err} deletes={dels} searches={searches} deferred={st['deferred']}\n{out}")

        # review finding 2: a pack (E2-E4) only partly fitting again is removed (not kept), and its
        # in-window episode E2 loses its "searched" mark so it gets searched again
        pk = lambda qid, ep: dict(q(qid, "PPP", ep, 9e9), trackedDownloadState="importPending", sizeleft=0)
        vol, d, st = window_setup(aw, ver, "w3p", 11.5e9, [q(1, "AAA", 101, 9e9), pk(2, 102), pk(3, 103), pk(4, 104)],
                                  [101, 102, 103, 104],
                                  [(101, 1, True), (102, 2, True), (103, 3, True), (104, 4, True)])
        A = apis(aw, sonarr={("DELETE", "/queue/1"): None, ("DELETE", "/queue/2"): None,
                             ("PUT", "/episode/monitor"): None, ("POST", "/command"): None})
        cfg = {"volume": vol, "jellyfin_user": "alice", "seerr_id": 3}
        _, err, out = run_quiet(windowed(aw), A, d, st, False, "alice", cfg, set(), [], None)
        dels = {c[1]: c[2] for c in A["sonarr"].calls if c[0] == "DELETE"}
        check(ver, "window: pack only partly back in the window is removed, its episode searched again",
              err is None and dels.get("/queue/1", {}).get("blocklist") == "true"
              and dels.get("/queue/2", {}).get("blocklist") == "false" and "102" not in st["searched"],
              f"err={err} deletes={dels} searched={sorted(st['searched'])}\n{out}")

        # review 3 finding 5: the same with P a young ghost: not removed yet, so E2 keeps its mark
        gk = lambda ep: dict(pk(0, ep), id="ghost:PPP", ghost=True, young=True)
        vol, d, st = window_setup(aw, ver, "w3g", 11.5e9, [q(1, "AAA", 101, 9e9), gk(102), gk(103), gk(104)],
                                  [101],
                                  [(101, 1, True), (102, 2, True), (103, 3, True), (104, 4, True)])
        A = apis(aw, sonarr={("DELETE", "/queue/1"): None, ("PUT", "/episode/monitor"): None,
                             ("POST", "/command"): None})
        cfg = {"volume": vol, "jellyfin_user": "alice", "seerr_id": 3}
        _, err, out = run_quiet(windowed(aw), A, d, st, False, "alice", cfg, set(), [], None)
        searches = [c[3] for c in A["sonarr"].calls if c[0] == "POST"]
        check(ver, "window: a young ghost pack that isn't removed yet: its episode isn't searched",
              err is None and not A["qbit"].calls and not any(102 in (x.get("episodeIds") or []) for x in searches),
              f"err={err} qbit={A['qbit'].calls} searches={searches}\n{out}")

        # a too-big ghost for E1 (B for E2 fits again and is kept): blocklisted by marking its grab
        # failed, removed; E1 searched by Sonarr (Redownload Failed on: no search of ours), by us
        # (setting off), or not at all when blocklisting failed (it would grab the same release);
        # a young one is left alone (no blocklist, no removal, no search)
        def err(code):
            def h(p, b, f):
                raise ApiErr(f"Sonarr call: HTTP {code}")
            return h
        on = {"autoRedownloadFailed": True, "autoRedownloadFailedFromInteractiveSearch": True}
        for i, (case, conf, failed, young, src, mon, want, age) in enumerate((
                ("Sonarr redownloads", on, None, False, None, True,
                 {"failed": 1, "qdel": 1, "search101": 0, "marked": 1}, 0),
                ("Sonarr doesn't redownload", {"autoRedownloadFailed": False}, None, False, None, True,
                 {"failed": 1, "qdel": 1, "search101": 1}, 0),
                ("interactive grab, Sonarr doesn't redownload those", dict(on, autoRedownloadFailedFromInteractiveSearch=False),
                 None, False, "InteractiveSearch", True, {"failed": 1, "qdel": 1, "search101": 1}, 0),
                ("episode not monitored yet (Sonarr's search skips it)", on, None, False, None, False,
                 {"failed": 1, "qdel": 1, "search101": 1}, 0),
                ("blocklisting fails for now: left for the next run", on, err(500), False, None, True,
                 {"failed": 1, "qdel": 0, "search101": 0, "marked": 0}, 0),
                ("blocklisting still fails a day after the grab: removed anyway", on, err(500), False, None, True,
                 {"failed": 1, "qdel": 1, "search101": 0, "marked": 1}, 2 * 86400),
                ("its grab is gone: removed, not searched", on, err(404), False, None, True,
                 {"failed": 1, "qdel": 1, "search101": 0, "marked": 1}, 0),
                ("Sonarr's settings unreadable: our search", err(500), None, False, None, True,
                 {"failed": 1, "qdel": 1, "search101": 1}, 0),
                ("young", on, None, True, None, True, {"failed": 0, "qdel": 0, "search101": 0}, 0))):
            gA = dict(q(0, "GGG", 101, 9e9), id="ghost:GGG", ghost=True, young=young, grabId=77, releaseSource=src,
                      grabbedAt=time.time() - age)
            vol, d, st = window_setup(aw, ver, f"w3t{i}", 11.5e9,
                                      [gA, q(2, "BBB", 102, 3e9)], [], [(101, 1, mon), (102, 2, True), (103, 3, True)])
            A = apis(aw, sonarr={("DELETE", "/queue/2"): None, ("PUT", "/episode/monitor"): None,
                                 ("POST", "/command"): None, ("POST", "/history/failed/77"): failed,
                                 ("GET", "/config/downloadclient"): conf},
                     qbit={("POST", "/torrents/delete"): None})
            cfg = {"volume": vol, "jellyfin_user": "alice", "seerr_id": 3}
            _, e, out = run_quiet(windowed(aw), A, d, st, False, "alice", cfg, set(), [], None)
            got = {"failed": sum(c[1] == "/history/failed/77" for c in A["sonarr"].calls),
                   "qdel": sum(c[1] == "/torrents/delete" for c in A["qbit"].calls),
                   "search101": sum(101 in ((c[3] or {}).get("episodeIds") or []) for c in A["sonarr"].calls
                                    if c[0] == "POST" and c[1] == "/command"),
                   "marked": int("101" in st["searched"])}
            ok = e is None and all(got[k] == v for k, v in want.items()) \
                and not any(c[1] == "/queue/2" for c in A["sonarr"].calls)
            check(ver, f"window: too-big ghost, {case}", ok, f"err={e} got={got} want={want}\n{out}")

        # fix 5: E2 leaves the window (unmonitored), then E1's search fails: E2 must stay deferred
        vol, d, st = window_setup(aw, ver, "w5", 8.0e9, [], [], [(101, 1, True), (102, 2, True)])

        def boom(p, b, f):
            raise ApiErr("Sonarr POST /command: HTTP 503")
        A = apis(aw, sonarr={("PUT", "/episode/monitor"): None, ("POST", "/command"): boom})
        cfg = {"volume": vol, "jellyfin_user": "alice", "seerr_id": 3}
        _, err, out = run_quiet(windowed(aw), A, d, st, False, "alice", cfg, set(), [], None)
        unmon = [c[3] for c in A["sonarr"].calls if c[0] == "PUT" and c[3].get("monitored") is False]
        check(ver, "window: a failing search after an unmonitor keeps the episode deferred",
              isinstance(err, RuntimeError) and unmon and 102 in st["deferred"],
              f"err={err!r} unmonitored={unmon} deferred={st['deferred']}")

        # fix 9: an unreadable volume stops the window before anything is judged
        vol, d, st = window_setup(aw, ver, "w9", 8.0e9, [], [], [(101, 1, True)])
        real_listdir = os.listdir

        def denied(p):
            if os.path.normpath(p) == os.path.normpath(vol):
                raise PermissionError(1, "Operation not permitted", p)
            return real_listdir(p)
        os.listdir = denied
        try:
            A = apis(aw, sonarr={("PUT", "/episode/monitor"): None, ("POST", "/command"): None})
            cfg = {"volume": vol, "jellyfin_user": "alice", "seerr_id": 3}
            _, err, out = run_quiet(windowed(aw), A, d, st, False, "alice", cfg, set(), [], None)
        finally:
            os.listdir = real_listdir
        check(ver, "window: unreadable volume raises before acting",
              isinstance(err, RuntimeError) and "can't read" in str(err) and not A["sonarr"].calls,
              f"err={err!r} calls={len(A['sonarr'].calls)}")
    finally:
        os.path.ismount = real_ismount


# ------------------------------------------------------------------ Jellyfin ids (fix 12)
def t_jf(aw, ver):
    def items(uid):
        def h(p, b, f):
            if uid == "old":
                raise ApiErr("Jellyfin GET /Users/old/Items: HTTP 404")
            return {"Items": [{"Path": "/Volumes/Alice/Series/S/e1.mkv"}]}
        return h
    A = apis(aw, sonarr={("GET", "/series"): [], ("GET", "/tag"): [{"label": "alice", "id": 1}],
                         ("GET", "/queue"): {"records": []}, ("GET", "/rootfolder"): []},
             radarr={("GET", "/queue"): {"records": []}, ("GET", "/movie"): [], ("GET", "/tag"): [],
                     ("GET", "/rootfolder"): []},
             seerr={("GET", "/request"): {"results": [], "pageInfo": {"results": 0}}},
             qbit={("GET", "/torrents/info"): []},
             jf={("GET", "/Users"): [{"Name": "alice", "Id": "new"}], ("GET", "/Users/old/Items"): items("old"),
                 ("GET", "/Users/new/Items"): items("new")})
    st = {"jf_uids": {"alice": "old"}}
    d, err, _ = run_quiet(gather, aw, A, st)
    check(ver, "gather: stale Jellyfin user id is refetched", err is None and st["jf_uids"]["alice"] == "new"
          and d["played"]["alice"], f"err={err!r}")
    check(ver, "gather: a user's data carries every user's Seerr requests (for Seerr's media rows)",
          err is None and "all_requests" in d, f"err={err!r} keys={sorted(d or {})}")


# ------------------------------------------------------------------ review 10 (2026-11-30)
def t_review10(aw, ver):
    if not hasattr(aw, "remonitor"):
        return check(ver, "review 10: re-monitoring, user names, Jellyfin name case", False, "not in this version")
    # re-monitoring: one gone episode fails a call for several (Sonarr monitors the rest, then
    # answers 500); by itself a gone one answers 404; another error is tried again next run
    monitored, exist = set(), {1, 2, 3}

    def put(p, b, f):
        ids = b["episodeIds"]
        if ids == [3]:
            raise ApiErr("sonarr PUT /episode/monitor: HTTP 500 b'database is locked'")
        if len(ids) == 1 and ids[0] not in exist:
            raise ApiErr("sonarr PUT /episode/monitor: HTTP 404 b''")
        monitored.update(i for i in ids if i in exist and i != 3)
        if any(i not in exist or i == 3 for i in ids):
            raise ApiErr("sonarr PUT /episode/monitor: HTTP 500 b'Expected query to return 3 rows'")
    A = apis(aw, sonarr={("PUT", "/episode/monitor"): put})
    retry, err, _ = run_quiet(aw.remonitor, A["sonarr"], [1, 2, 9])
    retry2, err2, _ = run_quiet(aw.remonitor, A["sonarr"], [2, 3])
    calls = len(A["sonarr"].calls)
    retry3, err3, _ = run_quiet(aw.remonitor, A["sonarr"], [1, 2])
    check(ver, "review 10: re-monitoring forgets gone episodes and tries ones Sonarr failed on again next run",
          err is None and retry == [] and err2 is None and retry2 == [3] and monitored == {1, 2}
          and err3 is None and retry3 == [] and len(A["sonarr"].calls) == calls + 1,
          f"retry={retry} {err!r} retry2={retry2} {err2!r} retry3={retry3} monitored={monitored}")

    # user names are lowercase letters, digits and -
    path = os.path.join(WORK, ver + "-review10.toml")
    user = ('[users.{0}]\nvolume = "/Volumes/{0}"\ndownloads = "/Volumes/{0}/Downloads"\njellyfin_user = "{0}"\n'
            'seerr_id = 1\n[seerr]\nsettings = "s.json"\n')
    errs = []
    for label in ("Alice", "al_ice"):
        with open(path, "w") as f:
            f.write(user.format(label))
        errs.append(run_quiet(aw.real_load_config, path)[1])
    check(ver, "review 10: a user name with capitals or _ is refused",
          all(isinstance(e, aw.ConfigError) and "lowercase" in str(e) for e in errs), f"{errs}")

    # Jellyfin user names ignore case: the config's alice is Jellyfin's Alice
    A = apis(aw, sonarr={("GET", "/series"): [], ("GET", "/tag"): [{"label": "alice", "id": 1}],
                         ("GET", "/queue"): {"records": []}, ("GET", "/rootfolder"): []},
             radarr={("GET", "/queue"): {"records": []}, ("GET", "/movie"): [], ("GET", "/tag"): [],
                     ("GET", "/rootfolder"): []},
             seerr={("GET", "/request"): {"results": [], "pageInfo": {"results": 0}}},
             qbit={("GET", "/torrents/info"): []},
             jf={("GET", "/Users"): [{"Name": "Alice", "Id": "u1"}],
                 ("GET", "/Users/u1/Items"): {"Items": [{"Path": "/Volumes/Alice/Series/S/e1.mkv"}]}})
    d, err, _ = run_quiet(gather, aw, A, {})
    check(ver, "review 10: a Jellyfin user name in another case is found", err is None and d and d["played"].get("alice"),
          f"err={err!r}")

    # a movie's release lookup (slow) waits until after every user's window; a new movie is planned
    # the run after, and while a lookup is due again the last one still plans it
    vol = os.path.join(WORK, ver, "lookups") + "/"
    os.makedirs(vol + "Movies", exist_ok=True)
    movie = {"id": 8, "title": "N", "year": 2026, "path": vol + "Movies/N", "tags": [5], "monitored": True,
             "hasFile": False, "isAvailable": True, "digitalRelease": iso(time.time() - 86400)}
    searches = []
    A = apis(aw, radarr={("GET", "/queue"): {"records": []}, ("GET", "/movie"): [movie],
                         ("GET", "/tag"): [{"label": "alice", "id": 5}],
                         ("GET", "/rootfolder"): [{"path": vol + "Movies", "freeSpace": 50e9}],
                         ("POST", "/command"): lambda p, b, f: searches.append(b)},
             seerr={("GET", "/request"): {"results": [], "pageInfo": {"results": 0}}},
             qbit={("GET", "/torrents/info"): []})
    A["sonarr"] = None
    cfg = {"volume": vol, "downloads": (vol + "Downloads/",), "jellyfin_user": "alice", "seerr_id": 3}
    saved_users, saved_shared = aw.USERS, aw.SHARED_VOLUME
    aw.USERS, aw.SHARED_VOLUME = {"alice": cfg}, None
    st, errs = {}, []

    def win():           # (no /release route: a lookup inside the window would fail it)
        jobs = []
        errs.append(run_quiet(windowed(aw), A, dict(d, _torrents=[]), st, False, "alice", cfg, set(), [], None, jobs)[1])
        return jobs
    try:
        d, err, _ = run_quiet(gather, aw, A, {})
        errs.append(err)
        jobs1 = win()
        A["radarr"].routes[("GET", "/release")] = [{"size": 5e9, "rejected": False}]
        errs.append(run_quiet(aw.movie_lookups, A, st, False, jobs1)[1])
        size = st.get("movie_lookup", {}).get("8", {}).get("size")
        del A["radarr"].routes[("GET", "/release")]
        jobs2 = win()
        searched = list(searches)
        st["movie_lookup"]["8"]["ts"] -= 86400        # a day later: due again
        jobs3 = win()
    finally:
        aw.USERS, aw.SHARED_VOLUME = saved_users, saved_shared
    check(ver, "review 10: a movie's release lookup waits until after the windows; it's planned the run after",
          errs == [None] * 5 and jobs1 == [("alice", movie)] and size == 5e9 and jobs2 == []
          and searched == [{"name": "MoviesSearch", "movieIds": [8]}] and jobs3 == [("alice", movie)]
          and searches == searched and "8" in st.get("movie_reserved", []),
          f"errs={errs} jobs={jobs1, jobs2, jobs3} size={size} searches={searches} reserved={st.get('movie_reserved')}")



# ------------------------------------------------------------------ review 11 (2026-11-30)
def t_review11(aw, ver):
    if not hasattr(aw, "series_path"):
        return check(ver, "review 11: second whole-repo review's fixes", False, "not in this version")
    now = time.time()

    # a stalled season pack shows in Sonarr's queue as a warning (qBittorrent stalledDL): removed
    # after PACK_STALL without progress; a queued one (waiting for a slot) waits
    def packs_run(status):
        st = {"packs": {"50:1": {"result": "grabbed", "dl": "DL1", "ts": now - 6 * 86400, "moved": now - 4 * 86400,
                                 "left": 5e9, "sid": 50, "title": "Show S01"}}}
        q = {"id": 77, "downloadId": "DL1", "sizeleft": 5e9, "status": status, "trackedDownloadState": "downloading"}
        A = apis(aw, sonarr={("DELETE", "/queue/77"): None})
        _, err, _ = run_quiet(aw.season_packs, A, st, False, "alice",
                              {"plans": [], "downloads": {"DL1": [q]}, "my_sids": {50}})
        return err, st["packs"]["50:1"].get("result"), [c[:2] for c in A["sonarr"].calls]
    err_w, res_w, calls_w = packs_run("warning")
    err_q, res_q, calls_q = packs_run("queued")
    check(ver, "review 11: a stalled season pack (a warning in Sonarr's queue) is removed; a queued one waits",
          err_w is None and res_w == "stalled" and calls_w == [("DELETE", "/queue/77")]
          and err_q is None and res_q == "grabbed" and calls_q == [],
          f"warning: {err_w!r} {res_w} {calls_w}; queued: {err_q!r} {res_q} {calls_q}")

    # qBittorrent 5 resumes with /torrents/start, 4 with /torrents/resume; a failed resume is logged
    # and tried again later, not the end of the user's window
    def resume(start_404):
        def start(p, b, f):
            if start_404:
                raise ApiErr("qbit POST /torrents/start: HTTP 404 b''")
        A = apis(aw, qbit={("POST", "/torrents/start"): start, ("POST", "/torrents/resume"): None})
        _, err, _ = run_quiet(A["clients"]["QBittorrent"].resume, "ABC")
        return err, [c[1] for c in A["qbit"].calls]
    e5, c5 = resume(False)
    e4, c4 = resume(True)

    def forbidden(p, b, f):
        raise ApiErr("qbit POST /torrents/start: HTTP 403 b'Forbidden'")
    A = apis(aw, qbit={("POST", "/torrents/start"): forbidden})
    t = {"hash": "H1", "state": "error", "content_path": "/Volumes/Alice/Downloads/x", "category": "tv",
         "amount_left": 1e9, "name": "x"}
    st = {}
    _, err, out = run_quiet(aw.resume_errored, A, {"_torrents": [t]}, st, "/Volumes/Alice/", 50e9, False, "alice", owners(aw, {"tv"}))
    check(ver, "review 11: resuming works on qBittorrent 5 and 4; a failed resume is logged, not fatal",
          e5 is None and c5 == ["/torrents/start"] and e4 is None and c4 == ["/torrents/start", "/torrents/resume"]
          and err is None and "H1" in st.get("resumed", {}) and "resuming it failed" in out,
          f"5: {e5!r} {c5}; 4: {e4!r} {c4}; failed: {err!r} {st}\n{out}")

    # --release: one episode that's gone doesn't keep the others held back
    exist = {1, 2}

    def put(p, b, f):
        ids = b["episodeIds"]
        if len(ids) == 1 and ids[0] not in exist:
            raise ApiErr("sonarr PUT /episode/monitor: HTTP 404 b''")
        if any(i not in exist for i in ids):
            raise ApiErr("sonarr PUT /episode/monitor: HTTP 500 b'Expected query to return 3 rows'")
    A = apis(aw, sonarr={("PUT", "/episode/monitor"): put})
    st = {"deferred": [1, 9], "paused_upgrades": [2], "fp": "x"}
    _, err, out = run_quiet(aw.release, A, st, False)
    check(ver, "review 11: --release with an episode that's gone releases the rest",
          err is None and st["deferred"] == [] and st["paused_upgrades"] == [],
          f"err={err!r} st={st}\n{out}")

    # a qBittorrent category without a folder of its own saves to one named after it, under the
    # default folder (and the download folder's, for unfinished torrents)
    prefs = {"auto_tmm_enabled": True, "save_path": "/Volumes/A/Downloads", "temp_path": "/Volumes/A/Incomplete",
             "temp_path_enabled": True}

    def cat_check(folders):
        A = apis(aw, qbit={("GET", "/app/preferences"): prefs,
                           ("GET", "/torrents/categories"): {"tv": {"savePath": "", "download_path": None}}})
        probs = {}
        _, err, _ = run_quiet(A["clients"]["QBittorrent"].check, "a", {"downloads": folders}, "tv", probs)
        return err, probs
    e1, p1 = cat_check(("/Volumes/A/Downloads/tv/", "/Volumes/A/Incomplete/tv/"))
    e2, p2 = cat_check(("/Volumes/A/Downloads/other/", "/Volumes/A/Incomplete/other/"))
    check(ver, "review 11: a qBittorrent category with no folder of its own uses one named after it",
          e1 is None and p1 == {} and e2 is None and list(p2) == ["qbit:tv"], f"{e1!r} {p1}; {e2!r} {p2}")

    # a Seerr request without timestamps (Seerr always sets them) isn't a crash
    d = {"series": [], "tags": {"alice": 1},
         "requests": [{"id": 5, "type": "tv", "status": 2, "media": {"tvdbId": 99},
                       "requestedBy": {"id": 1, "displayName": "x"}}]}
    _, err, _ = run_quiet(aw.handle_requests, apis(aw), d, {}, False, False)
    check(ver, "review 11: a Seerr request without timestamps doesn't stop the requests step", err is None, f"err={err!r}")

    # [window] season_pack_after_days: 0 never looks for packs (a grabbed one is still followed)
    path = os.path.join(WORK, ver + "-review11.toml")
    with open(path, "w") as f:
        f.write('[users.a]\nvolume = "/Volumes/A"\ndownloads = "/Volumes/A/Downloads"\njellyfin_user = "a"\n'
                'seerr_id = 1\n[seerr]\nsettings = "s.json"\n[window]\nseason_pack_after_days = -1\n')
    bad = run_quiet(aw.real_load_config, path)[1]
    it = {"in": True, "kind": "missing", "aired": True, "rank": 0, "e": {"id": 501, "seasonNumber": 1}}
    plan = {"s": {"id": 50, "title": "X"}, "items": [it]}
    looked = []
    saved_after = aw.PACK_AFTER
    try:
        for after in (0, 3 * 86400):
            aw.PACK_AFTER = after
            A = apis(aw, sonarr={("GET", "/release"): []})
            st = {"searched": {"501": now - 4 * 86400}}
            run_quiet(aw.season_packs, A, st, True, "alice",
                      {"plans": [plan], "downloads": {}, "my_sids": {50}, "capacity": 0, "wanted": [],
                       "allocate": lambda cap: None})
            looked.append([c[1] for c in A["sonarr"].calls])
    finally:
        aw.PACK_AFTER = saved_after
    check(ver, "review 11: season_pack_after_days is a setting; 0 never looks for a season pack",
          isinstance(bad, aw.ConfigError) and "season_pack_after_days" in str(bad) and "number" in str(bad)
          and looked[0] == [] and looked[1] == ["/release"], f"bad={bad!r} looked={looked}")



# ------------------------------------------------------------------ qBittorrent login (2026-11-30)
def t_qbit_login(aw, ver):
    if not hasattr(aw, "LoginFailed"):
        return check(ver, "qbit login: username and password", False, "not in this version")
    import http.server
    import threading
    import urllib.parse

    class Qbit(http.server.BaseHTTPRequestHandler):    # a qBittorrent Web UI that wants a login
        password, sessions, logins = "right", set(), []

        def log_message(self, *a):
            pass

        def reply(self, code, text, cookie=None):
            self.send_response(code)
            if cookie:
                self.send_header("Set-Cookie", f"SID={cookie}; HttpOnly; path=/")
            self.send_header("Content-Length", str(len(text)))
            self.end_headers()
            self.wfile.write(text.encode())

        def do_POST(self):
            form = urllib.parse.parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
            if self.path != "/api/v2/auth/login":
                return self.reply(404, "")
            Qbit.logins.append(form)
            if form.get("username") == ["u"] and form.get("password") == [Qbit.password]:
                sid = f"s{len(Qbit.logins)}"
                Qbit.sessions.add(sid)
                return self.reply(200, "Ok.", cookie=sid)
            self.reply(200, "Fails.")

        def do_GET(self):
            sid = (self.headers.get("Cookie") or "").removeprefix("SID=")
            if sid not in Qbit.sessions:
                return self.reply(403, "Forbidden")
            self.reply(200, "[]" if self.path.startswith("/api/v2/torrents/info") else "{}")

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Qbit)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    names = ("QBIT_URL", "QBIT_USERNAME", "QBIT_PASSWORD", "STATE_PATH")
    saved = {k: getattr(aw, k) for k in names}
    aw.QBIT_URL = f"http://127.0.0.1:{server.server_address[1]}"
    aw.STATE_PATH = os.path.join(WORK, ver + "-qbit", "state.json")
    marker = os.path.join(os.path.dirname(aw.STATE_PATH), "qbittorrent-login-failed")

    def run(password, steps):             # one windarr run: a new adapter
        aw.QBIT_USERNAME, aw.QBIT_PASSWORD = "u", password
        qb = aw.QBittorrent.create({})
        out = []
        for step in steps:
            try:
                out.append(step(qb))
            except Exception as e:
                out.append(e)
        return out

    def expire(qb):
        Qbit.sessions.clear()
        return "expired"
    try:
        good = run("right", [lambda qb: qb.torrents(), expire, lambda qb: qb.torrents()])
        logins_good = len(Qbit.logins)
        bad1 = run("wrong", [lambda qb: qb.torrents()])
        mode = oct(os.stat(marker).st_mode & 0o777) if os.path.exists(marker) else None
        probs = {}
        bad2 = run("wrong", [lambda qb: qb.torrents(), lambda qb: qb.check("a", {"downloads": ("/x/",)}, "tv", probs)])
        logins_bad = len(Qbit.logins)
        fixed = run("right", [lambda qb: qb.torrents()])
    finally:
        server.shutdown()
        for k, v in saved.items():
            setattr(aw, k, v)
    check(ver, "qbit login: logs in once, and again when the session expired",
          good == [[], "expired", []] and logins_good == 2, f"good={good} logins={logins_good}")
    check(ver, "qbit login: a refused login is tried once, remembered privately, and is a setup problem",
          isinstance(bad1[0], aw.LoginFailed) and isinstance(bad2[0], aw.LoginFailed) and logins_bad == 3
          and mode == "0o600" and list(probs) == ["qbit:login"] and "wrong" not in str(bad1[0]),
          f"bad1={bad1} bad2={bad2} logins={logins_bad} marker mode={mode} problems={probs}")
    check(ver, "qbit login: a changed password is tried again (and the failure forgotten)",
          fixed == [[]] and len(Qbit.logins) == 4 and not os.path.exists(marker),
          f"fixed={fixed} logins={len(Qbit.logins)} marker={os.path.exists(marker)}")
    path = os.path.join(WORK, ver + "-qbitlogin.toml")
    with open(path, "w") as f:
        f.write('[users.a]\nvolume = "/Volumes/A"\ndownloads = "/Volumes/A/Downloads"\njellyfin_user = "a"\n'
                'seerr_id = 1\n[seerr]\nsettings = "s.json"\n[clients.QBittorrent]\nusername = "u"\n')
    err = run_quiet(aw.real_load_config, path)[1]
    check(ver, "qbit login: a username without a password is refused", isinstance(err, aw.ConfigError)
          and "go together" in str(err), f"err={err!r}")



# ------------------------------------------------------------------ SIGTERM mid-run (2026-11-30)
def t_sigterm(aw, ver):
    if not hasattr(aw, "Stopped"):       # (without the handler, the signal would end the tests)
        return check(ver, "sigterm: a stopped run keeps what it did", False, "not in this version")
    import signal
    names = ("STATE_PATH", "load_state", "save_state", "load_config", "run")
    saved = {k: getattr(aw, k) for k in names}
    store = {}

    def run(args, st):
        st["deferred"] = [7]              # (the window writes these down before unmonitoring them)
        os.kill(os.getpid(), signal.SIGTERM)
        st["after"] = True                # never reached
    aw.STATE_PATH = os.path.join(WORK, ver + "-term", "state.json")
    aw.load_state, aw.save_state = (lambda *a: {}), (lambda st: store.update(st))
    aw.load_config, aw.run = (lambda p: None), run
    real_argv, real_term = sys.argv, signal.getsignal(signal.SIGTERM)
    try:
        sys.argv = ["windarr"]
        rc, err, out = run_quiet(aw.main)
    finally:
        sys.argv = real_argv
        signal.signal(signal.SIGTERM, real_term)
        for k, v in saved.items():
            setattr(aw, k, v)
    check(ver, "sigterm: a stopped run saves what it did so far, and exits 143",
          err is None and rc == 143 and store.get("deferred") == [7] and "after" not in store and "stopped" in out,
          f"rc={rc} err={err!r} store={store} out={out!r}")

    # by hand, an app that can't be reached is said right away (exit 1), and a dry run that finds a
    # setup problem prints it and exits 1 too
    names = ("STATE_PATH", "load_state", "save_state", "load_config", "run", "make_apis", "check_setup")
    saved = {k: getattr(aw, k) for k in names}
    aw.STATE_PATH = os.path.join(WORK, ver + "-byhand", "state.json")
    aw.load_state, aw.save_state, aw.load_config = (lambda *a: {}), (lambda st: None), (lambda p: None)
    results = []

    def down(args, st):
        raise aw.Outage("Sonarr unreachable: connection refused")
    real_run = aw.run
    real_argv = sys.argv
    try:
        for argv, run, make_apis, check_setup in (
                (["windarr", "--release"], down, None, None),
                (["windarr", "--dry-run"], real_run, lambda: {}, lambda A, st, dry, *a: {"seerr:search": "Seerr: search is on"})):
            sys.argv = argv
            aw.run = run
            if make_apis:
                aw.make_apis, aw.check_setup = make_apis, check_setup
            results.append(run_quiet(aw.main))
    finally:
        sys.argv = real_argv
        for k, v in saved.items():
            setattr(aw, k, v)
    (rc1, err1, out1), (rc2, err2, out2) = results
    check(ver, "by hand: an unreachable app is said right away (exit 1); a dry run's setup problem exits 1",
          err1 is None and rc1 == 1 and "unreachable" in out1 and err2 is None and rc2 == 1 and "setup problem" in out2,
          f"outage: {rc1} {err1!r} {out1!r}; setup: {rc2} {err2!r} {out2!r}")


# ------------------------------------------------------------------ free packs early (0.2.0)
def make_torrent(vol, name, files, linked, lib="Series/S"):
    """A finished torrent `name` under vol/Downloads/complete with `files` (5 kB each), the ones in
    `linked` hardlinked into vol/<lib>/. Returns (the torrent, its files as qBittorrent lists them,
    {file: library path})."""
    save = os.path.join(vol, "Downloads/complete")
    os.makedirs(os.path.join(save, name), exist_ok=True)
    os.makedirs(os.path.join(vol, lib), exist_ok=True)
    paths = {}
    for f in files:
        p = os.path.join(save, name, f)
        with open(p, "w") as fh:
            fh.write("x" * 5000)
        if f in linked:
            paths[f] = os.path.join(vol, lib, f)
            os.link(p, paths[f])
    h = (name.encode().hex().upper() * 40)[:40]
    t = {"hash": h.lower(), "content_path": os.path.join(save, name), "progress": 1, "state": "stalledUP",
         "completion_on": time.time() - 86400, "save_path": save, "name": name, "category": "tv-sonarr"}
    return t, [{"name": f"{name}/{f}", "priority": 1, "size": 5000} for f in files], paths


def t_free_early(aw, ver):
    if not hasattr(aw, "frees_space"):
        return check(ver, "free packs early: removed early, eviction skips files that free nothing", False,
                     "not in this version")
    saved = aw.FREE_PACKS_EARLY
    imported = {"records": [{"eventType": "downloadFolderImported", "date": iso(time.time() - 3600)}]}

    def cleanup(name, early, files, linked, lose, runs=2):
        """Run cleanup `runs` times on one torrent; before the last run, delete the library copies of `lose`."""
        aw.FREE_PACKS_EARLY = early
        vol = os.path.join(WORK, ver, "fe-" + name) + "/"
        t, tfiles, paths = make_torrent(vol, "Pack", files, linked)
        A = apis(aw, sonarr={("GET", "/history"): imported}, radarr={("GET", "/history"): imported},
                 qbit={("GET", "/torrents/files"): tfiles, ("POST", "/torrents/delete"): None})
        st, outs = {}, []
        for i in range(runs):
            if i == runs - 1:
                for f in lose:
                    os.remove(paths[f])
            d = {"queue": [], "rqueue": [], "_torrents": [dict(t)], "series": [], "movies": []}
            _, err, out = run_quiet(aw.cleanup_downloads, A, d, st, vol, False, "alice", owners(aw, {"tv-sonarr"}))
            outs.append(f"{err!r} {out}")
        deleted = any(c[1] == "/torrents/delete" for c in A["qbit"].calls)
        return deleted, st, "\n".join(outs)
    try:
        eps = ["e1.mkv", "e2.mkv", "e3.mkv"]
        d1, st1, o1 = cleanup("on", True, eps, eps, ["e1.mkv"])
        d2, _, o2 = cleanup("off", False, eps, eps, ["e1.mkv"])
        d3, _, o3 = cleanup("none-lost", True, eps, eps, [])
        check(ver, "free packs early: a pack goes once one of its episodes leaves the library; not when it's off",
              d1 and "stop seeding" in o1 and not d2 and not d3, f"on: {d1} {o1}\noff: {d2} {o2}\nnone lost: {d3} {o3}")
        d4, st4, o4 = cleanup("extra", True, ["movie.mkv", "extra.mkv"], ["movie.mkv"], [], runs=3)
        check(ver, "free packs early: a video that was never in the library (an extra) doesn't make it go",
              not d4 and list(st4.get("linked_seen", {}).values()) == [["Pack/movie.mkv"]], f"{d4} {st4}\n{o4}")

        # eviction: show A has E1-E8 on disk (2 GB each), E6-E8 hardlinked from a seeding pack, E5
        # from a single-episode torrent; show B is new and needs room
        def evict(name, early, down=False):
            aw.FREE_PACKS_EARLY = early
            vol = os.path.join(WORK, ver, "fe-w" + name) + "/"
            pack, pfiles, ppaths = make_torrent(vol, "APack", ["e6.mkv", "e7.mkv", "e8.mkv"],
                                                ["e6.mkv", "e7.mkv", "e8.mkv"], "Series/A")
            single, sfiles, spaths = make_torrent(vol, "AE5", ["e5.mkv"], ["e5.mkv"], "Series/A")
            lib = {**ppaths, **spaths}
            now = time.time()
            eps = {10: [], 11: []}
            for n in range(1, 9):
                path = lib.get(f"e{n}.mkv") or vol + f"Series/A/e{n}.mkv"
                if not os.path.exists(path):
                    with open(path, "w") as fh:
                        fh.write("x" * 5000)
                eps[10].append({"id": 100 + n, "seasonNumber": 1, "episodeNumber": n, "monitored": True,
                                "hasFile": True, "airDateUtc": iso(now - 400 * 86400),
                                "episodeFile": {"id": 900 + n, "path": path, "size": 2e9}})
            os.makedirs(vol + "Series/B", exist_ok=True)
            for n in range(1, 7):
                eps[11].append({"id": 200 + n, "seasonNumber": 1, "episodeNumber": n, "monitored": True,
                                "hasFile": False, "airDateUtc": iso(now - 400 * 86400)})
            series = [{"id": sid, "tags": [1], "path": vol + "Series/" + t, "title": t, "runtime": 50,
                       "qualityProfileId": 9, "tvdbId": sid, "monitored": True, "seasons": []}
                      for sid, t in ((10, "A"), (11, "B"))]
            d = {"series": series, "tags": {"alice": 1}, "rtags": {}, "queue": [], "rqueue": [], "movies": [],
                 "requests": [], "roots": [{"path": vol + "Series", "freeSpace": 4e9}], "played": {"alice": []},
                 "tv_requests": {}, "_eps": eps, "_torrents": None if down else [pack, single], "deleted": [],
                 "deleted_until": iso(now), "arr_owners": aw.arr_owners({"arr_categories": ["tv-sonarr"]})}
            st = {"searched": {}, "deferred": []}
            by_hash = {pack["hash"]: pfiles, single["hash"]: sfiles}
            routes = {("PUT", "/episode/monitor"): None, ("POST", "/command"): None, ("GET", "/history"): imported}
            routes.update({("DELETE", f"/episodefile/{900 + n}"): None for n in range(1, 9)})
            A = apis(aw, sonarr=routes, radarr={("GET", "/history"): imported},
                     qbit={("GET", "/torrents/files"): lambda p, b, f: by_hash[p["hash"]],
                           ("POST", "/torrents/delete"): None})
            cfg = {"volume": vol, "jellyfin_user": "alice", "seerr_id": 3}
            _, err, out = run_quiet(windowed(aw), A, d, st, False, "alice", cfg, set(), [], None)
            return err, sorted(int(c[1].rsplit("/", 1)[1]) - 900 for c in A["sonarr"].calls if c[0] == "DELETE"), out
        e1, del_off, o1 = evict("off", False)
        e2, del_on, o2 = evict("on", True)
        # off: E6-E8 free nothing (the pack seeds on): planned as taken, never deleted; E5's torrent
        # goes with it. On: the pack goes once one of them leaves the library
        check(ver, "free packs early: files whose deletion frees nothing are kept and planned as taken (off)",
              e1 is None and del_off == [5] and e2 is None and del_on == [5, 6, 7, 8],
              f"off: {e1!r} deleted A E{del_off}\n{o1}\non: {e2!r} deleted A E{del_on}\n{o2}")
        # qBittorrent unreachable: which files a torrent holds can't be told. The window still runs,
        # and deletes none of them this run
        e3, del_down, o3 = evict("down", True, down=True)
        check(ver, "free packs early: qBittorrent unreachable: the window runs, no hardlinked file is deleted",
              e3 is None and del_down == [], f"{e3!r} deleted A E{del_down}\n{o3}")

        path = os.path.join(WORK, ver + "-free-early.toml")
        with open(path, "w") as f:
            f.write('[users.a]\nvolume = "/Volumes/A"\ndownloads = "/Volumes/A/Downloads"\njellyfin_user = "a"\n'
                    'seerr_id = 1\n[seerr]\nsettings = "s.json"\n[window]\nfree_packs_early = "yes"\n')
        bad = run_quiet(aw.real_load_config, path)[1]
        check(ver, "free packs early: [window] free_packs_early must be true or false",
              isinstance(bad, aw.ConfigError) and "free_packs_early must be true or false" in str(bad), f"{bad!r}")
    finally:
        aw.FREE_PACKS_EARLY = saved


# ------------------------------------------------------------------ whole season packs (0.2.0)
def t_whole(aw, ver):
    if not hasattr(aw, "whole_units"):
        return check(ver, "whole seasons: a season only found as a pack is one item", False, "not in this version")
    now = time.time()
    sids = [100 + n for n in range(1, 13)]           # show S: season 1, E1-E12, ~1.4 GB/ep estimated

    def env(name, free, *, s_files=None, b_missing=False, queue=(), whole=None, packs=None, releases=(),
            played=False, searched=True, s_have=None, played_n=0, s2=False):
        """Show S (id 10) and show B (id 11, E1-E8 on disk, 2 GB each; or E1-E6 missing, ~3 GB each).
        s_files: size of S's episode files on disk (None: S is missing), for the episodes in s_have
        (all by default); played: all of them watched, played_n: the first n. s2: S also has a
        season 2 (E1-E3, ids 151-153, missing). Returns what run() needs."""
        vol = os.path.join(WORK, ver, "ws-" + name) + "/"
        eps = {10: [], 11: []}
        for n in range(1, 13):
            e = {"id": 100 + n, "seasonNumber": 1, "episodeNumber": n, "monitored": True, "hasFile": False,
                 "airDateUtc": iso(now - 400 * 86400)}
            if s_files and (s_have is None or n in s_have):
                path = vol + f"Series/S/s{n}.mkv"
                os.makedirs(os.path.dirname(path), exist_ok=True)
                open(path, "w").close()
                e.update(hasFile=True, episodeFile={"id": 800 + n, "path": path, "size": s_files})
            eps[10].append(e)
        for n in range(1, 4) if s2 else ():
            eps[10].append({"id": 150 + n, "seasonNumber": 2, "episodeNumber": n, "monitored": True,
                            "hasFile": False, "airDateUtc": iso(now - 300 * 86400)})
        os.makedirs(vol + "Series/S", exist_ok=True)
        os.makedirs(vol + "Series/B", exist_ok=True)
        for n in range(1, 7 if b_missing else 9):
            e = {"id": 200 + n, "seasonNumber": 1, "episodeNumber": n, "monitored": True, "hasFile": False,
                 "airDateUtc": iso(now - 400 * 86400)}
            if not b_missing:
                path = vol + f"Series/B/b{n}.mkv"
                open(path, "w").close()
                e.update(hasFile=True, episodeFile={"id": 900 + n, "path": path, "size": 2e9})
            eps[11].append(e)
        series = [{"id": 10, "tags": [1], "path": vol + "Series/S", "title": "S", "runtime": 24, "qualityProfileId": 9,
                   "tvdbId": 10, "monitored": True, "seasons": []},
                  {"id": 11, "tags": [1], "path": vol + "Series/B", "title": "B", "runtime": 50, "qualityProfileId": 9,
                   "tvdbId": 11, "monitored": True, "seasons": []}]
        d = {"series": series, "tags": {"alice": 1}, "rtags": {}, "queue": list(queue), "rqueue": [], "movies": [],
             "requests": [], "roots": [{"path": vol + "Series", "freeSpace": free}],
             "played": {"alice": [e["episodeFile"]["path"] for e in eps[10] if e.get("hasFile")
                                  and (played or e["episodeNumber"] <= played_n)]},
             "tv_requests": {}, "_eps": eps, "_torrents": [], "deleted": [], "deleted_until": iso(now)}
        st = {"searched": {str(i): now - 4 * 86400 for i in sids} if searched and not s_files else {}, "deferred": []}
        if whole is not None:
            st["whole_seasons"] = whole
        if packs is not None:
            st["packs"] = packs
        routes = {("PUT", "/episode/monitor"): None, ("POST", "/command"): None, ("GET", "/release"): list(releases),
                  ("POST", "/release"): None, ("GET", "/history/series"): []}
        routes.update({("DELETE", f"/episodefile/{x}"): None for x in list(range(801, 813)) + list(range(901, 909))})
        A = apis(aw, sonarr=routes)
        cfg = {"volume": vol, "jellyfin_user": "alice", "seerr_id": 3}
        return A, d, st, cfg

    def run(A, d, st, cfg, packs_step=True):
        sent, jobs, report = [], [], []
        aw.notify = lambda title, body, urgent=False: sent.append(body)
        _, err, out = run_quiet(windowed(aw), A, d, st, False, "alice", cfg, set(), report, jobs, None)
        if err is None and packs_step:
            for label, ctx in jobs:
                _, err, o = run_quiet(aw.season_packs, A, st, False, label, ctx)
                out += o
        out += run_quiet(aw.print_report, report)[2] if report else ""
        calls = A["sonarr"].calls
        info = {"err": err, "sent": sent, "out": out,
                "deleted": sorted(int(c[1].rsplit("/", 1)[1]) for c in calls if c[0] == "DELETE"),
                "lookups": sum(c[:2] == ("GET", "/release") for c in calls),
                "grabs": [c[3]["guid"] for c in calls if c[:2] == ("POST", "/release")],
                "searched_eps": {i for c in calls if c[:2] == ("POST", "/command") for i in (c[3] or {}).get("episodeIds") or []},
                "unmonitored": {i for c in calls if c[:2] == ("PUT", "/episode/monitor") and not c[3]["monitored"]
                                for i in c[3]["episodeIds"]}}
        return info

    rel = lambda guid, size: {"guid": guid, "indexerId": 1, "title": f"S.S01.{guid}", "size": size, "fullSeason": True,
                              "rejections": ["Not all episodes in the season are monitored"], "seeders": 5}
    saved = (aw.WHOLE_SEASON_PACKS, aw.WHOLE_SEASON_ALERT)
    try:
        # free 10 GB: 21 GB usable. An 18 GB pack doesn't fit after B's next 3 (6 GB): reserved, no
        # push, nothing of B deleted for it; S's E4-E12 unmonitored, none of S searched one by one
        A, d, st, cfg = env("reserve", 10e9, releases=[rel("big", 30e9), rel("p18", 18e9)])
        r1 = run(A, d, st, cfg)
        rec = st.get("whole_seasons", {}).get("10:1", {})
        A2 = apis(aw, sonarr=A["sonarr"].routes)
        r2 = run(A2, d, st, cfg)
        check(ver, "whole seasons: a pack that doesn't fit now is reserved (the preferred one that fits the whole space)",
              r1["err"] is None and rec.get("size") == 18e9 and not rec.get("grabbed") and not r1["grabs"]
              and not r1["sent"] and r2["err"] is None and not r2["deleted"] and r2["lookups"] == 0
              and set(sids[3:]) <= r1["unmonitored"] | r2["unmonitored"] and not (set(sids) & r2["searched_eps"])
              and "S1 whole season (18.0 GB): waiting for room" in r2["out"] and "does not fit" in r2["out"],
              f"1: {r1['err']!r} rec={rec} grabs={r1['grabs']} sent={r1['sent']}\n{r1['out']}\n"
              f"2: {r2['err']!r} deleted={r2['deleted']} unmon={sorted(r2['unmonitored'])} searched={r2['searched_eps']}\n{r2['out']}")

        # free 40 GB: it fits now and the space is there: grabbed right away
        A, d, st, cfg = env("grab", 40e9, releases=[rel("p15", 15e9)])
        r = run(A, d, st, cfg)
        rec = st.get("whole_seasons", {}).get("10:1", {})
        check(ver, "whole seasons: a pack that fits now is grabbed right away, the season kept whole",
              r["err"] is None and r["grabs"] == ["p15"] and rec.get("grabbed") and st["packs"]["10:1"]["result"] == "grabbed",
              f"{r['err']!r} grabs={r['grabs']} rec={rec}\n{r['out']}")

        # bigger than the whole space, or no usable pack: one push, nothing reserved
        A, d, st, cfg = env("toobig", 10e9, releases=[rel("big", 30e9)])
        r = run(A, d, st, cfg)
        A, d, st2, cfg = env("none", 10e9, releases=[])
        r2 = run(A, d, st2, cfg)
        check(ver, "whole seasons: a pack bigger than the whole space, or none usable: a push, nothing reserved",
              r["err"] is None and len(r["sent"]) == 1 and "bigger than all of alice's space" in r["sent"][0]
              and not st.get("whole_seasons") and r2["err"] is None and len(r2["sent"]) == 1
              and "no usable season pack" in r2["sent"][0] and not st2.get("whole_seasons"),
              f"{r['err']!r} {r['sent']} {st.get('whole_seasons')}; {r2['err']!r} {r2['sent']}")

        # reserved before, in the window now (21 GB usable: B's next 3 + 15 GB), 10 GB free: B's
        # files past the window make room, no lookup yet; 40 GB free: looked up and grabbed
        waiting = lambda: {"10:1": {"since": now - 86400, "size": 15e9, "reserved": True}}
        A, d, st, cfg = env("room", 10e9, whole=waiting())
        r = run(A, d, st, cfg)
        A, d, st2, cfg = env("room2", 40e9, whole=waiting(), releases=[rel("p15", 15e9)])
        r2 = run(A, d, st2, cfg)
        check(ver, "whole seasons: in the window, files past it make room; grabbed once the space is free",
              r["err"] is None and r["deleted"] == [905, 906, 907, 908] and r["lookups"] == 0
              and r2["err"] is None and r2["grabs"] == ["p15"] and st2["whole_seasons"]["10:1"].get("grabbed"),
              f"{r['err']!r} deleted={r['deleted']} lookups={r['lookups']}\n{r['out']}\n{r2['err']!r} {r2['grabs']}\n{r2['out']}")

        # waited 15 days without room: one push, once; whole_season_alert_days 0: none
        stale = lambda: {"10:1": {"since": now - 15 * 86400, "size": 18e9}}
        A, d, st, cfg = env("alert", 10e9, whole=stale())
        r = run(A, d, st, cfg)
        r2 = run(apis(aw, sonarr=A["sonarr"].routes), d, st, cfg)
        aw.WHOLE_SEASON_ALERT = 0
        A, d, st3, cfg = env("alert0", 10e9, whole=stale())
        r3 = run(A, d, st3, cfg)
        aw.WHOLE_SEASON_ALERT = saved[1]
        check(ver, "whole seasons: one push after waiting whole_season_alert_days, none when it's 0",
              r["err"] is None and len(r["sent"]) == 1 and "waited 15 days" in r["sent"][0] and not r2["sent"]
              and r3["err"] is None and not r3["sent"], f"{r['sent']} {r2['sent']} {r3['sent']}\n{r['out']}")

        # on disk (grabbed): none of it is deleted to make room for B, which needs it; with the
        # setting off, S's episodes past the window go
        def ondisk(name):
            return env(name, 1e9, s_files=1.5e9, b_missing=True, whole={"10:1": {"since": now, "size": 0, "grabbed": now}})
        A, d, st, cfg = ondisk("disk")
        r = run(A, d, st, cfg)
        aw.WHOLE_SEASON_PACKS = False
        A, d, st2, cfg = ondisk("disk-off")
        r2 = run(A, d, st2, cfg)
        aw.WHOLE_SEASON_PACKS = saved[0]
        check(ver, "whole seasons: on disk, nothing of it is deleted to make room, and its room is taken first "
              "(setting off: it is deleted)",
              r["err"] is None and not r["deleted"] and "S1 whole season (18.0 GB): on disk" in r["out"]
              and not (r["searched_eps"] & set(range(201, 207)))
              and r2["err"] is None and r2["deleted"] and min(r2["deleted"]) > 803,
              f"on: {r['err']!r} {r['deleted']}\n{r['out']}\noff: {r2['err']!r} {r2['deleted']}")

        # a single release turns up while it waits: back to episode by episode, with fresh searches;
        # a season pack turns up (by hand): that's its pack
        single = {"id": 1, "downloadId": "ONE", "seriesId": 10, "episodeId": 101, "seasonNumber": 1, "size": 1e9,
                  "sizeleft": 1e9, "title": "S.S01E01", "trackedDownloadState": "downloading", "protocol": "usenet",
                  "outputPath": "/elsewhere/ONE"}
        A, d, st, cfg = env("single", 10e9, whole=waiting(), queue=[single])
        r = run(A, d, st, cfg, packs_step=False)
        pack = [dict(single, id=10 + i, downloadId="PACK", episodeId=100 + i, size=15e9, sizeleft=15e9) for i in range(1, 13)]
        A, d, st2, cfg = env("byhand", 40e9, whole=waiting(), queue=pack)
        r2 = run(A, d, st2, cfg, packs_step=False)
        A, d, st3, cfg = env("batch", 10e9, whole=waiting(), queue=pack[:3])     # E1-E3 in one release
        r3 = run(A, d, st3, cfg, packs_step=False)
        check(ver, "whole seasons: a single release while it waits turns it back; a pack by hand is its pack",
              r["err"] is None and "10:1" not in st["whole_seasons"] and "turned up" in r["out"]
              and r3["err"] is None and "10:1" not in st3["whole_seasons"]
              and {102, 103} <= r["searched_eps"] and r2["err"] is None and st2["whole_seasons"]["10:1"].get("grabbed")
              and not r2["deleted"],
              f"{r['err']!r} {st.get('whole_seasons')} searched={sorted(st['searched'])}\n{r['out']}\n"
              f"{r2['err']!r} {st2.get('whole_seasons')}\n{r2['out']}\nbatch: {r3['err']!r} {st3.get('whole_seasons')}\n{r3['out']}")

        # E11-E12 of a grabbed season left (E1-E10 watched): season 2 joins as usual
        A, d, st, cfg = env("next", 40e9, s_files=1.5e9, played_n=10, s2=True,
                            whole={"10:1": {"since": now, "size": 0, "grabbed": now}})
        r = run(A, d, st, cfg, packs_step=False)
        check(ver, "whole seasons: the next season joins while a grabbed one is being watched",
              r["err"] is None and 151 in r["searched_eps"], f"{r['err']!r} searched={sorted(r['searched_eps'])}\n{r['out']}")

        # room for the pack, but a download on its way takes most of the free space: no grab yet
        upgrade = {"id": 3, "downloadId": "UP", "seriesId": 11, "episodeId": 201, "seasonNumber": 1, "size": 30e9,
                   "sizeleft": 30e9, "title": "B.S01E01.2160p", "trackedDownloadState": "downloading",
                   "protocol": "usenet", "outputPath": "/elsewhere/UP"}
        A, d, st, cfg = env("coming", 40e9, whole=waiting(), queue=[upgrade], releases=[rel("p15", 15e9)])
        r = run(A, d, st, cfg)
        check(ver, "whole seasons: the pack waits while other downloads on their way take the free space",
              r["err"] is None and not r["grabs"] and r["lookups"] == 0, f"{r['err']!r} {r['grabs']}\n{r['out']}")

        # a single release downloaded and imported between two runs turns it back too
        A, d, st, cfg = env("arrived", 10e9, s_files=1.5e9, s_have={1},
                            whole={"10:1": {"since": now, "size": 15e9, "missing": sids}})
        r = run(A, d, st, cfg, packs_step=False)
        check(ver, "whole seasons: an episode on disk since the last run (a single release) turns it back",
              r["err"] is None and "10:1" not in st["whole_seasons"] and "turned up" in r["out"],
              f"{r['err']!r} {st.get('whole_seasons')}\n{r['out']}")

        # watched: it ends; a pack grabbed before whole seasons existed becomes one (migration)
        A, d, st, cfg = env("watched", 10e9, s_files=1.5e9, played=True, whole={"10:1": {"since": now, "size": 0, "grabbed": now}})
        r = run(A, d, st, cfg, packs_step=False)
        A, d, st2, cfg = env("migrate", 1e9, s_files=1.5e9, b_missing=True,
                             packs={"10:1": {"result": "grabbed", "dl": "X", "ts": now - 86400, "sid": 10, "title": "x"}})
        r2 = run(A, d, st2, cfg, packs_step=False)
        A, d, st3, cfg = env("migrate-done", 1e9, s_files=1.5e9, b_missing=True,
                             packs={"10:1": {"result": "done", "ts": now - 86400}})   # (or removed by hand)
        r3 = run(A, d, st3, cfg, packs_step=False)
        check(ver, "whole seasons: watched, it ends; a pack windarr is still following becomes a whole season",
              r["err"] is None and not st["whole_seasons"] and r2["err"] is None
              and st2["whole_seasons"].get("10:1", {}).get("grabbed") and not r2["deleted"]
              and r3["err"] is None and not st3["whole_seasons"],
              f"{r['err']!r} {st.get('whole_seasons')}; {r2['err']!r} {st2.get('whole_seasons')} {r2['deleted']}; "
              f"{st3.get('whole_seasons')}")

        # imported a moment ago (its packs entry still says grabbed): nothing reserved on top of its
        # files, so nothing of B is deleted; grabbed but not in the queue yet: its size is reserved
        A, d, st, cfg = env("imported", 1e9, s_files=1.5e9, whole={"10:1": {"since": now, "size": 15e9, "grabbed": now}},
                            packs={"10:1": {"result": "grabbed", "dl": "X", "ts": now - 600, "sid": 10, "title": "x"}})
        r = run(A, d, st, cfg, packs_step=False)
        A, d, st2, cfg = env("pending", 10e9, whole={"10:1": {"since": now, "size": 15e9, "grabbed": now}},
                             packs={"10:1": {"result": "grabbed", "ts": now - 60, "sid": 10, "title": "x"}})
        r2 = run(A, d, st2, cfg, packs_step=False)
        check(ver, "whole seasons: just imported, nothing more is reserved; grabbed and not queued yet, its size is",
              r["err"] is None and not r["deleted"] and r2["err"] is None and r2["deleted"] == [905, 906, 907, 908]
              and "S1 whole season (15.0 GB): downloading" in r2["out"],
              f"{r['err']!r} {r['deleted']}\n{r['out']}\n{r2['err']!r} {r2['deleted']}\n{r2['out']}")

        # a grabbed pack that stalls: removed, and the season waits for another one
        st = {"packs": {"10:1": {"result": "grabbed", "dl": "DL1", "ts": now - 6 * 86400, "moved": now - 4 * 86400,
                                 "left": 5e9, "sid": 10, "title": "S.S01"}},
              "whole_seasons": {"10:1": {"since": now - 6 * 86400, "size": 15e9, "grabbed": now - 6 * 86400}}}
        q = {"id": 77, "downloadId": "DL1", "sizeleft": 5e9, "status": "warning", "trackedDownloadState": "downloading"}
        A = apis(aw, sonarr={("DELETE", "/queue/77"): None})
        _, err, _ = run_quiet(aw.season_packs, A, st, False, "alice", {"plans": [], "downloads": {"DL1": [q]}, "my_sids": {10}})
        check(ver, "whole seasons: its pack stalls: removed, the season waits for another",
              err is None and st["packs"]["10:1"]["result"] == "stalled" and not st["whole_seasons"]["10:1"]["grabbed"]
              and st["whole_seasons"]["10:1"]["since"] > now - 60,
              f"{err!r} {st}")

        # the setting off: the 0.1 fallback measures room at S's own place, so the same 18 GB pack
        # that waits above (after B's next 3) is grabbed right away, pushing B's episodes out
        aw.WHOLE_SEASON_PACKS = False
        A, d, st, cfg = env("off", 10e9, releases=[rel("p18", 18e9)])
        r = run(A, d, st, cfg)
        aw.WHOLE_SEASON_PACKS = saved[0]
        check(ver, "whole seasons: off, the pack is measured at the show's own place, as before",
              r["err"] is None and not st.get("whole_seasons") and r["grabs"] == ["p18"],
              f"{r['err']!r} {st.get('whole_seasons')} {r['grabs']}\n{r['out']}")

        # config
        path = os.path.join(WORK, ver + "-whole.toml")
        errs = []
        for line in ('whole_season_packs = 1', 'whole_season_alert_days = -1'):
            with open(path, "w") as f:
                f.write('[users.a]\nvolume = "/Volumes/A"\ndownloads = "/Volumes/A/Downloads"\njellyfin_user = "a"\n'
                        f'seerr_id = 1\n[seerr]\nsettings = "s.json"\n[window]\n{line}\n')
            errs.append(run_quiet(aw.real_load_config, path)[1])
        check(ver, "whole seasons: whole_season_packs must be true or false, whole_season_alert_days a number >= 0",
              isinstance(errs[0], aw.ConfigError) and "whole_season_packs must be true or false" in str(errs[0])
              and isinstance(errs[1], aw.ConfigError) and "whole_season_alert_days" in str(errs[1]), f"{errs}")
    finally:
        aw.WHOLE_SEASON_PACKS, aw.WHOLE_SEASON_ALERT = saved
        aw.notify = lambda title, body, urgent=False: None


# ------------------------------------------------------------------ bad torrents: fakes, stalls (0.3.0)
def t_bad(aw, ver):
    if not hasattr(aw, "bad_torrents"):
        return check(ver, "bad torrents: fakes and stalled torrents are removed and blocklisted", False,
                     "not in this version")
    saved = (aw.BLOCK_FAKES, aw.STALL, aw.FAKE_EXT)
    vol = os.path.join(WORK, ver, "bad") + "/"
    now = time.time()
    pushes = []
    aw.notify = lambda title, body, urgent=False: pushes.append((title, body))

    def H(n):
        return (f"{n:02d}" * 20).upper()

    def tor(n, state="downloading", progress=0.5, left=5e8):
        return {"hash": H(n).lower(), "name": f"T{n}", "state": state, "progress": progress, "amount_left": left,
                "content_path": vol + f"Downloads/T{n}", "save_path": vol + "Downloads"}

    def sq(qid, n, ep, **kw):
        return dict({"id": qid, "downloadId": H(n), "seriesId": 10, "episodeId": ep, "title": f"Show.S01E{ep - 100:02d}",
                     "protocol": "torrent", "indexer": "LimeTorrents (Prowlarr)"}, **kw)

    def env(torrents, files, queue=(), rqueue=(), st=None, files_fail=False):
        eps = [{"id": 100 + n, "seasonNumber": 1, "episodeNumber": n, "monitored": True, "hasFile": False}
               for n in range(1, 5)]
        d = {"series": [{"id": 10, "title": "Show", "path": vol + "Series/Show"}],
             "movies": [{"id": 5, "title": "Film", "year": 2026}], "queue": list(queue), "rqueue": list(rqueue),
             "_torrents": list(torrents), "_eps": {10: eps}}

        def tfiles(p, b, f):
            if files_fail:
                raise ApiErr("qBittorrent GET /torrents/files: HTTP 500")
            return files[p["hash"].upper()]
        sonarr = {("DELETE", f"/queue/{q['id']}"): None for q in queue}
        sonarr.update({("POST", "/history/failed/77"): None,
                       ("GET", "/config/downloadclient"): {"autoRedownloadFailed": True}})
        A = apis(aw, sonarr=sonarr, radarr={("DELETE", f"/queue/{q['id']}"): None for q in rqueue},
                 qbit={("GET", "/torrents/files"): tfiles, ("POST", "/torrents/delete"): None})
        return A, d, ({} if st is None else st)

    def run(A, d, st, dry=False):
        if hasattr(aw, "client_stalled"):   # (run(): the client's scan, once; bad_torrents reads it)
            for k in ("_stall_stuck", "_progress"):
                d.pop(k, None)
            run_quiet(aw.client_stalled, A, d, st, dry)
            d.setdefault("_stall_stuck", False)
            d.setdefault("_progress", {})
        res, err, out = run_quiet(aw.bad_torrents, A, d, st, dry, "alice", {10}, {5})
        dels = {c[1]: c[2] for c in A["sonarr"].calls if c[0] == "DELETE"}
        return res, err, out, dels

    def stalled(st, n, hours):
        st["torrent_progress"][H(n)]["moved"] = now - hours * 3600

    exe = [{"name": "Show.S01E01.1080p.mkv.exe", "size": 2e6}]
    good = [{"name": "x/Show.S01E03.mkv", "size": 1e9}, {"name": "x/Show.S01E03.nfo", "size": 1e3},
            {"name": "x/Sample/sample.mkv", "size": 1e7}]
    try:
        aw.BLOCK_FAKES, aw.STALL = True, 24 * 3600
        # an executable: removed through Sonarr's queue, blocklisted, no search by Sonarr (ours runs:
        # its "searched" mark is cleared); counted for the push rule, no push for one
        A, d, st = env([tor(1)], {H(1): exe}, [sq(1, 1, 101)], st={"searched": {"101": now}})
        res, err, out, dels = run(A, d, st)
        p = dels.get("/queue/1") or {}
        check(ver, "bad torrents: an .exe fake is removed through Sonarr's queue and blocklisted; its episode gets "
              "searched again; no push for one",
              err is None and res is True and p.get("blocklist") == "true" and p.get("removeFromClient") == "true"
              and p.get("skipRedownload") == "true" and "101" not in st["searched"] and not d["queue"]
              and len(st["fakes"]["ep:101"]) == 1 and not pushes and "fake" in out,
              f"{err!r} res={res} dels={dels} st={st} pushes={pushes}\n{out}")

        # a password .txt, an .nfo and a cover: no video at all
        A, d, st = env([tor(2)], {H(2): [{"name": "x/password.txt", "size": 10}, {"name": "x/Show.S01E02.nfo",
                                          "size": 1e3}, {"name": "x/cover.jpg", "size": 1e5}]}, [sq(2, 2, 102)])
        res, err, out, dels = run(A, d, st)
        check(ver, "bad torrents: a torrent with no video file (a password .txt) is a fake",
              err is None and res and "/queue/2" in dels and "no video file" in out, f"{err!r} {dels}\n{out}")
        # a scene release packed as .rar/.r00: an unpacker may extract it, so it's kept
        A, d, st = env([tor(2)], {H(2): [{"name": "x/show.s01e02.rar", "size": 5e8}, {"name": "x/show.s01e02.r00",
                                          "size": 5e8}, {"name": "x/show.s01e02.nfo", "size": 1e3}]}, [sq(2, 2, 102)])
        res, err, out, dels = run(A, d, st)
        check(ver, "bad torrents: a release packed as .rar/.r00 isn't a fake (an unpacker may extract it)",
              err is None and not res and not dels, f"{err!r} {dels}\n{out}")

        # a real release (a video, an .nfo, a sample) and an ISO: kept; once judged fine, its files
        # aren't fetched again
        A, d, st = env([tor(3), tor(4)], {H(3): good, H(4): [{"name": "Film.iso", "size": 4e10}]},
                       [sq(3, 3, 103), sq(4, 4, 104)])
        res, err, out, dels = run(A, d, st)
        n1 = sum(c[1] == "/torrents/files" for c in A["qbit"].calls)
        A2, d2, _ = env([tor(3), tor(4)], {H(3): good, H(4): []}, [sq(3, 3, 103), sq(4, 4, 104)])
        run(A2, d2, st)
        n2 = sum(c[1] == "/torrents/files" for c in A2["qbit"].calls)
        check(ver, "bad torrents: a real release and an ISO are kept; files already judged fine aren't fetched again",
              err is None and not res and not dels and n1 == 2 and n2 == 0 and set(st["fakes_checked"]) == {H(3), H(4)},
              f"{err!r} res={res} dels={dels} calls {n1} then {n2}\n{out}")

        # a magnet still fetching its file list: not judged as a fake (not remembered as fine either);
        # removed once it has been at it for METADATA_STALL
        A, d, st = env([tor(5, state="metaDL", progress=0, left=0)], {H(5): []}, [sq(5, 5, 101)])
        res1, err1, _, dels1 = run(A, d, st)
        stalled(st, 5, 7)
        A, d, _ = env([tor(5, state="metaDL", progress=0, left=0)], {H(5): []}, [sq(5, 5, 101)])
        res2, err2, out2, dels2 = run(A, d, st)
        check(ver, "bad torrents: a magnet without its file list isn't a fake; after 6 h it's removed as stalled",
              err1 is None and not res1 and not dels1 and H(5) not in st.get("fakes_checked", {})
              and err2 is None and res2 and "/queue/5" in dels2 and "file list" in out2 and "ep:101" not in st["fakes"],
              f"{err1!r} {err2!r} {dels1} {dels2}\n{out2}")

        # stalls: no progress for STALL removes it; progress, a pause or a full-disk error restart the clock
        def stall_case(state2, left2, hours=25, n_eps=1, followed=False):
            queue = [sq(6, 6, 101 + i) for i in range(n_eps)]
            st = {"packs": {"10:1": {"result": "grabbed", "dl": H(6)}}} if followed else {}
            A, d, st = env([tor(6, state="stalledDL")], {H(6): good}, queue, st=st)
            run(A, d, st)
            stalled(st, 6, hours) if H(6) in st.get("torrent_progress", {}) else None
            A, d, _ = env([tor(6, state=state2, left=left2)], {H(6): good}, queue, st=st)
            res, err, out, dels = run(A, d, st)
            return res, err, out, "/queue/6" in dels, st
        r_stall = stall_case("stalledDL", 5e8)
        r_moved = stall_case("downloading", 5e8 - 2e6)
        r_trickle = stall_case("downloading", 5e8 - 5e5)
        r_paused = stall_case("stoppedDL", 5e8)
        r_error = stall_case("error", 5e8)
        r_grew = stall_case("downloading", 9e8)
        check(ver, "bad torrents: 24 h without progress: removed; progress (over 1 MB), a pause, a full-disk error "
              "or more to download restart the clock",
              r_stall[1] is None and r_stall[0] and r_stall[3] and "no progress for 25 h" in r_stall[2]
              and r_trickle[3] and not any(r[3] for r in (r_moved, r_paused, r_error, r_grew)),
              "\n".join(f"{n}: removed={r[3]} {r[1]!r} {r[2]}" for n, r in
                        (("stall", r_stall), ("moved", r_moved), ("trickle", r_trickle), ("paused", r_paused),
                         ("error", r_error), ("grew", r_grew))))
        r_pack25 = stall_case("stalledDL", 5e8, hours=25, n_eps=2)
        r_pack73 = stall_case("stalledDL", 5e8, hours=73, n_eps=2)
        r_followed = stall_case("stalledDL", 5e8, hours=200, followed=True)
        check(ver, "bad torrents: a pack gets PACK_STALL (3 days); one season_packs follows keeps its own stall check",
              not r_pack25[3] and r_pack73[3] and not r_followed[3],
              f"pack 25 h: {r_pack25[3]}, 73 h: {r_pack73[3]}, followed: {r_followed[3]}\n{r_pack73[2]}")

        # a fake season pack season_packs grabbed for a whole season: removed here; the pack's result is
        # "fake" (looked up again) and the whole season waits for another pack, its episodes keeping
        # their search marks (never searched one by one)
        st = {"packs": {"10:1": {"result": "grabbed", "dl": H(7), "sid": 10, "title": "Pack", "ts": now}},
              "whole_seasons": {"10:1": {"grabbed": now - 100, "size": 2e9, "since": now - 1000}},
              "searched": {"101": now, "102": now}}
        A, d, st = env([tor(7)], {H(7): exe}, [sq(7, 7, 101), sq(8, 7, 102)], st=st)
        res, err, out, dels = run(A, d, st)
        check(ver, "bad torrents: a fake whole-season pack is removed; the season waits for another pack, its "
              "episodes keep their search marks",
              err is None and res and "/queue/7" in dels and st["packs"]["10:1"]["result"] == "fake"
              and st["packs"]["10:1"]["ts"] == 0 and not st["whole_seasons"]["10:1"]["grabbed"]
              and set(st["searched"]) == {"101", "102"}, f"{err!r} {dels} {st}\n{out}")

        # nobody watched (windarr or the client down): the clock starts again rather than everything
        # looking stalled at once
        A, d, st = env([tor(6, state="stalledDL")], {H(6): good}, [sq(6, 6, 101)])
        run(A, d, st)
        st["torrent_progress"][H(6)].update(moved=now - 30 * 3600, seen=now - 2 * 3600)
        A, d, _ = env([tor(6, state="stalledDL")], {H(6): good}, [sq(6, 6, 101)])
        res_gap, err_gap, out_gap, dels_gap = run(A, d, st)

        # the whole client stuck (two downloads stalled and nothing transferring: a lost connection):
        # nothing removed, one push; with a seeding torrent uploading, the stalled ones go
        def two_stalled(seeding):
            pushes.clear()
            ts = [tor(14, state="stalledDL"), tor(15, state="stalledDL")]
            extra = [dict(tor(16, state="uploading", progress=1, left=0), upspeed=50000)] if seeding else []
            files = {H(14): good, H(15): good, H(16): good}
            A, d, st = env(ts + extra, files, [sq(14, 14, 101), sq(15, 15, 102)])
            run(A, d, st)
            for h in (H(14), H(15)):
                st["torrent_progress"][h]["moved"] = now - 25 * 3600
            outs = []
            for _ in range(2):
                A, d, _ = env(ts + extra, files, [sq(14, 14, 101), sq(15, 15, 102)])
                res, err, out, dels = run(A, d, st)
                outs.append((res, err, dels))
            return outs, list(pushes)
        stuck_runs, stuck_push = two_stalled(False)
        live_runs, live_push = two_stalled(True)
        check(ver, "bad torrents: a 24 h gap in watching restarts the clock; a stuck client (all stalled, nothing "
              "transferring) removes nothing and pushes once",
              err_gap is None and not dels_gap and all(not r[0] and r[1] is None and not r[2] for r in stuck_runs)
              and len(stuck_push) == 1 and "connected" in stuck_push[0][1]
              and live_runs[0][0] and {"/queue/14", "/queue/15"} <= set(live_runs[0][2]) and not live_push,
              f"gap: {dels_gap} {out_gap}\nstuck: {stuck_runs} {stuck_push}\nlive: {live_runs} {live_push}")

        # a removal that fails (imported or removed by hand meanwhile): logged, looked at again next run,
        # the other downloads still handled
        A, d, st = env([tor(1), tor(2)], {H(1): exe, H(2): exe}, [sq(1, 1, 101), sq(2, 2, 102)])

        def gone(p, b, f):
            raise ApiErr("Sonarr DELETE /queue/1: HTTP 404")
        A["sonarr"].routes[("DELETE", "/queue/1")] = gone
        res, err, out, dels = run(A, d, st)
        check(ver, "bad torrents: a removal that fails is logged and retried next run; the others still go",
              err is None and res and "/queue/2" in dels and [q["id"] for q in d["queue"]] == [1]
              and "didn't work" in out and "ep:101" not in st["fakes"], f"{err!r} {dels} {d['queue']}\n{out}")

        # a ghost: its grab marked failed in Sonarr (blocklist), removed through qBittorrent; Sonarr
        # searches its monitored episode itself (Redownload Failed on): marked searched. A young one waits
        g = sq("ghost:" + H(9), 9, 101, ghost=True, young=False, grabId=77, grabbedAt=now)
        A, d, st = env([tor(9)], {H(9): exe}, [g])
        res, err, out, _ = run(A, d, st)
        failed = [c for c in A["sonarr"].calls if c[1] == "/history/failed/77"]
        qdel = [c for c in A["qbit"].calls if c[1] == "/torrents/delete"]
        A2, d2, st2 = env([tor(9)], {H(9): exe}, [dict(g, young=True)])
        res2, err2, _, _ = run(A2, d2, st2)
        check(ver, "bad torrents: a fake ghost is marked failed in Sonarr and removed; a young one waits",
              err is None and res and failed and qdel and "101" in st.get("searched", {}) and H(9) in st["ghosts_done"]
              and err2 is None and not res2 and not A2["qbit"].calls and not A2["sonarr"].calls,
              f"{err!r} failed={failed} qdel={qdel} st={st} young: {res2} {A2['qbit'].calls}\n{out}")

        # Radarr: removed through its queue (blocklisted); the movie gets a new release lookup
        rq = {"id": 9, "downloadId": H(11), "movieId": 5, "title": "Film.2026.1080p", "protocol": "torrent",
              "indexer": "TorrentDownload (Prowlarr)"}
        A, d, st = env([tor(11)], {H(11): exe}, rqueue=[rq], st={"movie_lookup": {"5": {"ts": now, "size": 5e9}}})
        res, err, out, _ = run(A, d, st)
        rdels = {c[1]: c[2] for c in A["radarr"].calls if c[0] == "DELETE"}
        check(ver, "bad torrents: a Radarr fake is removed and blocklisted; the movie is looked up again",
              err is None and res and (rdels.get("/queue/9") or {}).get("blocklist") == "true"
              and "5" not in st["movie_lookup"] and len(st["fakes"]["movie:5"]) == 1, f"{err!r} {rdels} {st}\n{out}")

        # the push rule: the third fake for one episode within a week pushes once, naming the indexers;
        # a fourth doesn't push again; fakes older than a week don't count
        pushes.clear()
        st = {"fakes": {"ep:101": [[now - 3600, "LimeTorrents (Prowlarr)"], [now - 1800, "TorrentDownload (Prowlarr)"]],
                        "ep:102": [[now - 8 * 86400, "LimeTorrents (Prowlarr)"], [now - 3600, "LimeTorrents (Prowlarr)"]]}}
        A, d, st = env([tor(1)], {H(1): exe}, [sq(1, 1, 101)], st=st)
        run(A, d, st)
        first = list(pushes)
        A, d, _ = env([tor(12)], {H(12): exe}, [sq(12, 12, 101)], st=st)
        run(A, d, st)
        A, d, _ = env([tor(13)], {H(13): exe}, [sq(13, 13, 102)], st=st)
        run(A, d, st)
        body = first[0][1] if first else ""
        check(ver, "bad torrents: the 3rd fake for an episode within a week pushes once, naming the indexers; "
              "older ones don't count",
              len(first) == 1 and len(pushes) == 1 and "Show S1E1:" in body and "3 bad releases" in body
              and "LimeTorrents (Prowlarr) (2)" in body and "TorrentDownload (Prowlarr) (1)" in body
              and len(st["fakes"]["ep:102"]) == 2, f"pushes={pushes} fakes={st['fakes']}")

        # left alone: another user's series; everything off; a dry run; files that can't be read
        A, d, st = env([tor(1)], {H(1): exe}, [sq(1, 1, 101, seriesId=11)])
        res_other, err_other, _, dels_other = run(A, d, st)
        aw.BLOCK_FAKES, aw.STALL = False, 0
        A, d, st = env([tor(1)], {H(1): exe}, [sq(1, 1, 101)])
        res_off, err_off, _, dels_off = run(A, d, st)
        off_calls = list(A["qbit"].calls)
        aw.BLOCK_FAKES, aw.STALL = True, 24 * 3600
        A, d, st = env([tor(1)], {H(1): exe}, [sq(1, 1, 101)])
        res_dry, err_dry, out_dry, dels_dry = run(A, d, st, dry=True)
        A, d, st = env([tor(1)], {H(1): exe}, [sq(1, 1, 101)], files_fail=True)
        res_fail, err_fail, out_fail, dels_fail = run(A, d, st)
        check(ver, "bad torrents: another user's download, everything off, a dry run, unreadable files: nothing removed",
              not any((res_other, res_off, res_dry, res_fail)) and not any((dels_other, dels_off, dels_dry, dels_fail))
              and not any((err_other, err_off, err_dry, err_fail)) and not off_calls and "[dry-run]" in out_dry
              and "can't read the files" in out_fail and H(1) not in st.get("fakes_checked", {}),
              f"{err_other!r} {err_off!r} {err_dry!r} {err_fail!r} off_calls={off_calls}\n{out_dry}\n{out_fail}")

        # in a window: the fake goes, and the window waits for the next run (nothing searched this run)
        real_ismount = os.path.ismount
        os.path.ismount = lambda p: True
        try:
            wq = sq(1, 1, 101, size=1e9, sizeleft=5e8, trackedDownloadState="downloading")
            wvol, d, st = window_setup(aw, ver, "bad-w", 50e9, [wq], [101], [(101, 1, True), (102, 2, True)])
            t = dict(tor(1), content_path=wvol + "Downloads/T1", save_path=wvol + "Downloads")
            d["_torrents"] = [t]
            A = apis(aw, sonarr={("DELETE", "/queue/1"): None, ("PUT", "/episode/monitor"): None,
                                 ("POST", "/command"): None},
                     qbit={("GET", "/torrents/files"): exe})
            cfg = {"volume": wvol, "downloads": (wvol + "Downloads/",), "jellyfin_user": "alice", "seerr_id": 3}
            res, err, out = run_quiet(windowed(aw), A, d, st, False, "alice", cfg, set(), [], None)
        finally:
            os.path.ismount = real_ismount
        posts = [c for c in A["sonarr"].calls if c[0] in ("POST", "PUT")]
        check(ver, "bad torrents: in a window, a fake goes and the window waits for the next run",
              err is None and res is True and any(c[1] == "/queue/1" for c in A["sonarr"].calls) and not posts
              and "101" not in st["searched"], f"{err!r} res={res} calls={A['sonarr'].calls}\n{out}")

        # config: [downloads]
        if hasattr(aw, "real_load_config"):
            names = ("USERS", "SEERR_URL", "SEERR_SETTINGS", "JELLYFIN_URL", "QBIT_URL", "QBIT_USERNAME",
                     "QBIT_PASSWORD", "SAB_INI", "CLIENT_OPTIONS", "NOTIFIER_OPTIONS", "NTFY_URL", "SHARED_VOLUME",
                     "LOW_SPACE_ALERT", "LOW_SPACE_CLEAR", "MARGIN", "AHEAD", "AHEAD_HOURS", "NEXT_SEASON_AT", "FUTURE_DAYS",
                     "PACK_AFTER", "WHOLE_SEASON_PACKS", "WHOLE_SEASON_ALERT", "FREE_PACKS_EARLY", "BLOCK_FAKES",
                     "FAKE_EXT", "STALL", "PRUNE_AFTER", "EST_PER_MIN", "EST_PER_MIN_DEFAULT")
            keep = {k: getattr(aw, k) for k in names}
            path = os.path.join(WORK, ver + "-bad.toml")
            head = ('[users.a]\nvolume = "/Volumes/A"\ndownloads = "/Volumes/A/Downloads"\njellyfin_user = "a"\n'
                    'seerr_id = 1\n[seerr]\nsettings = "s.json"\n')
            got = []
            try:
                for body in ('[downloads]\nfake_extensions = ["EXE", ".lnk"]\nstall_hours = 12\nblock_fakes = true\n',
                             '', '[downloads]\nfake_extensions = ["exe", "mkv"]\n', '[downloads]\nstall_hours = -1\n',
                             '[downloads]\nstall_hour = 12\n', '[downloads]\nfake_extensions = [" "]\n'):
                    with open(path, "w") as f:
                        f.write(head + body)
                    err = run_quiet(aw.real_load_config, path)[1]
                    got.append((err, aw.FAKE_EXT, aw.STALL, aw.BLOCK_FAKES))
            finally:
                for k, v in keep.items():
                    setattr(aw, k, v)
            check(ver, "bad torrents: [downloads] fake_extensions (normalized; no video extension), stall_hours, "
                  "block_fakes; by default stalls after 24 h, fakes off",
                  got[0][0] is None and got[0][1:] == ((".exe", ".lnk"), 12 * 3600, True)
                  and got[1][0] is None and got[1][2] == 24 * 3600 and got[1][3] is False and ".exe" in got[1][1]
                  and isinstance(got[2][0], aw.ConfigError) and ".mkv" in str(got[2][0])
                  and isinstance(got[3][0], aw.ConfigError) and "stall_hours" in str(got[3][0])
                  and isinstance(got[4][0], aw.ConfigError) and "stall_hour" in str(got[4][0])
                  and isinstance(got[5][0], aw.ConfigError) and "fake_extensions" in str(got[5][0]), f"{got}")
    finally:
        aw.BLOCK_FAKES, aw.STALL, aw.FAKE_EXT = saved
        aw.notify = lambda title, body, urgent=False: None


# ------------------------------------------------------------------ Transmission adapter (0.3.0)
def t_transmission(aw, ver):
    if "Transmission" not in getattr(aw, "CLIENTS", {}):
        return check(ver, "transmission: a built-in adapter", False, "not in this version")
    import base64 as b64
    import http.server
    import threading

    class Tr(http.server.BaseHTTPRequestHandler):   # Transmission's RPC: a session id, maybe a login
        sid, auth, calls, handshakes = "s1", None, [], 0

        def log_message(self, *a):
            pass

        def reply(self, code, obj=None, sid=None):
            body = json.dumps(obj).encode() if obj is not None else b""
            self.send_response(code)
            if sid:
                self.send_header("X-Transmission-Session-Id", sid)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            req = json.loads(self.rfile.read(int(self.headers["Content-Length"])) or b"{}")
            Tr.calls.append((self.headers.get("X-Transmission-Session-Id"), req.get("method")))
            if self.path != "/transmission/rpc":
                return self.reply(404)
            if Tr.auth and self.headers.get("Authorization") != "Basic " + b64.b64encode(Tr.auth.encode()).decode():
                return self.reply(401)
            if self.headers.get("X-Transmission-Session-Id") != Tr.sid:
                Tr.handshakes += 1
                return self.reply(409, sid=Tr.sid)
            self.reply(200, {"result": "success", "arguments": {"torrents": []}})

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Tr)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    names = ("TRANSMISSION_URL", "TRANSMISSION_USERNAME", "TRANSMISSION_PASSWORD", "STATE_PATH")
    saved = {k: getattr(aw, k) for k in names}
    aw.TRANSMISSION_URL = f"http://127.0.0.1:{server.server_address[1]}/transmission"
    aw.STATE_PATH = os.path.join(WORK, ver + "-tr", "state.json")
    marker = os.path.join(os.path.dirname(aw.STATE_PATH), "transmission-login-failed")

    def run(user, password, steps):     # one windarr run: a new adapter
        aw.TRANSMISSION_USERNAME, aw.TRANSMISSION_PASSWORD = user, password
        tr = aw.Transmission.create({})
        out = []
        for step in steps:
            try:
                out.append(step(tr))
            except Exception as e:
                out.append(e)
        return out

    def restart(tr):
        Tr.sid = "s2"
        return "restarted"
    try:
        plain = run(None, None, [lambda tr: tr.torrents(), lambda tr: tr.torrents(), restart, lambda tr: tr.torrents()])
        handshakes = Tr.handshakes
        Tr.calls.clear()
        Tr.auth = "u:right"
        good = run("u", "right", [lambda tr: tr.torrents()])
        bad1 = run("u", "wrong", [lambda tr: tr.torrents()])
        mode = oct(os.stat(marker).st_mode & 0o777) if os.path.exists(marker) else None
        n_bad = len(Tr.calls)
        probs = {}
        bad2 = run("u", "wrong", [lambda tr: tr.torrents(), lambda tr: tr.check_client(
            "a", {"downloads": ("/x/",)}, {"category": "tv", "directory": "/x/", "fields": {}, "name": "T"}, probs)])
        quiet = len(Tr.calls) == n_bad
        fixed = run("u", "right", [lambda tr: tr.torrents()])
        fixed_clears = not os.path.exists(marker)
        n0 = len(Tr.calls)
        no_user = run(None, None, [lambda tr: tr.torrents(), lambda tr: tr.torrents()])   # (the 2nd isn't sent)
        no_user_sent = len(Tr.calls) - n0
        no_user2 = run(None, None, [lambda tr: tr.torrents()])                            # (nor next run's)
        no_user_quiet = len(Tr.calls) - n0 == no_user_sent
    finally:
        server.shutdown()
        for k, v in saved.items():
            setattr(aw, k, v)
    check(ver, "transmission: the session id handshake (409), kept, and redone after a restart",
          plain == [[], [], "restarted", []] and handshakes == 2, f"{plain} handshakes={handshakes}")
    check(ver, "transmission: a refused login is tried once, remembered privately, is a setup problem, and is "
          "tried again once the password changes",
          good == [[]] and isinstance(bad1[0], aw.LoginFailed) and mode == "0o600" and isinstance(bad2[0], aw.LoginFailed)
          and quiet and list(probs) == ["transmission:login"] and "wrong" not in str(bad1[0]) and fixed == [[]]
          and fixed_clears, f"good={good} bad1={bad1} mode={mode} bad2={bad2} quiet={quiet} probs={probs} fixed={fixed}")
    check(ver, "transmission: a login it wants without a username is said, and not asked again (this run or the next)",
          isinstance(no_user[0], aw.LoginFailed) and isinstance(no_user[1], aw.LoginFailed) and "username" in str(no_user[0])
          and isinstance(no_user2[0], aw.LoginFailed) and no_user_sent <= 2 and no_user_quiet,
          f"no_user={no_user} sent={no_user_sent} no_user2={no_user2} quiet={no_user_quiet}")

    # its torrents in qBittorrent's shape
    def fake(torrents=(), session=None, files=None):
        calls = []

        def h(p, body, f):
            calls.append(body)
            m, a = body["method"], body["arguments"]
            if m == "session-get":
                return {"result": "success", "arguments": session or {"rpc-version": 19, "version": "4.1.4",
                                                                      "download-dir": "/Volumes/A/Downloads/"}}
            if m == "torrent-get":
                found = (files or {}).get(a["ids"][0]) if "ids" in a else list(torrents)
                return {"result": "success", "arguments": {"torrents": found or []}}
            return {"result": "success", "arguments": {}}
        return aw.Transmission(Fake(aw, "transmission", {("POST", "/rpc"): h}), "http://localhost:9091/transmission"), calls

    def T(status, done=0.5, error=0, err_str="", down=0, up=0, meta=1, labels=("tv-sonarr",), name="Show.S01E01"):
        return {"hashString": "ab" * 20, "name": name, "labels": list(labels), "status": status, "error": error,
                "errorString": err_str, "percentDone": done, "leftUntilDone": int((1 - done) * 1e9),
                "sizeWhenDone": int(1e9), "downloadDir": "/Volumes/A/Downloads/complete/", "doneDate": 0 if done < 1 else 500,
                "addedDate": 100, "rateDownload": down, "rateUpload": up, "metadataPercentComplete": meta}
    cases = [(T(6, 1, up=100), "uploading"), (T(6, 1), "stalledUP"), (T(4, down=100), "downloading"), (T(4), "stalledDL"),
             (T(4, meta=0.2, done=0), "metaDL"), (T(0, meta=0.2, done=0), "stoppedDL"), (T(0), "stoppedDL"),
             (T(0, 1), "stoppedUP"), (T(3), "queuedDL"), (T(5, 1), "queuedUP"), (T(2), "checkingDL"), (T(1, 1), "checkingUP"),
             (T(0, error=3, err_str="No space left on device"), "error"),
             (T(0, error=3, err_str="No data found! Ensure your drives are connected"), "missingFiles"),
             (T(4, error=2, err_str="Tracker gave HTTP 404"), "stalledDL")]
    tr, _ = fake([c for c, _ in cases])
    got = [t["state"] for t in tr.torrents()]
    want = [w for _, w in cases]
    rec = aw.Transmission.record(T(6, 1, up=5, down=0))
    tr_inc, _ = fake([T(4, down=10), T(6, 1)], session={"rpc-version": 19, "incomplete-dir-enabled": True,
                                                        "incomplete-dir": "/Volumes/A/Downloads/incomplete/"})
    inc = tr_inc.torrents()
    check(ver, "transmission: states, category (first label), paths, sizes and speeds in qBittorrent's shape",
          got == want and rec["hash"] == "ab" * 20 and rec["category"] == "tv-sonarr" and rec["progress"] == 1
          and rec["content_path"] == "/Volumes/A/Downloads/complete/Show.S01E01"
          and rec["save_path"] == "/Volumes/A/Downloads/complete" and rec["download_path"] == ""
          and rec["completion_on"] == 500 and rec["upspeed"] == 5 and rec["amount_left"] == 0
          and aw.Transmission.record(T(4, labels=()))["category"] == ""
          and aw.Transmission.record(T(4, meta=0.2, done=0))["progress"] == 0
          and inc[0]["content_path"] == "/Volumes/A/Downloads/incomplete/Show.S01E01"
          and inc[0]["download_path"] == "/Volumes/A/Downloads/incomplete"
          and inc[1]["content_path"] == "/Volumes/A/Downloads/complete/Show.S01E01",
          f"got={got}\nwant={want}\nrec={rec}\ninc={inc}")

    h = "AB" * 20
    tr, calls = fake(files={h.lower(): [{"files": [{"name": "P/e1.mkv", "length": 5}, {"name": "P/x.nfo", "length": 1}],
                                         "wanted": [True, False]}]})
    files, none = tr.files(h), tr.files("cd" * 20)
    tr.delete([h])
    tr.resume(h)
    sent = [(c["method"], c["arguments"]) for c in calls]
    check(ver, "transmission: files (not wanted: priority 0; none for a magnet or a gone torrent), remove with "
          "data, start",
          files == [{"name": "P/e1.mkv", "size": 5, "priority": 1}, {"name": "P/x.nfo", "size": 1, "priority": 0}]
          and none == [] and ("torrent-remove", {"ids": [h.lower()], "delete-local-data": True}) in sent
          and ("torrent-start", {"ids": [h.lower()]}) in sent, f"files={files} none={none} sent={sent}")

    # setup check: version, the client's Directory (or Transmission's default folder), no incomplete folder
    def chk(session, directory, category="tv-sonarr", app="Sonarr"):
        tr, _ = fake(session=session)
        probs = {}
        cfg = {"downloads": ("/Volumes/A/Downloads/",)}
        tr.check_client("a", cfg, {"category": category, "directory": directory, "fields": {}, "name": "T", "app": app},
                        probs)
        return None, probs
    base = {"rpc-version": 19, "version": "4.1.4", "download-dir": "/Users/x/Downloads"}
    r_ok = chk(base, "/Volumes/A/Downloads/complete")
    r_out = chk(base, "/Volumes/B/Downloads")
    r_default = chk(base, "")
    r_old = chk(dict(base, **{"rpc-version": 16, "version": "3.00"}), "/Volumes/A/Downloads/complete")
    r_inc = chk(dict(base, **{"incomplete-dir-enabled": True, "incomplete-dir": "/Users/x/Incomplete"}),
                "/Volumes/A/Downloads/complete")
    in_a = dict(base, **{"download-dir": "/Volumes/A/Downloads/complete"})
    r_holds = chk(in_a, "/Volumes/A/Downloads/", category="")          # Directory only, holding the default folder
    r_own = chk(in_a, "/Volumes/A/Downloads/complete/sonarr", category="")
    r_radarr = chk(base, "/Volumes/B/Downloads", app="Radarr")
    k = "transmission:a:Sonarr:T"
    check(ver, "transmission: setup check: 4.0+, its Directory (else the default folder) in the user's folders and "
          "not holding the default folder (Directory only), no incomplete folder outside them; Sonarr's and "
          "Radarr's entries apart",
          r_ok[1] == {} and list(r_out[1]) == [k] and "its Directory" in r_out[1][k] and "Sonarr's 'T'" in r_out[1][k]
          and list(r_default[1]) == [k] and "default folder" in r_default[1][k]
          and list(r_old[1]) == ["transmission:version"] and list(r_inc[1]) == ["transmission:incomplete:a"]
          and list(r_holds[1]) == [k + ":default"] and "added by hand" in r_holds[1][k + ":default"] and r_own[1] == {}
          and list(r_radarr[1]) == ["transmission:a:Radarr:T"],
          f"{r_ok} {r_out} {r_default} {r_old} {r_inc} {r_holds} {r_own} {r_radarr}")
    # any label of Sonarr's/Radarr's counts; a finished torrent without a doneDate counts from when it was added
    rec2 = aw.Transmission.record(dict(T(6, 1, labels=("mine", "tv-sonarr")), doneDate=0, addedDate=123))
    check(ver, "transmission: any label of theirs makes a torrent Sonarr's/Radarr's; a finished one without a "
          "doneDate finished when it was added",
          aw.arr_owned(rec2, ({"tv-sonarr"}, ())) and not aw.arr_owned(rec2, ({"radarr"}, ()))
          and rec2["completion_on"] == 123 and aw.Transmission.record(T(4))["completion_on"] == 0, f"{rec2}")
    built, probs = aw.build({})
    check(ver, "transmission: an adapter with check_client() and no check() is a complete adapter",
          "Transmission" in built and "Transmission" not in probs and not hasattr(aw.Transmission, "check"), f"{probs}")

    # check_setup: a Transmission entry (URL Base /transmission/) is covered, checked with its Directory,
    # and its category and post-import category are the ones cleanup touches
    entry = {"name": "Transmission alice", "implementation": "Transmission", "protocol": "torrent", "enable": True,
             "tags": [1], "fields": [{"name": "host", "value": "localhost"}, {"name": "port", "value": 9091},
                                     {"name": "urlBase", "value": "/transmission/"},
                                     {"name": "tvCategory", "value": "tv-sonarr-alice"},
                                     {"name": "tvImportedCategory", "value": "tv-done"},
                                     {"name": "tvDirectory", "value": "/Volumes/Alice/Downloads/complete"}]}
    A = apis(aw, sonarr={("GET", "/config/mediamanagement"): {"copyUsingHardlinks": True,
                                                             "autoUnmonitorPreviouslyDownloadedEpisodes": True},
                         ("GET", "/config/downloadclient"): {"enableCompletedDownloadHandling": True},
                         ("GET", "/downloadclient"): [entry], ("GET", "/rootfolder"): [{"path": "/Volumes/Alice/Series"}],
                         ("GET", "/tag"): [{"label": "alice", "id": 1}]},
             seerr={("GET", f"/user/{c['seerr_id']}"): {"jellyfinUsername": c["jellyfin_user"]} for c in aw.USERS.values()})
    A["radarr"], A["cfg"] = None, {"sonarr": [{"isDefault": True, "preventSearch": True}]}
    A["clients"]["Transmission"], tcalls = fake(session=dict(base, **{"download-dir": "/Users/x/Downloads"}))
    st = {}
    saved_ini, aw.SAB_INI = aw.SAB_INI, None
    try:
        with only_users(aw, "alice"):
            probs, err, out = run_quiet(aw.check_setup, full(A), st, False)
    finally:
        aw.SAB_INI = saved_ini
    check(ver, "transmission: check_setup covers its entry, checks it with its Directory, uses its categories",
          err is None and probs == {} and st.get("adapters_in_use", {}).get("torrent") == "Transmission"
          and st.get("arr_categories") == ["tv-done", "tv-sonarr-alice"] and not st.get("torrent_clients_without_adapter")
          and st.get("arr_directories") == ["/Volumes/Alice/Downloads/complete/"]
          and any(c["method"] == "session-get" for c in tcalls), f"{err!r} probs={probs} st={st}\n{out}")

    # Sonarr 4 can't give a Transmission entry both a Category and a Directory: with a Directory only,
    # the torrents in it are Sonarr's (as Sonarr itself decides), for cleanup and resuming alike; a
    # torrent elsewhere (Prowlarr's folder, a manual one) is left alone
    vol = os.path.join(WORK, ver, "tr-own") + "/"
    imported = {"records": [{"eventType": "downloadFolderImported", "date": iso(time.time() - 3600)}]}
    mine, mfiles, _ = make_torrent(vol, "Mine", ["e1.mkv"], [])
    other, ofiles, _ = make_torrent(vol, "Other", ["e2.mkv"], [])
    owned_dir = os.path.join(vol, "Downloads/complete/sonarr")
    os.makedirs(owned_dir, exist_ok=True)
    os.rename(os.path.join(vol, "Downloads/complete/Mine"), os.path.join(owned_dir, "Mine"))
    mine.update(save_path=owned_dir, content_path=os.path.join(owned_dir, "Mine"), category="")
    other.update(category="")
    owners = aw.arr_owners({"arr_categories": [], "arr_directories": [owned_dir + "/"]})
    files_of = {mine["hash"]: mfiles, other["hash"]: ofiles}
    A = apis(aw, sonarr={("GET", "/history"): imported}, radarr={("GET", "/history"): imported},
             qbit={("GET", "/torrents/files"): lambda p, b, f: files_of[p["hash"]], ("POST", "/torrents/delete"): None})
    d = {"queue": [], "rqueue": [], "_torrents": [dict(mine), dict(other)], "series": [], "movies": []}
    _, err_c, out_c = run_quiet(aw.cleanup_downloads, A, d, {}, vol, False, "alice", owners)
    deleted = [f["hashes"] for _, path, _, _, f in A["qbit"].calls if path == "/torrents/delete"]
    err1, err2 = dict(mine, state="error", progress=0.5, amount_left=10), dict(other, state="error", progress=0.5, amount_left=10)
    A2 = apis(aw, qbit={("POST", "/torrents/start"): None})
    d2 = {"_torrents": [err1, err2]}
    _, err_r, _ = run_quiet(aw.resume_errored, A2, d2, {}, vol, 50e9, False, "alice", owners)
    started = [f["hashes"] for _, path, _, _, f in A2["qbit"].calls if path == "/torrents/start"]
    check(ver, "transmission: with a Directory-only entry, its torrents are Sonarr's: cleaned up and resumed; "
          "others are left alone; the setup check records its Directory",
          err_c is None and deleted == [mine["hash"]] and err_r is None and started == [mine["hash"]]
          and aw.arr_owners({}) is None, f"{err_c!r} deleted={deleted} {err_r!r} started={started}\n{out_c}")

    # config: [clients.Transmission] url, username and password (together)
    path = os.path.join(WORK, ver + "-tr.toml")
    keep = {k: getattr(aw, k) for k in ("USERS", "SEERR_SETTINGS", "TRANSMISSION_URL", "TRANSMISSION_USERNAME",
                                        "TRANSMISSION_PASSWORD", "CLIENT_OPTIONS", "NOTIFIER_OPTIONS")}
    head = ('[users.a]\nvolume = "/Volumes/A"\ndownloads = "/Volumes/A/Downloads"\njellyfin_user = "a"\nseerr_id = 1\n'
            '[seerr]\nsettings = "s.json"\n')
    errs = []
    try:
        for body in ('[clients.Transmission]\nurl = "http://mini:9091/transmission/"\nusername = "u"\npassword = "p"\n',
                     '[clients.Transmission]\nusername = "u"\n', '[clients.Transmission]\nurl = "x"\nport = 9091\n'):
            with open(path, "w") as f:
                f.write(head + body)
            errs.append((run_quiet(aw.real_load_config, path)[1], aw.TRANSMISSION_URL, aw.TRANSMISSION_USERNAME,
                         dict(aw.CLIENT_OPTIONS)))
    finally:
        for k, v in keep.items():
            setattr(aw, k, v)
    check(ver, "transmission: [clients.Transmission] url, username and password (together; nothing else)",
          errs[0][0] is None and errs[0][1:] == ("http://mini:9091/transmission", "u", {})
          and isinstance(errs[1][0], aw.ConfigError) and "go together" in str(errs[1][0])
          and isinstance(errs[2][0], aw.ConfigError) and "port" in str(errs[2][0]), f"{errs}")


def t_later_seasons(aw, ver):
    """A request for every season out covers a season announced but not out yet: it gets monitored."""
    if not hasattr(aw, "monitor_later_seasons"):
        check(ver, "later seasons: monitored once covered by a request", False, "no monitor_later_seasons")
        return
    now = time.time()

    def ep(i, season, mon, days, has=False):
        return {"id": i, "seasonNumber": season, "episodeNumber": i, "monitored": mon, "hasFile": has,
                "airDateUtc": iso(now + days * 86400) if days is not None else None}

    def case(eps, reqs, status="continuing", st=None, path="/Volumes/Alice/Series/X", dry=False, on_=True):
        seasons = sorted({e["seasonNumber"] for e in eps})
        show = {"id": 70, "tvdbId": 700, "title": "X", "path": path, "monitored": True, "status": status,
                "seasons": [{"seasonNumber": n, "monitored": any(e["monitored"] for e in eps if e["seasonNumber"] == n),
                             "statistics": {"episodeFileCount": sum(e["hasFile"] for e in eps if e["seasonNumber"] == n)}}
                            for n in seasons]}
        d = {"series": [show], "_eps": {70: eps}, "tv_requests": {700: reqs}, "user": "alice"}
        A = apis(aw, sonarr={("GET", "/series/70"): lambda p, b, f: json.loads(json.dumps(show)),
                             ("PUT", "/series/70"): None, ("PUT", "/episode/monitor"): None})
        saved, aw.FOLLOW_SEASONS = aw.FOLLOW_SEASONS, on_
        try:
            _, err, out = run_quiet(aw.monitor_later_seasons, A, d, st or {}, dry)
        finally:
            aw.FOLLOW_SEASONS = saved
        put = [c[3] for c in A["sonarr"].calls if c[:2] == ("PUT", "/series/70")]
        mon = [c[3] for c in A["sonarr"].calls if c[:2] == ("PUT", "/episode/monitor")]
        on = sorted(x["seasonNumber"] for x in put[0]["seasons"] if x["monitored"]) if put else None
        return err, on, (mon[0]["episodeIds"] if mon else None), out

    t0 = aw.parse_ts(iso(now - 4 * 86400))
    aired = [ep(1, 1, False, -30, True), ep(2, 1, False, -20)]
    # S1 requested while S2 (and an undated S3) were announced: both monitored, episodes too
    err, on, ids, out = case(aired + [ep(3, 2, False, 90), ep(4, 2, False, None), ep(5, 3, False, None)],
                             [("alice", t0, {1}, "alice")])
    check(ver, "later seasons: announced seasons a request covers get monitored (season and episodes)",
          err is None and on == [2, 3] and ids == [3, 4, 5] and "monitor season(s) S2, S3" in out,
          f"err={err!r} on={on} ids={ids}\n{out}")
    # a request for only some of the seasons out covers no later ones
    err, on, ids, _ = case([ep(1, 1, False, -300), ep(2, 2, False, -30), ep(3, 3, False, 90)],
                           [("alice", t0, {1}, "alice")])
    check(ver, "later seasons: a request for some of the aired seasons doesn't cover later ones",
          err is None and on is None, f"err={err!r} on={on}")
    # premiered already (one episode aired): left alone, it may have been watched
    err, on, _, _ = case(aired + [ep(3, 2, False, -1), ep(4, 2, False, 6)], [("alice", t0, {1}, "alice")])
    check(ver, "later seasons: a season that started airing is left alone", err is None and on is None,
          f"err={err!r} on={on}")
    # deferred episode, dropped show, outside the user's space, ended show, dry run
    for name, kw in (("a deferred episode", {"st": {"deferred": [3]}}),
                     ("a show its user dropped", {"st": {"dropped": {"70": {"user": "alice"}}}}),
                     ("a show outside the user's space", {"path": "/Volumes/Other/X"}),
                     ("an ended show", {"status": "ended"}),
                     ("a dry run", {"dry": True}),
                     ("the setting off (the default)", {"on_": False})):
        reqs = kw.pop("reqs", [("alice", t0, {1}, "alice")])
        err, on, _, _ = case(aired + [ep(3, 2, False, 90)], reqs, **kw)
        check(ver, f"later seasons: nothing monitored for {name}", err is None and on is None, f"err={err!r} on={on}")


def t_follow(aw, ver):
    """A show requested season by season is followed once its user is caught up."""
    if not hasattr(aw, "follow_caught_up"):
        check(ver, "follow: caught-up users follow their shows", False, "no follow_caught_up")
        return
    now = time.time()
    vol = os.path.join(WORK, ver, "follow") + "/"
    os.makedirs(vol, exist_ok=True)
    onfile = vol + "x.mkv"
    open(onfile, "w").close()

    def ep(i, season, days, mon=False, path=None):
        return {"id": i, "seasonNumber": season, "episodeNumber": i, "monitored": mon, "hasFile": bool(path),
                "episodeFile": {"path": path, "size": 1} if path else None,
                "airDateUtc": iso(now + days * 86400) if days is not None else None}

    def gone(i):
        return {"episodeId": i, "eventType": "episodeFileDeleted", "sourceTitle": f"/Volumes/Alice/Series/X/e{i}.mkv"}

    t0 = aw.parse_ts(iso(now - 100 * 86400))
    base = [ep(1, 1, -900), ep(2, 2, -500), ep(3, 3, -200), ep(4, 3, -190)]
    watched = [gone(3)["sourceTitle"], gone(4)["sourceTitle"]]       # S3 (requested) played, then deleted

    def case(eps, reqs=None, st=None, played=None, queue=(), on=True, dry=False, path="/Volumes/Alice/Series/X",
             hist=(3, 4), tags=(), d_extra=None):
        show = {"id": 80, "tvdbId": 800, "title": "X", "path": path, "monitored": True, "status": "continuing",
                "tags": list(tags)}
        d = {"series": [show], "_eps": {80: eps}, "queue": [{"episodeId": i} for i in queue],
             "tv_requests": {800: reqs if reqs is not None else [("alice", t0, {3}, "alice")]},
             "played": {"alice": list(watched if played is None else played)}, "tags": {"no-window": 9}, "user": "alice"}
        d.update(d_extra or {})
        st = st if st is not None else {}
        A = apis(aw, sonarr={("GET", "/history/series"): [gone(i) for i in hist]})
        saved, aw.FOLLOW_SEASONS = aw.FOLLOW_SEASONS, on
        try:
            _, err, out = run_quiet(aw.follow_caught_up, A, d, st, dry)
        finally:
            aw.FOLLOW_SEASONS = saved
        return err, d, st, out

    # S3 requested (the newest out), all of it played and deleted: followed; S4 counts as requested
    err, d, st, out = case(base + [ep(5, 4, 60)])
    req = aw.requested_seasons(d, d["series"][0], d["_eps"][80], "alice")
    check(ver, "follow: caught up with the newest season out: following, later seasons requested",
          err is None and st.get("following", {}).get("80", {}).get("after") == 3 and req == {3, 4}
          and "caught up with X" in out, f"err={err!r} st={st} req={req}\n{out}")
    # deleted but never played: not caught up (downloaded or deleted is not watched)
    err, _, st, _ = case(base, played=watched[:1])
    check(ver, "follow: a deleted episode nobody played: not caught up", err is None and not st.get("following"),
          f"err={err!r} st={st}")
    err, _, st, _ = case(base, hist=(3,))
    check(ver, "follow: a gone episode with no deletion record: not caught up", err is None and not st.get("following"),
          f"err={err!r} st={st}")
    # an aired episode still on disk, not played: not caught up; played: caught up
    eps = base[:3] + [ep(4, 3, -190, path=onfile)]
    err, _, st, _ = case(eps, hist=(3,))
    err2, _, st2, _ = case(eps, hist=(3,), played=watched[:1] + [onfile])
    check(ver, "follow: an unplayed file left: not caught up; once played: caught up",
          err is None and not st.get("following") and err2 is None and "80" in st2.get("following", {}),
          f"err={err!r} {err2!r} st={st} st2={st2}")
    # still wanted (monitored, deferred, queued): not caught up
    for name, kw, eps in (("monitored", {}, base[:3] + [ep(4, 3, -190, mon=True)]),
                          ("deferred", {"st": {"deferred": [4]}}, base),
                          ("queued", {"queue": [4]}, base)):
        err, _, st, _ = case(eps, **kw)
        check(ver, f"follow: an aired episode still {name}: not caught up", err is None and not st.get("following"),
              f"err={err!r} st={st}")
    # the newest season out not requested; tagged no-window: not followed
    err, _, st, _ = case(base, reqs=[("alice", t0, {2}, "alice")])
    err2, _, st2, _ = case(base, tags=(9,))
    check(ver, "follow: newest season out not requested, or no-window: not followed",
          err is None and not st.get("following") and err2 is None and not st2.get("following"), f"err={err!r} {err2!r}")
    # off (the default): nothing followed, and saved follows are forgotten
    err, d, st, _ = case(base, on=False, st={"following": {"80": {"user": "alice", "after": 3}}})
    check(ver, "follow: off by default: nothing followed, saved follows forgotten",
          err is None and "following" not in st and d["following"] == {}, f"err={err!r} st={st}")
    err, d, st, _ = case(base, dry=True)
    check(ver, "follow: dry run: this run follows, nothing kept", err is None and "80" in d["following"] and not st,
          f"err={err!r} st={st} d={d['following']}")
    # a failure partway keeps the saved follows for this run (load_following before any step)
    saved_f = {"81": {"user": "alice", "after": 2}}
    st = {"following": dict(saved_f)}
    d = {"series": [{"id": 80, "tvdbId": 800, "title": "X", "path": "/Volumes/Alice/Series/X", "status": "continuing"}],
         "queue": [], "tv_requests": {800: [("alice", t0, {3}, "alice")]}, "played": {}, "user": "alice"}
    A = apis(aw)                                     # no /episode route: apps.episodes fails
    saved, aw.FOLLOW_SEASONS = aw.FOLLOW_SEASONS, True
    try:
        aw.load_following(d, st)
        _, err, _ = run_quiet(aw.follow_caught_up, A, d, st, False)
    finally:
        aw.FOLLOW_SEASONS = saved
    check(ver, "follow: a failure partway keeps the saved follows", err is not None and d["following"] == saved_f
          and st["following"] == saved_f, f"err={err!r} d={d.get('following')} st={st}")
    # following stops when the user drops the show
    for name, kw in (("dropped", {"st": {"following": {"80": {"user": "alice", "after": 3}},
                                         "dropped": {"80": {"user": "alice"}}}}),):
        err, d, st, out = case(base, reqs=[], **kw)
        check(ver, f"follow: stops when {name}", err is None and st["following"] == {} and "no longer following" in out,
              f"err={err!r} st={st}\n{out}")

    # announced (or, never here, premiered) seasons of a followed show get monitored
    def monitor(eps, hist=(), mon3=True):
        show = {"id": 80, "tvdbId": 800, "title": "X", "path": "/Volumes/Alice/Series/X", "monitored": True,
                "status": "continuing", "tags": [],
                "seasons": [{"seasonNumber": n, "monitored": n == 3 and mon3, "statistics": {"episodeFileCount": 0}}
                            for n in sorted({e["seasonNumber"] for e in eps})]}
        d = {"series": [show], "_eps": {80: eps}, "tv_requests": {800: [("alice", t0, {3}, "alice")]},
             "following": {"80": {"user": "alice", "after": 3}}, "user": "alice"}
        A = apis(aw, sonarr={("GET", "/series/80"): lambda p, b, f: json.loads(json.dumps(show)),
                             ("PUT", "/series/80"): None, ("PUT", "/episode/monitor"): None,
                             ("GET", "/history/series"): [{"episodeId": i, "eventType": "grabbed"} for i in hist]})
        saved, aw.FOLLOW_SEASONS = aw.FOLLOW_SEASONS, True
        try:
            _, err, out = run_quiet(aw.monitor_later_seasons, A, d, {}, False)
        finally:
            aw.FOLLOW_SEASONS = saved
        puts = [c[1] for c in A["sonarr"].calls if c[0] == "PUT"]
        mon = [c[3]["episodeIds"] for c in A["sonarr"].calls if c[:2] == ("PUT", "/episode/monitor")]
        return err, puts, mon, out

    err, puts, mon, out = monitor(base + [ep(5, 4, 60)])
    check(ver, "follow: a followed show's announced season gets monitored, episodes before the season flag",
          err is None and mon == [[5]] and puts == ["/episode/monitor", "/series/80"] and "they follow the show" in out,
          f"err={err!r} puts={puts} mon={mon}\n{out}")
    err, puts, mon, _ = monitor(base + [ep(5, 4, -3), ep(6, 4, -3)])
    err2, puts2, _, _ = monitor(base + [ep(5, 4, -3), ep(6, 4, -3)], hist=(6,))
    check(ver, "follow: a premiered season of a followed show: monitored if never here, not if it was",
          err is None and mon == [[5, 6]] and err2 is None and not puts2, f"err={err!r} {err2!r} mon={mon} puts2={puts2}")
    # episodes monitored, season flag still off (the season PUT failed last run): finished now
    err, puts, mon, _ = monitor(base + [ep(5, 4, 60, mon=True)])
    check(ver, "follow: episodes monitored but the season flag off: the flag is set",
          err is None and "/series/80" in puts, f"err={err!r} puts={puts}")

    # prune_empty leaves a followed show alone
    if hasattr(aw, "prune_empty"):
        show = {"id": 80, "tvdbId": 800, "title": "X", "year": 2020, "path": "/Volumes/Alice/Series/X", "tags": [1],
                "statistics": {"episodeFileCount": 0}, "status": "continuing", "monitorNewItems": "none"}
        d = {"series": [show], "movies": [], "queue": [], "rqueue": [], "_eps": {80: base}, "tv_requests": {},
             "following": {"80": {"user": "alice", "after": 3}}, "user": "alice"}   # (follow_caught_up ran before it)
        st = {"prune_seen": {"series:80": now - aw.PRUNE_AFTER - 60}}
        A = apis(aw, sonarr={("DELETE", "/series/80"): None},
                 seerr={("GET", "/media"): {"results": [], "pageInfo": {"results": 0}}})
        saved, aw.FOLLOW_SEASONS = aw.FOLLOW_SEASONS, True
        try:
            _, err, _ = run_quiet(aw.prune_empty, A, d, st, False, {})
        finally:
            aw.FOLLOW_SEASONS = saved
        check(ver, "follow: prune leaves a followed show (monitorNewItems none)",
              err is None and not any(c[0] == "DELETE" for c in A["sonarr"].calls), f"err={err!r} {A['sonarr'].calls}")
        # general review: a running show whose request covers later seasons isn't pruned either
        all_out = [ep(1, 1, -900), ep(2, 2, 90)]   # S1 out when requested, S2 announced later
        d = {"series": [dict(show, id=81, tvdbId=810)], "movies": [], "queue": [], "rqueue": [], "_eps": {81: all_out},
             "tv_requests": {810: [("alice", aw.parse_ts(iso(now - 400 * 86400)), {1}, "alice")]}, "following": {},
             "user": "alice"}
        st = {"prune_seen": {"series:81": now - aw.PRUNE_AFTER - 60}}
        A = apis(aw, sonarr={("DELETE", "/series/81"): None},
                 seerr={("GET", "/media"): {"results": [], "pageInfo": {"results": 0}}})
        _, err, _ = run_quiet(aw.prune_empty, A, d, st, False, {})
        check(ver, "prune leaves a running show whose request covers later seasons",
              err is None and not any(c[0] == "DELETE" for c in A["sonarr"].calls), f"err={err!r} {A['sonarr'].calls}")

def t_general_review(aw, ver):
    """Fixes from the general code review before 0.5.2."""
    # two torrents stuck in error, room for one: only one is resumed
    A = apis(aw, qbit={("POST", "/torrents/start"): None})
    ts = [{"hash": f"H{i}", "state": "error", "content_path": f"/Volumes/Alice/Downloads/x{i}", "category": "tv",
           "amount_left": 40e9, "name": f"x{i}"} for i in (1, 2)]
    st = {}
    _, err, out = run_quiet(aw.resume_errored, A, {"_torrents": ts}, st, "/Volumes/Alice/", 50e9, False, "alice",
                            owners(aw, {"tv"}))
    check(ver, "general review: torrents stuck in error are resumed only while their rest fits, together",
          err is None and len(st.get("resumed", {})) == 1, f"err={err!r} resumed={st.get('resumed')}\n{out}")

    # a ghost pack re-grabbed for E7 imports E7 only, not the watched and deleted E1-E6
    h = "A" * 40
    eps = [{"id": i, "seasonNumber": 1, "episodeNumber": i, "monitored": i == 7, "hasFile": False} for i in range(1, 8)]
    q = {"id": f"ghost:{h}", "ghost": True, "downloadId": h, "seriesId": 9, "episodeId": 7, "sizeleft": 0,
         "outputPath": "/Volumes/Alice/Downloads/complete/Pack", "title": "Pack"}
    d = {"series": [{"id": 9, "path": "/Volumes/Alice/Series/X"}], "queue": [q], "rqueue": [], "_eps": {9: eps}}
    cands = [{"path": f"/Volumes/Alice/Downloads/complete/Pack/e{i}.mkv", "series": {"id": 9},
              "episodes": [{"id": i}], "rejections": []} for i in range(1, 8)]
    A = apis(aw, sonarr={("GET", "/manualimport"): cands, ("POST", "/command"): None})
    st = {}
    _, err, out = run_quiet(aw.unblock_imports, A, d, st, "/Volumes/Alice/", False, "alice")
    posts = [c[3] for c in A["sonarr"].calls if c[:2] == ("POST", "/command")]
    got = [f["episodeIds"] for f in posts[0]["files"]] if posts else None
    check(ver, "general review: a ghost pack imports only the episodes the window wants",
          err is None and got == [[7]], f"err={err!r} got={got}\n{out}")

    # a torrent list answered with an error: no torrents this run, nothing raised
    class Bad:
        def torrents(self):
            raise ApiErr("Transmission torrent-get: 'some error'")
    t, err, _ = run_quiet(aw.torrents, {"torrent": Bad()}, {})
    check(ver, "general review: a torrent client answering with an error is skipped for the run", err is None and t is None,
          f"err={err!r} t={t}")


def t_final_review(aw, ver):
    """Fixes from the final review before 0.5.2."""
    import signal
    if not hasattr(aw, "real_load_state"):
        return check(ver, "final review", False, "harness without real_load_state")

    # a ghost pack imports what's still wanted: monitored and deferred episodes, not watched ones
    h = "B" * 40
    eps = [{"id": i, "seasonNumber": 1, "episodeNumber": i, "monitored": 4 <= i <= 6, "hasFile": False}
           for i in range(1, 11)]
    q = {"id": f"ghost:{h}", "ghost": True, "downloadId": h, "seriesId": 9, "episodeId": 4, "sizeleft": 0,
         "outputPath": "/Volumes/Alice/Downloads/complete/Pack", "title": "Pack"}
    recs = [dict(q, episodeId=i) for i in range(1, 11)]
    d = {"series": [{"id": 9, "path": "/Volumes/Alice/Series/X"}], "queue": recs, "rqueue": [], "_eps": {9: eps}}
    cands = [{"path": f"/Volumes/Alice/Downloads/complete/Pack/e{i}.mkv", "series": {"id": 9},
              "episodes": [{"id": i}], "rejections": []} for i in range(1, 11)]
    A = apis(aw, sonarr={("GET", "/manualimport"): cands, ("POST", "/command"): None})
    _, err, out = run_quiet(aw.unblock_imports, A, d, {"deferred": [7, 8, 9, 10]}, "/Volumes/Alice/", False, "alice")
    posts = [c[3] for c in A["sonarr"].calls if c[:2] == ("POST", "/command")]
    got = sorted(f["episodeIds"][0] for f in posts[0]["files"]) if posts else None
    check(ver, "final review: a ghost pack imports its monitored and deferred episodes, not watched ones",
          err is None and got == [4, 5, 6, 7, 8, 9, 10], f"err={err!r} got={got}\n{out}")

    # one whose wanted episodes are all deferred is imported too (it would never settle otherwise)
    eps2 = [dict(e, monitored=False) for e in eps]
    d = {"series": [{"id": 9, "path": "/Volumes/Alice/Series/X"}], "queue": [dict(q, episodeId=i) for i in (7, 8)],
         "rqueue": [], "_eps": {9: eps2}}
    A = apis(aw, sonarr={("GET", "/manualimport"): cands, ("POST", "/command"): None})
    _, err, out = run_quiet(aw.unblock_imports, A, d, {"deferred": [7, 8]}, "/Volumes/Alice/", False, "alice")
    posts = [c[3] for c in A["sonarr"].calls if c[:2] == ("POST", "/command")]
    got = sorted(f["episodeIds"][0] for f in posts[0]["files"]) if posts else None
    check(ver, "final review: a ghost whose wanted episodes are all deferred is imported",
          err is None and got == [7, 8], f"err={err!r} got={got}\n{out}")

    # a ghost given up on mid-loop doesn't make the next download be skipped
    gq = [dict(q, episodeId=1), dict(q, episodeId=2)]
    other = {"id": 5, "downloadId": "C" * 40, "seriesId": 9, "outputPath": "/Volumes/Alice/Downloads/complete/Y",
             "trackedDownloadState": "importBlocked", "title": "Y",
             "statusMessages": [{"messages": ["Not enough free space"]}]}
    d = {"series": [{"id": 9, "path": "/Volumes/Alice/Series/X"}], "queue": gq + [other], "rqueue": [],
         "_eps": {9: [dict(e, monitored=True) for e in eps]}}
    looked = []
    saved_give = aw.give_up_ghost

    def give_up(A_, d_, st_, q_, recs_, dry, label):
        d_["queue"][:] = [r for r in d_["queue"] if r.get("downloadId") != q_["downloadId"]]
    A = apis(aw, sonarr={("GET", "/manualimport"): lambda p, b, f: looked.append(p.get("folder")) or [],
                         ("POST", "/command"): None})
    aw.give_up_ghost = give_up
    try:
        _, err, _ = run_quiet(aw.unblock_imports, A, d, {"ghosts": {h: {"tries": 99}}}, "/Volumes/Alice/", False, "alice")
    finally:
        aw.give_up_ghost = saved_give
    check(ver, "final review: the download after a ghost given up on is still looked at",
          err is None and "/Volumes/Alice/Downloads/complete/Y" in looked, f"err={err!r} looked={looked}")

    # an unreadable state file: a dry run leaves it; a real run moves it aside, remembers that at
    # once (even when the config is broken this run) and pushes it once the config is fine
    names = ("STATE_PATH", "load_state", "save_state", "load_config", "run", "alert", "LOST")
    saved = {k: getattr(aw, k) for k in names}
    base = os.path.join(WORK, ver + "-lost")
    os.makedirs(base, exist_ok=True)
    pushed = []
    try:
        aw.STATE_PATH = os.path.join(base, "state.json")
        with open(aw.STATE_PATH, "w") as f:
            f.write('{"deferred": [1')                     # cut short
        aw.LOST = None
        st0, e0, _ = run_quiet(aw.real_load_state, True)
        dry_ok = e0 is None and st0 is None and os.path.exists(aw.STATE_PATH) and aw.LOST[0] is None
        aw.LOST = None
        aw.load_state, aw.save_state = aw.real_load_state, aw.real_save_state
        aw.alert = lambda title, msg: pushed.append(title) or 0

        def bad_config(p):
            raise aw.ConfigError("broken")
        aw.load_config, aw.run = bad_config, (lambda args, st: None)
        real_argv = sys.argv
        sys.argv = ["windarr"]
        try:
            run_quiet(aw.main)                              # moved aside; config broken
            with open(aw.STATE_PATH) as f:
                kept = json.load(f).get("state_lost")
            aw.LOST = None
            aw.load_config = lambda p: None
            run_quiet(aw.main)                              # config fine: pushed, then forgotten
            with open(aw.STATE_PATH) as f:
                after = json.load(f)
        finally:
            sys.argv = real_argv
    finally:
        for k, v in saved.items():
            setattr(aw, k, v)
    check(ver, "final review: an unreadable state: a dry run leaves it; a real run keeps the loss until it's pushed",
          dry_ok and kept and "windarr: its state file was unreadable" in pushed and "state_lost" not in after,
          f"dry_ok={dry_ok} kept={kept} pushed={pushed} after={after}")

    # a stop during an alert's push leaves it to be alerted again; nohup's ignored SIGHUP stays
    # ignored; a second Ctrl-C doesn't escape before the state is saved
    names = ("STATE_PATH", "load_state", "save_state", "load_config", "run", "alert")
    saved = {k: getattr(aw, k) for k in names}
    store = {}
    seen_hup = []
    real_argv, real_hup = sys.argv, signal.getsignal(signal.SIGHUP)
    try:
        aw.STATE_PATH = os.path.join(base, "s2.json")
        aw.load_state, aw.save_state = (lambda *a: {}), (lambda st: store.update(st))
        aw.load_config = lambda p: None
        sys.argv = ["windarr"]

        def failing(args, st):
            raise ValueError("boom")

        def stopped_alert(title, msg):
            os.kill(os.getpid(), signal.SIGTERM)
            return 0
        aw.run, aw.alert = failing, stopped_alert
        rc1, e1, _ = run_quiet(aw.main)
        flag_ok = e1 is None and rc1 == 143 and "last_error" not in store

        signal.signal(signal.SIGHUP, signal.SIG_IGN)

        def twice(args, st):
            seen_hup.append(signal.getsignal(signal.SIGHUP))
            st["deferred"] = [3]
            os.kill(os.getpid(), signal.SIGINT)
        store.clear()
        aw.run = twice
        real_log = aw.log

        def log_and_interrupt(msg, dry=False):
            if msg.startswith("stopped"):
                os.kill(os.getpid(), signal.SIGINT)        # a second Ctrl-C while it's saving
            real_log(msg, dry)
        aw.log = log_and_interrupt
        try:
            try:
                rc2, e2, _ = run_quiet(aw.main)
            except BaseException as e:     # (a stop escaping main(): the bug this checks for)
                rc2, e2 = None, e
        finally:
            aw.log = real_log
    finally:
        sys.argv = real_argv
        signal.signal(signal.SIGHUP, real_hup)
        for k, v in saved.items():
            setattr(aw, k, v)
    # an early exit (a config problem by hand) puts the signal handlers back
    names = ("STATE_PATH", "load_state", "save_state", "load_config")
    saved = {k: getattr(aw, k) for k in names}
    before_term = signal.getsignal(signal.SIGTERM)
    real_argv = sys.argv
    try:
        aw.STATE_PATH = os.path.join(base, "s3.json")
        aw.load_state, aw.save_state = (lambda *a: {}), (lambda st: None)

        def broken(p):
            raise aw.ConfigError("broken")
        aw.load_config = broken
        sys.argv = ["windarr", "--release"]              # by hand
        rc3, e3, _ = run_quiet(aw.main)
        after_term = signal.getsignal(signal.SIGTERM)
    finally:
        sys.argv = real_argv
        for k, v in saved.items():
            setattr(aw, k, v)
    check(ver, "final review: an early exit puts the signal handlers back",
          e3 is None and rc3 == 1 and after_term == before_term, f"rc={rc3} err={e3!r} {before_term} -> {after_term}")
    check(ver, "final review: a stop during an alert's push leaves it unalerted (pushed again next run)", flag_ok,
          f"rc={rc1} err={e1!r} store={store}")
    check(ver, "final review: nohup's ignored SIGHUP stays ignored; a second Ctrl-C doesn't escape the save",
          seen_hup == [signal.SIG_IGN] and e2 is None and rc2 == 130 and store.get("deferred") == [3],
          f"hup={seen_hup} rc={rc2} err={e2!r} store={store}")


def t_blocked_imports(aw, ver):
    """A finished download Sonarr/Radarr won't import is replaced after BLOCKED, unless it's a setup problem."""
    if not hasattr(aw, "blocked_imports"):
        return check(ver, "blocked imports: replaced after a while", False, "not in this version")
    now = time.time()
    vol = os.path.join(WORK, ver, "blocked") + "/"
    out = vol + "Downloads/complete/Show.S01E05"
    os.makedirs(out, exist_ok=True)

    def rec(qid="11", dl="D1", msg="No files found are eligible for import", path=out, app="sonarr", left=0):
        q = {"id": int(qid), "downloadId": dl, "trackedDownloadState": "importBlocked", "sizeleft": left,
             "outputPath": path, "statusMessages": [{"messages": [msg]}], "title": "Show.S01E05", "indexer": "IdxA"}
        q.update({"seriesId": 10, "episodeId": 5} if app == "sonarr" else {"movieId": 20})
        return q

    def case(queue=(), rqueue=(), since_h=7, st=None, blocked=6 * 3600):
        d = {"series": [{"id": 10, "title": "Show", "path": vol + "Series/Show"}], "movies": [{"id": 20, "title": "M"}],
             "queue": list(queue), "rqueue": list(rqueue),
             "_eps": {10: [{"id": 5, "seasonNumber": 1, "episodeNumber": 5, "monitored": True}]}}
        st = st if st is not None else {"blocked_since": {q["downloadId"]: now - since_h * 3600
                                                         for q in list(queue) + list(rqueue)}}
        A = apis(aw, sonarr={("DELETE", "/queue/11"): None}, radarr={("DELETE", "/queue/21"): None})
        sent = []
        saved_b, aw.BLOCKED = aw.BLOCKED, blocked
        aw.notify = lambda title, body, urgent=False: sent.append(title)
        try:
            res, err, out_ = run_quiet(aw.blocked_imports, A, d, st, vol, False, "alice", {10}, {20})
        finally:
            aw.BLOCKED = saved_b
            aw.notify = lambda title, body, urgent=False: None
        dels = [(app, c[1], c[2]) for app in ("sonarr", "radarr") for c in A[app].calls if c[0] == "DELETE"]
        return res, err, dels, d, st, sent, out_

    # blocked 7 h: removed and blocklisted; its episode searched again; out of the run's queue
    res, err, dels, d, st, sent, out_ = case([rec()])
    check(ver, "blocked imports: a download Sonarr refuses to import for 6+ h is removed and blocklisted",
          err is None and res is True and dels == [("sonarr", "/queue/11", {"removeFromClient": "true",
                                                    "blocklist": "true", "skipRedownload": "true"})]
          and not d["queue"] and "5" not in st.get("searched", {}) and "D1" not in st["blocked_since"]
          and st.get("fakes", {}).get("ep:5"), f"err={err!r} res={res} dels={dels} st={st}\n{out_}")
    # blocked 1 h: waits; a free-space block is unblock_imports'; still downloading isn't blocked
    for name, q, h in (("not long enough", rec(), 1), ("free space", rec(msg="Not enough free space"), 7),
                       ("still downloading", rec(left=1000), 7)):
        res, err, dels, *_ = case([q], since_h=h)
        check(ver, f"blocked imports: left alone ({name})", err is None and not res and not dels, f"err={err!r} dels={dels}")
    # its folder can't be read, or the reason is about access: a setup problem, pushed once, left alone
    for q in (rec(path=vol + "Downloads/complete/gone"), rec(msg="Access to the path is denied")):
        st = {"blocked_since": {"D1": now - 7 * 3600}}
        res, err, dels, d, st, sent, _ = case([q], st=st)
        res2, err2, dels2, _, st, sent2, _ = case([q], st=st)
        check(ver, f"blocked imports: a setup problem ({q['statusMessages'][0]['messages'][0][:25]}) is pushed once",
              err is None and not dels and not dels2 and sent == ["windarr: a download can't be imported"] and not sent2,
              f"err={err!r} dels={dels} sent={sent} sent2={sent2}")
    # a movie the same way; off with blocked_import_hours = 0; the clock starts when first seen
    res, err, dels, *_ = case(rqueue=[rec(qid="21", dl="D2", app="radarr")])
    check(ver, "blocked imports: a movie Radarr refuses to import is removed too",
          err is None and res is True and dels and dels[0][:2] == ("radarr", "/queue/21"), f"err={err!r} dels={dels}")
    res, err, dels, *_ = case([rec()], blocked=0)
    check(ver, "blocked imports: off with blocked_import_hours = 0", err is None and not res and not dels, f"{dels}")
    res, err, dels, d, st, *_ = case([rec()], st={})
    check(ver, "blocked imports: the clock starts when it's first seen blocked",
          err is None and not dels and abs(st["blocked_since"]["D1"] - now) < 60, f"st={st}")
    # a just-aired episode held for its TBA title waits 54 h, not 6; an access problem late in a long
    # message is still one
    res, err, dels, *_ = case([rec(msg="Episode has a TBA title and recently aired")], since_h=7)
    res2, err2, dels2, *_ = case([rec(msg="Episode has a TBA title and recently aired")], since_h=55)
    check(ver, "blocked imports: a TBA-title hold waits 54 h", err is None and not dels and err2 is None and dels2,
          f"{dels} {dels2}")
    long_msg = "; ".join(["Not an upgrade for existing episode file(s)"] * 8 + ["Access to the path is denied"])
    res, err, dels, d, st, sent, _ = case([rec(msg=long_msg)])
    check(ver, "blocked imports: an access problem late in a long message is a setup problem",
          err is None and not dels and sent, f"dels={dels} sent={sent}")
    # forgotten once it isn't blocked any more
    q = dict(rec(), trackedDownloadState="importPending")
    res, err, dels, d, st, *_ = case([q], st={"blocked_since": {"D1": now - 3600}})
    check(ver, "blocked imports: the clock is forgotten once it's no longer blocked",
          err is None and st["blocked_since"] == {}, f"st={st}")


def t_api_errors(aw, ver):
    """App error answers are util.ApiError: the handlers around app calls take those (and outages)
    only, so a bug surfaces; a plugin adapter's plain RuntimeError still counts as an error answer."""
    if not hasattr(aw, "ApiError"):
        return check(ver, "api errors: handlers take app error answers only", False, "not in this version")
    # a bug in a grab (here: a plain RuntimeError, as Python raises for one) isn't taken for a failed grab
    def buggy(p, b, f):
        raise RuntimeError("dictionary changed size during iteration")
    A = apis(aw, sonarr={("POST", "/release"): buggy})
    _, err, out = run_quiet(aw.grab_pack, A["sonarr"], {}, False, "alice", "10:1", 10,
                            {"guid": "g", "indexerId": 1, "title": "P"}, {}, "grabbing P")
    check(ver, "api errors: a bug in a pack grab surfaces (alerted), not 'retrying in an hour'",
          type(err) is RuntimeError and "retrying" not in out, f"err={err!r}\n{out}")
    # an app's error answer still is
    def answer(p, b, f):
        raise aw.ApiError("Sonarr POST /release: HTTP 500")
    A = apis(aw, sonarr={("POST", "/release"): answer})
    ok, err, out = run_quiet(aw.grab_pack, A["sonarr"], {}, False, "alice", "10:1", 10,
                             {"guid": "g", "indexerId": 1, "title": "P"}, {}, "grabbing P")
    check(ver, "api errors: an app's error answer in a pack grab is logged and retried",
          err is None and ok is False and "retrying in an hour" in out, f"err={err!r} ok={ok}\n{out}")

    # an adapter's error answer (util.ApiError) skips the extras for the run; a plain RuntimeError is a bug
    class Plug:
        kind, name, partial_suffix = "torrent", "Plug", ""

        def __init__(self, exc):
            self.exc = exc

        def torrents(self):
            raise self.exc("Plug: the client said no")

    t, err, _ = run_quiet(aw.torrents, {"torrent": Plug(aw.ApiError)}, {})
    t2, err2, _ = run_quiet(aw.torrents, {"torrent": Plug(RuntimeError)}, {})
    check(ver, "api errors: an adapter's ApiError skips its extras for the run; a plain RuntimeError surfaces",
          err is None and t is None and type(err2) is RuntimeError, f"err={err!r} t={t} err2={err2!r}")

os.path.ismount = lambda p: True   # the test folders stand in for mounted volumes

# ------------------------------------------------------------------ ahead_hours (2026-12-08)
def t_ahead_hours(aw, ver):
    if not hasattr(aw, "AHEAD_HOURS"):
        return check(ver, "ahead_hours: the window keeps hours, not episodes", False, "no AHEAD_HOURS")
    saved = aw.AHEAD, aw.AHEAD_HOURS
    aw.AHEAD, aw.AHEAD_HOURS = None, 3.0
    try:
        def ahead(name, series_runtime, ep_runtime=None, n=12):
            vol, d, st = window_setup(aw, ver, name, 500e9, [], [], [(100 + i, i, True) for i in range(1, n + 1)])
            d["series"][0]["runtime"] = series_runtime
            for e in d["_eps"][10]:
                if ep_runtime is not None:
                    e["runtime"] = ep_runtime
            A = apis(aw, sonarr={("PUT", "/episode/monitor"): None, ("POST", "/command"): None})
            cfg = {"volume": vol, "jellyfin_user": "alice", "seerr_id": 3}
            _, err, out = run_quiet(windowed(aw), A, d, st, False, "alice", cfg, set(), [], None)
            kept = sorted(set(range(101, 101 + n)) - set(st.get("deferred", [])))
            return err, kept, out
        for runtime, want in ((20, 9), (60, 3), (45, 4), (24, 8), (200, 1)):
            err, kept, out = ahead(f"h{runtime}", runtime)
            check(ver, f"ahead_hours: 3 hours of {runtime}-minute episodes is the next {want}",
                  err is None and kept == list(range(101, 101 + want)), f"err={err!r} kept={kept}\n{out}")
        err, kept, out = ahead("hep", 50, ep_runtime=30)
        check(ver, "ahead_hours: an episode's own runtime goes before the series'",
              err is None and kept == list(range(101, 107)), f"err={err!r} kept={kept}\n{out}")
        err, kept, out = ahead("hnone", 0, ep_runtime=0)
        check(ver, "ahead_hours: no runtime anywhere counts 45 minutes",
              err is None and kept == list(range(101, 105)), f"err={err!r} kept={kept}\n{out}")
        # the next season joins once the 3 hours reach past this one (4 left > next_season_at 2)
        def seasons(name):
            vol, d, st = window_setup(aw, ver, name, 500e9, [], [], [(100 + i, i, True) for i in range(1, 5)])
            d["series"][0]["runtime"] = 20
            d["_eps"][10] += [{"id": 200 + i, "seasonNumber": 2, "episodeNumber": i, "monitored": True,
                               "hasFile": False, "airDateUtc": iso(time.time() - 300 * 86400)} for i in range(1, 7)]
            A = apis(aw, sonarr={("PUT", "/episode/monitor"): None, ("POST", "/command"): None})
            cfg = {"volume": vol, "jellyfin_user": "alice", "seerr_id": 3}
            _, err, out = run_quiet(windowed(aw), A, d, st, False, "alice", cfg, set(), [], None)
            return err, sorted((set(range(101, 105)) | set(range(201, 207))) - set(st.get("deferred", []))), out
        err, kept, out = seasons("hseason")
        check(ver, "ahead_hours: the next season joins once the hours reach past the current one",
              err is None and kept == [101, 102, 103, 104, 201, 202, 203, 204, 205], f"err={err!r} kept={kept}\n{out}")
        aw.AHEAD = 3
        err, kept, out = seasons("hseason3")
        check(ver, "ahead_hours: with ahead = 3 the next season still waits for 2 left",
              err is None and kept == [101, 102, 103], f"err={err!r} kept={kept}\n{out}")

        # room for a download when the shows' fronts differ in length (room_at)
        def item(eid, rank, size, ahead, on=True, mins=20):
            return {"e": {"id": eid}, "rank": rank, "pos": rank * mins, "size": size, "ahead": ahead, "in": on}
        anime = {"items": [item(300 + r, r, 0.5e9, True) for r in range(9)]}           # 9 short episodes
        long_ = {"items": [item(400, 0, 4e9, True, mins=200)]
                 + [item(400 + r, r, 3e9, False, on=False, mins=200) for r in range(1, 4)]}
        movie = [{"size": 2e9, "in": True}]
        room = aw.room_at([anime, long_], movie, 20e9, 1, 1, {401, 402, 403})
        check(ver, "ahead_hours: a download past its show's front comes after every show's whole front and the movies",
              room == 20e9 - 4.5e9 - 4e9 - 2e9, f"room={room / 1e9}")
        long_kept = {"items": [item(400, 0, 4e9, True, mins=200)]
                     + [item(400 + r, r, 3e9, False, mins=200) for r in range(1, 4)]}

        # short of room: what's furthest ahead in viewing time goes first, and shows get room by
        # minutes ahead (20-min A has E1-E3 + E4-E6 on disk; 60-min B has E2-E3 on disk, E1 missing)
        def tight(name, free):
            vol = os.path.join(WORK, ver, name) + "/"
            now = time.time()
            eps = {10: [], 11: []}
            for sid, t, n_eps, on_disk in ((10, "A", 6, range(1, 7)), (11, "B", 3, (2, 3))):
                for n in range(1, n_eps + 1):
                    e = {"id": sid * 10 + n, "seasonNumber": 1, "episodeNumber": n, "monitored": True,
                         "hasFile": False, "airDateUtc": iso(now - 400 * 86400)}
                    os.makedirs(vol + f"Series/{t}", exist_ok=True)
                    if n in on_disk:
                        path = vol + f"Series/{t}/e{n}.mkv"
                        open(path, "w").close()
                        e.update(hasFile=True, episodeFile={"id": 900 + sid * 10 + n, "path": path, "size": 1e9})
                    eps[sid].append(e)
            d = {"series": [{"id": sid, "tags": [1], "path": vol + "Series/" + t, "title": t, "runtime": rt,
                             "qualityProfileId": 9, "tvdbId": sid, "monitored": True, "seasons": []}
                            for sid, t, rt in ((10, "A", 20), (11, "B", 60))],
                 "tags": {"alice": 1}, "rtags": {}, "queue": [], "rqueue": [], "movies": [], "requests": [],
                 "roots": [{"path": vol + "Series", "freeSpace": free}], "played": {"alice": []},
                 "tv_requests": {}, "_eps": eps, "_torrents": [], "deleted": [], "deleted_until": iso(now)}
            routes = {("PUT", "/episode/monitor"): None, ("POST", "/command"): None}
            routes.update({("DELETE", f"/episodefile/{900 + i}"): None for i in range(100, 120)})
            A = apis(aw, sonarr=routes)
            cfg = {"volume": vol, "jellyfin_user": "alice", "seerr_id": 3, "margin": 5e9}
            _, err, out = run_quiet(windowed(aw), A, d, {"searched": {}, "deferred": []}, False, "alice", cfg,
                                    set(), [], None)
            return err, sorted(int(c[1].rsplit("/", 1)[1]) - 900 for c in A["sonarr"].calls if c[0] == "DELETE"), out
        aw.AHEAD, aw.AHEAD_HOURS = None, 1.0
        err, deleted, out = tight("htight", 3.5e9)
        check(ver, "ahead_hours: short of room, the file furthest ahead in viewing time is deleted first",
              err is None and deleted == [113], f"err={err!r} deleted={deleted}\n{out}")
        aw.AHEAD_HOURS = 3.0
        room = aw.room_at([anime, long_kept], movie, 20e9, 0, 4, {304, 305, 306, 307, 308})
        check(ver, "ahead_hours: a download inside its front doesn't count another show's episodes kept past its front",
              room == 20e9 - 2e9 - 4e9, f"room={room / 1e9}")

        aw.AHEAD = 2
        err, kept, out = ahead("hcount", 20)
        check(ver, "ahead_hours: [window] ahead still sets a fixed count of episodes",
              err is None and kept == [101, 102], f"err={err!r} kept={kept}\n{out}")
    finally:
        aw.AHEAD, aw.AHEAD_HOURS = saved

    if not hasattr(aw, "real_load_config"):
        return
    names = ("USERS", "AHEAD", "AHEAD_HOURS", "SEERR_SETTINGS", "NTFY_URL")
    keep = {k: getattr(aw, k) for k in names}
    try:
        path = os.path.join(WORK, ver + "-ahead.toml")
        base = ('[users.x]\nvolume = "/Volumes/X"\ndownloads = "/Volumes/X/Downloads"\njellyfin_user = "x"\nseerr_id = 4\n'
                '[seerr]\nsettings = "~/s.json"\n' + ntfy_section(aw) + 'url = "https://ntfy.sh/t"\n[window]\n')
        for body, ok, want in (("ahead_hours = 1.5\n", True, (None, 1.5)), ("ahead = 4\n", True, (4, 3.0)),
                               ("ahead = 4\nahead_hours = 2\n", False, None), ("ahead_hours = 0\n", False, None)):
            with open(path, "w") as f:
                f.write(base + body)
            _, err, _ = run_quiet(aw.real_load_config, path)
            got = (aw.AHEAD, aw.AHEAD_HOURS)
            check(ver, f"ahead_hours: config {body.strip()!r} {'loads' if ok else 'is refused'}",
                  (err is None and got == want) if ok else (err is not None and ("not both" in str(err) or "above 0" in str(err))),
                  f"err={err!r} got={got}")
    finally:
        for k, v in keep.items():
            setattr(aw, k, v)


# ------------------------------------------------------------------ one Sonarr/Radarr per user (0.7)
def t_instances(aw, ver):
    if not hasattr(aw, "user_state"):
        return check(ver, "instances: each user has their own Sonarr/Radarr", False, "not in this version")
    now = time.time()
    old = iso(now - 30 * 86400)
    saved = {k: getattr(aw, k) for k in ("USERS", "SHARED_VOLUME", "SEERR_SETTINGS", "make_apis", "check_setup",
                                         "STATE_PATH", "load_state", "save_state", "load_config")}
    real_ismount = os.path.ismount
    try:
        _t_instances(aw, ver, now, old)
    finally:
        os.path.ismount = real_ismount
        for k, v in saved.items():
            setattr(aw, k, v)


def _t_instances(aw, ver, now, old):
    base = os.path.join(WORK, ver, "inst")
    vols = {u: os.path.join(base, u) + "/" for u in ("alice", "bob", "carol")}
    aw.USERS = {u: {"volume": vols[u], "downloads": (vols[u] + "Downloads/",), "jellyfin_user": u, "seerr_id": i,
                    "sonarr": f"Sonarr {u}", "radarr": None} for u, i in (("alice", 3), ("bob", 2), ("carol", 1))}
    aw.SHARED_VOLUME = None

    # make_apis: each user's own servers, by name or id; one Seerr doesn't have is a setup problem
    seerr_json = os.path.join(WORK, ver + "-inst-seerr.json")

    def make(sonarr, radarr):
        with open(seerr_json, "w") as f:
            json.dump({"sonarr": sonarr, "radarr": radarr, "main": {"apiKey": "k"}, "jellyfin": {"apiKey": "k"}}, f)
        aw.SEERR_SETTINGS = seerr_json
        return run_quiet(aw.real_make_apis)[:2]
    srv = lambda i, name, port: {"id": i, "name": name, "hostname": "localhost", "port": port, "apiKey": f"k{i}"}
    users = aw.USERS
    aw.USERS = {"alice": dict(users["alice"], radarr=0), "bob": dict(users["bob"], sonarr=1)}
    A, err = make([srv(0, "Sonarr alice", 8989), srv(1, "Sonarr bob", 8990)], [srv(0, "Radarr", 7878)])
    ok = err is None and A["users"]["alice"]["sonarr_id"] == 0 and A["users"]["bob"]["sonarr_id"] == 1 \
        and A["users"]["bob"]["sonarr"].base == "http://localhost:8990/api/v3" and A["users"]["bob"]["radarr"] is None \
        and A["users"]["alice"]["radarr_id"] == 0 and "sonarr" not in A
    aw.USERS = {"alice": users["alice"], "bob": dict(users["bob"], sonarr="Sonarr Bobby")}
    _, err2 = make([srv(0, "Sonarr alice", 8989), srv(1, "Sonarr bob", 8990)], [])
    aw.USERS = users
    check(ver, "instances: make_apis finds each user's servers by name or id; an unknown one is a setup problem",
          ok and isinstance(err2, aw.SetupProblem) and "seerr:sonarr:bob:server" in err2.sig, f"err={err!r} {err2!r}")

    # requests belong to the instance they went to (serverId), whoever made them; one without a
    # server to its requester's instance; with one user, to them
    ids = {"alice": {"sonarr": True, "sonarr_id": 1, "radarr": True, "radarr_id": 1},
           "bob": {"sonarr": True, "sonarr_id": 2, "radarr": None, "radarr_id": None}}
    req = lambda rid, sid, who, typ="tv", **kw: dict({"id": rid, "type": typ, "serverId": sid, "requestedBy": {"id": who}}, **kw)
    reqs = [req(1, 2, 3), req(2, None, 2), req(3, None, 3), req(4, None, 99), req(5, 7, 3), req(6, 1, 2, "movie"),
            req(7, None, 2, "movie"), req(8, 1, 3, is4k=True)]
    got = [aw.owner_of_request(r, ids) for r in reqs]
    with only_users(aw, "alice"):
        one = aw.owner_of_request(req(9, None, 99), {"alice": ids["alice"]})
    check(ver, "instances: a request is the user's whose server it went to; no server: its requester's",
          got == ["bob", "bob", "alice", None, None, "alice", None, None] and one == "alice", f"{got} one={one}")

    # the whole run: alice and bob both have show X (the same Sonarr ids too), and both asked for S1
    # in their own instance; alice also asked for S2, but that request went to bob's instance. Each
    # window works on its own copy, with the requests of its own instance
    os.path.ismount = lambda p: True
    for v in vols.values():
        os.makedirs(v + "Series/X", exist_ok=True)

    def instance(label, down=False, queue=()):
        vol = vols[label]
        eps = [{"id": 100 + n + 3 * (s - 1), "seasonNumber": s, "episodeNumber": n, "monitored": True, "hasFile": False,
                "airDateUtc": iso(now - 400 * 86400)} for s in (1, 2) for n in (1, 2, 3)]
        series = [{"id": 10, "tvdbId": 500, "title": "X", "path": vol + "Series/X", "tags": [], "monitored": True,
                   "runtime": 50, "qualityProfileId": 9, "status": "ended",
                   "seasons": [{"seasonNumber": n, "monitored": True, "statistics": {"episodeCount": 3}} for n in (1, 2)]}]

        def series_list(p, b, f):
            if down:
                raise aw.Outage(f"Sonarr ({label}) unreachable: ConnectionRefusedError")
            return series
        U = apis(aw, sonarr={("GET", "/series"): series_list, ("GET", "/tag"): [{"label": "no-window", "id": 9}],
                             ("GET", "/queue"): {"records": list(queue)},
                             ("GET", "/rootfolder"): [{"path": vol + "Series", "freeSpace": 100e9}],
                             ("GET", "/episode"): lambda p, b, f: json.loads(json.dumps(eps)),
                             ("GET", "/history/since"): [], ("PUT", "/episode/monitor"): None,
                             ("POST", "/command"): None, ("DELETE", "/queue/77"): None})
        U["radarr"] = None             # (TV only)
        return U
    seasons = lambda *ns: [{"seasonNumber": n} for n in ns]
    requests = [req(1, 1, 3, media={"tvdbId": 500}, status=2, seasons=seasons(1), createdAt=old, updatedAt=old),
                req(2, 2, 2, media={"tvdbId": 500}, status=2, seasons=seasons(1), createdAt=old, updatedAt=old),
                req(3, 2, 3, media={"tvdbId": 500}, status=2, seasons=seasons(2), createdAt=old, updatedAt=old)]

    def whole_run(down=(), unmounted=(), st=None, queues=None, qbit=None, tweak=None, main=None, check_fn=None,
                  reqs=None, dry=False):
        own = {u: instance(u, down=u in down, queue=(queues or {}).get(u, ())) for u in ("alice", "bob", "carol")}
        reqs = json.loads(json.dumps(requests if reqs is None else reqs))   # (a run may update them in place)
        A = apis(aw, seerr={("GET", "/request"): {"results": reqs, "pageInfo": {"results": len(reqs)}},
                            ("GET", "/media"): {"results": [], "pageInfo": {"results": 0}},
                            # (alice is a Seerr admin: her S2 request in bob's instance is on purpose)
                            ("GET", "/user/3"): {"permissions": 2}, ("GET", "/user/2"): {"permissions": 0},
                            ("GET", "/user/1"): {"permissions": 0}},
                 jf={("GET", "/Users"): [{"Name": u, "Id": u} for u in own]} |
                    {("GET", f"/Users/{u}/Items"): {"Items": []} for u in own}, qbit=qbit)
        if tweak:
            tweak(own, A)
        F = full(A, own)
        aw.make_apis, aw.check_setup = (lambda: F), (check_fn or (lambda A, st, dry, *a: {}))
        os.path.ismount = lambda p: not any(p.rstrip("/") == vols[u].rstrip("/") for u in unmounted)
        st = st if st is not None else {}
        if main is not None:            # through main(): "tty" by hand, "job" as the scheduled job
            return (own,) + main_run(st, by_hand=main == "tty")
        args = type("Args", (), {"release": False, "undrop": None, "dry_run": dry, "verbose": False,
                                 "migrate_state": None})()
        _, err, out = run_quiet(aw.run, args, st)
        return own, st, err, out

    class Tty(io.StringIO):
        def isatty(self):
            return True

    def main_run(store, by_hand):
        """main() on state `store` (saved back into it): (state, exit code, output)."""
        aw.load_state = lambda *a: json.loads(json.dumps(store))
        aw.save_state = lambda x: store.clear() or store.update(json.loads(json.dumps(x)))
        aw.load_config = lambda p: None
        # (a lock of its own each time: an earlier run's lock file may wait for the garbage collector)
        aw.STATE_PATH = os.path.join(WORK, f"{ver}-inst-main-{time.time()}", "state.json")
        buf, real = (Tty() if by_hand else io.StringIO()), sys.argv
        sys.argv = ["windarr"]
        try:
            with contextlib.redirect_stdout(buf):
                rc = aw.main()
        finally:
            sys.argv = real
        return store, rc, buf.getvalue()

    def monitor_calls(own, u, value):
        return sorted(i for c in own[u]["sonarr"].calls if c[:2] == ("PUT", "/episode/monitor")
                      and c[3]["monitored"] is value for i in c[3]["episodeIds"])

    def season_searches(own, u):
        return [c[3].get("seasonNumber") for c in own[u]["sonarr"].calls
                if c[:2] == ("POST", "/command") and c[3]["name"] == "SeasonSearch"]
    own, st, err, out = whole_run()
    users = st.get("users", {})

    def wanted(u):                      # (S2's episodes a window still wants: deferred, or searched)
        x = users.get(u, {})
        return sorted({104, 105, 106} & (set(x.get("deferred", [])) | {int(k) for k in x.get("searched", {})}))
    check(ver, "instances: the same show in two users' instances: each window acts on its own copy, with its own requests",
          err is None and season_searches(own, "alice") == [1] and season_searches(own, "bob") == [1]
          and monitor_calls(own, "alice", False) == [104, 105, 106] and "alice: unmonitor (season not requested" in out
          and wanted("alice") == [] and wanted("bob") == [104, 105, 106] and "bob: unmonitor (season not" not in out
          and "deferred" not in st, f"err={err!r} users={users}\n{out}")
    check(ver, "instances: each user's state holds what's about their instance; the run's own stays global",
          users.get("alice", {}).get("requests_done") == [1] and users.get("bob", {}).get("requests_done") == [2, 3]
          and users.get("carol", {}).get("requests_done") == [] and all(users[u].get("baseline_done") for u in users)
          and st.get("fp") and "searched" in users.get("alice", {}) and "searched" not in st and "jf_uids" in st,
          f"st={st}")

    # one user's instance down: the others' windows still run, and the run ends with the outage;
    # with a real error in another user's window too, that error is what the run reports
    own, st, err, out = whole_run(down=("carol",))
    users = st.get("users", {})
    check(ver, "instances: one user's unreachable instance leaves the others running (the run reports the outage)",
          isinstance(err, aw.Outage) and "carol" in str(err) and season_searches(own, "alice") == [1]
          and season_searches(own, "bob") == [1] and not users.get("carol")
          and users.get("alice", {}).get("baseline_done"), f"err={err!r} st={st}\n{out}")
    # ... and while it stays down, the next runs stop after gathering (no full run every minute), still
    # reporting the outage; once it's back, a full run
    own2, st, err2, _ = whole_run(down=("carol",), st=st)
    busy = [c[:2] for c in own2["alice"]["sonarr"].calls if c[0] != "GET" or c[1] == "/episode"]
    own3, st, err3, _ = whole_run(st=st)
    check(ver, "instances: while one user's instance stays down, the others aren't run in full every minute",
          isinstance(err2, aw.Outage) and "carol" in str(err2) and not busy and err3 is None
          and season_searches(own3, "carol") == [1], f"err2={err2!r} busy={busy} err3={err3!r}")
    # an outage re-monitoring one user's stale episodes is theirs: the users after them still run
    def stale_down(own, A):
        def put(p, b, f):
            if 999 in b["episodeIds"]:
                raise aw.Outage("Sonarr (alice) unreachable: timed out")
        own["alice"]["sonarr"].routes[("PUT", "/episode/monitor")] = put
    own, st, err, out = whole_run(st={"users": {"alice": {"deferred": [999]}}}, tweak=stale_down)
    check(ver, "instances: an outage re-monitoring one user's episodes leaves the users after them running",
          isinstance(err, aw.Outage) and getattr(err, "windarr_user", None) == "alice"
          and season_searches(own, "bob") == [1] and season_searches(own, "carol") == [1], f"err={err!r}\n{out}")
    # a postponed window (a download removed: the next run plans with real numbers) still marks the
    # user's requests as looked at
    q = {"id": 77, "downloadId": "Q77", "seriesId": 10, "episodeId": 104, "size": 1e9, "sizeleft": 1e9, "title": "X.S02E01",
         "protocol": "usenet", "trackedDownloadState": "downloading"}
    own, st, err, out = whole_run(queues={"alice": [q]})
    check(ver, "instances: a user's requests count as looked at when their window was postponed (baseline_done)",
          err is None and any(c[:2] == ("DELETE", "/queue/77") for c in own["alice"]["sonarr"].calls)
          and st["users"]["alice"].get("baseline_done") is True, f"err={err!r} st={st.get('users', {}).get('alice')}\n{out}")
    # the torrent client is everyone's: its stall clocks are global, and "isn't downloading anything" is
    # pushed once, not once per user
    stalled = [{"hash": h, "name": h, "state": "stalledDL", "progress": 0.5, "amount_left": 5e8, "dlspeed": 0,
                "upspeed": 0, "content_path": "/elsewhere/" + h, "save_path": "/elsewhere"} for h in ("h1", "h2")]
    sent, saved_stall = [], aw.STALL
    aw.notify = lambda title, body, urgent=False: sent.append(title)
    aw.STALL = 1e-9                     # (a stall at once: the second run finds both stuck since the first)
    try:
        st = {"adapters_in_use": {"torrent": "QBittorrent", "usenet": None}}
        for _ in range(2):
            st.pop("fp", None)
            own, st, err, out = whole_run(st=st, qbit={("GET", "/torrents/info"): stalled})
    finally:
        aw.notify = lambda title, body, urgent=False: None
        aw.STALL = saved_stall
    stuck = [t for t in sent if "isn't downloading anything" in t]
    check(ver, "instances: the shared torrent client's stall clocks are global; its 'stuck' push goes out once",
          err is None and len(stuck) == 1 and st.get("stall_stuck_alerted") is True
          and set(st.get("torrent_progress", {})) == {"H1", "H2"},
          f"err={err!r} sent={sent}\n{out}")
    # only run() scans the torrent client: when its scan breaks (a bug), the windows don't scan it
    # again with their user's state, they go on with "not stuck"
    real_scan = aw.stall_scan

    def broken_scan(*a):
        raise RuntimeError("scan bug")
    aw.stall_scan = broken_scan
    try:
        st = {"adapters_in_use": {"torrent": "QBittorrent", "usenet": None}}
        own, st, err, out = whole_run(st=st, qbit={("GET", "/torrents/info"): stalled})
    finally:
        aw.stall_scan = real_scan
    check(ver, "instances: only run() scans the torrent client; the windows only read its answer",
          isinstance(err, RuntimeError) and "scan bug" in str(err)
          and all(season_searches(own, u) == [1] for u in ("alice", "bob", "carol"))
          and not any("torrent_progress" in x for x in st.get("users", {}).values()), f"err={err!r}\n{out}")
    # by hand, an outage names every user left out (one whose instance couldn't be read, one whose
    # window an outage stopped), and the run went on for the others only
    def bob_times_out(own, A):
        def hist(p, b, f):
            raise aw.Outage("Sonarr (bob) unreachable: timed out")
        own["bob"]["sonarr"].routes[("GET", "/history/since")] = hist
    _, _, rc, out = whole_run(down=("alice",), tweak=bob_times_out, main="tty")
    check(ver, "instances: by hand, an outage names everyone left out, and the run went on for the others",
          rc == 1 and "left out: alice, bob; the run went on for carol" in out and "nothing done" not in out, out)
    # a real error outranking another user's outage doesn't reset that outage's clock: it's pushed once
    # it has lasted 15 minutes, and not again while it goes on
    sent = []
    aw.notify = lambda title, body, urgent=False: sent.append(title) or True
    try:
        _, st1, _, o1 = whole_run(st={"outage_since": now - 1200}, down=("alice",), unmounted=("bob",), main="job")
        after1 = dict(st1)
        _, st1, _, o2 = whole_run(st=st1, down=("alice",), main="job")
        pushed1 = list(sent)
        sent.clear()
        _, st2, _, _ = whole_run(st={"outage_since": now - 3600, "outage_alerted": True}, down=("alice",),
                                 unmounted=("bob",), main="job")
        _, st2, _, _ = whole_run(st=st2, down=("alice",), main="job")
        pushed2 = list(sent)
    finally:
        aw.notify = lambda title, body, urgent=False: None
    reached = lambda pushes: [t for t in pushes if "can't be reached" in t]
    check(ver, "instances: another user's real error doesn't reset an outage: pushed once after 15 min, then not again",
          len(reached(pushed1)) == 1 and after1.get("outage_alerted") is True and "windarr failed" in pushed1
          and st1.get("outage_alerted") is True and not reached(pushed2) and st2.get("outage_alerted") is True
          and st2.get("outage_since", now) < now - 3000, f"pushed1={pushed1} pushed2={pushed2}\n{o1}\n{o2}")
    # two real errors, one of them carrying an outage it outranked: the outage still keeps its clock.
    # alice's instance is unreachable; bob's answers 401, in the setup check (the run's check error)
    # and in his gathering (his error, carrying alice's outage)
    def bob_401(own, A):
        def series(p, b, f):
            raise ApiErr("Sonarr (bob) GET /series: HTTP 401")
        own["bob"]["sonarr"].routes[("GET", "/series")] = series

    def check_401(A, st, dry, *a):
        raise ApiErr("Sonarr (bob) GET /config/mediamanagement: HTTP 401")
    sent = []
    aw.notify = lambda title, body, urgent=False: sent.append(title) or True
    try:
        _, st3, _, o3 = whole_run(st={"outage_since": now - 1200}, down=("alice",), tweak=bob_401, check_fn=check_401,
                                  main="job")
        _, st3, _, o4 = whole_run(st=st3, down=("alice",), tweak=bob_401, check_fn=check_401, main="job")
    finally:
        aw.notify = lambda title, body, urgent=False: None
    check(ver, "instances: an outage carried by one of two real errors keeps its clock: pushed once after 15 min",
          len(reached(sent)) == 1 and st3.get("outage_alerted") is True and st3.get("outage_since", now) < now - 1000,
          f"sent={sent} st={ {k: st3.get(k) for k in ('outage_since', 'outage_alerted', 'last_error')} }\n{o3}\n{o4}")
    # by hand: a user whose window ran isn't named "left out" because another user's outage was merged
    # into their own (later) error
    def alice_out_bob_bug(own, A):
        def hist(p, b, f):
            raise aw.Outage("Sonarr (alice) unreachable: timed out")
        own["alice"]["sonarr"].routes[("GET", "/history/since")] = hist

        def put(p, b, f):
            if 999 in b["episodeIds"]:
                raise ValueError("a bug after bob's window")
        own["bob"]["sonarr"].routes[("PUT", "/episode/monitor")] = put
    own, _, _, out = whole_run(st={"users": {"bob": {"deferred": [999]}}}, tweak=alice_out_bob_bug, main="tty")
    check(ver, "instances: by hand, only users left out for their own outage are named",
          season_searches(own, "bob") == [1] and "left out: alice; the run went on for bob, carol" in out, out)
    # ... and a user whose window an outage stopped stays "left out" when a later step of theirs hits a
    # real error (stuck_regrabs here)
    def alice_out_then_bug(own, A):
        def hist(p, b, f):
            if str(p.get("eventType")) == "1":
                raise ValueError("a bug in a later step")
            raise aw.Outage("Sonarr (alice) unreachable: timed out")
        own["alice"]["sonarr"].routes[("GET", "/history/since")] = hist
    _, _, _, out = whole_run(st={"torrent_clients_without_adapter": ["sonarr:T"]}, tweak=alice_out_then_bug,
                             main="tty")
    check(ver, "instances: by hand, a user stopped by an outage is named even after a later error of theirs",
          "left out: alice; the run went on for bob, carol" in out, out)
    own, st, err, out = whole_run(down=("carol",), unmounted=("bob",))
    users = st.get("users", {})
    check(ver, "instances: a real error in one user's window outranks another's outage; the rest still run",
          isinstance(err, RuntimeError) and not isinstance(err, aw.Outage) and "not mounted" in str(err)
          and season_searches(own, "alice") == [1] and not season_searches(own, "bob")
          and users.get("alice", {}).get("baseline_done") and not users.get("bob", {}).get("baseline_done"),
          f"err={err!r} st={st}\n{out}")

    # --release: each user's held-back episodes in their own Sonarr (the same ids in both)
    own = {u: apis(aw, sonarr={("PUT", "/episode/monitor"): None}) for u in ("alice", "bob")}
    own["carol"] = apis(aw)
    own["carol"]["sonarr"] = None
    F = full(apis(aw), own)
    aw.make_apis = lambda: F
    st = {"users": {"alice": {"deferred": [7]}, "bob": {"paused_upgrades": [7]}}, "fp": "x"}
    args = type("Args", (), {"release": True, "undrop": None, "dry_run": False, "verbose": False, "migrate_state": None})()
    _, err, _ = run_quiet(aw.run, args, st)
    puts = {u: [c[3]["episodeIds"] for c in own[u]["sonarr"].calls] for u in ("alice", "bob")}
    check(ver, "instances: --release re-monitors each user's episodes in their own Sonarr",
          err is None and puts == {"alice": [[7]], "bob": [[7]]} and st["users"]["alice"]["deferred"] == []
          and st["users"]["bob"]["paused_upgrades"] == [] and "fp" not in st, f"err={err!r} puts={puts} st={st}")
    # --undrop: in the one user's state that has the show, in their Sonarr
    own = {u: apis(aw, sonarr={("GET", "/episode"): [{"id": 5, "hasFile": False, "seasonNumber": 1, "episodeNumber": 1}]})
           for u in ("alice", "bob", "carol")}
    F = full(apis(aw), own)
    st = {"users": {"bob": {"dropped": {"10": {"title": "X", "user": "bob", "eps": [5], "ts": 1}}}}}
    args = type("Args", (), {"release": False, "undrop": "x", "dry_run": False, "verbose": False, "migrate_state": None})()
    _, err, out = run_quiet(aw.run, args, st)
    check(ver, "instances: --undrop finds the show in its user's state and undoes it there",
          err is None and st["users"]["bob"]["dropped"] == {} and st["users"]["bob"]["deferred"] == [5]
          and own["bob"]["sonarr"].calls and not own["alice"]["sonarr"].calls, f"err={err!r} st={st}\n{out}")

    # a 0.6 state (the shared instances' records at its top level): a run refuses until --migrate-state
    # gives them to the user who keeps those instances; a dry run goes on without them
    legacy = {"deferred": [1, 2], "searched": {"1": now}, "dropped": {"5": {"user": "alice", "title": "A"},
                                                                       "6": {"user": "bob", "title": "B"}},
              "folder_markers": [vols["alice"], vols["bob"]], "stuck_leftovers": {"alice": {"/p": "x"}, "bob": {}},
              "shared_seen": ["tv:1"], "mon_movies": [3], "fp": "x", "jf_uids": {"alice": "a"},
              "played_seen": {"alice": {}}, "misplaced_seen": {"Q": 1}}

    def reached():
        raise LookupError("make_apis reached")
    aw.make_apis = reached
    plain = type("Args", (), {"release": False, "undrop": None, "dry_run": False, "verbose": False, "migrate_state": None})
    st = json.loads(json.dumps(legacy))
    _, e_run, _ = run_quiet(aw.run, plain(), st)
    dry = plain()
    dry.dry_run = True
    _, e_dry, out_dry = run_quiet(aw.run, dry, json.loads(json.dumps(legacy)))
    check(ver, "instances: a 0.6 state stops a run (a setup problem naming --migrate-state); a dry run goes on",
          isinstance(e_run, aw.SetupProblem) and "--migrate-state" in str(e_run) and st.get("deferred") == [1, 2]
          and isinstance(e_dry, LookupError) and "--migrate-state" in out_dry, f"run={e_run!r} dry={e_dry!r}\n{out_dry}")
    # --migrate-state through main(): the records go to alice (another user's entries left out, folder
    # markers and stuck leftovers to their own users); the global ones stay
    store = json.loads(json.dumps(legacy))
    aw.STATE_PATH = os.path.join(WORK, ver + "-inst-state", "state.json")
    aw.load_state, aw.save_state = (lambda *a: json.loads(json.dumps(store))), (lambda st: store.clear() or store.update(st))
    aw.load_config = lambda p: None
    real_argv, outs = sys.argv, []
    try:
        for argv in (["windarr", "--migrate-state", "alice"], ["windarr", "--migrate-state", "alice"],
                     ["windarr", "--migrate-state", "dave"]):
            sys.argv = argv
            outs.append(run_quiet(aw.main))
    finally:
        sys.argv = real_argv
    a, b = store.get("users", {}).get("alice", {}), store.get("users", {}).get("bob", {})
    check(ver, "instances: --migrate-state USER gives the shared instances' records to USER, once",
          outs[0][1] is None and a.get("deferred") == [1, 2] and list(a.get("dropped", {})) == ["5"]
          and a.get("folder_markers") == [vols["alice"]] and b.get("folder_markers") == [vols["bob"]]
          and a.get("stuck_leftovers") == {"/p": "x"} and b.get("stuck_leftovers") == {}
          and not aw.legacy_keys(store) and "shared_seen" not in store and "mon_movies" not in store
          and "fp" not in store and store.get("jf_uids") == {"alice": "a"} and store.get("misplaced_seen") == {"Q": 1}
          and "nothing to migrate" in outs[1][2] and outs[2][0] == 1 and "dave" in outs[2][2],
          f"store={store} outs={outs}")

    # with exactly one user in the config, 0.6's records can only be theirs: a scheduled run gives them
    # to that user by itself (a copy of the state first), runs on and pushes nothing; the next run finds
    # nothing to migrate. A dry run changes nothing and says it would; a refusal still stops the run
    # (state:legacy, with its reason), and so does a 0.6 state with two users or more
    legacy1 = {"deferred": [1, 2], "searched": {"1": now}, "dropped": {"5": {"user": "alice", "title": "A"}}}
    sent = []
    aw.notify = lambda title, body, urgent=False: sent.append(title) or True
    try:
        with only_users(aw, "alice"):
            _, st1, rc1, o1 = whole_run(st=json.loads(json.dumps(legacy1)), main="job")
            copy_path = aw.STATE_PATH + ".before-migrate"
            copy1 = json.load(open(copy_path)) if os.path.exists(copy_path) else None
            pushed1 = list(sent)
            _, st2, rc2, o2 = whole_run(st=st1, main="job")
            _, st_dry, e_dry1, o_dry = whole_run(st=json.loads(json.dumps(legacy1)), dry=True)
            aw.make_apis = reached
            refused_st = dict(json.loads(json.dumps(legacy1)), users={"alice": {"deferred": [7]}})
            _, e_ref, _ = run_quiet(aw.run, plain(), refused_st)
    finally:
        aw.notify = lambda title, body, urgent=False: None
    st_two = json.loads(json.dumps(legacy1))
    _, e_two, _ = run_quiet(aw.run, plain(), st_two)
    check(ver, "instances: one user and a 0.6 state: a scheduled run gives the records to that user by itself (a copy "
               "first), runs on, pushes nothing; the next run finds nothing to migrate",
          rc1 == 0 and not pushed1 and not aw.legacy_keys(st1) and "alice" in st1.get("users", {})
          and copy1 == legacy1 and "moved to alice's part of the state: deferred, dropped, searched" in o1
          and "done by itself" in o1 and "setup problem" not in o1
          and rc2 == 0 and "done by itself" not in o2, f"rc1={rc1} pushed={pushed1} st1={st1}\n{o1}\n{o2}")
    check(ver, "instances: one user and a 0.6 state: a dry run changes nothing and says a real run would migrate",
          e_dry1 is None and {k: st_dry.get(k) for k in legacy1} == legacy1
          and "a real run gives them to alice by itself" in o_dry and "moved to alice" not in o_dry,
          f"{e_dry1!r} {st_dry}\n{o_dry}")
    check(ver, "instances: one user, a migration refused: the run still stops on state:legacy with the reason; two "
               "users: it stops as before",
          isinstance(e_ref, aw.SetupProblem) and e_ref.sig == "setup: state:legacy"
          and "already has deferred" in str(e_ref) and refused_st.get("deferred") == [1, 2]
          and isinstance(e_two, aw.SetupProblem) and e_two.sig == "setup: state:legacy" and st_two == legacy1,
          f"{e_ref!r} {e_two!r}")


    # C3: a non-admin's request that reached another user's instance: one push, not again; the memory
    # forgets it once it's gone. An admin's, one in the requester's own instance, one with no
    # destination, one by someone who's no windarr user, a 4K, a declined and a music one: none
    nonadmin = lambda own, A: A["seerr"].routes.update({("GET", "/user/3"): {"permissions": 0}})
    extra = [req(20, 2, 2, media={"tvdbId": 500}, status=2, seasons=seasons(1), updatedAt=old),          # bob's own
             req(21, None, 2, media={"tvdbId": 500}, status=2, seasons=seasons(1), updatedAt=old),       # no server
             req(22, 1, 99, media={"tvdbId": 500}, status=2, seasons=seasons(1), updatedAt=old),         # no user's
             req(23, 2, 3, media={"tvdbId": 500}, status=2, seasons=seasons(1), updatedAt=old, is4k=True),
             req(24, 2, 3, media={"tvdbId": 500}, status=3, seasons=seasons(1), updatedAt=old),          # declined
             req(25, 2, 3, "music", media={"tvdbId": 500}, status=2, updatedAt=old)]
    sent = []
    aw.notify = lambda title, body, urgent=False: sent.append(body) or True
    try:
        _, st, e1, o1 = whole_run(reqs=requests + extra, tweak=nonadmin)
        first, seen1 = list(sent), list(st.get("misrouted_seen") or [])
        st.pop("fp", None)              # (a full run: the check runs on those)
        _, st, e2, _ = whole_run(reqs=requests + extra, tweak=nonadmin, st=st)
        second = sent[len(first):]
        _, st, e3, _ = whole_run(reqs=requests[:2] + extra, tweak=nonadmin, st=st)   # (#3 gone)
        _, st_admin, e4, _ = whole_run(reqs=requests + extra)                           # (alice: an admin)
        n_admin = len(sent)
        st_admin.pop("fp", None)
        own_again, _, e6, _ = whole_run(reqs=requests + extra, st=st_admin)              # (judged: no question)
        asked = [c[1] for c in aw.make_apis()["seerr"].calls if c[1].startswith("/user/")]
        _, st_dry, e5, o5 = whole_run(reqs=requests + extra, tweak=nonadmin, dry=True)
    finally:
        aw.notify = lambda title, body, urgent=False: None
    misrouted = [b for b in first if "went to bob's Sonarr" in b]
    check(ver, "C3: a non-admin's request in another user's instance is pushed once, naming who, what and where",
          all(e is None for e in (e1, e2, e3)) and len(misrouted) == 1 and "#3" in misrouted[0]
          and "X" in misrouted[0] and "Permissions > Request destinations" in misrouted[0] and seen1 == [3]
          and "alice (alice)" not in misrouted[0]
          and not [b for b in second if "went to" in b] and "misrouted_seen" not in st,
          f"{e1!r} {e2!r} {e3!r} first={first} second={second} seen1={seen1} st={st.get('misrouted_seen')}\n{o1}")
    check(ver, "C3: an admin's request (judged once: not asked about again), one in the requester's own instance, "
               "without a destination, by no user of windarr's, 4K, declined or music, isn't pushed; a dry run says "
               "it and remembers nothing",
          e4 is None and n_admin == len(first) + len(second) and st_admin.get("misrouted_seen") == [3]
          and e6 is None and asked == []
          and e5 is None and "went to bob's Sonarr" in o5 and "misrouted_seen" not in st_dry
          and all(f"#{i}" not in "".join(first) for i in range(20, 26)), f"{e4!r} {e5!r}\n{o5}")
    # a pending one is pushed too, saying it goes there once approved (and to change its destination);
    # Seerr answering with an error about the requester: neither pushed nor judged (next run)
    pending = [dict(requests[2], status=1)]

    def user_error(own, A):
        def err(p, b, f):
            raise ApiErr("Seerr GET /user/3: HTTP 500")
        A["seerr"].routes[("GET", "/user/3")] = err
    sent = []
    aw.notify = lambda title, body, urgent=False: sent.append(body) or True
    try:
        _, _, e7, _ = whole_run(reqs=requests[:2] + pending, tweak=nonadmin)
        pend = list(sent)
        sent.clear()
        _, st8, e8, _ = whole_run(reqs=requests, tweak=user_error)
    finally:
        aw.notify = lambda title, body, urgent=False: None
    check(ver, "C3: a pending request set to go to another user's instance is pushed, saying it goes there once approved",
          e7 is None and len(pend) == 1 and "pending" in pend[0] and "once approved" in pend[0]
          and "Requests, edit" in pend[0], f"{e7!r} {pend}")
    check(ver, "C3: Seerr erring about the requester: nothing pushed, nothing remembered (asked again next run)",
          e8 is None and not [b for b in sent if "#3" in b] and "misrouted_seen" not in st8, f"{e8!r} {sent} {st8.get('misrouted_seen')}")

    # C4: failed requests SeerrNG marked as having no usable server ("service_unavailable") go to the
    # requester's own server; not with a default server, nor for anyone else's, nor unmarked ones
    def approve(p, b, f):               # (SeerrNG's answer: the request, approved at that server)
        return {"status": 2, "serverId": b["serverId"], "updatedAt": iso(now), "type": b["mediaType"]}

    def alice_radarr(own, A):           # (alice also has a Radarr: server id 1, like her Sonarr)
        own["alice"]["radarr"] = apis(aw, radarr={("GET", "/queue"): {"records": []}, ("GET", "/movie"): [],
                                                  ("GET", "/tag"): []})["radarr"]
        for app in ("sonarr", "radarr"):
            A["cfg"][app] = [dict(x, isDefault=False) for x in A["cfg"][app]]
        for i in (11, 12, 31):
            A["seerr"].routes[("PUT", f"/request/{i}")] = approve
    nosrv = {"failureReason": "service_unavailable"}
    failed = [req(11, None, 3, "movie", media={"tmdbId": 77}, status=4, updatedAt=old, **nosrv),        # alice's
              req(12, None, 2, media={"tvdbId": 500}, status=4, seasons=seasons(1), updatedAt=old, **nosrv)]   # bob's
    others = [req(13, None, 99, "movie", media={"tmdbId": 78}, status=4, updatedAt=old, **nosrv),    # no user of ours
              req(14, None, 2, "movie", media={"tmdbId": 79}, status=4, updatedAt=old, **nosrv),     # bob: no Radarr
              req(15, 1, 3, "movie", media={"tmdbId": 80}, status=4, updatedAt=old, **nosrv),        # has a destination
              req(16, None, 3, "movie", media={"tmdbId": 81}, status=4, updatedAt=old, is4k=True, **nosrv),
              req(17, None, 3, "movie", media={"tmdbId": 82}, status=2, updatedAt=old, **nosrv),
              req(18, None, 3, "music", media={"tmdbId": 83}, status=4, updatedAt=old, **nosrv),
              req(26, None, 3, "movie", media={"tmdbId": 84}, status=4, updatedAt=old, failureReason=None)]   # stock
    sent = []
    aw.notify = lambda title, body, urgent=False: sent.append(body) or True
    try:
        own, st, err, out = whole_run(reqs=requests + failed + others, tweak=alice_radarr)
    finally:
        aw.notify = lambda title, body, urgent=False: None
    puts = {c[1]: c[3] for c in aw.make_apis()["seerr"].calls if c[0] == "PUT"}
    check(ver, "C4: a failed request SeerrNG found no server for goes to its requester's own server (movie and tv)",
          err is None and puts == {"/request/11": {"mediaType": "movie", "serverId": 1},
                                   "/request/12": {"mediaType": "tv", "serverId": 2, "seasons": [1]}},
          f"{err!r} puts={puts}\n{out}")
    check(ver, "C4: a failed request without SeerrNG's no-server marker (stock Seerr, or another failure) is left "
               "alone, and not pushed", err is None and "/request/26" not in puts and not [b for b in sent if "#26" in b]
          and "route_pushed" not in st, f"puts={puts} sent={sent}")

    def with_default(own, A):
        alice_radarr(own, A)
        A["cfg"]["radarr"][0]["isDefault"] = True
    own, _, err, _ = whole_run(reqs=requests + failed, tweak=with_default)
    puts = [c[1] for c in aw.make_apis()["seerr"].calls if c[0] == "PUT"]
    _, _, err_dry, out_dry = whole_run(reqs=requests + failed, tweak=alice_radarr, dry=True)
    dry_puts = [c[1] for c in aw.make_apis()["seerr"].calls if c[0] == "PUT"]
    check(ver, "C4: with a default server for its type a failed request is left alone; a dry run sends nothing",
          err is None and puts == ["/request/12"] and err_dry is None and not dry_puts and "#11" in out_dry,
          f"{err!r} puts={puts} dry={dry_puts}")
    # a tv request with no seasons: SeerrNG refuses one (Missing seasons): not sent, pushed as a refusal
    def seasonless(own, A):
        alice_radarr(own, A)

        def missing(p, b, f):
            raise ApiErr("Seerr PUT /request/19: HTTP 400 b'Missing seasons'")
        A["seerr"].routes[("PUT", "/request/19")] = missing
    sent = []
    aw.notify = lambda title, body, urgent=False: sent.append(body) or True
    try:
        _, st, err, _ = whole_run(reqs=requests + [req(19, None, 2, media={"tvdbId": 500}, status=4, seasons=[],
                                                       updatedAt=old, **nosrv)], tweak=seasonless)
    finally:
        aw.notify = lambda title, body, urgent=False: None
    puts = [c[1] for c in aw.make_apis()["seerr"].calls if c[0] == "PUT"]
    check(ver, "C4: a tv request with no seasons isn't sent (Seerr can only refuse it): pushed once instead",
          err is None and puts == [] and len([b for b in sent if "#19" in b and "no seasons" in b]) == 1
          and st.get("route_pushed") == [19], f"{err!r} puts={puts} sent={sent}")

    # Seerr refusing (an error answer, or a 2xx that didn't approve it): one push across two full runs,
    # tried again each full run; forgotten once the request is gone
    def refusing(answer):
        def tweak(own, A):
            alice_radarr(own, A)
            A["seerr"].routes[("PUT", "/request/11")] = answer
        return tweak

    def no(p, b, f):
        raise ApiErr("Seerr PUT /request/11: HTTP 400")

    def not_approved(p, b, f):          # (SeerrNG: every season covered by another active request)
        return {"message": "No seasons available to request"}
    results = {}
    other_server = lambda p, b, f: {"status": 2, "serverId": 99}          # (approved, but somewhere else)
    not_status2 = lambda p, b, f: {"status": 1, "serverId": b["serverId"]}   # (at that server, but pending)
    for name, answer in (("error", no), ("202", not_approved), ("other server", other_server),
                         ("not approved", not_status2)):
        sent, tries = [], 0
        aw.notify = lambda title, body, urgent=False: sent.append(body) or True
        try:
            st = {}
            for _ in range(2):
                st.pop("fp", None)      # (a full run each time: route_requests runs on those)
                _, st, err, _ = whole_run(reqs=requests + failed[:1], tweak=refusing(answer), st=st)
                tries += sum(1 for c in aw.make_apis()["seerr"].calls if c[:2] == ("PUT", "/request/11"))
            pushed = list(st.get("route_pushed") or [])
            st.pop("fp", None)
            _, st, err2, _ = whole_run(reqs=requests, tweak=refusing(answer), st=st)       # (#11 gone)
        finally:
            aw.notify = lambda title, body, urgent=False: None
        mine = [b for b in sent if "#11" in b and "no destination" in b]
        results[name] = (err, err2, tries, len(mine), pushed, st.get("route_pushed"),
                         (name != "202" or "No seasons available" in "".join(mine))
                         and "Look at it in Seerr (Requests): give it a destination, or delete it" in "".join(mine))
    check(ver, "C4: a request Seerr won't route (an error, an answer that doesn't approve it, or approves it at another "
               "server) is pushed once, saying what Seerr answered, tried again every full run, forgotten once gone",
          all(r[:6] == (None, None, 2, 1, [11], None) and r[6] for r in results.values()), f"{results}")
    # a 5xx answer ("Try again later") isn't a refusal: tried again next full run, no push, not remembered
    def busy(p, b, f):
        e = ApiErr("Seerr PUT /request/11: HTTP 503 b'Unable to verify all unavailable seasons. Try again later.'")
        e.status = 503
        raise e
    sent, tries = [], 0
    aw.notify = lambda title, body, urgent=False: sent.append(body) or True
    try:
        st = {}
        for _ in range(2):
            st.pop("fp", None)
            _, st, err, _ = whole_run(reqs=requests + failed[:1], tweak=refusing(busy), st=st)
            tries += sum(1 for c in aw.make_apis()["seerr"].calls if c[:2] == ("PUT", "/request/11"))
    finally:
        aw.notify = lambda title, body, urgent=False: None
    check(ver, "C4: Seerr answering 5xx to the routing is tried again next full run, without a push or a memory",
          err is None and tries == 2 and not [b for b in sent if "#11" in b] and "route_pushed" not in st,
          f"{err!r} tries={tries} sent={sent} st={st.get('route_pushed')}")
    # a request for single episodes (SeerrNG's partial requests) isn't routed: its seasons would become
    # whole; one Seerr approves with fewer seasons than sent says which were left out
    partial = req(27, None, 2, media={"tvdbId": 500}, status=4, updatedAt=old,
                  seasons=[{"seasonNumber": 1, "episodeNumbers": [1, 2]}], **nosrv)
    two = dict(failed[1], seasons=seasons(1, 2))

    def fewer(own, A):
        alice_radarr(own, A)
        A["seerr"].routes[("PUT", "/request/12")] = lambda p, b, f: dict(approve(p, b, f), seasons=seasons(1))
    sent = []
    aw.notify = lambda title, body, urgent=False: sent.append(body) or True
    try:
        _, st, err, out = whole_run(reqs=requests + [partial, two], tweak=fewer)
    finally:
        aw.notify = lambda title, body, urgent=False: None
    puts = [c[1] for c in aw.make_apis()["seerr"].calls if c[0] == "PUT"]
    check(ver, "C4: a partial (single episodes) request isn't routed but pushed; seasons Seerr left out are logged",
          err is None and puts == ["/request/12"] and len([b for b in sent if "#27" in b and "single episodes" in b]) == 1
          and "left out season(s) 2" in out, f"{err!r} puts={puts} sent={sent}\n{out}")
    # a non-ApiError inside it (a bug) is the run's failure, alerted
    def buggy(p, b, f):
        raise ValueError("a bug while routing")
    _, _, err, _ = whole_run(reqs=requests + failed[:1], tweak=refusing(buggy))
    check(ver, "C4: a bug while routing is the run's failure (alerted), not swallowed",
          isinstance(err, ValueError) and "routing" in str(err), f"{err!r}")

    # a routed request's media row counts as just changed (its updatedAt in the run's data: now), so its
    # requester's own tidy doesn't clear it while Seerr sends it on (SeerrNG's rows have no updatedAt)
    def bob_routed(own, A):
        alice_radarr(own, A)
        own["bob"]["radarr"] = apis(aw, radarr={("GET", "/queue"): {"records": []}, ("GET", "/movie"): [],
                                                ("GET", "/tag"): []})["radarr"]
        A["seerr"].routes.update({("GET", "/media"): {"results": [{"id": 61, "mediaType": "movie", "tmdbId": 77,
                                                                   "status": 7}], "pageInfo": {"results": 1}},
                                  ("DELETE", "/media/61"): None})
    routed = req(31, None, 2, "movie", media={"id": 61, "tmdbId": 77}, status=4, updatedAt=old, **nosrv)
    own, st, err, out = whole_run(reqs=requests + [routed], tweak=bob_routed)
    calls = [c[:2] for c in aw.make_apis()["seerr"].calls]
    check(ver, "C4: a just-routed request's media row isn't cleared by its requester's tidy in the same run",
          err is None and ("PUT", "/request/31") in calls and ("DELETE", "/media/61") not in calls, f"{err!r} {calls}")

    # a routed request keeps its requester's share in the title while Seerr sends it on: another user's
    # prune of their own empty copy doesn't clear Seerr's row (which would drop the new request)
    def bob_movie(own, A):
        alice_radarr(own, A)
        movie = {"id": 5, "tmdbId": 77, "title": "M", "year": 2020, "path": vols["alice"] + "Movies/M",
                 "monitored": False, "hasFile": False, "tags": []}
        own["alice"]["radarr"].routes.update({("GET", "/movie"): [movie], ("DELETE", "/movie/5"): None})
        own["bob"]["radarr"] = apis(aw, radarr={("GET", "/queue"): {"records": []}, ("GET", "/movie"): [],
                                                ("GET", "/tag"): []})["radarr"]
        A["seerr"].routes.update({("GET", "/media"): {"results": [{"id": 61, "mediaType": "movie", "tmdbId": 77,
                                                                   "status": 5, "updatedAt": old}],
                                                      "pageInfo": {"results": 1}},
                                  ("DELETE", "/media/61"): None})
    routed = req(31, None, 2, "movie", media={"tmdbId": 77}, status=4, updatedAt=old, **nosrv)
    st = {"users": {"alice": {"prune_seen": {"movie:5": now - aw.PRUNE_AFTER - 60}}}}
    own, st, err, out = whole_run(reqs=requests + [routed], tweak=bob_movie, st=st)
    calls = [c[:2] for c in aw.make_apis()["seerr"].calls]
    check(ver, "C4: a just-routed request keeps its requester's share: another user's prune doesn't clear the row",
          err is None and ("PUT", "/request/31") in calls and ("DELETE", "/media/61") not in calls
          and any(c[:2] == ("DELETE", "/movie/5") for c in own["alice"]["radarr"].calls), f"{err!r} calls={calls}\n{out}")

    # a request for a no-window series: searched once Seerr shows it approved, routed by windarr or not
    # (a refused one isn't taken as a failed request that's done meanwhile)
    def bobs_no_window(answer=approve):
        def tweak(own, A):
            alice_radarr(own, A)
            A["seerr"].routes[("PUT", "/request/12")] = answer
            listing = own["bob"]["sonarr"].routes[("GET", "/series")]
            own["bob"]["sonarr"].routes[("GET", "/series")] = lambda p, b, f: [dict(x, tags=[9]) for x in listing(p, b, f)]
        return tweak
    found = {}
    for name, answer in (("routed", approve), ("refused", no)):
        st = {"users": {u: {"baseline_done": True, "requests_done": [1, 2, 3]} for u in ("alice", "bob", "carol")}}
        searched = lambda own: [c[3] for c in own["bob"]["sonarr"].calls if c[:2] == ("POST", "/command")
                                and c[3]["name"] == "SeriesSearch"]
        own, st, e1, o1 = whole_run(reqs=requests + failed[1:], tweak=bobs_no_window(answer), st=st)
        first = searched(own)
        approved = [dict(failed[1], status=2, serverId=2, failureReason=None)]
        own, st, e2, o2 = whole_run(reqs=requests + approved, tweak=bobs_no_window(answer), st=st)
        found[name] = (e1, e2, first, searched(own), "#12" in o2)
    # (routed: not searched in the run that routes it: Seerr sends it to Sonarr only after answering,
    # and a search then would come before its seasons are monitored)
    check(ver, "C4: a request for a no-window series is searched once Seerr shows it approved (the run after routing "
               "it, or a refusal), not in the run that routes it",
          all(f == (None, None, [], [{"name": "SeriesSearch", "seriesId": 10}], True) for f in found.values()),
          f"{found}")

    # a title stored outside its user's space: left alone, pushed once (not a setup problem), pushed
    # again only if it strays again; a dry run says it and remembers nothing
    def stray(own, A):
        listing = own["bob"]["sonarr"].routes[("GET", "/series")]
        own["bob"]["sonarr"].routes[("GET", "/series")] = \
            lambda p, b, f: [dict(x, path="/Volumes/Elsewhere/X") for x in listing(p, b, f)]
    sent = []
    aw.notify = lambda title, body, urgent=False: sent.append(body) or True
    try:
        own, st, e1, _ = whole_run(tweak=stray)
        warned1 = list(st["users"]["bob"].get("warned") or [])
        _, st, e2, _ = whole_run(tweak=stray, st=st)
        n2 = len(sent)
        _, st, e3, _ = whole_run(st=st)                       # back in bob's space
        warned3 = st["users"]["bob"].get("warned")
        _, st_dry, e4, out_dry = whole_run(tweak=stray, dry=True)
    finally:
        aw.notify = lambda title, body, urgent=False: None
    strays = [b for b in sent if "outside their space" in b]
    check(ver, "C5: a title outside its user's space is pushed once and left alone; forgotten once it's back",
          all(e is None for e in (e1, e2, e3, e4)) and len(strays) == 1 and "/Volumes/Elsewhere/X" in strays[0]
          and "no-window" in strays[0] and n2 == len(sent) and warned1 == [10] and warned3 == []
          and not season_searches(own, "bob") and season_searches(own, "alice") == [1]
          and "outside their space" in out_dry and not (st_dry["users"]["bob"].get("warned") or []),
          f"{[e1, e2, e3, e4]} sent={sent} warned={warned1} {warned3}")
    # a show and a movie with the same id both stray: both are pushed (their marks don't mix); and a
    # title 0.6 had logged as stored elsewhere is pushed once after --migrate-state (its mark dropped)
    def stray_both(own, A):
        stray(own, A)
        film = {"id": 10, "tmdbId": 990, "title": "Film", "path": "/Volumes/Elsewhere/Film", "tags": [], "monitored": True}
        own["bob"]["radarr"] = apis(aw, radarr={("GET", "/queue"): {"records": []}, ("GET", "/movie"): [film],
                                                ("GET", "/tag"): []})["radarr"]
    legacy = {"warned": [10]}
    _, e_m, _ = run_quiet(aw.migrate, legacy, "bob", aw.USERS)
    sent = []
    aw.notify = lambda title, body, urgent=False: sent.append(body) or True
    try:
        _, st_both, e5, _ = whole_run(tweak=stray_both)
        both = list(sent)
        sent.clear()
        _, _, e6, _ = whole_run(tweak=stray, st=legacy)
    finally:
        aw.notify = lambda title, body, urgent=False: None
    check(ver, "C5: a stray show and a stray movie with the same id are both pushed",
          e5 is None and len(both) == 1 and "show X" in both[0] and "movie Film" in both[0]
          and sorted(map(str, st_both["users"]["bob"].get("warned") or [])) == ["10", "movie:10"], f"{e5!r} {both}")
    check(ver, "C5: a title 0.6 logged as stored elsewhere is pushed once after --migrate-state",
          e_m is None and e6 is None and len([b for b in sent if "outside their space" in b]) == 1, f"{e_m!r} {e6!r} {sent}")


def t_seerr_rows(aw, ver):
    """Seerr keeps one media row per title for every user: a user's hygiene leaves a row alone that
    another user's instance holds or another user asked for (titles.others_have)."""
    if not hasattr(aw, "user_state"):
        return check(ver, "seerr rows: one row for every user's instance", False, "not in this version")
    old = iso(time.time() - 30 * 86400)

    def tidy(A, d, others):
        fn = aw.tidy_seerr_deleted
        return run_quiet(fn, A, d, False, others) if fn.__code__.co_argcount >= 4 else run_quiet(fn, A, d, False)
    row = lambda i, kind, key, status=7: {"id": i, "mediaType": kind, ("tvdbId" if kind == "tv" else "tmdbId"): key,
                                           "status": status, "updatedAt": old}
    routes = {("DELETE", f"/media/{i}"): None for i in (61, 71, 81, 91, 92)}
    routes.update({("POST", f"/media/{i}/unknown"): None for i in (61, 71, 81, 91)})
    # alice's instance has none of these: 600 is in bob's, 700 only carol asked for, 800 nobody has
    # (cleared once: bob's tidy after alice's, on the same run's list, doesn't clear it again)
    others = {("tv", 600): {"bob"}, ("tv", 700): {"carol"}, ("movie", 900): {"bob"}}
    media = [row(61, "tv", 600), row(71, "tv", 700), row(81, "tv", 800), row(91, "movie", 900)]
    A = apis(aw, seerr=dict(routes))
    d_alice = {"user": "alice", "series": [], "movies": [], "_seerr_media": media}
    _, e1, _ = tidy(A, d_alice, others)
    d_bob = {"user": "bob", "_seerr_media": d_alice["_seerr_media"],   # (apps.share: the run's one list)
             "series": [{"id": 1, "tvdbId": 600, "title": "Y", "path": "/Volumes/Bob/Series/Y", "statistics": {}}],
             "movies": [{"id": 2, "tmdbId": 900, "title": "M", "path": "/Volumes/Bob/Movies/M", "hasFile": False}]}
    _, e2, _ = tidy(A, d_bob, others)
    deletes = [c[1] for c in A["seerr"].calls if c[0] == "DELETE"]
    resets = [c[1] for c in A["seerr"].calls if c[0] == "POST"]
    check(ver, "seerr rows: a row another user's instance holds or asked for is left alone; a cleared one once",
          e1 is None and e2 is None and deletes == ["/media/81"] and resets == ["/media/61/unknown", "/media/91/unknown"],
          f"{e1!r} {e2!r} deletes={deletes} resets={resets}")
    # a user with only a Radarr leaves TV rows alone (and only a Sonarr, movie rows)
    A = apis(aw, seerr=dict(routes))
    A["sonarr"] = None
    _, e3, _ = tidy(A, {"user": "alice", "series": [], "movies": [], "_seerr_media": [row(81, "tv", 800)]}, {})
    B = apis(aw, seerr=dict(routes))
    B["radarr"] = None
    _, e4, _ = tidy(B, {"user": "alice", "series": [], "movies": [], "_seerr_media": [row(92, "movie", 920)]}, {})
    check(ver, "seerr rows: a user without Sonarr leaves TV rows alone, without Radarr movie rows",
          e3 is None and e4 is None and not A["seerr"].calls and not B["seerr"].calls,
          f"{e3!r} {e4!r} {A['seerr'].calls} {B['seerr'].calls}")
    # media types windarr doesn't know (SeerrNG's music, books, ...): their rows are left alone, and their
    # requests are no one's and no share
    A = apis(aw, seerr=dict(routes))
    music = dict(row(92, "movie", 920), mediaType="music")
    _, e6, _ = tidy(A, {"user": "alice", "series": [], "movies": [], "_seerr_media": [music]}, {})
    ids = {"alice": {"sonarr": True, "sonarr_id": 1, "radarr": True, "radarr_id": 1}}
    book = {"id": 8, "type": "book", "serverId": 1, "status": 1, "requestedBy": {"id": 3}, "media": {"tmdbId": 920}}
    owner = aw.owner_of_request(book, ids)
    shares = aw.who_has({"alice": {"series": [], "movies": [], "requests": [book]}}, ids, [book]) \
        if aw.who_has.__code__.co_argcount >= 3 else None
    check(ver, "seerr rows: other media types (music, books) are left alone: no clearing, no owner, no share",
          e6 is None and not A["seerr"].calls and owner is None and shares == {},
          f"{e6!r} calls={A['seerr'].calls} owner={owner} shares={shares}")
    # SeerrNG's media list: "filter=all" and a missing sort are refused (400), its rows have no
    # updatedAt. The tidy step still works: what it should is reset or cleared, and a row whose only
    # sign of a recent change is a request updated a minute ago is left alone
    def ng_media(p, b, f):
        if p.get("filter") not in (None, "available", "partial", "allavailable", "processing", "pending") \
                or p.get("sort") not in ("modified", "mediaAdded"):
            raise ApiErr("Seerr GET /media: HTTP 400 b'Filter must be valid.'")
        rows = [{"id": 81, "mediaType": "tv", "tvdbId": 600, "status": 7, "tmdbId": 1},
                {"id": 82, "mediaType": "movie", "tmdbId": 920, "status": 7},
                {"id": 83, "mediaType": "movie", "tmdbId": 930, "status": 7}]
        return {"results": [dict(x, mediaAddedAt=old, status4k=1) for x in rows], "pageInfo": {"results": 3}}
    A = apis(aw, seerr={("GET", "/media"): ng_media, ("POST", "/media/81/unknown"): None,
                        ("DELETE", "/media/82"): None, ("DELETE", "/media/83"): None})
    now_iso = iso(time.time() - 60)
    reqs = [{"id": 9, "type": "movie", "status": 5, "serverId": 1, "updatedAt": old,          # (completed: no share)
             "media": {"id": 82, "tmdbId": 920, "status": 7, "updatedAt": now_iso}},
            {"id": 10, "type": "movie", "status": 5, "serverId": 1, "updatedAt": old,
             "media": {"id": 83, "tmdbId": 930, "status": 7, "updatedAt": old}}]
    d = {"user": "alice", "movies": [], "requests": reqs, "all_requests": reqs,
         "series": [{"id": 1, "tvdbId": 600, "title": "Y", "path": "/Volumes/Alice/Series/Y", "statistics": {}}]}
    _, e7, out7 = tidy(A, d, {})
    calls = sorted(c[:2] for c in A["seerr"].calls if c[0] != "GET")
    check(ver, "seerr rows: SeerrNG's media list (no 'all' filter, a sort, no updatedAt): reset and cleared as they "
               "should be; a row whose request changed a minute ago is left alone",
          e7 is None and calls == [("DELETE", "/media/83"), ("POST", "/media/81/unknown")], f"{e7!r} calls={calls}\n{out7}")
    # the guard looks at every user's requests, not only this user's own: a row whose only recent
    # request is another user's is left alone
    A = apis(aw, seerr={("GET", "/media"): ng_media, ("POST", "/media/81/unknown"): None,
                        ("DELETE", "/media/82"): None, ("DELETE", "/media/83"): None})
    fresh = {k: v for k, v in d.items() if k != "_seerr_media"}   # (the list fetched again)
    _, e8, _ = tidy(A, dict(fresh, requests=[], all_requests=reqs), {})
    calls = sorted(c[:2] for c in A["seerr"].calls if c[0] != "GET")
    check(ver, "seerr rows: a row whose only recent request is another user's is left alone (every user's requests count)",
          e8 is None and ("DELETE", "/media/82") not in calls and ("DELETE", "/media/83") in calls, f"{calls}")
    # a row Seerr changed while the list was paged comes twice: it's handled once
    def paged_twice(p, b, f):
        first = [{"id": 84, "mediaType": "movie", "tmdbId": 940, "status": 7}, {"id": 85, "mediaType": "movie",
                                                                               "tmdbId": 950, "status": 1}]
        page = first if int(p.get("skip", 0)) == 0 else [first[0]]
        return {"results": page, "pageInfo": {"results": 3}}
    A = apis(aw, seerr={("GET", "/media"): paged_twice, ("DELETE", "/media/84"): None})
    _, e9, _ = tidy(A, {"user": "alice", "series": [], "movies": [], "requests": [], "all_requests": []}, {})
    dels = [c[1] for c in A["seerr"].calls if c[0] == "DELETE"]
    check(ver, "seerr rows: a row repeated while Seerr's list was paged is cleared once", e9 is None and dels == ["/media/84"],
          f"{e9!r} {dels}")
    # a pruned title another user has too keeps its Seerr row (and every user's requests on it)
    A = apis(aw, seerr=dict(routes))
    d = {"user": "alice", "_seerr_media": [row(91, "movie", 900)]}
    it = {"id": 5, "title": "M", "tmdbId": 900}
    fn = aw.clear_seerr
    _, e5, _ = run_quiet(fn, A, d, "radarr", it, False, *([others] if fn.__code__.co_argcount >= 6 else []))
    check(ver, "seerr rows: pruning a title another user has too doesn't clear its Seerr row",
          e5 is None and not A["seerr"].calls, f"{e5!r} {A['seerr'].calls}")
    if not hasattr(aw, "who_has"):
        return
    # a share in a row: the title in a user's instance, or an open request (pending, failed, approved
    # this last hour); a request that's no user's counts as someone else's. Completed, declined and
    # older approved ones are history
    now = time.time()
    users = {"alice": {"radarr": True, "radarr_id": 1, "sonarr": None, "sonarr_id": None},
             "bob": {"radarr": True, "radarr_id": 2, "sonarr": None, "sonarr_id": None}}
    mreq = lambda i, sid, status, age=30 * 86400: {"id": i, "type": "movie", "serverId": sid, "status": status,
                                                   "requestedBy": {"id": 99}, "media": {"tmdbId": 900},
                                                   "updatedAt": iso(now - age)}

    def cleared(reqs, users_tidy=("alice",)):
        """Do the users' tidies (alice's first) clear movie 900's "deleted" row, which no instance holds?"""
        data = {u: {"user": u, "series": [], "movies": [], "requests": [r for r in reqs if r["serverId"] == i]}
                for u, i in (("alice", 1), ("bob", 2))}
        fn = aw.who_has
        others = fn(data, users, reqs) if fn.__code__.co_argcount >= 3 else fn(data, users)
        A = apis(aw, seerr={("DELETE", "/media/91"): None})
        rows = [row(91, "movie", 900)]
        for u in users_tidy:           # (the run's one list: apps.share)
            d = dict(data[u], _seerr_media=rows)
            tidy(A, d, others)
            rows = d["_seerr_media"]
        return [c[1] for c in A["seerr"].calls]
    both = cleared([mreq(1, 1, 5), mreq(2, 2, 5)], ("alice", "bob"))
    check(ver, "seerr rows: two users' completed requests don't keep a row no instance holds (cleared once)",
          both == ["/media/91"], f"calls={both}")
    got = {name: cleared(reqs) for name, reqs in (
        ("pending", [mreq(2, 2, 1)]), ("old approved", [mreq(2, 2, 2)]), ("fresh approved", [mreq(2, 2, 2, age=60)]),
        ("declined", [mreq(2, 2, 3)]), ("unowned pending", [mreq(3, 7, 1)]), ("unowned completed", [mreq(3, 7, 5)]),
        ("failed", [mreq(2, 2, 4)]))}
    want = {"pending": [], "old approved": ["/media/91"], "fresh approved": [], "declined": ["/media/91"],
            "unowned pending": [], "unowned completed": ["/media/91"], "failed": []}
    check(ver, "seerr rows: only an open request is a share: another user's pending or fresh one, or no user's",
          got == want, f"{got}")
    data = {"alice": {"series": [{"tvdbId": 500}], "movies": [], "requests": []},
            "bob": {"series": [], "movies": [{"tmdbId": 900}], "requests": []}}
    tv = [{"id": 5, "type": "tv", "status": 1, "serverId": None, "requestedBy": {"id": 99}, "media": {"tvdbId": 700}}]
    got = aw.who_has(data, users, tv) if aw.who_has.__code__.co_argcount >= 3 else None
    check(ver, "seerr rows: who has a share in which title; unknown while a user is down",
          got == {("tv", 500): {"alice"}, ("movie", 900): {"bob"}, ("tv", 700): {None}}
          and aw.who_has(data, dict(users, carol={}), tv) is None, f"{got}")


def t_setup_users(aw, ver):
    """check_setup with one user's instance unreachable: the others' problems still count."""
    if not hasattr(aw, "user_state"):
        return check(ver, "setup users: per user", False, "not in this version")
    mm = {"copyUsingHardlinks": False, "autoUnmonitorPreviouslyDownloadedEpisodes": True}
    alice = apis(aw, sonarr={("GET", "/config/mediamanagement"): mm,
                             ("GET", "/config/downloadclient"): {"enableCompletedDownloadHandling": True},
                             ("GET", "/downloadclient"): [], ("GET", "/rootfolder"): [{"path": "/Volumes/Alice/Series"}]})
    alice["radarr"] = None

    def down(p, b, f):
        raise aw.Outage("Sonarr (bob) unreachable: ConnectionRefusedError")
    bob = apis(aw, sonarr={("GET", "/config/mediamanagement"): down})
    bob["radarr"] = None
    A = apis(aw, seerr={("GET", "/user/3"): dict(seerr_user("alice", 1), requestServices=["sonarr:1"]),
                        ("GET", "/user/2"): dict(seerr_user("bob", 2), requestServices=["sonarr:2"])})
    F = full(A, {"alice": alice, "bob": bob})
    A["cfg"].update({"sonarr": [{"id": 1, "preventSearch": True, "requestButtonLabel": "Alice"},
                                {"id": 2, "preventSearch": True, "requestButtonLabel": "Bob"}], "radarr": []})
    st = {"setup_problems": {}, "arr_categories": ["old-cat"]}
    with only_users(aw, "alice", "bob"):
        probs, err, out = run_quiet(aw.check_setup, F, st, False)
    check(ver, "setup users: one user's instance down doesn't hide the others' problems",
          err is None and "sonarr:alice:hardlinks" in (probs or {}) and st.get("setup_down") == ["bob"]
          and "old-cat" in st.get("arr_categories", []) and "setup_checked" in st,
          f"err={err!r} probs={probs} st={st}\n{out}")
    # an app's error answer in one user's instance: the same (the others' problems count); with none
    # to stop on, the error is still raised (run() alerts it after the run), the others' results kept
    def error_answer(p, b, f):
        raise ApiErr("Sonarr (bob) GET /config/mediamanagement: HTTP 500")
    bob["sonarr"].routes[("GET", "/config/mediamanagement")] = error_answer
    st = {"setup_problems": {}}
    with only_users(aw, "alice", "bob"):
        probs, err, _ = run_quiet(aw.check_setup, F, st, False)
        mm["copyUsingHardlinks"] = True    # (alice fine now: a client, hardlinks on)
        alice["sonarr"].routes[("GET", "/downloadclient")] = [{"name": "D", "implementation": "Deluge",
                                                               "protocol": "torrent", "enable": True, "fields": []}]
        st2 = {"setup_problems": {}}
        probs2, err2, _ = run_quiet(aw.check_setup, F, st2, False)
    check(ver, "setup users: an error answer in one user's instance doesn't hide the others' problems, nor vanish",
          err is None and "sonarr:alice:hardlinks" in (probs or {}) and st.get("setup_down") == ["bob"]
          and isinstance(err2, ApiErr) and "HTTP 500" in str(err2) and st2.get("setup_down") == ["bob"]
          and st2.get("setup_problems") == {} and "setup_checked" in st2, f"{err!r} {probs} / {err2!r} {probs2} {st2}")
    # a known problem of bob's that can't be checked now (his Sonarr answers 401): the error is raised
    # (after the state is recorded), not the same setup problem again
    def unauthorized(p, b, f):
        raise ApiErr("Sonarr (bob) GET /config/mediamanagement: HTTP 401")
    bob["sonarr"].routes[("GET", "/config/mediamanagement")] = unauthorized
    known = {"sonarr:bob:hardlinks": "Sonarr (bob): 'Use Hardlinks instead of Copy' is off"}
    st3 = {"setup_problems": dict(known), "setup_user_problems": {"bob": ["sonarr:bob:hardlinks"]}}
    with only_users(aw, "alice", "bob"):
        probs3, err3, _ = run_quiet(aw.check_setup, F, st3, False)
    check(ver, "setup users: a known problem whose user's instance answers with an error: the error is raised",
          isinstance(err3, ApiErr) and "401" in str(err3) and st3.get("setup_down") == ["bob"] and "setup_checked" in st3
          and st3.get("setup_problems") == known, f"{err3!r} {probs3} {st3}")
    # a known problem plus that user's instance unreachable: the setup problem run() stops on carries the
    # outage, so main() pushes it once after 15 minutes (the known problem isn't pushed again), and
    # clears its clock only once the outage is over
    bob["sonarr"].routes[("GET", "/config/mediamanagement")] = down
    saved = {k: getattr(aw, k) for k in ("make_apis", "STATE_PATH", "load_state", "save_state", "load_config")}
    store = {"setup_problems": dict(known), "setup_user_problems": {"bob": ["sonarr:bob:hardlinks"]},
             "last_error": "setup: sonarr:bob:hardlinks", "outage_since": time.time() - 1200}
    sent, real_argv = [], sys.argv
    aw.notify = lambda title, body, urgent=False: sent.append(title) or True
    aw.make_apis, aw.load_config = (lambda: F), (lambda p: None)
    aw.load_state = lambda *a: json.loads(json.dumps(store))
    aw.save_state = lambda x: store.clear() or store.update(json.loads(json.dumps(x)))
    sys.argv = ["windarr"]
    clocks = []
    try:
        with only_users(aw, "alice", "bob"):
            for back in (False, False, True):
                if back:                   # bob's Sonarr answers again, hardlinks still off
                    bob["sonarr"].routes.update({
                        ("GET", "/config/mediamanagement"): {"copyUsingHardlinks": False,
                                                             "autoUnmonitorPreviouslyDownloadedEpisodes": True},
                        ("GET", "/config/downloadclient"): {"enableCompletedDownloadHandling": True},
                        ("GET", "/downloadclient"): [{"name": "D", "implementation": "Deluge", "protocol": "torrent",
                                                      "enable": True, "fields": []}],
                        ("GET", "/rootfolder"): [{"path": "/Volumes/Bob/Series"}]})
                aw.STATE_PATH = os.path.join(WORK, f"{ver}-su-main-{time.time()}", "state.json")
                run_quiet(aw.main)
                clocks.append((store.get("outage_since") is not None, store.get("outage_alerted")))
    finally:
        sys.argv = real_argv
        aw.notify = lambda title, body, urgent=False: None
        for k, v in saved.items():
            setattr(aw, k, v)
    check(ver, "setup users: an outage behind a known setup problem is pushed once, its clock kept until it's over",
          [t for t in sent if "can't be reached" in t] == sent and len(sent) == 1
          and clocks == [(True, True), (True, True), (False, None)], f"sent={sent} clocks={clocks}")


def t_state_users(aw, ver):
    """The state's per-user records and the config's users: renamed, removed, refused, released."""
    if not hasattr(aw, "user_state"):
        return check(ver, "state users: per user", False, "not in this version")
    saved = {k: getattr(aw, k) for k in ("USERS", "make_apis", "STATE_PATH", "load_state", "save_state", "load_config")}
    try:
        _t_state_users(aw, ver)
    finally:
        for k, v in saved.items():
            setattr(aw, k, v)


def _t_state_users(aw, ver):
    aw.USERS = {u: {"volume": f"/Volumes/{u}/", "downloads": (f"/Volumes/{u}/dl/",), "jellyfin_user": u, "seerr_id": i,
                    "sonarr": u, "radarr": None} for u, i in (("alice", 1), ("bob", 2))}
    store = {}
    aw.STATE_PATH = os.path.join(WORK, ver + "-su-state", "state.json")
    aw.load_state, aw.save_state = (lambda *a: json.loads(json.dumps(store))), (lambda st: store.clear() or store.update(st))
    aw.load_config = lambda p: None

    def main(*argv):
        real = sys.argv
        sys.argv = ["windarr", *argv]
        try:
            return run_quiet(aw.main)
        except SystemExit as e:             # (an option this version doesn't have)
            return e.code, e, ""
        finally:
            sys.argv = real

    def reached():
        raise LookupError("make_apis reached")
    aw.make_apis = reached
    # records of a user the config no longer has: a run stops (a setup problem naming them and the
    # ways out); a dry run goes on
    args = type("Args", (), {"release": False, "undrop": None, "dry_run": False, "verbose": False, "migrate_state": None})
    st = {"users": {"dave": {"deferred": [1]}}}
    _, e_run, _ = run_quiet(aw.run, args(), st)
    dry = args()
    dry.dry_run = True
    _, e_dry, out_dry = run_quiet(aw.run, dry, {"users": {"dave": {"deferred": [1]}}})
    check(ver, "state users: records of a user the config doesn't have stop a run (a setup problem); a dry run goes on",
          isinstance(e_run, aw.SetupProblem) and "dave" in str(e_run) and "--forget-user" in str(e_run)
          and "--from" in str(e_run) and isinstance(e_dry, LookupError) and "dave" in out_dry,
          f"run={e_run!r} dry={e_dry!r}\n{out_dry}")
    # renamed: --migrate-state NEW --from OLD; refused (exit 1) when NEW has records already
    store.update({"users": {"dave": {"deferred": [1]}, "bob": {"deferred": [2]}}})
    rc1, e1, o1 = main("--migrate-state", "alice", "--from", "dave")
    moved = json.loads(json.dumps(store))
    store.clear()
    store.update({"users": {"dave": {"deferred": [1]}, "bob": {"deferred": [2]}}})
    rc2, e2, o2 = main("--migrate-state", "bob", "--from", "dave")
    check(ver, "state users: --migrate-state NEW --from OLD moves a renamed user's records; refused if NEW has some",
          rc1 == 0 and moved.get("users") == {"alice": {"deferred": [1]}, "bob": {"deferred": [2]}}
          and rc2 == 1 and store["users"]["dave"] == {"deferred": [1]} and "bob" in o2,
          f"rc1={rc1} {e1!r} moved={moved}; rc2={rc2} {e2!r} {o2}")
    # removed: --forget-user OLD, saying their unmonitored episodes stay so
    store.clear()
    store.update({"users": {"dave": {"deferred": [1]}}, "played_seen": {"dave": {"/x.mkv": 5}, "bob": {}}})
    rc3, e3, o3 = main("--forget-user", "dave")
    rc4, _, _ = main("--forget-user", "alice")
    check(ver, "state users: --forget-user drops a removed user's records and says what stays unmonitored",
          rc3 == 0 and "dave" not in store.get("users", {}) and "--release" in o3 and "unmonitored" in o3 and rc4 == 1,
          f"rc3={rc3} {e3!r} store={store} rc4={rc4}\n{o3}")
    check(ver, "state users: --forget-user drops their played-file memory too",
          rc3 == 0 and store.get("played_seen") == {"bob": {}}, f"store={store}")
    # --migrate-state (every form) and --forget-user save a copy of the state before changing it,
    # state.json.before-migrate (numbered when taken), and say so; a dry run doesn't
    for f in glob.glob(aw.STATE_PATH + ".before-migrate*"):
        os.remove(f)
    copies = []
    for argv, before in ((("--migrate-state", "alice", "--from", "dave"), {"users": {"dave": {"deferred": [1]}}}),
                         (("--migrate-state", "alice"), {"deferred": [3], "users": {}}),
                         (("--forget-user", "dave"), {"users": {"dave": {"deferred": [2]}}}),
                         (("--dry-run", "--forget-user", "dave"), {"users": {"dave": {"deferred": [2]}}})):
        store.clear()
        store.update(json.loads(json.dumps(before)))
        rc, _, out = main(*argv)
        copies.append((rc, sorted(glob.glob(aw.STATE_PATH + ".before-migrate*")), "before-migrate" in out))
    saved = [json.load(open(p)) for p in copies[2][1]]
    check(ver, "state users: --migrate-state and --forget-user save the state as it was (state.json.before-migrate), "
               "numbered, said; not in a dry run",
          [c[0] for c in copies] == [0, 0, 0, 0] and [len(c[1]) for c in copies] == [1, 2, 3, 3]
          and all(c[2] for c in copies[:3]) and not copies[3][2]
          and saved == [{"users": {"dave": {"deferred": [1]}}}, {"deferred": [3], "users": {}},
                        {"users": {"dave": {"deferred": [2]}}}], f"{copies} {saved}")
    # windarr's copy is written whole: a stop while writing it leaves no copy under its name
    for f in glob.glob(aw.STATE_PATH + ".before-migrate*"):
        os.remove(f)
    smod = aw._mods["state"]
    real_json = smod.json

    class Stopping:
        def __getattr__(self, name):
            return getattr(real_json, name)

        def dump(self, obj, fh, **kw):
            fh.write("{\"part")
            raise KeyboardInterrupt
    smod.json = Stopping()
    try:
        aw.backup({"deferred": [1]})
    except KeyboardInterrupt:
        pass
    finally:
        smod.json = real_json
    check(ver, "state users: a stop while windarr copies the state leaves no partial copy under the copy's name",
          not os.path.exists(aw.STATE_PATH + ".before-migrate"), f"{glob.glob(aw.STATE_PATH + '*')}")
    # --forget-user with --migrate-state (or --from) is refused (argparse: exit 2), nothing done
    store.clear()
    store.update({"users": {"dave": {"deferred": [1]}}})
    rc_both, _, _ = main("--migrate-state", "alice", "--from", "dave", "--forget-user", "dave")
    check(ver, "state users: --forget-user together with --migrate-state is refused, nothing done",
          rc_both == 2 and store == {"users": {"dave": {"deferred": [1]}}}, f"rc={rc_both} store={store}")
    # --migrate-state that refuses (the user has those records already) exits non-zero
    store.clear()
    store.update({"deferred": [1], "users": {"alice": {"deferred": [5]}}})
    rc5, _, o5 = main("--migrate-state", "alice")
    check(ver, "state users: a refused --migrate-state exits 1 and changes nothing",
          rc5 == 1 and store.get("deferred") == [1] and store["users"]["alice"] == {"deferred": [5]}, f"rc={rc5} {o5}")
    # 0.6's warned is dropped, not moved, and a user who has warned already isn't a reason to refuse;
    # the follows and drops moved lose 0.6's "user" field
    store.clear()
    store.update({"warned": [4], "following": {"5": {"user": "alice", "after": 1}, "6": {"user": "bob", "after": 2}},
                  "users": {"alice": {"warned": [3]}}})
    rc6, _, o6 = main("--migrate-state", "alice")
    check(ver, "state users: --migrate-state drops warned (says so, refuses nothing for it) and strips the old user field",
          rc6 == 0 and "dropped: warned" in o6 and "warned" not in o6.split("dropped")[0]
          and store["users"]["alice"].get("following") == {"5": {"after": 1}} and "warned" not in store,
          f"rc={rc6} {o6} {store}")
    # --release: one user's Sonarr down doesn't stop the others'; by hand it says who was left out
    def down(p, b, f):
        raise aw.Outage("Sonarr (alice) unreachable: ConnectionRefusedError")
    own = {"alice": apis(aw, sonarr={("PUT", "/episode/monitor"): down}),
           "bob": apis(aw, sonarr={("PUT", "/episode/monitor"): None})}
    F = full(apis(aw), own)
    aw.make_apis = lambda: F
    store.clear()
    store.update({"users": {"alice": {"deferred": [7]}, "bob": {"deferred": [8]}}})
    rc6, e6, o6 = main("--release")
    check(ver, "state users: --release goes on past one user's unreachable Sonarr, and names them",
          rc6 == 1 and store["users"]["bob"]["deferred"] == [] and store["users"]["alice"]["deferred"] == [7]
          and "alice" in o6 and "nothing done" not in o6, f"rc={rc6} {e6!r} store={store}\n{o6}")



def t_rename(aw, ver):
    """A renamed user's records (--migrate-state NEW --from OLD) keep counting: a record in a user's
    state is theirs, whatever name an old one carries."""
    if not hasattr(aw, "user_state"):
        return check(ver, "rename: records follow a renamed user", False, "not in this version")
    saved = {k: getattr(aw, k) for k in ("USERS", "SHARED_VOLUME", "make_apis", "check_setup", "FOLLOW_SEASONS")}
    real_ismount = os.path.ismount
    try:
        _t_rename(aw, ver)
    finally:
        os.path.ismount = real_ismount
        for k, v in saved.items():
            setattr(aw, k, v)


def _t_rename(aw, ver):
    now = time.time()
    old = iso(now - 30 * 86400)
    vol = os.path.join(WORK, ver, "ren", "alice") + "/"
    for t in ("X", "Z"):
        os.makedirs(vol + "Series/" + t, exist_ok=True)
    aw.USERS = {"alice": {"volume": vol, "downloads": (vol + "Downloads/",), "jellyfin_user": "alice", "seerr_id": 3,
                          "sonarr": "Sonarr alice", "radarr": None}}
    aw.SHARED_VOLUME, aw.FOLLOW_SEASONS = None, True
    os.path.ismount = lambda p: True
    # X: S1 requested and watched, followed after S1, so S2 (out 60 days ago) is wanted; Z: dropped
    eps = {10: [{"id": 100 + n + 3 * (s - 1), "seasonNumber": s, "episodeNumber": n, "monitored": s == 2, "hasFile": False,
                 "airDateUtc": iso(now - (400 if s == 1 else 60) * 86400)} for s in (1, 2) for n in (1, 2, 3)],
           11: [{"id": 200 + n, "seasonNumber": 1, "episodeNumber": n, "monitored": True, "hasFile": False,
                 "airDateUtc": iso(now - 400 * 86400)} for n in (1, 2, 3)]}
    series = [{"id": sid, "tvdbId": 490 + sid, "title": t, "path": vol + "Series/" + t, "tags": [], "monitored": True,
               "runtime": 50, "qualityProfileId": 9, "status": "continuing",
               "seasons": [{"seasonNumber": n, "monitored": sid == 11 or n == 2, "statistics": {"episodeCount": 3}}
                           for n in sorted({e["seasonNumber"] for e in eps[sid]})]}
              for sid, t in ((10, "X"), (11, "Z"))]
    U = apis(aw, sonarr={("GET", "/series"): series, ("GET", "/tag"): [], ("GET", "/queue"): {"records": []},
                         ("GET", "/rootfolder"): [{"path": vol + "Series", "freeSpace": 100e9}],
                         ("GET", "/episode"): lambda p, b, f: json.loads(json.dumps(eps[p["seriesId"]])),
                         ("GET", "/history/since"): [], ("GET", "/history/series"): [],
                         ("PUT", "/episode/monitor"): None, ("PUT", "/series/10"): None, ("PUT", "/series/11"): None,
                         ("POST", "/command"): None})
    U["radarr"] = None
    requests = [{"id": 1, "type": "tv", "serverId": 1, "requestedBy": {"id": 3}, "media": {"tvdbId": 500},
                 "status": 2, "seasons": [{"seasonNumber": 1}], "createdAt": old, "updatedAt": old}]
    A = apis(aw, seerr={("GET", "/request"): {"results": requests, "pageInfo": {"results": 1}},
                        ("GET", "/media"): {"results": [], "pageInfo": {"results": 0}}},
             jf={("GET", "/Users"): [{"Name": "alice", "Id": "alice"}], ("GET", "/Users/alice/Items"): {"Items": []}})
    F = full(A, {"alice": U})
    aw.make_apis, aw.check_setup = (lambda: F), (lambda A, st, dry, *a: {})
    # dave's records (written before records stopped naming their user), renamed to alice
    st = {"users": {"dave": {"baseline_done": True, "requests_done": [1],
                             "following": {"10": {"user": "dave", "after": 1, "title": "X", "ts": 1}},
                             "dropped": {"11": {"user": "dave", "title": "Z", "ts": 1, "eps": [201]}}}},
          "played_seen": {"dave": {"/x.mkv": int(now)}}}
    _, e_m, _ = run_quiet(aw.migrate_state, st, "alice", False, "dave")
    args = type("Args", (), {"release": False, "undrop": None, "dry_run": False, "verbose": False, "migrate_state": None})()
    _, err, out = run_quiet(aw.run, args, st)
    calls = U["sonarr"].calls
    unmon = sorted(i for c in calls if c[:2] == ("PUT", "/episode/monitor") and c[3]["monitored"] is False
                   for i in c[3]["episodeIds"])
    searched = [c[3] for c in calls if c[:2] == ("POST", "/command") and c[3]["name"] in ("SeasonSearch", "EpisodeSearch")]
    check(ver, "rename: after --from, a followed show's new season is still fetched and a dropped show stays dropped",
          e_m is None and err is None and {104, 105, 106}.isdisjoint(unmon) and {201, 202, 203} <= set(unmon)
          and any(x.get("seriesId") == 10 and x.get("seasonNumber") == 2 for x in searched)
          and not any(x.get("seriesId") == 11 or set(x.get("episodeIds") or ()) & {201, 202, 203} for x in searched),
          f"{e_m!r} {err!r} unmonitored={unmon} searched={searched}\n{out}")
    check(ver, "rename: --from moves the user's played-file memory along",
          st.get("played_seen", {}).get("alice") == {"/x.mkv": int(now)} and "dave" not in st.get("played_seen", {}),
          f"played_seen={st.get('played_seen')}")



def t_failures(aw, ver):
    """What a run's failures add up to (worse) and when main() pushes an app's error answer again."""
    if not hasattr(aw, "worse"):
        return check(ver, "failures: outages and errors", False, "not in this version")
    out, out2 = aw.Outage("Sonarr (alice) unreachable"), aw.Outage("Sonarr (carol) unreachable")

    def carrying(e, o=None):
        if o is not None:
            e.windarr_outage = o
        return e
    got = {}
    w = aw.worse(aw.Outage("a"), RuntimeError("r"))
    got["outage, real"] = isinstance(w, RuntimeError) and isinstance(getattr(w, "windarr_outage", None), aw.Outage)
    w = aw.worse(RuntimeError("r"), out)
    got["real, outage"] = getattr(w, "windarr_outage", None) is out and str(w) == "r"
    w = aw.worse(RuntimeError("first"), carrying(RuntimeError("second"), out))
    got["real, real with outage"] = str(w) == "first" and getattr(w, "windarr_outage", None) is out
    w = aw.worse(carrying(RuntimeError("first"), out), carrying(RuntimeError("second"), out2))
    got["real with outage, real with another"] = str(w) == "first" and w.windarr_outage is out
    w = aw.worse(carrying(RuntimeError("first"), out), RuntimeError("second"))
    got["real with outage, real"] = str(w) == "first" and w.windarr_outage is out
    w = aw.worse(out, out2)
    got["outage, outage"] = w is out and getattr(w, "windarr_outage", None) is None
    try:
        got["real, None"] = aw.worse(out, None) is out and str(aw.worse(RuntimeError("r"), None)) == "r"
    except Exception as e:
        got["real, None"] = repr(e) and False
    check(ver, "failures: worse() keeps every outage it outranks, between two real errors too",
          all(got.values()), f"{got}")

    # an app's error answer pushes once per app (whose) and HTTP status: another instance's error
    # pushes again, the same one doesn't
    saved = {k: getattr(aw, k) for k in ("run", "STATE_PATH", "load_state", "save_state", "load_config")}
    store, sent, real_argv, real_urlopen = {}, [], sys.argv, urllib.request.urlopen
    answers = {}

    def urlopen(req, timeout=30):
        code = answers[req.full_url.split("/api")[0]]
        raise urllib.error.HTTPError(req.full_url, code, "error", {}, io.BytesIO(f"body {time.time()}".encode()))

    def failing(name, base):
        def run(args, st):
            aw.Api(name, base + "/api/v3", {}).get(f"/series/{int(time.time() * 1000) % 1000}")
        return run
    answers.update({"http://alice:8989": 500, "http://bob:7878": 401})
    aw.load_state = lambda *a: json.loads(json.dumps(store))
    aw.save_state = lambda x: store.clear() or store.update(json.loads(json.dumps(x)))
    aw.load_config = lambda p: None
    aw.notify = lambda title, body, urgent=False: sent.append(title) or True
    urllib.request.urlopen = urlopen
    sys.argv = ["windarr"]
    try:
        for name, base in (("Sonarr (alice)", "http://alice:8989"), ("Radarr (bob)", "http://bob:7878"),
                           ("Radarr (bob)", "http://bob:7878")):
            aw.run = failing(name, base)
            aw.STATE_PATH = os.path.join(WORK, f"{ver}-fail-{time.time()}", "state.json")
            run_quiet(aw.main)
    finally:
        urllib.request.urlopen = real_urlopen
        sys.argv = real_argv
        aw.notify = lambda title, body, urgent=False: None
        for k, v in saved.items():
            setattr(aw, k, v)
    check(ver, "failures: two instances' error answers push twice; the same one again doesn't",
          sent == ["windarr failed", "windarr failed"] and "Radarr (bob)" in store.get("last_error", "")
          and "401" in store.get("last_error", ""), f"sent={sent} last_error={store.get('last_error')}")
    # an app restarting answers 502, then 503: one push (5xx as one); 401 then 404 are two problems
    store.clear()
    sent.clear()
    aw.load_state = lambda *a: json.loads(json.dumps(store))
    aw.save_state = lambda x: store.clear() or store.update(json.loads(json.dumps(x)))
    aw.load_config = lambda p: None
    aw.notify = lambda title, body, urgent=False: sent.append(title) or True
    urllib.request.urlopen = urlopen
    sys.argv = ["windarr"]
    try:
        for code in (502, 503, 401, 404):
            answers["http://alice:8989"] = code
            aw.run = failing("Sonarr (alice)", "http://alice:8989")
            aw.STATE_PATH = os.path.join(WORK, f"{ver}-fail5-{time.time()}", "state.json")
            run_quiet(aw.main)
    finally:
        urllib.request.urlopen = real_urlopen
        sys.argv = real_argv
        aw.notify = lambda title, body, urgent=False: None
        for k, v in saved.items():
            setattr(aw, k, v)
    check(ver, "failures: an app's 5xx answers are one problem (502 then 503: one push); 401 then 404 are two",
          sent == ["windarr failed"] * 3, f"sent={sent}")



def t_routing(aw, ver):
    """C5: Seerr sends each user's requests to their own instance (checks.check_routing, from the setup
    check, with two or more users), and no Seerr server is two users'."""
    if not hasattr(aw, "user_state"):
        return check(ver, "routing: Seerr's request destinations", False, "not in this version")

    def instance(u):
        U = apis(aw, sonarr={("GET", "/config/mediamanagement"): {"copyUsingHardlinks": True,
                                                                  "autoUnmonitorPreviouslyDownloadedEpisodes": True},
                             ("GET", "/config/downloadclient"): {"enableCompletedDownloadHandling": True},
                             ("GET", "/downloadclient"): [{"name": "D", "implementation": "Deluge", "protocol": "torrent",
                                                           "enable": True, "fields": []}],
                             ("GET", "/rootfolder"): [{"path": f"/Volumes/{u.capitalize()}/Series"}]})
        U["radarr"] = None
        return U

    def probs(users=None, servers=None, labels=("Alice", "Bob"), who=("alice", "bob")):
        """check_setup's problems with a Seerr whose users are `users` ({label: GET /user answer}) and
        whose Sonarr servers are `servers` (ids 1 alice's, 2 bob's)."""
        users = users or {"alice": seerr_user("alice", 1), "bob": seerr_user("bob", 2)}
        users = {u: (dict(v, requestServices=[x for x in v["requestServices"] if x.startswith("sonarr")])
                     if "requestServices" in v else v) for u, v in users.items()}   # (Sonarr only here)
        A = apis(aw, seerr={("GET", f"/user/{aw.USERS[u]['seerr_id']}"): v for u, v in users.items()})
        A["cfg"]["sonarr"] = servers if servers is not None else \
            [{"id": i, "name": f"Sonarr {n}", "preventSearch": True, "requestButtonLabel": n} for i, n in ((1, labels[0]), (2, labels[1]))]
        A["cfg"]["radarr"] = []
        with only_users(aw, *who):
            p, err, out = run_quiet(aw.check_setup, full(A, {u: instance(u) for u in who}), {}, False)
        return {k: v for k, v in (p or {}).items() if k.startswith("seerr:")}, err
    ok, e_ok = probs()
    srv = lambda i, n, **kw: dict({"id": i, "name": f"Sonarr {n}", "preventSearch": True, "requestButtonLabel": n}, **kw)
    default, e_d = probs(servers=[srv(1, "Alice"), srv(2, "Bob", isDefault=True)])
    one, e_one = probs(users={"alice": seerr_user("alice", 1)}, servers=[srv(1, "Alice", isDefault=True)], who=("alice",))
    check(ver, "routing: a default Sonarr/Radarr server in Seerr is a problem (with two or more users), saying where",
          e_ok is None and ok == {} and e_d is None and list(default) == ["seerr:sonarr:default"]
          and "Settings > Services > Sonarr Bob" in default["seerr:sonarr:default"] and e_one is None and one == {},
          f"ok={ok} {e_ok!r} default={default} one={one} {e_one!r}")
    wrong, e_w = probs(users={"alice": seerr_user("alice", 1), "bob": dict(seerr_user("bob", 2), requestServices=["sonarr:1"])})
    unlabeled, e_l = probs(servers=[srv(1, "Alice"), srv(2, "Bob", requestButtonLabel="")])
    check(ver, "routing: a user's request destinations must be exactly their own servers, each with a label",
          e_w is None and list(wrong) == ["seerr:routing:bob"] and "Users > bob > Settings" in wrong["seerr:routing:bob"]
          and e_l is None and list(unlabeled) == ["seerr:sonarr:2:label"]
          and "Request Button Label" in unlabeled["seerr:sonarr:2:label"], f"wrong={wrong} unlabeled={unlabeled}")
    extra_grant, e_x = probs(users={"alice": seerr_user("alice", 1),
                                    "bob": dict(seerr_user("bob", 2), requestServices=["sonarr:2", "sonarr:1"])})
    check(ver, "routing: one destination too many (another user's server) is a problem too",
          e_x is None and list(extra_grant) == ["seerr:routing:bob"], f"{extra_grant}")
    # a non-admin who may manage requests (16) or use advanced requests (8192): their form ignores
    # request destinations and picks the first server; request + auto-approve (160) is fine
    perms = {}
    for bits in (16, 8192, 160):
        perms[bits], _ = probs(users={"alice": seerr_user("alice", 1), "bob": dict(seerr_user("bob", 2), permissions=bits)})
    check(ver, "routing: a non-admin with Manage Requests or Advanced Requests is a problem (their form ignores "
               "destinations), saying where to take it away",
          list(perms[16]) == ["seerr:advanced:bob"] and list(perms[8192]) == ["seerr:advanced:bob"] and perms[160] == {}
          and "Users > bob > Settings > Permissions" in perms[16]["seerr:advanced:bob"], f"{perms}")
    stock = {u: {"jellyfinUsername": u, "permissions": 0} for u in ("alice", "bob")}
    st_probs, e_s = probs(users=stock)
    check(ver, "routing: a Seerr without request destinations (stock Seerr) is one problem, not one per user",
          e_s is None and list(st_probs) == ["seerr:routing"] and "SeerrNG" in st_probs["seerr:routing"], f"{st_probs}")
    admin = {"alice": seerr_user("alice", 1, admin=True), "bob": seerr_user("bob", 2)}
    first_ok, e_f1 = probs(users=admin)
    first_bad, e_f2 = probs(users=admin, servers=[srv(2, "Bob"), srv(1, "Alice")])
    first_4k, e_f3 = probs(users=admin, servers=[srv(3, "Bob 4K", is4k=True), srv(1, "Alice"), srv(2, "Bob")])
    check(ver, "routing: an admin's server comes first in Seerr's list (their form picks the first)",
          e_f1 is None and first_ok == {} and e_f2 is None and list(first_bad) == ["seerr:sonarr:first"]
          and "Sonarr Bob" in first_bad["seerr:sonarr:first"] and e_f3 is None and first_4k == {},
          f"ok={first_ok} bad={first_bad} 4k={first_4k}")

    # make_apis: no Seerr server is two users'; one a user names must exist (by name or id)
    seerr_json = os.path.join(WORK, ver + "-routing-seerr.json")
    with open(seerr_json, "w") as f:
        json.dump({"sonarr": [{"id": 0, "name": "Sonarr", "hostname": "h", "port": 1, "apiKey": "k"}], "radarr": [],
                   "main": {"apiKey": "k"}, "jellyfin": {"apiKey": "k"}}, f)
    saved = aw.USERS, aw.SEERR_SETTINGS
    try:
        aw.SEERR_SETTINGS = seerr_json
        aw.USERS = {u: dict(saved[0][u], sonarr="Sonarr", radarr=None) for u in ("alice", "bob")}
        _, e_shared, _ = run_quiet(aw.real_make_apis)
        aw.USERS = {"alice": dict(saved[0]["alice"], sonarr="Sonarr", radarr=None),
                    "bob": dict(saved[0]["bob"], sonarr="Sonarr Bob", radarr=None)}
        _, e_missing, _ = run_quiet(aw.real_make_apis)
        with open(seerr_json, "w") as f:
            json.dump({"sonarr": [], "radarr": [{"id": 4, "name": "Radarr", "hostname": "h", "port": 1, "apiKey": "k"}],
                       "main": {"apiKey": "k"}, "jellyfin": {"apiKey": "k"}}, f)
        aw.USERS = {u: dict(saved[0][u], sonarr=None, radarr=4) for u in ("alice", "bob")}
        _, e_radarr, _ = run_quiet(aw.real_make_apis)
    finally:
        aw.USERS, aw.SEERR_SETTINGS = saved
    check(ver, "routing: two users naming the same Seerr server is a setup problem, saying whose and which",
          isinstance(e_shared, aw.SetupProblem) and "seerr:sonarr:0:shared" in e_shared.sig
          and "alice and bob have the same Sonarr server" in str(e_shared)
          and isinstance(e_missing, aw.SetupProblem) and "no Sonarr server(s) named 'Sonarr Bob'" in str(e_missing)
          and isinstance(e_radarr, aw.SetupProblem) and "seerr:radarr:4:shared" in e_radarr.sig,
          f"{e_shared!r} {e_missing!r} {e_radarr!r}")



def t_setup_errors(aw, ver):
    """Errors and outages around the setup check, and how main() remembers what it pushed."""
    if not hasattr(aw, "user_state"):
        return check(ver, "setup errors: per user", False, "not in this version")
    names = ("make_apis", "run", "STATE_PATH", "load_state", "save_state", "load_config")
    saved = {k: getattr(aw, k) for k in names}
    sent = []
    aw.notify = lambda title, body, urgent=False: sent.append(title) or True
    try:
        with only_users(aw, "alice", "bob"):
            _t_setup_errors(aw, ver, sent)
    finally:
        aw.notify = lambda title, body, urgent=False: None
        for k, v in saved.items():
            setattr(aw, k, v)


def _t_setup_errors(aw, ver, sent):
    good = {"copyUsingHardlinks": True, "autoUnmonitorPreviouslyDownloadedEpisodes": True}

    def instance(u, mm=good):
        U = apis(aw, sonarr={("GET", "/config/mediamanagement"): mm,
                             ("GET", "/config/downloadclient"): {"enableCompletedDownloadHandling": True},
                             ("GET", "/downloadclient"): [{"name": "D", "implementation": "Deluge", "protocol": "torrent",
                                                           "enable": True, "fields": []}],
                             ("GET", "/rootfolder"): [{"path": f"/Volumes/{u.capitalize()}/Series"}]})
        U["radarr"] = None
        return U

    def setup():
        own = {u: instance(u) for u in ("alice", "bob")}
        A = apis(aw, seerr={("GET", "/user/3"): dict(seerr_user("alice", 1), requestServices=["sonarr:1"]),
                            ("GET", "/user/2"): dict(seerr_user("bob", 2), requestServices=["sonarr:2"])})
        F = full(A, own)
        A["cfg"].update({"sonarr": [{"id": i, "preventSearch": True, "requestButtonLabel": n}
                                    for i, n in ((1, "Alice"), (2, "Bob"))], "radarr": []})
        return F, own

    def answers(who, code):
        def f(p, b, x):
            raise ApiErr(f"Sonarr ({who}) GET /config/mediamanagement: HTTP {code}")
        return f

    def unreachable(who):
        def f(p, b, x):
            raise aw.Outage(f"Sonarr ({who}) unreachable: ConnectionRefusedError")
        return f

    def main(store):
        aw.load_state = lambda *a: json.loads(json.dumps(store))
        aw.save_state = lambda x: store.clear() or store.update(json.loads(json.dumps(x)))
        aw.load_config = lambda p: None
        aw.STATE_PATH = os.path.join(WORK, f"{ver}-se-{time.time()}", "state.json")
        real = sys.argv
        sys.argv = ["windarr"]
        try:
            return run_quiet(aw.main)
        finally:
            sys.argv = real
    known = {"sonarr:alice:hardlinks": "Sonarr (alice): 'Use Hardlinks instead of Copy' is off"}

    # a known problem of alice's that can't be checked (her Sonarr answers 401) while bob's Sonarr has
    # been unreachable for 20 minutes: the error raised carries bob's outage, which keeps its clock
    F, own = setup()
    own["alice"]["sonarr"].routes[("GET", "/config/mediamanagement")] = answers("alice", 401)
    own["bob"]["sonarr"].routes[("GET", "/config/mediamanagement")] = unreachable("bob")
    aw.make_apis = lambda: F
    store = {"setup_problems": dict(known), "setup_user_problems": {"alice": sorted(known)},
             "last_error": "setup: sonarr:alice:hardlinks", "outage_since": time.time() - 1200}
    sent.clear()
    main(store)
    check(ver, "setup errors: an error out of the setup check while a problem is known carries a user's outage",
          "windarr: an app can't be reached" in sent and store.get("outage_since") is not None
          and store.get("outage_alerted") is True, f"sent={sent} store={store}")

    # two users' instances answering errors, only the second with kept problems: that user's error is raised
    F, own = setup()
    own["alice"]["sonarr"].routes[("GET", "/config/mediamanagement")] = answers("alice", 500)
    own["bob"]["sonarr"].routes[("GET", "/config/mediamanagement")] = answers("bob", 401)
    st = {"setup_problems": {"sonarr:bob:hardlinks": "x"}, "setup_user_problems": {"bob": ["sonarr:bob:hardlinks"]}}
    _, err, _ = run_quiet(aw.check_setup, F, st, False)
    check(ver, "setup errors: the error raised for kept problems is that user's (not another user's before them)",
          isinstance(err, ApiErr) and "bob" in str(err) and "401" in str(err), f"{err!r}")

    # a setup problem carries an outage, never an error answer (alice answers 401 with nothing kept; bob,
    # with a kept problem, is unreachable)
    F, own = setup()
    own["alice"]["sonarr"].routes[("GET", "/config/mediamanagement")] = answers("alice", 401)
    own["bob"]["sonarr"].routes[("GET", "/config/mediamanagement")] = unreachable("bob")
    aw.make_apis = lambda: F
    args = type("Args", (), {"release": False, "undrop": None, "dry_run": False, "verbose": False, "migrate_state": None})()
    st = {"setup_problems": {"sonarr:bob:hardlinks": "x"}, "setup_user_problems": {"bob": ["sonarr:bob:hardlinks"]}}
    _, err, _ = run_quiet(aw.run, args, st)
    check(ver, "setup errors: a setup problem carries the outage the check contained, not an error answer",
          isinstance(err, aw.SetupProblem) and isinstance(getattr(err, "windarr_outage", None), aw.Outage),
          f"{err!r} {getattr(err, 'windarr_outage', None)!r}")

    # main() remembers setup problems and errors apart, through the real run(): a setup problem and an
    # error answer from its user's instance in turn push once each, not every run; a setup problem from
    # anywhere (make_apis, the state, the check) is pushed again once it went (the setup check passed)
    # and came back, also with only outages (or other errors) in between; "recovered" once
    problem = aw.SetupProblem(dict(known))
    real = {k: getattr(aw, k) for k in ("check_setup", "gather_shared", "gather_user")}

    def runs(*seq, store=None):
        store = {} if store is None else store
        for what in seq:
            F, own = setup()

            def make(what=what):
                if what == "M":
                    raise aw.SetupProblem({"state:legacy": "y"})
                if what == "Ebefore":
                    raise ValueError("Seerr's settings.json half written")
                return F

            def check_fn(A, st, dry, *a, what=what):
                if what == "setup":
                    st["setup_problems"] = dict(known)
                    return dict(known)
                if what == "401":
                    st["setup_problems"] = dict(known)
                    raise ApiErr("Sonarr (alice) GET /config/mediamanagement: HTTP 401", app="Sonarr (alice)",
                                 status=401) if "app" in ApiErr.__init__.__code__.co_varnames else ApiErr("x")
                st["setup_problems"] = {}
                return {}

            def requests(p, b, f, what=what):
                if what == "bug":
                    raise ValueError("a bug after the setup check")
                if what == "O":
                    raise aw.Outage("Seerr unreachable: ConnectionRefusedError")
                return {"results": [], "pageInfo": {"results": 0}}
            F["seerr"].routes.update({("GET", "/request"): requests,
                                      ("GET", "/media"): {"results": [], "pageInfo": {"results": 0}}})
            aw.make_apis, aw.check_setup = make, check_fn
            # (a clean run: nothing in anyone's instances)
            aw.gather_shared = lambda A, st: dict(zip(("requests", "all_requests"), [aw.paged(A["seerr"], "/request")] * 2),
                                                  played={}, played_seen={}, arr_owners=None, torrents_fp=None)
            aw.gather_user = lambda A, shared, label: dict(
                {"user": label, "series": [], "movies": [], "queue": [], "rqueue": [], "roots": [], "tags": {},
                 "rtags": {}, "requests": [], "tv_requests": {}}, **{k: shared[k] for k in aw.SHARED if k in shared})
            try:
                outs.append(main(store)[2])
            finally:
                for k, v in real.items():
                    setattr(aw, k, v)
        return store
    outs = []
    sent.clear()
    runs("setup", "401", "setup", "401", "setup")
    alternating = list(sent)
    sent.clear()
    runs("setup", store={"last_error": problem.sig})        # (a state from before setup_alerted)
    upgraded = list(sent)
    sent.clear()
    runs("setup", "bug", "setup")
    back = list(sent)
    sent.clear()
    runs("setup", "O", "O", "setup")
    back_outage = list(sent)
    sent.clear()
    runs("M", "Ebefore", "M", "Ebefore", "M")
    before = list(sent)
    outs.clear()
    runs("setup", None, None)
    check(ver, "setup errors: a setup problem and an error in turn push once each, not every run",
          alternating == ["windarr: setup problem", "windarr failed"], f"{alternating}")
    check(ver, "setup errors: an old state's pushed setup problem isn't pushed again; one that went and came back is",
          upgraded == [] and back == ["windarr: setup problem", "windarr failed", "windarr: setup problem"],
          f"upgraded={upgraded} back={back}")
    check(ver, "setup errors: a setup problem back after only outage runs is pushed again; one from make_apis or the "
               "state isn't pushed again for an error before the setup check",
          back_outage == ["windarr: setup problem", "windarr: setup problem"]
          and before == ["windarr: setup problem", "windarr failed"], f"outage={back_outage} before={before}")
    check(ver, "setup errors: 'recovered' is said once after a setup problem",
          "recovered" in outs[1] and "recovered" not in outs[2], f"{[o[-900:] for o in outs]}")

    # the fingerprint leaves out media types windarr doesn't handle (a music request coming or changing)
    shared = {"played": {}, "requests": [{"id": 1, "type": "tv", "status": 2, "updatedAt": "a"}]}
    music = {"id": 2, "type": "music", "status": 1, "updatedAt": "b"}
    fps = [aw.fingerprint(dict(shared, requests=shared["requests"] + extra), {}) for extra in
           ([], [music], [dict(music, status=2, updatedAt="c")])]
    check(ver, "setup errors: a music request coming or changing doesn't change the fingerprint",
          len(set(fps)) == 1, f"{fps}")



# ------------------------------------------------------------------ examples/split-shared-instance.py (0.7)
class FakeArr:
    """An in-memory Sonarr or Radarr for the split script. What it models: series/movies, their
    episodes (from a catalog of what exists, its own per instance), and which files are where (a
    shared "disk": path -> {(season, episode)} or True for a movie); tags, root folders, quality
    profiles (names, or whole profiles), import lists and Radarr collections, the queue. Adding a
    title starts a refresh (GET /command shows it running until polled once; it makes the episodes,
    without their files); only a rescan (RescanSeries/RescanMovie) reads the disk, and an old
    instance knows what was on disk at its last scan. A series update that changes a season's flag
    sets all that season's episodes. `ignore_monitor`: (season, episode) keys whose monitoring PUT
    is ignored; `remap`: {path: {(s, e) on disk: (s, e) it's taken for}} (a file mapped to another
    episode). A rescan that finds a file gone unmonitors its episode or movie ("Unmonitor Deleted",
    which windarr wants on). `no_refresh`: a refresh that makes nothing (metadata down);
    `ignore_season_flags`: a series update whose season flags don't take. A refresh (an add's, or
    a posted RefreshSeries/RefreshMovie) is seen running at the first poll (GET /command or
    /command/ID); it does its work and is completed at the next. `fail_commands`: {command name: {"message": ..., "exception": ...}}, a command
    that ends failed, saying so. `client`: the downloads of a client whose folder the instance
    watches ({"path": the title's, "keys": [(season, episode)] or None for a movie, "downloadId",
    "status", "state", "sizeleft", "messages", "per": {(season, episode): fields of that record
    only}, "grabbed": True when this instance grabbed it}): RefreshMonitoredDownloads puts each one
    in the queue (one record per episode; a title it doesn't have: an unknown item, returned only
    with includeUnknown*Items) unless it's there already or was set aside. DELETE /queue/ID, as
    Sonarr does: the whole download (every record of it) leaves the queue, its params recorded in
    `queue_deletes`; Sonarr then ignores it (a downloadIgnored event); an id not in the queue: 404.
    GET /history?downloadId=: that download's events (a grab, for one it grabbed). calls: every (method, path, params, body); `events` (shared): the same, in one list across
    instances."""

    class NotFound(Exception):
        """A GET of a title it doesn't have (HTTP 404)."""
    def __init__(self, app, folder, catalog, disk, first_id, titles=(), roots=(), profiles=("HD",), tags=(),
                 queue=(), files_missing=(), events=None, importlists=(), collections=()):
        self.app, self.folder, self.catalog, self.disk = app, folder, catalog, disk
        self.next_id, self.calls, self.events = first_id, [], events if events is not None else []
        self.items, self.eps = {}, {}         # id -> title; series id -> [episodes]
        self.tags = {i + 1: label for i, label in enumerate(tags)}
        self.roots = list(roots)
        self.profiles = [dict(p, id=i + 1) if isinstance(p, dict) else {"id": i + 1, "name": p}
                         for i, p in enumerate(profiles)]
        self.queue = list(queue)
        self.files_missing = set(files_missing)   # (paths whose scan finds nothing: verification fails)
        self.fail = {}                            # (method, path) -> exception to raise
        self.ignore_monitor, self.remap = set(), {}
        self.no_refresh = self.ignore_season_flags = False
        self.importlists, self.collections = list(importlists), list(collections)
        self.commands, self.refreshing = {}, {}   # id -> command; command id -> title id refreshing
        self.fail_commands = {}
        self.client, self.ignored, self.queue_deletes, self.history = [], set(), [], {}
        for t in titles:
            self.add(dict(t), monitored_eps=t.get("_mon"), scanned=True)

    def new_id(self):
        self.next_id += 1
        return self.next_id

    def files(self, path):
        if path in self.files_missing:
            return set()
        on = set(self.disk.get(path, ()))
        remap = self.remap.get(path, {})
        return {remap.get(k, k) for k in on}

    def add(self, t, monitored_eps=None, scanned=False):
        t.pop("_mon", None)
        t["id"] = t.get("id") or self.new_id()
        self.items[t["id"]] = t
        if self.app == "Sonarr":
            self.eps[t["id"]] = []
            if scanned:
                self.refresh(t["id"], monitored_eps)
                self.rescan(t["id"])
        else:
            t["hasFile"] = bool(scanned and self.files(t["path"]) if not isinstance(self.disk.get(t["path"]), bool)
                                else scanned and t["path"] in self.disk and t["path"] not in self.files_missing)
        return t

    def refresh(self, sid, monitored_eps=None):
        """The episodes the catalog has that the series hasn't yet (no files: a rescan finds them),
        each monitored as its season's flag (or `monitored_eps` for a starting title)."""
        if self.no_refresh:
            return
        t = self.items[sid]
        now = set(self.catalog[t["tvdbId"]])       # (what the metadata has today: one it lost goes)
        self.eps[sid] = [e for e in self.eps[sid] if (e["seasonNumber"], e["episodeNumber"]) in now]
        have = {(e["seasonNumber"], e["episodeNumber"]) for e in self.eps[sid]}
        known = {x["seasonNumber"] for x in t.get("seasons") or []}   # (a new season: by monitorNewItems)
        t.setdefault("seasons", []).extend({"seasonNumber": n, "monitored": t.get("monitorNewItems") == "all"}
                                           for n in sorted({sn for sn, _ in self.catalog[t["tvdbId"]]} - known))
        flags = {x["seasonNumber"]: x.get("monitored") for x in t.get("seasons") or []}
        for sn, en in self.catalog[t["tvdbId"]]:
            if (sn, en) not in have:
                self.eps[sid].append({"id": self.new_id(), "seriesId": sid, "seasonNumber": sn, "episodeNumber": en,
                                      "monitored": (sn, en) in monitored_eps if monitored_eps is not None
                                      else bool(flags.get(sn)), "hasFile": False})

    def rescan(self, i):
        t = self.items[i]
        if self.app == "Sonarr":
            on = self.files(t["path"])
            for e in self.eps[i]:
                had, e["hasFile"] = e["hasFile"], (e["seasonNumber"], e["episodeNumber"]) in on
                if had and not e["hasFile"]:
                    e["monitored"] = False        # (Unmonitor Deleted Episodes)
        else:
            had, t["hasFile"] = t.get("hasFile"), t["path"] in self.disk and t["path"] not in self.files_missing
            if had and not t["hasFile"]:
                t["monitored"] = False            # (Unmonitor Deleted Movies)

    def refresh_downloads(self):
        """The client's downloads into the queue (RefreshMonitoredDownloads)."""
        there = {r.get("downloadId") for r in self.queue}
        kind, key = ("series", "seriesId") if self.app == "Sonarr" else ("movie", "movieId")
        for d in self.client:
            if d["downloadId"] in there or d["downloadId"] in self.ignored:
                continue
            t = next((x for x in self.items.values() if x["path"] == d["path"]), None)
            common = {"downloadId": d["downloadId"], "title": d.get("title", d["downloadId"]),
                      "status": d.get("status", "completed"), "trackedDownloadStatus": "warning",
                      "trackedDownloadState": d.get("state", "downloading"), "sizeleft": d.get("sizeleft", 0),
                      "protocol": "torrent", "downloadClient": "Transmission",
                      "statusMessages": [{"title": d.get("title", ""), "messages": d.get("messages", [])}]}
            if d.get("grabbed") and not self.history.get(d["downloadId"]):
                self.history[d["downloadId"]] = [{"eventType": "grabbed"}]
            for k in (d.get("keys") or [None]):
                r = dict(common, id=self.new_id(), **(d.get("per") or {}).get(k, {}))
                if t is not None:
                    r[key] = t["id"]
                    if k is not None:
                        r["episodeId"] = next(e["id"] for e in self.eps[t["id"]]
                                              if (e["seasonNumber"], e["episodeNumber"]) == k)
                self.queue.append(r)

    def finish(self, c):
        """A running refresh, polled: seen running the first time, done (its work) the next."""
        if c["status"] == "started" and not c.get("seen"):
            c["seen"] = True
        elif c["status"] == "started":
            c["status"] = "completed"
            if c["name"] == "RefreshSeries" and c["body"].get("seriesId") in self.items:
                self.refresh(c["body"]["seriesId"])

    def view(self, t):
        t = json.loads(json.dumps(t))
        if self.app == "Sonarr":
            t["statistics"] = {"episodeFileCount": sum(e["hasFile"] for e in self.eps[t["id"]])}
        return t

    def handle(self, method, path, params, body):
        self.calls.append((method, path, params, body))
        self.events.append((self.app, self.folder, method, path, json.loads(json.dumps(body))))
        if (method, path) in self.fail:
            raise self.fail[(method, path)]
        kind = "series" if self.app == "Sonarr" else "movie"
        parts = path.strip("/").split("/")
        if path == "/system/status":
            return {"appName": self.app, "appData": self.folder}
        if path == "/tag":
            if method == "POST":
                i = max(self.tags, default=0) + 1
                self.tags[i] = body["label"]
                return {"id": i, "label": body["label"]}
            return [{"id": i, "label": label} for i, label in self.tags.items()]
        if path == "/rootfolder":
            return [{"path": r} for r in self.roots]
        if path == "/qualityprofile":
            return json.loads(json.dumps(self.profiles))
        if path == "/importlist":
            return self.importlists
        if path == "/collection":
            return self.collections
        if path == "/queue":
            unknown = (params or {}).get("includeUnknownSeriesItems" if self.app == "Sonarr"
                                         else "includeUnknownMovieItems") == "true"
            key = "seriesId" if self.app == "Sonarr" else "movieId"
            return {"records": json.loads(json.dumps([r for r in self.queue if unknown or key in r]))}
        if path == "/history":
            dl = (params or {}).get("downloadId")
            recs = [dict(h, downloadId=dl) for h in self.history.get(dl, [])]
            return {"totalRecords": len(recs), "records": recs}
        if parts[0] == "queue" and method == "DELETE":
            i = int(parts[1])
            self.queue_deletes.append((i, dict(params)))
            hit = next((r for r in self.queue if r.get("id") == i), None)
            if hit is None:
                raise self.NotFound(f"FakeArr {self.app} DELETE {path}: HTTP 404")
            self.queue = [r for r in self.queue if r.get("downloadId") != hit["downloadId"]]
            if params.get("removeFromClient") == "false":     # (downloadIgnored: it stays out)
                self.ignored.add(hit["downloadId"])
                self.history.setdefault(hit["downloadId"], []).append({"eventType": "downloadIgnored"})
            return None
        if path == "/command":
            if method == "POST":
                cid = len(self.commands) + 1
                self.commands[cid] = dict(body=body, name=body["name"], status="completed", id=cid)
                key = "seriesId" if self.app == "Sonarr" else "movieId"
                if body["name"] == "RefreshMonitoredDownloads":
                    self.refresh_downloads()
                if body["name"] in self.fail_commands:
                    self.commands[cid].update(self.fail_commands[body["name"]], status="failed")
                elif body["name"] in ("RescanSeries", "RescanMovie") and body.get(key) in self.items:
                    self.rescan(body[key])
                elif body["name"] in ("RefreshSeries", "RefreshMovie"):
                    self.commands[cid]["status"] = "started"     # (its work done once it's been seen running)
                return {"id": cid, "name": body["name"]}
            for c in self.commands.values():
                self.finish(c)
            return [dict(c) for c in self.commands.values() if c["status"] == "started"]
        if parts[0] == "command":
            c = self.commands[int(parts[1])]
            self.finish(c)
            return dict(c)
        if path == "/episode":
            return json.loads(json.dumps(self.eps.get(int(params["seriesId"]), [])))
        if path == "/episode/monitor":
            for eps in self.eps.values():
                for e in eps:
                    if e["id"] in body["episodeIds"] and (e["seasonNumber"], e["episodeNumber"]) not in self.ignore_monitor:
                        e["monitored"] = body["monitored"]
            return None
        if parts[0] == kind and len(parts) == 1:
            if method == "POST":
                t = self.add(dict(body, monitored=body.get("monitored")))
                if self.app == "Sonarr":         # (its refresh runs in the background)
                    cid = len(self.commands) + 1
                    self.commands[cid] = {"id": cid, "name": "RefreshSeries", "status": "started",
                                          "body": {"seriesId": t["id"]}}
                return self.view(t)
            return [self.view(t) for t in self.items.values()]
        if parts[0] == kind:
            i = int(parts[1])
            if method == "GET":
                if i not in self.items:
                    raise self.NotFound(f"FakeArr {self.app} GET {path}: HTTP 404")
                return self.view(self.items[i])
            if method == "PUT":
                if self.app == "Sonarr" and self.ignore_season_flags:
                    body = dict(body, seasons=self.items[i].get("seasons"))
                if self.app == "Sonarr":   # (as Sonarr does: a season whose flag changes sets all its episodes)
                    was = {x["seasonNumber"]: x.get("monitored") for x in self.items[i].get("seasons") or []}
                    for x in body.get("seasons") or []:
                        if x["seasonNumber"] in was and bool(was[x["seasonNumber"]]) != bool(x.get("monitored")):
                            for e in self.eps[i]:
                                if e["seasonNumber"] == x["seasonNumber"]:
                                    e["monitored"] = bool(x.get("monitored"))
                self.items[i].update({k: v for k, v in body.items() if k != "statistics"})
                return self.view(self.items[i])
            if method == "DELETE":
                self.items.pop(i)
                self.eps.pop(i, None)
                return None
        raise AssertionError(f"FakeArr {self.app}: unexpected {method} {path}")


def t_split(aw, ver):
    """examples/split-shared-instance.py: one user's titles from the shared instances to their own."""
    path = os.path.join(REPO, "examples", "split-shared-instance.py")
    if not os.path.exists(path):
        return check(ver, "split: the migration script exists", False, path)
    spec = importlib.util.spec_from_file_location(f"split_{ver}", path)
    sp = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sp)
    sp.POLL = 0
    base = os.path.join(WORK, ver, "split")

    def folder(name, port):
        d = os.path.join(base, name)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "config.xml"), "w") as f:
            f.write(f"<Config><Port>{port}</Port><UrlBase></UrlBase><ApiKey>key{port}</ApiKey></Config>")
        return d
    dirs = {name: folder(name, port) for name, port in
            (("old-sonarr", 8989), ("new-sonarr", 8990), ("old-radarr", 7878), ("new-radarr", 7879))}
    catalog = {500: [(0, 1), (1, 1), (1, 2), (1, 3), (2, 1), (2, 2)], 501: [(1, 1), (1, 2)], 502: [(1, 1)],
               503: [(1, 1), (1, 2)]}

    def instances(**kw):
        """The old and new instances: the old ones hold chess's A (id 101) and D, movie M (id 301),
        chess2's B and the keeper's C; the new ones are empty, with chess's root folders and profiles."""
        disk = kw.get("disk") or {"/Volumes/Chess/Series/A": {(1, 1), (1, 2)}, "/Volumes/Chess/Series/sub/D": {(1, 1)},
                                  "/Volumes/Chess2/Series/B": {(1, 1)}, "/Volumes/Max/Series/C": {(1, 1)},
                                  "/Volumes/Chess/Movies/M": True}
        events = []
        old_s = FakeArr("Sonarr", dirs["old-sonarr"], catalog, disk, 100, tags=("chess", "no-window"),
                        roots=("/Volumes/Chess/Series", "/Volumes/Chess2/Series", "/Volumes/Max/Series"),
                        profiles=("SD", "HD"), queue=kw.get("queue", ()), events=events,
                        importlists=kw.get("importlists", ()), titles=[
            {"title": "A", "tvdbId": 500, "path": "/Volumes/Chess/Series/A", "qualityProfileId": 2, "tags": [1, 2],
             "seriesType": "standard", "seasonFolder": True, "monitorNewItems": kw.get("new_items", "all"),
             "monitored": True,
             # (by hand: a special monitored in the unmonitored specials, S1E2 unmonitored in monitored S1,
             # S2E1 monitored in unmonitored S2; S1E3 held back by windarr: deferred)
             "seasons": [{"seasonNumber": 0, "monitored": False}, {"seasonNumber": 1, "monitored": True},
                         {"seasonNumber": 2, "monitored": False}],
             "_mon": {(0, 1), (1, 1), (2, 1)}},
            {"title": "D", "tvdbId": 503, "path": "/Volumes/Chess/Series/sub/D", "qualityProfileId": 2, "tags": [],
             "monitored": True, "seasons": [{"seasonNumber": 1, "monitored": True}], "_mon": {(1, 1), (1, 2)}},
            {"title": "B", "tvdbId": 501, "path": "/Volumes/Chess2/Series/B", "qualityProfileId": 2, "tags": [],
             "monitored": True, "seasons": [{"seasonNumber": 1, "monitored": True}], "_mon": {(1, 1)}},
            {"title": "C", "tvdbId": 502, "path": "/Volumes/Max/Series/C", "qualityProfileId": 1, "tags": [],
             "monitored": True, "seasons": [{"seasonNumber": 1, "monitored": True}], "_mon": set()}])
        new_s = FakeArr("Sonarr", kw.get("new_dir", dirs["new-sonarr"]), kw.get("new_catalog", catalog), disk, 1000,
                        tags=("chess",), roots=kw.get("roots", ("/Volumes/Chess/Series",)),
                        profiles=kw.get("profiles", ("HD",)), files_missing=kw.get("missing", ()), events=events,
                        titles=kw.get("new_titles", ()))
        old_r = FakeArr("Radarr", dirs["old-radarr"], catalog, disk, kw.get("r_first", 300), roots=("/Volumes/Chess/Movies",),
                        profiles=("HD",), events=events, collections=kw.get("collections", ()),
                        titles=[{"title": "M", "tmdbId": 77, "path": "/Volumes/Chess/Movies/M", "qualityProfileId": 1,
                                 "tags": [], "monitored": kw.get("movie_monitored", True),
                                 "minimumAvailability": "released"}])
        new_r = FakeArr("Radarr", dirs["new-radarr"], catalog, disk, 3000, roots=("/Volumes/Chess/Movies",),
                        profiles=("HD",), events=events, files_missing=kw.get("missing", ()))
        return {"old-sonarr": old_s, "new-sonarr": new_s, "old-radarr": old_r, "new-radarr": new_r}

    def run(fakes, *extra, state=None, apply=True, sonarr=True, radarr=True, new_sonarr=None, spath=None,
            missing_dirs=(), empty=(), config=None, mounted=True):
        """The script, for chess, on `fakes` (dispatched by address) and a state file holding `state`
        (None: none written; {} by default). Every folder exists and holds something, but
        `missing_dirs` and `empty` (the script's dir_exists, dir_entries)."""
        by_url = {sp.instance_address(f.folder)[0]: f for f in fakes.values()}
        real_call = sp.Arr.call
        def call(self, method, p, params=None, body=None):
            try:
                return by_url[self.url].handle(method, p, params, body)
            except FakeArr.NotFound as e:      # (as the script's Arr says a 404)
                status = {"status": 404} if "status" in sp.AppError.__init__.__code__.co_varnames else {}
                raise sp.AppError(str(e), **status) from None
        sp.Arr.call = call
        if spath is None:
            sdir = os.path.join(base, f"state-{time.time()}")
            os.makedirs(sdir)
            spath = os.path.join(sdir, "state.json")
            with open(spath, "w") as f:
                json.dump({} if state is None else state, f)
        argv = ["chess"] + (["--config", config] if config else ["--volume", "/Volumes/Chess"]) \
            + ["--state", spath] + (["--apply"] if apply else [])
        if sonarr:
            argv += ["--old-sonarr", fakes["old-sonarr"].folder, "--new-sonarr", new_sonarr or fakes["new-sonarr"].folder]
        if radarr:
            argv += ["--old-radarr", fakes["old-radarr"].folder, "--new-radarr", fakes["new-radarr"].folder]
        real = {k: getattr(sp, k, None) for k in ("write_state", "dir_exists", "dir_entries", "is_mount")}
        real_check = sp.Split.files_differ

        def write(p, st):              # (the order of things: a state write among the instances' calls)
            fakes["old-sonarr"].events.append(("state", "write"))
            real["write_state"](p, st)

        def files_differ(self, t, nid):   # (... and the files' comparison)
            fakes["old-sonarr"].events.append(("check", t.get("title")))
            return real_check(self, t, nid)
        sp.write_state, sp.Split.files_differ = write, files_differ
        sp.dir_exists = lambda p: p.rstrip("/") not in {x.rstrip("/") for x in missing_dirs} \
            and (not p.startswith(base) or os.path.isdir(p))
        sp.dir_entries = lambda p: [] if p.rstrip("/") in {x.rstrip("/") for x in empty} else ["something"]
        sp.is_mount = lambda p: mounted
        try:
            with contextlib.redirect_stderr(io.StringIO()) as errs:
                rc, err, out = run_quiet(sp.main, argv + list(extra))
        except SystemExit as e:        # (argparse: an option this version doesn't have)
            rc, err, out = e.code, e, errs.getvalue()
        finally:
            sp.Arr.call, sp.Split.files_differ = real_call, real_check
            for k, v in real.items():
                if v is None:
                    delattr(sp, k)
                else:
                    setattr(sp, k, v)
        after = json.load(open(spath)) if os.path.exists(spath) else None
        return rc, err, out, after, spath

    def changes(f):
        return [c for c in f.calls if c[0] != "GET"]

    def mon(f, sid):
        return sorted((e["seasonNumber"], e["episodeNumber"]) for e in f.eps[sid] if e["monitored"])

    def tid(f, title):
        return next((i for i, x in f.items.items() if x["title"] == title), None)

    def lock_free(spath):
        try:
            with open(spath + ".lock", "a") as lk:
                fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False

    # whose titles, and a dry run: under chess's volume (not chess2's), nothing changed anywhere (no
    # rescan, no tag, no state written), the lock let go
    f = instances()
    rc, err, out, after, spath = run(f, apply=False, state={"deferred": [5]})
    check(ver, "split: a user's titles are those under their volume (a trailing slash: not /Volumes/Chess2)",
          err is None and rc == 0 and "series A" in out and "series D" in out and "series B" not in out
          and "series C" not in out and "movie M" in out, f"rc={rc} {err!r}\n{out}")
    check(ver, "split: a dry run changes nothing anywhere (no rescan, no tag, no state written), and lets go of the lock",
          not any(changes(x) for x in f.values()) and "dry run" in out and after == {"deferred": [5]}
          and not any(e[0] == "state" for e in f["old-sonarr"].events) and lock_free(spath),
          f"{[changes(x) for x in f.values()]} {after}")

    # refusals before anything changes
    def refused(name, want, **kw):
        state = kw.pop("state", {})
        f = instances(**kw)
        rc, err, out, _, _ = run(f, state=state, **({"new_sonarr": dirs["old-sonarr"]} if name == "same" else {}))
        check(ver, f"split: refused, nothing changed: {name}",
              err is None and rc == 2 and want in out and not any(changes(x) for x in f.values()), f"rc={rc}\n{out}")
    refused("a title under no root folder of the new instance", "no root folder that /Volumes/Chess/Series",
            roots=("/Volumes/Chess/Ser",))
    refused("a missing profile name", "no quality profile named HD", profiles=("SD",))
    refused("same", "same instance")
    refused("a state migrated already", "migrated already", state={"users": {"max": {"deferred": [1]}}})
    f = instances()
    rc, err, out, _, _ = run(f, spath=os.path.join(base, "nowhere", "state.json"))
    check(ver, "split: refused, nothing changed: a missing state file",
          err is None and rc == 2 and "no state file" in out and not any(changes(x) for x in f.values()), out)
    sdir = os.path.join(base, "locked")
    os.makedirs(sdir, exist_ok=True)
    with open(os.path.join(sdir, "state.json"), "w") as fh:
        json.dump({}, fh)
    held = open(os.path.join(sdir, "state.json.lock"), "a")
    fcntl.flock(held, fcntl.LOCK_EX)
    try:
        outs = [run(instances(), spath=os.path.join(sdir, "state.json"), apply=a) for a in (True, False)]
    finally:
        held.close()
    check(ver, "split: refused while windarr runs (its lock is taken), a dry run too",
          all(o[1] is None and o[0] == 2 and "windarr is running" in o[2] for o in outs), f"{[o[2] for o in outs]}")

    # a title queued at the start isn't moved (the rest are)
    f = instances(queue=[{"seriesId": 101}])
    rc, err, out, _, _ = run(f)
    check(ver, "split: a title with something in the old queue isn't moved, the rest are (exit 1)",
          err is None and rc == 1 and "queue" in out and 101 in f["old-sonarr"].items
          and tid(f["old-sonarr"], "D") is None and 301 not in f["old-radarr"].items, f"rc={rc} {err!r}\n{out}")

    # the whole move
    f = instances(importlists=[{"name": "Trakt", "enabled": True, "enableAutomaticAdd": True}],
                  profiles=({"name": "HD", "upgradeAllowed": True},))
    old_eps = {(e["seasonNumber"], e["episodeNumber"]): e["id"] for e in f["old-sonarr"].eps[101]}
    for k in ((1, 3),):                 # (windarr held S1E3 back: unmonitored, deferred)
        next(e for e in f["old-sonarr"].eps[101] if (e["seasonNumber"], e["episodeNumber"]) == k)["monitored"] = False
    state = {"deferred": [old_eps[(1, 3)], 999], "paused_upgrades": [old_eps[(1, 1)]],
             "following": {"101": {"user": "chess", "after": 1, "title": "A"}, "103": {"user": "max", "after": 2}},
             "dropped": {"101": {"user": "chess", "title": "A", "ts": 1, "eps": [old_eps[(1, 1)]],
                                 "wanted": [old_eps[(2, 1)]]}}}
    state["following"]["101x"] = {"user": "max"}     # (another user's record: untouched)
    tid_d = tid(f["old-sonarr"], "D")
    rc, err, out, after, spath = run(f, state=state)
    new_id = tid(f["new-sonarr"], "A")
    adds = [c for c in f["new-sonarr"].calls if c[:2] == ("POST", "/series")]
    body = next((c[3] for c in adds if c[3]["title"] == "A"), {})
    body_d = next((c[3] for c in adds if c[3]["title"] == "D"), {})
    new_eps = {(e["seasonNumber"], e["episodeNumber"]): e for e in f["new-sonarr"].eps.get(new_id, [])}
    cmds = [c[3]["name"] for x in f.values() for c in x.calls if c[:2] == ("POST", "/command")]
    deletes = [(c[1], c[2]) for x in f.values() for c in x.calls if c[0] == "DELETE"]
    check(ver, "split: added at the same path under its root folder, unmonitored, no search, profile and tags by name "
               "(no-window made)",
          err is None and rc == 0 and body.get("path") == "/Volumes/Chess/Series/A" and body.get("monitored") is False
          and body.get("qualityProfileId") == 1 and all(not x["monitored"] for x in body.get("seasons", [1]))
          and body.get("addOptions") == {"monitor": "none", "searchForMissingEpisodes": False,
                                         "searchForCutoffUnmetEpisodes": False}
          and body_d.get("rootFolderPath") == "/Volumes/Chess/Series"
          and sorted(f["new-sonarr"].tags[i] for i in body.get("tags", [])) == ["chess", "no-window"]
          and all("Search" not in c for c in cmds), f"rc={rc} {err!r} body={body} cmds={cmds}\n{out}")
    check(ver, "split: monitoring copied by season and episode number (ids differ), the season flags too; episodes "
               "monitored or not by hand against their season's flag (specials too) stay so",
          new_id is not None and mon(f["new-sonarr"], new_id) == [(0, 1), (1, 1), (2, 1)]
          and [x["monitored"] for x in f["new-sonarr"].items[new_id]["seasons"]] == [False, True, False]
          and f["new-sonarr"].items[new_id]["monitored"] is True, f"{f['new-sonarr'].items.get(new_id)}\n{out}")
    users = (after or {}).get("users", {}).get("chess", {})
    check(ver, "split: held-back episodes stay unmonitored in both instances; their ids go to the user's lists under "
               "the new ids, other ids stay",
          not new_eps.get((1, 3), {}).get("monitored", True) and users.get("deferred") == [new_eps[(1, 3)]["id"]]
          and users.get("paused_upgrades") == [new_eps[(1, 1)]["id"]] and after.get("deferred") == [999]
          and after.get("paused_upgrades") == [], f"{after}")
    check(ver, "split: windarr's following and dropped records move to the user, under the new ids; other users' stay",
          users.get("following") == {str(new_id): {"after": 1, "title": "A"}}
          and users.get("dropped") == {str(new_id): {"title": "A", "ts": 1, "eps": [new_eps[(1, 1)]["id"]],
                                                     "wanted": [new_eps[(2, 1)]["id"]]}}
          and after.get("following") == {"103": {"user": "max", "after": 2}, "101x": {"user": "max"}}
          and after.get("dropped") == {}, f"{after}")
    check(ver, "split: verified titles leave the old instance, never with their files",
          sorted(p for p, _ in deletes) == sorted(["/movie/301", "/series/101", f"/series/{tid_d}"])
          and all(q == ({"deleteFiles": "false", "addImportExclusion": "false"} if p.startswith("/movie") else
                        {"deleteFiles": "false", "addImportListExclusion": "false"}) for p, q in deletes)
          and sorted(t["title"] for t in f["old-sonarr"].items.values()) == ["B", "C"], f"{deletes}")
    ev = [e for e in f["old-sonarr"].events if e[0] in ("state", "check") or e[1] in (dirs["old-sonarr"], dirs["new-sonarr"])]
    i_put = max((i for i, e in enumerate(ev) if e[2:4] == ("PUT", f"/series/{new_id}") and (e[4] or {}).get("monitored")),
                default=-1)
    i_write = max((i for i, e in enumerate(ev[:i_put]) if e[0] == "state"), default=-1)
    i_del = next((i for i, e in enumerate(ev) if e[2:4] == ("DELETE", "/series/101")), -1)
    i_check = max((i for i, e in enumerate(ev[:i_write]) if e == ("check", "A")), default=-1)
    check(ver, "split: in order: checked, the state written, the series' own flag set, then removed from the old one",
          -1 < i_check < i_write < i_put < i_del, f"{ev}")
    # a custom format at score 0 on the side that has it is no difference; at another score it is
    got = {}
    for name, side, score in (("old 0", "old-sonarr", 0), ("new 0", "new-sonarr", 0), ("old 10", "old-sonarr", 10),
                              ("new -5", "new-sonarr", -5)):
        f2 = instances()
        hd = next(x for x in f2[side].profiles if x["name"] == "HD")
        hd["formatItems"] = [{"format": 7, "name": "Season Pack", "score": score}]
        _, _, out2, _, _ = run(f2, radarr=False, apply=False)
        got[name] = "the quality profile HD differs" in out2
    check(ver, "split: a custom format only one side has, at score 0, isn't a profile difference; at another score it is",
          got == {"old 0": False, "new 0": False, "old 10": True, "new -5": True}, f"{got}")
    check(ver, "split: warnings in the plan: the old instance's import lists, and a quality profile that differs",
          "warning: the old Sonarr has import lists" in out and "Trakt" in out
          and "warning: the quality profile HD differs" in out, out)

    # another user's follow under the moved series' id (0.6 kept one owner per id) stays where it is
    f = instances()
    rc, err, out, after, _ = run(f, radarr=False, state={"following": {"101": {"user": "max", "after": 3}}})
    check(ver, "split: another user's record under a moved series' id isn't touched",
          err is None and rc == 0 and after.get("following") == {"101": {"user": "max", "after": 3}}
          and "following" not in after.get("users", {}).get("chess", {}), f"{after}")

    # verification: a file the new scan doesn't find, or takes for another episode (the same count),
    # fails; the copy stays unmonitored at series (or movie) level, the title in the old instance
    f = instances(missing=("/Volumes/Chess/Series/A", "/Volumes/Chess/Movies/M"))
    rc, err, out, _, _ = run(f)
    na, nm = tid(f["new-sonarr"], "A"), tid(f["new-radarr"], "M")
    check(ver, "split: a title that doesn't verify stays in the old instance, its copy unmonitored (a movie's too); exit 1",
          err is None and rc == 1 and 101 in f["old-sonarr"].items and 301 in f["old-radarr"].items
          and "step 3" in out and "Refresh & Scan it in the old Sonarr and in the new one" in out and "Manual Import" not in out and na and f["new-sonarr"].items[na]["monitored"] is False
          and nm and f["new-radarr"].items[nm]["monitored"] is False, f"rc={rc}\n{out}")
    f = instances()
    f["new-sonarr"].remap["/Volumes/Chess/Series/A"] = {(1, 2): (1, 3)}   # ("A - 103.mkv": taken for S01E03)
    rc, err, out, _, _ = run(f, radarr=False)
    check(ver, "split: a file the new instance takes for another episode fails verification (the same count)",
          err is None and rc == 1 and 101 in f["old-sonarr"].items and "S01E02" in out and "S01E03" in out, out)
    f = instances()
    f["new-sonarr"].ignore_monitor = {(1, 2)}                        # (its monitoring doesn't take)
    rc, err, out, _, _ = run(f, radarr=False)
    check(ver, "split: monitoring that differs after the copy fails verification",
          err is None and rc == 1 and 101 in f["old-sonarr"].items and "step 4" in out, out)

    # the old instance rescans first: a file deleted since its last scan doesn't fail verification
    f = instances()
    f["old-sonarr"].disk["/Volumes/Chess/Series/A"] = {(1, 1)}        # (S1E2 deleted by a cleaner meanwhile)
    rc, err, out, _, _ = run(f, radarr=False)
    check(ver, "split: the old instance rescans the title first (what it knows matches the disk)",
          err is None and rc == 0 and 101 not in f["old-sonarr"].items, out)

    # a copy already in the new instance at another path: refused, it stays in the old one
    disk = {"/Volumes/Chess/Series/A": {(1, 1), (1, 2)}, "/Volumes/Chess/TV/A": {(1, 1)},
            "/Volumes/Chess/Series/sub/D": {(1, 1)}, "/Volumes/Chess/Movies/M": True}
    f = instances(disk=disk, new_titles=[{"title": "A", "tvdbId": 500, "path": "/Volumes/Chess/TV/A", "tags": [],
                                          "qualityProfileId": 1, "monitored": True, "seasons": [], "_mon": set()}])
    rc, err, out, _, _ = run(f, radarr=False)
    check(ver, "split: a copy in the new instance at another path: refused for that title, it stays in the old one",
          err is None and rc == 1 and 101 in f["old-sonarr"].items and "/Volumes/Chess/TV/A" in out
          and tid(f["old-sonarr"], "D") is None, out)

    # something queued for it while it's being moved: stopped before the removal (records written)
    f = instances()
    orig = f["new-sonarr"].handle

    def grab(method, p, params, body):
        if (method, p) == ("PUT", "/episode/monitor"):
            f["old-sonarr"].queue[:] = [{"seriesId": 101}]
        return orig(method, p, params, body)
    f["new-sonarr"].handle = grab
    rc, err, out, after, _ = run(f, radarr=False, state={"following": {"101": {"user": "chess", "after": 1}}})
    na = tid(f["new-sonarr"], "A")
    check(ver, "split: something queued for a title meanwhile stops it before the removal (copy unmonitored, records kept)",
          err is None and rc == 1 and 101 in f["old-sonarr"].items and "step 6" in out
          and f["new-sonarr"].items[na]["monitored"] is False
          and list(after["users"]["chess"]["following"]) == [str(na)], out)

    # what only the new instance knows: an episode keeps what its season's flag gives it; a season is
    # monitored when the series monitors new seasons
    new_cat = {**catalog, 500: catalog[500] + [(1, 4), (3, 1)]}
    for items, want in (("all", True), ("none", False)):
        f = instances(new_catalog=new_cat, new_items=items)
        rc, err, out, _, _ = run(f, radarr=False)
        na = tid(f["new-sonarr"], "A")
        e = {(x["seasonNumber"], x["episodeNumber"]): x["monitored"] for x in f["new-sonarr"].eps.get(na, [])}
        check(ver, f"split: an episode only the new instance knows keeps its season's flag; a new season follows "
                   f"monitorNewItems ({items})",
              err is None and rc == 0 and e.get((1, 4)) is True and e.get((3, 1)) is want and "only the new" in out,
              f"rc={rc} {e}\n{out}")

    # anything stopping it: the moved titles' records are in the state file (written per title)
    f = instances()
    f["new-radarr"].fail[("POST", "/movie")] = KeyboardInterrupt()
    sdir = os.path.join(base, f"kb-{time.time()}")
    os.makedirs(sdir)
    spath = os.path.join(sdir, "state.json")
    with open(spath, "w") as fh:
        json.dump({"following": {"101": {"user": "chess", "after": 1, "title": "A"}}}, fh)
    try:
        run(f, spath=spath)
    except KeyboardInterrupt:
        pass
    after = json.load(open(spath))
    check(ver, "split: stopped midway (Ctrl-C), the moved series' records are in the state file, the lock let go",
          101 not in f["old-sonarr"].items and lock_free(spath)
          and list(after.get("users", {}).get("chess", {}).get("following", {})) == [str(tid(f["new-sonarr"], "A"))],
          f"{after}")
    # SIGTERM (or SIGHUP) is a clean stop too: exit 1, the moved series' records written
    f = instances()
    orig_movie = f["new-radarr"].handle
    f["new-radarr"].handle = lambda m, p, params, b: (os.kill(os.getpid(), signal.SIGTERM), orig_movie(m, p, params, b))[1] \
        if (m, p) == ("POST", "/movie") else orig_movie(m, p, params, b)
    rc, err, out, after, spath = run(f, state={"following": {"101": {"user": "chess", "after": 1, "title": "A"}}})
    check(ver, "split: SIGTERM stops it cleanly: what was moved is recorded, the lock let go, exit 1",
          err is None and rc == 1 and "SIGTERM" in out and 301 in f["old-radarr"].items and lock_free(spath)
          and list(after.get("users", {}).get("chess", {}).get("following", {})) == [str(tid(f["new-sonarr"], "A"))],
          f"rc={rc} {err!r} {after}\n{out}")
    # ... and a process killed outright (kill -9, a power cut) after the series were removed keeps them too
    sdir = os.path.join(base, f"kill-{time.time()}")
    os.makedirs(sdir)
    spath = os.path.join(sdir, "state.json")
    with open(spath, "w") as fh:
        json.dump({"following": {"101": {"user": "chess", "after": 1, "title": "A"}}}, fh)
    pid = os.fork()
    if pid == 0:                        # (the child: killed while the movie is being added)
        try:
            f = instances()
            orig = f["new-radarr"].handle
            f["new-radarr"].handle = lambda m, p, params, b: os._exit(137) if (m, p) == ("POST", "/movie") \
                else orig(m, p, params, b)
            with contextlib.redirect_stdout(io.StringIO()):
                run(f, spath=spath)
        finally:
            os._exit(1)
    _, status = os.waitpid(pid, 0)
    after = json.load(open(spath))
    check(ver, "split: killed outright after the series were removed, their records are in the state file already",
          os.waitstatus_to_exitcode(status) == 137 and "101" not in after.get("following", {})
          and len(after.get("users", {}).get("chess", {}).get("following", {})) == 1, f"{after}")

    # an instance that stops answering stops it; what was done is kept
    f = instances()
    f["new-radarr"].fail[("POST", "/movie")] = sp.Unreachable("new Radarr doesn't answer")
    rc, err, out, after, _ = run(f, state={"following": {"101": {"user": "chess", "after": 1, "title": "A"}}})
    check(ver, "split: an instance that stops answering stops it, keeping what was done; it says not to migrate yet",
          err is None and rc == 1 and "stopped" in out and 101 not in f["old-sonarr"].items
          and 301 in f["old-radarr"].items and "Do NOT run windarr --migrate-state" in out
          and list(after.get("users", {}).get("chess", {}).get("following", {})) == [str(tid(f["new-sonarr"], "A"))],
          f"rc={rc} {after}\n{out}")

    # twice: the removal fails (an error answer); the next run uses the copy, repairs it, removes the title
    f = instances()
    f["old-sonarr"].fail[("DELETE", "/series/101")] = sp.AppError("old Sonarr DELETE /series/101: HTTP 500")
    rc1, e1, o1, after1, spath = run(f, radarr=False, state={"following": {"101": {"user": "chess", "after": 1}}})
    del f["old-sonarr"].fail[("DELETE", "/series/101")]
    na = tid(f["new-sonarr"], "A")
    for e in f["new-sonarr"].eps[na]:       # (and its monitoring wrong meanwhile)
        e["monitored"] = e["seasonNumber"] == 1
    for x in f["new-sonarr"].items[na]["seasons"]:
        x["monitored"] = False
    for x in f.values():
        x.calls.clear()
    rc2, e2, o2, after2, _ = run(f, radarr=False, spath=spath)
    adds2 = [c for c in f["new-sonarr"].calls if c[:2] == ("POST", "/series")]
    check(ver, "split: running twice picks up where it stopped (the copy used, its monitoring repaired, then removed "
               "from the old one; the records once, under the new id)",
          e1 is None and rc1 == 1 and "Do NOT run windarr --migrate-state" in o1 and e2 is None and rc2 == 0
          and not adds2 and 101 not in f["old-sonarr"].items and mon(f["new-sonarr"], na) == [(0, 1), (1, 1), (2, 1)]
          and list(after2["users"]["chess"]["following"]) == [str(na)] and "nothing left" in o2,
          f"rc={rc1},{rc2}\n{o1}\n{o2}")

    # the movie: added unmonitored at the same path; its own flag set once it's checked
    f = instances(collections=[{"title": "Saga", "monitored": True, "movies": [{"tmdbId": 77}]}])
    rc, err, out, _, _ = run(f, sonarr=False)
    radd = [c[3] for c in f["new-radarr"].calls if c[:2] == ("POST", "/movie")]
    nm = tid(f["new-radarr"], "M")
    check(ver, "split: a movie is added unmonitored at the same path without a search, its flag set once it's checked",
          err is None and rc == 0 and len(radd) == 1 and radd[0]["path"] == "/Volumes/Chess/Movies/M"
          and radd[0]["monitored"] is False and radd[0]["addOptions"]["searchForMovie"] is False
          and f["new-radarr"].items[nm]["monitored"] is True and not f["old-radarr"].items
          and "warning: the old Radarr has monitored collections (Saga)" in out, f"{radd}\n{out}")


    # a movie's move never takes a series' records (Sonarr and Radarr ids both start at 1): movie M
    # has the id of series A, which is queued (not moved this run)
    f = instances(r_first=100, queue=[{"seriesId": 101}])
    state = {"following": {"101": {"user": "chess", "after": 1, "title": "A"}},
             "dropped": {"101": {"user": "chess", "title": "A", "ts": 1, "eps": [104]}}}
    rc, err, out, after, _ = run(f, state=state)
    check(ver, "split: a movie with a series' id doesn't take that series' records",
          err is None and 101 not in f["old-radarr"].items and after.get("following") == state["following"]
          and after.get("dropped") == state["dropped"] and "following" not in after.get("users", {}).get("chess", {}),
          f"{after}\n{out}")

    # the copy's own flag as the old one has it after its rescan: a movie whose file was deleted since
    # Radarr's last scan is unmonitored by that rescan (Unmonitor Deleted Movies), and so is its copy
    f = instances()
    del f["old-radarr"].disk["/Volumes/Chess/Movies/M"]
    rc, err, out, _, _ = run(f, sonarr=False)
    nm = tid(f["new-radarr"], "M")
    check(ver, "split: the copy gets the flag the old title has after its rescan (a deleted movie stays unmonitored)",
          err is None and rc == 0 and nm and f["new-radarr"].items[nm]["monitored"] is False, f"rc={rc}\n{out}")

    # the removal fails after the copy got its flag: the flag goes back (not both monitored), and the
    # message says so; next run, an existing series copy is unmonitored before its checks
    f = instances()
    f["old-sonarr"].fail[("DELETE", "/series/101")] = sp.AppError("old Sonarr DELETE /series/101: HTTP 500")
    rc1, e1, o1, _, spath = run(f, radarr=False)
    na = tid(f["new-sonarr"], "A")
    flag1 = f["new-sonarr"].items[na]["monitored"]
    del f["old-sonarr"].fail[("DELETE", "/series/101")]
    f["new-sonarr"].items[na]["monitored"] = True          # (as an older run of this left it)
    f["new-sonarr"].files_missing.add("/Volumes/Chess/Series/A")
    rc2, e2, o2, _, _ = run(f, radarr=False, spath=spath)
    check(ver, "split: a removal that fails puts the copy's flag back; an existing copy is unmonitored before its checks",
          e1 is None and rc1 == 1 and flag1 is False and "unmonitored again" in o1 and e2 is None and rc2 == 1
          and "step 3" in o2 and f["new-sonarr"].items[na]["monitored"] is False and 101 in f["old-sonarr"].items,
          f"flag1={flag1}\n{o1}\n{o2}")

    # Ctrl-C inside the re-keying: the state file isn't left half done (nothing written), and the next
    # run finishes it
    f = instances()
    old_eps = {(e["seasonNumber"], e["episodeNumber"]): e["id"] for e in f["old-sonarr"].eps[101]}
    state = {"following": {"101": {"user": "chess", "after": 1, "title": "A"}},
             "dropped": {"101": {"user": "chess", "title": "A", "ts": 1, "eps": [old_eps[(1, 1)]]}}}
    real_sorted, fired = sorted, []

    def sorted_(it, *a, **k):
        import inspect
        if not fired and inspect.stack()[1].function == "rekey_title":
            fired.append(1)
            raise KeyboardInterrupt
        return real_sorted(it, *a, **k)
    sp.sorted = sorted_
    try:
        run(f, radarr=False, state=state)
    except KeyboardInterrupt:
        pass
    finally:
        del sp.sorted
    spath = sorted(glob.glob(os.path.join(base, "state-*", "state.json")))[-1]
    on_disk = json.load(open(spath))
    rc, err, out, after, _ = run(f, radarr=False, spath=spath)
    na = tid(f["new-sonarr"], "A")
    check(ver, "split: a stop in the middle of the re-keying writes nothing half done; the next run finishes it",
          fired and on_disk == state and err is None and rc == 0
          and after["users"]["chess"]["dropped"] == {str(na): {"title": "A", "ts": 1,
                                                                "eps": [f["new-sonarr"].eps[na][1]["id"]]}},
          f"disk={on_disk} after={after}\n{out}")

    # a refresh in the new instance that made nothing: the copy lacks episodes that matter (held back,
    # monitored): refused, it stays in the old instance
    disk = {"/Volumes/Chess/Series/A": set(), "/Volumes/Chess/Series/sub/D": {(1, 1)},   # (nothing of A yet)
            "/Volumes/Chess/Movies/M": True}
    f = instances(disk=disk)
    f["new-sonarr"].no_refresh = True
    old_eps = {(e["seasonNumber"], e["episodeNumber"]): e["id"] for e in f["old-sonarr"].eps[101]}
    state = {"deferred": [old_eps[(1, 3)]]}
    rc, err, out, after, _ = run(f, radarr=False, state=state)
    check(ver, "split: a copy missing episodes that matter (its refresh made nothing) is refused, the title kept",
          err is None and rc == 1 and 101 in f["old-sonarr"].items and "doesn't know" in out and "Refresh & Scan it in the old Sonarr and in the new one" in out
          and after.get("deferred") == [old_eps[(1, 3)]], f"rc={rc}\n{out}")
    # ... and an existing copy with no episodes is refreshed first
    f = instances(new_titles=[{"title": "A", "tvdbId": 500, "path": "/Volumes/Chess/Series/A", "tags": [],
                               "qualityProfileId": 1, "monitored": False, "seasons": [], "_mon": set()}])
    na = tid(f["new-sonarr"], "A")
    f["new-sonarr"].eps[na] = []
    rc, err, out, _, _ = run(f, radarr=False)
    refreshes = [c for c in f["new-sonarr"].calls if c[:2] == ("POST", "/command") and c[3]["name"] == "RefreshSeries"]
    check(ver, "split: an existing copy with no episodes is refreshed before it's checked",
          err is None and rc == 0 and refreshes and 101 not in f["old-sonarr"].items, f"rc={rc}\n{out}")
    # ... a monitored one is unmonitored before that refresh (an unmonitored series isn't searched),
    # and the refresh is waited for (it's still running when first polled)
    f = instances(new_titles=[{"title": "A", "tvdbId": 500, "path": "/Volumes/Chess/Series/A", "tags": [],
                               "qualityProfileId": 1, "monitored": True, "seasons": [], "_mon": set()}])
    na = tid(f["new-sonarr"], "A")
    f["new-sonarr"].eps[na] = []
    rc, err, out, _, _ = run(f, radarr=False)
    new_ev = [e for e in f["new-sonarr"].events if e[1] == f["new-sonarr"].folder]
    unmon = next((n for n, e in enumerate(new_ev) if e[2:4] == ("PUT", f"/series/{na}") and e[4]["monitored"] is False),
                 None)
    refresh = next((n for n, e in enumerate(new_ev) if e[2:4] == ("POST", "/command")
                    and e[4]["name"] == "RefreshSeries"), None)
    check(ver, "split: an existing monitored copy with no episodes is unmonitored before it's refreshed",
          err is None and unmon is not None and refresh is not None and unmon < refresh, f"{unmon} {refresh}\n{out}")
    check(ver, "split: a refresh still running when first polled is waited for (the copy then verifies)",
          err is None and rc == 0 and 101 not in f["old-sonarr"].items, f"rc={rc}\n{out}")
    # a command that ends failed says why (its message, its exception); step 1 is named for what it is
    f = instances()
    f["old-sonarr"].fail_commands["RescanSeries"] = {"message": "Scan failed", "exception": "IOException: disk gone"}
    rc, err, out, _, _ = run(f, radarr=False)
    check(ver, "split: a command that ends failed says its message and exception; step 1 is the old rescan",
          err is None and rc == 1 and "step 1 (rescan in the old instance)" in out
          and "RescanSeries ended failed: Scan failed; IOException: disk gone" in out, out)
    # ... and an existing monitored movie copy is unmonitored before its checks
    f = instances()
    f["new-radarr"].add({"title": "M", "tmdbId": 77, "path": "/Volumes/Chess/Movies/M", "qualityProfileId": 1,
                         "tags": [], "monitored": True})
    f["new-radarr"].files_missing.add("/Volumes/Chess/Movies/M")
    rc, err, out, _, _ = run(f, sonarr=False)
    nm = tid(f["new-radarr"], "M")
    check(ver, "split: an existing monitored movie copy is unmonitored before its checks",
          err is None and rc == 1 and f["new-radarr"].items[nm]["monitored"] is False and 301 in f["old-radarr"].items,
          f"rc={rc}\n{out}")

    # a title queued at the start gets nothing in the new instance
    f = instances(queue=[{"seriesId": 101}])
    run(f, radarr=False)
    check(ver, "split: nothing of a queued title reaches the new instance",
          not any(c[:2] == ("POST", "/series") and c[3].get("title") == "A" for c in f["new-sonarr"].calls), "")

    # season flags that don't take fail the monitoring check (they decide future episodes)
    f = instances()
    f["new-sonarr"].ignore_season_flags = True
    rc, err, out, _, _ = run(f, radarr=False)
    check(ver, "split: season flags that differ fail the monitoring check", err is None and rc == 1
          and "season flags differ" in out and 101 in f["old-sonarr"].items, out)

    # the space must be there: missing or empty refuses everything; a title whose folder is gone while
    # the old instance has files of it is refused (its rescan would clear them)
    for name, kw in (("missing", {"missing_dirs": ("/Volumes/Chess",)}), ("empty", {"empty": ("/Volumes/Chess",)})):
        f = instances()
        rc, err, out, _, _ = run(f, **kw)
        check(ver, f"split: the user's space {name}: refused, nothing changed",
              err is None and rc == 2 and "is missing or empty" in out and not any(changes(x) for x in f.values()), out)
    f = instances()
    rc, err, out, _, _ = run(f, radarr=False, missing_dirs=("/Volumes/Chess/Series/A",))
    check(ver, "split: a title whose folder is missing while it has files is refused, the rest go on",
          err is None and rc == 1 and 101 in f["old-sonarr"].items and "folder /Volumes/Chess/Series/A is missing" in out
          and tid(f["old-sonarr"], "D") is None
          and not any(c[:2] == ("POST", "/command") and (c[3] or {}).get("seriesId") == 101
                      for c in f["old-sonarr"].calls), out)

    # an error answer while planning (a quality profile read for the warnings): refused, no traceback
    f = instances()
    orig_new = f["new-sonarr"].handle
    seen_profiles = []

    def second_read_fails(method, p, params, body):   # (the checks read the profiles; the warnings again)
        if (method, p) == ("GET", "/qualityprofile"):
            seen_profiles.append(1)
            if len(seen_profiles) > 1:
                raise sp.AppError("new Sonarr GET /qualityprofile: HTTP 500")
        return orig_new(method, p, params, body)
    f["new-sonarr"].handle = second_read_fails
    rc, err, out, _, _ = run(f)
    check(ver, "split: an error answer while planning is a refusal before anything changes, not a traceback",
          err is None and rc == 2 and "refused, nothing changed" in out and not any(changes(x) for x in f.values()), out)

    # a migrated state with no unmigrated copy next to it: the refusal says so, and what's left to do
    f = instances()
    rc, err, out, _, _ = run(f, state={"users": {"max": {"deferred": [1]}}})
    check(ver, "split: a migrated state with no unmigrated copy: the README's step 2 backup, every user again",
          err is None and rc == 2 and "is unmigrated" in out and "README's step 2" in out
          and "for every user, from the start" in out, out)
    # the state as it was before a run's first write: state.json.before-split (a number added when taken)
    f = instances()
    rc, err, out, after, spath = run(f, radarr=False, state={"following": {"101": {"user": "chess", "after": 1}}})
    first = json.load(open(spath + ".before-split")) if os.path.exists(spath + ".before-split") else None
    f2 = instances()
    with open(spath, "w") as fh:
        json.dump({"following": {"101": {"user": "chess", "after": 2}}}, fh)
    run(f2, radarr=False, spath=spath)
    check(ver, "split: a copy of the state before the run's first write, state.json.before-split (numbered after)",
          err is None and first == {"following": {"101": {"user": "chess", "after": 1}}}
          and os.path.exists(spath + ".before-split.1") and ".before-split" in out, f"{first}\n{out}")

    # the script never refreshes a title in the old instance (a refresh that adds a monitored episode
    # makes it search: a grab could land after step 6's look)
    f = instances()
    rc, err, out, _, _ = run(f)
    olds = {f["old-sonarr"].folder, f["old-radarr"].folder}
    sent = [e for e in f["old-sonarr"].events if e[1] in olds and e[2:4] == ("POST", "/command")
            and e[4]["name"].startswith("Refresh")]
    check(ver, "split: no refresh is ever sent to the old instance (series and movie)",
          err is None and rc == 0 and not sent and not f["old-sonarr"].items.get(101) and not f["old-radarr"].items,
          f"{sent}\n{out}")
    # an old instance whose episode list is out of date (the metadata lost an episode it still has
    # monitored): refused, saying what helps; once it's refreshed there by hand, the next run moves it
    f = instances()
    new_cat = {**catalog, 503: [(1, 1)]}               # (S01E02 of D gone from the metadata)
    f["old-sonarr"].catalog = f["new-sonarr"].catalog = new_cat
    D = tid(f["old-sonarr"], "D")
    rc, err, out, _, spath = run(f, radarr=False)
    stale = (err is None and rc == 1 and D in f["old-sonarr"].items and "doesn't know 1 episode" in out
             and "Refresh & Scan it in the old Sonarr and in the new one, then run this again (if the old Sonarr then "
                 "fetches a new episode, wait for that download first)" in out and "Manual Import" not in out)
    if D in f["old-sonarr"].items:
        f["old-sonarr"].refresh(D)                     # (as the user does, in the old Sonarr)
    rc2, err2, out2, _, _ = run(f, radarr=False, spath=spath)
    check(ver, "split: an old episode list out of date is refused with what helps; refreshed by hand, it moves",
          stale and err2 is None and rc2 == 0 and D not in f["old-sonarr"].items, f"rc={rc}\n{out}\nrc2={rc2}\n{out2}")

    # the removal answers an error but did take effect: moved (the copy keeps its flag), not undone
    f = instances()
    orig_old = f["old-sonarr"].handle

    def delete_then_error(m, p, params, b):
        r = orig_old(m, p, params, b)
        if (m, p) == ("DELETE", "/series/101"):
            raise sp.AppError("old Sonarr DELETE /series/101: HTTP 500")
        return r
    f["old-sonarr"].handle = delete_then_error
    rc, err, out, _, _ = run(f, radarr=False)
    na = tid(f["new-sonarr"], "A")
    check(ver, "split: a removal that answers an error but took effect counts as moved (the copy keeps its flag)",
          err is None and rc == 0 and 101 not in f["old-sonarr"].items and f["new-sonarr"].items[na]["monitored"] is True
          and "it's gone: moved" in out, f"rc={rc}\n{out}")
    # ... and when reading it back can't tell (another error each time, or no answer): the copy is left
    # as it is (MONITORED), the title not done, saying what to look at; a read that answers on a later
    # try decides it (404: moved; there: the flag goes back)
    for effect in (True, False):
        for answer in ("500", "unreachable", "500 then 404", "500 then there"):
            f = instances()
            orig_old = f["old-sonarr"].handle
            seen = {"deleted": False, "reads": 0}

            def delete_unsure(m, p, params, b, orig=orig_old, effect=effect, answer=answer, seen=seen):
                if (m, p) == ("DELETE", "/series/101"):
                    if effect:
                        orig(m, p, params, b)
                    seen["deleted"] = True
                    raise sp.AppError("old Sonarr DELETE /series/101: HTTP 500", status=500)
                if (m, p) == ("GET", "/series/101") and seen["deleted"]:
                    seen["reads"] += 1
                    if seen["reads"] == 1 or " then " not in answer:
                        if answer == "unreachable":
                            raise sp.Unreachable("old Sonarr doesn't answer: timed out")
                        raise sp.AppError("old Sonarr GET /series/101: HTTP 500 database is locked", status=500)
                    if answer == "500 then 404" and effect is False:
                        f["old-sonarr"].items.pop(101)      # (it went in the meantime)
                return orig(m, p, params, b)
            f["old-sonarr"].handle = delete_unsure
            rc, err, out, _, _ = run(f)
            na = tid(f["new-sonarr"], "A")
            mon = f["new-sonarr"].items[na]["monitored"]
            if answer in ("500", "unreachable"):
                ok = (rc == 1 and mon is True and "can't be told" in out and "Its copy in the new one is MONITORED" in out
                      and "if it's gone, nothing more is needed" in out and not f["old-radarr"].items)
            elif answer == "500 then 404":
                ok = rc == 0 and mon is True and "it's gone: moved" in out
            else:
                ok = rc == 1 and mon is False and "unmonitored again" in out and 101 in f["old-sonarr"].items \
                    if not effect else rc == 0 and mon is True
            check(ver, f"split: a removal that answers an error, read back: {answer} (it took effect: {effect})",
                  err is None and ok, f"rc={rc} copy monitored {mon} reads {seen['reads']}\n{out}")
    # ... and a failed put of the copy's flag says what the flag is
    f = instances()
    orig_new = f["new-sonarr"].handle
    f["new-sonarr"].handle = lambda m, p, params, b: (_ for _ in ()).throw(sp.AppError("new Sonarr PUT: HTTP 500")) \
        if m == "PUT" and p.startswith("/series/") and (b or {}).get("monitored") else orig_new(m, p, params, b)
    rc, err, out, _, _ = run(f, radarr=False)
    check(ver, "split: a failed put of the copy's own flag says what the flag is (unmonitored here)",
          err is None and rc == 1 and "step 7" in out and "its copy in the new one is unmonitored" in out
          and 101 in f["old-sonarr"].items, out)

    # a put of the copy's own flag that answers an error but took effect: put back to unmonitored
    f = instances()
    orig_new = f["new-sonarr"].handle
    once = []

    def put_then_error(m, p, params, b):
        if m == "PUT" and p.startswith("/series/") and (b or {}).get("monitored") and not once:
            once.append(1)
            orig_new(m, p, params, b)
            raise sp.AppError(f"new Sonarr PUT {p}: HTTP 500", status=500)
        return orig_new(m, p, params, b)
    f["new-sonarr"].handle = put_then_error
    rc, err, out, _, _ = run(f, radarr=False)
    na = tid(f["new-sonarr"], "A")
    check(ver, "split: a put of the copy's flag that answers an error but took effect is put back (and said)",
          err is None and rc == 1 and "step 7" in out and "its copy in the new one is unmonitored again" in out
          and f["new-sonarr"].items[na]["monitored"] is False and 101 in f["old-sonarr"].items, f"rc={rc}\n{out}")

    # ... also when reading the flag back answers an error (it's put back all the same)
    f = instances()
    orig_new = f["new-sonarr"].handle
    put_done = []

    def put_then_error_read_fails(m, p, params, b):
        if m == "PUT" and p.startswith("/series/") and (b or {}).get("monitored") and not put_done:
            put_done.append(1)
            orig_new(m, p, params, b)
            raise sp.AppError(f"new Sonarr PUT {p}: HTTP 500", status=500)
        if m == "GET" and p.startswith("/series/") and len(put_done) == 1:
            put_done.append(2)
            raise sp.AppError(f"new Sonarr GET {p}: HTTP 500", status=500)
        return orig_new(m, p, params, b)
    f["new-sonarr"].handle = put_then_error_read_fails
    rc, err, out, _, _ = run(f, radarr=False)
    na = tid(f["new-sonarr"], "A")
    check(ver, "split: a copy's flag whose read-back fails is put back to unmonitored all the same",
          err is None and rc == 1 and "unmonitored again" in out and f["new-sonarr"].items[na]["monitored"] is False,
          f"rc={rc}\n{out}")

    # the state in memory takes a title's re-key only once it's written (a failed write leaves it as
    # it was)
    f = instances()
    held = []
    real_init = sp.Split.__init__

    def keep(self, *a, **k):
        real_init(self, *a, **k)
        held.append(self)
    sp.Split.__init__ = keep
    real_ws = sp.write_state
    sp.write_state = lambda p, st: (_ for _ in ()).throw(OSError(28, "No space left on device"))
    try:
        rc, err, out, _, _ = run(f, radarr=False, state={"following": {"101": {"user": "chess", "after": 1}}})
    finally:
        sp.write_state, sp.Split.__init__ = real_ws, real_init
    check(ver, "split: a failed state write leaves the state in memory without that title's re-key",
          err is None and rc == 1 and held and "101" in (held[0].state["st"].get("following") or {})
          and not held[0].state["st"].get("users"), f"{held and held[0].state}\n{out}")

    # the wrong old instance: the pair swapped (the "old" one is the new, empty one) is refused, dry
    # run or not; an old instance with no titles at all is refused
    rec2 = {"following": {"101": {"user": "chess", "title": "A"}}}
    for apply in (False, True):
        f = instances()
        sw = {"old-sonarr": f["new-sonarr"], "new-sonarr": f["old-sonarr"], "old-radarr": f["new-radarr"],
              "new-radarr": f["old-radarr"]}
        rc, err, out, after, _ = run(sw, state=rec2, apply=apply)
        check(ver, f"split: the old and new pair swapped is refused ({'--apply' if apply else 'dry run'})",
              err is None and rc == 2 and "the old Sonarr has no series: is --old-sonarr the shared one?" in out
              and after == rec2 and not any(changes(x) for x in f.values()), f"rc={rc}\n{out}")
    f = instances()
    f["old-radarr"].items.clear()
    rc, err, out, _, _ = run(f)
    check(ver, "split: an old instance with no titles at all is refused (a Radarr too)",
          err is None and rc == 2 and "the old Radarr has no movies: is --old-radarr the shared one?" in out
          and not any(changes(x) for x in f.values()), f"rc={rc}\n{out}")
    # none of the user's series found in the old Sonarr, and a record of theirs for a series it doesn't
    # have: not done, both readings said; with --leave-records, a note
    gone_rec = {"following": {"4242": {"user": "chess", "after": 2, "title": "Gone Show"}}}
    for leave in (False, True):
        f = instances()
        rc, err, out, after, _ = run(f, "--volume", "/Volumes/Other", *(["--leave-records"] if leave else []),
                                     state=gone_rec)
        ok = (rc == 1 and "the old Sonarr has none of chess's series" in out and "Gone Show" in out
              and "isn't the shared Sonarr" in out and "run again with --leave-records" in out
              and "\ndone:" not in out) if not leave else \
            (rc == 0 and "Gone Show is for a series the old Sonarr doesn't have" in out and "\ndone:" in out)
        check(ver, f"split: no series of the user's found, and a record of a gone series: "
                   f"{'a note with --leave-records' if leave else 'not done'}", err is None and ok, f"rc={rc}\n{out}")

    # the space spelled with other letter case than the instance's paths: refused, naming its spelling
    f = instances()
    rc, err, out, _, _ = run(f, "--volume", "/Volumes/chess")
    check(ver, "split: --volume differing from the instance's paths only in letter case is refused",
          err is None and rc == 2 and "/Volumes/Chess/Series/A" in out and "give --volume as Sonarr has it" in out
          and not any(changes(x) for x in f.values()), f"rc={rc}\n{out}")

    # ... but with titles under the exact spelling too, the other-case one is another user's volume (a
    # case-sensitive disk): not refused, only this user's titles planned
    f = instances()
    f["old-sonarr"].add({"title": "E", "tvdbId": 502, "path": "/Volumes/chess/Series/E", "qualityProfileId": 2,
                         "tags": [], "monitored": True, "seasons": [{"seasonNumber": 1, "monitored": True}],
                         "_mon": set()}, scanned=True)
    f["new-sonarr"].roots.append("/Volumes/chess/Series")
    rc, err, out, _, _ = run(f, "--volume", "/Volumes/chess", radarr=False, apply=False)
    check(ver, "split: volumes differing only in letter case, both with titles: only the exact spelling's are planned",
          err is None and rc == 0 and "series E (/Volumes/chess/Series/E)" in out and "series A" not in out
          and "series D" not in out and "refused" not in out and not any(changes(x) for x in f.values()),
          f"rc={rc}\n{out}")

    # a stop right after step 7's put names the title, and says its copy may be MONITORED
    f = instances()
    orig_new = f["new-sonarr"].handle

    def stop_after_put(m, p, params, b):
        r = orig_new(m, p, params, b)
        if m == "PUT" and p.startswith("/series/") and (b or {}).get("monitored"):
            raise sp.Stopped("SIGTERM")
        return r
    f["new-sonarr"].handle = stop_after_put
    rc, err, out, _, spath = run(f, radarr=False, state={})
    f["new-sonarr"].handle = orig_new
    check(ver, "split: a stop right after step 7's put names the title and says its copy may be MONITORED",
          err is None and rc == 1 and "series A was being moved" in out and "MONITORED" in out
          and "run this again now" in out, f"rc={rc}\n{out}")
    # ... rerun with something of it in the old queue now: refused, its copy put back to unmonitored
    f["old-sonarr"].queue.append({"seriesId": 101, "title": "A.S02E01"})
    na = tid(f["new-sonarr"], "A")
    before = len(changes(f["new-sonarr"]))
    rc, err, out, _, _ = run(f, radarr=False, spath=spath, apply=False)
    check(ver, "split: a dry run doesn't touch the copy of a title refused for the old queue",
          err is None and f["new-sonarr"].items[na]["monitored"] is True
          and len(changes(f["new-sonarr"])) == before, out)
    rc, err, out, _, _ = run(f, radarr=False, spath=spath)
    check(ver, "split: a title refused for the old queue gets its copy's flag put back to unmonitored, and says so",
          err is None and rc == 1 and f["new-sonarr"].items[na]["monitored"] is False
          and "its copy in the new Sonarr is unmonitored again" in out, f"rc={rc}\n{out}")
    # an instance that stops answering at step 7 after the put took effect: the flag is put back when
    # the new instance still answers, and the stop says so
    f = instances()
    orig_new = f["new-sonarr"].handle
    lost = []

    def lost_answer(m, p, params, b):
        r = orig_new(m, p, params, b)
        if m == "PUT" and p.startswith("/series/") and (b or {}).get("monitored") and not lost:
            lost.append(1)
            raise sp.Unreachable("new Sonarr doesn't answer: timed out")
        return r
    f["new-sonarr"].handle = lost_answer
    rc, err, out, _, _ = run(f, radarr=False, state={})
    na = tid(f["new-sonarr"], "A")
    check(ver, "split: no answer to step 7's put that took effect: the copy's flag is put back, and the stop says so",
          err is None and rc == 1 and f["new-sonarr"].items[na]["monitored"] is False
          and "series A was being moved: its copy in the new one is unmonitored again" in out, f"rc={rc}\n{out}")

    # step 3's two situations: an episode one of them doesn't know (an old episode list out of date:
    # Refresh & Scan), and a file under another episode in the two (Manage Episodes)
    f = instances(new_catalog={**catalog, 500: [k for k in catalog[500] if k != (1, 2)]})
    rc, err, out, _, _ = run(f, radarr=False)
    stale = (rc == 1 and "S01E02 (the old one only)" in out and "Refresh & Scan it in the old Sonarr" in out
             and "sits under another episode" not in out and "on disk under another episode" not in out)
    f = instances()
    f["old-sonarr"].remap["/Volumes/Chess/Series/A"] = {(1, 2): (1, 3)}   # (linked by hand to S01E03 there)
    rc2, err2, out2, _, _ = run(f, radarr=False)
    linked = (rc2 == 1 and "S01E02 (the new one only)" in out2 and "S01E03 (the old one only)" in out2
              and "in the new Sonarr, set that file's episode as the old one has it (the series' page, Manage "
                  "Episodes)" in out2 and "Refresh & Scan" not in out2)
    check(ver, "split: step 3 says Refresh & Scan for an episode one doesn't know, Manage Episodes for a file linked "
               "elsewhere", err is None and err2 is None and stale and linked, f"{out}\n{out2}")

    # finished downloads the old instance imported long ago, still seeding in a client whose folder the
    # new instance watches, show up in its queue for good: set aside (removed from the queue only, never
    # from the client, never blocklisted); a download still waiting for an import, one in a state where
    # an import is due or blocked, and a pack with an episode without a file are left
    A_, D_ = "/Volumes/Chess/Series/A", "/Volumes/Chess/Series/sub/D"
    nine = [{"path": p_, "keys": [k], "downloadId": f"h{i}", "title": f"leftover {i}",
             "messages": ["Download wasn't grabbed by Sonarr and not in a category, Skipping."]}
            for i, (p_, k) in enumerate([(A_, (1, 1)), (A_, (1, 2)), (D_, (1, 1))] * 3)]
    others = [{"path": A_, "keys": [(1, 3)], "downloadId": "nofile", "title": "A S01E03, no file yet"},
              {"path": A_, "keys": [(1, 1)], "downloadId": "blocked", "title": "A S01E01 blocked",
               "state": "importBlocked", "messages": ["Not an upgrade for existing episode file(s)"]},
              {"path": A_, "keys": [(1, 2), (1, 3)], "downloadId": "pack", "title": "A S01 pack"},
              {"path": A_, "keys": [(1, 1)], "downloadId": "going", "title": "A S01E01 going",
               "status": "downloading", "sizeleft": 100}]
    f = instances()
    f["new-sonarr"].client = nine + others
    rc, err, out, _, spath = run(f, radarr=False)
    dels = f["new-sonarr"].queue_deletes
    gone = sorted(d for d in {r["downloadId"] for r in nine} if d not in {r["downloadId"] for r in f["new-sonarr"].queue})
    params = {"removeFromClient": "false", "blocklist": "false", "skipRedownload": "true"}
    left_ids = sorted(r["downloadId"] for r in f["new-sonarr"].queue)
    nine_ok = (err is None and rc == 0 and len(dels) == 9 and all(p_ == params for _, p_ in dels)
               and gone == sorted(f"h{i}" for i in range(9))
               and "set aside 9 finished download(s) in the new Sonarr's queue: already imported by the old instance; "
                   "they keep seeding, and windarr removes them once their files are watched and deleted" in out)
    check(ver, "split: nine finished downloads the old instance imported are set aside from the new queue (only the "
               "queue: removeFromClient, blocklist false, skipRedownload), nothing else deleted",
          nine_ok and sum(c[0] == "DELETE" for c in f["new-sonarr"].calls) == 9
          and left_ids == ["blocked", "going", "nofile", "pack", "pack"], f"rc={rc} {dels} {left_ids}\n{out}")
    check(ver, "split: a finished download for an episode without a file is left in the new queue (a real one waiting)",
          nine_ok and "nofile" in left_ids, f"{left_ids}")
    check(ver, "split: a download whose import is blocked is left in the new queue, and listed with its state",
          nine_ok and "blocked" in left_ids
          and "left in the new Sonarr's queue: A S01E01 blocked (importBlocked: Not an upgrade for existing" in out, out)
    check(ver, "split: a pack whose episodes don't all have a file is left in the new queue (all its records)",
          nine_ok and left_ids.count("pack") == 2, f"{left_ids}")

    # a download the new instance grabbed itself (after step 7, an upgrade a warning keeps from
    # importing) is the user's to import: left and listed; the nine leftovers next to it go
    f = instances()
    f["new-sonarr"].client = nine + [{"path": A_, "keys": [(1, 1)], "downloadId": "own", "grabbed": True,
                                      "title": "A S01E01 upgrade",
                                      "messages": ["Found matching series via grab history, but release was matched "
                                                   "to series by ID. Automatic import is not possible."]}]
    rc, err, out, _, _ = run(f, radarr=False)
    check(ver, "split: a download the new instance grabbed itself is left and listed; the leftovers next to it go",
          err is None and rc == 0 and [r["downloadId"] for r in f["new-sonarr"].queue] == ["own"]
          and len(f["new-sonarr"].queue_deletes) == 9
          and "left in the new Sonarr's queue: A S01E01 upgrade (grabbed by the new Sonarr itself: Found matching" in out,
          f"rc={rc}\n{out}")

    def leftover_run(client, **kw):
        f = instances()
        f["new-sonarr"].client = client
        rc, err, out, _, _ = run(f, radarr=False, **kw)
        return f, rc, err, out

    # one DELETE per download: a seeding pack whose episodes both have a file leaves with one, exit 0
    f, rc, err, out = leftover_run([{"path": A_, "keys": [(1, 1), (1, 2)], "downloadId": "pack2", "title": "A S01"}])
    check(ver, "split: a seeding two-episode pack is set aside with one DELETE (the whole download), exit 0",
          err is None and rc == 0 and len(f["new-sonarr"].queue_deletes) == 1 and not f["new-sonarr"].queue
          and "set aside 1 finished download(s)" in out and "NOT set aside" not in out, f"rc={rc}\n{out}")

    # a finished download that's neither set aside nor in an import state (a tracker error: status
    # warning) is listed with its status and messages; the run still ends done (exit 0), saying how
    # many were left for the user to look at, and a dry run says the same
    unreg = [{"path": A_, "keys": [(1, 1)], "downloadId": "unreg", "title": "A S01E01 unregistered",
              "status": "warning", "messages": ["Unregistered torrent"]}]
    f, rc, err, out = leftover_run(unreg)
    f["new-sonarr"].queue_deletes.clear()
    rc2, err2, out2, _, _ = run(f, radarr=False, apply=False)
    check(ver, "split: a finished download with another status (a tracker error) is listed, left; the run ends done "
               "(exit 0) saying it was left for the user, and a dry run says the same",
          err is None and rc == 0 and [r["downloadId"] for r in f["new-sonarr"].queue] == ["unreg"]
          and "left in the new Sonarr's queue: A S01E01 unregistered (warning: Unregistered torrent)" in out
          and "no title left. 1 finished download(s) left in the new instances' queues" in out
          and "WITHOUT removing it from the client" in out and "nothing left" not in out
          and err2 is None and rc2 == 0 and not f["new-sonarr"].queue_deletes
          and "1 finished download(s) would be left in the new instances' queues" in out2, f"rc={rc}\n{out}\n{out2}")

    # every record of a download counts: only some complete, or only some with a file, and it's left
    f, rc, err, out = leftover_run([{"path": A_, "keys": [(1, 1), (1, 2)], "downloadId": "half",
                                     "per": {(1, 2): {"sizeleft": 5}}}])
    some_complete = err is None and rc == 0 and not f["new-sonarr"].queue_deletes and len(f["new-sonarr"].queue) == 2
    f, rc, err, out = leftover_run([{"path": A_, "keys": [(1, 2), (1, 3)], "downloadId": "half", "title": "A pack"}])
    some_files = (err is None and rc == 0 and not f["new-sonarr"].queue_deletes and len(f["new-sonarr"].queue) == 2
                  and "left in the new Sonarr's queue: A pack (an episode of it has no file)" in out)
    check(ver, "split: a download only some of whose records are complete, or have a file, is left",
          some_complete and some_files, out)
    # status completed with something left to fetch: not finished, left alone
    f, rc, err, out = leftover_run([{"path": A_, "keys": [(1, 1)], "downloadId": "more", "sizeleft": 1000}])
    check(ver, "split: a download with something left to fetch is left alone, though its status says completed",
          err is None and rc == 0 and not f["new-sonarr"].queue_deletes and len(f["new-sonarr"].queue) == 1, out)
    # a failed refresh of the downloads: said, counted, exit 1
    f = instances()
    f["new-sonarr"].client = nine
    f["new-sonarr"].fail_commands["RefreshMonitoredDownloads"] = {"message": "Download client unavailable"}
    rc, err, out, _, _ = run(f, radarr=False)
    check(ver, "split: a failed refresh of the new instance's downloads is said, and the run ends NOT done (exit 1)",
          err is None and rc == 1 and "RefreshMonitoredDownloads ended failed: Download client unavailable" in out
          and not f["new-sonarr"].queue_deletes and "NOT done" in out, f"rc={rc}\n{out}")

    # a dry run only counts (the queue as it shows now); a later run with nothing to move sets them aside
    f = instances()
    rc, err, out, _, spath = run(f, radarr=False)                # (moved; no leftovers yet)
    f["new-sonarr"].client = nine
    f["new-sonarr"].refresh_downloads()                          # (the new Sonarr saw them since)
    rc1, err1, out1, _, _ = run(f, radarr=False, spath=spath, apply=False)
    dry_ok = (err1 is None and rc1 == 0 and not f["new-sonarr"].queue_deletes
              and "would set aside 9 finished download(s) in the new Sonarr's queue" in out1)
    rc2, err2, out2, _, _ = run(f, radarr=False, spath=spath)
    check(ver, "split: a dry run only counts the finished downloads it would set aside",
          dry_ok, f"rc={rc1}\n{out1}")
    check(ver, "split: a run with nothing to move still sets aside the finished downloads in the new queue",
          err2 is None and rc2 == 0 and "0 title(s) moved" in out2 and len(f["new-sonarr"].queue_deletes) == 9
          and not f["new-sonarr"].queue, f"rc={rc2}\n{out2}")

    # Radarr likewise: the movie's finished download set aside; one for a movie the new one doesn't have,
    # left
    f = instances()
    f["new-radarr"].client = [{"path": "/Volumes/Chess/Movies/M", "keys": None, "downloadId": "m1", "title": "M"},
                              {"path": "/Volumes/Other/Movies/X", "keys": None, "downloadId": "x1", "title": "X"}]
    rc, err, out, _, _ = run(f, sonarr=False)
    check(ver, "split: Radarr too: a movie's finished download the old one imported is set aside, an unknown one left",
          err is None and rc == 0 and [p_ for _, p_ in f["new-radarr"].queue_deletes] == [params]
          and [r["downloadId"] for r in f["new-radarr"].queue] == ["x1"]
          and "set aside 1 finished download(s) in the new Radarr's queue" in out, f"rc={rc}\n{out}")

    # windarr's records of the user's series still at the state's top level, by what the old Sonarr
    # says of each: in this run (its own line), gone from the old Sonarr (a note), there but outside the
    # space (left, unless --leave-records), no Sonarr given (left)
    def respelled(f):
        for x in list(f["old-sonarr"].items.values()) + list(f["old-radarr"].items.values()):
            x["path"] = x["path"].replace("/Volumes/Chess/", "/Volumes/Chess-1/")
    rec = {"following": {"101": {"user": "chess", "after": 1, "title": "A"}}}
    f = instances()
    respelled(f)
    rc, err, out, _, _ = run(f, state=rec)
    check(ver, "split: a record of a series outside the space: not done (exit 1), its show and path, both ways out",
          err is None and rc == 1 and "series A, at /Volumes/Chess-1/Series/A, not under /Volumes/Chess/" in out
          and "give --volume as Sonarr has it" in out and "run again with --leave-records" in out
          and "\ndone:" not in out and "Do NOT run windarr --migrate-state" in out, f"rc={rc}\n{out}")
    f = instances()
    respelled(f)
    rc, err, out, _, _ = run(f, "--leave-records", state=rec)
    check(ver, "split: --leave-records: a record of a series outside the space is a note",
          err is None and rc == 0 and "stays behind (--leave-records)" in out and "\ndone:" in out, f"rc={rc}\n{out}")
    f = instances()
    rc, err, out, _, _ = run(f, state={"following": {"101": {"user": "chess", "after": 1},
                                                      "4242": {"user": "chess", "after": 2, "title": "Gone Show"},
                                                      str(tid(f["old-sonarr"], "C")): {"user": "max", "after": 1}}})
    check(ver, "split: a record of a series the old Sonarr doesn't have is a note, not a block (others' records: nothing)",
          err is None and rc == 0 and "Gone Show is for a series the old Sonarr doesn't have" in out
          and "windarr --migrate-state drops it" in out and "\ndone:" in out, f"rc={rc}\n{out}")
    f = instances()
    rc, err, out, _, _ = run(f, state=rec, sonarr=False)
    check(ver, "split: series records and no Sonarr given: not done, saying to run it with the Sonarr pair",
          err is None and rc == 1 and "no Sonarr was given: run this with --old-sonarr/--new-sonarr as well" in out
          and "\ndone:" not in out, f"rc={rc}\n{out}")
    f = instances()
    rc, err, out, _, _ = run(f, state=rec, apply=False)
    check(ver, "split: a dry run of a good plan with records: exit 0, no alarm",
          err is None and rc == 0 and "NOT" not in out and "would be left" not in out, f"rc={rc}\n{out}")
    f = instances()
    respelled(f)
    rc, err, out, _, _ = run(f, state=rec, apply=False)
    check(ver, "split: a dry run says what would be left, in the same words, and exits 1",
          err is None and rc == 1 and "run again with --leave-records" in out and "1 would be left" in out,
          f"rc={rc}\n{out}")
    f = instances(queue=[{"seriesId": 101}])
    rc, err, out, _, _ = run(f, state=rec)
    check(ver, "split: a refused title with a record is counted once",
          err is None and rc == 1 and "1 left" in out and "record of chess's" not in out, f"rc={rc}\n{out}")

    # a state write that fails (disk full): stopped like an instance that stops answering
    f = instances()
    real_ws = sp.write_state

    def disk_full(p, st):
        raise OSError(28, "No space left on device")
    sp.write_state = disk_full
    try:
        rc, err, out, _, _ = run(f, state={"following": {"101": {"user": "chess", "after": 1}}})
    finally:
        sp.write_state = real_ws
    check(ver, "split: a state write that fails stops it cleanly (the title stays, the warning, exit 1, no traceback)",
          err is None and rc == 1 and "can't be written" in out and 101 in f["old-sonarr"].items
          and "Do NOT run windarr --migrate-state" in out, f"rc={rc} {err!r}\n{out}")

    # a complete run says what comes next without skipping steps
    f = instances()
    rc, err, out, _, _ = run(f)
    check(ver, "split: a complete run's closing line points at the README's migration steps",
          err is None and rc == 0 and "README's migration steps (Seerr, the config, then windarr --migrate-state" in out,
          out)

    # the config's user: a volume must be mounted (a folder of that name isn't enough); a folder user
    # isn't asked that; both read from --config
    cfgs = {}
    for kind in ("volume", "folder"):
        cfgs[kind] = os.path.join(base, f"config-{kind}.toml")
        with open(cfgs[kind], "w") as fh:
            fh.write(f'[users.chess]\n{kind} = "/Volumes/Chess"\ndownloads = "/Volumes/Chess/dl"\n'
                     f'jellyfin_user = "chess"\nseerr_id = 3\n')
    got = {}
    for kind, mounted in (("volume", False), ("volume", True), ("folder", False)):
        f = instances()
        rc, err, out, _, _ = run(f, apply=False, config=cfgs[kind], mounted=mounted)
        got[(kind, mounted)] = (rc, "isn't mounted" in out, "series A" in out)
    check(ver, "split: from the config, a volume must be mounted, a folder needn't be",
          got == {("volume", False): (2, True, False), ("volume", True): (0, False, True),
                  ("folder", False): (0, False, True)}, f"{got}")

    # the migrated-state refusal names the newest copy windarr saved
    f = instances()
    sdir = os.path.join(base, f"mig-{time.time()}")
    os.makedirs(sdir)
    spath = os.path.join(sdir, "state.json")
    with open(spath, "w") as fh:
        json.dump({"users": {"max": {}}}, fh)
    # (.1: the newest unmigrated; .2: newer, a migrated one --forget-user saved; .3.tmp: a copy
    # half written)
    for n, (suffix, body) in enumerate((("", '{"deferred": []}'), (".1", '{"following": {}}'),
                                        (".2", '{"users": {"max": {}}}'), (".3.tmp", '{"deferred": []}'))):
        with open(spath + ".before-migrate" + suffix, "w") as fh:
            fh.write(body)
        os.utime(spath + ".before-migrate" + suffix, (1000 + n, 1000 + n))
    rc, err, out, _, _ = run(f, spath=spath)
    check(ver, "split: the migrated-state refusal names the newest unmigrated copy (not a migrated one, not a .tmp)",
          err is None and rc == 2 and "state.json.before-migrate.1 " in out and ".before-migrate.2" not in out
          and ".tmp" not in out, out)

    # two series with records in one run: both keep them (each title's re-key builds on the last)
    f = instances()
    state = {"following": {"101": {"user": "chess", "after": 1, "title": "A"},
                           str(tid(f["old-sonarr"], "D")): {"user": "chess", "after": 2, "title": "D"}}}
    rc, err, out, after, spath = run(f, radarr=False, state=state)
    mine_f = after.get("users", {}).get("chess", {}).get("following", {})
    copies = glob.glob(spath + ".before-split*")
    check(ver, "split: two series with records moved in one run keep both; one copy of the state per run",
          err is None and rc == 0 and sorted(mine_f) == sorted([str(tid(f["new-sonarr"], "A")), str(tid(f["new-sonarr"], "D"))])
          and len(copies) == 1, f"{after} {copies}")

    # each thing that makes a missing episode matter, on its own (the new copy lacks S01E03 of A)
    def missing_one(setup):
        f = instances(new_catalog={**catalog, 500: [k for k in catalog[500] if k != (1, 3)]})
        ids = {(e["seasonNumber"], e["episodeNumber"]): e for e in f["old-sonarr"].eps[101]}
        ids[(1, 3)]["monitored"] = False
        state = setup(ids[(1, 3)])
        rc, err, out, _, _ = run(f, radarr=False, state=state)
        return rc == 1 and 101 in f["old-sonarr"].items and "doesn't know 1 episode" in out
    crit = {"deferred": lambda e: {"deferred": [e["id"]]},
            "paused": lambda e: {"paused_upgrades": [e["id"]]},
            "drop eps": lambda e: {"dropped": {"101": {"user": "chess", "title": "A", "ts": 1, "eps": [e["id"]]}}},
            "drop wanted": lambda e: {"dropped": {"101": {"user": "chess", "title": "A", "ts": 1, "eps": [],
                                                          "wanted": [e["id"]]}}},
            "monitored": lambda e: e.update(monitored=True) or {},
            "nothing": lambda e: {}}
    got = {k: missing_one(v) for k, v in crit.items()}
    check(ver, "split: a missing episode matters when held back, paused, in a drop's eps or wanted, or monitored; not else",
          got == {"deferred": True, "paused": True, "drop eps": True, "drop wanted": True, "monitored": True,
                  "nothing": False}, f"{got}")

    # a movie whose folder is missing while Radarr has its file: refused
    f = instances()
    rc, err, out, _, _ = run(f, sonarr=False, missing_dirs=("/Volumes/Chess/Movies/M",))
    check(ver, "split: a movie whose folder is missing while it has its file is refused",
          err is None and rc == 1 and 301 in f["old-radarr"].items and "folder /Volumes/Chess/Movies/M is missing" in out,
          out)

    # the script's copy of the state is written whole: a stop while writing it leaves no copy under its name
    sdir = os.path.join(base, f"atomic-{time.time()}")
    os.makedirs(sdir)
    spath = os.path.join(sdir, "state.json")
    with open(spath, "w") as fh:
        json.dump({"deferred": [1]}, fh)
    real_open = open

    def stopping_open(p, mode="r", *a, **k):
        fh = real_open(p, mode, *a, **k)
        if "w" in mode and "before-split" in str(p):
            orig_write = fh.write

            def write(data):
                orig_write(data[:3])
                raise KeyboardInterrupt
            fh.write = write
        return fh
    sp.open = stopping_open
    try:
        sp.backup(spath, ".before-split")
    except KeyboardInterrupt:
        pass
    finally:
        del sp.open
    check(ver, "split: a stop while copying the state leaves no partial copy under the copy's name",
          not os.path.exists(spath + ".before-split"), f"{os.listdir(sdir)}")

TESTS = (t_cleanup, t_ghost_done, t_lookup_and_media, t_setup, t_throttle, t_prune, t_users, t_room, t_one_app, t_config, t_review5, t_review6, t_clients, t_adapters, t_plugins, t_notifiers, t_folders, t_review9, t_window, t_jf, t_review10, t_review11, t_qbit_login, t_sigterm, t_free_early, t_whole, t_bad, t_transmission, t_later_seasons, t_follow, t_ahead_hours, t_general_review, t_final_review, t_blocked_imports, t_api_errors, t_instances, t_seerr_rows, t_setup_users, t_state_users, t_rename, t_failures, t_routing, t_setup_errors, t_split)
try:
    for ver, path in [("new", NEW)] + ([("base", BASE)] if BASE else []):
        aw = load(path, f"aw_{ver}")
        ApiErr = getattr(aw, "ApiError", RuntimeError)
        aw.real_make_apis = aw.make_apis
        aw.real_load_state, aw.real_save_state = aw.load_state, aw.save_state
        aw.make_apis = aw.save_state = aw.load_state = forbid
        # (never the real state folder: whatever writes next to the state file, e.g. --migrate-state's copy)
        aw.STATE_PATH = os.path.join(WORK, f"{ver}-state", "state.json")
        if hasattr(aw, "load_config"):   # main() must never read the real config file
            aw.real_load_config, aw.load_config = aw.load_config, lambda path: None
        # the setup the tests are written for (what a config file sets: load_config)
        aw.USERS = {"alice": {"volume": "/Volumes/Alice/", "downloads": ("/Volumes/Alice/Downloads/",),
                              "jellyfin_user": "alice", "seerr_id": 3},
                    "bob": {"volume": "/Volumes/Bob/", "downloads": ("/Volumes/Bob/Downloads/",),
                            "jellyfin_user": "bob", "seerr_id": 2},
                    "carol": {"volume": "/Volumes/Media/", "downloads": ("/Volumes/Media/Downloads/",),
                              "jellyfin_user": "carol", "seerr_id": 1, "margin": 60e9}}
        aw.SHARED_VOLUME = "/Volumes/Media/"
        aw.AHEAD = 3   # the window scenarios count 3 episodes ahead (t_ahead_hours tests the default, hours)
        aw.EST_PER_MIN = {7: 250e6, 10: 130e6}
        aw.real_notify = aw.notify              # (t_notifiers tests the real one)
        aw.notify = lambda title, body, urgent=False: None    # tests that check pushes replace it
        for t in TESTS:
            try:
                t(aw, ver)
            except Exception as e:
                check(ver, t.__name__, False, f"harness error: {e!r}")
finally:
    shutil.rmtree(WORK, ignore_errors=True)

new = [(test, ok, detail) for v, test, ok, detail in results if v == "new"]
for test, ok, detail in new:
    print(f"{'PASS' if ok else 'FAIL'}  {test}" + (f"\n      {detail}" if detail and (not ok or args.v) else ""))
failed = sum(not ok for _, ok, _ in new)
print(f"\n{len(new) - failed} passed, {failed} failed")
if BASE:
    base_fail = [test for v, test, ok, _ in results if v == "base" and not ok]
    print(f"\non --base {args.base}, {len(base_fail)} of them fail:" + "".join(f"\n  {t}" for t in base_fail))
sys.exit(1 if failed else 0)

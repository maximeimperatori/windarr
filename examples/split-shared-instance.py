#!/usr/bin/env python3
"""Move one user's titles from windarr 0.6's shared Sonarr/Radarr to their own new instances.

For windarr 0.7 each user has their own Sonarr and Radarr. One user keeps the old (shared) ones;
for every other user, run this once: it moves the series and movies stored in that user's space
from the old instance to their new, empty one, through the apps' APIs. No file moves on disk: the
new instance is told about each title at the path where it already is, and finds its files there.

  python3 examples/split-shared-instance.py USER
      --old-sonarr DIR --new-sonarr DIR   each instance's data folder; its config.xml gives the
      --old-radarr DIR --new-radarr DIR   port, URL base and API key (the app runs on this machine)
      [--config FILE]       windarr's config (~/.config/windarr/config.toml): [users.USER]'s volume
                            or folder; titles stored under it are USER's
      [--volume PATH]       USER's volume or folder, instead of reading it from the config
      [--state FILE]        windarr's state (~/.local/state/windarr/state.json; 0.6's, not migrated)
      [--apply]             without it: a dry run that only reads, and prints the plan
      [--leave-records]     leave behind USER's records of series it doesn't find in their space
      [--timeout SECONDS]   how long to wait for one title's scan (default 600)

Either pair (Sonarr or Radarr) may be left out.

First, checks that change nothing if one fails: USER's volume or folder is there and isn't empty (is
its drive mounted?), and a volume from the config is a mount point; every instance answers; old and
new are two instances of the same app, and the old one has titles; no title's path is under USER's
space spelled with other letter case (give --volume as the instance has it); windarr isn't running
(it takes windarr's lock, <state>.lock, and holds it to the end); the state file is there and is
windarr 0.6's, not migrated yet (windarr --migrate-state drops the records this needs: restore the
newest state.json.before-migrate* it saved that isn't migrated); every title sits under one of the
new instance's root folders, and its quality profile (and Sonarr v3 language profile) exists there
by name. Warnings, which don't stop it: the old instance has import lists (or, Radarr, monitored
collections) that could add a removed title back; a quality profile of the same name allows other
qualities, another cutoff, other upgrades or other custom format scores. USER's titles are the old
instance's series and movies stored under their volume or folder. A title with something in the old
instance's queue isn't moved (the rest are; with --apply, a copy of it already in the new instance
at the same path is set unmonitored, and the line says so), nor one whose folder is missing while
the old instance has files of it.

Then, one title after the other (with --apply; a dry run says what it would do):
  1. the old instance rescans it, so what it knows matches the disk (with "Unmonitor Deleted" on,
     a file gone unmonitors its episode or movie); the title is read again after that. Never a
     refresh there: in the old instance, a refresh that adds a monitored episode makes it search;
  2. the new instance gets it at the same path (an existing copy at another path: refused; one at
     the same path is used, set unmonitored first, and refreshed when it has no episodes), with the
     same quality profile and tags by name (a missing tag is made, no-window included), the series
     or movie itself unmonitored and no search; it waits for the new instance's refresh, then
     rescans it there (GET /command until they're done);
  3. the files are compared: the same episodes (season and episode number) have a file in both,
     or the movie has its file in both; and no episode that matters (monitored, with a file, held
     back by windarr, in its dropped record) is missing in the new one (a refresh that made
     nothing, or an old episode list out of date: Refresh & Scan it in both instances, then run
     this again; if the old one then fetches a new episode, wait for that download, as a title with
     something queued is refused). An episode both know that has a file in only one of them (a
     file linked by hand to another episode in the old one) can't be fixed by a refresh: set that
     file's episode in the new one as the old one has it (Manage Episodes);
  4. the monitoring is copied while the title itself stays unmonitored: the season flags, then
     each episode by season and episode number. Only what the old instance knows: a season or
     episode only the new one knows keeps what the new one gives it (a new season is monitored
     when the series monitors new seasons). Then it's compared, episodes and season flags, over
     what both know;
  5. windarr's records of a series (following, dropped, and the episodes windarr held back:
     deferred, paused_upgrades) go to state["users"][USER] under the new instance's ids, and the
     state file is written whole, before anything is removed (before the run's first write, a copy
     of it as it was: state.json.before-split). Held-back episodes stay unmonitored in both
     instances: windarr 0.7 keeps holding them;
  6. the old instance's queue is looked at once more: something there now stops this title here;
  7. the new copy gets the series' or movie's own monitored flag (as the old one has it now). If
     that answers an error, or no answer comes, the copy is read back, and put back to unmonitored
     when it took effect;
  8. it's removed from the old instance, never with its files (deleteFiles=false), and without an
     import list exclusion. If that answers an error, the title is read back (up to three times):
     gone, it moved all the same; still there, the copy's own flag is put back to unmonitored;
     can't tell, the copy is left as it is and the title isn't done: look in the old instance (still
     there: run this again; gone: nothing more is needed).
A step that fails leaves the title in the old instance, says which step, what to do and what state
the copy is in (unmonitored, unless putting its flag back failed too: then it says so), and the run
goes on; the script exits 1. Run again, it picks up where it stopped: a copy already in the new
instance at the same path is used. An instance that stops answering, a state file that can't be
written, Ctrl-C, SIGTERM or SIGHUP stop it; what was done so far is kept, and the state is always
written before a title leaves the old instance. The stop names the title that was being moved: its
copy in the new instance may be MONITORED (between steps 7 and 8, both are): run this again now,
which unmonitors the copy first, then finishes.

Then, for each app whose new instance has titles of USER's (also on a run with nothing left to
move): finished downloads the old instance imported long ago, still seeding in a client whose
folder the new one watches, show up in the new one's queue for good ("wasn't grabbed by Sonarr"):
to windarr, downloads in progress whose torrents are never removed. With --apply the new instance
refreshes its downloads, and each download whose records are all complete, of titles it has, every
episode (or the movie) with a file there, that the new instance didn't grab itself (its history),
is set aside: removed from its queue only, with one call (removeFromClient=false, blocklist=false,
skipRedownload=true: it keeps seeding, and windarr removes it once its files are watched and
deleted). Any other finished download of those titles (one whose import is due or blocked, one the
new instance grabbed, a tracker error, an episode without a file) is left alone and listed, for
the user to look at; that doesn't fail the run. A dry run counts what the queue shows now. This
applies fully to a download client entry WITHOUT a category (a Directory, as Transmission can
have): Sonarr skips those ("wasn't grabbed ... and not in a category"). With a category, Sonarr
tries to import them, rejects them as no upgrade, and they show as import-blocked: listed, not set
aside; windarr's own blocked-import handling then removes them from the client after
blocked_import_hours (the library copies are unaffected; their seeding ends earlier).

At the end, windarr's records of USER's series still at the state's top level (following,
dropped) are looked at: one of this run's titles is said with it; one for a series the old Sonarr
doesn't have is a note (windarr --migrate-state drops it), unless none of USER's series was found
in the old Sonarr at all (the wrong instance, or the wrong --volume?): then the run isn't done,
unless --leave-records; one for a series the old Sonarr has
outside USER's space leaves the run not done (give --volume as Sonarr spells the path, or, when
the show isn't USER's any more, --leave-records: then it's a note too); with no Sonarr given, any
such record leaves it not done. A dry run says the same, and exits 1 when something would be left.

When a run ends with nothing left: run it for the next user. Only when every user's run ended with
nothing left: go on with the README's migration steps (in Seerr the "Sonarr Scan" and "Radarr Scan"
jobs, the config, then windarr --migrate-state KEEPER, the user who keeps the old instances). Not
before: it drops the other users' records still in the state.

Standard library only, Python 3.11 or newer; it doesn't import windarr."""

import argparse
import fcntl
import glob
import json
import os
import signal
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

# windarr 0.6's per-user records at the state's top level (windarr's state.USER_KEYS, kept in step
# by hand): the state is 0.6's while it has one of them
LEGACY_KEYS = ("deferred", "paused_upgrades", "searched", "season_searched", "packs", "whole_seasons",
               "whole_migrated", "dropped", "forgiven", "following", "movie_lookup", "movie_searched",
               "movie_reserved", "prune_seen", "requests_done", "baseline_done", "ghosts", "ghosts_done",
               "deleted_since", "deleted_done", "blocked_since", "blocked_pushed", "fakes", "fakes_checked",
               "fakes_alerted", "linked_seen", "rescanned", "resumed", "warned", "manual_import", "regrab_pinged",
               "folder_markers", "stuck_leftovers")
POLL = 2.0                         # seconds between looks at an instance's commands
HOME = os.path.expanduser("~")


class Stopped(BaseException):
    """SIGTERM or SIGHUP: a stop like Ctrl-C (a BaseException: no `except Exception` on the way)."""


class Unreachable(Exception):
    """An instance stopped answering: the script stops (what was done so far is kept)."""


class AppError(Exception):
    """An instance answered with an error: the title it was about stays where it is. `status`: the
    HTTP status (None: not known)."""
    def __init__(self, *args, status=None):
        super().__init__(*args)
        self.status = status


class Refused(Exception):
    """A check before anything changes failed: nothing is done."""


def instance_address(folder):
    """http://127.0.0.1:<Port><UrlBase> and the API key, from the instance's config.xml. (With SSL
    on, Sonarr and Radarr still answer plain HTTP on <Port>.)"""
    path = os.path.join(os.path.expanduser(folder), "config.xml")
    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError) as e:
        raise Refused(f"can't read {path}: {e}") from None
    port, key = (root.findtext("Port") or "").strip(), (root.findtext("ApiKey") or "").strip()
    base = (root.findtext("UrlBase") or "").strip().strip("/")
    if not port.isdigit() or not key:
        raise Refused(f"{path} has no Port or ApiKey")
    return f"http://127.0.0.1:{port}" + (f"/{base}" if base else ""), key


class Arr:
    """One Sonarr or Radarr instance, by its data folder."""
    def __init__(self, app, folder, role):
        self.app, self.role, self.folder = app, role, os.path.realpath(os.path.expanduser(folder))
        self.url, self.key = instance_address(folder)
        self.name = f"{role} {app} ({self.url})"

    def call(self, method, path, params=None, body=None):
        url = f"{self.url}/api/v3{path}" + ("?" + urllib.parse.urlencode(params) if params else "")
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method,
                                     headers={"X-Api-Key": self.key, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                raw = r.read()
        except urllib.error.HTTPError as e:
            raise AppError(f"{self.name} {method} {path}: HTTP {e.code} {e.read()[:200]!r}", status=e.code) from None
        except OSError as e:
            raise Unreachable(f"{self.name} doesn't answer: {e}") from None
        return json.loads(raw) if raw.strip() else None

    def get(self, path, **params):
        return self.call("GET", path, params or None)

    def wait_idle(self, names, key, item_id, timeout):
        """Wait until none of the instance's commands `names` for this title (`key` in its body:
        seriesId(s)/movieId(s)) is queued or running: the refresh an add starts."""
        end = time.time() + timeout
        while True:
            busy = [c for c in self.get("/command") or [] if c.get("name") in names
                    and c.get("status") in ("queued", "started")
                    and item_id in [(c.get("body") or {}).get(key)] + list((c.get("body") or {}).get(key + "s") or [])]
            if not busy:
                return
            if time.time() > end:
                raise AppError(f"{self.name}: {names[0]} for {item_id} still running after {timeout} s")
            time.sleep(POLL)

    def run_command(self, body, timeout):
        """Start a command and wait until it's done (GET /command/{id}: completed)."""
        cmd = self.call("POST", "/command", body=body)
        end = time.time() + timeout
        while True:
            now = self.get(f"/command/{cmd['id']}") or {}
            status = now.get("status")
            if status == "completed":
                return
            if status in ("failed", "aborted", "cancelled", "orphaned"):   # (with its own why, as it says it)
                why = "; ".join(str(now[k])[:300] for k in ("message", "exception") if now.get(k))
                raise AppError(f"{self.name}: {body['name']} ended {status}" + (f": {why}" if why else ""))
            if time.time() > end:
                raise AppError(f"{self.name}: {body['name']} still running after {timeout} s")
            time.sleep(POLL)


def under(path, vol):
    """Is `path` inside `vol` (both compared with a trailing slash: /Volumes/A/ isn't /Volumes/A2/)?"""
    p = (path or "").rstrip("/") + "/"
    return p != vol and p.startswith(vol)


def user_volume(args):
    """USER's volume or folder, with a trailing slash, and whether it must be a mount point: --volume
    (no), else [users.USER] in windarr's config (volume: yes; folder: no)."""
    if args.volume:
        return os.path.expanduser(args.volume).rstrip("/") + "/", False
    import tomllib
    path = os.path.expanduser(args.config)
    try:
        with open(path, "rb") as f:
            cfg = tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise Refused(f"can't read windarr's config {path}: {e} (or give --volume)") from None
    u = (cfg.get("users") or {}).get(args.user)
    vol = (u or {}).get("volume") or (u or {}).get("folder")
    if not vol:
        raise Refused(f"{path} has no [users.{args.user}] volume or folder (or give --volume)")
    return os.path.expanduser(vol).rstrip("/") + "/", bool((u or {}).get("volume"))


def read_state(path, user):
    """windarr 0.6's state, not migrated yet. Refused: none at that path (a typo there mustn't skip
    the records), not windarr's, or already migrated (no 0.6 records at its top level, but another
    user's records under "users": windarr --migrate-state dropped what this needs)."""
    try:
        with open(path) as f:
            st = json.load(f)
    except FileNotFoundError:
        raise Refused(f"there's no state file at {path} (--state: windarr's state.json)") from None
    except (OSError, ValueError) as e:
        raise Refused(f"can't read windarr's state {path}: {e}") from None
    if not isinstance(st, dict) or (st and not any(k in st for k in LEGACY_KEYS + ("users",))):
        raise Refused(f"{path} doesn't look like windarr's state (no records of 0.6's, no 'users')")
    if not any(k in st for k in LEGACY_KEYS) and set(st.get("users") or {}) - {user}:
        copies = sorted((x for x in glob.glob(glob.escape(path) + ".before-migrate*") if unmigrated(x)),
                        key=os.path.getmtime)
        if copies:
            raise Refused(f"{path} was migrated already (windarr --migrate-state): the records this needs are gone. "
                          f"Restore {copies[-1]} (the newest copy windarr saved that isn't migrated: it was taken "
                          f"after the users already moved had their runs, so their records stay), then run this again")
        raise Refused(f"{path} was migrated already (windarr --migrate-state): the records this needs are gone, and no "
                      f"copy of it next to it ({os.path.basename(path)}.before-migrate*) is unmigrated. The backup "
                      f"of the state from the README's step 2 is the one to restore; that means running this "
                      f"script again for every user, from the start")
    return st


def unmigrated(path):
    """Is the file at `path` a state copy that isn't migrated (0.6's records at its top level)? Not
    a temp file."""
    if path.endswith(".tmp"):
        return False
    try:
        with open(path) as f:
            st = json.load(f)
    except (OSError, ValueError):
        return False
    return isinstance(st, dict) and any(k in st for k in LEGACY_KEYS)


def write_state(path, st):
    """Written to a temp file, flushed, then put in place (like windarr's save_state)."""
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f, indent=1, sort_keys=True)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def is_mount(path):
    return os.path.ismount(path)


def dir_exists(path):
    return os.path.isdir(path)


def dir_entries(path):
    try:
        return os.listdir(path)
    except OSError:
        return []


def backup(path, suffix):
    """A copy of the file at `path` next to it, as <path><suffix> (a number added when that's taken).
    Returns where."""
    dest, n = path + suffix, 1
    while os.path.exists(dest):
        dest, n = f"{path}{suffix}.{n}", n + 1
    tmp = dest + ".tmp"                # (written whole, then put in place: a stop leaves no empty copy)
    with open(path, "rb") as src, open(tmp, "wb") as out:
        out.write(src.read())
        out.flush()
        os.fsync(out.fileno())
    os.replace(tmp, dest)
    return dest


def take_lock(state_path):
    """windarr's lock (an exclusive flock on <state>.lock), held to the end; Refused while windarr
    runs. None when windarr never ran here (no state folder: nothing to lock)."""
    if not os.path.isdir(os.path.dirname(state_path)):
        return None
    lock = open(state_path + ".lock", "a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock.close()
        raise Refused(f"windarr is running ({state_path}.lock is taken): stop it first") from None
    return lock


class Split:
    """One app's move (Sonarr or Radarr) of USER's titles: what's checked, planned and done."""
    def __init__(self, old, new, user, vol, state, apply, timeout, out, save):
        self.old, self.new, self.user, self.vol, self.state = old, new, user, vol, state   # (state["st"]: the state)
        self.apply, self.timeout, self.say, self.save = apply, timeout, out, save
        self.tv = old.app == "Sonarr"
        self.kind, self.key = ("series", "tvdbId") if self.tv else ("movie", "tmdbId")
        self.idkey = "seriesId" if self.tv else "movieId"
        self.moved, self.failed, self.refused = [], [], []   # (title, new id) / (title, why) / (title, why)
        self.current = None            # (the title being moved, while it is: {"what", "copy"})
        self.queue_errors = 0          # (leftovers in the new queue that couldn't be set aside)
        self.queue_left = 0            # (finished downloads in the new queue listed, left for the user)
        self.queued_ids = set()
        self.new_tags = None

    def check(self):
        """The instances answer and are two of the same app; USER's titles, and what the new instance
        lacks for them (root folders, profiles by name). Refused before anything changes."""
        so, sn = self.old.get("/system/status") or {}, self.new.get("/system/status") or {}
        for a, s in ((self.old, so), (self.new, sn)):
            if (s.get("appName") or a.app) != a.app:
                raise Refused(f"{a.name} is {s.get('appName')}, not {a.app}")
        if self.old.folder == self.new.folder or self.old.url == self.new.url \
                or (so.get("appData") and so.get("appData") == sn.get("appData")):
            raise Refused(f"the old and the new {self.old.app} are the same instance ({self.old.url})")
        every = self.old.get(f"/{self.kind}") or []
        if not every:                  # (the wrong instance given as the old one: the new one, swapped)
            raise Refused(f"the old {self.old.app} has no {self.kind}{'' if self.tv else 's'}: is "
                          f"--old-{self.old.app.lower()} the shared one? (If every one of them has moved already, "
                          f"leave the {self.old.app} pair out)")
        self.listed = {t["id"]: t for t in every}          # (every title of the old instance, as it was)
        self.titles = [t for t in every if under(t.get("path"), self.vol)]
        other_case = sorted({t["path"] for t in every if under((t.get("path") or "").lower(), self.vol.lower())
                             and not under(t.get("path"), self.vol)})
        if other_case and not self.titles:   # (a mistyped --volume; with titles found, the other-case
            # spelling is another user's volume, on a case-sensitive disk, and is left alone)
            raise Refused(f"the old {self.old.app} has {other_case[0]}{' and more' if len(other_case) > 1 else ''}, "
                          f"under {self.vol} spelled with other letter case: give --volume as {self.old.app} has it")
        self.ids = {t["id"] for t in self.titles}           # (this run's: planned, refused, failed or moved)
        self.roots = sorted({(r.get("path") or "").rstrip("/") + "/" for r in self.new.get("/rootfolder") or []},
                            key=len, reverse=True)
        missing = sorted({os.path.dirname(t["path"].rstrip("/")) for t in self.titles if self.root(t) is None})
        if missing:
            raise Refused(f"the new {self.new.app} has no root folder that {', '.join(missing)} is in (Settings > "
                          f"Media Management > Root Folders): add it, then run this again")
        self.profiles = self.by_name("/qualityprofile", "qualityProfileId", "quality profile")
        self.languages = self.by_name("/languageprofile", "languageProfileId", "language profile") \
            if self.tv and any("languageProfileId" in t for t in self.titles) else None
        queued = self.queued()
        self.queued_ids = {t["id"] for t in self.titles if t["id"] in queued}
        for t in [t for t in self.titles if t["id"] in queued]:
            self.refused.append((t, "something of it is in the old instance's queue: wait for it, or remove it, "
                                    "and run this again"))
        # (a title whose folder is gone while the old instance has files of it: its rescan would clear
        # them and unmonitor them, and the title would be copied that way)
        for t in [t for t in self.titles if t["id"] not in queued and not dir_exists(t["path"])
                  and ((t.get("statistics") or {}).get("episodeFileCount") if self.tv else t.get("hasFile"))]:
            self.refused.append((t, f"its folder {t['path']} is missing, though the old {self.old.app} has files of "
                                    f"it: is its drive mounted? Run this again once it's there"))
        refused = {t["id"] for t, _ in self.refused}
        self.titles = [t for t in self.titles if t["id"] not in refused]

    def queued(self):
        """The old instance's titles with something in its queue."""
        return {q.get(self.idkey) for q in (self.old.get("/queue", pageSize=5000) or {}).get("records") or []}

    def root(self, t):
        """The new instance's root folder title `t` is in (None: none)."""
        return next((r for r in self.roots if under(t.get("path"), r)), None)

    def by_name(self, path, field, what):
        """old id -> new id for the profiles the titles use, by name. Refused for a missing name."""
        old = {p["id"]: p.get("name") for p in self.old.get(path) or []}
        new = {p.get("name"): p["id"] for p in self.new.get(path) or []}
        used = {t.get(field) for t in self.titles if t.get(field) is not None}
        missing = sorted({str(old.get(i)) for i in used if old.get(i) not in new})
        if missing:
            raise Refused(f"the new {self.new.app} has no {what} named {', '.join(missing)}: make it, then run "
                          f"this again")
        return {i: new[old[i]] for i in used}

    def warnings(self):
        """What could undo the move or change what's fetched, said in the plan (nothing stops for it):
        the old instance's import lists that add titles (and Radarr's monitored collections holding a
        moved movie), and quality profiles of the same name that differ."""
        out = []
        try:
            lists = [x for x in self.old.get("/importlist") or [] if x.get("enabled", True)
                     and (x.get("enableAutomaticAdd") or x.get("enableAuto"))]
        except AppError:
            lists = []
        if lists:
            names = ", ".join(x.get("name") or "?" for x in lists)
            out.append(f"the old {self.old.app} has import lists that add titles ({names}): "
                       f"they could add a moved title back there")
        if not self.tv:
            try:
                moved = {t.get("tmdbId") for t in self.titles}
                cols = [c for c in self.old.get("/collection") or [] if c.get("monitored")
                        and (not c.get("movies") or moved & {m.get("tmdbId") for m in c.get("movies") or []})]
            except AppError:
                cols = []
            if cols:
                names = ", ".join(c.get("title") or "?" for c in cols)
                out.append(f"the old Radarr has monitored collections ({names}) "
                           f"that could add a moved movie back there")
        old = {p.get("name"): p for p in self.old.get("/qualityprofile") or []}
        new = {p.get("name"): p for p in self.new.get("/qualityprofile") or []}
        used = {p.get("name") for p in old.values() if p.get("id") in self.profiles}
        for name in sorted(n for n in used if n in new and profile_shape(old[n]) != profile_shape(new[n])):
            out.append(f"the quality profile {name} differs between the old and the new {self.new.app} (allowed "
                       f"qualities, cutoff, upgrades or custom format scores): the new one decides what's fetched")
        return out

    def tag_ids(self, labels):
        """New tag ids for `labels` (by label; a missing one is made, with --apply)."""
        if self.new_tags is None:
            self.new_tags = {t.get("label"): t["id"] for t in self.new.get("/tag") or []}
        ids = []
        for label in labels:
            if label not in self.new_tags:
                if not self.apply:
                    self.new_tags[label] = f"(new tag {label})"
                    continue
                self.new_tags[label] = self.new.call("POST", "/tag", body={"label": label})["id"]
            if isinstance(self.new_tags[label], int):
                ids.append(self.new_tags[label])
        return ids

    def episodes(self, api, sid):
        return api.get("/episode", seriesId=sid) or []

    def body(self, t, tag_labels):
        """What the new instance is told about title `t`: at the same path, under its root folder,
        unmonitored (the series or movie itself, and every season), no search."""
        common = {k: t[k] for k in ("title", "titleSlug", "year", "images") if k in t}
        common.update({self.key: t[self.key], "path": t["path"], "rootFolderPath": self.root(t).rstrip("/"),
                       "qualityProfileId": self.profiles[t["qualityProfileId"]], "tags": self.tag_ids(tag_labels),
                       "monitored": False})
        if self.tv:
            common.update({k: t[k] for k in ("seriesType", "seasonFolder", "monitorNewItems") if k in t})
            if self.languages is not None and t.get("languageProfileId") is not None:
                common["languageProfileId"] = self.languages[t["languageProfileId"]]
            common.update(seasons=[{"seasonNumber": x["seasonNumber"], "monitored": False}
                                   for x in t.get("seasons") or []],
                          addOptions={"monitor": "none", "searchForMissingEpisodes": False,
                                      "searchForCutoffUnmetEpisodes": False})
        else:
            common.update(minimumAvailability=t.get("minimumAvailability"),
                          addOptions={"searchForMovie": False, "monitor": "none"})
        return common

    def move(self, t, old_labels):
        """move_title(), with the title in progress known (self.current) while it runs: a stop out of
        it leaves it set, for the stop's message."""
        self.current = {"what": f"{self.kind} {t.get('title')}", "copy": None}
        done = self.move_title(t, old_labels)
        self.current = None
        return done

    def move_title(self, t, old_labels):
        """Title `t`'s steps (the module docstring's 1 to 8). Returns the new id once it's removed from
        the old instance; None when it isn't (a dry run, or a step that failed: reported)."""
        what = f"{self.kind} {t.get('title')} ({t['path']})"
        labels = [old_labels.get(i, str(i)) for i in t.get("tags") or []]
        mine = next((x for x in self.new.get(f"/{self.kind}") or [] if x.get(self.key) == t.get(self.key)), None)
        if mine is not None and (mine.get("path") or "").rstrip("/") != t["path"].rstrip("/"):
            return self.fail(t, "2 (the new instance)", f"the new {self.new.app} has it already, at {mine.get('path')}",
                             f"remove that copy in the new {self.new.app} (without its files), or move it to "
                             f"{t['path']}, then run this again", "its copy elsewhere is as it was")
        if not self.apply:
            self.say(f"  {what}: " + (f"in the new {self.new.app} already (id {mine['id']}): would be checked, its "
                                      f"monitoring copied" if mine else
                                      f"would be added to the new {self.new.app} (profile {self.profile_name(t)}, tags "
                                      f"{', '.join(labels) or 'none'}, unmonitored, no search), checked, its "
                                      f"monitoring copied") + f", then removed from the old {self.old.app}")
            return None
        step, copy = "1 (rescan in the old instance)", "there's no copy in the new one" if mine is None else \
            "its copy in the new one is as it was"
        try:
            # (a rescan, so what it knows matches the disk; never a refresh here: in the old instance a
            # refresh that adds a monitored episode makes it search for it, and the grab could land in its
            # queue after step 6's look)
            self.old.run_command({"name": "RescanSeries" if self.tv else "RescanMovie", self.idkey: t["id"]},
                                 self.timeout)
            t = self.old.get(f"/{self.kind}/{t['id']}")   # (as the rescan left it: a file gone unmonitors it)
            step = "2 (the new instance)"
            if mine is None:
                self.say(f"  add {what} to the new {self.new.app}: profile {self.profile_name(t)}, tags "
                         f"{', '.join(labels) or 'none'}, unmonitored, no search")
                mine = self.new.call("POST", f"/{self.kind}", body=self.body(t, labels))
                copy = "its copy in the new one is unmonitored"
                refresh = ("RefreshSeries", "RescanSeries") if self.tv else ("RefreshMovie", "RescanMovie")
                self.new.wait_idle(refresh, self.idkey, mine["id"], self.timeout)
            else:
                self.say(f"  {what} is in the new {self.new.app} already (id {mine['id']}): using it")
                if mine.get("monitored"):      # (unmonitored until it's checked: step 7)
                    self.set_flag(mine["id"], False)
                copy = "its copy in the new one is unmonitored"
                if self.tv and not self.episodes(self.new, mine["id"]):   # (unmonitored by now: no search)
                    self.new.run_command({"name": "RefreshSeries", "seriesId": mine["id"]}, self.timeout)
            nid = mine["id"]
            self.new.run_command({"name": "RescanSeries" if self.tv else "RescanMovie", self.idkey: nid},
                                 self.timeout)
            step = "3 (its files and episodes)"
            again = (f"Refresh & Scan it in the old {self.old.app} and in the new one, then run this again (if the "
                     f"old {self.old.app} then fetches {'a new episode' if self.tv else 'it'}, wait for that download "
                     f"first)")
            why = self.files_differ(t, nid)
            if why:
                why, todo = why if isinstance(why, tuple) else (why, again)
                return self.fail(t, step, why, todo, copy)
            why = self.episodes_missing(t, nid) if self.tv else None
            if why:
                return self.fail(t, step, why, again, copy)
            step = "4 (its monitoring)"
            if self.tv:
                self.sync_series(t, nid)
                why = self.monitoring_differs(t, nid)
                if why:
                    return self.fail(t, step, why, "look at its monitoring in both, then run this again", copy)
            if self.tv:                    # (windarr's records are about series only)
                step = "5 (windarr's records)"
                new_state, done = rekey_title(self.state["st"], self.user, t["id"], nid, self.episode_map(t, nid))
                if done:
                    self.save(new_state)
                    self.state["st"] = new_state   # (in one go: a stop before this leaves it as it was)
                for line in done:
                    self.say(f"  windarr's record: {line}")
            step = "6 (the old instance's queue)"
            if t["id"] in self.queued():
                return self.fail(t, step, "something of it is in the old instance's queue now",
                                 "wait for it, or remove it, then run this again", copy)
            step = "7 (the new copy's own monitored flag)"
            if t.get("monitored"):
                try:
                    self.set_flag(nid, True)
                except (AppError, Unreachable):   # (an error answer, or none, may have taken effect: put
                    copy = self.flag_back(t, nid)   # back, said as it ends)
                    if self.current:
                        self.current["copy"] = copy
                    raise
                copy = "its copy in the new one is MONITORED"
            step = "8 (removed from the old instance)"
            try:
                self.remove(t)
            except AppError as e:
                left = self.gone(t)
                if left:                   # (an error answer, but it did go: moved)
                    self.say(f"  ({self.old.app} answered an error removing it, but it's gone: moved)")
                elif left is None:         # (can't tell: the copy stays as it is, the title not done)
                    self.failed.append((t, str(e)))
                    self.say(f"  NOT done: {self.kind} {t.get('title')}, at step {step}: {e}, and whether it left the "
                             f"old {self.old.app} can't be told (reading it back failed too). {copy[0].upper()}"
                             f"{copy[1:]}. Look in the old {self.old.app}: if it's still there, run this again (its "
                             f"copy is unmonitored first, then it finishes); if it's gone, nothing more is needed "
                             f"for this title")
                    return None
                else:                      # (not both monitored: the copy's flag goes back, if it can)
                    if t.get("monitored"):
                        copy = self.flag_back(t, nid)
                    return self.fail(t, step, str(e), "run this again once that's sorted out", copy)
        except AppError as e:
            return self.fail(t, step, str(e), "run this again once that's sorted out", copy)
        self.moved.append((t, nid))
        self.say(f"  moved {what}: new id {nid}, removed from the old {self.old.app} (its files stay)")
        return nid

    def leftovers(self):
        """The new instance's queue, once USER's titles are in it: finished downloads the old instance
        imported long ago (still seeding in a client whose folder the new one watches) show up there
        for good, each "downloading" with a warning ("wasn't grabbed by Sonarr"). For windarr they're
        downloads in progress, and their torrents are never removed. With --apply: the new instance
        refreshes its downloads (waited for), then each such download is removed from its queue
        only, never from the client, never blocklisted (Sonarr then ignores it: it stays out after a
        restart): every record of it complete (status completed, nothing left to fetch), of a title
        the new instance has, for an episode with a file there (or the movie with its file), none in
        a state where an import is due or blocked, and the new instance's history has no grab of it
        (one it grabbed itself, an upgrade a warning keeps from importing, is the user's to import).
        One DELETE per download: Sonarr ignores the whole download (all its records) at once. Any
        other finished download of a title there is listed, left alone (self.queue_left counts
        them). A dry run counts what the queue shows now."""
        titles = {t["id"]: t for t in self.new.get(f"/{self.kind}") or []}
        if not any(under(t.get("path"), self.vol) for t in titles.values()):
            return
        if self.apply:
            self.new.run_command({"name": "RefreshMonitoredDownloads"}, self.timeout)
        unknown = "includeUnknownSeriesItems" if self.tv else "includeUnknownMovieItems"
        recs = (self.new.get("/queue", pageSize=5000, **{unknown: "true"}) or {}).get("records") or []
        groups = {}
        for r in recs:
            groups.setdefault(r.get("downloadId") or f"record {r.get('id')}", []).append(r)
        eps = {}

        def has_file(r):
            t = titles.get(r.get(self.idkey))
            if not self.tv:
                return bool(t.get("hasFile"))
            if t["id"] not in eps:
                eps[t["id"]] = {e["id"]: e for e in self.episodes(self.new, t["id"])}
            return bool((eps[t["id"]].get(r.get("episodeId")) or {}).get("hasFile"))

        def grabbed(dl):
            hist = (self.new.get("/history", downloadId=dl, pageSize=50) or {}).get("records") or []
            return any(str(h.get("eventType") or "").lower() == "grabbed" and h.get("downloadId", dl) == dl
                       for h in hist)
        due = ("importpending", "importing", "importblocked", "failedpending", "failed", "imported")
        aside, left = [], []           # (records of one download) / (records, why it's left)
        for dl, rs in groups.items():
            if not all(r.get(self.idkey) in titles and r.get("sizeleft") == 0 for r in rs):
                continue               # (still going, or not of a title here: not ours to judge)
            state = next((r.get("trackedDownloadState") for r in rs
                          if str(r.get("trackedDownloadState") or "").lower() in due), None)
            status = next((r.get("status") for r in rs if str(r.get("status") or "").lower() != "completed"), None)
            if state or status:
                left.append((rs, str(state or status)))
            elif not all(has_file(r) for r in rs):
                left.append((rs, "an episode of it has no file" if self.tv else "the movie has no file"))
            elif not rs[0].get("downloadId"):
                left.append((rs, "no download id"))
            elif grabbed(dl):
                left.append((rs, f"grabbed by the new {self.new.app} itself"))
            else:
                aside.append(rs)
        for rs, why in left:
            msgs = "; ".join(dict.fromkeys(m for r in rs for x in r.get("statusMessages") or []
                                           for m in x.get("messages") or []))
            self.say(f"  left in the new {self.new.app}'s queue: {rs[0].get('title')} ({why}"
                     f"{': ' + msgs[:200] if msgs else ''})")
        self.queue_left = len(left)
        if not aside:
            return
        if not self.apply:
            self.say(f"  would set aside {len(aside)} finished download(s) in the new {self.new.app}'s queue, as it "
                     f"shows them now: already imported by the old instance")
            return
        done = 0
        for rs in aside:
            try:
                self.new.call("DELETE", f"/queue/{rs[0]['id']}", {"removeFromClient": "false", "blocklist": "false",
                                                                  "skipRedownload": "true"})
                done += 1
            except AppError as e:
                self.queue_errors += 1
                self.say(f"  NOT set aside: {rs[0].get('title')} in the new {self.new.app}'s queue: {e}; run this "
                         f"again")
        if done:
            self.say(f"  set aside {done} finished download(s) in the new {self.new.app}'s queue: already imported by "
                     f"the old instance; they keep seeding, and windarr removes them once their files are watched and "
                     f"deleted")

    def copy_unmonitored(self, t):
        """A title refused for the old queue: its copy in the new instance at the same path (a run
        stopped after its step 7) gets its own flag put back to unmonitored. Says how it ends ('': no
        copy there)."""
        try:
            mine = next((x for x in self.new.get(f"/{self.kind}") or [] if x.get(self.key) == t.get(self.key)
                         and (x.get("path") or "").rstrip("/") == t["path"].rstrip("/")), None)
        except AppError as e:
            return f" (its copy in the new {self.new.app}, if any, can't be looked at: {e})"
        if mine is None:
            return ""
        if not mine.get("monitored"):
            return f" (its copy in the new {self.new.app} is unmonitored)"
        return f" ({self.flag_back(t, mine['id']).replace('the new one', f'the new {self.new.app}')})"

    def gone(self, t):
        """Did title `t` leave the old instance? Read back up to three times, a moment apart: True (404),
        False (it's there), None (can't tell: every read answered another error, or nothing)."""
        for n in range(3):
            if n:
                time.sleep(POLL)
            try:
                self.old.get(f"/{self.kind}/{t['id']}")
                return False
            except AppError as e:
                if e.status == 404 or "HTTP 404" in str(e):
                    return True
            except Unreachable:
                pass
        return None

    def flag_back(self, t, nid):
        """The new copy's own flag put back to unmonitored, as far as it can be (after an error answer
        that may have taken effect). Says what it ends as, and what to do when that failed too."""
        try:
            mon = (self.new.get(f"/{self.kind}/{nid}") or {}).get("monitored")
        except (AppError, Unreachable):
            mon = None
        if mon is False:
            return "its copy in the new one is unmonitored"
        try:
            self.set_flag(nid, False)
            return "its copy in the new one is unmonitored again"
        except (AppError, Unreachable):
            now = "MONITORED" if mon else "in a state that can't be read"
            return (f"its copy in the new one is {now}: unmonitor it there by hand ({self.new.app}, {t.get('title')}), "
                    f"or both fetch it")

    def set_flag(self, nid, value):
        """The new copy's own monitored flag (the series' or movie's)."""
        full = self.new.get(f"/{self.kind}/{nid}")
        full["monitored"] = value
        self.new.call("PUT", f"/{self.kind}/{nid}", body=full)

    def fail(self, t, step, why, todo, copy):
        self.failed.append((t, why))
        self.say(f"  NOT moved: {self.kind} {t.get('title')}, at step {step}: {why}. It stays in the old "
                 f"{self.old.app} ({copy}); {todo}")
        return None

    def episodes_missing(self, t, nid):
        """Why the new copy lacks episodes that matter (None: it doesn't): ones the old instance has
        monitored, with a file, held back by windarr (deferred, paused_upgrades), or in its dropped
        record. (A refresh that made nothing would otherwise verify: what's compared is what both know.)"""
        st = self.state["st"]
        held = set(st.get("deferred") or []) | set(st.get("paused_upgrades") or [])
        rec = (st.get("dropped") or {}).get(str(t["id"]))
        if isinstance(rec, dict) and rec.get("user") == self.user:
            held |= set(rec.get("eps") or []) | set(rec.get("wanted") or [])
        new = {(e["seasonNumber"], e["episodeNumber"]) for e in self.episodes(self.new, nid)}
        lack = sorted((e["seasonNumber"], e["episodeNumber"]) for e in self.episodes(self.old, t["id"])
                      if (e["seasonNumber"], e["episodeNumber"]) not in new
                      and (e.get("monitored") or e.get("hasFile") or e["id"] in held))
        if not lack:
            return None
        return (f"the new {self.new.app} doesn't know {len(lack)} episode(s) that matter: "
                + ", ".join(f"S{a:02d}E{b:02d}" for a, b in lack[:10]) + (" ..." if len(lack) > 10 else ""))

    def profile_name(self, t):
        return next((p.get("name") for p in self.new.get("/qualityprofile") or []
                     if p["id"] == self.profiles.get(t.get("qualityProfileId"))), "?")

    def files_differ(self, t, nid):
        """Why the new copy's files don't match the old one's (None: they do): the same episodes
        (by season and episode number) have a file, or the movie has its file, in both."""
        if not self.tv:
            old, new = self.old.get(f"/movie/{t['id']}") or {}, self.new.get(f"/movie/{nid}") or {}
            if bool(old.get("hasFile")) != bool(new.get("hasFile")):
                return f"the new instance {'found no' if old.get('hasFile') else 'found a'} file for it"
            return None
        have = lambda api, sid: {(e["seasonNumber"], e["episodeNumber"]) for e in self.episodes(api, sid)
                                 if e.get("hasFile")}
        old, new = have(self.old, t["id"]), have(self.new, nid)
        if old == new:
            return None
        known = {(e["seasonNumber"], e["episodeNumber"]) for e in self.episodes(self.old, t["id"])} \
            & {(e["seasonNumber"], e["episodeNumber"]) for e in self.episodes(self.new, nid)}
        diff = sorted(old ^ new)
        listed = lambda keys: ", ".join(f"S{s:02d}E{e:02d} ({'the old' if (s, e) in old else 'the new'} one only)"
                                        for s, e in keys[:10]) + (" ..." if len(keys) > 10 else "")
        if all(k in known for k in diff) and old - new and new - old:
            # (both know them, and each has a file the other has elsewhere: one linked to another episode)
            return (f"the episodes with a file differ, though both know them: {listed(diff)}: a file sits under "
                    f"another episode in one of them", f"in the new {self.new.app}, set that file's episode as the "
                    f"old one has it (the series' page, Manage Episodes), then run this again")
        return f"the episodes with a file differ: {listed(diff)}"

    def sync_series(self, t, nid):
        """Monitoring as in the old instance, the series itself still unmonitored: the season flags
        first, then the episodes by (season, episode) number, read again after that (Sonarr sets every
        episode of a season whose flag a series update changes). Only what the old instance knows: a
        season only the new one knows is monitored when the series monitors new seasons (as Sonarr
        does with one it learns of), an episode only the new one knows keeps what its season's flag
        gave it. (PUTs only: no search.)"""
        full = self.new.get(f"/series/{nid}")
        flags = {x["seasonNumber"]: x.get("monitored") for x in t.get("seasons") or []}
        for x in full.get("seasons") or []:
            n = x["seasonNumber"]
            x["monitored"] = bool(flags[n]) if n in flags else t.get("monitorNewItems") == "all"
        full["monitored"] = False
        self.new.call("PUT", f"/series/{nid}", body=full)
        old = {(e["seasonNumber"], e["episodeNumber"]): e.get("monitored") for e in self.episodes(self.old, t["id"])}
        new = {(e["seasonNumber"], e["episodeNumber"]): e for e in self.episodes(self.new, nid)}
        for value in (True, False):
            ids = [e["id"] for k, e in new.items() if k in old
                   and bool(old[k]) is value and bool(e.get("monitored")) is not value]
            if ids:
                self.new.call("PUT", "/episode/monitor", body={"episodeIds": ids, "monitored": value})

    def monitoring_differs(self, t, nid):
        """Why the monitoring doesn't match over the episodes both instances know (None: it does);
        says how many the new one knows besides."""
        old = {(e["seasonNumber"], e["episodeNumber"]): bool(e.get("monitored"))
               for e in self.episodes(self.old, t["id"])}
        new = {(e["seasonNumber"], e["episodeNumber"]): bool(e.get("monitored")) for e in self.episodes(self.new, nid)}
        extra = len(set(new) - set(old))
        if extra:
            self.say(f"  ({extra} episode(s) of it only the new {self.new.app} knows: as it set them)")
        diff = sorted(k for k in set(old) & set(new) if old[k] != new[k])
        if diff:
            return "monitored differently: " + ", ".join(f"S{s:02d}E{e:02d}" for s, e in diff[:10])
        flags = {x["seasonNumber"]: bool(x.get("monitored")) for x in t.get("seasons") or []}
        seasons = [x["seasonNumber"] for x in (self.new.get(f"/series/{nid}") or {}).get("seasons") or []
                   if x["seasonNumber"] in flags and bool(x.get("monitored")) != flags[x["seasonNumber"]]]
        if seasons:
            return "season flags differ: " + ", ".join(f"S{n:02d}" for n in seasons)
        return None

    def episode_map(self, t, nid):
        """old episode id -> new episode id, by season and episode number."""
        by_num = {(e["seasonNumber"], e["episodeNumber"]): e["id"] for e in self.episodes(self.new, nid)}
        return {e["id"]: by_num[(e["seasonNumber"], e["episodeNumber"])] for e in self.episodes(self.old, t["id"])
                if (e["seasonNumber"], e["episodeNumber"]) in by_num}

    def remove(self, t):
        params = {"deleteFiles": "false", "addImportListExclusion": "false"} if self.tv else \
            {"deleteFiles": "false", "addImportExclusion": "false"}
        self.old.call("DELETE", f"/{self.kind}/{t['id']}", params)


def profile_shape(p):
    """What a quality profile decides, by name (ids differ per instance): upgrades, the cutoff, the
    allowed qualities, the custom format scores."""
    def allowed(items):
        out = set()
        for x in items or []:
            if x.get("items"):
                out |= allowed(x["items"]) if x.get("allowed") else set()
            elif x.get("allowed"):
                out.add((x.get("quality") or {}).get("name") or x.get("name"))
        return out
    names = {x.get("id"): (x.get("quality") or {}).get("name") or x.get("name") for x in p.get("items") or []}
    for x in p.get("items") or []:
        for y in x.get("items") or []:
            names[(y.get("quality") or {}).get("id")] = (y.get("quality") or {}).get("name")
        if x.get("quality"):
            names[x["quality"].get("id")] = x["quality"].get("name")
    # (a custom format at score 0 counts for nothing: one side's leftover format at 0 is no difference)
    scores = {f.get("name"): f.get("score") for f in p.get("formatItems") or [] if f.get("name") and f.get("score")}
    return (bool(p.get("upgradeAllowed")), names.get(p.get("cutoff"), p.get("cutoff")),
            sorted(allowed(p.get("items"))), sorted(scores.items()))


def rekey_title(st, user, old_id, new_id, eps):
    """windarr's records of one moved series to state["users"][USER], under the new instance's ids:
    following and dropped (USER's 0.6 entries under its old id: their old "user" field dropped;
    dropped's eps and wanted mapped by `eps`: old episode id -> new), and the episodes windarr held
    back (deferred, paused_upgrades: its episodes' ids, mapped). Other users' entries stay where they
    are. Built on a copy: returns (the new state, what moved), and `st` is left as it is, so a stop
    in the middle changes nothing."""
    st = json.loads(json.dumps(st))
    done = []
    mine = lambda key, empty: st.setdefault("users", {}).setdefault(user, {}).setdefault(key, empty)
    for key in ("following", "dropped"):
        v = (st.get(key) or {}).get(str(old_id))
        if not isinstance(v, dict) or v.get("user") != user:
            continue
        v = {k: x for k, x in st[key].pop(str(old_id)).items() if k != "user"}
        for f in ("eps", "wanted"):
            if f in v:
                v[f] = sorted(eps[i] for i in v[f] if i in eps)
        mine(key, {})[str(new_id)] = v
        done.append(f"{key} {old_id} -> {new_id}")
    for key in ("deferred", "paused_upgrades"):
        held = [i for i in st.get(key) or [] if i in eps]
        if held:
            st[key] = [i for i in st[key] if i not in eps]
            mine(key, []).extend(sorted(eps[i] for i in held if eps[i] not in mine(key, [])))
            done.append(f"{key}: {len(held)} episode(s), still held back, under their new ids")
    return st, done


def busy(splits):
    """For a stop: the title that was being moved, and what its copy may be."""
    cur = next((s.current for s in splits if s.current), None)
    if cur is None:
        return ""
    if cur.get("copy") and "MONITORED" not in cur["copy"]:
        return f". {cur['what']} was being moved: {cur['copy']}; run this again now"
    return (f". {cur['what']} was being moved: its copy in the new instance may be MONITORED (as the old one may "
            f"be: both would fetch it): run this again now, which unmonitors the copy first, then finishes")


def records_left(st, args, vol, split, say):
    """windarr's records of USER's series still at the state's top level (following, dropped), sorted
    by what the old Sonarr says of their series: one of this run's titles (its own line covers it);
    not in the old Sonarr (a note: windarr --migrate-state drops it); in it, but not under USER's
    space (left, unless --leave-records: a note). No Sonarr given: all of them are left. Says each;
    returns how many are left."""
    recs = {}
    for key in ("following", "dropped"):
        for k, v in (st.get(key) or {}).items():
            if isinstance(v, dict) and v.get("user") == args.user:
                recs.setdefault(k, v.get("title"))
    if not recs:
        return 0
    if split is None:
        names = sorted(str(n or f"series {k}") for k, n in recs.items())
        say(f"NOT done: windarr has records of {args.user}'s series ({', '.join(names[:10])}"
            f"{' ...' if len(names) > 10 else ''}), and no Sonarr was given: run this with --old-sonarr/--new-sonarr "
            f"as well before windarr --migrate-state")
        return 1
    left = 0
    gone = sorted(str(n or f"series {k}") for k, n in recs.items()
                  if (int(k) if str(k).isdigit() else None) not in split.listed)
    if gone and not split.ids and not args.leave_records:
        # (none of USER's series in the old Sonarr, and records of theirs for series it doesn't have:
        # the wrong instance, or the wrong space, as likely as records out of date)
        say(f"  NOT done: the old Sonarr has none of {args.user}'s series (none under {vol}), and windarr has records "
            f"of theirs for series it doesn't have ({', '.join(gone[:10])}{' ...' if len(gone) > 10 else ''}). "
            f"Either --old-sonarr isn't the shared Sonarr, or --volume isn't {args.user}'s space as Sonarr spells "
            f"it: run this again with the right one. Or those records are out of date: then run again with "
            f"--leave-records (windarr --migrate-state drops them)")
        left += 1
        gone = None
    for k, name in sorted(recs.items()):
        sid = int(k) if str(k).isdigit() else None
        if sid in split.ids:
            continue                   # (said with its title, counted there)
        t = split.listed.get(sid)
        if t is None and gone is None:
            continue                   # (said above, at once)
        if t is None:
            say(f"  note: windarr's record of {args.user}'s {name or f'series {k}'} is for a series the old Sonarr "
                f"doesn't have (id {k}): its record stays behind; windarr --migrate-state drops it")
        elif args.leave_records:
            say(f"  note: windarr's record of {args.user}'s series {t.get('title')} ({t.get('path')}, not under "
                f"{vol}) stays behind (--leave-records); windarr --migrate-state drops it")
        else:
            left += 1
            say(f"  NOT moved: windarr has a record of {args.user}'s for series {t.get('title')}, at {t.get('path')}, "
                f"not under {vol}: if that path is {args.user}'s space, give --volume as Sonarr has it; if the show "
                f"isn't {args.user}'s any more, run again with --leave-records")
    return left


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("user", metavar="USER")
    for role in ("old", "new"):
        for app in ("sonarr", "radarr"):
            ap.add_argument(f"--{role}-{app}", metavar="DIR", help=f"the {role} {app.capitalize()}'s data folder")
    ap.add_argument("--config", default=os.environ.get("WINDARR_CONFIG")
                    or os.path.join(HOME, ".config/windarr/config.toml"),
                    help="windarr's config, for [users.USER] volume or folder (default: $WINDARR_CONFIG, else "
                         "~/.config/windarr/config.toml)")
    ap.add_argument("--volume", metavar="PATH", help="USER's volume or folder (instead of the config's)")
    ap.add_argument("--state", default=os.path.join(HOME, ".local/state/windarr/state.json"),
                    help="windarr's state (0.6's, not migrated yet; default ~/.local/state/windarr/state.json)")
    ap.add_argument("--apply", action="store_true", help="do it (without: a dry run that only reads)")
    ap.add_argument("--leave-records", action="store_true",
                    help="leave behind windarr's records of USER's series that aren't found in USER's space "
                         "(outside it, or not in the old Sonarr at all); windarr --migrate-state drops them")
    ap.add_argument("--timeout", type=float, default=600,
                    help="seconds to wait for one title's scan (default 600)")
    args = ap.parse_args(argv)
    for app in ("sonarr", "radarr"):
        if bool(getattr(args, f"old_{app}")) != bool(getattr(args, f"new_{app}")):
            ap.error(f"--old-{app} and --new-{app} go together")
    if not (args.old_sonarr or args.old_radarr):
        ap.error("give --old-sonarr/--new-sonarr, --old-radarr/--new-radarr, or both")
    say = print
    state_path = os.path.expanduser(args.state)
    lock = None
    try:
        vol, mounted = user_volume(args)
        if not dir_exists(vol) or not dir_entries(vol):
            raise Refused(f"{vol} ({args.user}'s space) is missing or empty: is the drive mounted?")
        if mounted and not is_mount(vol.rstrip("/") or "/"):
            raise Refused(f"{vol} ({args.user}'s volume in windarr's config) isn't mounted: a folder of that name is "
                          f"there, but not the volume")
        lock = take_lock(state_path)
        state = {"st": read_state(state_path, args.user)}
        backups = []

        def save(st):
            """The state file, written whole; before the run's first write, a copy of it as it was."""
            if not args.apply:
                return
            if not backups:
                backups.append(backup(state_path, ".before-split"))
                say(f"  (the state as it was before this run: {backups[0]})")
            write_state(state_path, st)
        splits = []
        for app in ("Sonarr", "Radarr"):
            old_dir, new_dir = getattr(args, f"old_{app.lower()}"), getattr(args, f"new_{app.lower()}")
            if old_dir:
                splits.append(Split(Arr(app, old_dir, "old"), Arr(app, new_dir, "new"), args.user, vol, state,
                                    args.apply, args.timeout, say, save))
        for s in splits:
            s.check()
        warnings = [w for s in splits for w in s.warnings()]
    except (Refused, Unreachable, AppError) as e:
        print(f"refused, nothing changed: {e}")
        if lock is not None:
            lock.close()
        return 2
    say(f"{'' if args.apply else '[dry run] '}moving {args.user}'s titles (stored under {vol})")
    stopped = None

    def stop(signum, frame):
        raise Stopped(signal.Signals(signum).name)
    handlers = {sig: signal.signal(sig, stop) for sig in (signal.SIGTERM, signal.SIGHUP)}
    try:
        for w in warnings:
            say(f"  warning: {w}")
        for s in splits:
            say(f"{s.old.app}: {len(s.titles)} {s.kind} title(s) of {args.user}'s to move"
                + (f", {len(s.refused)} refused" if s.refused else ""))
            for t, why in s.refused:
                extra = s.copy_unmonitored(t) if args.apply and t["id"] in s.queued_ids else ""
                say(f"  NOT moved: {s.kind} {t.get('title')} ({t['path']}): {why}{extra}")
            try:
                old_labels = {t["id"]: t.get("label") for t in s.old.get("/tag") or []}
            except AppError as e:      # (none of this app's titles can be moved right: none is)
                for t in s.titles:
                    s.fail(t, "2 (the new instance)", f"the old {s.old.app}'s tags can't be read: {e}",
                           "run this again once it answers")
                continue
            for t in s.titles:
                s.move(t, old_labels)
        for s in splits:               # (also when nothing moved this run: leftovers of an earlier one)
            try:
                s.leftovers()
            except AppError as e:
                s.queue_errors += 1
                say(f"  the new {s.new.app}'s queue can't be looked at for finished downloads: {e}; run this again")
    except Unreachable as e:
        stopped = e
        say(f"stopped: {e}. What was done so far is kept; run this again once it answers" + busy(splits))
    except OSError as e:               # (the state can't be written: disk full, a read-only folder)
        stopped = e
        say(f"stopped: windarr's state can't be written ({e}). The title being moved stays in the old instance; "
            f"what was done before is kept; run this again once it can" + busy(splits))
    except (KeyboardInterrupt, Stopped) as e:
        stopped = e
        say(f"stopped ({e.args[0] if e.args else 'Ctrl-C'}). What was done so far is kept; run this again"
            + busy(splits))
    finally:                           # (also on a bug: the lock let go; the state was written at each title's step 5)
        for sig, h in handlers.items():
            signal.signal(sig, h)
        if lock is not None:
            lock.close()
    left = sum(len(s.failed) + len(s.refused) + s.queue_errors for s in splits)
    moved = sum(len(s.moved) for s in splits)
    if not stopped:
        left += records_left(state["st"], args, vol, next((s for s in splits if s.tv), None), say)
    qleft = sum(s.queue_left for s in splits)
    # (downloads listed as left in a new queue: information, the titles' result stays as it is)
    look = (f" {qleft} finished download(s) {'would be ' if not args.apply else ''}left in the new instances' "
            f"queues (listed above) are for you to look at there: one that's an old import still seeding, remove it "
            f"from the queue WITHOUT removing it from the client, and without blocklisting." if qleft else "")
    if not args.apply:
        say("dry run: nothing was changed (run with --apply to do it)"
            + (f"; {left} would be left (see above)" if left else "") + ("." + look if look else ""))
    elif stopped or left:
        say(f"NOT done: {moved} title(s) moved, " + (f"{left} left (see above)" if left else "stopped before the end")
            + ". Run this again once that's sorted out. Do NOT run windarr --migrate-state until a run of this "
              "script ends with nothing left, for every user: it drops the other users' records that are still "
              "in the state." + look)
    else:
        say(f"done: {moved} title(s) moved, " + ("no title left." + look if qleft else "nothing left.")
            + " Next: run this for the next user. Once every user's run ended with no title left: go on with the "
              "README's migration steps (Seerr, the config, then windarr --migrate-state KEEPER, who keeps the old "
              "instances)")
    return 1 if (left or stopped) else 0


if __name__ == "__main__":
    sys.exit(main())

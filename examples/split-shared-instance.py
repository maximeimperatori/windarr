#!/usr/bin/env python3
"""Move one user's titles from windarr 0.6's shared Sonarr/Radarr to their own new instances.

For windarr 0.7 each user has their own Sonarr and Radarr. One user keeps the old (shared) ones;
for every other user, run this once: it moves the series and movies stored in that user's space
from the old instance to their new, empty one, through the apps' APIs. No file moves on disk: the
new instance is told about each title at the path where it already is, and finds its files there.

  python3 examples/split-shared-instance.py USER
      --old-sonarr DIR --new-sonarr DIR    each instance's data folder; its config.xml gives the port,
      --old-radarr DIR --new-radarr DIR    URL base and API key (the app runs on this machine)
      [--config ~/.config/windarr/config.toml]       [users.USER] volume: titles stored under it are USER's
      [--volume PATH]                                 instead of reading it from the config
      [--state ~/.local/state/windarr/state.json]    windarr's state (0.6's, not migrated yet)
      [--apply]                                       without it: a dry run that only reads, and prints the plan
      [--timeout SECONDS]                             how long to wait for one title's scan (default 600)

Either pair (Sonarr or Radarr) may be left out. What it does:
  0. Checks first, and changes nothing if one fails: every instance answers; old and new are two
     instances of the same app; windarr isn't running (it takes windarr's lock, <state>.lock, and
     holds it to the end); the state file is windarr's; every root folder and quality profile
     (and Sonarr v3 language profile) the titles use exists in the new instance, by name. A title
     with something in the old instance's queue isn't moved (the rest are): wait, or remove the
     download, and run this again.
  1. USER's titles: the old instance's series and movies stored under USER's volume or folder.
  2. In the old Sonarr, episodes of those series windarr had unmonitored (the state's deferred and
     paused_upgrades) are monitored again: monitoring means "wanted" again, and windarr's window
     holds them back again on its first run.
  3. Each title is added to the new instance at the same path, with the same settings (quality
     profile and tags by name; a missing tag is made, no-window included), nothing monitored and no
     search. It waits until the new instance has refreshed and scanned it (the refresh the add
     started, then a rescan of its own: GET /command until they're done), then copies monitoring
     over: episodes by season and episode number, the season flags, the title's own flag. It never
     starts a search.
  4. Verified (the new instance has as many episode files, or the movie's file, and the same
     monitored episodes) before anything is removed. One that doesn't verify stays in the old
     instance, is reported, and the script exits 1 at the end.
  5. windarr's records of USER's moved series (following, dropped: 0.6 entries for USER) go to
     state["users"][USER], under the new instance's ids. Everything else of theirs starts afresh in
     0.7 (the window defers and searches again, packs are planned again). Written once, at the end.
  6. The verified titles are removed from the old instance, never with their files
     (deleteFiles=false), and without an import list exclusion.
Run twice, it picks up where it stopped: a title already in the new instance is verified and
removed from the old one; one gone from the old instance is done. An app's error answer for one
title leaves it in the old instance (reported, exit 1); an instance that stops answering stops the
script, keeping what was done so far.

Then: run it for the next user; in Seerr run the "Sonarr Scan" and "Radarr Scan" jobs (Settings >
Jobs & Cache); then windarr --migrate-state KEEPER (the user who keeps the old instances).

Standard library only, Python 3.11 or newer; it doesn't import windarr."""

import argparse
import fcntl
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

# windarr 0.6's per-user records at the state's top level (windarr's state.USER_KEYS, kept in step
# by hand): the state is windarr's if it has one of them, or 0.7's "users"
LEGACY_KEYS = ("deferred", "paused_upgrades", "searched", "season_searched", "packs", "whole_seasons",
               "whole_migrated", "dropped", "forgiven", "following", "movie_lookup", "movie_searched",
               "movie_reserved", "prune_seen", "requests_done", "baseline_done", "ghosts", "ghosts_done",
               "deleted_since", "deleted_done", "blocked_since", "blocked_pushed", "fakes", "fakes_checked",
               "fakes_alerted", "linked_seen", "rescanned", "resumed", "warned", "manual_import", "regrab_pinged",
               "folder_markers", "stuck_leftovers")
POLL = 2.0                         # seconds between looks at an instance's commands
HOME = os.path.expanduser("~")


class Unreachable(Exception):
    """An instance stopped answering: the script stops (what was done so far is kept)."""


class AppError(Exception):
    """An instance answered with an error: the title it was about stays where it is."""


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
            raise AppError(f"{self.name} {method} {path}: HTTP {e.code} {e.read()[:200]!r}") from None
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
            status = (self.get(f"/command/{cmd['id']}") or {}).get("status")
            if status == "completed":
                return
            if status in ("failed", "aborted", "cancelled", "orphaned"):
                raise AppError(f"{self.name}: {body['name']} ended {status}")
            if time.time() > end:
                raise AppError(f"{self.name}: {body['name']} still running after {timeout} s")
            time.sleep(POLL)


def under(path, vol):
    """Is `path` inside `vol` (both compared with a trailing slash: /Volumes/A/ isn't /Volumes/A2/)?"""
    p = (path or "").rstrip("/") + "/"
    return p != vol and p.startswith(vol)


def user_volume(args):
    """USER's volume or folder, with a trailing slash: --volume, else [users.USER] in windarr's config."""
    if args.volume:
        return os.path.expanduser(args.volume).rstrip("/") + "/"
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
    return os.path.expanduser(vol).rstrip("/") + "/"


def read_state(path):
    """windarr's state: {} without one. 0.6's shape (records at the top level) or 0.7's ("users")."""
    try:
        with open(path) as f:
            st = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        raise Refused(f"can't read windarr's state {path}: {e}") from None
    if not isinstance(st, dict) or (st and not any(k in st for k in LEGACY_KEYS + ("users",))):
        raise Refused(f"{path} doesn't look like windarr's state (no records of 0.6's, no 'users')")
    return st


def write_state(path, st):
    """Written to a temp file, flushed, then put in place (like windarr's save_state)."""
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f, indent=1, sort_keys=True)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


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
    def __init__(self, old, new, user, vol, st, apply, timeout, out):
        self.old, self.new, self.user, self.vol, self.st = old, new, user, vol, st
        self.apply, self.timeout, self.say = apply, timeout, out
        self.tv = old.app == "Sonarr"
        self.kind, self.key = ("series", "tvdbId") if self.tv else ("movie", "tmdbId")
        self.moved, self.failed, self.refused = [], [], []   # (old title, new id) / (title, why) / (title, why)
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
        self.titles = [t for t in self.old.get(f"/{self.kind}") or [] if under(t.get("path"), self.vol)]
        new_roots = {(r.get("path") or "").rstrip("/") for r in self.new.get("/rootfolder") or []}
        missing = sorted({os.path.dirname(t["path"].rstrip("/")) for t in self.titles} - new_roots)
        if missing:
            raise Refused(f"the new {self.new.app} has no root folder {', '.join(missing)} (Settings > Media "
                          f"Management > Root Folders): add it, then run this again")
        self.profiles = self.by_name("/qualityprofile", "qualityProfileId", "quality profile")
        self.languages = self.by_name("/languageprofile", "languageProfileId", "language profile") \
            if self.tv and any("languageProfileId" in t for t in self.titles) else None
        queued = {q.get("seriesId" if self.tv else "movieId") for q in
                  (self.old.get("/queue", pageSize=5000) or {}).get("records") or []}
        for t in [t for t in self.titles if t["id"] in queued]:
            self.refused.append((t, "something of it is in the old instance's queue: wait for it, or remove it, "
                                    "and run this again"))
        self.titles = [t for t in self.titles if t["id"] not in queued]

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
        """What the new instance is told about title `t`: at the same path, no search; a series with
        nothing monitored (sync_series copies its monitoring after the scan), a movie with its flag."""
        common = {k: t[k] for k in ("title", "titleSlug", "year", "images") if k in t}
        common.update({self.key: t[self.key], "path": t["path"],
                       "rootFolderPath": os.path.dirname(t["path"].rstrip("/")),
                       "qualityProfileId": self.profiles[t["qualityProfileId"]], "tags": self.tag_ids(tag_labels)})
        if self.tv:
            common.update({k: t[k] for k in ("seriesType", "seasonFolder", "monitorNewItems") if k in t})
            if self.languages is not None and t.get("languageProfileId") is not None:
                common["languageProfileId"] = self.languages[t["languageProfileId"]]
            common.update(monitored=t.get("monitored", True),
                          seasons=[{"seasonNumber": x["seasonNumber"], "monitored": False}
                                   for x in t.get("seasons") or []],
                          addOptions={"monitor": "none", "searchForMissingEpisodes": False,
                                      "searchForCutoffUnmetEpisodes": False})
        else:
            common.update(monitored=t.get("monitored", True), minimumAvailability=t.get("minimumAvailability"),
                          addOptions={"searchForMovie": False,
                                      "monitor": "movieOnly" if t.get("monitored") else "none"})
        return common

    def move(self, t, old_labels):
        """Add (or find) title `t` in the new instance, wait for its scan, copy its monitoring, verify.
        Returns the new id when it verified, else None (reported)."""
        what = f"{self.kind} {t.get('title')} ({t['path']})"
        mine = next((x for x in self.new.get(f"/{self.kind}") or [] if x.get(self.key) == t.get(self.key)), None)
        labels = [old_labels.get(i, str(i)) for i in t.get("tags") or []]
        if mine is None:
            body = self.body(t, labels)
            flags = "nothing monitored until it's scanned, then monitoring as in the old one" if self.tv else \
                f"{'monitored' if t.get('monitored') else 'unmonitored'} as in the old one"
            self.say(f"  add {what} to the new {self.new.app}: profile "
                     f"{self.profile_name(t)}, tags {', '.join(labels) or 'none'}, {flags}, no search")
            if not self.apply:
                return None
            mine = self.new.call("POST", f"/{self.kind}", body=body)
        else:
            self.say(f"  {what} is in the new {self.new.app} already (id {mine['id']}): monitoring synced, checked")
            if not self.apply:
                return None
        nid = mine["id"]
        if self.tv:
            self.new.wait_idle(("RefreshSeries", "RescanSeries"), "seriesId", nid, self.timeout)
            self.new.run_command({"name": "RescanSeries", "seriesId": nid}, self.timeout)
            self.sync_series(t, nid)
        else:
            self.new.wait_idle(("RefreshMovie", "RescanMovie"), "movieId", nid, self.timeout)
            self.new.run_command({"name": "RescanMovie", "movieId": nid}, self.timeout)
            full = self.new.get(f"/movie/{nid}")
            if full.get("monitored") != t.get("monitored"):
                full["monitored"] = t.get("monitored")
                self.new.call("PUT", f"/movie/{nid}", body=full)
        why = self.verify(t, nid)
        if why:
            self.failed.append((t, why))
            self.say(f"  NOT moved: {what}: {why}; it stays in the old {self.old.app}")
            return None
        return nid

    def profile_name(self, t):
        return next((p.get("name") for p in self.new.get("/qualityprofile") or []
                     if p["id"] == self.profiles.get(t.get("qualityProfileId"))), "?")

    def sync_series(self, t, nid):
        """Monitoring as in the old instance: the season flags and the series' own flag first, then
        the episodes by (season, episode) number, read again after that: Sonarr sets every episode
        of a season whose flag a series update changes, so the episodes' own monitoring (one
        unmonitored by hand in a monitored season, a special monitored by hand) has to come last.
        (PUTs only: no search.) Run again on a copy with the wrong monitoring, it repairs it."""
        full = self.new.get(f"/series/{nid}")
        flags = {x["seasonNumber"]: x.get("monitored") for x in t.get("seasons") or []}
        for x in full.get("seasons") or []:
            x["monitored"] = bool(flags.get(x["seasonNumber"]))
        full["monitored"] = t.get("monitored", True)
        self.new.call("PUT", f"/series/{nid}", body=full)
        old = {(e["seasonNumber"], e["episodeNumber"]): e.get("monitored") for e in self.episodes(self.old, t["id"])}
        new = {(e["seasonNumber"], e["episodeNumber"]): e for e in self.episodes(self.new, nid)}
        for value in (True, False):
            ids = [e["id"] for k, e in new.items()
                   if bool(old.get(k)) is value and bool(e.get("monitored")) is not value]
            if ids:
                self.new.call("PUT", "/episode/monitor", body={"episodeIds": ids, "monitored": value})

    def verify(self, t, nid):
        """Why the new copy doesn't match the old one (None: it does)."""
        if self.tv:
            old_files = ((self.old.get(f"/series/{t['id']}") or {}).get("statistics") or {}).get("episodeFileCount", 0)
            new_files = ((self.new.get(f"/series/{nid}") or {}).get("statistics") or {}).get("episodeFileCount", 0)
            if old_files != new_files:
                return f"the new instance found {new_files} episode files, the old one has {old_files}"
            mon = lambda api, sid: {(e["seasonNumber"], e["episodeNumber"]) for e in self.episodes(api, sid)
                                    if e.get("monitored")}
            if mon(self.old, t["id"]) != mon(self.new, nid):
                return "its monitored episodes differ"
            return None
        old, new = self.old.get(f"/movie/{t['id']}") or {}, self.new.get(f"/movie/{nid}") or {}
        if bool(old.get("hasFile")) != bool(new.get("hasFile")):
            return f"the new instance {'found no' if old.get('hasFile') else 'found a'} file for it"
        if bool(old.get("monitored")) != bool(new.get("monitored")):
            return "its monitored flag differs"
        return None

    def remove(self, t):
        params = {"deleteFiles": "false", "addImportListExclusion": "false"} if self.tv else \
            {"deleteFiles": "false", "addImportExclusion": "false"}
        self.old.call("DELETE", f"/{self.kind}/{t['id']}", params)


def remonitor(split, st):
    """In the old Sonarr: episodes of USER's series windarr had unmonitored (deferred, paused_upgrades)
    are monitored again, and leave those lists (other users' ids stay)."""
    held = set(st.get("deferred") or []) | set(st.get("paused_upgrades") or [])
    if not held:
        return
    for t in split.titles:
        ids = sorted(e["id"] for e in split.episodes(split.old, t["id"]) if e["id"] in held)
        if not ids:
            continue
        split.say(f"  monitor again in the old Sonarr: {len(ids)} episodes of {t.get('title')} windarr held back")
        if not split.apply:
            continue
        split.old.call("PUT", "/episode/monitor", body={"episodeIds": ids, "monitored": True})
        for key in ("deferred", "paused_upgrades"):
            if key in st:
                st[key] = [i for i in st[key] if i not in ids]


def rekey(st, user, moves):
    """windarr's records of USER's moved series to state["users"][USER], under the new instance's ids:
    following (old series id -> new; its old "user" field dropped) and dropped (also its eps and
    wanted episode ids, by season and episode number). `moves`: old series id -> (new id, {old
    episode id: new episode id}). Returns what moved, for the report."""
    done = []
    for key in ("following", "dropped"):
        records = st.get(key)
        if not isinstance(records, dict):
            continue
        for sid in [k for k, v in records.items() if isinstance(v, dict) and v.get("user") == user
                    and k.isdigit() and int(k) in moves]:
            nid, eps = moves[int(sid)]
            v = {k: x for k, x in records.pop(sid).items() if k != "user"}
            for f in ("eps", "wanted"):
                if f in v:
                    v[f] = sorted(eps[i] for i in v[f] if i in eps)
            st.setdefault("users", {}).setdefault(user, {}).setdefault(key, {})[str(nid)] = v
            done.append(f"{key} {sid} -> {nid}")
    return done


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
        vol = user_volume(args)
        lock = take_lock(state_path)
        st = read_state(state_path)
        splits = []
        for app in ("Sonarr", "Radarr"):
            old_dir, new_dir = getattr(args, f"old_{app.lower()}"), getattr(args, f"new_{app.lower()}")
            if old_dir:
                splits.append(Split(Arr(app, old_dir, "old"), Arr(app, new_dir, "new"), args.user, vol, st,
                                    args.apply, args.timeout, say))
        for s in splits:
            s.check()
    except (Refused, Unreachable, AppError) as e:
        print(f"refused, nothing changed: {e}")
        if lock is not None:
            lock.close()
        return 2
    say(f"{'' if args.apply else '[dry run] '}moving {args.user}'s titles (stored under {vol})")
    moves, removed, stopped = {}, [], None
    try:
        for s in splits:
            say(f"{s.old.app}: {len(s.titles)} {s.kind} title(s) of {args.user}'s to move"
                + (f", {len(s.refused)} refused" if s.refused else ""))
            for t, why in s.refused:
                say(f"  NOT moved: {s.kind} {t.get('title')} ({t['path']}): {why}")
            try:
                if s.tv:
                    remonitor(s, st)
                old_labels = {t["id"]: t.get("label") for t in s.old.get("/tag") or []}
            except AppError as e:      # (none of this app's titles can be moved right: none is)
                s.failed += [(t, str(e)) for t in s.titles]
                say(f"  NOT moved: none of the {s.kind} titles: {e}")
                continue
            for t in s.titles:
                try:
                    nid = s.move(t, old_labels)
                    if nid is None:
                        continue
                    if s.tv:            # (episode ids, old -> new, for windarr's records)
                        by_num = {(e["seasonNumber"], e["episodeNumber"]): e["id"] for e in s.episodes(s.new, nid)}
                        eps = {e["id"]: by_num[(e["seasonNumber"], e["episodeNumber"])]
                               for e in s.episodes(s.old, t["id"]) if (e["seasonNumber"], e["episodeNumber"]) in by_num}
                    s.remove(t)
                    if s.tv:            # (gone from the old instance: its records go to the new ids)
                        moves[t["id"]] = (nid, eps)
                    s.moved.append((t, nid))
                    removed.append(f"{s.kind} {t.get('title')}")
                    say(f"  moved {s.kind} {t.get('title')}: new id {nid}, removed from the old {s.old.app} (its files "
                        f"stay)")
                except AppError as e:
                    s.failed.append((t, str(e)))
                    say(f"  NOT moved: {s.kind} {t.get('title')}: {e}; it stays in the old {s.old.app}")
    except Unreachable as e:
        stopped = e
        say(f"stopped: {e}. What was done so far is kept; run this again once it answers")
    finally:                           # (also on Ctrl-C or a bug: what was moved keeps its records)
        if args.apply and os.path.exists(os.path.dirname(state_path) or "."):
            for line in rekey(st, args.user, moves):
                say(f"  windarr's record: {line}")
            if st:
                write_state(state_path, st)
        if lock is not None:
            lock.close()
    bad = sum(len(s.failed) + len(s.refused) for s in splits)
    if not args.apply:
        say("dry run: nothing was changed (run with --apply to do it)")
    elif not stopped:
        say(f"done: {len(removed)} title(s) moved"
            + (f", {bad} not (see above): run this again once fixed" if bad else ""))
        say(f"next: run this for the next user; then in Seerr run the \"Sonarr Scan\" and \"Radarr Scan\" jobs "
            f"(Settings > Jobs & Cache); then windarr --migrate-state KEEPER (who keeps the old instances)")
    return 1 if (bad or stopped) else 0


if __name__ == "__main__":
    sys.exit(main())

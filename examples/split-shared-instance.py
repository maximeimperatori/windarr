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

Either pair (Sonarr or Radarr) may be left out.

First, checks that change nothing if one fails: every instance answers; old and new are two
instances of the same app; windarr isn't running (it takes windarr's lock, <state>.lock, and holds
it to the end); the state file is there and is windarr 0.6's, not migrated yet (windarr
--migrate-state drops the records this needs: restore the backup taken before it); every title
sits under one of the new instance's root folders, and its quality profile (and Sonarr v3 language
profile) exists there by name. Warnings, which don't stop it: the old instance has import lists
(or, Radarr, monitored collections) that could add a removed title back; a quality profile of the
same name allows other qualities, another cutoff, other upgrades or other custom format scores.
USER's titles are the old instance's series and movies stored under their volume or folder. A
title with something in the old instance's queue isn't moved (the rest are).

Then, one title after the other (with --apply; a dry run says what it would do):
  1. the old instance rescans it, so what it knows matches the disk;
  2. the new instance gets it at the same path (an existing copy at another path: refused), with
     the same quality profile and tags by name (a missing tag is made, no-window included), the
     series or movie itself unmonitored and no search; it waits for the new instance's refresh,
     then rescans it there (GET /command until they're done);
  3. the files are compared: the same episodes (season and episode number) have a file in both,
     or the movie has its file in both;
  4. the monitoring is copied while the title itself stays unmonitored: the season flags, then
     each episode by season and episode number. Only what the old instance knows: a season or
     episode only the new one knows keeps what the new one gives it (a new season is monitored
     when the series monitors new seasons). Then it's compared over the episodes both know;
  5. windarr's records of it (following, dropped, and the episodes windarr held back: deferred,
     paused_upgrades) go to state["users"][USER] under the new instance's ids, and the state file
     is written, before anything is removed. Held-back episodes stay unmonitored in both instances:
     windarr 0.7 keeps holding them;
  6. the old instance's queue is looked at once more: something there now stops this title here;
  7. the new copy gets the series' or movie's own monitored flag;
  8. it's removed from the old instance, never with its files (deleteFiles=false), and without an
     import list exclusion.
A step that fails leaves the title in the old instance and the new copy unmonitored (it says which
step and what to do), and the run goes on; the script exits 1. Run again, it picks up where it
stopped: a copy already in the new instance at the same path is used. An instance that stops
answering, Ctrl-C, SIGTERM or SIGHUP stop it; what was done so far is kept, and the state is always
written before a title leaves the old instance.

When a run ends with nothing left: run it for the next user. Only when every user's run ended with
nothing left: in Seerr run the "Sonarr Scan" and "Radarr Scan" jobs (Settings > Jobs & Cache), then
windarr --migrate-state KEEPER (the user who keeps the old instances). Not before: it drops the
other users' records still in the state.

Standard library only, Python 3.11 or newer; it doesn't import windarr."""

import argparse
import fcntl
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
        raise Refused(f"{path} was migrated already (windarr --migrate-state): the records this needs are gone. "
                      f"Restore the state from the backup taken before --migrate-state, then run this again")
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
    def __init__(self, old, new, user, vol, st, apply, timeout, out, save):
        self.old, self.new, self.user, self.vol, self.st = old, new, user, vol, st
        self.apply, self.timeout, self.say, self.save = apply, timeout, out, save
        self.tv = old.app == "Sonarr"
        self.kind, self.key = ("series", "tvdbId") if self.tv else ("movie", "tmdbId")
        self.idkey = "seriesId" if self.tv else "movieId"
        self.moved, self.failed, self.refused = [], [], []   # (title, new id) / (title, why) / (title, why)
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
        for t in [t for t in self.titles if t["id"] in queued]:
            self.refused.append((t, "something of it is in the old instance's queue: wait for it, or remove it, "
                                    "and run this again"))
        self.titles = [t for t in self.titles if t["id"] not in queued]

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
        """Title `t`'s steps (the module docstring's 1 to 8). Returns the new id once it's removed from
        the old instance; None when it isn't (a dry run, or a step that failed: reported)."""
        what = f"{self.kind} {t.get('title')} ({t['path']})"
        labels = [old_labels.get(i, str(i)) for i in t.get("tags") or []]
        mine = next((x for x in self.new.get(f"/{self.kind}") or [] if x.get(self.key) == t.get(self.key)), None)
        if mine is not None and (mine.get("path") or "").rstrip("/") != t["path"].rstrip("/"):
            return self.fail(t, "2 (the new instance)", f"the new {self.new.app} has it already, at {mine.get('path')}",
                             f"remove that copy in the new {self.new.app} (without its files), or move it to "
                             f"{t['path']}, then run this again")
        if not self.apply:
            self.say(f"  {what}: " + (f"in the new {self.new.app} already (id {mine['id']}): would be checked, its "
                                      f"monitoring copied" if mine else
                                      f"would be added to the new {self.new.app} (profile {self.profile_name(t)}, tags "
                                      f"{', '.join(labels) or 'none'}, unmonitored, no search), checked, its "
                                      f"monitoring copied") + f", then removed from the old {self.old.app}")
            return None
        step = "1 (rescan in the old instance)"
        try:
            self.old.run_command({"name": "RescanSeries" if self.tv else "RescanMovie", self.idkey: t["id"]},
                                 self.timeout)
            step = "2 (the new instance)"
            if mine is None:
                self.say(f"  add {what} to the new {self.new.app}: profile {self.profile_name(t)}, tags "
                         f"{', '.join(labels) or 'none'}, unmonitored, no search")
                mine = self.new.call("POST", f"/{self.kind}", body=self.body(t, labels))
                refresh = ("RefreshSeries", "RescanSeries") if self.tv else ("RefreshMovie", "RescanMovie")
                self.new.wait_idle(refresh, self.idkey, mine["id"], self.timeout)
            else:
                self.say(f"  {what} is in the new {self.new.app} already (id {mine['id']}): using it")
                if self.tv and not self.episodes(self.new, mine["id"]):
                    self.new.run_command({"name": "RefreshSeries", "seriesId": mine["id"]}, self.timeout)
                if not self.tv and mine.get("monitored"):   # (unmonitored until it's checked: step 7)
                    self.new.call("PUT", f"/movie/{mine['id']}", body=dict(self.new.get(f"/movie/{mine['id']}"),
                                                                           monitored=False))
            nid = mine["id"]
            self.new.run_command({"name": "RescanSeries" if self.tv else "RescanMovie", self.idkey: nid},
                                 self.timeout)
            step = "3 (its files)"
            why = self.files_differ(t, nid)
            if why:
                return self.fail(t, step, why, "rescan it in the old instance, or use Manual Import in the new one, "
                                 "then run this again")
            step = "4 (its monitoring)"
            if self.tv:
                self.sync_series(t, nid)
                why = self.monitoring_differs(t, nid)
                if why:
                    return self.fail(t, step, why, "look at its episodes' monitoring in both, then run this again")
            step = "5 (windarr's records)"
            for line in rekey_title(self.st, self.user, t["id"], nid, self.episode_map(t, nid) if self.tv else {}):
                self.say(f"  windarr's record: {line}")
            self.save()
            step = "6 (the old instance's queue)"
            if t["id"] in self.queued():
                return self.fail(t, step, "something of it is in the old instance's queue now",
                                 "wait for it, or remove it, then run this again (its copy stays unmonitored until "
                                 "then)")
            step = "7 (the new copy's own monitored flag)"
            if t.get("monitored"):
                full = self.new.get(f"/{self.kind}/{nid}")
                full["monitored"] = True
                self.new.call("PUT", f"/{self.kind}/{nid}", body=full)
            step = "8 (removed from the old instance)"
            self.remove(t)
        except AppError as e:
            return self.fail(t, step, str(e), "run this again once that's sorted out")
        self.moved.append((t, nid))
        self.say(f"  moved {what}: new id {nid}, removed from the old {self.old.app} (its files stay)")
        return nid

    def fail(self, t, step, why, todo):
        self.failed.append((t, why))
        self.say(f"  NOT moved: {self.kind} {t.get('title')}, at step {step}: {why}. It stays in the old "
                 f"{self.old.app} (a copy in the new one stays unmonitored); {todo}")
        return None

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
        diff = sorted(old ^ new)
        return ("the episodes with a file differ: " + ", ".join(f"S{s:02d}E{e:02d}" for s, e in diff[:10])
                + (" ..." if len(diff) > 10 else ""))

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
    scores = {f.get("name"): f.get("score") for f in p.get("formatItems") or [] if f.get("name")}
    return (bool(p.get("upgradeAllowed")), names.get(p.get("cutoff"), p.get("cutoff")),
            sorted(allowed(p.get("items"))), sorted(scores.items()))


def rekey_title(st, user, old_id, new_id, eps):
    """windarr's records of one moved series to state["users"][USER], under the new instance's ids:
    following and dropped (USER's 0.6 entries under its old id: their old "user" field dropped;
    dropped's eps and wanted mapped by `eps`: old episode id -> new), and the episodes windarr held
    back (deferred, paused_upgrades: its episodes' ids, mapped). Other users' entries stay where they
    are. Returns what moved, for the report."""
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
        st = read_state(state_path, args.user)
        save = (lambda: write_state(state_path, st)) if args.apply else (lambda: None)
        splits = []
        for app in ("Sonarr", "Radarr"):
            old_dir, new_dir = getattr(args, f"old_{app.lower()}"), getattr(args, f"new_{app.lower()}")
            if old_dir:
                splits.append(Split(Arr(app, old_dir, "old"), Arr(app, new_dir, "new"), args.user, vol, st,
                                    args.apply, args.timeout, say, save))
        for s in splits:
            s.check()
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
        for s in splits:
            for w in s.warnings():
                say(f"  warning: {w}")
        for s in splits:
            say(f"{s.old.app}: {len(s.titles)} {s.kind} title(s) of {args.user}'s to move"
                + (f", {len(s.refused)} refused" if s.refused else ""))
            for t, why in s.refused:
                say(f"  NOT moved: {s.kind} {t.get('title')} ({t['path']}): {why}")
            try:
                old_labels = {t["id"]: t.get("label") for t in s.old.get("/tag") or []}
            except AppError as e:      # (none of this app's titles can be moved right: none is)
                for t in s.titles:
                    s.fail(t, "2 (the new instance)", f"the old {s.old.app}'s tags can't be read: {e}",
                           "run this again once it answers")
                continue
            for t in s.titles:
                s.move(t, old_labels)
    except Unreachable as e:
        stopped = e
        say(f"stopped: {e}. What was done so far is kept; run this again once it answers")
    except (KeyboardInterrupt, Stopped) as e:
        stopped = e
        say(f"stopped ({e.args[0] if e.args else 'Ctrl-C'}). What was done so far is kept; run this again")
    finally:                           # (also on a bug: the state as it is, the lock let go)
        for sig, h in handlers.items():
            signal.signal(sig, h)
        if args.apply:
            save()
        if lock is not None:
            lock.close()
    left = sum(len(s.failed) + len(s.refused) for s in splits)
    moved = sum(len(s.moved) for s in splits)
    if not args.apply:
        say("dry run: nothing was changed (run with --apply to do it)")
    elif stopped or left:
        say(f"NOT done: {moved} title(s) moved, " + (f"{left} left (see above)" if left else "stopped before the end")
            + ". Run this again once that's sorted out. Do NOT run windarr --migrate-state until a run of this "
              "script ends with nothing left, for every user: it drops the other users' records that are still "
              "in the state")
    else:
        say(f"done: {moved} title(s) moved, nothing left. Next: run this for the next user. Once every user's run "
            f"ended with nothing left: in Seerr run the \"Sonarr Scan\" and \"Radarr Scan\" jobs (Settings > Jobs & "
            f"Cache), then windarr --migrate-state KEEPER (who keeps the old instances)")
    return 1 if (left or stopped) else 0


if __name__ == "__main__":
    sys.exit(main())

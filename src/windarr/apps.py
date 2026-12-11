"""Sonarr, Radarr, Seerr, Jellyfin: connecting to them, and the data a run gathers from them."""

import hashlib
import json
import os
import time
from . import settings, util, clients, downloads


def default_server(servers, name="Sonarr/Radarr"):
    """Seerr's default non-4K server entry for an app; None when Seerr has no server for it at all.
    Servers but none of them the default non-4K one is an error: otherwise everything for that app
    (and what the windows held back in it) would be dropped without a word."""
    if not servers:
        return None
    c = next((s for s in servers if s.get("isDefault") and not s.get("is4k")), None)
    if c is None:
        raise util.SetupProblem({f"seerr:{name.lower()}:default-server":
                            f"Seerr has {name} servers but none is the default non-4K one (Settings > Services)"})
    return c


def server(servers, ref, name, label):
    """The server entry `ref` (its name, or its id) names in Seerr's list for an app: the instance
    that is user `label`'s. Not found, or a name two entries share, is a setup problem."""
    by_id = [s for s in servers or [] if not isinstance(ref, str) and s.get("id") == ref]
    hits = by_id or [s for s in servers or [] if isinstance(ref, str) and s.get("name") == ref]
    if len(hits) != 1:
        raise util.SetupProblem({f"seerr:{name.lower()}:{label}:server":
                                 f"Seerr has {'no' if not hits else 'several'} {name} server(s) named {ref!r} "
                                 f"(Settings > Services; [users.{label}] {name.lower()} in the config)"})
    return hits[0]


def arr_api(c, name):
    """An Api for Sonarr/Radarr server entry `c` of Seerr's settings."""
    base = f"{'https' if c.get('useSsl') else 'http'}://{c['hostname']}:{c['port']}{c.get('baseUrl') or ''}/api/v3"
    return util.Api(name, base, {"X-Api-Key": c["apiKey"]})


def make_apis():
    """The shared apps (Seerr, Jellyfin, the download clients' adapters) and, under A["users"], each
    user's own Sonarr and Radarr: the servers their config names in Seerr's settings (one user may
    go with Seerr's default ones). A user's instances are theirs: whatever is in them is their own
    (user_view() gives the A a user's steps take)."""
    # Sonarr/Radarr connection details and the API keys come from Seerr's settings (on macOS,
    # launchd jobs can be blocked from reading other apps' folders in ~/Library/Application Support)
    with open(settings.SEERR_SETTINGS) as f:
        seerr = json.load(f)
    several = len(settings.USERS) > 1
    users = {}
    for label, cfg in settings.USERS.items():
        u = {}
        for app in ("sonarr", "radarr"):
            name = app.capitalize()
            ref = cfg.get(app)
            if ref is not None:
                c = server(seerr.get(app), ref, name, label)
            elif not several:
                c = default_server(seerr.get(app), name)   # (one user may go with Seerr's default)
            else:
                c = None                   # (several users: this one has no such app; load_config)
            u[app] = arr_api(c, f"{name} ({label})" if several else name) if c else None   # None: not theirs
            u[f"{app}_id"] = c.get("id") if c else None
        users[label] = u
    # no server is two users': whatever is in an instance is its user's
    problems = {}
    for app in ("sonarr", "radarr"):
        by_id = {}
        for label, u in users.items():
            if u[app] is not None:
                by_id.setdefault(u[f"{app}_id"], []).append(label)
        for sid, labels in by_id.items():
            if len(labels) > 1:
                problems[f"seerr:{app}:{sid}:shared"] = (
                    f"{' and '.join(labels)} have the same {app.capitalize()} server (id {sid} in Seerr): each user "
                    f"needs their own instance ([users.<name>] {app} in the config)")
    if problems:
        raise util.SetupProblem(problems)
    if not any(u["sonarr"] or u["radarr"] for u in users.values()):
        raise util.SetupProblem({"seerr:no-server": "Seerr has no Sonarr or Radarr server (Settings > Services): "
                                               "windarr needs at least one"})
    adapters, adapter_problems = clients.build(settings.CLIENT_OPTIONS)
    return {
        "users": users,        # label -> {"sonarr", "radarr" (None: the user has none), "sonarr_id", "radarr_id"}
        "seerr": util.Api("Seerr", f"{settings.SEERR_URL}/api/v1", {"X-Api-Key": seerr["main"]["apiKey"]}),
        "clients": adapters,   # implementation name -> adapter (run() picks the ones in use)
        "client_problems": adapter_problems,   # installed adapters that can't be used (run() reports them)
        "jf": util.Api("Jellyfin", settings.JELLYFIN_URL,   # Jellyfin reads the first header, Emby the second
                  {"Authorization": f'MediaBrowser Token="{seerr["jellyfin"]["apiKey"]}"',
                   "X-Emby-Token": seerr["jellyfin"]["apiKey"]}),
        "cfg": seerr,
    }


def user_view(A, label):
    """The apps as user `label`'s steps and window see them: the shared ones (by reference: the
    adapters clients.client_adapters() picked too) with that user's own Sonarr and Radarr in place.
    A user without one of them gets None there, as a setup without that app."""
    v = {k: x for k, x in A.items() if k != "users"}
    v.update(A["users"][label], label=label)
    return v


def gather_shared(A, st):
    """What every user's run shares, fetched once: Seerr's requests, the users' played files in
    Jellyfin (and the memory of them), and the torrent list. Each user's data takes it by reference
    (gather_user), and share_back() keeps it in line with what a user's steps changed."""
    requests = util.paged(A["seerr"], "/request", sort="modified", filter="all")
    d = {
        "requests": requests,
        "all_requests": requests,  # (every user's: what the users' data takes along, for Seerr's media rows)
        "played": {},
        "arr_owners": downloads.arr_owners(st),   # (from the setup check: what marks a torrent as Sonarr's/Radarr's)
    }
    uids = st.get("jf_uids") or {}
    for label, cfg in settings.USERS.items():
        if (A["users"].get(label) or {}).get("sonarr") is None:
            continue                   # (played episodes: only for a user with a Sonarr)
        name = cfg["jellyfin_user"]
        key = name.casefold()          # (Jellyfin user names ignore case)

        def played_items():
            return A["jf"].get(f"/Users/{uids[key]}/Items", Recursive="true", IncludeItemTypes="Episode",
                               IsPlayed="true", Fields="Path", EnableImages="false")["Items"]

        def fetch_uids():
            new = {u["Name"].casefold(): u["Id"] for u in A["jf"].get("/Users")}
            if key not in new:
                raise RuntimeError(f"Jellyfin user {name!r} not found")
            return new
        cached = key in uids
        if not cached:
            uids = fetch_uids()
        try:
            items = played_items()
        except util.ApiError:
            if not cached:
                raise
            uids = fetch_uids()     # the saved id may be stale (user deleted and recreated: HTTP 404)
            items = played_items()
        d["played"][label] = sorted(util.nfc(i["Path"]) for i in items if i.get("Path"))
    st["jf_uids"] = uids
    # torrents on the users' volumes, finished or not: a ghost download finishing (Sonarr's queue
    # doesn't show it) must trigger a full run too
    vols = tuple(c["volume"] for c in settings.USERS.values())
    ts = downloads.torrents(A, d)
    # (and a magnet getting its file list: a fake shows then, bad_torrents)
    d["torrents_fp"] = None if ts is None else sorted(
        [t["hash"], t.get("progress", 0) >= 1, t.get("state") in settings.METADATA_STATES]
        for t in ts if (t.get("content_path") or "").startswith(vols))
    # remember played files: once Media Cleaner deletes one, Jellyfin no longer lists it, and a
    # vanished file only counts as watched if its user played it (re-stamped at most daily, so the
    # state file doesn't change every run)
    now = time.time()
    memory = d["played_seen"] = st.setdefault("played_seen", {})   # (global: the users' data read it)
    for label, paths in d["played"].items():
        mem, cur = memory.setdefault(label, {}), set(paths)
        for p in cur:
            if now - mem.get(p, 0) > 86400:
                mem[p] = int(now)
        for p in [p for p, ts in mem.items() if p not in cur and now - ts > settings.PLAYED_MEMORY]:
            mem.pop(p)
    return d


# what a user's data takes from the shared data by reference, and gives back after their steps
# (share_back): a step that drops entries reassigns these lists (deleted torrents, cleared media)
SHARED = ("played", "played_seen", "arr_owners", "_torrents", "_tfiles", "_seerr_media", "_stall_stuck", "_progress",
          "all_requests")


def share(shared, d):
    """Before a user's steps: the shared caches as the users before them left them."""
    for k in SHARED:
        if k in shared:
            d[k] = shared[k]


def share_back(shared, d):
    """After a user's steps: what they changed in the shared caches is what the next user starts from."""
    for k in SHARED:
        if k in d:
            shared[k] = d[k]


MEDIA_APPS = {"tv": "sonarr", "movie": "radarr"}   # the media types windarr knows (Seerr's type -> app)


def owner_of_request(r, users):
    """The user whose instance a Seerr request belongs to: the one whose server for its type has the
    request's serverId, whoever made it. A request with no serverId (made before Seerr recorded one,
    or without a destination) belongs to its requester's instance (by Seerr user id); with one user,
    to them (Seerr sent it to its default server: theirs). None: no user's (another server, a 4K one,
    a requester windarr doesn't know, or not a show or a movie: SeerrNG has music, books, ...)."""
    if r.get("is4k") or r.get("type") not in MEDIA_APPS:
        return None
    app = MEDIA_APPS[r["type"]]
    sid = r.get("serverId")
    if sid is not None:
        return next((label for label, u in users.items() if u.get(f"{app}_id") == sid and u.get(app)), None)
    uid = (r.get("requestedBy") or {}).get("id")
    who = next((label for label, cfg in settings.USERS.items() if cfg["seerr_id"] == uid), None)
    if who is None and len(settings.USERS) == 1:
        who = next(iter(settings.USERS))
    return who if who in users and users[who].get(app) else None


def open_request(r, now=None):
    """Is Seerr request `r` still open: pending (1), failed (4), or approved (2) in the last hour (not
    in the data gathered at the start of a run yet)? An older approved one's title is in its
    instance or gone; a completed (5) or declined (3) one is history."""
    if r.get("status") in (1, 4):
        return True
    ts = util.parse_ts(r.get("updatedAt"))
    return r.get("status") == 2 and ts is not None and (now or time.time()) - ts.timestamp() < 3600


def who_has(data, users, requests, now=None):
    """Who has a share in each title's Seerr row: {("tv", tvdb id) | ("movie", tmdb id): {users}}. A
    share: the title is in their instance (`data`: {user: their gathered data}), or a request of
    theirs is open (open_request). An open request that's no user's (owner_of_request: a 4K one,
    another server, a requester windarr doesn't know) is a share of None: someone else's. The one
    look across users (titles.others_have): Seerr keeps one media row per title for all of them.
    None when a user in `users` (A["users"]) wasn't gathered (their instance couldn't be read):
    anyone may have anything then."""
    if set(users) - set(data):
        return None
    out = {}

    def add(key, who):
        if key[1]:
            out.setdefault(key, set()).add(who)
    for label, d in data.items():
        for s in d["series"]:
            add(("tv", s.get("tvdbId")), label)
        for m in d["movies"]:
            add(("movie", m.get("tmdbId")), label)
    for r in requests:
        if r.get("type") in MEDIA_APPS and open_request(r, now):   # (music, books, ...: no share in ours)
            media = r.get("media") or {}
            key = ("tv", media.get("tvdbId")) if r.get("type") == "tv" else ("movie", media.get("tmdbId"))
            add(key, owner_of_request(r, users))
    return out


def gather_user(A, shared, label):
    """User `label`'s data, from their own instances (`A`: user_view()): series, queues, movies, the
    root folders and the no-window tag, with the shared data by reference (SHARED) and the Seerr
    requests that belong to their instances (owner_of_request): d["requests"], and the approved or
    completed TV ones per series in d["tv_requests"]. d["user"] is who it's for."""
    S, R = A.get("sonarr"), A.get("radarr")
    d = {
        "user": label,
        "series": S.get("/series") if S else [],
        "tags": skip_tag(S),
        "queue": S.get("/queue", pageSize=5000, includeUnknownSeriesItems="true")["records"] if S else [],
        "roots": root_folders(S, R, label),
        "rqueue": R.get("/queue", pageSize=5000, includeMovie="true",
                        includeUnknownMovieItems="true")["records"] if R else [],
        "movies": R.get("/movie") if R else [],
        "rtags": skip_tag(R),
    }
    share(shared, d)
    d["requests"] = [r for r in shared["requests"] if owner_of_request(r, {label: A}) == label]
    # TV requests in Seerr (approved or completed) per series: (requester's user name or None, created,
    # seasons, request id). Two for the same season are two wants, never merged
    d["tv_requests"] = {}
    for r in d["requests"]:
        tvdb = (r.get("media") or {}).get("tvdbId")
        if r.get("type") == "tv" and r.get("status") in (2, 5) and tvdb:
            uid = (r.get("requestedBy") or {}).get("id")
            who = next((l for l, cfg in settings.USERS.items() if cfg["seerr_id"] == uid), None)
            d["tv_requests"].setdefault(tvdb, []).append(
                (who, util.parse_ts(r.get("createdAt")), {x["seasonNumber"] for x in r.get("seasons") or []}, r["id"]))
    return d


def skip_tag(api):
    """{"no-window": its tag id} in an app (empty without that tag or app): the titles it leaves alone."""
    if api is None:
        return {}
    return {t["label"]: t["id"] for t in api.get("/tag") if t.get("label") == settings.SKIP_TAG}


def root_folders(S, R, label=None):
    """The volumes' free space: Sonarr's root folders, and Radarr's for volumes (the user's, the
    shared one; every user's without `label`) none of Sonarr's is on (Radarr scans its root folders
    on every call: not asked when it isn't needed)."""
    roots = list(S.get("/rootfolder")) if S else []
    users = [settings.USERS[label]] if label in settings.USERS else settings.USERS.values()
    vols = [c["volume"] for c in users] + ([settings.SHARED_VOLUME] if settings.SHARED_VOLUME else [])
    missing = [v for v in vols if not any((r.get("path") or "").startswith(v) and r.get("freeSpace") is not None
                                          for r in roots)]
    if R and missing:
        roots = roots + [r for r in R.get("/rootfolder") if (r.get("path") or "").startswith(tuple(missing))]
    return roots


def fingerprint(shared, users, down=()):
    """What a run's data looks like (the shared data, each user's in `users`: {label: their data},
    and the users whose instances couldn't be read, `down`): unchanged, and a full run less than
    FULL_RUN_EVERY ago, the run stops after gathering."""
    def gb(x):
        return round((x or 0) / 1e9)

    fp = {
        "played": shared["played"],
        "torrents": shared.get("torrents_fp"),
        "requests": [[r["id"], r.get("status"), r.get("updatedAt")] for r in shared["requests"]
                     if r.get("type") in MEDIA_APPS],   # (music, books, ...: nothing of windarr's)
        "users": {},
        "down": sorted(down),
    }
    for label, d in sorted(users.items()):
        vol = settings.USERS[label]["volume"]
        fp["users"][label] = {
            "series": [[s["id"], s["tags"], s["monitored"], s["path"],
                        [[x["seasonNumber"], x["monitored"]] +
                         [(x.get("statistics") or {}).get(k, 0) for k in
                          ("episodeCount", "episodeFileCount", "totalEpisodeCount", "sizeOnDisk")]
                         for x in s.get("seasons", [])]] for s in d["series"]],
            "queue": [[q["id"], q.get("episodeId"), q.get("status"), q.get("trackedDownloadState"),
                       gb(q.get("sizeleft"))] for q in d["queue"]],
            "rqueue": [[q["id"], gb(q.get("sizeleft"))] for q in d["rqueue"]
                       if ((q.get("movie") or {}).get("path") or "").startswith(vol)],
            "movies": [[m["id"], m.get("tags"), m.get("monitored"), m.get("hasFile"), m.get("isAvailable"),
                        gb(m.get("sizeOnDisk"))] for m in d["movies"] if (m.get("path") or "").startswith(vol)],
            "roots": [[r["path"], gb(r.get("freeSpace"))] for r in d["roots"] if r["path"].startswith(vol)],
        }
    return hashlib.sha256(json.dumps(fp, sort_keys=True).encode()).hexdigest()


def seerr_media(A, d):
    """Seerr's media list, fetched once per run (callers that delete entries update the cache).
    Everything, sorted by when it changed: no filter (SeerrNG refuses "all", stock Seerr's default is
    everything), and a sort both know (SeerrNG refuses a query without one)."""
    if "_seerr_media" not in d:
        rows, seen = [], set()
        for m in util.paged(A["seerr"], "/media", sort="modified"):
            if m.get("id") not in seen:   # (a row Seerr changed while it was paged comes twice: once)
                seen.add(m.get("id"))
                rows.append(m)
        d["_seerr_media"] = rows
    return d["_seerr_media"]


def episodes(A, d, sid, fresh=False):
    """Sonarr's episodes (with their files) of a series, fetched once per run. A step that changes
    monitoring before a later step reads it updates these in place (set_monitored).
    fresh=True: a second copy, fetched when first asked for: the run's list can be minutes old by
    then (an upgrade imported since makes an old path look deleted). set_monitored keeps the
    monitored flags of both copies in line with what the run changes."""
    cache = d.setdefault("_eps_fresh" if fresh else "_eps", {})
    if sid not in cache:
        cache[sid] = A["sonarr"].get("/episode", seriesId=sid, includeEpisodeFile="true")
    return cache[sid]


def set_monitored(d, ids, value):
    """Keep the run's cached episodes in line with a monitoring change just sent to Sonarr: later
    steps read them."""
    ids = set(ids)
    for key in ("_eps", "_eps_fresh"):
        for eps in (d.get(key) or {}).values():
            for e in eps:
                if e["id"] in ids:
                    e["monitored"] = value


def file_on_disk(f):
    """A Sonarr/Radarr file record whose file is really there: they notice a deleted one only at
    their next rescan."""
    return bool(f) and os.path.exists(f.get("path") or "")


def ep_on_disk(e):
    return bool(e.get("hasFile")) and file_on_disk(e.get("episodeFile"))


def movie_on_disk(m):
    return bool(m.get("hasFile")) and file_on_disk(m.get("movieFile"))


def eps_on_disk(A, d, sid):
    """Ids of a series' episodes with a file on disk, as of when first asked for in the run (the
    window's own deletions come after every caller: ghosts, cleanup)."""
    cache = d.setdefault("_eps_on_disk", {})
    if sid not in cache:
        cache[sid] = {e["id"] for e in episodes(A, d, sid) if ep_on_disk(e)}
    return cache[sid]


def series_path(d, sid):
    """A Sonarr series' folder ("" when unknown), from a map built once per run."""
    if "_series_path" not in d:
        d["_series_path"] = {s["id"]: s.get("path") or "" for s in d["series"]}
    return d["_series_path"].get(sid, "")


def ep_map(A, d, sid):
    """A series' episodes by id (the run's list, see episodes())."""
    cache = d.setdefault("_ep_map", {})
    if sid not in cache:
        cache[sid] = {e["id"]: e for e in episodes(A, d, sid)}
    return cache[sid]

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


def make_apis():
    # Sonarr/Radarr connection details and the API keys come from Seerr's settings (on macOS,
    # launchd jobs can be blocked from reading other apps' folders in ~/Library/Application Support)
    with open(settings.SEERR_SETTINGS) as f:
        seerr = json.load(f)

    def arr(name, servers):
        c = default_server(servers, name)
        if c is None:
            return None        # not set up in Seerr: the other one does on its own
        base = f"{'https' if c.get('useSsl') else 'http'}://{c['hostname']}:{c['port']}{c.get('baseUrl') or ''}/api/v3"
        return util.Api(name, base, {"X-Api-Key": c["apiKey"]})

    sonarr, radarr = arr("Sonarr", seerr.get("sonarr")), arr("Radarr", seerr.get("radarr"))
    if sonarr is None and radarr is None:
        raise util.SetupProblem({"seerr:no-server": "Seerr has no Sonarr or Radarr server (Settings > Services): "
                                               "windarr needs at least one"})
    adapters, adapter_problems = clients.build(settings.CLIENT_OPTIONS)
    return {
        "sonarr": sonarr,      # None without Sonarr (movies only)
        "radarr": radarr,      # None without Radarr (TV only)
        "seerr": util.Api("Seerr", f"{settings.SEERR_URL}/api/v1", {"X-Api-Key": seerr["main"]["apiKey"]}),
        "clients": adapters,   # implementation name -> adapter (run() picks the ones in use)
        "client_problems": adapter_problems,   # installed adapters that can't be used (run() reports them)
        "jf": util.Api("Jellyfin", settings.JELLYFIN_URL,   # Jellyfin reads the first header, Emby the second
                  {"Authorization": f'MediaBrowser Token="{seerr["jellyfin"]["apiKey"]}"',
                   "X-Emby-Token": seerr["jellyfin"]["apiKey"]}),
        "cfg": seerr,
    }


def gather(A, st):
    S, R = A.get("sonarr"), A.get("radarr")   # (either may be missing, not both: make_apis)
    t0 = time.time()                   # (before anything is read: titles.snapshot_monitoring)
    d = {
        "_t0": t0,
        "series": S.get("/series") if S else [],
        "tags": {t["label"]: t["id"] for t in S.get("/tag")} if S else {},
        "queue": S.get("/queue", pageSize=5000, includeUnknownSeriesItems="true")["records"] if S else [],
        "roots": root_folders(S, R),
        "rqueue": R.get("/queue", pageSize=5000, includeMovie="true",
                        includeUnknownMovieItems="true")["records"] if R else [],
        "movies": R.get("/movie") if R else [],
        "rtags": {t["label"]: t["id"] for t in R.get("/tag")} if R else {},
        "requests": util.paged(A["seerr"], "/request", sort="modified", filter="all"),
        "played": {},
    }
    # TV requests in Seerr (approved or completed) per series: (requester, created, seasons, owner
    # of the folder Seerr stored with it)
    d["tv_requests"] = {}
    for r in d["requests"]:
        tvdb = (r.get("media") or {}).get("tvdbId")
        if r.get("type") == "tv" and r.get("status") in (2, 5) and tvdb and not r.get("is4k"):
            d["tv_requests"].setdefault(tvdb, []).append(
                (util.requester(r), util.parse_ts(r.get("createdAt")), {x["seasonNumber"] for x in r.get("seasons") or []},
                 util.owner_of(r.get("rootFolder"))))
    uids = st.get("jf_uids") or {}
    for label, cfg in settings.USERS.items():
        if label not in d["tags"]:
            continue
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
    memory = st.setdefault("played_seen", {})
    for label, paths in d["played"].items():
        mem, cur = memory.setdefault(label, {}), set(paths)
        for p in cur:
            if now - mem.get(p, 0) > 86400:
                mem[p] = int(now)
        for p in [p for p, ts in mem.items() if p not in cur and now - ts > settings.PLAYED_MEMORY]:
            mem.pop(p)
    return d


def root_folders(S, R):
    """The volumes' free space: Sonarr's root folders, and Radarr's for volumes (the users', the
    shared one) none of Sonarr's is on (Radarr scans its root folders on every call: not asked
    when it isn't needed)."""
    roots = list(S.get("/rootfolder")) if S else []
    vols = [c["volume"] for c in settings.USERS.values()] + ([settings.SHARED_VOLUME] if settings.SHARED_VOLUME else [])
    missing = [v for v in vols if not any((r.get("path") or "").startswith(v) and r.get("freeSpace") is not None
                                          for r in roots)]
    if R and missing:
        roots = roots + [r for r in R.get("/rootfolder") if (r.get("path") or "").startswith(tuple(missing))]
    return roots


def fingerprint(d):
    vols = tuple(c["volume"] for c in settings.USERS.values())

    def gb(x):
        return round((x or 0) / 1e9)

    fp = {
        "series": [[s["id"], s["tags"], s["monitored"], s["path"],
                    [[x["seasonNumber"], x["monitored"]] +
                     [(x.get("statistics") or {}).get(k, 0) for k in
                      ("episodeCount", "episodeFileCount", "totalEpisodeCount", "sizeOnDisk")]
                     for x in s.get("seasons", [])]] for s in d["series"]],
        "queue": [[q["id"], q.get("episodeId"), q.get("status"), q.get("trackedDownloadState"), gb(q.get("sizeleft"))]
                  for q in d["queue"]],
        "rqueue": [[q["id"], gb(q.get("sizeleft"))] for q in d["rqueue"]
                   if ((q.get("movie") or {}).get("path") or "").startswith(vols)],
        "movies": [[m["id"], m.get("tags"), m.get("monitored"), m.get("hasFile"), m.get("isAvailable"),
                    gb(m.get("sizeOnDisk"))] for m in d["movies"] if (m.get("path") or "").startswith(vols)],
        "roots": [[r["path"], gb(r.get("freeSpace"))] for r in d["roots"] if r["path"].startswith(vols)],
        "played": d["played"],
        "torrents": d.get("torrents_fp"),
        "requests": [[r["id"], r.get("status"), r.get("updatedAt")] for r in d["requests"]],
    }
    return hashlib.sha256(json.dumps(fp, sort_keys=True).encode()).hexdigest()


def seerr_media(A, d):
    """Seerr's media list, fetched once per run (callers that delete entries update the cache)."""
    if "_seerr_media" not in d:
        d["_seerr_media"] = util.paged(A["seerr"], "/media", filter="all")
    return d["_seerr_media"]


def episodes(A, d, sid, fresh=False):
    """Sonarr's episodes (with their files) of a series, fetched once per run. A step that changes
    monitoring before a later step reads it updates these in place (undo_rewatch_monitoring).
    fresh=True: a second copy, fetched when first asked for: the run's list can be minutes old by
    then (an upgrade imported since makes an old path look deleted). set_monitored keeps the
    monitored flags of both copies in line with what the run changes."""
    cache = d.setdefault("_eps_fresh" if fresh else "_eps", {})
    if sid not in cache:
        cache[sid] = A["sonarr"].get("/episode", seriesId=sid, includeEpisodeFile="true")
    return cache[sid]


def set_monitored(d, ids, value):
    """Keep the run's cached episodes in line with a monitoring change just sent to Sonarr: later
    steps read them, and so does the end-of-run snapshot of what's monitored (titles.snapshot_monitoring)."""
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
    """A Sonarr series' folder ("" when unknown), from a map built once per run (titles move only in
    check_shared, before anything asks)."""
    if "_series_path" not in d:
        d["_series_path"] = {s["id"]: s.get("path") or "" for s in d["series"]}
    return d["_series_path"].get(sid, "")


def ep_map(A, d, sid):
    """A series' episodes by id (the run's list, see episodes())."""
    cache = d.setdefault("_ep_map", {})
    if sid not in cache:
        cache[sid] = {e["id"]: e for e in episodes(A, d, sid)}
    return cache[sid]

"""Whose a title is and what's wanted of it: Seerr requests and seasons, shared titles, pruning, season flags and Seerr's labels."""

import time
from datetime import datetime, timezone
from . import settings, util, apps, downloads


def requested_seasons(d, s, eps, user):
    """Seasons of series `s` that `user` asked for in Seerr: their requests, and ones made on their
    behalf (Seerr stored a folder in their space with it); None when there are none (then Sonarr's
    monitoring rules). Someone else's request for a show in this user's library doesn't count.
    A request that covered every season out at the time also covers seasons premiering later;
    one for specific seasons covers only those, until the user is caught up with the show
    (follow_caught_up: then every later season too)."""
    mine = season_requests(d, s, user)
    if not mine:
        return None
    premiere = premieres(eps)
    wanted = set()
    for _, created, seasons, _ in mine:
        wanted |= seasons
        if covers_later(created, seasons, premiere):
            wanted |= {n for n, a in premiere.items() if a is None or a > created}
    after = followed_after(d, s, user)
    if after is not None:
        wanted |= {n for n in premiere if n > after}
    return wanted


def followed_after(d, s, user):
    """The season after which `user` follows show `s` (follow_caught_up), else None."""
    f = (d.get("following") or {}).get(str(s.get("id")))
    return f["after"] if f and f.get("user") == user else None


def wants_new_seasons(d, s, eps, user):
    """Would `user`'s window fetch a season of show `s` that hasn't premiered yet? Yes when there's
    no Seerr request for it (Sonarr's monitoring rules apply), or one covered every season out at
    the time (requested_seasons), or the user follows the show (follow_caught_up)."""
    mine = season_requests(d, s, user)
    premiere = premieres(eps)
    return not mine or followed_after(d, s, user) is not None or any(covers_later(created, seasons, premiere) for _, created, seasons, _ in mine)


def season_requests(d, s, user):
    """`user`'s Seerr requests for show `s` and the ones made on their behalf (a folder in their
    space stored with it), as d["tv_requests"] tuples. Season-less ones are ignored."""
    return [x for x in d["tv_requests"].get(s.get("tvdbId"), []) if x[2] and user in (x[0], x[3])]


def premieres(eps):
    """season number -> first air date (None: no date yet), specials left out."""
    premiere = {}
    for e in eps:
        a = util.parse_ts(e.get("airDateUtc"))
        if e["seasonNumber"] > 0:
            premiere.setdefault(e["seasonNumber"], None)
            if a and (premiere[e["seasonNumber"]] is None or a < premiere[e["seasonNumber"]]):
                premiere[e["seasonNumber"]] = a
    return premiere


def covers_later(created, seasons, premiere):
    """Did a request for `seasons` ask for every season out when it was made (also when nothing had
    aired yet: an upcoming show)? Then it covers seasons premiering later too."""
    return bool(created) and {n for n, a in premiere.items() if a and a <= created} <= seasons


def handle_requests(A, d, st, dry, baseline):
    """Run the series search Seerr would have run, for TV requests of series no window manages: on
    no user's volume, or tagged no-window. (A series on a user's volume is that user's window's job
    even before check_shared has given it their tag.)"""
    if A.get("sonarr") is None:
        return                 # (Seerr takes TV requests only with a Sonarr server)
    done = set(st.get("requests_done", []))
    by_tvdb = {s.get("tvdbId"): s for s in d["series"] if s.get("tvdbId")}
    skip = d["tags"].get(settings.SKIP_TAG)
    for r in d["requests"]:
        rid = r["id"]
        if rid in done:
            continue
        if baseline or r.get("type") != "tv" or r.get("is4k"):
            done.add(rid)
            continue
        status = r.get("status")
        if status == 1:          # pending approval
            continue
        if status in (3, 4):     # declined / failed
            done.add(rid)
            continue
        s = by_tvdb.get((r.get("media") or {}).get("tvdbId"))
        who = (r.get("requestedBy") or {}).get("displayName", "?")
        if not s:
            ts = util.parse_ts(r.get("updatedAt") or r.get("createdAt"))
            if ts and time.time() - ts.timestamp() > settings.REQUEST_GIVEUP:
                util.log(f"Seerr request #{rid} ({who}): series still not in Sonarr after an hour, giving up", dry)
                done.add(rid)
            continue
        if util.owner_of(s.get("path")) in d["tags"] and skip not in s["tags"]:
            done.add(rid)        # the window takes care of it
            continue
        util.log(f"search {s['title']} (new Seerr request #{rid} by {who})", dry)
        if not dry:
            A["sonarr"].call("POST", "/command", body={"name": "SeriesSearch", "seriesId": s["id"]})
        done.add(rid)
    st["requests_done"] = sorted(done)


def owner_waiting(A, d, st, it, is_tv, owner, req_seasons):
    """Is the title's current owner still waiting for more of it? Then it mustn't move.
    Shows: running shows that pick up new seasons, when the owner's window would fetch those
    (wants_new_seasons); monitored episodes outside the seasons just requested (Seerr only
    re-monitors those); episodes our window deferred or paused.
    Movies: it was monitored before this request (snapshot from the previous full run, because
    Seerr sets a requested movie to monitored); without a snapshot, assume waiting."""
    if not is_tv:
        snap, top = st.get("mon_movies"), st.get("mon_movies_max")
        if snap is None or (top is not None and it["id"] > top):
            return True                # (no snapshot, or newer than it: assume waiting)
        return it["id"] in snap
    if it.get("status") in ("continuing", "upcoming") and followed_after(d, it, owner) is not None:
        return True                    # (follows it: whatever Sonarr's new-season setting)
    eps = apps.episodes(A, d, it["id"])
    if it.get("status") in ("continuing", "upcoming") and it.get("monitorNewItems") == "all" \
            and wants_new_seasons(d, it, eps, owner):
        return True
    kept = util.kept_ids(st)
    for e in eps:
        if e["seasonNumber"] > 0 and ((e["monitored"] and e["seasonNumber"] not in req_seasons) or e["id"] in kept):
            return True
    return False


def undo_rewatch_monitoring(A, d, s, req_seasons):
    """Seerr re-monitors the requested seasons in the owner's library. Episodes the owner already
    watched (their file was deleted, per Sonarr history) go back to unmonitored, so nothing gets
    downloaded into a library the requester can't see."""
    deleted = {h.get("episodeId") for h in A["sonarr"].get("/history/series", seriesId=s["id"], eventType=5)}
    ids = [e["id"] for e in apps.episodes(A, d, s["id"])
           if e["seasonNumber"] in req_seasons and e["monitored"] and not e["hasFile"] and e["id"] in deleted]
    if ids:
        A["sonarr"].call("PUT", "/episode/monitor", body={"episodeIds": ids, "monitored": False})
        apps.set_monitored(d, ids, False)   # later steps read the cached list
        util.log(f"  unmonitored {len(ids)} already-watched episodes of {s['title']} again")


def undo_request_monitoring(A, d, st, it, is_tv, req_seasons, dry, who=None):
    """Seerr monitored what a request asked for in the owner's library. When check_shared leaves
    the request there (the requester can't watch it), switch off what wasn't monitored before it,
    so nothing downloads for it: a movie not monitored in the snapshot; a show's episodes of the
    requested seasons without a file that weren't monitored in it or kept by the window, then the
    flag of a requested season with nothing monitored, nothing on disk and nothing kept left. Only
    with a snapshot of the title under MON_SNAP_MAX_AGE old, and only for what existed then
    (ids up to the highest it saw): anything else might be the owner's own, so it's left as it is.
    What's switched off is remembered (st["left_undone"]) so it comes back on if the title is
    moved to the requester `who` later (restore_left_undone). Returns whether it changed something."""
    now = time.time()
    if not is_tv:
        snap, top = st.get("mon_movies"), st.get("mon_movies_max")
        if snap is None or top is None or it["id"] > top or now - st.get("mon_movies_ts", 0) > settings.MON_SNAP_MAX_AGE \
                or it["id"] in snap or not it.get("monitored"):
            return False
        util.log(f"  unmonitor movie {it['title']} again: only the request that was left monitored it", dry)
        if not dry:
            A["radarr"].call("PUT", "/movie/editor", body={"movieIds": [it["id"]], "monitored": False})
            it["monitored"] = False
            remember_left_undone(st, f"movie:{it['id']}", who, [], [])
        return True
    snap = (st.get("mon_eps") or {}).get(str(it["id"]))
    if not isinstance(snap, dict) or now - snap.get("ts", 0) > settings.MON_SNAP_MAX_AGE:
        return False
    kept = util.kept_ids(st)
    before, top = set(snap.get("mon") or ()) | kept, snap.get("max", 0)
    eps = apps.episodes(A, d, it["id"])
    ids = [e["id"] for e in eps if e["seasonNumber"] in req_seasons and e["seasonNumber"] > 0 and e["monitored"]
           and not e.get("hasFile") and e["id"] <= top and e["id"] not in before]
    off = sorted(n for n in req_seasons if n > 0 and any(e["seasonNumber"] == n for e in eps)
                 and not any(e["seasonNumber"] == n and (e["monitored"] and e["id"] not in ids or e.get("hasFile")
                                                         or e["id"] in kept) for e in eps)
                 and any(x["seasonNumber"] == n and x.get("monitored") for x in it.get("seasons", [])))
    if ids:
        util.log(f"  unmonitor {len(ids)} episodes of {it['title']} again: only the request that was left "
                 f"monitored them", dry)
    if off:
        util.log(f"  switch off season(s) {', '.join(f'S{n}' for n in off)} of {it['title']} again: only the "
                 f"request that was left switched them on", dry)
    if dry:
        return bool(ids or off)
    if ids:
        A["sonarr"].call("PUT", "/episode/monitor", body={"episodeIds": ids, "monitored": False})
        apps.set_monitored(d, ids, False)
    if off:
        full = A["sonarr"].get(f"/series/{it['id']}")
        for x in full["seasons"]:
            if x["seasonNumber"] in off:
                x["monitored"] = False
        A["sonarr"].call("PUT", f"/series/{it['id']}", body=full)
        for x in it.get("seasons", []):
            if x["seasonNumber"] in off:
                x["monitored"] = False
    if ids or off:
        remember_left_undone(st, f"tv:{it['id']}", who, ids, off)
    return bool(ids or off)


def remember_left_undone(st, key, who, ids, seasons):
    if who is None:
        return
    rec = st.setdefault("left_undone", {}).setdefault(key, {"user": who, "eps": [], "seasons": []})
    if rec.get("user") != who:
        rec.update(user=who, eps=[], seasons=[])
    rec["eps"] = sorted(set(rec["eps"]) | set(ids))
    rec["seasons"] = sorted(set(rec["seasons"]) | set(seasons))
    rec["ts"] = int(time.time())


def restore_left_undone(A, d, st, dry):
    """What undo_request_monitoring switched off for a left request comes back on once the title
    is in the requester's space (moved there by hand, as the push suggested): their window takes
    it from there. Forgotten when the title is gone or after LEFT_UNDONE_KEEP."""
    left = st.get("left_undone") or {}
    if not left:
        return
    tv = {s["id"]: s for s in d["series"]}
    mv = {m["id"]: m for m in d["movies"]}
    now = time.time()
    for key, rec in list(left.items()):
        kind, _, num = key.partition(":")
        it = (tv if kind == "tv" else mv).get(int(num)) if num.isdigit() else None
        if it is None or now - rec.get("ts", 0) > settings.LEFT_UNDONE_KEEP:
            left.pop(key)
            continue
        if util.owner_of(it.get("path")) != rec.get("user"):
            continue
        util.log(f"monitor {it['title']} again for {rec['user']}: it's in their library now, and their request "
                 f"had been left in someone else's", dry)
        if dry:
            continue
        if kind == "movie":
            A["radarr"].call("PUT", "/movie/editor", body={"movieIds": [it["id"]], "monitored": True})
            it["monitored"] = True
        else:
            if rec.get("eps"):
                A["sonarr"].call("PUT", "/episode/monitor", body={"episodeIds": rec["eps"], "monitored": True})
                apps.set_monitored(d, rec["eps"], True)
            if rec.get("seasons"):
                full = A["sonarr"].get(f"/series/{it['id']}")
                for x in full["seasons"]:
                    if x["seasonNumber"] in rec["seasons"]:
                        x["monitored"] = True
                A["sonarr"].call("PUT", f"/series/{it['id']}", body=full)
                for x in it.get("seasons", []):
                    if x["seasonNumber"] in rec["seasons"]:
                        x["monitored"] = True
        left.pop(key)


def snapshot_monitoring(A, d, st):
    """What's monitored at the end of a full run, for undo_request_monitoring next run: movies
    (mon_movies, as d["movies"] had them at the start of the run, with the highest id then and the
    time) and, per show in a user's space whose episodes this run read, its monitored episodes with
    the highest episode id and the time (mon_eps; the others are dropped: no snapshot, no undo).
    A show or movie a Seerr request changed during the run (Seerr monitors it then) keeps its
    previous entry, which predates that request."""
    now = time.time()
    t0 = d.get("_t0", now)
    touched_tv, touched_mv = set(), set()
    try:                               # (requests changed since the run began: newest first)
        page = A["seerr"].get("/request", take=50, sort="modified", filter="all") if A.get("seerr") else {}
        for r in (page or {}).get("results") or []:
            when = util.parse_ts(r.get("updatedAt") or r.get("createdAt"))
            if when and when.timestamp() >= t0 - 60:
                media = r.get("media") or {}
                (touched_tv if r.get("type") == "tv" else touched_mv).add(
                    media.get("tvdbId") if r.get("type") == "tv" else media.get("tmdbId"))
    except (util.ApiError, util.Outage):
        touched_tv = touched_mv = None   # (can't tell: keep every previous entry, take no new ones)
    old_movies = set(st.get("mon_movies") or ())
    if touched_mv is None:
        pass
    else:
        mon = set()
        for m in d["movies"]:
            if m.get("tmdbId") in touched_mv:
                if m["id"] in old_movies:
                    mon.add(m["id"])
            elif m.get("monitored"):
                mon.add(m["id"])
        st["mon_movies"] = sorted(mon)
        st["mon_movies_max"] = max((m["id"] for m in d["movies"]), default=0)
        st["mon_movies_ts"] = int(t0)
    old = st.get("mon_eps") or {}
    mine = {s["id"]: s for s in d["series"] if util.owner_of(s.get("path")) in settings.USERS}
    snap = {}
    for sid, eps in (d.get("_eps") or {}).items():
        if sid not in mine:
            continue
        if touched_tv is None or mine[sid].get("tvdbId") in touched_tv:
            if isinstance(old.get(str(sid)), dict):
                snap[str(sid)] = old[str(sid)]   # (changed by a request during the run: the one before)
            continue
        snap[str(sid)] = {"mon": sorted(e["id"] for e in eps if e.get("monitored") and e["seasonNumber"] > 0),
                          "max": max((e["id"] for e in eps), default=0), "ts": int(t0)}
    st["mon_eps"] = snap




def episode_history(A, d, sid):
    """Sonarr's history of series `sid` (every event), fetched once per run: episode id -> records."""
    cache = d.setdefault("_hist", {})
    if sid not in cache:
        by_ep = {}
        for h in A["sonarr"].get("/history/series", seriesId=sid) or []:
            by_ep.setdefault(h.get("episodeId"), []).append(h)
        cache[sid] = by_ep
    return cache[sid]


def skipped(d, s):
    """Tagged no-window: left to Sonarr."""
    skip = (d.get("tags") or {}).get(settings.SKIP_TAG)
    return skip is not None and skip in (s.get("tags") or [])


def load_following(d, st):
    """d["following"] for this run: the saved follows (follow_caught_up), before any step reads them
    (check_shared mustn't move a followed show; requested_seasons counts its later seasons)."""
    d["following"] = dict(st.get("following", {})) if settings.FOLLOW_SEASONS else {}


def follow_caught_up(A, d, st, dry):
    """Like Sonarr's "monitor new seasons", for a show requested season by season: once its user is
    caught up, they follow it, and every later season counts as requested (requested_seasons),
    seasons Sonarr adds later too. Caught up: their requests include the newest season that has
    aired, and every aired episode of their requested seasons was played (on disk, or deleted
    after playing it: a deleted file only counts if Jellyfin had it played) with nothing still
    wanted of it (not monitored without a file, deferred, paused or queued). Downloaded or deleted
    is not watched. Following stops when the show leaves their space or they drop it. Off unless
    [seerr] follow_new_seasons is on (then the saved follows are forgotten). Updates d["following"]
    (load_following) in place, so a failure partway keeps the saved follows; kept unless a dry run."""
    if not settings.FOLLOW_SEASONS:
        d["following"] = {}
        if not dry:
            st.pop("following", None)  # (turned on again later: nothing stale comes back)
        return
    if A.get("sonarr") is None:
        return
    if "following" not in d:
        load_following(d, st)
    following = d["following"]
    dropped = st.get("dropped", {})
    kept = util.kept_ids(st)
    queued = {q.get("episodeId") for q in d.get("queue", [])}
    now = time.time()
    for s in d["series"]:
        key, owner = str(s["id"]), util.owner_of(s.get("path"))
        gave_up = (dropped.get(key) or {}).get("user") == owner
        cur = following.get(key)
        if cur and (cur["user"] != owner or gave_up):
            util.log(f"no longer following {s['title']} for {cur['user']}: "
                     f"{'dropped' if gave_up else 'not in their space anymore'}", dry)
            following.pop(key)
            cur = None
        if cur or gave_up or owner not in settings.USERS or s.get("status") not in ("continuing", "upcoming") \
                or skipped(d, s) or not season_requests(d, s, owner):
            continue                   # (no request at all: Sonarr's monitoring rules already apply)
        eps = apps.episodes(A, d, s["id"])
        req = requested_seasons(d, s, eps, owner) or set()
        aired = [e for e in eps if e["seasonNumber"] > 0 and e.get("airDateUtc")
                 and util.parse_ts(e["airDateUtc"]).timestamp() <= now]
        if not aired or max(e["seasonNumber"] for e in aired) not in req:
            continue
        mine = [e for e in aired if e["seasonNumber"] in req]
        if any(e["id"] in queued or e["id"] in kept or (e["monitored"] and not apps.ep_on_disk(e)) for e in mine):
            continue                   # still wanted
        played = set(d.get("played", {}).get(owner, [])) | set(st.get("played_seen", {}).get(owner, {}))

        def was_played(e):
            paths = [(e.get("episodeFile") or {}).get("path")] if e.get("hasFile") else []
            if not apps.ep_on_disk(e):  # deleted: the paths its files had (Sonarr's deletion records)
                paths += [h.get("sourceTitle") for h in episode_history(A, d, s["id"]).get(e["id"], [])
                          if h.get("eventType") in ("episodeFileDeleted", 5)]
            return any(p and util.nfc(p) in played for p in paths)

        if not all(was_played(e) for e in mine):
            continue
        newest = max(e["seasonNumber"] for e in aired)
        following[key] = {"user": owner, "after": newest, "title": s["title"], "ts": int(now)}
        util.log(f"{owner}: caught up with {s['title']} (S{newest} is the newest out): following it, "
                 f"later seasons get fetched like requested ones", dry)
    if not dry:
        st["following"] = dict(following)


def monitor_later_seasons(A, d, st, dry):
    """A Seerr request for every season out at the time also covers seasons premiering later
    (requested_seasons), but Seerr monitors only the seasons it lists: one already announced then
    stays unmonitored, and the window never fetches it. Monitor such a season of a show on a user's
    volume while it hasn't premiered (nothing in it can have been watched yet): no files, none
    deferred or paused, and the show not dropped by its user nor tagged no-window. For a show its
    user follows (follow_caught_up), a season after the one they caught up with also once it has
    premiered (Sonarr may add a season only when it's out), if none of its episodes was ever in
    Sonarr's history (grabbed, imported, deleted). The window then holds no space for a season
    until its episodes come within future_days. Off unless [seerr] follow_new_seasons is on: it
    monitors what Seerr chose not to. Episodes first, then the season's flag, so a failure in
    between leaves something the next run finishes."""
    if not settings.FOLLOW_SEASONS or A.get("sonarr") is None:
        return
    now = time.time()
    kept = util.kept_ids(st)
    dropped = st.get("dropped", {})
    for s in d["series"]:
        owner = util.owner_of(s.get("path"))
        if owner not in settings.USERS or not s.get("monitored") or skipped(d, s) \
                or s.get("status") not in ("continuing", "upcoming") \
                or (dropped.get(str(s["id"])) or {}).get("user") == owner:
            continue
        cands = [x["seasonNumber"] for x in s.get("seasons", []) if x["seasonNumber"] > 0 and not x["monitored"]
                 and not (x.get("statistics") or {}).get("episodeFileCount")]
        if not cands or not season_requests(d, s, owner):
            continue
        eps = apps.episodes(A, d, s["id"])
        req = requested_seasons(d, s, eps, owner) or set()
        after = followed_after(d, s, owner)
        on = {}
        for n in cands:
            se = [e for e in eps if e["seasonNumber"] == n]
            if n not in req or not se or any(e["hasFile"] or e["id"] in kept for e in se):
                continue
            if any(e["monitored"] for e in se) and not all(e["monitored"] for e in se):
                continue                           # partly monitored: the window's doing
            if any(a and a.timestamp() <= now for a in (util.parse_ts(e.get("airDateUtc")) for e in se)):
                # premiered: an unmonitored episode may have been watched; not if it never was here
                hist = episode_history(A, d, s["id"]) if after is not None and n > after else None
                if hist is None or any(hist.get(e["id"]) for e in se):
                    continue
            on[n] = se
        if not on:
            continue
        why = "they follow the show" if after is not None else "their Seerr request covers seasons that come later"
        util.log(f"monitor season(s) {', '.join(f'S{n}' for n in sorted(on))} of {s['title']} ({owner}'s): "
            f"{why}", dry)
        if dry:
            continue
        ids = [e["id"] for se in on.values() for e in se]
        A["sonarr"].call("PUT", "/episode/monitor", body={"episodeIds": ids, "monitored": True})
        for se in on.values():
            for e in se:
                e["monitored"] = True              # later steps read the run's data
        full = A["sonarr"].get(f"/series/{s['id']}")
        for x in full["seasons"]:
            if x["seasonNumber"] in on:
                x["monitored"] = True
        A["sonarr"].call("PUT", f"/series/{s['id']}", body=full)
        for x in s.get("seasons", []):
            if x["seasonNumber"] in on:
                x["monitored"] = True


def fix_season_flags(A, d, st, dry):
    """Seerr's Sonarr sync shows a season as "processing" whenever Sonarr has it monitored with no
    files, but Sonarr leaves a season monitored after its episodes were watched (and unmonitored).
    Keep the flags meaning "wanted": switch a season off when all its episodes are unmonitored
    with no file, and either it's fully watched (last episode aired 30+ days ago), or the show is
    on a user's volume and its user didn't request that season in Seerr. Never for seasons holding
    episodes the window deferred or paused. Only seasons whose episodes are all unmonitored
    already are switched off; Seerr switches a season on again when someone requests it."""
    cutoff = datetime.now(timezone.utc).timestamp() - 30 * 86400
    kept = util.kept_ids(st)
    for s in d["series"]:
        cands = [x["seasonNumber"] for x in s.get("seasons", []) if x["seasonNumber"] > 0 and x["monitored"]
                 and not (x.get("statistics") or {}).get("episodeFileCount")
                 and not (x.get("statistics") or {}).get("episodeCount")
                 and not (x.get("statistics") or {}).get("nextAiring")]
        if not cands:
            continue
        owner = util.owner_of(s.get("path"))
        eps = apps.episodes(A, d, s["id"])
        req = requested_seasons(d, s, eps, owner) if owner in settings.USERS else None
        off = []
        for n in cands:
            se = [e for e in eps if e["seasonNumber"] == n]
            if not se or any(e["monitored"] or e["hasFile"] or e["id"] in kept for e in se):
                continue
            airs = [util.parse_ts(e.get("airDateUtc")) for e in se]
            watched = all(airs) and max(a.timestamp() for a in airs) < cutoff
            unrequested = owner in settings.USERS and req is not None and n not in req
            if watched or unrequested:
                off.append(n)
        if not off:
            continue
        util.log(f"switch off season(s) {', '.join(f'S{n}' for n in off)} of {s['title']} ({owner or 'no user'}'s): "
            f"nothing in them is wanted anymore, so Seerr shouldn't show them as processing", dry)
        if not dry:
            full = A["sonarr"].get(f"/series/{s['id']}")
            for x in full["seasons"]:
                if x["seasonNumber"] in off:
                    x["monitored"] = False
            A["sonarr"].call("PUT", f"/series/{s['id']}", body=full)
            for x in s.get("seasons", []):
                if x["seasonNumber"] in off:
                    x["monitored"] = False     # (tidy_seerr_deleted reads it next)


def tidy_seerr_deleted(A, d, dry):
    """Stale Seerr labels of titles with nothing on disk, so nobody sees them: a title still in
    Radarr/Sonarr on a user's volume only gets its "deleted" label reset (its requests stay: the
    window uses them; it goes for good when it's pruned). One that no window manages (on no
    user's volume) is cleared when Seerr shows it as "deleted", or as "processing" while nothing
    is waiting (no monitored season / unmonitored movie); one gone from Radarr/Sonarr is cleared
    when Seerr shows it as "deleted".
    Entries Seerr touched in the last hour are skipped: a request approved during this run isn't
    in the Radarr/Sonarr data fetched at its start and would look like a leftover."""
    media = apps.seerr_media(A, d)
    recent = datetime.now(timezone.utc).timestamp() - 3600
    tv = {s["tvdbId"]: s for s in d["series"] if s.get("tvdbId")}
    mv = {m["tmdbId"]: m for m in d["movies"] if m.get("tmdbId")}
    for m in media:
        if m.get("status") not in (3, 7):   # 3 = processing, 7 = deleted (the whole title)
            continue
        touched = util.parse_ts(m.get("updatedAt"))
        if touched is None or touched.timestamp() > recent:
            continue                        # possibly a request from this very minute: next time
        is_tv = m["mediaType"] == "tv"
        it = tv.get(m.get("tvdbId")) if is_tv else mv.get(m.get("tmdbId"))
        if it:
            if util.has_files(it, is_tv):
                continue
            if util.owner_of(it.get("path")) in settings.USERS:
                # still in Radarr/Sonarr on a user's volume (e.g. a running show kept for new
                # seasons): reset the label only, keeping the requests (the window uses them)
                if m["status"] == 7:
                    util.log(f"reset \"deleted\" label of {it['title']} in Seerr to unknown (requests kept)", dry)
                    if not dry:
                        A["seerr"].call("POST", f"/media/{m['id']}/unknown", body={})
                continue
            if m["status"] == 3 and (any(x["monitored"] for x in it.get("seasons", []) if x["seasonNumber"] > 0)
                                     if is_tv else it.get("monitored")):
                continue                    # really waiting for it: "processing" is right
        elif m["status"] != 7:
            continue                      # not in Radarr/Sonarr: only clear "deleted" ones
        title = (it or {}).get("title") or f"{m['mediaType']} tmdb {m.get('tmdbId')}"
        label = "deleted" if m["status"] == 7 else "processing"
        util.log(f"clear \"{label}\" {title} in Seerr (entry {m['id']}; nothing on disk or coming)", dry)
        if not dry:
            A["seerr"].call("DELETE", f"/media/{m['id']}")


def check_shared(A, d, st, dry):
    """Sonarr/Radarr hold a title once, in one folder. When a new Seerr request comes from someone
    whose library the title isn't in:
      - if it has nothing on disk (e.g. the owner watched it and Media Cleaner deleted it), move it
        to the requester: the folder and quality profile Seerr stored with the request, their tag.
        Downloads already started into the old folder (Radarr searches right away) are removed;
        the requester's window fetches it again into their folder;
      - otherwise it's genuinely shared: push a notification once (they can't watch it there).
    Titles in no user's space are left alone. Then tags follow where a title is: a user's tag is
    removed from titles not in their space (they'd split its downloads over two users' download
    clients) and added to titles in it (Seerr's override rules, which tag requests, skip admins). The first
    run only records what's already there.
    Sets d["_moved"] once something moved (the windows then wait for the next run)."""
    first = "shared_seen" not in st
    seen_keys = set(st.get("shared_seen", []))
    tv = {s.get("tvdbId"): s for s in d["series"] if s.get("tvdbId")}
    mv = {m.get("tmdbId"): m for m in d["movies"] if m.get("tmdbId")}
    msgs, moved = [], set()

    oldest_first = sorted(d["requests"], key=lambda r: r.get("createdAt") or "")

    def requests():   # oldest first: when two users ask for the same title, the first one gets it
        for r in oldest_first:
            if r.get("status") not in (2, 5) or r.get("is4k"):
                continue
            media, is_tv = r.get("media") or {}, r.get("type") == "tv"
            it = tv.get(media.get("tvdbId")) if is_tv else mv.get(media.get("tmdbId"))
            if it:
                yield r, is_tv, it, f"{r.get('type')}:{r['id']}"

    # a request made while the title was in the requester's own library is settled: mark it before
    # anything moves, or once the title moved to someone else, this old request would look like a
    # new one from another user (and move it back)
    seen_keys |= {key for r, _, it, key in requests() if util.requester(r) == util.owner_of(it.get("path"))}
    for r, is_tv, it, key in requests():
        who, o = util.requester(r), util.owner_of(it.get("path"))
        if who == o or key in seen_keys or o is None:
            continue
        seen_keys.add(key)
        if first:
            continue
        name = (r.get("requestedBy") or {}).get("displayName") or who
        on_disk = util.has_files(it, is_tv)
        req_seasons = {x["seasonNumber"] for x in r.get("seasons") or []}

        def leave(msg, undo=True):
            """Not moved: tell, run no search for the request (handle_requests), and undo Seerr's
            monitoring for it: what wasn't monitored before it, and what the owner already watched."""
            msgs.append(msg)
            st.setdefault("requests_done", []).append(r["id"])
            if undo:
                undo_request_monitoring(A, d, st, it, is_tv, req_seasons, dry, who)
                if is_tv and not dry:
                    undo_rewatch_monitoring(A, d, it, req_seasons)

        if (is_tv, it["id"]) in moved:
            # two users asked for it at once: the first one got it. No undo_rewatch_monitoring: the
            # episodes it would unmonitor are the ones the new owner just asked for
            leave(f"{name} requested {it['title']} ({it.get('year')}), but it was just moved to {o}'s "
                  f"library for {o}'s request, so {name} can't watch it there. Left there; nothing "
                  f"downloaded for {name}'s request.", undo=False)
            continue
        waiting = owner_waiting(A, d, st, it, is_tv, o, req_seasons)
        if on_disk or waiting:
            leave(f"{name} requested {it['title']} ({it.get('year')}), but it's in {o}'s library "
                  f"({it.get('path')}"
                  + ("" if on_disk else f"; {o} is still waiting for more of it")
                  + f"), so {name} can't watch it there. Left where it is; nothing downloaded for "
                  f"this request.")
            continue
        app = "sonarr" if is_tv else "radarr"
        srv = apps.default_server(A["cfg"][app])
        anime = is_tv and it.get("seriesType") == "anime"
        root = r.get("rootFolder") or (anime and srv.get("activeAnimeDirectory")) or srv["activeDirectory"]
        # only to one of the app's own root folders (the setup check wants one in every user's space)
        roots = d.setdefault("_app_roots", {})
        if app not in roots:
            roots[app] = {(x.get("path") or "").rstrip("/") for x in A[app].get("/rootfolder")} - {""}
        if root.rstrip("/") not in roots[app]:
            leave(f"{name} requested {it['title']} ({it.get('year')}), which is in {o}'s library with "
                  f"nothing on disk, but the folder Seerr stored with the request ({root}) isn't one of "
                  f"{app.capitalize()}'s root folders, so it wasn't moved. Move it by hand, or check "
                  f"{name}'s override rules in Seerr.")
            continue
        if who in settings.USERS and not util.in_folders(root, [settings.USERS[who]["volume"]]):
            leave(f"{name} requested {it['title']} ({it.get('year')}), which is in {o}'s library with "
                  f"nothing on disk, but Seerr stored no folder in {name}'s space with the request, so "
                  f"it wasn't moved. Move it by hand, or check {name}'s override rules in Seerr.")
            continue
        profile = r.get("profileId") or (anime and srv.get("activeAnimeProfileId")) or srv["activeProfileId"]
        tags = d["tags"] if is_tv else d["rtags"]
        managed = {tags[l] for l in settings.USERS if l in tags}
        new_tags = [t for t in it.get("tags") or [] if t not in managed] + ([tags[who]] if who in tags else [])
        new_path = root.rstrip("/") + "/" + it["path"].rstrip("/").split("/")[-1]
        qrecs = [q for q in (d["queue"] if is_tv else d["rqueue"])
                 if q.get("seriesId" if is_tv else "movieId") == it["id"]]
        util.log(f"move {'show' if is_tv else 'movie'} {it['title']} from {o}'s library to {name}'s "
            f"({new_path}): {name} requested it and it has nothing on disk"
            + (f"; removing {len({downloads.dl_key(q) for q in qrecs})} download(s) already started "
               f"into the old folder" if qrecs else ""), dry)
        if not dry:
            api_path = f"/series/{it['id']}" if is_tv else f"/movie/{it['id']}"
            full = A[app].get(api_path)
            full.update(path=new_path, rootFolderPath=root, qualityProfileId=profile, tags=new_tags)
            A[app].call("PUT", api_path, {"moveFiles": "false"}, body=full)
            d["_moved"] = True   # even if what follows fails: the windows must wait for settled data
            done = set()
            for q in qrecs:
                if downloads.dl_key(q) not in done:
                    done.add(downloads.dl_key(q))
                    downloads.dequeue(A[app], q["id"])
        if qrecs:                      # (removed: later steps mustn't see them, under the new path)
            gone = {id(q) for q in qrecs}
            key = "queue" if is_tv else "rqueue"
            d[key][:] = [q for q in d[key] if id(q) not in gone]
        it.update(path=new_path, tags=new_tags, qualityProfileId=profile)
        moved.add((is_tv, it["id"]))
    ids = {f"{r.get('type')}:{r['id']}" for r in d["requests"]}   # (all of them: gather reads every page)
    for m in msgs:                     # (pushed before they're remembered as seen: a failing tag pass
        util.log(m, dry)               # below mustn't lose them)
    if msgs and not dry:
        util.notify("windarr: request for a title in someone else's library", "\n".join(msgs))
    st["shared_seen"] = sorted(seen_keys & ids)

    for app, items, tags, kind, editor, idfield in (
            ("sonarr", d["series"], d["tags"], "show", "/series/editor", "seriesIds"),
            ("radarr", d["movies"], d["rtags"], "movie", "/movie/editor", "movieIds")):
        user_of = {tags[l]: l for l in settings.USERS if l in tags}
        to_add = {}   # user -> titles in their space without their tag (one call per user)
        for it in items:
            o = util.owner_of(it.get("path"))
            if o in tags and tags[o] not in (it.get("tags") or []):
                to_add.setdefault(o, []).append(it)
            bad = [t for t in it.get("tags") or [] if t in user_of and user_of[t] != o]
            if not bad:
                continue
            util.log(f"remove tag {', '.join(user_of[t] for t in bad)} from {kind} {it['title']}: "
                f"it's in {o or 'no user'}'s library", dry)
            if not dry:
                A[app].call("PUT", editor, body={idfield: [it["id"]], "tags": bad, "applyTags": "remove"})
            it["tags"] = [t for t in it["tags"] if t not in bad]
        for o, its in sorted(to_add.items()):
            names = "; ".join(sorted(x["title"] for x in its))
            util.log(f"add tag {o} to {len(its)} {kind}(s) in {o}'s library: {names[:300]}"
                + ("..." if len(names) > 300 else ""), dry)
            if not dry:
                A[app].call("PUT", editor, body={idfield: [x["id"] for x in its], "tags": [tags[o]], "applyTags": "add"})
            for x in its:
                x["tags"] = (x.get("tags") or []) + [tags[o]]

    d["_shared_done"] = True   # every request looked at: run() may refresh the mon_movies snapshot


def prune_empty(A, d, st, dry):
    """Remove empty leftovers on the users' volumes from Radarr/Sonarr once they've stayed empty
    for PRUNE_AFTER: movies that are unmonitored with no file, and shows with
    no files, no monitored episodes (specials aside) and nothing we deferred, unless they're still
    running and set to monitor new seasons, followed by their user (d["following"]: run after
    follow_caught_up), or requested by them in a way that covers later seasons. Files aren't touched (there
    are none) and no import exclusion is added, so they can be requested again."""
    if settings.PRUNE_AFTER <= 0:
        return                         # [prune] after_days = 0: never
    seen_since = st.setdefault("prune_seen", {})
    keep_ids = util.kept_ids(st)
    queued_s = {q.get("seriesId") for q in d["queue"]}
    queued_m = {q.get("movieId") for q in d["rqueue"]}
    cands = {}
    for m in d["movies"]:
        if util.owner_of(m.get("path")) in settings.USERS and not m.get("monitored") and not m.get("hasFile") \
                and m["id"] not in queued_m:
            cands[f"movie:{m['id']}"] = ("radarr", m)
    for s in d["series"]:
        if util.owner_of(s.get("path")) not in settings.USERS or util.has_files(s, True) or s["id"] in queued_s:
            continue
        owner = util.owner_of(s.get("path"))
        running = s.get("status") in ("continuing", "upcoming")
        if running and (s.get("monitorNewItems") == "all" or followed_after(d, s, owner) is not None):
            continue                   # (waits for new seasons: Sonarr's setting, or its user follows it)
        eps = apps.episodes(A, d, s["id"])
        if running and season_requests(d, s, owner) and wants_new_seasons(d, s, eps, owner):
            continue                   # (its user's request covers seasons that come later)
        # a monitored special doesn't count: the windows leave specials to Sonarr, and one nobody
        # ever finds would keep the show forever (e.g. a request that included season 0)
        if any(e.get("hasFile") or e["id"] in keep_ids or (e.get("monitored") and e["seasonNumber"] > 0)
               for e in eps):
            continue
        cands[f"series:{s['id']}"] = ("sonarr", s)
    now = time.time()
    for key in list(seen_since):
        if key not in cands:
            seen_since.pop(key)
    removed = 0
    for key, (app, it) in sorted(cands.items()):
        first = seen_since.setdefault(key, now)
        if now - first < settings.PRUNE_AFTER or removed >= settings.MAX_PRUNE_PER_RUN:
            continue
        kind = "movie" if app == "radarr" else "show"
        util.log(f"remove empty {kind} {it['title']} ({it.get('year')}) from {app.capitalize()} "
            f"({util.owner_of(it.get('path'))}'s, empty for {(now - first) / 86400:.0f}+ days)", dry)
        if not dry:
            A[app].call("DELETE", f"/{'movie' if app == 'radarr' else 'series'}/{it['id']}",
                        {"deleteFiles": "false", "addImportExclusion": "false",
                         "addImportListExclusion": "false"})
            seen_since.pop(key, None)
            lst = d["movies"] if app == "radarr" else d["series"]
            lst[:] = [x for x in lst if x["id"] != it["id"]]
        clear_seerr(A, d, app, it, dry)
        removed += 1


def clear_seerr(A, d, app, it, dry):
    """Seerr's "Clear Data" for a pruned title: drops its Seerr entry with its requests, so it
    shows as never requested (instead of "Deleted") and leaves the requester's list."""
    if not it.get("tmdbId" if app == "radarr" else "tvdbId"):
        return
    media = apps.seerr_media(A, d)
    if app == "radarr":
        hit = [m for m in media if m.get("mediaType") == "movie" and m.get("tmdbId") == it.get("tmdbId")]
    else:
        hit = [m for m in media if m.get("mediaType") == "tv" and m.get("tvdbId") == it.get("tvdbId")]
    for m in hit:
        util.log(f"  clear {it['title']} in Seerr (entry {m['id']}, with its requests)", dry)
        if not dry:
            A["seerr"].call("DELETE", f"/media/{m['id']}")
        d["_seerr_media"] = [x for x in d["_seerr_media"] if x["id"] != m["id"]]   # (a dry run too: not again)

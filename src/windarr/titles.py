"""What's wanted of a user's titles: Seerr requests and seasons, following, pruning, season flags and Seerr's labels.
Each step works on one user's data (apps.gather_user: d["user"] is whose): everything in their
instances is theirs."""

import time
from datetime import datetime, timezone
from . import settings, util, apps


def requested_seasons(d, s, eps, user):
    """Seasons of series `s` that the Seerr requests for it in this user's instance asked for (who
    made them doesn't matter: apps.owner_of_request); None when there are none (then Sonarr's
    monitoring rules). A request that covered every season out at the time also covers seasons premiering later;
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
    """The season after which `user` follows show `s` (follow_caught_up), else None. (d["following"]
    is theirs: from their own state. A record from 0.6 may still name a user: not read.)"""
    f = (d.get("following") or {}).get(str(s.get("id")))
    return f["after"] if f else None


def wants_new_seasons(d, s, eps, user):
    """Would `user`'s window fetch a season of show `s` that hasn't premiered yet? Yes when there's
    no Seerr request for it (Sonarr's monitoring rules apply), or one covered every season out at
    the time (requested_seasons), or the user follows the show (follow_caught_up)."""
    mine = season_requests(d, s, user)
    premiere = premieres(eps)
    return not mine or followed_after(d, s, user) is not None or any(covers_later(created, seasons, premiere) for _, created, seasons, _ in mine)


def season_requests(d, s, user):
    """The Seerr requests for show `s` in this user's instance (d["tv_requests"] tuples: every one
    there is `user`'s want). Season-less ones are ignored."""
    return [x for x in d["tv_requests"].get(s.get("tvdbId"), []) if x[2]]


def in_space(d, it):
    """Is title `it` stored in the space of the user whose data `d` is? One that isn't is a setup
    problem (their root folders belong in their space): no step of theirs acts on it."""
    label = d.get("user")
    return label in settings.USERS and (it.get("path") or "").startswith(settings.USERS[label]["volume"])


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
    """Run the series search Seerr would have run, for TV requests (in this user's instance) of
    series tagged no-window: every other series is the window's job (one outside the user's space
    is left alone and pushed once, window.stray_titles: not searched either)."""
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
        if status == 3:          # declined
            done.add(rid)
            continue
        if status == 4:          # failed: it may still be sent on (route_requests, or by hand in Seerr)
            continue
        s = by_tvdb.get((r.get("media") or {}).get("tvdbId"))
        who = (r.get("requestedBy") or {}).get("displayName", "?")
        if not s:
            ts = util.parse_ts(r.get("updatedAt") or r.get("createdAt"))
            if ts and time.time() - ts.timestamp() > settings.REQUEST_GIVEUP:
                util.log(f"Seerr request #{rid} ({who}): series still not in Sonarr after an hour, giving up", dry)
                done.add(rid)
            continue
        if skip is None or skip not in s["tags"]:
            done.add(rid)        # the window takes care of it
            continue
        util.log(f"search {s['title']} (new Seerr request #{rid} by {who})", dry)
        if not dry:
            A["sonarr"].call("POST", "/command", body={"name": "SeriesSearch", "seriesId": s["id"]})
        done.add(rid)
    st["requests_done"] = sorted(done)


def requester(r):
    """The windarr user who made Seerr request `r` (by Seerr user id), else None."""
    uid = (r.get("requestedBy") or {}).get("id")
    return next((label for label, cfg in settings.USERS.items() if cfg["seerr_id"] == uid), None)


def route_requests(A, shared, st, dry):
    """Failed Seerr requests with no destination: SeerrNG marks one it couldn't send anywhere (no
    default server for its type, which with one instance per user there shouldn't be) with
    failureReason "service_unavailable"; only those are routed (stock Seerr's requests, and ones
    that failed for another reason, have no such marker: left alone). Each goes to its requester's
    own server for that app (PUT /request/{id} with mediaType and serverId: Seerr approves it again
    and sends it there, with that instance's default quality profile, root folder and tags: Seerr's
    override rules only run when a request is made). Only tv and movie requests, not 4K, of a
    windarr user with an instance for the type. A tv request's body carries its own seasons
    (SeerrNG refuses one without: "Missing seasons"); one with no seasons can only be refused, so
    it isn't sent: pushed as a refusal, and so is one that asks for single episodes (SeerrNG's partial
    requests: sending its seasons would make them whole). With a default server for the type it's
    left alone too. Seerr answering with a 5xx (e.g. "Try again later"): tried again next full run,
    no push.
    Routed: Seerr's answer is the request, approved, at that server. It stays in the run's request
    list as gathered (failed: still open, so its requester keeps their share in the title,
    apps.who_has, and nothing this run takes it as approved: Seerr sends it to Sonarr/Radarr only
    after answering, so a search now would come before its seasons are monitored); the next run
    sees it approved; only its updatedAt is set to now in the run's data, so its media row counts as
    just changed (row_touched: no tidy clears it this run). Any other
    answer is a refusal: one push per request (st["route_pushed"], request ids, kept while they're
    still failed without a destination), tried again every full run. A run-level step, on full
    runs only. A dry run says what it would send. Returns the routed request ids."""
    users, routed, pushed = A["users"], set(), set(st.get("route_pushed") or [])
    stuck, msgs = set(), []
    for r in shared["requests"]:
        app = apps.MEDIA_APPS.get(r.get("type"))
        if app is None or r.get("is4k") or r.get("status") != 4 or r.get("serverId") is not None \
                or r.get("failureReason") != "service_unavailable":
            continue
        if any(s.get("isDefault") and not s.get("is4k") for s in (A["cfg"].get(app) or [])):
            continue                   # (it could have gone to the default: it failed for another reason)
        who = requester(r)
        sid = (users.get(who) or {}).get(f"{app}_id")
        if who is None or (users.get(who) or {}).get(app) is None or sid is None:
            continue
        what = f"request #{r['id']} ({r['type']}, by {who})"
        body = {"mediaType": r["type"], "serverId": sid}
        why = None
        if r["type"] == "tv":
            body["seasons"] = sorted({x["seasonNumber"] for x in r.get("seasons") or [] if "seasonNumber" in x})
            if not body["seasons"]:
                why = "it has no seasons"
            elif any(x.get("episodeNumbers") for x in r.get("seasons") or []):
                why = "it asks for single episodes, which windarr's routing would turn into whole seasons"
        util.log(f"send Seerr {what} to {who}'s {app.capitalize()}: it has no destination"
                 + (f" (not sent: {why})" if why else ""), dry)
        if dry:
            continue
        if why is None:
            try:
                ans = A["seerr"].call("PUT", f"/request/{r['id']}", body=body)
            except util.ApiError as e:
                if isinstance(e.status, int) and 500 <= e.status < 600:   # (e.g. "Try again later": not a refusal)
                    util.log(f"  Seerr couldn't take it now, tried again next full run: {str(e)[:150]}")
                    continue
                ans, why = None, str(e)[:120]
            else:
                ok = isinstance(ans, dict) and ans.get("status") == 2 and ans.get("serverId") == sid
                if not ok:             # (a 2xx that didn't approve it, e.g. "No seasons available to request")
                    why = (ans.get("message") if isinstance(ans, dict) else None) or "Seerr didn't approve it"
                elif r["type"] == "tv":    # (approved, but another request covers some of its seasons)
                    got = {x.get("seasonNumber") for x in ans.get("seasons") or []}
                    left = [n for n in body["seasons"] if n not in got]
                    if got and left:
                        util.log(f"  (Seerr left out season(s) {', '.join(map(str, left))}: another request "
                                 f"covers them)")
            if why is not None:
                util.log(f"  Seerr refused it: {why[:150]}")
            else:                      # (its media row just changed: its requester's tidy leaves it, row_touched)
                r["updatedAt"] = util.utc_iso(time.time())
        if why is not None:
            stuck.add(r["id"])
            if r["id"] not in pushed:
                msgs.append(f"Seerr {what} failed and has no destination, and windarr couldn't send it to {who}'s "
                            f"{app.capitalize()}: {why}. Look at it in Seerr (Requests): give it a destination, or "
                            f"delete it.")
            continue
        routed.add(r["id"])
    if msgs:
        util.notify("windarr: a request has no destination", "\n".join(msgs))
    if not dry:
        keep = sorted(pushed & {r["id"] for r in shared["requests"] if r.get("status") == 4
                                and r.get("serverId") is None} | stuck)
        if keep:
            st["route_pushed"] = keep
        else:
            st.pop("route_pushed", None)
    return routed


def misrouted_requests(A, shared, data, st, dry):
    """Requests that reached another user's instance: a tv or movie request (not 4K, not declined)
    whose destination is one windarr user's instance (its serverId:
    apps.owner_of_request) made by another windarr user who isn't a Seerr admin: they can't watch it
    there (a pending one: once approved). One push per request (st["misrouted_seen"]: request ids
    looked at, pushed or an admin's,
    kept while they're still where they are). It looks only at where a request is, so it holds
    whichever way Seerr routes; nothing is changed. An admin may send a request anywhere: whether
    a requester is one is asked (GET /user) only for a request not looked at yet. A dry run says
    them and remembers nothing. Seerr answering with an error: logged, tried again next run."""
    seen = set(st.get("misrouted_seen") or [])
    cands = []
    for r in shared["requests"]:
        if r.get("type") not in apps.MEDIA_APPS or r.get("is4k") or r.get("status") == 3 \
                or r.get("serverId") is None:
            continue
        owner, who = apps.owner_of_request(r, A["users"]), requester(r)
        if owner is not None and who is not None and who != owner:
            cands.append((r, who, owner))
    admins, msgs, judged = {}, [], set()
    for r, who, owner in cands:
        if r["id"] in seen:
            judged.add(r["id"])
            continue
        if who not in admins:
            try:
                admins[who] = util.is_admin(A["seerr"].get(f"/user/{settings.USERS[who]['seerr_id']}"))
            except util.ApiError as e:
                util.log(f"(Seerr user of {who} can't be read, looked at again next run: {str(e)[:150]})", dry)
                admins[who] = None
        if admins[who] is None:
            continue                   # (not judged: next run)
        judged.add(r["id"])
        if admins[who]:
            continue                   # (an admin sends requests where they like)
        is_tv = r["type"] == "tv"
        media = r.get("media") or {}
        key, items = ("tvdbId", "series") if is_tv else ("tmdbId", "movies")
        # (its title from the instance it's in: the owner's own data)
        it = next((x for x in (data.get(owner) or {}).get(items, []) if x.get(key) and x.get(key) == media.get(key)),
                  None)
        title = it["title"] if it else f"{r['type']} {key[:4]} {media.get(key)}"
        app = "Sonarr" if is_tv else "Radarr"
        name = (r.get("requestedBy") or {}).get("displayName") or who
        whom = name if name == who else f"{name} ({who})"
        where = (f"Seerr Users > {name} > Settings > Permissions > Request destinations")
        if r.get("status") == 1:       # (pending: nothing is in the other instance yet)
            msgs.append(f"{whom} requested {title} in Seerr (request #{r['id']}, pending), and once approved it goes "
                        f"to {owner}'s {app}, where {who} can't watch it. Change its destination in Seerr "
                        f"(Requests, edit), and check {name}'s request destinations ({where}).")
        else:
            msgs.append(f"{whom} requested {title} in Seerr (request #{r['id']}), but it went to {owner}'s {app}, "
                        f"where {who} can't watch it. Move it to {who}'s {app} or delete it in {owner}'s, and check "
                        f"{name}'s request destinations ({where}).")
    for m in msgs:
        util.log(m, dry)
    if dry:
        return
    if msgs:
        util.notify("windarr: a request went to another user's instance", "\n".join(msgs))
    if judged:
        st["misrouted_seen"] = sorted(judged)
    else:
        st.pop("misrouted_seen", None)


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
    (requested_seasons counts their later seasons)."""
    d["following"] = dict(st.get("following", {})) if settings.FOLLOW_SEASONS else {}


def follow_caught_up(A, d, st, dry):
    """Like Sonarr's "monitor new seasons", for a show requested season by season: once its user is
    caught up, they follow it, and every later season counts as requested (requested_seasons),
    seasons Sonarr adds later too. Caught up: their requests include the newest season that has
    aired, and every aired episode of their requested seasons was played (on disk, or deleted
    after playing it: a deleted file only counts if Jellyfin had it played) with nothing still
    wanted of it (not monitored without a file, deferred, paused or queued). Downloaded or deleted
    is not watched. Following stops when they drop it. Off unless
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
    owner = d.get("user")
    for s in d["series"]:
        key = str(s["id"])
        gave_up = key in dropped           # (their own state: a drop there is theirs)
        cur = following.get(key)
        if cur and gave_up:
            util.log(f"no longer following {s['title']} for {owner}: dropped", dry)
            following.pop(key)
            cur = None
        if cur or gave_up or not in_space(d, s) or s.get("status") not in ("continuing", "upcoming") \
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
        played = set(d.get("played", {}).get(owner, [])) | set(d.get("played_seen", {}).get(owner, {}))

        def was_played(e):
            paths = [(e.get("episodeFile") or {}).get("path")] if e.get("hasFile") else []
            if not apps.ep_on_disk(e):  # deleted: the paths its files had (Sonarr's deletion records)
                paths += [h.get("sourceTitle") for h in episode_history(A, d, s["id"]).get(e["id"], [])
                          if h.get("eventType") in ("episodeFileDeleted", 5)]
            return any(p and util.nfc(p) in played for p in paths)

        if not all(was_played(e) for e in mine):
            continue
        newest = max(e["seasonNumber"] for e in aired)
        following[key] = {"after": newest, "title": s["title"], "ts": int(now)}
        util.log(f"{owner}: caught up with {s['title']} (S{newest} is the newest out): following it, "
                 f"later seasons get fetched like requested ones", dry)
    if not dry:
        st["following"] = dict(following)


def monitor_later_seasons(A, d, st, dry):
    """A Seerr request for every season out at the time also covers seasons premiering later
    (requested_seasons), but Seerr monitors only the seasons it lists: one already announced then
    stays unmonitored, and the window never fetches it. Monitor such a season of a show in the user's
    space while it hasn't premiered (nothing in it can have been watched yet): no files, none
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
    owner = d.get("user")
    for s in d["series"]:
        if not in_space(d, s) or not s.get("monitored") or skipped(d, s) \
                or s.get("status") not in ("continuing", "upcoming") \
                or str(s["id"]) in dropped:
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
    in the user's space and its requests in Seerr don't include that season. Never for seasons holding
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
        owner = d.get("user") if in_space(d, s) else None
        eps = apps.episodes(A, d, s["id"])
        req = requested_seasons(d, s, eps, owner) if owner else None
        off = []
        for n in cands:
            se = [e for e in eps if e["seasonNumber"] == n]
            if not se or any(e["monitored"] or e["hasFile"] or e["id"] in kept for e in se):
                continue
            airs = [util.parse_ts(e.get("airDateUtc")) for e in se]
            watched = all(airs) and max(a.timestamp() for a in airs) < cutoff
            unrequested = owner is not None and req is not None and n not in req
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


def others_have(others, d, kind, key):
    """Does another user's instance hold title (`kind` "tv"/"movie", its tvdb/tmdb id `key`), or
    another user (or no user of windarr's) have an open Seerr request for it? `others`: apps.who_has
    (None: can't tell, so yes).
    Seerr keeps one media row per title for every user: resetting or clearing it (clearing drops
    every user's requests too) is only for a title no one else has."""
    return others is None or bool(others.get((kind, key), set()) - {d.get("user")})


def tidy_seerr_deleted(A, d, dry, others):
    """Stale Seerr labels of titles with nothing on disk, so nobody sees them: a title still in the
    user's Radarr/Sonarr, in their space, only gets its "deleted" label reset (its requests stay: the
    window uses them; it goes for good when it's pruned). One outside their space is cleared when
    Seerr shows it as "deleted", or as "processing" while nothing is waiting (no monitored season /
    unmonitored movie); one gone from their Radarr/Sonarr is cleared when Seerr shows it as "deleted".
    Only TV rows with a Sonarr of theirs, movie rows with a Radarr, and never a row another user's
    instance or request has a share in (others_have). Entries Seerr touched in the last hour are
    skipped: a request approved during this run isn't in the Radarr/Sonarr data fetched at its start
    and would look like a leftover. A row without its own updatedAt (SeerrNG's media list) was
    touched when the newest of its requests was (row_touched)."""
    media = apps.seerr_media(A, d)
    recent = datetime.now(timezone.utc).timestamp() - 3600
    touched_by = row_touched(d.get("all_requests") or d.get("requests") or [])
    tv = {s["tvdbId"]: s for s in d["series"] if s.get("tvdbId")}
    mv = {m["tmdbId"]: m for m in d["movies"] if m.get("tmdbId")}
    gone = set()
    for m in media:
        if m.get("status") not in (3, 7):   # 3 = processing, 7 = deleted (the whole title)
            continue
        if "updatedAt" in m:                # (stock Seerr: the row's own)
            touched = util.parse_ts(m.get("updatedAt"))
            if touched is None or touched.timestamp() > recent:
                continue                    # possibly a request from this very minute: next time
        elif touched_by.get(m.get("id"), 0) > recent:
            continue                        # (SeerrNG: a request of it changed this last hour)
        if m.get("mediaType") not in apps.MEDIA_APPS:
            continue                        # (music, books, ...: SeerrNG's, never windarr's)
        is_tv = m["mediaType"] == "tv"
        if A.get("sonarr" if is_tv else "radarr") is None:
            continue                        # (not an app of theirs: nothing of it is theirs to judge)
        if others_have(others, d, "tv" if is_tv else "movie", m.get("tvdbId") if is_tv else m.get("tmdbId")):
            continue                        # (another user's too: their window may still want it)
        it = tv.get(m.get("tvdbId")) if is_tv else mv.get(m.get("tmdbId"))
        if it:
            if util.has_files(it, is_tv):
                continue
            if in_space(d, it):
                # still in Radarr/Sonarr in the user's space (e.g. a running show kept for new
                # seasons): reset the label only, keeping the requests (the window uses them)
                if m["status"] == 7:
                    util.log(f"reset \"deleted\" label of {it['title']} in Seerr to unknown (requests kept)", dry)
                    if not dry:
                        A["seerr"].call("POST", f"/media/{m['id']}/unknown", body={})
                        m["status"] = 1         # (the run's list: what the next user sees)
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
        gone.add(m["id"])
    if gone:                                # (gone from the run's list: a later user mustn't clear it again)
        d["_seerr_media"] = [x for x in d["_seerr_media"] if x["id"] not in gone]


def row_touched(requests):
    """When each Seerr media row last changed, by its requests (every user's: the run's request list):
    media id -> the newest of their updatedAt and their media's updatedAt (SeerrNG's media list has
    no updatedAt of its own; its request list carries the full media). A row without a request has
    nothing recent to protect: not in it."""
    out = {}
    for r in requests:
        media = r.get("media") or {}
        for ts in (util.parse_ts(r.get("updatedAt")), util.parse_ts(media.get("updatedAt"))):
            if ts is not None and media.get("id") is not None:
                out[media["id"]] = max(out.get(media["id"], 0), ts.timestamp())
    return out


def prune_empty(A, d, st, dry, others):
    """Remove empty leftovers in the user's space from Radarr/Sonarr once they've stayed empty
    for PRUNE_AFTER: movies that are unmonitored with no file, and shows with
    no files, no monitored episodes (specials aside) and nothing we deferred, unless they're still
    running and set to monitor new seasons, followed by their user (d["following"]: run after
    follow_caught_up), or requested by them in a way that covers later seasons. Files aren't touched (there
    are none) and no import exclusion is added, so they can be requested again. Its Seerr entry is
    cleared too, unless another user has a share in it (`others`: clear_seerr)."""
    if settings.PRUNE_AFTER <= 0:
        return                         # [prune] after_days = 0: never
    seen_since = st.setdefault("prune_seen", {})
    keep_ids = util.kept_ids(st)
    queued_s = {q.get("seriesId") for q in d["queue"]}
    queued_m = {q.get("movieId") for q in d["rqueue"]}
    cands = {}
    owner = d.get("user")
    for m in d["movies"]:
        if in_space(d, m) and not m.get("monitored") and not m.get("hasFile") and m["id"] not in queued_m:
            cands[f"movie:{m['id']}"] = ("radarr", m)
    for s in d["series"]:
        if not in_space(d, s) or util.has_files(s, True) or s["id"] in queued_s:
            continue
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
            f"({owner}'s, empty for {(now - first) / 86400:.0f}+ days)", dry)
        if not dry:
            A[app].call("DELETE", f"/{'movie' if app == 'radarr' else 'series'}/{it['id']}",
                        {"deleteFiles": "false", "addImportExclusion": "false",
                         "addImportListExclusion": "false"})
            seen_since.pop(key, None)
            lst = d["movies"] if app == "radarr" else d["series"]
            lst[:] = [x for x in lst if x["id"] != it["id"]]
        clear_seerr(A, d, app, it, dry, others)
        removed += 1


def clear_seerr(A, d, app, it, dry, others):
    """Seerr's "Clear Data" for a pruned title: drops its Seerr entry with its requests, so it
    shows as never requested (instead of "Deleted") and leaves the requester's list. Not when
    another user's instance holds it or a request for it is still open (others_have): the entry and its
    requests are theirs too."""
    if not it.get("tmdbId" if app == "radarr" else "tvdbId"):
        return
    kind, key = ("movie", it.get("tmdbId")) if app == "radarr" else ("tv", it.get("tvdbId"))
    if others_have(others, d, kind, key):
        why = "a user's instance couldn't be read this run, so it's left for now" if others is None else \
            "another user has it, or an open request for it"
        util.log(f"  {it['title']} stays in Seerr: {why}", dry)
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

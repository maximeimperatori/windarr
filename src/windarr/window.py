"""The windows: each user's next episodes, dropped shows, season packs, the report."""

import os
import sys
import time
from datetime import datetime, timezone
from . import settings, util, apps, downloads, titles


def deleted_history(A, d, st):
    """Sonarr's MissingFromDisk records (files deleted outside it, noticed by its rescan): the
    backup for deletions window() didn't see before Sonarr did. Fetched once per run (only by a
    window), from a cursor run() advances after clean runs; the first run starts from now. Records
    a window already judged (deleted_done) are left out: each is judged once, with what was on
    disk then."""
    if A.get("sonarr") is None:
        return []
    if "deleted" not in d:
        now = time.time()
        cur = util.parse_ts(st.get("deleted_since"))
        since = max(cur.timestamp(), now - settings.DELETED_MAX_BACK) if cur else now
        done = st.get("deleted_done", {})
        d["deleted"] = [h for h in A["sonarr"].get("/history/since", date=util.utc_iso(since - 300), eventType=5)
                        if (h.get("data") or {}).get("reason") == "MissingFromDisk" and str(h["id"]) not in done]
        d["deleted_until"] = util.utc_iso(now)
    return d["deleted"]


def was_played(d, played, label, path):
    """Did `label` play the file at `path`: Jellyfin lists it as played, or did while it was there
    (d["played_seen"]: the memory apps.gather_shared keeps)."""
    p = util.nfc(path)
    return p in played or p in d.get("played_seen", {}).get(label, {})


def drop_show(st, label, s, eps, dry):
    """`label` deleted everything show `s` had on disk, including `eps`, which they never played:
    they dropped it."""
    forgiven = st.setdefault("forgiven", {})
    ids = {e["id"] for e in eps if str(e["id"]) not in forgiven}   # --undrop / re-request forgave these
    if not ids:
        return
    dropped = st.setdefault("dropped", {})
    cur = dropped.get(str(s["id"]))
    if cur:                               # already dropped: remember these too (for --undrop)
        cur["eps"] = sorted(set(cur["eps"]) | ids)
        return
    what = util.ep_label([(e["seasonNumber"], e["episodeNumber"]) for e in eps if e["id"] in ids])
    dropped[str(s["id"])] = {"title": s["title"], "ts": int(time.time()), "eps": sorted(ids)}
    util.log(f"{label}: everything of {s['title']} on disk deleted, {what} unwatched: treating the show as "
        f"dropped, nothing more of it gets downloaded (undo: a new Seerr request, or windarr --undrop)", dry)


def undrop(st, key):
    """Forget a drop. The deleted episodes and what the show was waiting for when it was dropped
    are wanted again (returned: the window treats them as deferred: monitored and searched once in
    the window). The deleted ones' deletion evidence is ignored from now on, until such an
    episode has a file again."""
    v = st.get("dropped", {}).pop(key, None)
    if not v:
        return set()
    forgiven = st.setdefault("forgiven", {})
    for i in v["eps"]:
        forgiven[str(i)] = int(time.time())
    back = set(v["eps"]) | set(v.get("wanted", []))
    st["deferred"] = sorted(set(st.get("deferred", [])) | back)
    return back


def stray_titles(st, dry, label, vol, stray):
    """Titles in a user's instance stored outside their space (`stray`: (kind, title) pairs): left
    alone, never a run-stopping setup problem (one stray title mustn't stop every user's downloads),
    and pushed once each (st["warned"]: forgotten once a title is back in their space, gone, or
    tagged no-window, so it's pushed again if it strays again). A dry run says them, remembers nothing."""
    warned = st.get("warned") or []
    keys = {(it["id"] if kind == "show" else f"movie:{it['id']}"): (kind, it) for kind, it in stray}
    msgs = [f"{label}'s {kind} {it['title']} is stored at {it.get('path')}, outside their space ({vol}), so windarr "
            f"leaves it alone. Move it into {vol} in {'Sonarr' if kind == 'show' else 'Radarr'} (Edit: its path), or "
            f"tag it no-window there." for key, (kind, it) in keys.items() if dry or key not in warned]
    for m in msgs:
        util.log(m, dry)
    if dry:
        return
    if msgs:
        util.notify("windarr: a title is outside its user's space", "\n".join(msgs))
    st["warned"] = [k for k in keys]   # (what strays now: back, gone or no-window ones are forgotten)


def pack_ok(r):
    """A full-season release we'd grab: allowed, or rejected only for reasons we handle ourselves
    (not all episodes monitored, not enough space, some episodes already on disk)."""
    rej = [x.lower() for x in r.get("rejections") or []]
    return r.get("fullSeason") and all(any(k in x for k in settings.PACK_OK_REJECTIONS) for x in rej)


def pack_ping(packs, key, pk, msg, dry):
    """Push once per season (the "pinged" flag of the previous entry `pk` carries over)."""
    packs[key]["pinged"] = pk.get("pinged") or packs[key].get("pinged")
    if not packs[key]["pinged"]:
        util.log(msg, dry)
        if not dry:
            util.notify("windarr: season can't be found", msg)
        packs[key]["pinged"] = True


def ep_minutes(e, s):
    """An episode's runtime in minutes: Sonarr's for the episode, else the series', else 45."""
    return e.get("runtime") or s.get("runtime") or 45


def next_up(items):
    """The leading items that make up a series' next AHEAD_HOURS of viewing (an item counts while
    the runtime before it is under the budget, so at least one), or its next AHEAD items when a
    fixed count is set. Each item carries its runtime in it["mins"]."""
    if settings.AHEAD:
        return items[:settings.AHEAD]
    out, used = [], 0
    for it in items:
        if out and used >= settings.AHEAD_HOURS * 60:
            break
        out.append(it)
        used += it["mins"]
    return out


def order(it, i):
    """Where an item stands in the window's order (allocate fills, keeps and deletes by it): its
    show's runtime before it in minutes ("pos"), so 3 hours ahead in one show weighs like 3 hours
    in another; with a fixed count (AHEAD) its episode index. Ties: the show's place in the round."""
    return it["pos"], i


def ahead_text():
    """How the window's front is described in messages: "3 episodes" or "3 hours"."""
    if settings.AHEAD:
        return f"{settings.AHEAD} episode{'s' if settings.AHEAD != 1 else ''}"
    return f"{settings.AHEAD_HOURS:g} hour{'s' if settings.AHEAD_HOURS != 1 else ''}"


def room_at(plans, wanted, capacity, p_idx, first_rank, exclude, units=()):
    """Space a download can have at a series' place in the window (plan p_idx, from rank
    first_rank on): capacity minus what allocate() puts first. Pinned files and grabbed whole
    seasons always. A download inside its show's front (next AHEAD_HOURS): the front items that
    come sooner in order(). A download past its show's front ("late"): every show's front (fronts
    differ in length), the movies and waiting whole seasons, and past the fronts, what's kept
    that comes sooner. Items in `exclude` (what the download itself replaces) don't count."""
    items = plans[p_idx]["items"]
    late = first_rank >= len(items) or not items[first_rank]["ahead"]
    if first_rank < len(items):
        here = order(items[first_rank], p_idx)
    else:   # just past the show's last item
        last = items[-1] if items else {"pos": -1, "mins": 1}
        here = (last["pos"] + (1 if settings.AHEAD else last["mins"]), p_idx)
    before = 0
    for i, q in enumerate(plans):
        for it in q["items"]:
            if not it["in"] or it["e"]["id"] in exclude or it.get("unit"):
                continue
            sooner = order(it, i) < here
            if it.get("pinned") or (it["ahead"] and (late or sooner)) or (late and sooner):
                before += it["size"]
    movies = sum(w["size"] for w in wanted if w["in"]) if late else 0
    whole = sum(u["size"] for u in units if u["in"] and (u["committed"] or late))
    return capacity - before - movies - whole


def room_without(ctx, capacity, items):
    """room_at for a download covering `items` ((plan index, item) pairs), measured on a window
    planned as if those episodes cost nothing (on disk: just their file). The season-pack grab and
    the oversized-pack guard both measure this way. Leaves the items' "in" flags from that
    planning: callers plan again before relying on them. Returns (room, first item)."""
    saved = [(it, it["size"]) for _, it in items]
    for _, it in items:
        it["size"] = it["fsize"] if it["kind"] == "present" else 0
    ctx["allocate"](capacity)
    for it, sz in saved:
        it["size"] = sz
    p_idx, first = min(items, key=lambda x: order(x[1], x[0]))
    return room_at(ctx["plans"], ctx["wanted"], capacity, p_idx, first["rank"],
                   {it["e"]["id"] for _, it in items}, ctx.get("units", ())), first


def pack_download_id(S, sid, title, since):
    """The downloadId of a release we just grabbed for series sid, from Sonarr's grab history
    (the queue shows a torrent's own name, which often differs from the release title)."""
    for h in S.get("/history/series", seriesId=sid, eventType=1) or []:
        when = util.parse_ts(h.get("date"))
        if h.get("sourceTitle") == title and when and when.timestamp() >= since - 60 and h.get("downloadId"):
            return h["downloadId"]
    return None


def whole_active():
    """Whole seasons are on: [window] whole_season_packs, and season pack lookups (PACK_AFTER) that
    find their packs."""
    return bool(settings.WHOLE_SEASON_PACKS and settings.PACK_AFTER)


def migrate_whole(st):
    """Once, when whole seasons are first on: a season pack windarr grabbed before and is still
    following becomes a whole season. ("done" ones aren't: that's also a pack removed by hand.)"""
    if st.get("whole_migrated"):
        return
    whole = st.setdefault("whole_seasons", {})
    for key, pk in st.get("packs", {}).items():
        if pk.get("result") == "grabbed" and key not in whole:
            ts = pk.get("ts") or time.time()
            whole[key] = {"since": ts, "size": 0, "grabbed": ts}
    st["whole_migrated"] = True


def make_unit(key, p, items, size, rec, committed, fetch, missing):
    """A whole season as allocate() plans it, its items marked it["unit"]; the first AHEAD_HOURS of
    `missing` (still to come with its pack) marked "unit_watch"."""
    for it in items:
        it["unit"] = key
    for it in next_up(sorted(missing, key=lambda it: it["e"]["episodeNumber"])):
        it["unit_watch"] = True
    return {"key": key, "n": int(key.split(":")[1]), "p": p, "items": items, "size": size, "committed": committed,
            "rec": rec, "fetch": fetch, "in": False}


def whole_units(st, plans, by_dl, my_sids, dry, label):
    """The whole seasons (whole_season_packs) among this user's plans, as units for allocate(),
    their items marked it["unit"]. A season waiting for its pack covers its missing episodes and
    costs the pack's size (what's on disk or downloading of it is planned as usual); its first
    AHEAD_HOURS of missing episodes are marked "unit_watch": they stay monitored, so a single release that
    turns up is still grabbed by RSS. A download covering all it still needs is its pack. Once its
    pack is grabbed, the season covers what's on disk and downloading of it, always in the window
    and never deleted, until it's watched; an episode the pack lacked goes back to the usual
    rules. A waiting season ends when an episode of it downloads on its own (queued, or on disk
    since the last run: back to episode by episode, with fresh searches) or nothing of it is
    missing any more; a grabbed one once nothing of it is left on disk or queued."""
    whole = st.setdefault("whole_seasons", {})
    packs = st.get("packs", {})
    searched, season_searched = st.setdefault("searched", {}), st.setdefault("season_searched", {})
    seasons = {}
    for p in plans:
        for it in p["items"]:
            seasons.setdefault(f"{p['s']['id']}:{it['e']['seasonNumber']}", (p, []))[1].append(it)
    units = []
    for key in sorted(whole, key=lambda k: (whole[k].get("since", 0), k)):
        sid, n = (int(x) for x in key.split(":"))
        if sid not in my_sids:
            continue
        rec = whole[key]
        p, its = seasons.get(key, (None, []))
        missing = [it for it in its if it["kind"] == "missing"]
        if not rec.get("grabbed"):
            queued = [it for it in its if it["kind"] == "queued"]
            was = set(rec.get("missing") or ())
            arrived = [it for it in its if it["kind"] == "present" and it["e"]["id"] in was]
            if not queued and not missing:
                whole.pop(key)          # nothing of it left to fetch
                continue
            # its season pack after all (by hand, or Sonarr's own): one queued download covering every
            # aired missing and queued episode (one airing later can't be in it), whichever it is
            need = {it["e"]["id"] for it in missing if it["aired"]} | {it["e"]["id"] for it in queued}
            covers_all = any(need <= {r.get("episodeId") for r in by_dl.get(downloads.dl_key(it["q"]), [])}
                             for it in queued)
            if queued and covers_all:
                rec["grabbed"] = time.time()
            elif queued or arrived:
                came = sorted((it["e"]["seasonNumber"], it["e"]["episodeNumber"]) for it in queued + arrived)
                util.log(f"{label}: {p['s']['title']} {util.ep_label(came)} turned up as single episodes: "
                    f"S{n} goes back to episode by episode", dry)
                for it in missing:
                    searched.pop(str(it["e"]["id"]), None)
                    season_searched.pop(str(it["e"]["id"]), None)
                whole.pop(key)
                continue
            else:
                rec["missing"] = sorted(it["e"]["id"] for it in missing)
                if n not in p["seasons"]:
                    continue            # not reached yet: nothing planned for it
        if rec.get("grabbed"):
            rec.pop("missing", None)
            items = [it for it in its if it["kind"] in ("present", "queued")]
            # grabbed a moment ago, not linked to its download yet (season_packs: pack_download_id)
            pk = packs.get(key, {})
            pending = pk.get("result") == "grabbed" and not pk.get("dl") and bool(missing) \
                and not any(it["kind"] == "queued" for it in its)
            if not items and not pending:
                whole.pop(key)          # watched (or its pack went)
                continue
            size = sum(it["size"] for it in items)
            if pending:                 # grabbed, not in the queue yet: what was reserved for it
                units.append(make_unit(key, p, items + missing, size + (rec.get("size") or 0), rec, True,
                                       rec.get("size") or 0, missing))
            else:
                units.append(make_unit(key, p, items, size, rec, True, 0, []))
        else:
            units.append(make_unit(key, p, missing, rec["size"], rec, False, rec["size"], missing))
    return units


def lookup_packs(S, sid, n):
    """Sonarr's releases for season n of series sid (an interactive search: slow), and the usable
    season packs among them, in Sonarr's order (its preferred first): pack_ok, a known size, and
    for a torrent at least one seeder."""
    rel = S.call("GET", "/release", {"seriesId": sid, "seasonNumber": n}, timeout=900) or []
    return rel, [r for r in rel if pack_ok(r) and r.get("size") and r.get("seeders") != 0]


def grab_pack(S, packs, dry, label, key, sid, r, pk, msg):
    """Grab release r through Sonarr and follow it in `packs`. Returns False when the grab
    failed (logged; tried again in an hour)."""
    util.log(f"{label}: {msg}", dry)
    if dry:
        return True
    try:
        S.call("POST", "/release", body={"guid": r["guid"], "indexerId": r["indexerId"]})
    except util.ApiError as e:
        util.log(f"{label}: grabbing that pack failed, retrying in an hour: {str(e)[:120]}", dry)
        packs[key] = {"ts": time.time() - settings.PACK_RETRY + 3600, "pinged": pk.get("pinged"),
                      "result": "grab failed"}
        return False
    packs[key] = {"ts": time.time(), "result": "grabbed", "title": r["title"], "sid": sid, "pinged": pk.get("pinged")}
    return True


def whole_alerts(st, dry, label, ctx):
    """One push for a whole season that has waited WHOLE_SEASON_ALERT for its pack."""
    if not settings.WHOLE_SEASON_ALERT:
        return
    msgs = []
    for u in ctx.get("units", ()):
        rec = u["rec"]
        waited = time.time() - rec.get("since", time.time())
        if u["committed"] or rec.get("alerted") or waited < settings.WHOLE_SEASON_ALERT:
            continue
        why = ("there's room for it, but no usable season pack fits that room right now" if u.get("planned_in") else
               f"it comes after every show's next {ahead_text()} and the requested movies, and there "
               f"hasn't been room for it")
        msgs.append(f"{label}'s {u['p']['s']['title']} S{u['n']} has waited {waited / 86400:.0f} days for its season "
                    f"pack ({rec['size'] / 1e9:.1f} GB): {why}.")
        rec["alerted"] = True
    for m in msgs:
        util.log(m, dry)
    if msgs and not dry:
        util.notify("windarr: a whole season is still waiting", "\n".join(msgs))


def whole_grab(A, st, dry, label, ctx):
    """A waiting whole season with its room in the window (planned in): once the space is really
    free (its size + 1 GB), look its packs up again and grab the one Sonarr ranks highest that
    fits the room made for it. If none does, the reservation follows the preferred pack that
    fits the whole space, and it looks again after WHOLE_GRAB_RETRY. Returns True when it looked
    something up (at most one lookup per user and run)."""
    S = A["sonarr"]
    packs, now, free = st.setdefault("packs", {}), time.time(), ctx.get("free", 0)
    for u in ctx.get("units", ()):
        rec, key = u["rec"], u["key"]
        if u["committed"] or not u.get("planned_in") or now - rec.get("tried", 0) < settings.WHOLE_GRAB_RETRY:
            continue
        if rec["size"] and free < rec["size"] + 1e9:
            continue                    # the window is still making room
        sid, title = u["p"]["s"]["id"], u["p"]["s"]["title"]
        rec["tried"] = now
        try:
            _, ok = lookup_packs(S, sid, u["n"])
        except (util.ApiError, util.Outage) as e:
            util.log(f"{label}: season pack lookup for {title} S{u['n']} failed, trying again in "
                f"{settings.WHOLE_GRAB_RETRY // 3600} hours: {str(e)[:120]}", dry)
            return True
        fits = [r for r in ok if r["size"] <= min(free - 1e9, rec["size"] + settings.KEEP_SLACK)]
        if fits:
            if grab_pack(S, packs, dry, label, key, sid, fits[0], packs.get(key) or {},
                         f"grabbing season pack {fits[0]['title'][:80]} ({fits[0]['size'] / 1e9:.1f} GB) for "
                         f"{title} S{u['n']}, kept as a whole season"):
                rec["grabbed"] = time.time()
                rec["size"] = fits[0]["size"]     # (what it holds now: the pack grabbed, not the estimate)
            else:
                rec["tried"] = now - settings.WHOLE_GRAB_RETRY + 3600   # (retried in an hour, as logged)
            return True
        best = next((r for r in ok if r["size"] <= ctx["capacity"]), None)
        if best and best["size"] != rec["size"]:
            util.log(f"{label}: {title} S{u['n']}: no season pack fits the {rec['size'] / 1e9:.1f} GB reserved for it "
                f"any more; reserving {best['size'] / 1e9:.1f} GB ({best['title'][:70]})", dry)
            rec["size"] = best["size"]
        elif not best:
            util.log(f"{label}: {title} S{u['n']}: no usable season pack fits right now, looking again in "
                f"{settings.WHOLE_GRAB_RETRY // 3600} hours", dry)
        return True
    return False


def season_packs(A, st, dry, label, ctx):
    """Episodes in the window that searches haven't found for PACK_AFTER (common for anime only
    released as season batches): look up the season's packs (Sonarr interactive search, slow;
    run() calls this after every user's window). Releases of unknown size and torrents reported
    with 0 seeders are skipped. A grabbed pack that's actively downloading but makes no progress
    for PACK_STALL is removed and blocklisted so another can be tried. At most one lookup per user
    per run. PACK_AFTER 0 ([window] season_pack_after_days): no lookups, but packs grabbed earlier
    are still followed.
    With whole seasons (whole_active): the season becomes one item (whole_units), with the size
    of the pack Sonarr ranks highest among those that fit the user's whole space. It's planned
    after every show's next AHEAD_HOURS and the movies, grabbed right away if it fits there and
    the space is free, else once it is (whole_grab), and kept whole once on disk. A push when no
    usable pack exists or none fits the whole space, and when it has waited WHOLE_SEASON_ALERT.
    Without them: grab one whole through Sonarr if it fits at the stuck episodes' place in the
    window (room_without, on the window's reserved capacity, so a bit stricter than
    oversized_packs and never undone by it); the window's usual rules then drop the
    furthest-out episodes to fit it. Otherwise push once for that season, and look again every
    PACK_RETRY.
    API errors raise (util.ApiError is logged by run(), an outage goes to main()'s outage handling,
    anything else is alerted)."""
    S = A.get("sonarr")
    if S is None:
        return
    packs = st.setdefault("packs", {})
    whole = st.setdefault("whole_seasons", {})
    now = time.time()
    plans, by_dl = ctx["plans"], ctx["downloads"]
    # grabbed packs: follow them in the queue, drop stalled ones
    for key, pk in list(packs.items()):
        if pk.get("result") != "grabbed" or int(key.split(":")[0]) not in ctx["my_sids"]:
            continue
        if not pk.get("dl"):
            if now - pk.get("looked", 0) > 300:
                pk["looked"] = now
                pk["dl"] = pack_download_id(S, pk["sid"], pk["title"], pk["ts"])
            if not pk.get("dl"):
                if now - pk["ts"] > 3600:     # never showed up
                    pk["result"] = "lost"
                    downloads.whole_waits(whole, key, now)   # waits for a pack again
                continue
            pk["moved"] = now
        recs = by_dl.get(pk["dl"])
        if not recs:
            if now - pk["ts"] > 1800:
                pk["result"] = "done"         # imported (or removed by hand)
            continue
        q = recs[0]
        left = q.get("sizeleft") or 0
        # "warning": a stalled torrent (no peers), or one in error; "queued" (waiting for a slot)
        # and "paused" are waiting, not stalled
        active = left > 0 and q.get("status") in ("downloading", "warning") \
            and q.get("trackedDownloadState") in (None, "downloading")
        if not active or left < pk.get("left", float("inf")) - 1e6:
            pk["left"], pk["moved"] = left, now   # progressing, finished, waiting, or client down
        elif now - pk.get("moved", now) > settings.PACK_STALL:
            util.log(f"{label}: season pack {pk['title'][:70]} made no progress for {settings.PACK_STALL // 86400} days, "
                f"removing and blocklisting it so another one can be tried", dry)
            if not dry:
                downloads.dequeue(S, q["id"], blocklist=True)
                packs[key] = {"ts": 0, "result": "stalled", "pinged": pk.get("pinged")}
                downloads.whole_waits(whole, key, now)   # waits for another pack
            return
    if not settings.PACK_AFTER:
        return
    if whole_active():
        whole_alerts(st, dry, label, ctx)
        if whole_grab(A, st, dry, label, ctx):
            return
    searched = st.get("searched", {})
    stuck = {}
    for i, p in enumerate(plans):
        for it in p["items"]:
            t = searched.get(str(it["e"]["id"]))
            if it["in"] and it["kind"] == "missing" and it["aired"] and t and now - t > settings.PACK_AFTER \
                    and not it.get("unit"):
                stuck.setdefault((p["s"]["id"], it["e"]["seasonNumber"]), (i, p, []))[2].append(it)
    for (sid, n), (p_idx, p, its) in sorted(stuck.items()):
        key = f"{sid}:{n}"
        pk = packs.get(key) or {}
        if pk.get("result") == "grabbed" or (pk and now - pk.get("ts", 0) < settings.PACK_RETRY):
            continue
        if whole_active() and (key in whole or any(it["kind"] == "queued" for it in p["items"]
                                                   if it["e"]["seasonNumber"] == n)):
            continue                    # (something of it still downloading: once that's settled)
        title = p["s"]["title"]
        retry_soon = {"ts": now - settings.PACK_RETRY + 3600, "pinged": pk.get("pinged")}
        try:
            rel, ok = lookup_packs(S, sid, n)
        except (util.ApiError, util.Outage) as e:      # a 15-min timeout is a slow search, not an outage
            util.log(f"{label}: season pack lookup for {title} S{n} failed, retrying in an hour: {str(e)[:120]}", dry)
            packs[key] = dict(retry_soon, result="lookup failed")
            return
        if whole_active():
            whole_start(S, st, dry, label, ctx, key, p, its, rel, ok, pk)
            return
        season_items = [(p_idx, it) for it in p["items"] if it["e"]["seasonNumber"] == n
                        and (it["kind"] == "missing" or (it["kind"] == "present" and it["in"]))]
        room, _ = room_without(ctx, ctx["capacity"], season_items)
        best = next((r for r in ok if r["size"] <= room), None)
        if not best:
            packs[key] = {"ts": now, "result": "none" if not ok else "too big"}
            smallest = min((r["size"] for r in ok), default=0)
            pack_ping(packs, key, pk, f"{label}'s {title} S{n}: {len(its)} episode(s) in the window can't be found "
                      f"as single episodes, and "
                      + (f"there's no usable season pack either ({len(rel)} releases found)." if not ok else
                         f"the smallest usable season pack ({smallest / 1e9:.1f} GB) doesn't fit "
                         f"({max(0, room) / 1e9:.1f} GB can be made free)."), dry)
            return
        grab_pack(S, packs, dry, label, key, sid, best, pk,
                  f"{title} S{n} has no single-episode releases; grabbing season pack {best['title'][:80]} "
                  f"({best['size'] / 1e9:.1f} GB; the furthest-out episodes make way)")
        return


def whole_start(S, st, dry, label, ctx, key, p, its, rel, ok, pk):
    """Season `key` of plan p can't be found as single episodes (its stuck episodes `its`): make it
    a whole season, sized after the pack Sonarr ranks highest among the usable ones that fit the
    user's whole space, and grab that pack right away if the season fits in the window planned
    with it (after every show's next AHEAD_HOURS and the movies) and the space is free. No usable pack,
    or none that fits the whole space: one push per season, looked up again every PACK_RETRY."""
    packs, whole, now = st["packs"], st.setdefault("whole_seasons", {}), time.time()
    sid, n = (int(x) for x in key.split(":"))
    title = p["s"]["title"]
    fit = [r for r in ok if r["size"] <= ctx["capacity"]]
    if not fit:
        packs[key] = {"ts": now, "result": "none" if not ok else "too big"}
        smallest = min((r["size"] for r in ok), default=0)
        pack_ping(packs, key, pk, f"{label}'s {title} S{n}: {len(its)} episode(s) in the window can't be found as "
                  f"single episodes, and "
                  + (f"there's no usable season pack either ({len(rel)} releases found)." if not ok else
                     f"the smallest usable season pack ({smallest / 1e9:.1f} GB) is bigger than all of {label}'s "
                     f"space ({max(0, ctx['capacity']) / 1e9:.1f} GB)."), dry)
        return
    pick = fit[0]
    missing = [it for it in p["items"] if it["e"]["seasonNumber"] == n and it["kind"] == "missing"]
    u = make_unit(key, p, missing, pick["size"], {}, False, pick["size"], [])
    units = ctx.setdefault("units", [])        # (allocate() plans the window's own list)
    units.append(u)
    ctx["allocate"](ctx["capacity"])           # (flags clobbered: nothing after this relies on them)
    units.remove(u)
    for it in missing:
        it.pop("unit", None)
    rec = whole[key] = {"since": now, "size": pick["size"], "missing": sorted(it["e"]["id"] for it in missing)}
    if u["in"] and ctx.get("free", 0) >= pick["size"] + 1e9:
        if grab_pack(S, packs, dry, label, key, sid, pick, pk,
                     f"{title} S{n} has no single-episode releases; grabbing season pack {pick['title'][:80]} "
                     f"({pick['size'] / 1e9:.1f} GB), kept as a whole season"):
            rec["grabbed"] = time.time()
        return
    util.log(f"{label}: {title} S{n} has no single-episode releases: it comes as one season pack "
        f"({pick['size'] / 1e9:.1f} GB, {pick['title'][:70]}), once there's room for it after every show's next "
        f"{ahead_text()} and the requested movies", dry)
    packs[key] = {"ts": now, "result": "whole", "pinged": pk.get("pinged")}


def oversized_packs(A, st, dry, label, ctx):
    """A full-season pack in the queue (3+ episodes of one season, from the whole-season search,
    RSS or by hand) that's still early in its download and too big for the room at its place in
    the window would squeeze everything else: remove and blocklist it, and give its episodes their
    own searches next run. Only packs at the front of the window count: one past the window's fill
    is just dequeued by the window as usual (no blocklist), one that's finished or mostly done is
    left alone. The pack's share for episodes that aren't candidates is already charged elsewhere,
    so only the candidates' share is compared. Leaves "in" flags clobbered (room_without).
    Returns True if it removed one (in a dry run: reports all, removes none)."""
    pos = {}
    for i, p in enumerate(ctx["plans"]):
        for it in p["items"]:
            pos[it["e"]["id"]] = (i, it)
    removed = False
    for dl, recs in ctx["downloads"].items():
        q = recs[0]
        items = [pos[r["episodeId"]] for r in recs if r.get("episodeId") in pos]
        seasons = {r.get("seasonNumber") for r in recs}
        size, left = q.get("size") or 0, q.get("sizeleft") or 0
        if len(recs) < 3 or len(seasons) != 1 or not items or not size:
            continue                         # not a season pack (e.g. a double episode)
        if any(it.get("unit") for _, it in items):
            continue                         # a whole season's own pack: planned as a whole
        if left < size * 0.5 or q.get("trackedDownloadState") not in (None, "downloading"):
            continue                         # mostly or fully downloaded: let it finish
        room, first = room_without(ctx, ctx["capacity"], items)
        if not first["in"] or first.get("kept") or not first["dl"]:
            continue                         # past the window's fill: the window dequeues it
        share = size * len(items) / len(recs)
        if share <= room + settings.KEEP_SLACK:
            continue
        util.log(f"{label}: season pack {q.get('title', dl)[:70]} ({size / 1e9:.1f} GB) is bigger than the "
            f"{max(0, room) / 1e9:.1f} GB the window has for it: removing and blocklisting it, its episodes "
            f"get searched one by one", dry)
        if not dry:
            downloads.dequeue(A["sonarr"], q["id"], blocklist=True)
            ss = st.setdefault("season_searched", {})
            for _, it in items:             # make the episode-search fallback fire next run
                ss[str(it["e"]["id"])] = time.time() - settings.SEASON_FALLBACK - 1
                st.setdefault("searched", {}).setdefault(str(it["e"]["id"]), time.time())
            return True
        removed = True
    return removed and not dry


def window(A, d, st, dry, label, cfg, seen, report, pack_jobs=None, lookup_jobs=None):
    """User `label`'s window, on their own data (`A`, `d`, `st`: apps.user_view, apps.gather_user,
    state.user_state). Theirs: every series and movie in their instances not tagged no-window. One
    stored outside their space is a setup problem (a root folder that isn't theirs): left alone,
    logged once."""
    skip, rskip = d["tags"].get(settings.SKIP_TAG), d["rtags"].get(settings.SKIP_TAG)
    vol = cfg["volume"]
    mine, movies, stray = [], [], []
    for kind, items, lst, no in (("show", d["series"], mine, skip), ("movie", d["movies"], movies, rskip)):
        for it in items:
            if no is not None and no in (it.get("tags") or []):
                continue
            if not (it.get("path") or "").startswith(vol):
                stray.append((kind, it))
                continue
            lst.append(it)
    stray_titles(st, dry, label, vol, stray)
    if not mine and not movies:
        return
    why = util.space_problem(cfg, st, [r["path"] for r in d["roots"] if r["path"].startswith(vol)], dry)
    if why:
        raise RuntimeError(why)
    # os.path.exists()/isdir() answer False when access is denied: on a volume this job can't read
    # (on macOS: launchd losing its removable-volume access) every file and folder would look deleted, and
    # every show with unwatched episodes would be dropped
    try:
        os.listdir(vol)
    except PermissionError as e:
        hint = " Has launchd lost its access to removable volumes?" if sys.platform == "darwin" else ""
        raise RuntimeError(f"can't read {vol} ({e.strerror}).{hint} Skipping {label} until that's fixed.") from None
    # before the cleanup: it would delete them as orphans. A history lookup that timed out leaves the
    # picture incomplete (a ghost's space and episodes unknown): this user waits for the next run
    if downloads.add_ghost_downloads(A, d, st, vol, mine):
        return True
    # fakes and stalled torrents: removed and blocklisted. Their files go in the background, so this
    # user's window waits for the next run, with real numbers (their episodes get searched then)
    if downloads.bad_torrents(A, d, st, dry, label, {s["id"] for s in mine}, {m["id"] for m in movies}):
        return True
    # finished downloads Sonarr/Radarr won't import (for anything but free space): the same, after BLOCKED
    if downloads.blocked_imports(A, d, st, vol, dry, label, {s["id"] for s in mine}, {m["id"] for m in movies}) \
            and not dry:
        return True
    cats = d.get("arr_owners")               # (what marks a torrent as Sonarr's/Radarr's: apps.gather_shared)
    if downloads.cleanup_downloads(A, d, st, vol, dry, label, cats, managed={s["id"] for s in mine},
                         folders=cfg.get("downloads", ()), mount=cfg.get("mount", True)) and not dry:
        return True   # deletions settle in the background: redo this user next run with real numbers
    roots =[r for r in d["roots"] if r["path"].startswith(vol) and r.get("freeSpace") is not None]
    if not roots:
        raise RuntimeError(f"no Sonarr/Radarr root folder with free space info on {vol}")
    free = roots[0]["freeSpace"]
    if cfg.get("cap") is not None:      # a size cap: what's left under it, if the disk has that much
        # (below 0 over the cap: the window shrinks). Counted afresh every run, not cached: `free` must
        # fall as fast as `inflight` grows, or capacity would rise while downloads run. Quick anyway: a
        # space holds what fits under its cap, mostly big video files (1,600 files: 0.03 s)
        free = min(free, cfg["cap"] - util.folder_bytes(vol))
    downloads.unblock_imports(A, d, st, vol, dry, label)
    downloads.resume_errored(A, d, st, vol, free, dry, label, cats)
    played = set(d["played"].get(label, []))
    deferred = set(st.get("deferred", []))
    now = datetime.now(timezone.utc)

    by_dl = {}   # downloadId -> queue records (one per episode)
    for q in d["queue"]:
        if apps.series_path(d, q.get("seriesId")).startswith(vol):
            by_dl.setdefault(downloads.dl_key(q), []).append(q)
    q_by_ep = {}
    for recs in by_dl.values():
        for q in recs:
            if q.get("episodeId"):
                q_by_ep[q["episodeId"]] = (q, len(recs))

    plans, unrequested, stopped, gone, n_files = [], [], [], {}, 0
    mine_eps = set()   # every episode of this user's series
    series_eps = []
    for s in sorted(mine, key=lambda s: s["id"]):
        eps = sorted(apps.episodes(A, d, s["id"]), key=lambda e: (e["seasonNumber"], e["episodeNumber"]))
        mine_eps.update(e["id"] for e in eps)
        series_eps.append((s, eps))
        for e in eps:
            f = e.get("episodeFile") if e.get("hasFile") else None
            if e["seasonNumber"] > 0 and f:
                n_files += 1
                if not apps.file_on_disk(f):
                    # deleted (Media Cleaner after watching, or by hand) but Sonarr hasn't rescanned
                    gone.setdefault(s["id"], []).append(e)
    gone_ids = {e["id"] for eps in gone.values() for e in eps}
    by_id = {s["id"]: s for s in mine}

    S = A["sonarr"]
    early_dequeued = set()   # downloads removed before the plan (shared with later removals)
    # files missing in several shows whose folders are still there: rather a volume problem than
    # deletions (deleting a whole show in Jellyfin removes its folder)
    odd = {sid: eps for sid, eps in gone.items() if os.path.isdir(by_id[sid]["path"])}
    n_gone = sum(len(v) for v in odd.values())
    if len(odd) > 1 and n_gone > 5 and n_gone > n_files / 2:
        raise RuntimeError(f"{n_gone} of {n_files} episode files on {vol} look missing; not trusting that, "
                           f"skipping {label} until it's checked")

    # dropped shows: a new Seerr request in the user's instance undoes a drop; deleting everything a
    # show had on disk, not all of it played (seen gone here, or in Sonarr's MissingFromDisk
    # history), makes one
    dropped, forgiven = st.setdefault("dropped", {}), st.setdefault("forgiven", {})
    for s in mine:
        dshow = dropped.get(str(s["id"]))
        if dshow and any(
                created and created.timestamp() > dshow["ts"]
                for _, created, _, _ in d["tv_requests"].get(s.get("tvdbId"), [])):
            util.log(f"{label}: {s['title']} requested again in Seerr: no longer treated as dropped", dry)
            deferred.update(undrop(st, str(s["id"])))
    ep_of = {e["id"]: e for _, eps in series_eps for e in eps}
    unwatched = {}   # series id -> {episode id: episode}
    for sid, eps in gone.items():
        for e in eps:
            if not was_played(d, played, label, e["episodeFile"].get("path")):
                unwatched.setdefault(sid, {})[e["id"]] = e
    judged = st.setdefault("deleted_done", {})
    for h in deleted_history(A, d, st):
        e = ep_of.get(h.get("episodeId"))
        path = util.nfc(h.get("sourceTitle"))
        if not e or h.get("seriesId") not in by_id or not path.startswith(vol):
            continue
        judged[str(h["id"])] = int(time.time())   # judged now, with what's on disk now
        if e["seasonNumber"] == 0 or (e.get("hasFile") and e["id"] not in gone_ids):
            continue                                       # a special, or it has a file again since
        if not was_played(d, played, label, path):
            unwatched.setdefault(h["seriesId"], {})[e["id"]] = e
    for sid, cands in sorted(unwatched.items()):
        now_eps = apps.episodes(A, d, sid, fresh=True)
        if any(e["seasonNumber"] > 0 and apps.ep_on_disk(e) for e in now_eps):
            continue   # something of it is still on disk: those episodes were just skipped
        still = {e["id"] for e in now_eps if not apps.ep_on_disk(e)}
        eps = sorted((e for i, e in cands.items() if i in still), key=lambda e: (e["seasonNumber"], e["episodeNumber"]))
        if eps:
            drop_show(st, label, by_id[sid], eps, dry)

    paused_now = set(st.get("paused_upgrades", []))
    for s, eps in series_eps:
        dshow = dropped.get(str(s["id"]))
        if dshow:
            # nothing more of it: unmonitor what's monitored (also on-disk episodes: no upgrades),
            # remove its downloads; files still on disk stay until watched or deleted. What it was
            # waiting for is remembered, for --undrop.
            wanted_then = set(dshow.get("wanted", []))
            for e in eps:
                if e["seasonNumber"] == 0:
                    continue
                if e["id"] not in gone_ids and (e["monitored"] or e["id"] in deferred or e["id"] in paused_now):
                    wanted_then.add(e["id"])
                deferred.discard(e["id"])
                if e.get("hasFile"):
                    seen.add(e["id"])
                qn = q_by_ep.get(e["id"])
                if e["id"] not in gone_ids and (e["monitored"] or qn):
                    stopped.append(({"s": s}, {"e": e, "q": qn[0] if qn else None}))
            if not dry:
                dshow["wanted"] = sorted(wanted_then)
            continue
        sizes = [e["episodeFile"]["size"] for e in eps if e.get("hasFile") and e.get("episodeFile")]
        est = sum(sizes) / len(sizes) if sizes else \
            (s.get("runtime") or 45) * settings.EST_PER_MIN.get(s.get("qualityProfileId"), settings.EST_PER_MIN_DEFAULT)
        req = titles.requested_seasons(d, s, eps, label)   # None: never requested via Seerr, follow Sonarr
        items, charged_files = [], set()
        for e in eps:
            if e["seasonNumber"] == 0:
                continue
            f = e.get("episodeFile") if e.get("hasFile") else None
            if e["id"] in gone_ids:
                seen.add(e["id"])
                deferred.discard(e["id"])
                continue
            if f:
                forgiven.pop(str(e["id"]), None)           # has a file again: a new deletion counts
            if f and util.nfc(f.get("path")) in played:
                seen.add(e["id"])                          # still this user's: not "no longer managed"
                deferred.discard(e["id"])                  # watched: not wanted anymore
                continue                                   # watched; Media Cleaner deletes it
            qn = q_by_ep.get(e["id"])
            if not f and req is not None and e["seasonNumber"] not in req:
                if e["monitored"] or qn:                   # e.g. a new season monitored by Sonarr
                    unrequested.append(({"s": s}, {"e": e, "q": qn[0] if qn else None}))
                deferred.discard(e["id"])
                continue
            if not (f or e["monitored"] or e["id"] in deferred or qn):
                continue                                   # not requested, or watched and deleted
            air = util.parse_ts(e.get("airDateUtc"))
            if not f and not qn and (air is None or (air - now).total_seconds() > settings.FUTURE_DAYS * 86400):
                seen.add(e["id"])                          # airs too far out (or no date): hold no space
                continue
            if f:   # an upgrade may be downloading: both files exist until it's imported
                # a file holding several episodes (S01E09-E10) is charged to the first of them only
                kind, fsize = "present", (0 if f.get("id") in charged_files else f["size"])
                charged_files.add(f.get("id"))
                size = fsize + (((qn[0].get("size") or 0) / qn[1]) if qn else 0)
            elif qn:
                kind, fsize, size = "queued", 0, ((qn[0].get("size") or 0) / qn[1]) or est
            else:
                kind, fsize, size = "missing", 0, est
            items.append({"e": e, "kind": kind, "size": size, "fsize": fsize, "q": qn[0] if qn else None, "file": f,
                          "aired": bool(air and air <= now),
                          "recent": bool(air and (now - air).total_seconds() < settings.RECENT_AIR),
                          "rank": len(items), "in": False, "mins": ep_minutes(e, s)})
            seen.add(e["id"])
        if items:
            front = {id(it) for it in next_up(items)}
            run = 0
            for it in items:
                it["ahead"] = id(it) in front   # among the show's next AHEAD_HOURS (or AHEAD)
                it["pos"] = it["rank"] if settings.AHEAD else run   # (order())
                run += it["mins"]
            s0 = items[0]["e"]["seasonNumber"]
            left = sum(1 for it in items if it["e"]["seasonNumber"] == s0)
            later = [it["e"]["seasonNumber"] for it in items if it["e"]["seasonNumber"] > s0]
            # the next season joins once the front reaches past this one (the show's next
            # AHEAD_HOURS need it), or at NEXT_SEASON_AT left at the latest
            reach = any(it["ahead"] and it["e"]["seasonNumber"] > s0 for it in items)
            seasons = [s0] + ([later[0]] if later and (reach or left <= settings.NEXT_SEASON_AT) else [])
            for it in items:
                it["dl"] = it["kind"] == "present" or it["e"]["seasonNumber"] in seasons
            season_eps = {}
            for e in eps:
                if e["seasonNumber"] > 0:
                    season_eps.setdefault(e["seasonNumber"], []).append(e["id"])
            plans.append({"s": s, "items": items, "seasons": seasons, "est": est, "season_eps": season_eps})

    # a file whose deletion frees nothing (a seeding torrent keeps its bytes: downloads.frees_space)
    # is pinned: always kept, never deleted, and the room it holds is planned as taken. One that
    # can't be told (the torrent client is down) isn't deleted this run either
    for p in plans:
        for it in p["items"]:
            frees = it["kind"] != "present" or \
                downloads.frees_space(A, d, st, vol, cats, (it["file"] or {}).get("path") or "")
            it["pinned"], it["unsure"] = frees is False, frees is None
    # seasons only found as one season pack: one item each (whole_units)
    if whole_active():
        migrate_whole(st)
    units = whole_units(st, plans, by_dl, {s["id"] for s in mine}, dry, label) if whole_active() else []

    rescanned = st.setdefault("rescanned", {})
    for sid, eps in gone.items():
        if time.time() - rescanned.get(str(sid), 0) < 1800:
            continue
        lost = unwatched.get(sid, {})
        parts = [f"{util.ep_label([(e['seasonNumber'], e['episodeNumber']) for e in grp])} {what}"
                 for grp, what in (([e for e in eps if e["id"] not in lost], "watched"),
                                   ([e for e in eps if e["id"] in lost], "NOT watched")) if grp]
        util.log(f"{label}: {by_id[sid]['title']} {', '.join(parts)}: deleted from disk, asking Sonarr to rescan", dry)
        if not dry:
            # watched or skipped: not wanted again (checked on fresh data: not an upgrade's old path)
            sid_gone = {x["id"] for x in eps}
            ids = [e["id"] for e in apps.episodes(A, d, sid, fresh=True) if e["monitored"] and e["id"] in sid_gone
                   and not apps.ep_on_disk(e)]
            if ids:
                S.call("PUT", "/episode/monitor", body={"episodeIds": ids, "monitored": False})
                apps.set_monitored(d, ids, False)
            S.call("POST", "/command", body={"name": "RescanSeries", "seriesId": sid})
        rescanned[str(sid)] = time.time()
    for sid in list(rescanned):
        if int(sid) not in gone and time.time() - rescanned[sid] > 1800:
            rescanned.pop(sid)
    # unmonitor, and remove downloads that are only for these episodes (no blocklist)
    stop_ids = {it["e"]["id"] for _, it in unrequested + stopped}
    for why, lst in (("season not requested in Seerr", unrequested), ("show dropped", stopped)):
        if not lst:
            continue
        util.log(f"{label}: unmonitor ({why}): {'; '.join(sorted({p['s']['title'] for p, _ in lst}))} "
            f"{util.ep_label([(it['e']['seasonNumber'], it['e']['episodeNumber']) for _, it in lst])}", dry)
        for _, it in lst:
            q = it["q"]
            dl = q and downloads.dl_key(q)
            if dl and dl not in early_dequeued and all(r.get("episodeId") in stop_ids for r in by_dl.get(dl, [q])):
                util.log(f"{label}: remove download ({why}): {q.get('title')}", dry)
                if not dry:
                    downloads.remove_download(A, d, q, label)
                early_dequeued.add(dl)
        ids = [it["e"]["id"] for _, it in lst if it["e"]["monitored"]]
        if ids and not dry:
            S.call("PUT", "/episode/monitor", body={"episodeIds": ids, "monitored": False})
            apps.set_monitored(d, ids, False)
    if early_dequeued and not dry:
        # their files are deleted in the background: plan this user next run, with real numbers
        st["deferred"] = sorted(deferred)
        return True
    # requested movies that are out (or already downloading) get space before any TV
    movie_dl = {}
    for q in d["rqueue"]:
        if ((q.get("movie") or {}).get("path") or "").startswith(vol):
            movie_dl.setdefault(downloads.dl_key(q), q)
    q_by_movie = {q.get("movieId"): q for q in movie_dl.values()}
    lookups = st.setdefault("movie_lookup", {})
    wanted = []
    for m in sorted(movies, key=lambda m: m["id"]):
        q, mid = q_by_movie.get(m["id"]), str(m["id"])
        if m.get("hasFile") or not m.get("monitored") or not (m.get("isAvailable") or q):
            continue
        if q:
            wanted.append({"m": m, "q": q, "kind": "queued", "size": q.get("size") or 0, "in": False})
            continue
        lk = lookups.get(mid)
        if not lk or time.time() - lk["ts"] > (settings.MOVIE_LOOKUP_RETRY if lk.get("error") else downloads.movie_lookup_interval(m)):
            if lookup_jobs is None:
                lk = lookups[mid] = downloads.movie_lookup(A, m, dry, label)
            else:   # slow (up to 3 min): after every user's window (movie_lookups); till then the last one
                lookup_jobs.append((label, m))
                if not lk:
                    continue   # never looked up: planned next run, once its size is known
        if lk.get("size"):   # a release exists that fits, or is rejected only for lack of space
            wanted.append({"m": m, "q": None, "kind": "missing", "size": lk["size"], "in": False,
                           "fits": lk.get("fits"), "lookup_ts": lk["ts"]})
    wanted_dl = {downloads.dl_key(w["q"]) for w in wanted if w["q"]}

    # Every queued download costs its full size; what in-flight downloads already occupy on the
    # volume is added back (it's part of those sizes), so capacity stays put while they progress.
    cand_eps = {it["e"]["id"] for p in plans for it in p["items"]}
    other = 0
    for d_id, recs in by_dl.items():
        if d_id in early_dequeued:
            continue   # removed above (in a dry run: would be)
        # candidate episodes are charged their share (size / episodes) as items; the rest of a
        # download (e.g. the watched episodes of a season pack) is charged here
        n_rest = sum(1 for r in recs if r.get("episodeId") not in cand_eps)
        other += (recs[0].get("size") or 0) * n_rest / len(recs)
    other += sum(q.get("size") or 0 for k, q in movie_dl.items() if k not in wanted_dl)
    inflight = downloads.inflight_bytes(A, d, vol)
    present = sum(it["fsize"] for p in plans for it in p["items"])
    capacity = free + present + inflight - cfg.get("margin", settings.MARGIN) - other

    # Order: the next AHEAD_HOURS of episodes of every series (by viewing time, order(); rounds of
    # one episode each with AHEAD), then requested movies, then what's past them but already on disk or downloading. Nothing else past the next
    # AHEAD_HOURS is fetched. (AHEAD, when set, counts episodes instead: next_up)
    msearched = st.setdefault("movie_searched", {})
    # every item in the order allocate() takes them (order(): minutes ahead, then the round)
    in_order = sorted(((i, it) for i, p in enumerate(plans) for it in p["items"]), key=lambda x: order(x[1], x[0]))

    def allocate(cap):
        total, open_ = 0, [True] * len(plans)
        for p in plans:
            for it in p["items"]:
                it["in"] = it["kept"] = False
                if it.get("pinned") and not it.get("unit"):   # (its room is taken whatever the plan: first)
                    it["in"], it["kept"] = True, not it["ahead"]
                    total += it["size"]
        for w in wanted:
            w["in"] = False

        def take(u):
            nonlocal total
            u["in"] = True
            total += u["size"]
            for it in u["items"]:
                it["in"], it["kept"] = True, not it["ahead"]
        for u in units:   # a grabbed whole season (downloading or on disk): its room is taken, first
            u["in"] = False
            if u["committed"]:
                take(u)

        def fill_tv():
            nonlocal total
            for i, it in in_order:
                if not open_[i] or not it["ahead"]:
                    continue                           # closed, or past the show's next AHEAD_HOURS
                if it.get("unit"):
                    # a grabbed whole season is in already (its episodes count as the show's next
                    # ones); one waiting for its pack comes after the movies, and the show waits
                    if not it["in"]:
                        open_[i] = False
                    continue
                if it.get("pinned"):
                    continue
                committed = it["kind"] != "missing" or str(it["e"]["id"]) in st.get("searched", {})
                limit = cap + (settings.KEEP_SLACK if committed else 0)
                if not it["dl"] or total + it["size"] > limit:
                    open_[i] = False
                    continue
                it["in"] = True
                total += it["size"]

        fill_tv()
        for w in wanted:   # a movie already downloading always keeps its place
            committed = w["kind"] == "queued" or str(w["m"]["id"]) in st.get("movie_reserved", [])
            if w["kind"] == "queued" or total + w["size"] <= cap + (settings.KEEP_SLACK if committed else 0):
                w["in"] = True
                total += w["size"]
        # whole seasons waiting for their pack, oldest first, while they fit
        for u in units:
            slack = settings.KEEP_SLACK if u["rec"].get("reserved") else 0
            if not u["committed"] and total + u["size"] <= cap + slack:
                take(u)
        # past those, what's on disk stays (by viewing time, order(), while it fits): deletions after a gap only
        # make room for the next AHEAD_HOURS of every series and for movies. Then downloads
        # already running past them (also a grab by hand from a later season) stay in the room
        # that's left without deleting anything. Nothing else past the next AHEAD_HOURS is fetched: free
        # space stays free. "kept": in only through this step (past the window's fill)
        def keep(kind, cap):
            nonlocal total
            for _, it in in_order:
                if it["kind"] == kind and not it["in"] and total + it["size"] <= cap + settings.KEEP_SLACK:
                    it["in"] = it["kept"] = True
                    total += it["size"]
        keep("present", cap)
        keep("queued", cap - sum(it["fsize"] for p in plans for it in p["items"]
                                 if it["kind"] == "present" and not it["in"]))
        return total

    # A download that's kept because some of its episodes are in the window (a season pack) still
    # writes its other episodes too (and upgrades in it): reserve their share and fill the window
    # again, until the set of kept downloads stops changing.
    # (kept only grows, so capacity only shrinks and this settles; a download whose last
    # in-window episode drops out stays reserved this run: conservative, never over-committed)
    base = capacity
    ctx = {"plans": plans, "wanted": wanted, "downloads": by_dl, "allocate": allocate, "units": units,
           "capacity": base, "free": free, "my_sids": {s["id"] for s in mine}}
    if oversized_packs(A, st, dry, label, ctx):
        return True   # recompute without it next run
    def plan(start):
        """allocate(), then reserve the out-of-window share of downloads kept by in-window
        episodes and fill again; kept only grows, so this settles."""
        cap, kept = start, set()
        tot = allocate(cap)
        for _ in range(5):
            kept |= {downloads.dl_key(it["q"]) for p in plans for it in p["items"] if it["in"] and it["q"]}
            reserved = sum(it["size"] - it["fsize"] for p in plans for it in p["items"]
                           if not it["in"] and it["q"] and downloads.dl_key(it["q"]) in kept)
            if start - reserved == cap:
                break
            cap = start - reserved
            tot = allocate(cap)
        return cap, tot

    capacity, total = plan(base)
    # Downloads the plan doesn't keep are removed from the queue below. Plan again as if they're
    # already gone (their episodes missing again, at the usual estimate), so a big one being
    # dropped doesn't push everything else out of the window first.
    final_kept = {downloads.dl_key(it["q"]) for p in plans for it in p["items"] if it["in"] and it["q"]}
    drop = {dl: recs for dl, recs in by_dl.items()
            if dl not in final_kept and any(r.get("episodeId") in cand_eps for r in recs)}
    if drop:
        for p in plans:
            for it in p["items"]:
                if it["q"] and downloads.dl_key(it["q"]) in drop:
                    if it["kind"] == "present":
                        it["size"] = it["fsize"]
                    else:
                        it["kind"], it["size"] = "missing", p["est"]
                    it["q"] = None
        capacity, total = plan(base)
        final_kept = {downloads.dl_key(it["q"]) for p in plans for it in p["items"] if it["in"] and it["q"]}
    # deletions below only make room for what's really kept: downloads the final plan keeps
    capacity = base - sum(it["size"] - it["fsize"] for p in plans for it in p["items"]
                          if not it["in"] and it["q"] and downloads.dl_key(it["q"]) in final_kept)

    all_items = [(p, it) for p in plans for it in p["items"]]
    # still to download, incl. upgrades (a whole season's missing episodes: its pack, once)
    fetch = sum(it["size"] - it["fsize"] for _, it in all_items
                if it["in"] and not (it.get("unit") and it["kind"] == "missing")) \
        + sum(w["size"] for w in wanted if w["in"]) + sum(u["fetch"] for u in units if u["in"]) - inflight
    # files shared with an episode in the window (multi-episode files) are never deleted
    in_files = {(it["file"] or {}).get("id") for _, it in all_items if it["in"] and it["kind"] == "present"}
    outside = [(p, it) for p, it in all_items if it["kind"] == "present" and not it["in"]
               and (it["file"] or {}).get("id") not in in_files]
    # outside episodes hold just their file: an upgrade share in a kept download is already taken
    # out of capacity, and an upgrade the window doesn't keep is removed below
    need = total + sum(it["fsize"] for _, it in outside) - capacity - settings.KEEP_SLACK
    need = min(need, max(0, fetch))           # only delete to make room for earlier episodes
    # deleting goes by file: a file holding several episodes (S01E09-E10) frees its size once,
    # and all its episodes go
    by_file = {}
    for p, it in outside:
        by_file.setdefault(it["file"]["id"], []).append((p, it))
    evict, evict_files = [], set()
    p_of = {id(p): i for i, p in enumerate(plans)}
    for p, it in sorted(outside, key=lambda x: order(x[1], p_of[id(x[0])]), reverse=True):
        fid = it["file"]["id"]
        if need <= 0 or len(evict_files) >= settings.MAX_EVICT_PER_RUN:
            break
        if fid in evict_files or it.get("unsure"):
            continue
        evict_files.add(fid)
        evict += by_file[fid]
        need -= it["file"].get("size") or 0
    evict_ids = {it["e"]["id"] for _, it in evict}

    acts = {"search": [], "monitor": [], "unmonitor": [], "evict": [], "dequeue": [],
            "pause": [], "resume": []}
    searched = st.setdefault("searched", {})
    season_searched = st.setdefault("season_searched", {})   # covered by a season search, not yet by its own
    force_episode = set()
    paused = set(st.get("paused_upgrades", []))  # on disk, outside the window: unmonitored by us
    for _, it in all_items:                      # deferred ones that got a file again count as paused
        if it["kind"] == "present" and it["e"]["id"] in deferred:
            deferred.discard(it["e"]["id"])
            if not it["e"]["monitored"]:
                paused.add(it["e"]["id"])
    for p, it in all_items:
        e, eid = it["e"], it["e"]["id"]
        if it["kind"] == "present":
            if it["in"] and not it["kept"]:
                if eid in paused:
                    acts["resume"].append((p, it))
            else:   # outside the window, or only kept there (past the next AHEAD_HOURS): stays on disk
                if it["q"] and downloads.dl_key(it["q"]) not in final_kept:
                    acts["dequeue"].append((p, it))    # an upgrade for an episode outside the window
                if eid in evict_ids:
                    acts["evict"].append((p, it))
                elif e["monitored"]:
                    acts["pause"].append((p, it))      # no upgrades while outside the window
            continue
        if it.get("unit") and it["kind"] == "missing":
            # a whole season's missing episodes come with its pack, never searched one by one; its
            # first few stay monitored, so RSS still grabs a single release that turns up
            if it.get("unit_watch"):
                if not e["monitored"]:
                    acts["monitor"].append((p, it))
                deferred.discard(eid)
            elif e["monitored"]:
                acts["unmonitor"].append((p, it))
            else:
                deferred.add(eid)
            continue
        if it["kind"] == "queued" and it["in"] and it["kept"]:
            continue                    # downloading past the next AHEAD_HOURS: kept, not monitored (so a
                                        # failed one isn't replaced out there); paused once it's on disk
        if it["in"]:
            if not e["monitored"]:
                acts["monitor"].append((p, it))
            deferred.discard(eid)
            if it["kind"] == "missing" and it["aired"] and str(eid) not in searched:
                # aired recently and monitored all along: RSS gets it, and if not, it's searched
                # once it's RECENT_AIR old. Otherwise (it just entered the window, so its RSS
                # release may have passed while it was unmonitored) search now.
                if not (it["recent"] and e["monitored"]):
                    acts["search"].append((p, it))
            elif it["kind"] == "missing" and time.time() - season_searched.get(str(eid), time.time()) > settings.SEASON_FALLBACK:
                acts["search"].append((p, it))     # its season search didn't find it: episode search
                force_episode.add(eid)
        elif it["kind"] == "queued":
            if downloads.dl_key(it["q"]) not in final_kept:
                acts["dequeue"].append((p, it))
        elif e["monitored"]:
            acts["unmonitor"].append((p, it))
        else:
            deferred.add(eid)                          # already unmonitored: just remember it

    for u in units:                 # (what season_packs and the report go by: allocate() runs again there)
        u["planned_in"] = u["in"]
        if not u["committed"]:
            if u["in"] and not u["rec"].get("reserved"):
                util.log(f"{label}: reserve {u['size'] / 1e9:.1f} GB for {u['p']['s']['title']} S{u['n']}, "
                    f"a whole season pack", dry)
            u["rec"]["reserved"] = u["in"]
    report.append((label, free, capacity, total, plans, inflight, other, wanted, units, cfg.get("cap")))

    def names(lst):
        by = {}
        for p, it in lst:
            by.setdefault(p["s"]["title"], []).append((it["e"]["seasonNumber"], it["e"]["episodeNumber"]))
        return "; ".join(f"{t} {util.ep_label(v)}" for t, v in by.items())

    # what leaves the window is remembered as deferred before Sonarr is touched: if a call below
    # fails half-way, episodes already unmonitored (or deleted: Sonarr then unmonitors them itself)
    # must still be known, or nothing would ever fetch them again
    off = [x for x in acts["dequeue"] if x[1]["kind"] != "present"] + acts["evict"] + acts["unmonitor"]
    deferred.update(it["e"]["id"] for _, it in off)
    st["deferred"] = sorted(deferred)
    present_ids = {it["e"]["id"] for _, it in all_items if it["kind"] == "present"}
    evicted_ids = {it["e"]["id"] for _, it in acts["evict"]}

    def save_paused():
        # only this window's series' part of it is replaced (what's left: episodes gone from them)
        st["paused_upgrades"] = sorted((set(st.get("paused_upgrades", [])) - mine_eps)
                                       | ((paused & present_ids) - evicted_ids))

    seen_dl = set(early_dequeued)
    if acts["dequeue"]:
        util.log(f"{label}: remove queued (outside window): {names(acts['dequeue'])}", dry)
        for _, it in acts["dequeue"]:
            dl = downloads.dl_key(it["q"])
            if not dry and dl not in seen_dl:
                downloads.remove_download(A, d, it["q"], label)
            seen_dl.add(dl)
    if drop:   # planned as gone above
        # a release well above the series' usual episode size, for episodes that fit again at that
        # usual size: too big for this window, so blocklist it (else the next search grabs it
        # again) and let its episodes be searched again. Otherwise the window just shrank (or
        # another dropped download pushed it out), and the release may be fine later.
        refit = {it["e"]["id"] for _, it in all_items if it["in"] and it["kind"] == "missing"}
        est_of = {it["e"]["id"]: p["est"] for p, it in all_items}
        downloading = set()
        for dl, recs in drop.items():
            if dl in seen_dl:
                continue
            per_ep = (recs[0].get("size") or 0) / len(recs)
            too_big = any(r.get("episodeId") in refit and per_ep > settings.TOO_BIG * est_of.get(r.get("episodeId"), per_ep)
                          for r in recs)
            cands = [r for r in recs if r.get("episodeId") in cand_eps]   # never empty: see `drop`
            if not too_big and all(r["episodeId"] in refit for r in cands):
                # all it brings fits again once the others go: keep it (the next run plans it as
                # queued). Only then: a pack partly outside the window would write more than planned
                downloading.update(r["episodeId"] for r in cands)
                continue
            young_ghost = bool(recs[0].get("ghost") and recs[0].get("young"))
            what = "outside the window" if not too_big else \
                "too big for the window" + ("" if young_ghost else ", blocklisted")
            util.log(f"{label}: remove queued ({what}): {recs[0].get('title', str(dl))[:70]}"
                + (f" (a ghost under {settings.GHOST_MIN_AGE // 60} min old: once it's older)" if young_ghost else ""), dry)
            res = False
            if not dry:
                res = downloads.remove_download(A, d, recs[0], label, blocklist=too_big)
            seen_dl.add(dl)
            # its episodes that are in the window again: dequeue() told Sonarr not to search, so ours
            # runs (an episode search never grabs a season pack; a too-big release is blocklisted),
            # except for the monitored ones Sonarr searches itself after a ghost's blocklisting, and
            # all of them when the ghost can't be blocklisted (research_marks). A young ghost, or
            # one whose blocklisting is retried next run, isn't removed yet: no search now either (a
            # second release), the next run plans it again
            again = [r["episodeId"] for r in recs if r.get("episodeId") in refit]
            if young_ghost or res == downloads.RETRY:
                downloading.update(again)
            else:
                monitored = {e for e in again if (ep_of.get(e) or {}).get("monitored")}
                downloading.update(downloads.research_marks(st, again, res, monitored))
        # planned as missing, but still downloading: no search for them
        acts["search"] = [x for x in acts["search"] if x[1]["e"]["id"] not in downloading]
    if acts["evict"]:
        files = {it["file"]["id"]: it["file"].get("size") or 0 for _, it in acts["evict"]}
        util.log(f"{label}: delete {sum(files.values()) / 1e9:.1f} GB after a gap to make room: "
            f"{names(acts['evict'])}", dry)
        if not dry:
            for fid in files:
                downloads.delete_episode_file(S, fid)
    if acts["pause"]:
        util.log(f"{label}: pause upgrades (on disk, outside window): {names(acts['pause'])}", dry)
        ids = [it["e"]["id"] for _, it in acts["pause"]]
        if not dry:
            S.call("PUT", "/episode/monitor", body={"episodeIds": ids, "monitored": False})
            apps.set_monitored(d, ids, False)
        paused.update(ids)
        save_paused()     # right away: a failing call below mustn't lose what's unmonitored now
    if acts["resume"]:
        util.log(f"{label}: resume upgrades (back in window): {names(acts['resume'])}", dry)
        ids = [it["e"]["id"] for _, it in acts["resume"]]
        if not dry:
            S.call("PUT", "/episode/monitor", body={"episodeIds": ids, "monitored": True})
            apps.set_monitored(d, ids, True)
        paused.difference_update(ids)
    save_paused()
    if acts["unmonitor"]:
        util.log(f"{label}: defer (unmonitor): {names(acts['unmonitor'])}", dry)
    if off:
        ids = [it["e"]["id"] for _, it in off]
        if not dry:
            S.call("PUT", "/episode/monitor", body={"episodeIds": ids, "monitored": False})
            apps.set_monitored(d, ids, False)
        for i in ids:
            searched.pop(str(i), None)
            season_searched.pop(str(i), None)
    if acts["monitor"]:
        util.log(f"{label}: monitor (entered window): {names(acts['monitor'])}", dry)
        if not dry:
            ids = [it["e"]["id"] for _, it in acts["monitor"]]
            S.call("PUT", "/episode/monitor", body={"episodeIds": ids, "monitored": True})
            apps.set_monitored(d, ids, True)
    if acts["search"]:
        # a whole season in the window, aired and missing (nothing of it on disk or queued): a
        # season search, so Sonarr can pick a season pack; whatever it doesn't find gets an
        # episode search SEASON_FALLBACK later
        by_season = {}
        for p, it in acts["search"]:
            if it["e"]["id"] not in force_episode:
                by_season.setdefault((p["s"]["id"], it["e"]["seasonNumber"]), (p, []))[1].append(it)
        whole = []
        for (sid, n), (p, its) in by_season.items():
            ids = {it["e"]["id"] for it in its}
            if len(p["season_eps"].get(n, [])) > 1 and set(p["season_eps"][n]) <= ids:
                whole.append((p, sid, n, ids))
        in_whole = {i for _, _, _, ids in whole for i in ids}
        singles = [(p, it) for p, it in acts["search"] if it["e"]["id"] not in in_whole]
        for p, sid, n, ids in whole:
            util.log(f"{label}: search season: {p['s']['title']} S{n} (all of it in the window, so a season pack "
                f"can come)", dry)
            if not dry:
                S.call("POST", "/command", body={"name": "SeasonSearch", "seriesId": sid, "seasonNumber": n})
            for i in ids:
                searched[str(i)] = season_searched[str(i)] = time.time()
        if singles:
            util.log(f"{label}: search: {names(singles)}", dry)
            if not dry:
                S.call("POST", "/command",
                       body={"name": "EpisodeSearch", "episodeIds": [it["e"]["id"] for _, it in singles]})
            for _, it in singles:
                searched[str(it["e"]["id"])] = time.time()
                season_searched.pop(str(it["e"]["id"]), None)
    # forget searches for episodes that now have a file
    for p, it in all_items:
        if it["kind"] == "present":
            searched.pop(str(it["e"]["id"]), None)
            season_searched.pop(str(it["e"]["id"]), None)
    st["deferred"] = sorted(deferred)

    # movies: search once the room is really there (Radarr rejects releases bigger than free space),
    # once per lookup
    reserved = set(st.get("movie_reserved", []))
    msearch = []
    for w in wanted:
        m, mid = w["m"], str(w["m"]["id"])
        if not w["in"] or w["kind"] != "missing":
            continue
        if mid not in reserved and not w.get("fits"):
            util.log(f"{label}: reserve {w['size'] / 1e9:.1f} GB for movie {m['title']} ({m.get('year')})", dry)
        reserved.add(mid)
        if free >= w["size"] + 1e9 and msearched.get(mid, 0) < w["lookup_ts"]:
            msearch.append(w)
    if msearch:
        util.log(f"{label}: search movie: {'; '.join(w['m']['title'] for w in msearch)}", dry)
        if not dry:
            A["radarr"].call("POST", "/command",
                             body={"name": "MoviesSearch", "movieIds": [w["m"]["id"] for w in msearch]})
        for w in msearch:
            msearched[str(w["m"]["id"])] = time.time()
    missing = {str(w["m"]["id"]) for w in wanted if w["kind"] == "missing" and w["in"]}
    # only this window's movies' part of it is replaced (what's left: movies gone from it)
    my_movie_ids = {str(m["id"]) for m in movies}
    st["movie_reserved"] = sorted((set(st.get("movie_reserved", [])) - my_movie_ids) | (reserved & missing))
    still = {str(m["id"]) for m in movies if not m.get("hasFile") and m.get("monitored")} - \
        {str(w["m"]["id"]) for w in wanted if w["kind"] == "queued"}
    my_ids = {m["id"] for m in movies}
    all_ids = {m["id"] for m in d["movies"]}
    for cache in (msearched, lookups):   # forget movies that got a file, are downloading or left
        for mid in list(cache):
            if (int(mid) in my_ids and mid not in still) or int(mid) not in all_ids:
                cache.pop(mid)
    # forget season packs once nothing of them is queued and they're a month old
    for key, pk in list(st.get("packs", {}).items()):
        if pk.get("ts", 0) == 0:
            continue                    # (ts 0: to be looked up again now, a stalled or fake pack: not old)
        if int(key.split(":")[0]) in ctx["my_sids"] and time.time() - pk.get("ts", 0) > 30 * 86400 \
                and pk.get("dl") not in by_dl:
            st["packs"].pop(key)
    # season packs for episodes searches can't find: a slow lookup (up to 15 min), so run() does
    # it after every user's window, with this window's plan
    if pack_jobs is not None:
        # what a pack grab may count on: free space minus what's on its way already (the rest of
        # the queued downloads this window keeps, the movies searched just now)
        coming = sum(recs[0].get("sizeleft") or 0 for dl, recs in by_dl.items() if dl not in seen_dl) \
            + sum(q.get("sizeleft") or 0 for q in movie_dl.values()) + sum(w["size"] for w in msearch)
        pack_jobs.append((label, dict(ctx, capacity=capacity, free=free - coming)))
    return False


def movie_lookups(A, st, dry, jobs):
    """The movie release lookups the windows asked for (Radarr interactive searches, up to 3 minutes
    each), after every user's window so none waits on another's. Their results are planned next run."""
    lookups = st.setdefault("movie_lookup", {})
    for label, m in jobs:
        lookups[str(m["id"])] = downloads.movie_lookup(A, m, dry, label)


def print_report(report):
    for label, free, capacity, total, plans, inflight, other, wanted, units, cap in report:
        print(f"\n{label}: {free / 1e9:.1f} GB free{f' (cap {cap / 1e9:.0f} GB)' if cap else ''}, "
              f"{inflight / 1e9:.1f} GB in Downloads, "
              f"{other / 1e9:.1f} GB other downloads queued; {capacity / 1e9:.1f} GB usable for "
              f"requested movies + series, window uses {total / 1e9:.1f} GB")
        for w in wanted:
            print(f"  movie {w['m']['title']} ({w['m'].get('year')}): {w['kind']}, {w['size'] / 1e9:.1f} GB"
                  f"{'' if w['in'] else ', outside the window (does not fit)'}")
        for p in plans:
            codes = []
            for it in p["items"]:
                c = {"present": "F", "queued": "Q", "missing": "M"}[it["kind"]]
                codes.append(f"S{it['e']['seasonNumber']}E{it['e']['episodeNumber']}{c}{'' if it['in'] else '-'}")
            print(f"  {p['s']['title']} (fetching season {'+'.join(map(str, p['seasons']))}, "
                  f"~{p['est'] / 1e9:.1f} GB/ep): {' '.join(codes)}")
            for u in units:
                if u["p"] is p:
                    rec = u["rec"]
                    state = ("on disk" if all(it["kind"] == "present" for it in u["items"]) else "downloading") \
                        if u["committed"] else \
                        f"waiting for room since {time.strftime('%Y-%m-%d', time.localtime(rec.get('since', 0)))}" \
                        + ("" if u["planned_in"] else ", outside the window (does not fit)")
                    print(f"    S{u['n']} whole season ({u['size'] / 1e9:.1f} GB): {state}")
    if report:
        print("  (F on disk, Q queued, M missing; '-' = outside the window)")

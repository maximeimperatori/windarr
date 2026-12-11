"""Downloads: queues and history, cleanup, re-grabs Sonarr/Radarr won't import, imports they refuse for free space, fakes and stalled torrents, in-flight space, downloads in the wrong place."""

import os
import shutil
import time
from collections import Counter
from datetime import datetime, timezone
from . import settings, util, apps


def movie_lookup_interval(m):
    dates = [util.parse_ts(m.get(k)) for k in ("digitalRelease", "physicalRelease")]
    dates = [x for x in dates if x] or [x for x in [util.parse_ts(m.get("inCinemas"))] if x]
    released = min(dates) if dates else None
    recent = released and (datetime.now(timezone.utc) - released).days < settings.MOVIE_NEW_DAYS
    return settings.MOVIE_LOOKUP_NEW if recent else settings.MOVIE_LOOKUP_OLD


def misplaced_downloads(d, st, dry):
    """Whatever the client: a download in a user's queues (d: their data, d["user"]) that isn't in
    their download folders (its import would be a copy, on someone else's volume). Pushed once per
    download, not a setup problem: one download can land there without the setup being wrong, and
    windarr can't move it. Failed downloads don't count: one
    stays in the client's unfinished folder (Sonarr/Radarr grab another release if "Redownload
    Failed" is on). Nor does a usenet download until it's complete: SABnzbd keeps a job in its
    unfinished folder while verifying and unpacking it, and after a failed unpack (a full disk)."""
    seen = st.get("misplaced_seen")
    seen = seen if isinstance(seen, dict) else {}
    now = time.time()
    msgs = []
    owner = d.get("user")
    for q in d["queue"] + d["rqueue"] if owner in settings.USERS else []:
        dl, out = (q.get("downloadId") or "").upper(), q.get("outputPath")
        if not dl or q.get("ghost") or not out:
            continue
        status = str(q.get("status") or "").casefold()
        if status == "failed" or str(q.get("trackedDownloadState") or "").casefold().startswith("failed"):
            continue                   # a failed download stays where it was (SABnzbd's unfinished folder)
        if q.get("protocol") == "usenet" and status != "completed":
            continue                   # verifying, unpacking, or failed for a full disk ("warning"): not there yet
        if not util.in_folders(out, settings.USERS[owner]["downloads"]) and dl not in seen:
            seen[dl] = int(now)
            msgs.append(f"{q.get('title', dl)[:70]} is for {owner} but downloads to {out[:80]}, outside their "
                        f"download folders: it counts against the wrong space, and its import may be a copy "
                        f"(on another disk). Check which folder that client gives {owner}'s downloads.")
    st["misplaced_seen"] = {k: v for k, v in seen.items() if now - v < 7 * 86400}   # (a week: not again on a blip)
    for m in msgs:
        util.log(m, dry)
    if msgs and not dry:
        util.notify("windarr: a download is in the wrong place", "\n".join(msgs))


def stuck_regrabs(A, d, st, dry, which=("sonarr", "radarr")):
    """For torrent clients without an adapter: re-grabs Sonarr/Radarr won't import, found from
    their history alone, and pushed once each with what to do. They remember every download id
    they've imported (until they restart), so a torrent of the same release grabbed again is never
    queued or imported. Here: a grab sent to a torrent client without an adapter
    (st["torrent_clients_without_adapter"], by the name it has in Sonarr/Radarr) that their queue
    doesn't show REGRAB_PING_AFTER later (time for it to finish), of a download id they imported
    before, for an episode or movie still waiting for it (regrab_needed). (A client with an adapter
    is the windows' job: add_ghost_downloads, cleanup_downloads.) Each grab is judged once (st["stuck_seen"], by download
    id and grab time: the same release grabbed again later is judged again). A history that
    can't be read is tried again next run."""
    seen = st.setdefault("stuck_seen", {})
    now = time.time()
    for k in [k for k, ts in seen.items() if now - ts > settings.GRAB_PROTECT + 86400]:
        seen.pop(k)
    queued, judged = tracked_hashes(d), set()
    clients = set(st.get("torrent_clients_without_adapter") or [])
    msgs = []
    for app in which:
        if A.get(app) is None:
            continue
        try:
            grabs_since = A[app].get("/history/since", eventType=1,
                                     date=util.utc_iso(now - settings.GRAB_PROTECT - settings.REGRAB_PING_AFTER))
        except (util.ApiError, util.Outage):
            continue                       # (tried again next run)
        for g in grabs_since:
            h, when = (g.get("downloadId") or "").upper(), util.parse_ts(g.get("date"))
            key = f"{app}:{h}:{g.get('date')}"
            if f"{app}:{(g.get('data') or {}).get('downloadClientName')}" not in clients:
                continue                   # another client's (usenet, or one with an adapter)
            if not h or h in queued or (app, h) in judged or key in seen or when is None \
                    or now - when.timestamp() < settings.REGRAB_PING_AFTER:
                continue
            try:
                recs = download_history(A, d, app, h)
                grabs = grab_run(A, d, app, h)
                imported_before = any(r.get("eventType") == "downloadFolderImported" for r in recs)
                needed = bool(grabs) and imported_before and regrab_needed(A, d, app, grabs)
            except (util.ApiError, util.Outage):
                continue                   # (noted for run()'s alert; tried again next run, not judged yet)
            judged.add((app, h))
            for r in grabs + [g]:          # (a pack's grab has a record per episode, each its own date)
                seen[f"{app}:{h}:{r.get('date')}"] = int(now)
            if not needed:
                continue                   # imported since, a first grab, or nothing waits for it
            name = app.capitalize()
            msgs.append(f"{name} grabbed {(g.get('sourceTitle') or h)[:80]} again after importing that same "
                        f"release before, so it won't import it by itself (it remembers imported downloads "
                        f"until it restarts). Once it has finished, import it with {name}'s Manual Import, "
                        f"or remove it in the client.")
    for m in msgs:
        util.log(m, dry)
    if msgs and not dry:
        util.notify("windarr: a download won't be imported", "\n".join(msgs))


def torrents(A, d):
    """The torrent adapter's torrent list, fetched once per run; None while it's unreachable or
    answers with an error, or when
    there's no adapter for the torrent client in use (A["torrent"] is None: the torrent extras are off)."""
    if "_torrents" not in d and A.get("torrent") is None:
        d["_torrents"] = None
    if "_torrents" not in d:
        try:
            d["_torrents"] = A["torrent"].torrents()
        except (util.Outage, util.ApiError) as e:   # (an error answer too: the extras wait, the run goes on)
            if isinstance(e, util.ApiError):
                util.log(f"(the torrent list can't be read this run: {str(e)[:150]})")
            d["_torrents"] = None
    return d["_torrents"]


def torrent_files(A, d, h):
    cache = d.setdefault("_tfiles", {})
    if h not in cache:
        cache[h] = A["torrent"].files(h)
    return cache[h]


def tracked_hashes(d):
    """Download hashes a queue tracks (Sonarr's, Radarr's, and the ghosts added to Sonarr's)."""
    return {(q.get("downloadId") or "").upper() for q in d["queue"] + d["rqueue"]}


def is_media(name, size=None, largest=None):
    """A video file Sonarr/Radarr would import (not a sample, .nfo, subtitle, artwork, ...). With
    sizes, a file named like a sample is one only if it's also small (under a tenth of the torrent's
    largest video): an episode titled "Sample" ("Show.S01E05.Sample.mkv") stays an episode."""
    if not name.lower().endswith(settings.MEDIA_EXT):
        return False
    if not settings.SAMPLE_RE.search(name):
        return True
    return size is not None and largest is not None and size >= largest / 10


def torrent_links(A, d, t, media_only=False):
    """(highest and lowest hardlink count, bytes on disk, a file is missing) over a torrent's files;
    files set to "do not download" in qBittorrent are never on disk and don't count. media_only:
    only its video files (what an import links into the library)."""
    on, gone = torrent_disk_files(A, d, t)
    vals = [v for v in on.values() if v[3] or not media_only]
    links = [v[0] for v in vals]
    return (max(links, default=0), min(links, default=0), sum(v[1] for v in vals),
            any(media or not media_only for media in gone.values()))


def torrent_disk_files(A, d, t):
    """A torrent's files, read once per run: ({name: (hardlink count, bytes on disk, (device,
    inode), a video file)} for the ones on disk, {name: a video file} for the missing ones).
    Files set to "do not download" are never on disk and left out."""
    cache = d.setdefault("_tdisk", {})
    if t["hash"] not in cache:
        files = torrent_files(A, d, t["hash"])
        largest = max((f.get("size") or 0 for f in files if f["name"].lower().endswith(settings.MEDIA_EXT)), default=0)
        on, gone = {}, {}
        for f in files:
            if f.get("priority", 1) == 0:
                continue
            media = is_media(f["name"], f.get("size"), largest)
            try:
                sb = os.lstat(os.path.join(t["save_path"], f["name"]))
            except FileNotFoundError:
                gone[f["name"]] = media
                continue
            on[f["name"]] = (sb.st_nlink, sb.st_blocks * 512, (sb.st_dev, sb.st_ino), media)
        cache[t["hash"]] = (on, gone)
    return cache[t["hash"]]


def lost_from_library(A, d, t, linked):
    """free_packs_early: the video files of torrent `t` that were hardlinked into the library
    before (linked: {hash: [names]}, kept up to date here) and aren't any more. A file that was
    never linked (an extra Radarr doesn't import, an episode Sonarr skipped) doesn't count."""
    h = t["hash"].upper()
    files = torrent_disk_files(A, d, t)[0]
    now_linked = {n for n, (links, _, _, media) in files.items() if media and links > 1}
    seen = set(linked.get(h, ())) & set(files)
    linked[h] = sorted(seen | now_linked)
    return sorted(seen - now_linked)


def arr_owners(st):
    """What marks a torrent as Sonarr's/Radarr's, from the setup check: (their categories, their
    download clients' Directories). None until the setup check has run: no torrent is touched then."""
    if st.get("arr_categories") is None:
        return None
    return set(st["arr_categories"]), tuple(st.get("arr_directories") or ())


def arr_owned(t, owners):
    """Is torrent `t` Sonarr's/Radarr's: in one of their categories (its category, or any of its
    labels: Transmission), or saved in one of their download clients' Directories (an entry with a
    Directory finds its torrents there, as Sonarr/Radarr do; Sonarr 4 can't combine one with a
    category for Transmission)? `owners`: arr_owners()."""
    cats, dirs = owners
    return t.get("category") in cats or not cats.isdisjoint(t.get("labels") or ()) \
        or util.in_folders(t.get("save_path"), dirs)


def cleanup_candidate(t, vol, categories, tracked):
    """A finished torrent cleanup may remove (if its files say so): on `vol`, Sonarr's/Radarr's
    (arr_owned), settled, not in a queue, finished ORPHAN_AGE ago."""
    return ((t.get("content_path") or "").startswith(vol) and t.get("progress", 0) >= 1
            and categories is not None and arr_owned(t, categories)
            and t.get("state") not in settings.UNSETTLED and t["hash"].upper() not in tracked
            and time.time() - (t.get("completion_on") or 0) >= settings.ORPHAN_AGE)


def frees_space(A, d, st, vol, categories, path):
    """Would deleting library file `path` free its space, now or through the next run's cleanup?
    Yes when no other hardlink holds it; when its other link is in a torrent cleanup removes once
    a file of it leaves the library (free_packs_early: a file cleanup saw linked); or when it's the
    only file of its torrent still in the library (the whole torrent goes then). No otherwise: a
    seeding torrent (or something else) keeps the bytes, so deleting it would only lose an
    episode. None (can't tell) when the torrent adapter's client can't be read."""
    try:
        sb = os.lstat(path)
    except FileNotFoundError:
        return False
    if sb.st_nlink <= 1:
        return True
    cache = d.setdefault("_inodes", {})
    if vol not in cache:            # (once per run and volume: only needed when a file has another link)
        ts = torrents(A, d) if A.get("torrent") is not None else []
        inodes = None if ts is None else {}
        tracked = tracked_hashes(d)
        for t in ts or []:
            if cleanup_candidate(t, vol, categories, tracked):
                for name, (_, _, ino, _) in torrent_disk_files(A, d, t)[0].items():
                    inodes[ino] = (t, name)
        cache[vol] = inodes
    if cache[vol] is None:
        return None
    hit = cache[vol].get((sb.st_dev, sb.st_ino))
    if hit is None or sb.st_nlink > 2:
        return False                # its other link isn't a torrent cleanup can remove
    t, name = hit
    if torrent_disk_files(A, d, t)[1]:
        return False                # a file of it is missing: cleanup leaves it alone, so would its bytes
    if settings.FREE_PACKS_EARLY and name in st.get("linked_seen", {}).get(t["hash"].upper(), ()):
        return True
    ino = (sb.st_dev, sb.st_ino)
    return all(links <= 1 or i == ino for links, _, i, _ in torrent_disk_files(A, d, t)[0].values())


def download_history(A, d, app, h):
    """An app's whole history for download `h`, newest first. Fetched once per run, in one request
    (a big pack grabbed a few times has hundreds of records, many with the same date: paging by
    date wouldn't be stable). Raises RuntimeError/Outage when the history can't be read (not cached:
    tried again, except after a timeout: that app isn't asked again this run);
    d["_lookup_ok"] / d["_lookup_error"] (the run's first error) feed run()'s alert."""
    cache = d.setdefault("_history", {})
    key = (app, h.upper())
    if key not in cache:
        if app in d.get("_hist_down", ()):
            raise util.Outage(f"{app} history didn't answer earlier in this run")
        try:
            cache[key] = A[app].get("/history", timeout=90, downloadId=h.upper(), pageSize=2000, sortKey="date",
                                    sortDirection="descending")["records"]
        except (util.ApiError, util.Outage) as e:
            d.setdefault("_lookup_error", f"{app} history: {e}"[:200])
            if isinstance(e, util.Outage):      # a hanging app would cost 90 s per torrent
                d.setdefault("_hist_down", set()).add(app)
            raise
        d["_lookup_ok"] = True
    return cache[key]


def grab_run(A, d, app, h):
    """The grabs at the top of an app's history for download `h`: newest first, back to its newest
    other event (one record per episode; re-grabs of the same release repeat them). Raises like
    download_history."""
    recs = download_history(A, d, app, h)
    other = next((i for i, r in enumerate(recs) if r.get("eventType") != "grabbed"), None)
    return recs if other is None else recs[:other]


def regrab_needed(A, d, app, grabs):
    """Of a download's latest grabs, the ones still waiting for their episode or movie: it's still
    in Sonarr/Radarr, has no file on disk (they notice a deleted one only at their next rescan) and
    no other download queued for it."""
    if "_wait_ctx" not in d:      # the same for every download of the run
        d["_wait_ctx"] = {"real_eps": {q.get("episodeId") for q in d["queue"] if not q.get("ghost")},
                          "real_movies": {q.get("movieId") for q in d["rqueue"]},
                          "movie_of": {m["id"]: m for m in d["movies"]},
                          "series_ids": {s["id"] for s in d["series"]}}
    ctx = d["_wait_ctx"]
    if app == "sonarr":
        return [r for r in grabs if r.get("episodeId") and r.get("seriesId") in ctx["series_ids"]
                and r["episodeId"] not in ctx["real_eps"] and r["episodeId"] not in apps.eps_on_disk(A, d, r["seriesId"])]
    return [r for r in grabs if r.get("movieId") in ctx["movie_of"] and r["movieId"] not in ctx["real_movies"]
            and not apps.movie_on_disk(ctx["movie_of"][r["movieId"]])]


def waiting_grab(A, d, h, managed=frozenset(), kept=frozenset()):
    """Is download `h` a Sonarr/Radarr grab still waiting for an import? A re-grab of a release the
    app imported once before: it remembers those until it restarts and never queues or imports them
    again. Yes when its newest events are grabs, the first of them less than GRAB_PROTECT ago (more
    re-grabs of the same release don't restart the clock), for an episode or movie that has no file
    on disk (Sonarr/Radarr notice a deleted one only at their next rescan) and no other download
    queued, and, in a series a window manages (`managed`), that the window still wants (monitored,
    or `kept`: as add_ghost_downloads sees it) or that someone picked by hand (Sonarr's interactive
    search: a re-grab to rewatch something is for an episode Sonarr unmonitored when its file
    went). Elsewhere (no-window series) any such episode counts.
    Returns that app's name, "" if not, None when that can't be told (a failed lookup is noted in
    d["_lookup_error"]: run() pushes when that keeps happening)."""
    for app in ("sonarr", "radarr"):
        if A.get(app) is None:
            continue
        try:
            grabs = grab_run(A, d, app, h)
            first = util.parse_ts(grabs[-1].get("date")) if grabs else None
            if first is None or time.time() - first.timestamp() >= settings.GRAB_PROTECT:
                continue          # no recent grab (one without a date counts as old)
            # (a series or movie that's no longer in Sonarr/Radarr has nothing to import into)
            needed = regrab_needed(A, d, app, grabs)
            if app == "sonarr":
                needed = [r for r in needed
                          if r["seriesId"] not in managed or r["episodeId"] in kept
                          or (r.get("data") or {}).get("releaseSource") == "InteractiveSearch"
                          or (apps.ep_map(A, d, r["seriesId"]).get(r["episodeId"]) or {}).get("monitored")]
        except (util.ApiError, util.Outage) as e:   # (a timeout counts too: it keeps the torrent just the same)
            d.setdefault("_lookup_error", f"{app}: {e}"[:200])
            return None
        if needed:
            return app
    return ""


def cleanup_downloads(A, d, st, vol, dry, label, categories, managed=frozenset(), folders=(), mount=True):
    """Free space from download leftovers on a volume: finished torrents whose files are no longer
    hardlinked into the library (watched and deleted by Media Cleaner, or never imported) and old
    _FAILED_ and empty _UNPACK_ SABnzbd folders (in `folders`, the user's download folders, or one level down). Only Sonarr's/Radarr's torrents (`categories`: arr_owners(), their
    categories and their clients' Directories), never manual or Prowlarr ones; None (not known yet): no
    torrent is touched. A torrent that's a re-grab still waiting for its import (waiting_grab) is
    kept: a push once it has been finished for REGRAB_PING_AFTER, removed once its grab is
    GRAB_PROTECT old. One that can't be told is kept too. With free_packs_early, a torrent goes
    as soon as one of its video files that was in the library isn't any more (lost_from_library):
    the files still in the library keep their bytes through their hardlinks, and each one freed
    later frees its space right away. Returns bytes freed."""
    freed = 0
    if mount and not util.space_there(vol):
        return 0                      # volume gone: its torrents' files would all look "missing" (a folder:
                                      # window() checked it, util.space_problem)
    tracked = tracked_hashes(d)
    ghosts_done, kept = st.get("ghosts_done", {}), util.kept_ids(st)
    pinged = st.setdefault("regrab_pinged", {})
    if not settings.FREE_PACKS_EARLY:
        st.pop("linked_seen", None)    # (stale once it's off: it'd judge files by what it saw back then)
    linked = st.setdefault("linked_seen", {}) if settings.FREE_PACKS_EARLY else None
    gone, early, msgs = [], [], []
    ts = torrents(A, d)
    for t in ts or []:                 # qBittorrent unreachable: nothing to clean up this run
        if not cleanup_candidate(t, vol, categories, tracked):
            continue
        links, _, size, missing = torrent_links(A, d, t)
        if missing:                    # a missing file: can't verify it, leave the torrent alone
            continue
        lost = []
        if links != 1:
            lost = lost_from_library(A, d, t, linked) if linked is not None else []
            if not lost:
                continue
        h = t["hash"].upper()
        # a ghost we imported or gave up on is settled (an import by its files leaves the grab newest)
        app = "" if h in ghosts_done else waiting_grab(A, d, h, managed, kept)
        if app is None:
            continue                   # can't tell whether it still waits for its import: keep it
        if app:
            if time.time() - (t.get("completion_on") or 0) > settings.REGRAB_PING_AFTER and h not in pinged:
                msgs.append(f"{app.capitalize()} grabbed {t['name'][:80]} again after importing it once "
                            f"before, so it won't import it by itself. Import it by hand with "
                            f"{app.capitalize()}'s Manual Import; windarr removes it "
                            f"{settings.GRAB_PROTECT // 86400} days after the grab otherwise.")
                pinged[h] = int(time.time())
            continue
        if lost:
            files = torrent_disk_files(A, d, t)[0]
            n_in = sum(1 for links, _, _, media in files.values() if media and links > 1)
            early.append((t, sum(b for links, b, _, _ in files.values() if links <= 1), len(lost), n_in))
        else:
            gone.append((t, size))
    if ts is not None:                 # forget what's remembered for torrents qBittorrent no longer has
        present = {t["hash"].upper() for t in ts}
        for mem in (pinged, linked or {}):
            for h in [h for h in mem if h not in present]:
                mem.pop(h)
    for m in msgs:
        util.log(f"{label}: {m}", dry)
    if msgs and not dry:
        util.notify("windarr: download won't be imported", "\n".join(msgs))
    if gone:
        freed += sum(s for _, s in gone)
        util.log(f"{label}: remove finished torrents that aren't in the library ({freed / 1e9:.1f} GB): "
            + "; ".join(t["name"][:70] for t, _ in gone), dry)
    for t, b, n_lost, n_in in early:
        freed += b
        util.log(f"{label}: stop seeding {t['name'][:70]} ([window] free_packs_early): {n_lost} of its videos left "
            f"the library, the {n_in} still there keep their library copy ({b / 1e9:.1f} GB freed now, the rest as "
            f"they go)", dry)
    out = [t for t, _ in gone] + [t for t, *_ in early]
    if out and not dry:
        try:
            A["torrent"].delete([t["hash"] for t in out])
        except util.ApiError as e:     # (the client said no: nothing freed, tried again next run)
            util.log(f"{label}: removing those torrents didn't work, trying again next run: {str(e)[:150]}")
            return remove_leftovers(A, st, folders, dry, label)
        deleted = {t["hash"] for t in out}
        d["_torrents"] = [t for t in d["_torrents"] if t["hash"] not in deleted]
        for t in out:
            (linked or {}).pop(t["hash"].upper(), None)
    freed += remove_leftovers(A, st, folders, dry, label)
    return freed


def remove_leftovers(A, st, folders, dry, label):
    """What the usenet client left behind in a user's download folders (its adapter's leftovers()):
    each removed by the adapter's remove(path) when it has one (it knows what may only go when
    empty), else whole. One that can't be measured or removed is logged and pushed once
    (st["stuck_leftovers"], in the user's own state: {path: why}, remembered while it keeps failing the
    same way; 0.6's entries, by user, start afresh) and tried again
    every run (remembered until it's removed or gone); one the adapter declines (remove() returns
    False) waits quietly; one gone meanwhile is fine. The client being down skips it all for this run. Returns the bytes freed."""
    ad = A.get("usenet")
    if ad is None:
        return 0
    try:
        paths = ad.leftovers(folders)
    except (util.Outage, util.ApiError) as e:
        util.log(f"{label}: {ad.name} leftovers not checked this run: {e}", dry)
        return 0
    before = st.get("stuck_leftovers")
    before = {p: why for p, why in before.items() if isinstance(why, str)} if isinstance(before, dict) else {}
    # remembered while the path is there and not removed, whether or not this run tried it (a busy
    # client, a decline, a folder young again after a failed attempt): pushed once
    now_stuck = {p: why for p, why in before.items() if os.path.lexists(p)}
    freed = 0
    for p in paths:
        try:
            size = 0 if os.path.islink(p) else util.tree_bytes(p)   # (a link frees nothing)
            if not dry and not (ad.remove(p) if callable(getattr(ad, "remove", None)) else util.remove_whole(p)):
                continue               # (declined: not now)
        except (util.Outage, util.ApiError) as e:
            util.log(f"{label}: {ad.name} leftovers not removed this run: {e}", dry)
            break
        except FileNotFoundError:
            if not os.path.lexists(p):
                continue               # (gone meanwhile: nothing to do)
            why = "it can't be read or removed"
        except OSError as e:
            why = f"{type(e).__name__}: {e}"[:200]
        else:
            util.log(f"{label}: remove {ad.name} leftover {os.path.basename(p)[:80]} ({size / 1e9:.1f} GB)", dry)
            freed += size
            now_stuck.pop(p, None)
            continue
        msg = f"{label}: can't remove {ad.name} leftover {p} ({why}); it keeps its space until it's removed"
        if dry:
            util.log(msg, dry)
            continue
        now_stuck[p] = why
        if before.get(p) != why:
            util.log(msg)
            util.notify("windarr: a download leftover can't be removed", msg)
    if not dry:
        st["stuck_leftovers"] = now_stuck
    return freed


def movie_lookup(A, m, dry, label):
    """Ask Radarr which releases exist for a movie (interactive search, no grab). Returns the size
    of its preferred release that is either allowed now or rejected only for lack of disk space;
    size 0 when there's nothing usable, so no space gets reserved for it."""
    now = time.time()
    try:
        rel = A["radarr"].call("GET", "/release", {"movieId": m["id"]}, timeout=180) or []
    except (util.Outage, RuntimeError) as e:
        util.log(f"{label}: release lookup for {m['title']} failed ({e}), retrying in an hour", dry)
        return {"ts": now, "size": 0, "error": True}

    ok = [r for r in rel if not r.get("rejected")]
    tight = [r for r in rel if r.get("rejected") and space_only(r.get("rejections"))]
    pick = (ok or tight or [None])[0]
    if not pick:
        util.log(f"{label}: no usable release for movie {m['title']} ({len(rel)} found), "
            f"not reserving space; looking again in {movie_lookup_interval(m) / 86400:g} days", dry)
        return {"ts": now, "size": 0}
    return {"ts": now, "size": pick.get("size") or 0, "fits": bool(ok)}


def space_only(msgs):
    return bool(msgs) and all(("free space" in m.lower() or "disk space" in m.lower()) for m in msgs)


def manual_import_files(A, app, folder, dl):
    """Manual Import's candidates for a download, minus files rejected for anything but free space
    (a hardlink/move on the same volume needs none), ready for the ManualImport command. dl=None:
    look the folder up by its files alone."""
    files = []
    params = {"folder": folder, "filterExistingFiles": "false"}
    if dl:
        params["downloadId"] = dl
    for it in A[app].get("/manualimport", **params):
        if not space_only([r.get("reason", "") for r in it.get("rejections") or []]) and it.get("rejections"):
            continue
        f = {k: it.get(k) for k in ("path", "quality", "languages", "releaseGroup", "indexerFlags")}
        if dl:
            f["downloadId"] = dl
        if app == "sonarr":
            if not it.get("series") or not it.get("episodes"):
                continue
            f.update(seriesId=it["series"]["id"], episodeIds=[e["id"] for e in it["episodes"]],
                     releaseType=it.get("releaseType"))
        else:
            if not it.get("movie"):
                continue
            f["movieId"] = it["movie"]["id"]
        files.append(f)
    return files


def add_ghost_downloads(A, d, st, vol, mine):
    """Sonarr keeps every download hash it imported marked "imported" in memory (until it restarts),
    so a release grabbed again (an episode whose file was deleted to make room came back into the
    window) never shows in its queue and is never imported. Add such "ghost" downloads on `vol` to
    d["queue"] as queue-like records (one per episode, trackedDownloadState "ghost"): the window
    then counts their space, unblock_imports imports them once finished, and remove_download()
    removes them through qBittorrent. A ghost: a torrent on the volume that no queue tracks, isn't
    hardlinked into the library (not all of its video files), and whose newest
    Sonarr history event is a grab for one of this user's series, for episodes no real queued
    download is for. A ghost we imported (all its video files in the library now, or every
    episode it was grabbed for that the window still wants has a file on disk) or gave up on is
    remembered (ghosts_done): an import we ran by hand leaves Sonarr's newest event for the hash a
    grab, so it would look like a ghost again once its library copy is deleted. Returns True when a
    history lookup timed out (the window then waits a run: it can't see every ghost)."""
    ts = torrents(A, d)
    if not ts or A.get("sonarr") is None:
        return
    known, done = st.setdefault("ghosts", {}), st.setdefault("ghosts_done", {})
    present = {t["hash"].upper() for t in ts}
    for lst in (known, done):              # forget hashes qBittorrent no longer has
        for h in [h for h in lst if h not in present]:
            lst.pop(h)
    tracked = tracked_hashes(d)
    real_eps = {q.get("episodeId") for q in d["queue"] if not q.get("ghost")}
    sids = {s["id"] for s in mine}
    now = time.time()
    kept = util.kept_ids(st)                    # deferred or upgrades paused: unmonitored, still wanted
    unsure = False

    def lacking(grabs):
        """Grabbed episodes the window still wants (monitored, or kept) that have no file on disk."""
        mon = {e["id"] for sid in {r["seriesId"] for r in grabs} for e in apps.episodes(A, d, sid) if e["monitored"]}
        return [r for r in grabs if (r["episodeId"] in mon or r["episodeId"] in kept)
                and r["episodeId"] not in apps.eps_on_disk(A, d, r["seriesId"])]

    for t in ts:
        h = t["hash"].upper()
        if h in tracked or h in done or not (t.get("content_path") or "").startswith(vol):
            continue
        if t.get("state") in settings.UNSETTLED:
            continue
        finished = t.get("progress", 0) >= 1
        if finished:
            _, lowest, _, missing = torrent_links(A, d, t, media_only=True)
            if lowest > 1 and not missing:
                # every video file is in the library (samples by name and size, see is_media):
                # an imported download, seeding; a known ghost we imported (also when its grab named
                # an episode the pack lacks). No history lookup needed
                if h in known:
                    done[h] = int(now)
                    known.pop(h)
                continue
        try:
            grabs = grab_run(A, d, "sonarr", h)
        except util.ApiError:
            continue                        # can't tell: not a ghost this run
        except util.Outage:
            unsure = True                   # a timeout: the window can't trust its picture this run
            continue
        mine_grabs = [r for r in grabs if r.get("seriesId") in sids and r.get("episodeId")]
        if not grabs or (finished and mine_grabs and not lacking(mine_grabs)):
            # settled: its newest event isn't a grab any more (imported by its download id, failed),
            # or every episode it was grabbed for that the window still wants has a file on disk
            # (whatever of it isn't linked doesn't matter: .nfo files, samples, extras, episodes whose
            # library file is another release, watched ones). Known: a ghost we imported. Not known:
            # a re-grab with nothing left to import (cleanup decides). Grabs for a series that left
            # this window (e.g. tagged no-window) aren't settled here: below
            if h in known:
                done[h] = int(now)
                known.pop(h)
            continue
        per_ep = {r["episodeId"]: r for r in mine_grabs if r["episodeId"] not in real_eps}
        if not per_ep:
            # not (or no longer) a ghost of this window: its series left it, or real downloads cover
            # its episodes. Forget it (a later sighting starts with fresh tries); cleanup decides
            known.pop(h, None)
            continue
        known.setdefault(h, {"tries": 0})
        for r in per_ep.values():           # one record per episode (re-grabs repeat the same episodes)
            d["queue"].append({
                "id": f"ghost:{h}", "ghost": True, "downloadId": h, "seriesId": r["seriesId"],
                "episodeId": r["episodeId"], "size": t.get("size") or 0, "sizeleft": t.get("amount_left") or 0,
                "title": t["name"], "protocol": "torrent", "status": "ghost", "grabId": grabs[0]["id"],
                "releaseSource": (grabs[0].get("data") or {}).get("releaseSource"),
                "indexer": (grabs[0].get("data") or {}).get("indexer"),
                "grabbedAt": (util.parse_ts(grabs[-1].get("date")) or datetime.now(timezone.utc)).timestamp(),
                "young": now - (t.get("added_on") or 0) < settings.GHOST_MIN_AGE,
                "trackedDownloadState": "ghost", "outputPath": t.get("content_path")})
    return unsure


def remove_download(A, d, q, label, blocklist=False):
    """Remove a queued download (with its files): through Sonarr's queue (told not to search a
    replacement), or for a ghost straight from qBittorrent, its grab marked failed first when
    `blocklist` (fail_grab: its queue doesn't track it). A young ghost is left for the next run.
    Returns whether Sonarr searches its (monitored) episodes itself: True for a blocklisted ghost
    with Redownload Failed on, None when it can't be blocklisted any more (removed anyway), RETRY
    when that failed for now (not removed: the next run tries again), False otherwise (our own
    search must run)."""
    if q.get("ghost"):
        if q.get("young"):
            return False    # may be a grab Sonarr's queue doesn't show yet: next run decides
        res = fail_grab(A, d, q, label) if blocklist else False
        if res == RETRY:
            return RETRY
        A["torrent"].delete([q["downloadId"]])
        return res
    dequeue(A["sonarr"], q["id"], blocklist)
    return False


def research_marks(st, eids, sonarr_searches, monitored=frozenset()):
    """After removing a download, its episodes that are still wanted: our own search runs again
    (marks cleared), except for monitored ones Sonarr searches itself (sonarr_searches True: its
    search skips unmonitored ones), and for all of them when the release couldn't be blocklisted
    (None: a search would just grab it again). Those are marked searched: no search of ours, only
    the season-pack lookup later if they stay missing. Returns the ones marked."""
    searched, season_searched = st.setdefault("searched", {}), st.setdefault("season_searched", {})
    marked = set()
    for e in eids:
        season_searched.pop(str(e), None)
        if sonarr_searches is None or (sonarr_searches is True and e in monitored):
            searched[str(e)] = time.time()
            marked.add(e)
        else:
            searched.pop(str(e), None)
    return marked


def unblock_imports(A, d, st, vol, dry, label):
    """Sonarr/Radarr refuse an import when the volume has less free space than the file, even for
    a hardlink or a move within the same volume, which needs no space. For the user's downloads
    that sit in their space and are blocked only by that check, run the import via Manual Import."""
    tried = st.setdefault("manual_import", {})
    live = set()
    for app, recs in (("sonarr", d["queue"]), ("radarr", d["rqueue"])):
        done = set()
        for q in list(recs):           # (a copy: give_up_ghost drops a ghost's records from the queue)
            dl = q.get("downloadId")
            live.add(dl)
            target = apps.series_path(d, q.get("seriesId")) if app == "sonarr" else \
                ((q.get("movie") or {}).get("path") or "")
            if not dl or dl in done or not target.startswith(vol) or \
                    not (q.get("outputPath") or "").startswith(vol):
                continue
            done.add(dl)
            msgs = [m for sm in q.get("statusMessages") or [] for m in sm.get("messages") or []]
            want_now = None
            if q.get("ghost"):
                # finished, and still wanted: Sonarr won't import it by itself. What it brings in is
                # what's still wanted of it (monitored, or deferred by the window: what
                # add_ghost_downloads waits for), not what was watched and deleted
                if q.get("sizeleft") or q.get("young"):
                    continue
                wanted = {r.get("episodeId") for r in recs if r.get("downloadId") == dl}
                deferred = set(st.get("deferred", []))
                want_now = {e["id"] for e in apps.episodes(A, d, q["seriesId"])
                            if e["id"] in wanted and (e["monitored"] or e["id"] in deferred)}
                if not want_now:
                    continue
            elif q.get("trackedDownloadState") not in ("importPending", "importBlocked") or not space_only(msgs):
                continue
            if time.time() - tried.get(dl, 0) < 1800:
                continue
            tried[dl] = time.time()
            if q.get("ghost"):
                g = st.setdefault("ghosts", {}).setdefault(dl, {"tries": 0})
                if g["tries"] >= settings.GHOST_TRIES:
                    give_up_ghost(A, d, st, q, [r for r in recs if r.get("downloadId") == dl], dry, label)
                    continue
                g["tries"] += 1
            try:
                # a ghost's hash can come back empty (Sonarr thinks it's imported): by its files then
                files = manual_import_files(A, app, q["outputPath"], dl) or \
                    (manual_import_files(A, app, q["outputPath"], None) if q.get("ghost") else [])
                if want_now is not None:   # a ghost pack: only what the window wants, not watched episodes
                    files = [f for f in files if want_now & set(f.get("episodeIds") or ())]
            except (util.ApiError, util.Outage) as e:
                util.log(f"{label}: manual import lookup for {q.get('title', dl)[:60]} failed, retrying in "
                    f"30 min: {str(e)[:150]}", dry)
                continue
            if files:
                why = "Sonarr grabbed it again after importing it once, so it won't import it by itself" \
                    if q.get("ghost") else \
                    f"{app.capitalize()} blocked it only for free space; it's a hardlink/move on the same volume"
                util.log(f"{label}: import {q.get('title', dl)[:70]} ({why})", dry)
                if not dry:
                    try:
                        A[app].call("POST", "/command", body={"name": "ManualImport", "files": files,
                                                              "importMode": "copy" if q.get("ghost") else "auto"})
                    except (util.ApiError, util.Outage) as e:
                        util.log(f"{label}: import of {q.get('title', dl)[:60]} failed, retrying in 30 min: "
                                 f"{str(e)[:150]}", dry)
    live |= set(st.get("ghosts", {}))   # a later user's ghosts join d["queue"] only in their window
    for dl in list(tried):
        if dl not in live:
            tried.pop(dl)


RETRY = "retry"    # fail_grab/remove_download: didn't work for now, the next run tries again


def fail_grab(A, d, q, label):
    """Mark a ghost's grab failed in Sonarr: it blocklists that release, so the next search picks
    another one (its queue doesn't track a ghost, so DELETE /queue can't blocklist it). Returns
    whether Sonarr then searches the grab's (monitored) episodes itself: its Redownload Failed
    settings (read once per run; unreadable: assumed off, at worst our search duplicates Sonarr's),
    the one for interactive searches if that's how it was grabbed. None when it can't be blocklisted:
    its grab is gone from Sonarr's history, or the call has kept failing for GHOST_BLOCKLIST_GIVEUP
    since the grab (the ghost is removed anyway); RETRY when the call failed for now."""
    try:
        A["sonarr"].call("POST", f"/history/failed/{q['grabId']}")
    except (util.ApiError, util.Outage) as e:
        gone = isinstance(e, RuntimeError) and "HTTP 404" in str(e)
        stale = time.time() - (q.get("grabbedAt") or time.time()) > settings.GHOST_BLOCKLIST_GIVEUP
        util.log(f"{label}:   (marking {q.get('title', '')[:50]} failed in Sonarr didn't work"
            + (": its grab is gone, removing it anyway" if gone else
               ": still failing a day after its grab, removing it anyway" if stale else ", trying again next run")
            + f": {str(e)[:120]})")
        return None if gone or stale else RETRY
    if "_dl_config" not in d:
        try:
            d["_dl_config"] = A["sonarr"].get("/config/downloadclient")
        except (util.ApiError, util.Outage):
            d["_dl_config"] = {}
    c = d["_dl_config"]
    return bool(c.get("autoRedownloadFailed")) and (
        q.get("releaseSource") != "InteractiveSearch" or bool(c.get("autoRedownloadFailedFromInteractiveSearch")))


def give_up_ghost(A, d, st, q, recs, dry, label):
    """A ghost download Manual Import won't take: mark its grab failed in Sonarr (it blocklists the
    release, so the next search picks another one), remove it; its episodes get searched again."""
    util.log(f"{label}: {q['title'][:70]} still not imported after {settings.GHOST_TRIES} tries: marking it failed in "
        f"Sonarr (blocklisted) and removing it, so another release gets picked", dry)
    if dry:
        return
    res = remove_download(A, d, q, label, blocklist=True)
    if res == RETRY:
        return                       # still a ghost: tried again after unblock_imports' 30-min wait
    h = (q.get("downloadId") or "").upper()
    d["queue"][:] = [r for r in d["queue"] if (r.get("downloadId") or "").upper() != h]   # (gone: not in flight)
    if d.get("_torrents"):
        d["_torrents"] = [t for t in d["_torrents"] if t["hash"].upper() != h]
    after_removal(A, d, st, q, recs, res)


def fake_reason(A, d, t):
    """Why torrent `t` is a fake, from its file list: a file with an executable extension (FAKE_EXT:
    a fake dressed up as an episode, "Show.S01E01.1080p.mkv.exe"), or no video at all (a password
    .txt, a sample). Archives aren't judged (an unpacker may extract them; ARCHIVE_RE). None when
    it looks fine, or while its file list isn't known yet (a magnet fetching it)."""
    files = torrent_files(A, d, t["hash"])
    if not files:
        return None
    bad = [f["name"] for f in files if f["name"].lower().endswith(settings.FAKE_EXT)]
    if bad:
        return f"holds {os.path.basename(bad[0])[:60]}"
    largest = max((f.get("size") or 0 for f in files if f["name"].lower().endswith(settings.MEDIA_EXT)), default=0)
    if not any(is_media(f["name"], f.get("size"), largest) or f["name"].lower().endswith(settings.OTHER_VIDEO_EXT)
               or settings.ARCHIVE_RE.search(f["name"]) for f in files):
        return "has no video file"
    return None


def stall_scan(A, d, st, now):
    """The progress clock of every unfinished torrent in the client (st["torrent_progress"]: {hash:
    left, moved, seen, stage}), kept once per run. Stages: "metadata" (METADATA_STATES), None
    (paused or queued: WAITING_STATES; checking, moving, error: UNSETTLED, e.g. a full disk that
    resume_errored waits out), "downloading" (any other state, stalled or not). The clock starts
    again when it makes progress (over 1 MB), changes stage, has more to download than before (files
    added), or wasn't seen for STALL_GAP (windarr or the client was down: nobody watched); a None
    stage keeps it at zero. Returns whether the whole client looks stuck: two or more downloading
    torrents, not one of them moving for STALL, and nothing in the client transferring a byte (a
    lost connection, not dead releases). d["_stall_stuck"] caches it for the run, d["_progress"] holds
    the clocks (the client is everyone's: run() scans it once, with the global state, and every
    user's data takes both: apps.SHARED)."""
    if "_stall_stuck" in d:
        return d["_stall_stuck"]
    prog = d["_progress"] = st.setdefault("torrent_progress", {})
    ts = torrents(A, d) or []
    present = {t["hash"].upper() for t in ts}
    for h in [h for h in prog if h not in present]:
        prog.pop(h)
    downloading, stalled = 0, 0
    for t in ts:
        h, s = t["hash"].upper(), t.get("state") or ""
        if t.get("progress", 0) >= 1:
            prog.pop(h, None)
            continue
        stage = "metadata" if s in settings.METADATA_STATES else \
            None if s in settings.WAITING_STATES or s in settings.UNSETTLED else "downloading"
        left, p = t.get("amount_left") or 0, prog.get(h)
        if stage is None or p is None or p.get("stage") != stage or not p["left"] - 1e6 <= left <= p["left"] \
                or now - p.get("seen", 0) > settings.STALL_GAP:
            prog[h] = p = {"left": left, "moved": now, "stage": stage}
        p["seen"] = now
        if stage == "downloading":
            downloading += 1
            stalled += now - p["moved"] >= settings.STALL
    quiet = not any((t.get("dlspeed") or 0) + (t.get("upspeed") or 0) for t in ts)
    d["_stall_stuck"] = bool(settings.STALL) and downloading >= 2 and stalled == downloading and quiet
    return d["_stall_stuck"]


def stall_reason(p, limit, now):
    """Why a torrent with progress clock `p` (stall_scan) counts as stalled: downloading with no
    progress for `limit` seconds, or a magnet still fetching its file list after METADATA_STALL (or
    `limit` if shorter). None when it isn't."""
    if not p or p.get("stage") is None:
        return None
    if p["stage"] == "metadata":
        limit = min(limit, settings.METADATA_STALL)
    if now - p["moved"] < limit:
        return None
    hours = round((now - p["moved"]) / 3600)
    return f"still fetching its file list after {hours} h" if p["stage"] == "metadata" else f"no progress for {hours} h"


def client_stalled(A, d, st, dry):
    """Does the whole torrent client look stuck (stall_scan)? A push once while it does
    (st["stall_stuck_alerted"]), re-armed when it doesn't. Once per run, from run() alone, with the
    global state, before the windows: its d["_stall_stuck"] and d["_progress"] (run() makes them False
    and {} when it didn't get that far) go into every user's data, and their window only reads them
    (bad_torrents)."""
    if "_stall_stuck" in d or not settings.STALL:
        return d.get("_stall_stuck", False)
    if A.get("torrent") is None or torrents(A, d) is None:
        return False                    # (no clocks without the list: nothing forgotten either)
    stuck = stall_scan(A, d, st, time.time())
    if stuck and not st.get("stall_stuck_alerted"):
        msg = (f"None of {A['torrent'].name}'s downloads has made progress for {settings.STALL // 3600} h, and "
               f"nothing in it is transferring: is it connected? windarr doesn't remove them as stalled meanwhile.")
        util.log(msg, dry)
        if not dry:
            util.notify(f"windarr: {A['torrent'].name} isn't downloading anything", msg)
            st["stall_stuck_alerted"] = True
    elif not stuck:
        st.pop("stall_stuck_alerted", None)
    return stuck


def bad_torrents(A, d, st, dry, label, sids, mids):
    """Fakes and stalled downloads among the torrents queued for this user's titles (Sonarr's for
    series `sids`, ghosts included; Radarr's for movies `mids`): removed with their files and
    blocklisted, so the same release isn't grabbed again, and their episodes or movie get another
    search (research_marks for episodes; a movie gets a new release lookup, then its search).
    Fakes (BLOCK_FAKES, fake_reason) as soon as the file list is known; stalls (STALL, stall_scan)
    after STALL, a download of several episodes (a pack) after PACK_STALL at least, but none while
    the whole client looks stuck (a push once instead). A season pack season_packs follows
    (st["packs"]) keeps its own stall check; a fake one is removed here, and a whole season whose
    pack goes waits for another (pack_gone; its episodes keep their search marks). A young ghost is
    left for the next run, and so is a download whose removal fails. Each fake counts for its
    episodes or movie (st["fakes"]): one push when one of them got FAKE_ALERT within
    FAKE_ALERT_WINDOW, naming the indexers. Returns True when something was removed (its files go in
    the background: the window waits for the next run)."""
    if A.get("torrent") is None or not (settings.BLOCK_FAKES or settings.STALL):
        return False
    ts = torrents(A, d)
    if ts is None:
        return False                    # unreachable: tried next run
    now = time.time()
    present = {t["hash"].upper(): t for t in ts}
    checked = st.setdefault("fakes_checked", {})
    for h in [h for h in checked if h not in present]:   # forget torrents the client no longer has
        checked.pop(h)
    stuck = d["_stall_stuck"]           # (run() scanned the client once: client_stalled; a window only reads it)
    followed = {(pk.get("dl") or "").upper() for pk in st.get("packs", {}).values() if pk.get("result") == "grabbed"}
    dls = {}                            # hash -> (app, its queue records)
    for app, recs in (("sonarr", d["queue"]), ("radarr", d["rqueue"])):
        for q in recs:
            h = (q.get("downloadId") or "").upper()
            mine = q.get("seriesId") in sids if app == "sonarr" else q.get("movieId") in mids
            if h in present and mine:
                dls.setdefault(h, (app, []))[1].append(q)
    removed, alerts = [], []
    try:
        for h, (app, recs) in dls.items():
            t, q = present[h], recs[0]
            if q.get("ghost") and q.get("young"):
                continue                # may be a grab Sonarr's queue doesn't show yet
            kind = why = None
            if settings.BLOCK_FAKES and h not in checked:
                try:
                    why = fake_reason(A, d, t)
                    if why:
                        kind = "fake"
                    elif torrent_files(A, d, t["hash"]):
                        checked[h] = int(now)   # its files are known and fine: not looked at again
                except (util.ApiError, util.Outage) as e:
                    util.log(f"{label}: can't read the files of {t.get('name', h)[:60]}, looking again next run: "
                             f"{str(e)[:120]}", dry)
                    continue
            if why is None and settings.STALL and not stuck and h not in followed:
                eps = {r.get("episodeId") for r in recs if r.get("episodeId")}
                limit = max(settings.STALL, settings.PACK_STALL) if len(eps) > 1 else settings.STALL
                why = stall_reason(d["_progress"].get(h), limit, now)
                kind = "stalled" if why else None
            if not why:
                continue
            util.log(f"{label}: remove {kind} torrent {(q.get('title') or t.get('name') or h)[:70]} ({why}), "
                     f"blocklisted so another release gets picked", dry)
            if dry:
                continue
            try:
                if app == "radarr":
                    dequeue(A["radarr"], q["id"], blocklist=True)
                else:
                    res = remove_download(A, d, q, label, blocklist=True)
                    if res == RETRY:
                        continue        # its blocklisting is tried again next run
            except (util.ApiError, util.Outage) as e:   # (e.g. imported or removed by hand meanwhile)
                util.log(f"{label}: removing it didn't work, looking again next run: {str(e)[:150]}", dry)
                continue
            removed.append(h)           # gone: what follows is bookkeeping, recorded even if a step fails
            d.get("_progress", {}).pop(h, None)
            if kind == "fake":
                alerts += count_fake(A, d, st, app, recs, q.get("indexer") or "an unknown indexer", now)
            if app == "radarr":
                st.setdefault("movie_lookup", {}).pop(str(q.get("movieId")), None)   # looked up again, then searched
            else:
                try:
                    waiting = pack_gone(A, d, st, h, recs, kind)
                    after_removal(A, d, st, q, recs, res, keep=waiting)
                except (util.ApiError, util.Outage) as e:
                    util.log(f"{label}: removed {(q.get('title') or h)[:60]}, but its follow-up (searching "
                             f"its episodes again) didn't work: {str(e)[:150]}", dry)
    finally:
        if removed:
            gone = set(removed)
            d["queue"][:] = [q for q in d["queue"] if (q.get("downloadId") or "").upper() not in gone]
            d["rqueue"][:] = [q for q in d["rqueue"] if (q.get("downloadId") or "").upper() not in gone]
            d["_torrents"] = [t for t in d["_torrents"] if t["hash"].upper() not in gone]
        prune_fakes(st, now)
        if alerts:
            msg = "\n".join(alerts) + ("\nwindarr removed and blocklisted each one. If they keep coming from one "
                                       "indexer, turn it off in Prowlarr.")
            util.log(f"{label}: {msg}")
            util.notify("windarr: fake releases keep coming", msg)
    return bool(removed)


def after_removal(A, d, st, q, recs, res, keep=frozenset()):
    """After a Sonarr download was removed and blocklisted (remove_download's result `res`): a
    ghost is remembered as done, and its episodes get searched again (research_marks), except the
    ones in `keep` (a whole season's, which wait for their pack: never searched one by one)."""
    if q.get("ghost"):
        st.setdefault("ghosts_done", {})[q["downloadId"]] = int(time.time())
        st.setdefault("ghosts", {}).pop(q["downloadId"], None)
    eids = [r["episodeId"] for r in recs if r.get("episodeId") and r["episodeId"] not in keep]
    mon = {e["id"] for e in apps.episodes(A, d, q["seriesId"]) if e.get("monitored")}
    research_marks(st, eids, res, mon)


def blocked_imports(A, d, st, vol, dry, label, sids, mids):
    """Finished downloads Sonarr/Radarr won't import (importBlocked: only a sample, the wrong
    episode, packed files nothing unpacks, not an upgrade, ...) for anything but free space (that's
    unblock_imports'), for this user's series `sids` and movies `mids`, saved in their space: once
    blocked for BLOCKED (st["blocked_since"]), removed with their files and blocklisted, and their
    episodes or movie searched again, as a stalled torrent; each counts with the fakes (count_fake).
    Only when windarr can read the download's folder and the reason isn't about access: otherwise
    it's a setup problem (a folder Sonarr can't reach), not a bad release, so one push and nothing
    removed (st["blocked_pushed"]). Returns True when something was removed (the window waits)."""
    since, pushed = st.setdefault("blocked_since", {}), st.setdefault("blocked_pushed", {})
    now = time.time()
    blocked_now = {str(dl_key(q)) for q in d["queue"] + d["rqueue"] if q.get("trackedDownloadState") == "importBlocked"}
    for mem in (since, pushed):        # (forgotten once it isn't blocked any more: imported, or gone)
        for k in [k for k in mem if k not in blocked_now]:
            mem.pop(k)
    prune_fakes(st, now)
    if not settings.BLOCKED:
        return False
    removed, alerts, setup_msgs = [], [], []
    try:
        for app, recs_all, ids, idkey in (("sonarr", d["queue"], sids, "seriesId"), ("radarr", d["rqueue"], mids, "movieId")):
            if A.get(app) is None:
                continue
            dls = {}
            for q in recs_all:
                if not q.get("ghost") and q.get(idkey) in ids and q.get("trackedDownloadState") == "importBlocked":
                    dls.setdefault(str(dl_key(q)), []).append(q)
            for key, recs in dls.items():
                q = recs[0]
                msgs = [m for sm in q.get("statusMessages") or [] for m in sm.get("messages") or []]
                out = q.get("outputPath") or ""
                if space_only(msgs) or q.get("sizeleft") or not out.startswith(vol):
                    continue           # (free space: unblock_imports; another user's space: their window)
                full = "; ".join(msgs + ([q["errorMessage"]] if q.get("errorMessage") else [])) or "no reason given"
                # (a block that clears by itself: Sonarr holds a just-aired episode with a TBA title
                # for up to 48 h)
                limit = max(settings.BLOCKED, settings.BLOCKED_TEMP) if settings.TEMP_BLOCK_RE.search(full) \
                    else settings.BLOCKED
                first = since.setdefault(key, now)
                if now - first < limit:
                    continue
                why, title = full[:200], (q.get("title") or key)[:70]
                about_access = any(w in full.lower() for w in ("access", "permission", "denied", "does not exist",
                                                               "not exist", "read-only", "readonly"))
                can_read = readable(out)
                if about_access or not can_read:
                    if key not in pushed:   # a setup problem, not a bad release: said once, left alone
                        pushed[key] = int(now)
                        seen_here = "its folder can't be read here either" if not can_read else \
                            "that's about access, not the release"
                        setup_msgs.append(f"{app.capitalize()} won't import {title} ({why}); {seen_here} ({out}), "
                                          f"so it's left alone: check that {app.capitalize()} can reach its "
                                          f"download folder.")
                    continue
                util.log(f"{label}: remove {title}: {app.capitalize()} has refused to import it for "
                         f"{(now - first) / 3600:.0f} h ({why}); blocklisted so another release gets picked", dry)
                if dry:
                    continue
                try:
                    if app == "radarr":
                        dequeue(A["radarr"], q["id"], blocklist=True)
                        res = None
                    else:
                        res = remove_download(A, d, q, label, blocklist=True)
                except (util.ApiError, util.Outage) as e:
                    util.log(f"{label}: removing it didn't work, looking again next run: {str(e)[:150]}", dry)
                    continue
                removed.append(key)        # gone: what follows is bookkeeping, recorded even if a step fails
                since.pop(key, None)
                try:
                    alerts += count_fake(A, d, st, app, recs, q.get("indexer") or "an unknown indexer", now)
                    if app == "radarr":
                        st.setdefault("movie_lookup", {}).pop(str(q.get("movieId")), None)   # looked up again
                    else:
                        waiting = pack_gone(A, d, st, key.upper(), recs, "would not import")   # (a whole season's pack)
                        after_removal(A, d, st, q, recs, res, keep=waiting)
                except (util.ApiError, util.Outage) as e:
                    util.log(f"{label}: removed {title}, but its follow-up (counting it, searching again) "
                             f"didn't work: {str(e)[:150]}", dry)
    finally:
        if removed:
            gone = set(removed)
            d["queue"][:] = [q for q in d["queue"] if str(dl_key(q)) not in gone]
            d["rqueue"][:] = [q for q in d["rqueue"] if str(dl_key(q)) not in gone]
            if d.get("_torrents"):
                gone_up = {k.upper() for k in gone}
                d["_torrents"] = [t for t in d["_torrents"] if t["hash"].upper() not in gone_up]
        for m in setup_msgs:
            util.log(f"{label}: {m}", dry)
        if setup_msgs and not dry:
            util.notify("windarr: a download can't be imported", "\n".join(setup_msgs))
        if alerts and not dry:
            msg = "\n".join(alerts) + ("\nwindarr removed and blocklisted each one. If they keep coming from one "
                                       "indexer, turn it off in Prowlarr.")
            util.log(f"{label}: {msg}")
            util.notify("windarr: bad releases keep coming", msg)
    return bool(removed)


def readable(path):
    """Can windarr read `path` (a file, or a folder it can list)?"""
    try:
        if os.path.isdir(path):
            os.listdir(path)
            return True
        return os.access(path, os.R_OK)
    except OSError:
        return False


def prune_fakes(st, now):
    """Forget bad releases (st["fakes"]) and their pushes (st["fakes_alerted"]) older than
    FAKE_ALERT_WINDOW: run by bad_torrents and blocked_imports alike, whichever is on."""
    fakes, alerted = st.setdefault("fakes", {}), st.setdefault("fakes_alerted", {})
    for k in list(fakes):
        fakes[k] = [x for x in fakes[k] if now - x[0] < settings.FAKE_ALERT_WINDOW]
        if not fakes[k]:
            fakes.pop(k)
    for k in [k for k, ts_ in alerted.items() if now - ts_ > settings.FAKE_ALERT_WINDOW]:
        alerted.pop(k)


def count_fake(A, d, st, app, recs, indexer, now):
    """Count a fake for the episodes or movie of its download (st["fakes"]: {"ep:<id>"|"movie:<id>":
    [[when, indexer], ...]}). Returns a line for the push for the ones that got FAKE_ALERT within
    FAKE_ALERT_WINDOW and weren't pushed in that time (st["fakes_alerted"])."""
    fakes, alerted = st.setdefault("fakes", {}), st.setdefault("fakes_alerted", {})
    keys = [f"movie:{recs[0].get('movieId')}"] if app == "radarr" else \
        sorted({f"ep:{r['episodeId']}" for r in recs if r.get("episodeId")})
    due = []
    for k in keys:
        hits = [x for x in fakes.get(k, []) if now - x[0] < settings.FAKE_ALERT_WINDOW] + [[int(now), indexer]]
        fakes[k] = hits
        if len(hits) >= settings.FAKE_ALERT and k not in alerted:
            alerted[k] = int(now)
            due.append((k, hits))
    if not due:
        return []
    if app == "radarr":
        m = next((m for m in d["movies"] if m["id"] == recs[0].get("movieId")), {})
        what = f"{m.get('title') or recs[0].get('title')} ({m.get('year')})"
    else:
        sid = recs[0]["seriesId"]
        title = next((s["title"] for s in d["series"] if s["id"] == sid), str(sid))
        eps = apps.ep_map(A, d, sid)
        nums = [(eps[i]["seasonNumber"], eps[i]["episodeNumber"]) for i in (int(k[3:]) for k, _ in due) if i in eps]
        what = f"{title} {util.ep_label(nums)}"
    n = max(len(hits) for _, hits in due)
    by = Counter(ix for _, ix in due[0][1])         # (a pack's episodes share their fakes)
    return [f"{what}: {n} bad releases (fakes, or ones that wouldn't import) in "
            f"{settings.FAKE_ALERT_WINDOW // 86400} days, from "
            + ", ".join(f"{ix} ({c})" for ix, c in by.most_common())]


def whole_waits(whole, key, now):
    """A whole season (st["whole_seasons"]) whose pack went (stalled, lost, fake): it waits for
    another one, from now."""
    if key in whole:
        whole[key].update(grabbed=None, since=now, alerted=False)


def pack_gone(A, d, st, h, recs, why):
    """A Sonarr download was removed (bad_torrents, blocked_imports): a season pack season_packs grabbed (st["packs"],
    by its download, or not linked to it yet) gets `why` as its result and may be looked up again;
    a whole season it was the pack of waits for another one (as after a stall in season_packs).
    Returns the episode ids of those whole seasons (they keep their search marks)."""
    eps = apps.ep_map(A, d, recs[0].get("seriesId"))
    per_season = {}
    for r in recs:
        e = eps.get(r.get("episodeId"))
        if e:
            per_season.setdefault(f"{r['seriesId']}:{e['seasonNumber']}", set()).add(e["id"])
    packs, whole = st.get("packs", {}), st.get("whole_seasons", {})
    now, waiting = time.time(), set()
    for key, ids in per_season.items():
        pk = packs.get(key) or {}
        dl = (pk.get("dl") or "").upper()
        ours = pk.get("result") == "grabbed" and (dl == h or (not dl and len(ids) > 1))   # (not linked yet)
        if ours:
            packs[key] = {"ts": 0, "result": why, "pinged": pk.get("pinged")}
        if key in whole and whole[key].get("grabbed") and (ours or len(ids) > 1):
            whole_waits(whole, key, now)
            sid, n = (int(x) for x in key.split(":"))
            waiting |= {e["id"] for e in eps.values() if e["seasonNumber"] == n}
    return waiting


def resume_errored(A, d, st, vol, free, dry, label, categories):
    """Torrents that hit a full volume sit in qBittorrent's error state; resume them once
    what's left of them fits. Only Sonarr's/Radarr's (`categories`: arr_owners(), as in cleanup_downloads)."""
    ts = torrents(A, d)
    if ts is None:
        return
    tried = st.setdefault("resumed", {})
    budget = free                      # (each one resumed takes its rest out of what's free)
    for t in ts:
        if t.get("state") != "error" or not (t.get("content_path") or "").startswith(vol):
            continue
        if categories is None or not arr_owned(t, categories):
            continue
        need = (t.get("amount_left") or 0) + 1e9
        if budget < need or time.time() - tried.get(t["hash"], 0) < 900:
            continue
        budget -= need
        util.log(f"{label}: resume torrent stuck in error: {t['name'][:70]}", dry)
        if not dry:
            try:
                A["torrent"].resume(t["hash"])
            except (util.ApiError, util.Outage) as e:
                util.log(f"{label}: resuming it failed, trying again in 15 min: {str(e)[:150]}", dry)
        tried[t["hash"]] = time.time()
    hashes = {t["hash"] for t in ts}
    for h in list(tried):
        if h not in hashes:
            tried.pop(h)


def inflight_bytes(A, d, vol):
    """What downloads tracked by Sonarr/Radarr already occupy on the volume. Each queued download
    is charged at its full size, so this part is added back to capacity. Anything else in
    Downloads (seeding leftovers, failed jobs) isn't, so it counts as used space."""
    tracked = {}
    for q in d["queue"] + d["rqueue"]:
        dl = (q.get("downloadId") or "").upper()
        if dl:
            tracked.setdefault(dl, q)

    def mine(q):
        return (apps.series_path(d, q.get("seriesId")) or (q.get("movie") or {}).get("path") or "").startswith(vol)
    total, done = 0, set()
    ts = [] if A.get("torrent") is None else torrents(A, d)
    if ts is None:
        # without the torrent client's numbers, in-flight torrents would count as 0 bytes and the window
        # would delete files and downloads to make room that isn't missing: stop this user's run
        if any(q.get("protocol") == "torrent" and mine(q) for q in d["queue"] + d["rqueue"]):
            raise util.Outage(f"{A['torrent'].name} unreachable: can't measure in-flight downloads")
        ts = []
    for t in ts:
        h, content = t["hash"].upper(), t.get("content_path") or ""
        if h not in tracked:
            continue
        done.add(h)                    # the adapter's: measured here, or on another volume (0 here)
        if not content.startswith(vol):
            continue
        dpath = t.get("download_path") or ""
        base = dpath if dpath and content.startswith(dpath) else t["save_path"]
        for f in torrent_files(A, d, t["hash"]):
            path = os.path.join(base, f["name"])
            total += util.tree_bytes(path if os.path.exists(path) else path + A["torrent"].partial_suffix)
    for dl, q in tracked.items():
        out = q.get("outputPath") or ""
        if dl in done:
            continue
        if q.get("protocol") == "usenet" and out.startswith(vol) and os.path.exists(out):
            total += util.tree_bytes(out)          # unpacked onto the volume, waiting for import
        elif q.get("protocol") == "torrent" and mine(q):
            # a torrent the adapter doesn't list (no adapter for its client, or another instance):
            # what Sonarr/Radarr report as downloaded so far
            total += max(0, (q.get("size") or 0) - (q.get("sizeleft") or 0))
    return total


def delete_episode_file(S, file_id):
    """DELETE an episode file; already gone (HTTP 404) is fine."""
    try:
        S.call("DELETE", f"/episodefile/{file_id}")
    except RuntimeError as e:
        if "HTTP 404" not in str(e):
            raise


def dequeue(S, qid, blocklist=False):
    """Remove a download from Sonarr's queue and the download client (files too), without letting
    Sonarr search a replacement right away; optionally blocklist the release."""
    S.call("DELETE", f"/queue/{qid}", {"removeFromClient": "true", "blocklist": "true" if blocklist else "false",
                                        "skipRedownload": "true"})


def dl_key(q):
    """A queue record's download: its downloadId, or for a release Sonarr holds back (delay
    profile: pending, no downloadId yet) its own queue id. The keys of window()'s `downloads`."""
    return q.get("downloadId") or q["id"]

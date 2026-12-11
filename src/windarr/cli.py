"""windarr: download each user's TV in order, a few hours ahead, within the room in their own space.

Meant to run every minute (from launchd, a systemd timer or cron, through notify-on-fail), on macOS
or Linux. Each user has their own volume (an APFS volume with a quota, a disk, ...) or folder (with
a size cap: cap_gb) with their download folders, a Sonarr/Radarr
tag, a Jellyfin (or Emby) account and a Seerr account; the config file says which (see Configuration below).
It works with Sonarr, Radarr or both: whichever Seerr has a default server for. The TV parts
below need Sonarr, the movie parts Radarr.

For each Sonarr series tagged with a user's tag and stored in that user's space, it lines up the
unwatched episodes of the seasons requested in Seerr, in order, and keeps a window:
  - every series keeps its next 3 hours of unwatched episodes ready (window.ahead_hours:
    an episode counts while the runtime before it, from Sonarr, is under that, so 9 of
    20 minutes or 3 of an hour; window.ahead sets a fixed count instead; on disk or
    downloading), filled across the user's series by viewing time (whatever comes
    soonest in its show first: a 20-minute show's 4th episode, 1 hour in, goes with
    an hour-long show's 2nd; with window.ahead, in rounds of one episode each), never
    past the end of the season of the next unwatched episode (the next season joins
    once those 3 hours reach past the current one, or 2 or fewer unwatched episodes
    are left); a series stops at the first episode that
    doesn't fit. Nothing past those 3 hours is fetched, so free space stays free;
  - seasons Sonarr monitors that were never requested in Seerr (new seasons, via
    monitorNewItems) are unmonitored and not fetched; series with no Seerr
    request at all follow Sonarr's monitoring;
  - episodes in the window are monitored, and searched once when they enter it;
  - episodes outside it are unmonitored and remembered as deferred (state file),
    and queued downloads for them are removed (no blocklist);
  - the next 3 hours of every series get space first, then requested movies;
    episodes past the next 3 hours that are already on disk or downloading stay while
    they fit. Files on disk that come after a gap are deleted only when the space
    is needed for the next 3 hours of a series or a requested movie, furthest
    ahead in viewing time first. A file whose deletion would free nothing (a seeding torrent still
    holds its bytes through a hardlink, see free_packs_early below) is never
    deleted, and the room it takes is planned as taken;
  - requested movies: once a movie is out (Radarr isAvailable), a
    release lookup (Radarr interactive search, slow, so done after every user's window; while
    missing every 6 h in the first 30 days after release, weekly after that) finds the
    release Radarr would pick; if one exists that fits or is rejected only for
    lack of space, its size is reserved before the rest of the TV, the TV window shrinks to
    make room, and the movie is searched once the space is really free. Nothing
    is reserved for movies with no usable release. A movie already downloading
    always keeps its place;
  - season packs: an episode in the window still not found 3 days
    (window.season_pack_after_days) after its search gets a lookup of its season's packs
    (Sonarr interactive search, after every user's window). With window.whole_season_packs
    (on by default) the season becomes one item, planned like a requested movie: the size of
    the pack Sonarr ranks highest among those that fit the user's whole space is reserved after
    every show's next 3 hours and the requested movies, the window makes room, and the pack is
    grabbed once the space is really free. Once on disk, nothing of the season is deleted to
    make room: it stays until watched. While it waits, its first 3 hours of missing episodes stay
    monitored (never searched), and one that turns up as a single release (RSS) turns the
    season back to episode by episode. A push when no pack is usable, when none fits the whole
    space, and when it has waited 14 days (window.whole_season_alert_days). Off: a pack is
    grabbed only if it fits at the stuck episodes' own place in the window, else a push. A
    grabbed pack that stalls for 3 days is removed and blocklisted, and so is a pack early in
    its download that's too big for its place in the window;
  - upgrades stay on: a queued upgrade counts as extra space for its episode until
    imported; episodes on disk but outside the window are unmonitored ("upgrades
    paused") and re-monitored when they're back in it;
  - unaired episodes hold space only once they air within 7 days;
  - downloads in the user's space that Sonarr/Radarr won't import only because
    of their free-space check (pointless for a same-volume hardlink/move) are
    imported via Manual Import; torrents stuck in error after their space filled up are
    resumed once what's left fits;
  - with qBittorrent or Transmission: the user's finished torrents are removed (with their files)
    once their files are no longer hardlinked into the library (watched and deleted by Media
    Cleaner, or never imported), so seeding never holds quota. With window.free_packs_early
    (on by default) a torrent of several videos (a season pack) goes as soon as one of the
    videos that was in the library leaves it: the others keep their bytes through their
    library hardlinks, and each frees its space when it goes (it stops seeding then; turn it
    off to seed until every one is gone). Only torrents in
    Sonarr's/Radarr's categories or their clients' Directories (never Prowlarr's or manual ones);
    old _FAILED_ and empty _UNPACK_ SABnzbd folders in the user's download folders are removed
    too. (On every volume: a re-grab Sonarr/Radarr won't import, grabbed less than 3 days ago for an episode
    or movie with no file on disk and nothing else queued, is kept; a push if it's
    still not imported 3 h after finishing);
  - stalled torrents and fakes (with qBittorrent or Transmission; [downloads]): a queued torrent
    for a title in the user's space is removed with its files and blocklisted, so another
    release is picked (its episodes are searched again, a movie gets a new release lookup), when it made no
    progress for 24 h (downloads.stall_hours, 0: off; a pack: 3 days at least; a magnet still
    fetching its file list: 6 h at most), or, with downloads.block_fakes (off by default), when
    its file list holds an executable (fake_extensions) or no video at all (archives aren't
    judged: an unpacker may extract them). Paused, queued and full-disk (error) torrents aren't
    stalled; the clock starts again after windarr or the client was down, and while every
    download in the client stalls with nothing transferring (a lost connection) none is removed
    (a push instead). A pack the season-pack step grabbed keeps its own stall check above. With
    block_fakes, a push when one episode or movie got 3 fakes in a week, naming the indexers;
  - "ghost" downloads (with qBittorrent or Transmission): Sonarr remembers (in memory, until it
    restarts) every download it imported, so when an episode whose file was deleted to make room
    comes back and Sonarr grabs the same release again, that download never shows
    in its queue and is never imported. Such torrents in the user's space (newest
    Sonarr history event for the hash is a grab, not in the queue, not hardlinked
    into the library) are treated as queued: their space counts, they're imported
    via Manual Import once finished and their episode is in the window, and
    they're removed through the torrent client when they fall outside it. One that
    still isn't imported after 3 tries is marked failed in Sonarr (blocklisted,
    so another release gets picked) and removed.
Watched = played in Jellyfin (or Emby) by the user whose space it's in. Nothing here deletes watched episodes:
something else must (e.g. Media Cleaner for Jellyfin), or their space never comes back.
Episodes Sonarr still lists after their file was deleted (Sonarr rescans only every 12 h) are
treated as watched if that user played them (remembered, since Jellyfin forgets deleted items),
and Sonarr is asked to rescan that series.
A show whose user deleted everything it had on disk, not all of it played (deleted in Jellyfin),
is "dropped" for that user: nothing more of it is downloaded (its episodes are unmonitored, its
queued downloads removed). Unplayed episodes deleted while others stay on disk just count as
skipped. `windarr --undrop TITLE` undoes a drop: everything the show was waiting for,
the deleted episodes included, is wanted again (for a mis-click). A new Seerr request by that
user does the same, when Seerr accepts one. Sonarr's MissingFromDisk history is checked too
(each record once), in case Sonarr rescanned before windarr saw the file gone.

A title lives in one folder. When someone requests a show/movie that's in another user's
library: if it has nothing on disk (watched and deleted), it moves to the requester (folder,
quality profile, tag); otherwise a push goes out once (they can't watch it
there). Tags follow where a title is: a user's tag is removed from titles not in their space
(they'd split its downloads) and added to titles in it (Seerr doesn't tag an admin's requests).
For a show, the seasons a user requested themselves define what the window fetches.
Empty leftovers are removed from Radarr/Sonarr after 7 days: unmonitored movies without a file,
and shows with no files and nothing monitored (specials aside) unless they're still running and
monitor new seasons. Their Seerr entry is cleared too ("Clear Data": the title shows as never
requested instead of "Deleted", its requests go away).

Hourly it checks the settings of other apps it relies on (hardlinks and "unmonitor deleted" in
Sonarr/Radarr, completed download handling; for each user a tag, a root folder in their space and
a download client; qBittorrent's and Transmission's login, and the qBittorrent/Transmission/SABnzbd
folders in each user's space; Seerr's Sonarr automatic search off and its user ids; Seerr's default servers on every
run): while one is wrong, every run stops before changing anything, and the problem is pushed
once (check_setup).

It also runs the search Seerr used to run on new TV requests of series no window manages
(Seerr's Sonarr "Enable Automatic Search" is off, so Seerr no longer grabs whole
series for the users with a window).
Optionally, a push when a shared volume runs low (shared_volume: e.g. a drive whose APFS volumes all
draw on the same free space; quotas are ceilings, nothing is reserved).

Configuration: ~/.config/windarr/config.toml (or --config FILE, or $WINDARR_CONFIG): the
users, app addresses, the notifiers (ntfy built in: notifiers/) and the window's settings (numbers above are the defaults).
See config.example.toml. Sonarr/Radarr addresses and the API keys come from Seerr's settings.json.

  windarr            normal run (prints only when it changes something)
  windarr --dry-run  show the windows and what it would do; changes nothing
  windarr --release  re-monitor everything it deferred, then forget it
  windarr --undrop TITLE  stop treating a show as dropped; want its deleted episodes again
Series tagged "no-window" in Sonarr are left alone.
State: ~/.local/state/windarr/state.json   Log: the job's output (see examples/)"""

import argparse
import fcntl
import json
import os
import signal
import sys
import time
import traceback
from . import settings, util, apps, checks, clients, downloads, notifiers, state, titles, window


def release(A, st, dry):
    ids = st.get("deferred", []) + st.get("paused_upgrades", [])
    if ids and A.get("sonarr") is None:
        print(f"{len(ids)} episodes were held back, but Seerr has no Sonarr server now: nothing to monitor them in")
        return
    util.log(f"re-monitor {len(ids)} episodes (deferred, or upgrades paused)", dry)
    if ids and not dry:
        retry = remonitor(A["sonarr"], ids)
        for key in ("deferred", "paused_upgrades"):
            st[key] = [i for i in st.get(key, []) if i in retry]
        st.pop("fp", None)
        if retry:
            print(f"{len(retry)} of them couldn't be monitored again; run --release again later")


def undrop_cli(A, st, title, dry):
    """--undrop TITLE: forget a drop; the deleted episodes and what the show was waiting for are
    wanted again (so a mis-click gets them downloaded again). Sonarr must have noticed the deletion
    first: its rescan unmonitors deleted episodes."""
    dropped = st.get("dropped", {})
    keys = [k for k, v in dropped.items() if v["title"].lower() == title.lower()] or \
           [k for k, v in dropped.items() if title.lower() in v["title"].lower()]
    if len(keys) != 1:
        names = "; ".join(f"{v['title']} ({v['user']})" for v in dropped.values()) or "none"
        print(f"no single dropped show matches {title!r} (dropped: {names})")
        return
    key, v = keys[0], dropped[keys[0]]
    S = A.get("sonarr")
    if S is None:
        print("Seerr has no Sonarr server now: nothing to undrop it in")
        return
    ids = set(v["eps"])
    all_eps = S.get("/episode", seriesId=int(key))
    if any(e.get("hasFile") for e in all_eps if e["id"] in ids):
        # Sonarr still lists the deleted files: its rescan would unmonitor them after we're done
        if not dry:
            S.call("POST", "/command", body={"name": "RescanSeries", "seriesId": int(key)})
        print(f"Sonarr hasn't noticed {v['title']}'s deleted files yet; asked it to rescan. Run this again "
              f"in a minute.")
        return
    eps = [e for e in all_eps if e["id"] in ids | set(v.get("wanted", []))]
    util.log(f"undrop {v['title']} ({v['user']}'s): wanted again: "
        f"{util.ep_label([(e['seasonNumber'], e['episodeNumber']) for e in eps]) or 'nothing'} "
        f"(the window fetches them in order)", dry)
    if not dry:
        window.undrop(st, key)
        st.pop("fp", None)   # next run is a full one


def run(args, st):
    A = apps.make_apis()
    clients.report(st, A.get("client_problems") or {}, args.dry_run)   # (installed adapters that can't be used)
    baseline = not st.get("baseline_done")
    if args.release:
        release(A, st, args.dry_run)
        return
    if args.undrop:
        undrop_cli(A, st, args.undrop, args.dry_run)
        return
    # first, before anything is fetched or changed: a wrong setting elsewhere stops the run (pushed
    # once by main()). A check that fails keeps the last result and is alerted after the run
    check_error = None
    try:
        problems = checks.check_setup(A, st, args.dry_run)
    except util.Outage:
        raise                           # (only while a problem is known: nothing runs, outage alert)
    except Exception as e:
        if st.get("setup_problems"):
            raise                       # a problem is known and its fix can't be checked: alert this
        check_error, problems = e, {}   # nothing was wrong: the run goes on, this is alerted after it
    if problems:
        raise util.SetupProblem(problems)   # (a dry run: main() prints it, exit 1)
    clients.client_adapters(A, st)   # A["torrent"], A["usenet"]: the extras for the clients in use
    d = apps.gather(A, st)
    fp = apps.fingerprint(d)
    now = time.time()
    if not args.dry_run and st.get("fp") == fp and now - st.get("last_full", 0) < settings.FULL_RUN_EVERY:
        if check_error:
            raise check_error           # nothing else to do: report it now
        return
    failure = check_error

    def step(fn, *a):
        """Steps for everyone: one failing mustn't stop the rest or the users' windows (its error
        is raised at the end, so main() still alerts); an outage still stops the run."""
        nonlocal failure
        try:
            return fn(*a)
        except util.Outage:
            raise
        except Exception as e:
            failure = failure or e
            return None

    titles.load_following(d, st)                 # (before check_shared: a followed show stays)
    step(titles.restore_left_undone, A, d, st, args.dry_run)   # (a left request's title moved to its requester)
    step(titles.check_shared, A, d, st, args.dry_run)   # it may move titles to their requester
    moved = d.get("_moved", False)               # also when it failed after moving something
    step(titles.handle_requests, A, d, st, args.dry_run, baseline)
    step(titles.follow_caught_up, A, d, st, args.dry_run)
    step(titles.monitor_later_seasons, A, d, st, args.dry_run)
    step(titles.prune_empty, A, d, st, args.dry_run)   # (after them: it keeps what's followed or monitored)
    step(titles.fix_season_flags, A, d, st, args.dry_run)
    step(titles.tidy_seerr_deleted, A, d, args.dry_run)
    step(checks.check_shared_space, d, st, args.dry_run)
    step(downloads.misplaced_downloads, d, st, args.dry_run)
    seen, report, pack_jobs, lookup_jobs = set(), [], [], []
    again = bool(moved) and not args.dry_run            # moved: windows wait for settled data
    for label, cfg in ([] if again else settings.USERS.items()):
        try:
            again |= bool(window.window(A, d, st, args.dry_run, label, cfg, seen, report, pack_jobs,
                                        lookup_jobs))
        except Exception as e:   # one user's problem (e.g. an unmounted volume) mustn't stop the others
            # a real error wins over an outage: it's alerted right away (an outage only after a while)
            if failure is None or (isinstance(failure, util.Outage) and not isinstance(e, util.Outage)):
                failure = e
            again = True
    # episodes we unmonitored (deferred, or upgrades paused) in series that are no longer managed
    # (untagged, no-window, removed); skipped when a user's window was postponed, since its
    # episodes aren't in `seen` then
    for key in ("deferred", "paused_upgrades"):
        stale = [] if again else [i for i in st.get(key, []) if i not in seen]
        if stale and A.get("sonarr"):
            util.log(f"re-monitor {len(stale)} episodes of series no longer managed ({key})", args.dry_run)
            retry = [] if args.dry_run else remonitor(A["sonarr"], stale)
            if not args.dry_run:
                apps.set_monitored(d, [i for i in stale if i not in retry], True)
            st[key] = [i for i in st.get(key, []) if i in seen or i in retry]
    if st.get("torrent_clients_without_adapter"):   # (the adapters' clients: the windows handle theirs)
        step(downloads.stuck_regrabs, A, d, st, args.dry_run)  # (after the windows: a slow history doesn't hold them up)
    if args.dry_run or args.verbose:
        window.print_report(report)
    # movie release lookups and season packs (slow lookups) after every user's window, so none waits
    # on another's lookup. API errors are logged and retried later; for season packs an outage goes
    # to main()'s outage handling
    def late(what, fn, *a):            # (an outage here doesn't hide an earlier real error, nor escape over it)
        nonlocal failure
        try:
            fn(*a)
        except util.ApiError as e:     # an app's error answer: logged, tried again later (anything else,
            util.log(f"{what} failed, trying again later: {str(e)[:150]}", args.dry_run)   # a bug: alerted)
        except Exception as e:
            if failure is None or (isinstance(failure, util.Outage) and not isinstance(e, util.Outage)):
                failure = e
    late("movie release lookups", window.movie_lookups, A, st, args.dry_run, lookup_jobs)
    for label, ctx in pack_jobs:
        late(f"{label}: season pack step", window.season_packs, A, st, args.dry_run, label, ctx)

    # a pack grabbed but not yet linked to its download: look again soon (full run next time), for
    # the first two hours (season_packs gives up on one after an hour); one for a series gone from
    # Sonarr is forgotten
    packs, sids, now = st.get("packs", {}), {s["id"] for s in d["series"]}, time.time()
    if not again and A.get("sonarr") is not None and sids:   # (Sonarr's full list this run)
        for k in [k for k in packs if k.split(":")[0].isdigit() and int(k.split(":")[0]) not in sids]:
            packs.pop(k)               # (any record of a series gone from Sonarr)
    again |= any(pk.get("result") == "grabbed" and not pk.get("dl") and now - (pk.get("ts") or 0) < 7200
                 for pk in packs.values())
    # a young ghost's import or removal waits until it's GHOST_MIN_AGE old, and nothing in the
    # fingerprint changes then: full run next time too (without postponing anything, unlike `again`)
    young = any(q.get("ghost") and q.get("young") for q in d["queue"])
    # keep the state from growing forever: forget what no longer exists (not after a postponed or
    # failed window: its episodes aren't all in `seen` then)
    if not again and failure is None:
        req_ids = {r["id"] for r in d["requests"]}
        st["requests_done"] = sorted(i for i in st.get("requests_done", []) if i in req_ids)
        series_ids = {x["id"] for x in d["series"]}
        st["warned"] = [i for i in st.get("warned", []) if i in series_ids]
        for key in ("searched", "season_searched"):
            st[key] = {k: v for k, v in st.get(key, {}).items() if int(k) in seen}
        # every window ran: the deletion history up to this run is judged
        if "deleted_until" in d:
            st["deleted_since"] = d["deleted_until"]
        st["deleted_done"] = {k: v for k, v in st.get("deleted_done", {}).items()
                              if now - v < settings.DELETED_MAX_BACK + 86400}
        st["dropped"] = {k: v for k, v in st.get("dropped", {}).items() if int(k) in series_ids}
        st["following"] = {k: v for k, v in st.get("following", {}).items() if int(k) in series_ids}
        st["whole_seasons"] = {k: v for k, v in st.get("whole_seasons", {}).items()
                               if int(k.split(":")[0]) in series_ids}
        st["forgiven"] = {k: v for k, v in st.get("forgiven", {}).items() if now - v < 7 * 86400}
    # what was monitored before the next request comes in (owner_waiting); only once check_shared
    # looked at every request, or a request it didn't get to would be baked into the snapshot
    if not args.dry_run and d.get("_shared_done"):
        titles.snapshot_monitoring(A, d, st)
    # cleanup keeps a download whose Sonarr/Radarr lookup failed (it's retried every full run): if
    # that happens in LOOKUP_ALERT_RUNS full runs in a row that tried, leftovers would pile up
    # unseen: push once. Runs that looked nothing up (e.g. windows postponed) don't count either way
    if d.get("_lookup_error"):
        st["lookup_fails"] = st.get("lookup_fails", 0) + 1
        if st["lookup_fails"] >= settings.LOOKUP_ALERT_RUNS and not st.get("lookup_alerted"):
            msg = (f"Sonarr/Radarr lookups for leftover downloads failed in {st['lookup_fails']} full runs "
                   f"in a row, so download cleanup keeps what it can't check: {d['_lookup_error']}")
            util.log(msg, args.dry_run)
            if not args.dry_run:
                util.notify("windarr: lookups for leftover downloads keep failing", msg)
            st["lookup_alerted"] = True
    elif d.get("_lookup_ok"):
        st.pop("lookup_fails", None)
        if st.pop("lookup_alerted", None):
            util.log("lookups for leftover downloads work again", args.dry_run)
    if failure is not None:
        raise failure            # main() alerts (once per distinct error); next run is a full one
    st.update({"fp": fp, "last_full": now, "baseline_done": True})
    if again or young or lookup_jobs:
        st.pop("fp", None)   # next run is a full one (a movie just looked up gets planned)


def remonitor(S, ids):
    """Monitor Sonarr episodes `ids` again. Returns the ones to try again next run (an episode that's
    gone is done with). One gone episode fails a call for several: Sonarr monitors the others, then
    answers 500. So after an error each is tried by itself, where a gone one answers 404."""
    try:
        S.call("PUT", "/episode/monitor", body={"episodeIds": ids, "monitored": True})
        return []
    except util.ApiError as e:
        util.log(f"  (re-monitor: {e}; one by one)")
    retry = []
    for i in ids:
        try:
            S.call("PUT", "/episode/monitor", body={"episodeIds": [i], "monitored": True})
        except util.ApiError as e:
            if "HTTP 404" not in str(e):
                retry.append(i)
                util.log(f"  (episode {i} is tried again next run: {e})")
    return retry


def alert(title, msg):
    """Push a problem a scheduled run alerts once (its last 15 lines, urgent). The exit code: 1 when
    no notifier got it (notify-on-fail, when it wraps the job, pushes it then), else 0."""
    sent = util.notify(title, "\n".join(line[:200] for line in msg.splitlines()[-15:]), urgent=True)
    return 0 if sent else 1


class Stopped(BaseException):
    """SIGTERM in the middle of a run (systemd's time limit, launchctl bootout), or SIGINT/SIGHUP by
    hand (Ctrl-C, a closed terminal); args[0] is the signal. A BaseException, so
    no `except Exception` on the way stops it: main() saves what the run did so far (the windows
    write unmonitored episodes into the state before unmonitoring them)."""


def main():
    if sys.version_info < (3, 11):
        print("windarr needs Python 3.11 or newer (for tomllib)", file=sys.stderr)
        return 1
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--dry-run", action="store_true", help="show what it would do, change nothing")
    ap.add_argument("--release", action="store_true", help="re-monitor all deferred episodes")
    ap.add_argument("--undrop", metavar="TITLE", help="stop treating a show as dropped (deleted unwatched); "
                    "re-monitor its deleted episodes")
    ap.add_argument("-v", "--verbose", action="store_true", help="print the windows when a run plans them")
    ap.add_argument("--config", default=settings.CONFIG_PATH,
                    help=f"config file (default {settings.CONFIG_PATH}; $WINDARR_CONFIG sets another)")
    args = ap.parse_args()
    # one run at a time (launchd and systemd timers never overlap a job with itself, but a manual run can)
    os.makedirs(os.path.dirname(state.STATE_PATH), exist_ok=True)
    lock = open(state.STATE_PATH + ".lock", "w")
    try:
        # by hand (dry run, --release, --undrop): wait for a running job; scheduled runs just skip
        manual = args.dry_run or args.release or args.undrop
        fcntl.flock(lock, fcntl.LOCK_EX | (0 if manual else fcntl.LOCK_NB))
    except BlockingIOError:
        return 0
    st = state.load_state(args.dry_run) or {}
    if state.LOST:                     # unreadable: moved aside, starting afresh. Remembered in the new state
        where, why = state.LOST        # at once, so it's pushed even if this run stops before that
        if where is None:
            util.log(f"the state file can't be read ({why}); a real run moves it aside and starts afresh")
        else:
            st["state_lost"] = {"where": where, "why": why}
            util.log(f"the state file couldn't be read ({why}): moved to {where}, starting afresh")
            state.save_state(st)
    before = json.dumps(st, sort_keys=True)
    rc = 0
    by_hand = manual or sys.stdout.isatty()   # (said, not pushed: the scheduled job still alerts it once)
    util.UNSENT.clear()

    # SIGTERM, and by hand Ctrl-C or a closed terminal: what the run did gets saved. Ctrl-C and a closed
    # terminal set to be ignored (nohup, a background job) stay ignored; after the first signal, the
    # rest are ignored. The handlers are put back once the state is saved
    stops = [signal.SIGTERM] + [sig for sig in [signal.SIGINT] + ([signal.SIGHUP] if hasattr(signal, "SIGHUP") else [])
                                if signal.getsignal(sig) is not signal.SIG_IGN]
    before_handlers = {sig: signal.getsignal(sig) for sig in stops}

    def stop(signum, frame):
        for sig in stops:
            signal.signal(sig, signal.SIG_IGN)
        raise Stopped(signum)
    for sig in stops:
        signal.signal(sig, stop)
    settled = False                    # (past the run: the state gets saved, then the handlers go back)
    try:
        try:
            settings.load_config(args.config)      # a problem in it alerts once, like any other error (below)
            util.NOTIFIERS, notifier_problems = notifiers.build(settings.NOTIFIER_OPTIONS)
            util.PUSHES_ON = bool(util.NOTIFIERS or notifier_problems)
            notifiers.report(st, notifier_problems, args.dry_run)
            lost = st.get("state_lost")
            if lost and not args.dry_run:
                msg = (f"the state file couldn't be read ({lost['why']}), so windarr started afresh; it's kept "
                       f"at {lost['where']}. Episodes windarr had unmonitored are no longer remembered: check "
                       f"Sonarr for shows missing their next episodes.")
                alert("windarr: its state file was unreadable", msg)
                st.pop("state_lost")       # (once pushed)
            run(args, st)
            if st.get("last_error") or st.get("outage_alerted"):
                util.log("recovered")
            st.pop("last_error", None)
            st.pop("outage_since", None)
            st.pop("outage_alerted", None)
        except Stopped:
            raise                          # (the outer handler: saved below)
        except util.Outage as e:
            if args.dry_run:
                raise
            st.setdefault("outage_since", time.time())
            if by_hand:                         # by hand: said right away (the job waits before it alerts)
                util.log(f"{e}; nothing done")
                rc = 1
            elif time.time() - st["outage_since"] > settings.OUTAGE_ALERT_AFTER and not st.get("outage_alerted"):
                msg = f"{e} (for over {settings.OUTAGE_ALERT_AFTER // 60} minutes)"
                util.log(msg)
                rc = alert("windarr: an app can't be reached", msg)
                st["outage_alerted"] = True     # (after the push: a stop during it leaves it to the next run)
        except settings.ConfigError as e:
            if by_hand:                         # by hand: always said; the scheduled job still alerts it once
                print(f"config problem, nothing done: {e}")
                return 1
            sig = f"config: {e}"
            if st.get("last_error") != sig:          # alert once per distinct problem
                msg = f"config problem, windarr does nothing until it's fixed: {e}"
                util.log(msg)
                # its notifiers come from the config: ntfy, if a topic is known without it (else exit 1:
                # notify-on-fail's push)
                url = os.environ.get("NTFY_URL") or settings.notify_on_fail_url()
                util.NOTIFIERS = [notifiers.ntfy.Ntfy(url)] if url else []
                rc = alert("windarr: config problem", msg)
                st["last_error"] = sig
        except Exception as e:
            if args.dry_run:
                if isinstance(e, util.SetupProblem):     # (e.g. from make_apis, before run()'s own check)
                    print(f"setup problem: a real run stops here, changes nothing and pushes this:\n{e}")
                    return 1
                raise
            st.pop("outage_since", None)             # the apps answered: not an outage
            st.pop("outage_alerted", None)
            if isinstance(e, util.SetupProblem):
                # one line per problem (a push takes the last 15 lines, 200 characters each: alert());
                # a new or different set of problems alerts again, the same one doesn't
                sig, msg = e.sig, f"setup problem, windarr changes nothing until it's fixed:\n{e}"
            else:
                # identify the error by its type and where it happened, not its message (which can hold
                # a path or number that differs every run and would make the alert repeat)
                pkg = os.path.dirname(os.path.realpath(__file__)) + os.sep   # (frames in windarr's own files)
                here = [f for f in traceback.extract_tb(e.__traceback__) if os.path.realpath(f.filename).startswith(pkg)]
                mod = os.path.splitext(os.path.relpath(os.path.realpath(here[-1].filename), pkg))[0] if here else ""
                mod = mod.replace(os.sep, ".").removesuffix("__init__").rstrip(".")
                where = f"{mod}.{here[-1].name}:{here[-1].lineno}" if here else "?"
                kind = "RuntimeError" if type(e) is util.ApiError else type(e).__name__   # (as before ApiError)
                sig, msg = f"{kind} in {where}", "error:\n" + traceback.format_exc()
            if by_hand:                              # (always said; not remembered, so the scheduled job alerts it)
                util.log(msg)
                rc = 1
            elif st.get("last_error") != sig:        # alert once per distinct error
                util.log(msg)
                rc = alert("windarr: setup problem" if isinstance(e, util.SetupProblem) else "windarr failed", msg)
                st["last_error"] = sig
        for sig in stops:              # (inside the try: a signal before this is still caught below)
            signal.signal(sig, signal.SIG_IGN)
        settled = True
    except Stopped as e:               # (also one that came while an error above was being handled)
        signum = e.args[0] if e.args else signal.SIGTERM
        util.log(f"stopped ({signal.Signals(signum).name}): saving what this run did so far")
        rc = 128 + int(signum)
        settled = True                 # (stop() ignores the signals from here on)
    finally:
        if not settled:                # an early exit (a config problem by hand, a dry run's problem):
            for sig in stops:          # nothing to save, the handlers go back now (ignored first: a
                signal.signal(sig, signal.SIG_IGN)   # signal meanwhile can't raise half-way)
            for sig, h in before_handlers.items():
                signal.signal(sig, h if h is not None else signal.SIG_DFL)
    if util.UNSENT:                              # pushes no notifier got: last in the output (notify-on-fail
        util.log("not pushed (no notifier got them):")   # pushes its last 15 lines), and exit 1
        for title, body in util.UNSENT[-7:]:
            util.log(f"- {title}: {body.splitlines()[0][:150] if body else ''}")
        rc = 1
    try:
        if not args.dry_run and json.dumps(st, sort_keys=True) != before:
            state.save_state(st)
    finally:
        for sig, h in before_handlers.items():
            signal.signal(sig, h if h is not None else signal.SIG_DFL)
    return rc

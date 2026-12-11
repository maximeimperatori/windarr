"""windarr: download each user's TV in order, a few hours ahead, within the room in their own space.

Meant to run every minute (from launchd, a systemd timer or cron, through notify-on-fail), on macOS
or Linux. Each user has their own volume (an APFS volume with a quota, a disk, ...) or folder (with
a size cap: cap_gb) with their download folders, their own Sonarr and/or Radarr (servers in Seerr's
settings; one user may go with Seerr's default ones), a Jellyfin (or Emby) account and a Seerr
account; the config file says which (see Configuration below). Whatever is in a user's instances
is theirs: windarr never works out whose a title is. The TV parts below need Sonarr, the movie
parts Radarr.

For each Sonarr series in a user's instance and stored in that user's space, it lines up the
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
  - seasons Sonarr monitors that no request in the user's instance asked for (new seasons, via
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

A Seerr request belongs to the instance it went to (its server), whoever made it; one with no
server, to its requester's. For a show, the seasons its requests in a user's instance asked for
define what the window fetches. The same title can be in several users' instances: each window
works on its own copy. A request one windarr user (not a Seerr admin) made that went to another
user's instance is pushed once: they can't watch it there. A failed request with no destination
(Seerr has no default server for its type) is sent to its requester's own instance; if Seerr
won't take that, a push once. A title stored outside its user's space is left alone and pushed
once.
Empty leftovers are removed from Radarr/Sonarr after 7 days: unmonitored movies without a file,
and shows with no files and nothing monitored (specials aside) unless they're still running and
monitor new seasons. Their Seerr entry is cleared too ("Clear Data": the title shows as never
requested instead of "Deleted", its requests go away), unless another user has a share in it (it's
in their instance, or a request for it is still open): Seerr keeps one entry for all of them.

Hourly it checks the settings of other apps it relies on (hardlinks and "unmonitor deleted" in
Sonarr/Radarr, completed download handling; in each user's instances a root folder in their space and
a download client; qBittorrent's and Transmission's login, and the qBittorrent/Transmission/SABnzbd
folders in each user's space; Seerr's Sonarr automatic search off and its user ids; SeerrNG's
Download Recovery job off while windarr removes stalled downloads or blocked imports itself; with
several users, Seerr's routing: no default servers, each user's request destinations their own
servers, each labelled, an admin's server first; the users' servers in Seerr, none two users', on
every run): while one is wrong, every run stops before changing anything, and the problem is pushed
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
  windarr --migrate-state USER  once, from 0.6 to several users: the state's records of the shared
                                instances go to USER (with one user, a run does it by itself)
  windarr --migrate-state NEW --from OLD  a renamed user's records go from OLD to NEW
  windarr --forget-user OLD  drop the records of a user removed from the config (--release before that)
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


def release(A, st, dry, label=None):
    """--release for one user (`A`, `st`: their view and state): re-monitor everything their window
    deferred or paused, in their own Sonarr, then forget it."""
    who = f"{label}: " if label else ""
    ids = st.get("deferred", []) + st.get("paused_upgrades", [])
    if ids and A.get("sonarr") is None:
        print(f"{who}{len(ids)} episodes were held back, but there's no Sonarr for them now: nothing to monitor "
              f"them in")
        return
    util.log(f"{who}re-monitor {len(ids)} episodes (deferred, or upgrades paused)", dry)
    if ids and not dry:
        retry = remonitor(A["sonarr"], ids)
        for key in ("deferred", "paused_upgrades"):
            st[key] = [i for i in st.get(key, []) if i in retry]
        if retry:
            print(f"{who}{len(retry)} of them couldn't be monitored again; run --release again later")


def undrop_matches(dropped, title):
    """The keys of the dropped shows `title` names: an exact title (any case), else a part of one."""
    return [k for k, v in dropped.items() if v["title"].lower() == title.lower()] or \
        [k for k, v in dropped.items() if title.lower() in v["title"].lower()]


def undrop_cli(A, st, title, dry, label=None):
    """--undrop TITLE for one user (`A`, `st`: their view and state): forget a drop; the deleted
    episodes and what the show was waiting for are wanted again (so a mis-click gets them downloaded
    again). Sonarr must have noticed the deletion first: its rescan unmonitors deleted episodes.
    Returns True when it undid one (the next run is a full one)."""
    dropped = st.get("dropped", {})
    keys = undrop_matches(dropped, title)
    if len(keys) != 1:
        names = "; ".join(v["title"] for v in dropped.values()) or "none"
        print(f"no single dropped show matches {title!r} (dropped: {names})")
        return False
    key, v = keys[0], dropped[keys[0]]
    S = A.get("sonarr")
    if S is None:
        print("there's no Sonarr for it now: nothing to undrop it in")
        return False
    ids = set(v["eps"])
    all_eps = S.get("/episode", seriesId=int(key))
    if any(e.get("hasFile") for e in all_eps if e["id"] in ids):
        # Sonarr still lists the deleted files: its rescan would unmonitor them after we're done
        if not dry:
            S.call("POST", "/command", body={"name": "RescanSeries", "seriesId": int(key)})
        print(f"Sonarr hasn't noticed {v['title']}'s deleted files yet; asked it to rescan. Run this again "
              f"in a minute.")
        return False
    eps = [e for e in all_eps if e["id"] in ids | set(v.get("wanted", []))]
    util.log(f"undrop {v['title']}" + (f" ({label}'s)" if label else "") + ": wanted again: "
        f"{util.ep_label([(e['seasonNumber'], e['episodeNumber']) for e in eps]) or 'nothing'} "
        f"(the window fetches them in order)", dry)
    if not dry:
        window.undrop(st, key)
    return not dry


def undrop_any(A, st, title, dry):
    """--undrop TITLE: in the one user's state that has a dropped show matching it."""
    hits = [label for label in settings.USERS
            if undrop_matches(state.user_state(st, label).get("dropped", {}), title)]
    if len(hits) != 1:
        names = "; ".join(f"{v['title']} ({label})" for label in settings.USERS
                          for v in state.user_state(st, label).get("dropped", {}).values()) or "none"
        print(f"no single dropped show matches {title!r} (dropped: {names})")
        return
    label = hits[0]
    if undrop_cli(apps.user_view(A, label), state.user_state(st, label), title, dry, label):
        st.pop("fp", None)   # next run is a full one


class Refused(Exception):
    """A manual command that won't do what it was asked (main(): said, exit 1, nothing saved)."""


def migrate_state(st, label, dry, source=None):
    """--migrate-state USER: once, after moving from 0.6 (one shared Sonarr/Radarr): the state's
    per-user records go to USER, the user who keeps the old instances (state.migrate). With
    --from OLD: a renamed user's records (st["users"][OLD]) go to USER, who must have none yet."""
    if label not in settings.USERS:
        raise Refused(f"--migrate-state {label}: no [users.{label}] in the config (users: {', '.join(settings.USERS)})")
    if source is not None:
        users = st.get("users", {})
        if source in settings.USERS:
            raise Refused(f"--from {source}: {source} is still a user in the config; only a user it no longer has "
                          f"can be moved")
        if source not in users:
            raise Refused(f"--from {source}: the state holds nothing of {source}")
        if users.get(label):
            raise Refused(f"{label} already has records in the state: not overwritten with {source}'s")
        saved_copy(st, dry)
        users[label] = users.pop(source)
        # what global state keeps by user name goes along: their played files (Jellyfin's memory), and
        # which setup problems were theirs
        played = st.get("played_seen", {})
        if source in played:
            mem = played.setdefault(label, {})
            for path, ts in played.pop(source).items():
                mem[path] = max(ts, mem.get(path, 0))
        if source in st.get("setup_user_problems", {}):
            st["setup_user_problems"][label] = st["setup_user_problems"].pop(source)
        st.pop("fp", None)             # (the next run is a full one)
        util.log(f"moved {source}'s part of the state to {label}" + (" (a dry run: not saved)" if dry else ""), dry)
        return
    keys = state.legacy_keys(st)
    if not keys:
        print("nothing to migrate: the state holds no records of a shared Sonarr/Radarr")
        return
    trial = json.loads(json.dumps(st))   # (on a copy first: a refusal changes nothing)
    try:
        moved, dropped = state.migrate(trial, label, settings.USERS)
    except ValueError as e:
        raise Refused(f"not migrated: {e}") from None
    saved_copy(st, dry)
    st.clear()
    st.update(trial)
    util.log(f"moved to {label}'s part of the state: {', '.join(moved) or 'nothing'}"
             + (f"; dropped: {', '.join(dropped)}" if dropped else "")
             + (" (a dry run: not saved)" if dry else ""), dry)


def saved_copy(st, dry):
    """Before --migrate-state or --forget-user changes the state: a copy of it as it is
    (state.json.before-migrate), said. Not in a dry run."""
    if not dry:
        util.log(f"(the state as it was before this: {state.backup(st)})")


def forget_user(st, label, dry):
    """--forget-user OLD: drop the records of a user the config no longer has (removed for good)."""
    if label in settings.USERS:
        raise Refused(f"--forget-user {label}: {label} is still a user in the config; remove [users.{label}] first")
    if label not in st.get("users", {}):
        raise Refused(f"--forget-user {label}: the state holds nothing of {label}")
    saved_copy(st, dry)
    st["users"].pop(label)
    for key in ("played_seen", "setup_user_problems"):   # (global state kept by user name)
        st.get(key, {}).pop(label, None)
    util.log(f"forgot {label}'s part of the state" + (" (a dry run: not saved)" if dry else "") + ". Episodes "
             f"windarr had unmonitored for them (held back by their window, or upgrades paused) stay unmonitored "
             f"in their Sonarr: windarr --release, run before they left the config, would have monitored them "
             f"again; now that's by hand in their Sonarr", dry)


def orphans(st):
    """Users the state has records of but the config doesn't (renamed or removed)."""
    return sorted(set(st.get("users", {})) - set(settings.USERS))


def worse(failure, e):
    """The failure a run reports: the first, but a real error wins over an outage (it's alerted
    right away; an outage only after a while). The outage it outranks goes along with it
    (e.windarr_outage): main() keeps its own bookkeeping going (its alert after a while)."""
    if failure is None or e is None:
        return e if failure is None else failure
    if isinstance(failure, util.Outage) and isinstance(e, util.Outage):
        return failure                 # (two outages: the first)
    real, other = (e, failure) if isinstance(failure, util.Outage) else (failure, e)
    # the other's outage: itself, or (two real errors) the one it carries
    out = other if isinstance(other, util.Outage) else getattr(other, "windarr_outage", None)
    if out is not None and getattr(real, "windarr_outage", None) is None:
        real.windarr_outage = out
    return real


def mark(failure, left, ran):
    """For main()'s by-hand message: who was left out for an outage and who the run went on for,
    on `failure` and on the outage it carries (worse())."""
    for x in (failure, getattr(failure, "windarr_outage", None)):
        if x is not None:
            x.windarr_left, x.windarr_ran = list(left), list(ran)


def left_out(e):
    """By hand, after outage `e`: who was left out of the run and who it went on for (run() and
    --release mark them on it), else "nothing done"."""
    left = getattr(e, "windarr_left", None) or [x for x in [getattr(e, "windarr_user", None)] if x]
    ran = getattr(e, "windarr_ran", None) or []
    if not left:
        return "nothing done"
    return f"left out: {', '.join(left)}" + (f"; the run went on for {', '.join(ran)}" if ran else "")


def blame(e, label):
    """Mark failure `e` as user `label`'s (main() names them when it's said by hand)."""
    if getattr(e, "windarr_user", None) is None:
        e.windarr_user = label
    return e


def state_problems(st, dry):
    """What in the state stops a run: 0.6's records of one shared Sonarr/Radarr (--migrate-state), and
    records of users the config no longer has (renamed: --migrate-state --from; removed: --forget-user).
    Whose they are is for the user to say. With exactly one user in the config, 0.6's records can only
    be theirs: a run gives them to that user by itself (migrate_state, its copy of the state first),
    and goes on; only its refusal stops the run. A dry run goes on without them, with a warning."""
    problems = {}
    legacy = state.legacy_keys(st)
    if legacy and len(settings.USERS) == 1:
        label = next(iter(settings.USERS))
        if dry:
            util.log(f"the state file holds windarr 0.6's records of one shared Sonarr/Radarr: with one user in the "
                     f"config, a real run gives them to {label} by itself (as windarr --migrate-state {label})", dry)
            legacy = []
        else:
            try:
                migrate_state(st, label, dry)
                util.log(f"(done by itself, as windarr --migrate-state {label}: {label} is the config's one user)")
                legacy = []
            except Refused as e:
                problems["state:legacy"] = (
                    f"the state file holds the records of one shared Sonarr/Radarr (windarr 0.6), and giving them to "
                    f"{label}, the config's one user, was refused ({e}): sort that out, then run windarr "
                    f"--migrate-state {label}")
                legacy = []
    if legacy:
        problems["state:legacy"] = (
            f"the state file holds the records of one shared Sonarr/Radarr (windarr 0.6: {', '.join(legacy[:3])}, "
            f"...): run windarr --migrate-state USER once, USER being the user who keeps those instances")
    gone = orphans(st)
    if gone:
        problems["state:users"] = (
            f"the state file holds records of {', '.join(gone)}, whom the config no longer has: renamed, run "
            f"windarr --migrate-state NEW --from OLD; removed, windarr --forget-user OLD")
    if problems and dry:
        for msg in problems.values():
            util.log(f"{msg}. A real run stops here; this dry run goes on without them", dry)
        return {}
    return problems


def run(args, st):
    if getattr(args, "migrate_state", None):
        migrate_state(st, args.migrate_state, args.dry_run, getattr(args, "from_user", None))
        return
    if getattr(args, "forget_user", None):
        forget_user(st, args.forget_user, args.dry_run)
        return
    for k in state.DROPPED_KEYS:
        st.pop(k, None)
    problems = state_problems(st, args.dry_run)
    if problems:
        raise util.SetupProblem(problems)
    A = apps.make_apis()
    clients.report(st, A.get("client_problems") or {}, args.dry_run)   # (installed adapters that can't be used)
    if args.release:
        failure, done = None, []
        for label in settings.USERS:   # (one user's Sonarr down: the others are still released)
            try:
                release(apps.user_view(A, label), state.user_state(st, label), args.dry_run, label)
                done.append(label)
            except Exception as e:
                util.log(f"{label}: --release didn't get through, run it again later: {str(e)[:200]}", args.dry_run)
                failure = worse(failure, blame(e, label))
        if not args.dry_run:
            st.pop("fp", None)
        if failure is not None:
            mark(failure, [u for u in settings.USERS if u not in done], done)
            raise failure
        return
    if args.undrop:
        undrop_any(A, st, args.undrop, args.dry_run)
        return
    # first, before anything is fetched or changed: a wrong setting elsewhere stops the run (pushed
    # once by main()). A check that fails keeps the last result and is alerted after the run
    check_error, outages = None, []

    def carrying(e):
        """What leaves the setup check carries an outage it contained (a user's instance down
        meanwhile), so main() keeps that outage's clock."""
        if outages and not isinstance(e, util.Outage) and getattr(e, "windarr_outage", None) is None:
            e.windarr_outage = outages[0]
        return e
    try:
        problems = checks.check_setup(A, st, args.dry_run, outages)
    except util.Outage:
        raise                           # (only while a problem is known: nothing runs, outage alert)
    except Exception as e:
        if st.get("setup_problems"):
            raise carrying(e)           # a problem is known and its fix can't be checked: alert this
        check_error, problems = carrying(e), {}   # nothing was wrong: the run goes on, alerted after it
    if problems:
        raise carrying(util.SetupProblem(problems))   # (a dry run: main() prints it, exit 1)
    # no setup problem holds, from any source (make_apis, the state, the check): one that comes back
    # is pushed again (main()'s memory of the set last pushed goes)
    cleared = bool(st.pop("setup_alerted", None)) if not args.dry_run else False
    clients.client_adapters(A, st)   # A["torrent"], A["usenet"]: the extras for the clients in use
    shared = apps.gather_shared(A, st)   # (Seerr, Jellyfin: everyone's; one down stops the run)
    # each user's own instances: one that can't be read leaves that user out of this run, not the others
    views, data, down, unread = {}, {}, None, []
    for label in settings.USERS:
        views[label] = apps.user_view(A, label)
        try:
            data[label] = apps.gather_user(views[label], shared, label)
        except Exception as e:
            util.log(f"{label}: their Sonarr/Radarr can't be read, skipping them this run: {str(e)[:200]}",
                     args.dry_run)
            down = worse(down, blame(e, label))
            unread.append(e)
    # (who couldn't be read is part of it: while that stays the same, nothing new for the others)
    fp = apps.fingerprint(shared, data, [label for label in settings.USERS if label not in data])
    now = time.time()
    if not args.dry_run and st.get("fp") == fp and now - st.get("last_full", 0) < settings.FULL_RUN_EVERY:
        if check_error or down:         # nothing else to do: report it now (an outage: every run, as before)
            failure = worse(check_error, down) if down is not None else check_error
            mark(failure, [label for label in settings.USERS if label not in data], [])
            raise failure
        return cleared
    rest = check_error                  # the run's failure apart from the users left out (`down`)
    step, box = steps()
    # failed requests with no destination go to their requester's instance (left in the run's data as
    # gathered, failed: still a share for the requester in who_has, and not searched before the next
    # run sees them approved)
    step(titles.route_requests, A, shared, st, args.dry_run)
    step(titles.misrouted_requests, A, shared, data, st, args.dry_run)   # (requests in another user's instance)
    step(checks.check_shared_space, {"roots": [r for d in data.values() for r in d["roots"]]}, st, args.dry_run)
    step(downloads.client_stalled, A, shared, st, args.dry_run)   # (the torrent client's, once: global state)
    shared.setdefault("_stall_stuck", False)   # (the windows only read these: bad_torrents)
    shared.setdefault("_progress", {})
    rest = worse(rest, box["failure"]) if box["failure"] else rest
    others = apps.who_has(data, A["users"], shared["requests"])   # (Seerr's one row per title: titles.others_have)
    report, users = [], {}              # label -> what the later phases need of their run
    for label, cfg in settings.USERS.items():
        if label not in data:
            continue
        U, d, ust = views[label], data[label], state.user_state(st, label)
        apps.share(shared, d)           # (what the users before them changed in the shared caches)
        step, box = steps(label)
        baseline = not ust.get("baseline_done")
        titles.load_following(d, ust)
        step(titles.handle_requests, U, d, ust, args.dry_run, baseline)
        step(titles.follow_caught_up, U, d, ust, args.dry_run)
        step(titles.monitor_later_seasons, U, d, ust, args.dry_run)
        step(titles.prune_empty, U, d, ust, args.dry_run, others)   # (after them: keeps what's followed or monitored)
        step(titles.fix_season_flags, U, d, ust, args.dry_run)
        step(titles.tidy_seerr_deleted, U, d, args.dry_run, others)
        step(downloads.misplaced_downloads, d, st, args.dry_run)   # (st: by download id, global)
        seen, pack_jobs, lookup_jobs = set(), [], []
        again = box["stopped"]          # (an outage in a step: no window for them this run)
        if not again:
            try:
                again = bool(window.window(U, d, ust, args.dry_run, label, cfg, seen, report, pack_jobs,
                                           lookup_jobs))
            except Exception as e:      # one user's problem (e.g. an unmounted volume) mustn't stop the others
                box["failure"] = worse(box["failure"], blame(e, label))
                again = True
        if not again:                   # (postponed: its episodes aren't all in `seen`)
            step(remonitor_stale, U, d, ust, seen, label, args.dry_run)
        apps.share_back(shared, d)
        users[label] = {"again": again, "failure": box["failure"], "seen": seen, "pack_jobs": pack_jobs,
                        "lookup_jobs": lookup_jobs}
    if st.get("torrent_clients_without_adapter"):   # (the adapters' clients: the windows handle theirs)
        for label, u in users.items():   # (after the windows: a slow history doesn't hold them up)
            step, box = steps(label)
            step(downloads.stuck_regrabs, views[label], data[label], st, args.dry_run)   # (st: by download id)
            u["failure"] = worse(u["failure"], box["failure"]) if box["failure"] else u["failure"]
    if args.dry_run or args.verbose:
        window.print_report(report)
    # movie release lookups and season packs (slow lookups) after every user's window, so none waits
    # on another's lookup. API errors are logged and retried later; anything else is that user's
    # failure (an outage too: main()'s outage handling)
    def late(u, label, what, fn, *a):  # (an outage here doesn't hide an earlier real error, nor escape over it)
        try:
            fn(*a)
        except util.ApiError as e:     # an app's error answer: logged, tried again later (anything else,
            util.log(f"{what} failed, trying again later: {str(e)[:150]}", args.dry_run)   # a bug: alerted)
        except Exception as e:
            u["failure"] = worse(u["failure"], blame(e, label))
    for label, u in users.items():
        ust = state.user_state(st, label)
        late(u, label, f"{label}: movie release lookups", window.movie_lookups, views[label], ust, args.dry_run,
             u["lookup_jobs"])
        for _, ctx in u["pack_jobs"]:
            late(u, label, f"{label}: season pack step", window.season_packs, views[label], ust, args.dry_run, label,
                 ctx)
    # (main(), by hand: who was left out for an outage, from each user's own failure, before they're
    # merged below: worse() hands one user's outage on to the failure it merges into)
    left = [label for label in settings.USERS if label not in users
            or isinstance(users[label]["failure"], util.Outage)
            or getattr(users[label]["failure"], "windarr_outage", None) is not None]
    young = False
    for label, u in users.items():
        U, d, ust, again = views[label], data[label], state.user_state(st, label), u["again"]
        # a pack grabbed but not yet linked to its download: look again soon (full run next time), for
        # the first two hours (season_packs gives up on one after an hour); one for a series gone from
        # Sonarr is forgotten
        packs, sids = ust.get("packs", {}), {s["id"] for s in d["series"]}
        if not again and U.get("sonarr") is not None and sids:   # (Sonarr's full list this run)
            for k in [k for k in packs if k.split(":")[0].isdigit() and int(k.split(":")[0]) not in sids]:
                packs.pop(k)           # (any record of a series gone from Sonarr)
        u["again"] = again = again or any(pk.get("result") == "grabbed" and not pk.get("dl")
                                          and now - (pk.get("ts") or 0) < 7200 for pk in packs.values())
        # a young ghost's import or removal waits until it's GHOST_MIN_AGE old, and nothing in the
        # fingerprint changes then: full run next time too (without postponing anything, unlike `again`)
        young |= any(q.get("ghost") and q.get("young") for q in d["queue"])
        # keep the state from growing forever: forget what no longer exists (not after a postponed or
        # failed window: its episodes aren't all in `seen` then)
        if not again and u["failure"] is None and check_error is None:
            prune_user_state(ust, d, u["seen"], now)
        if u["failure"] is None:
            ust["baseline_done"] = True   # (its requests were looked at: postponed windows don't matter)
        rest = worse(rest, u["failure"]) if u["failure"] else rest
    # cleanup keeps a download whose Sonarr/Radarr lookup failed (it's retried every full run): if
    # that happens in LOOKUP_ALERT_RUNS full runs in a row that tried, leftovers would pile up
    # unseen: push once. Runs that looked nothing up (e.g. windows postponed) don't count either way
    lookup_error = next((d["_lookup_error"] for d in data.values() if d.get("_lookup_error")), None)
    if lookup_error:
        st["lookup_fails"] = st.get("lookup_fails", 0) + 1
        if st["lookup_fails"] >= settings.LOOKUP_ALERT_RUNS and not st.get("lookup_alerted"):
            msg = (f"Sonarr/Radarr lookups for leftover downloads failed in {st['lookup_fails']} full runs "
                   f"in a row, so download cleanup keeps what it can't check: {lookup_error}")
            util.log(msg, args.dry_run)
            if not args.dry_run:
                util.notify("windarr: lookups for leftover downloads keep failing", msg)
            st["lookup_alerted"] = True
    elif any(d.get("_lookup_ok") for d in data.values()):
        st.pop("lookup_fails", None)
        if st.pop("lookup_alerted", None):
            util.log("lookups for leftover downloads work again", args.dry_run)
    failure = worse(rest, down) if down is not None else rest
    if failure is not None:
        mark(failure, left, [label for label in users if label not in left])
    # users left out for an unreachable instance alone: the rest of the run counts (the early exit
    # works while that stays so); any other failure: next run is a full one
    if rest is None and all(isinstance(e, util.Outage) for e in unread):
        st.update({"fp": fp, "last_full": now})
        if any(u["again"] for u in users.values()) or young or any(u["lookup_jobs"] for u in users.values()):
            st.pop("fp", None)   # next run is a full one (a movie just looked up gets planned)
    if failure is not None:
        raise failure            # main() alerts (once per distinct error)
    return cleared


def steps(label=None):
    """A step() for user `label`'s run (or for the whole run's own steps), and its box: one step
    failing mustn't stop the rest or the window (its error goes in box["failure"], raised at the end
    of the run, so main() still alerts). An outage stops that user's later steps and window
    (box["stopped"]), not the other users'."""
    box = {"failure": None, "stopped": False}

    def step(fn, *a):
        if box["stopped"]:
            return None
        try:
            return fn(*a)
        except Exception as e:
            box["failure"] = worse(box["failure"], blame(e, label) if label else e)
            box["stopped"] |= isinstance(e, util.Outage)
            return None
    return step, box


def remonitor_stale(U, d, ust, seen, label, dry):
    """Episodes we unmonitored (deferred, or upgrades paused) in series that are no longer managed
    (no-window, removed): monitored again. Only after a window that wasn't postponed (`seen` holds
    all of its episodes then)."""
    for key in ("deferred", "paused_upgrades"):
        stale = [i for i in ust.get(key, []) if i not in seen]
        if stale and U.get("sonarr"):
            util.log(f"{label}: re-monitor {len(stale)} episodes of series no longer managed ({key})", dry)
            retry = [] if dry else remonitor(U["sonarr"], stale)
            if not dry:
                apps.set_monitored(d, [i for i in stale if i not in retry], True)
            ust[key] = [i for i in ust.get(key, []) if i in seen or i in retry]


def prune_user_state(ust, d, seen, now):
    """Forget what no longer exists in a user's instances, after a run whose window wasn't postponed
    and nothing of theirs failed (else its episodes aren't all in `seen`)."""
    req_ids = {r["id"] for r in d["requests"]}
    ust["requests_done"] = sorted(i for i in ust.get("requests_done", []) if i in req_ids)
    series_ids = {x["id"] for x in d["series"]}
    movie_keys = {f"movie:{m['id']}" for m in d["movies"]}
    ust["warned"] = [i for i in ust.get("warned", []) if i in series_ids or i in movie_keys]
    for key in ("searched", "season_searched"):
        ust[key] = {k: v for k, v in ust.get(key, {}).items() if int(k) in seen}
    # the window ran: the deletion history up to this run is judged
    if "deleted_until" in d:
        ust["deleted_since"] = d["deleted_until"]
    ust["deleted_done"] = {k: v for k, v in ust.get("deleted_done", {}).items()
                           if now - v < settings.DELETED_MAX_BACK + 86400}
    ust["dropped"] = {k: v for k, v in ust.get("dropped", {}).items() if int(k) in series_ids}
    ust["following"] = {k: v for k, v in ust.get("following", {}).items() if int(k) in series_ids}
    ust["whole_seasons"] = {k: v for k, v in ust.get("whole_seasons", {}).items()
                            if int(k.split(":")[0]) in series_ids}
    ust["forgiven"] = {k: v for k, v in ust.get("forgiven", {}).items() if now - v < 7 * 86400}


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
    ap.add_argument("--migrate-state", metavar="USER", help="once, after moving from windarr 0.6 (one shared "
                    "Sonarr/Radarr) to several users: give the state's records of those instances to USER, who "
                    "keeps them (with one user, a run does it by itself)")
    ap.add_argument("--from", dest="from_user", metavar="OLD", help="with --migrate-state NEW: a renamed user's "
                    "records go from OLD to NEW")
    ap.add_argument("--forget-user", metavar="OLD", help="drop the records of a user the config no longer has "
                    "(run --release before removing them)")
    ap.add_argument("-v", "--verbose", action="store_true", help="print the windows when a run plans them")
    ap.add_argument("--config", default=settings.CONFIG_PATH,
                    help=f"config file (default {settings.CONFIG_PATH}; $WINDARR_CONFIG sets another)")
    args = ap.parse_args()
    if args.from_user and not args.migrate_state:
        ap.error("--from goes with --migrate-state NEW")
    if args.forget_user and args.migrate_state:
        ap.error("--forget-user and --migrate-state are separate commands: one at a time")
    # one run at a time (launchd and systemd timers never overlap a job with itself, but a manual run can)
    os.makedirs(os.path.dirname(state.STATE_PATH), exist_ok=True)
    lock = open(state.STATE_PATH + ".lock", "w")
    try:
        # by hand (dry run, --release, --undrop, --migrate-state, --forget-user): wait for a running job; scheduled
        # runs just skip
        manual = args.dry_run or args.release or args.undrop or args.migrate_state or args.forget_user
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

    def outage(e):
        """Outage `e`'s bookkeeping, raised or outranked by a real error (worse()): said right away by
        hand; the scheduled job pushes it once it has lasted OUTAGE_ALERT_AFTER (outage_since,
        outage_alerted; a run without one clears them). Returns the exit code."""
        st.setdefault("outage_since", time.time())
        if by_hand:                         # by hand: said right away (the job waits before it alerts)
            util.log(f"{e}; {left_out(e)}")
            return 1
        if time.time() - st["outage_since"] > settings.OUTAGE_ALERT_AFTER and not st.get("outage_alerted"):
            msg = f"{e} (for over {settings.OUTAGE_ALERT_AFTER // 60} minutes)"
            util.log(msg)
            code = alert("windarr: an app can't be reached", msg)
            st["outage_alerted"] = True     # (after the push: a stop during it leaves it to the next run)
            return code
        return 0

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
            cleared = run(args, st)        # (True: run() let go of a pushed setup problem)
            if st.get("last_error") or st.get("setup_alerted") or st.get("outage_alerted") or cleared is True:
                util.log("recovered")
            st.pop("last_error", None)
            st.pop("setup_alerted", None)
            st.pop("outage_since", None)
            st.pop("outage_alerted", None)
        except Stopped:
            raise                          # (the outer handler: saved below)
        except Refused as e:               # (a manual command: nothing changed)
            print(e)
            rc = 1
        except util.Outage as e:
            if args.dry_run:
                raise
            rc = outage(e)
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
            out = getattr(e, "windarr_outage", None)   # (an outage this error outranked: its own bookkeeping)
            if out is None:
                st.pop("outage_since", None)         # the apps answered: not an outage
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
                # an app's error answer: which app (whose) and its HTTP status (never its path or body,
                # which can differ every run): another instance's error is another alert
                # (a 5xx status as one class: an app restarting answers 502, 503, 500 in turn)
                app, status = getattr(e, "app", None), getattr(e, "status", None)
                if isinstance(status, int) and 500 <= status < 600:
                    status = "5xx"
                if isinstance(e, util.ApiError) and (app or status):
                    sig += f" ({app or '?'}: HTTP {status or '?'})"
            # setup problems and errors are remembered apart (an instance erring on and off between two
            # runs with the same setup problem mustn't push both every run): "setup_alerted" the set last
            # pushed (before it existed: last_error), "last_error" the error
            # (setup_alerted goes once run() is past every setup problem: run(), after the check)
            memory = ("setup_alerted" if "setup_alerted" in st else "last_error") \
                if isinstance(e, util.SetupProblem) else "last_error"
            if by_hand:                              # (always said; not remembered, so the scheduled job alerts it)
                util.log(msg)
                rc = 1
            elif st.get(memory) != sig:              # alert once per distinct error, or set of setup problems
                util.log(msg)
                rc = alert("windarr: setup problem" if isinstance(e, util.SetupProblem) else "windarr failed", msg)
            if not by_hand:
                st["setup_alerted" if isinstance(e, util.SetupProblem) else "last_error"] = sig
            if out is not None:
                rc = max(rc, outage(out))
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

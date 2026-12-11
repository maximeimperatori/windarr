"""The setup check (settings in the other apps windarr relies on) and the shared-volume push."""

import os
import time
from . import settings, util


def check_setup(A, st, dry, outages=None):
    """The settings in other apps windarr relies on: a wrong one breaks things quietly, so run()
    stops before fetching or changing anything (SetupProblem: main() pushes once per distinct set of
    problems). Checked hourly, and on every run while something is wrong (the fix is picked up right
    away). Returns {key: one-line message}: empty when fine or not due.
    One user's instances unreachable or answering with an error (check_user): their last result
    stands (st["setup_user_problems"]: which problems were theirs), the others' is new, and the
    check is due again next run (st["setup_down"]). An error answer is still raised, after that's
    recorded, when there's no problem to stop on (run() alerts it after the run) or when that
    user's problems are kept ones that can't be checked now (run() raises it: an error, alerted,
    not the same setup problem again). An outage goes into `outages` (a list run() passes): the
    setup problem run() stops on carries it, so main() keeps its outage bookkeeping (its alert
    after a while). Seerr unreachable (its users' check):
    with no known problem the run goes on (the steps that follow report the outage), with one
    it's raised: run() stops on it. Any other error is raised: run() stops on it while a problem is
    known, or alerts it after the run when nothing was wrong.
    With two or more users, Seerr's routing too (check_routing, from the Seerr users this check
    asks for anyway). Whatever the number of users, SeerrNG's Download Recovery job off while
    windarr removes stalled downloads or blocked imports itself (check_recovery).
    Per user, in their own Sonarr and Radarr (A["users"]): any download client those support will
    do, and every enabled one is the user's; a client with an adapter (CLIENTS) has its folders
    checked ahead of time against the user's space (misplaced_downloads looks at every download in
    the queues).
    st["clients_in_use"]: the implementations Sonarr/Radarr use (run() picks the adapters from it),
    st["torrents_in_use"]: whether one of them is a torrent client; st["arr_categories"]: the
    categories their torrent clients with an adapter download into (and move imported torrents
    to), and st["arr_directories"]: those clients' Directories (an entry with one finds its torrents
    there): the only torrents cleanup_downloads and resume_errored touch (downloads.arr_owned)."""
    now = time.time()
    last = st.get("setup_problems") or {}
    needed = ("arr_categories", "arr_directories", "clients_in_use", "torrent_clients_without_adapter", "adapters_in_use")
    if not dry and not last and not st.get("setup_down") \
            and now - st.get("setup_checked", 0) < settings.SETUP_CHECK_EVERY and all(k in st for k in needed):
        return {}
    problems, arr_cats, arr_dirs, used, torrents_used, unchecked = {}, set(), set(), set(), False, set()
    no_adapter = set()                 # "app:client name" of torrent clients without an adapter
    covered = []                       # (app, client, its category field) of torrent clients an adapter covers
    covering = {"torrent": set(), "usenet": set()}   # the adapters that cover a client in use
    for adapter in A["clients"].values():
        adapter.begin_check()
    # each user's instances: one that can't be reached keeps its last result (its problems, and what
    # its clients added to the client data), and the check is due again next run; the others' count
    keys_of, down, api_error, stale_error = dict(st.get("setup_user_problems") or {}), [], None, None
    try:
        for label, cfg in settings.USERS.items():
            try:
                r = check_user(A, label, cfg)
            except (util.Outage, util.ApiError) as e:   # (anything else is a bug: it propagates)
                util.log(f"({label}: their setup can't be checked this run: {str(e)[:150]})", dry)
                kept = {k: last[k] for k in keys_of.get(label, []) if k in last}
                if isinstance(e, util.ApiError):
                    api_error = api_error or e  # (raised after the others' results are kept: run() alerts it)
                    if kept and stale_error is None:
                        stale_error = e         # (their kept problems can't be checked: their error is what's new)
                elif outages is not None:
                    outages.append(e)
                down.append(label)
                problems.update(kept)
                continue
            keys_of[label] = sorted(r["problems"])
            problems.update(r["problems"])
            used |= r["used"]
            torrents_used |= r["torrents_used"]
            covered += r["covered"]
            no_adapter |= r["no_adapter"]
            unchecked |= r["unchecked"]
            for kind in covering:
                covering[kind] |= r["covering"][kind]
        seerr_users = {}               # label -> their Seerr user (None: Seerr has none with their id)
        for label, cfg in settings.USERS.items():
            try:
                seerr_users[label] = A["seerr"].get(f"/user/{cfg['seerr_id']}") or {}
            except RuntimeError as e:
                if "HTTP 404" not in str(e):
                    raise                  # Seerr answered with an error: can't tell, not "missing"
                seerr_users[label] = None
            who = (seerr_users[label] or {}).get("jellyfinUsername")
            if who is None or who.casefold() != cfg["jellyfin_user"].casefold():   # (names ignore case)
                problems[f"seerr:user:{label}"] = (f"Seerr user {cfg['seerr_id']} is {who or 'missing'}, not "
                                                   f"{cfg['jellyfin_user']} ([users.{label}] seerr_id in the config)")
        if len(settings.USERS) > 1:
            problems.update(check_routing(A, seerr_users))
        problems.update(check_recovery(A))
    except util.Outage:
        if last:
            raise                      # can't tell if it's fixed: the run stops as an outage (its own alert)
        return {}                      # reported as an outage by the steps that follow
    # one adapter per kind is used: the first (built-ins first) that covers a client in use. Another
    # torrent adapter's clients count as clients without one (their re-grabs are pushed instead)
    in_use = {kind: next((impl for impl, a in A["clients"].items() if a.kind == kind and impl in covering[kind]), None)
              for kind in ("torrent", "usenet")}
    # while someone is down, the WHOLE last client data is kept (not only what was theirs: it isn't
    # kept per user), merged with the new; the first check with nobody down builds it afresh
    if down:                           # (what the unchecked users' clients added last time stays)
        old = st.get("adapters_in_use") or {}
        in_use = {kind: in_use[kind] or old.get(kind) for kind in in_use}
    for app, c, catfield in covered:
        if c.get("implementation") != in_use["torrent"]:
            no_adapter.add(f"{app}:{c.get('name')}")
            continue
        fields = util.client_fields(c)
        imported = catfield.replace("Category", "ImportedCategory")   # post-import category
        arr_cats |= {v for v in (fields.get(catfield), fields.get(imported)) if v}
        directory = fields.get(catfield.replace("Category", "Directory"))   # (Transmission, Deluge, ...)
        if directory:
            arr_dirs.add(directory.rstrip("/") + "/")
    sab = A["clients"].get("Sabnzbd")
    sab_unreadable = bool(settings.SAB_INI and sab and sab.read and sab.dirs is None)
    if sab_unreadable and not st.get("setup_sab_unreadable"):
        util.log(f"(SABnzbd's config {settings.SAB_INI} can't be read here: its category folders aren't checked)", dry)
    if unchecked and st.get("setup_unchecked") != sorted(unchecked):
        util.log(f"(download client(s) {', '.join(sorted(unchecked))}: their folders can't be checked here; make sure "
            f"each user's downloads land in their own space)", dry)
    if down:                           # (the whole last data, merged: see in_use above)
        arr_cats |= set(st.get("arr_categories") or ())
        arr_dirs |= set(st.get("arr_directories") or ())
        used |= set(st.get("clients_in_use") or ())
        torrents_used |= bool(st.get("torrents_in_use"))
        no_adapter |= set(st.get("torrent_clients_without_adapter") or ())
    st["setup_unchecked"] = sorted(unchecked)
    st["arr_categories"] = sorted(arr_cats)   # (in a dry run too: its cleanup preview needs them)
    st["arr_directories"] = sorted(arr_dirs)
    st["clients_in_use"], st["torrents_in_use"] = sorted(x for x in used if x), torrents_used
    st["torrent_clients_without_adapter"] = sorted(no_adapter)
    st["adapters_in_use"] = in_use            # (clients.client_adapters)
    st.pop("qbit_in_use", None)               # (its forerunner)
    if not dry:
        st["setup_sab_unreadable"] = sab_unreadable
        st["setup_checked"] = now
        st["setup_problems"] = problems
        st["setup_user_problems"] = {label: keys_of[label] for label in settings.USERS if label in keys_of}
        st["setup_down"] = down        # (the check is due again next run while one is)
    if stale_error is not None:
        raise stale_error              # (the user whose kept problems can't be checked: run() raises it, a
                                       # problem being known; their error is the news, not that problem)
    if api_error is not None and not problems:
        raise api_error                # (nothing to stop on: run() goes on and alerts it after the run)
    return problems


def check_recovery(A):
    """SeerrNG's Download Recovery job (Seerr's settings: jobs["download-recovery"]; on unless its
    "enabled" is false; stock Seerr has none) removes downloads with no progress for 2 hours, and
    failed ones, from the client, blocklists them and searches the whole series or movie again:
    windarr's own stall and blocked-import handling with other rules, the two removing
    and searching for the same downloads. A problem while both are on: the job, and windarr's
    stall_hours or blocked_import_hours (block_fakes alone isn't an overlap). Returns {key: message}."""
    jobs = A["cfg"].get("jobs") or {}
    if "download-recovery" not in jobs:
        return {}
    job = jobs["download-recovery"]
    if isinstance(job, dict) and job.get("enabled") is False:
        return {}
    mine = [name for name, on in (("stall_hours", settings.STALL > 0), ("blocked_import_hours", settings.BLOCKED > 0))
            if on]                     # (block_fakes has no counterpart in the job: no overlap)
    if not mine:
        return {}
    return {"seerr:download-recovery": (
        f"Seerr's Download Recovery job removes stalled and failed downloads, blocklists them and searches the "
        f"whole title again; windarr does that itself ({', '.join(mine)}). Switch the job off in Seerr (Settings > "
        f"Jobs & Cache > Download Recovery), or windarr's: stall_hours = 0 and blocked_import_hours = 0 under "
        f"[downloads]")}


def check_routing(A, seerr_users):
    """Does Seerr send each user's requests to their own instance? This mirrors how SeerrNG routes
    TODAY, and is swapped when Seerr gains per-user default destinations; titles.misrouted_requests
    is the check that doesn't depend on the mechanism (it looks where requests went). With two or
    more users (check_setup), `seerr_users`: label -> their Seerr user (GET /user/{id}; None: missing).
      1. No non-4K Sonarr or Radarr server is the default: with one instance per user, a default
         takes every request that has no destination.
      2. A user who isn't a Seerr admin may request to exactly their own servers (SeerrNG's request
         destinations, "requestServices": "sonarr:<id>", "radarr:<id>"), and each of those servers
         has a destination label (requestButtonLabel). A Seerr without request destinations (stock
         Seerr: no "requestServices"): one problem, it can't send each user's requests to their own.
      3. An admin's request form picks the first server when there's no default: for each app, the
         first non-4K server in Seerr's list is one of the admins' (among the users).
    Returns {key: message}."""
    problems = {}
    cfg = A["cfg"]
    for app in ("sonarr", "radarr"):
        for s in cfg.get(app) or []:
            if s.get("isDefault") and not s.get("is4k"):
                problems[f"seerr:{app}:default"] = (
                    f"Seerr: {s.get('name') or app.capitalize()} is the default {app.capitalize()} server (Settings > "
                    f"Services > {s.get('name') or app.capitalize()}: Default Server off): with an instance per user, "
                    f"it takes every request that has no destination")
    stock = False
    for label, su in seerr_users.items():
        if su is None or util.is_admin(su):
            continue                   # (missing: check_setup's own problem; an admin may request anywhere)
        name = su.get("displayName") or label
        if int(su.get("permissions") or 0) & (16 | 8192):   # Manage Requests, Advanced Requests
            problems[f"seerr:advanced:{label}"] = (
                f"Seerr: {name} may manage requests or use advanced requests, so their request form ignores "
                f"request destinations and picks the first server (Users > {name} > Settings > Permissions: "
                f"take Manage Requests and Advanced Requests away)")
        if "requestServices" not in su:
            stock = True
            continue
        mine = A["users"].get(label) or {}
        want = {f"{app}:{mine[app + '_id']}" for app in ("sonarr", "radarr") if mine.get(app) is not None}
        got = set(su.get("requestServices") or [])
        if got != want:
            problems[f"seerr:routing:{label}"] = (
                f"Seerr: {name}'s request destinations are {', '.join(sorted(got)) or 'none'}, not "
                f"{', '.join(sorted(want))} (Users > {name} > Settings > Permissions > Request destinations: "
                f"their own servers only)")
        for app in ("sonarr", "radarr"):
            srv = next((s for s in cfg.get(app) or [] if mine.get(app) is not None and s.get("id") == mine[app + "_id"]),
                       None)
            if srv is not None and not srv.get("requestButtonLabel"):
                problems[f"seerr:{app}:{srv.get('id')}:label"] = (
                    f"Seerr: {app.capitalize()} server {srv.get('name') or srv.get('id')} has no destination label "
                    f"(Settings > Services > {srv.get('name') or app.capitalize()}: Request Button Label)")
    if stock:
        problems["seerr:routing"] = ("Seerr can't send each user's requests to their own instance (it has no "
                                     "request destinations): use SeerrNG, whose Users > Settings > Permissions > "
                                     "Request destinations set them")
    admins = [label for label, su in seerr_users.items() if su is not None and util.is_admin(su)]
    for app in ("sonarr", "radarr"):
        theirs = {(A["users"].get(label) or {}).get(f"{app}_id") for label in admins
                  if (A["users"].get(label) or {}).get(app) is not None}
        first = next((s for s in cfg.get(app) or [] if not s.get("is4k")), None)
        if theirs and first is not None and first.get("id") not in theirs:
            problems[f"seerr:{app}:first"] = (
                f"Seerr: the first {app.capitalize()} server is {first.get('name') or first.get('id')}, not an admin's "
                f"({', '.join(admins)}): an admin's request form picks the first one when there's no default "
                f"(Settings > Services lists them in the order they were added)")
    return problems


def check_user(A, label, cfg):
    """One user's part of check_setup: the settings of their own Sonarr and Radarr, and their
    download clients (every enabled one of their instances is theirs). Returns their problems and
    what their clients add to the client data; an outage in their instances raises."""
    several = len(settings.USERS) > 1
    r = {"problems": {}, "used": set(), "torrents_used": False, "covered": [], "no_adapter": set(),
         "unchecked": set(), "covering": {"torrent": set(), "usenet": set()}}
    problems = r["problems"]
    mine = A["users"].get(label) or {}
    for app, noun, catfield in (("sonarr", "Episodes", "tvCategory"), ("radarr", "Movies", "movieCategory")):
        api = mine.get(app)
        if api is None:
            continue
        # (one user: keys and names as before instances were per user)
        key, name = (f"{app}:{label}", f"{app.capitalize()} ({label})") if several else (app, app.capitalize())
        mm = api.get("/config/mediamanagement")
        if not mm.get("copyUsingHardlinks"):
            problems[f"{key}:hardlinks"] = (f"{name}: 'Use Hardlinks instead of Copy' is off (Settings > "
                                            f"Media Management): imports become copies")
        if not mm.get(f"autoUnmonitorPreviouslyDownloaded{noun}"):
            problems[f"{key}:unmonitor"] = (f"{name}: 'Unmonitor Deleted {noun}' is off (Settings > Media "
                                            f"Management): watched ones get downloaded again")
        if not api.get("/config/downloadclient").get("enableCompletedDownloadHandling"):
            problems[f"{key}:cdh"] = (f"{name}: 'Completed Download Handling' is off (Settings > Download "
                                      f"Clients): nothing gets imported")
        dl_clients = [c for c in api.get("/downloadclient") if c.get("enable")]
        for c in dl_clients:
            r["used"].add(c.get("implementation"))
            r["torrents_used"] |= c.get("protocol") == "torrent"
            adapter = A["clients"].get(c.get("implementation"))
            if adapter is not None and adapter.kind == c.get("protocol") and adapter.covers(c):
                r["covering"][adapter.kind].add(c.get("implementation"))
                if adapter.kind == "torrent":
                    r["covered"].append((app, c, catfield))  # (if its adapter is the one used: check_setup)
            elif c.get("protocol") == "torrent":
                r["no_adapter"].add(f"{app}:{c.get('name')}")
        vol = cfg["volume"]
        roots = [x.get("path") or "" for x in api.get("/rootfolder")]
        if not any(util.in_folders(x, [vol]) for x in roots):
            problems[f"{app}:{label}:root"] = f"{name}: no root folder in {vol}"
        if not dl_clients:
            problems[f"{app}:{label}:client"] = (f"{name}: no enabled download client (Settings > "
                                                 f"Download Clients)")
        for c in dl_clients:           # (every client of the user's instance is theirs)
            fields = util.client_fields(c)
            # what an adapter's check needs, the same for Sonarr's and Radarr's entries
            entry = {"category": fields.get(catfield) or "",
                     "directory": fields.get(catfield.replace("Category", "Directory")) or "",
                     "fields": fields, "name": c.get("name") or c.get("implementation") or "?", "app": name}
            adapter = A["clients"].get(c.get("implementation"))
            if adapter is None or adapter.kind != c.get("protocol") or not adapter.covers(c):
                r["unchecked"].add(entry["name"])   # (its folders can't be read here)
            elif callable(getattr(adapter, "check_client", None)):
                adapter.check_client(label, cfg, entry, problems)   # (the whole entry: in place of check)
            else:
                adapter.check(label, cfg, entry["category"], problems)
    # Seerr mustn't search a request right away: the window fetches it in order
    sid = mine.get("sonarr_id")
    srv = next((x for x in A["cfg"].get("sonarr") or [] if x.get("id") == sid), None) if mine.get("sonarr") else None
    if srv is not None and not srv.get("preventSearch"):
        which = srv.get("name") or "Sonarr"
        problems[f"seerr:search:{label}" if several else "seerr:search"] = (
            f"Seerr: 'Enable Automatic Search' is on for {which} (Settings > Services): requests get "
            f"searched all at once")
    return r


def check_shared_space(d, st, dry):
    """[shared_volume] in the config: e.g. a drive whose APFS volumes (the users', and whatever else
    is on it) all draw on the same free space; quotas are ceilings, nothing is reserved. Push once
    when its free space drops below LOW_SPACE_ALERT, and re-arm once it's back above LOW_SPACE_CLEAR."""
    if not settings.SHARED_VOLUME:
        return
    roots = [r for r in d["roots"] if r["path"].startswith(settings.SHARED_VOLUME) and r.get("freeSpace") is not None]
    if not roots:
        return
    free = roots[0]["freeSpace"]
    if free < settings.LOW_SPACE_ALERT and not st.get("low_space_alerted"):
        name = os.path.basename(settings.SHARED_VOLUME.rstrip("/"))
        msg = (f"{name} has {free / 1e9:.0f} GB free. Every volume and folder on that drive draws from the "
               f"same free space, so none can grow once it's gone.")
        util.log(msg, dry)
        if not dry:
            util.notify(f"windarr: {name} is running low", msg)
            st["low_space_alerted"] = True
    elif free > settings.LOW_SPACE_CLEAR and st.get("low_space_alerted"):
        st.pop("low_space_alerted", None)

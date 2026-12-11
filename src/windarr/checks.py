"""The setup check (settings in the other apps windarr relies on) and the shared-volume push."""

import os
import time
from . import settings, util


def check_setup(A, st, dry):
    """The settings in other apps windarr relies on: a wrong one breaks things quietly, so run()
    stops before fetching or changing anything (SetupProblem: main() pushes once per distinct set of
    problems). Checked hourly, and on every run while something is wrong (the fix is picked up right
    away). Returns {key: one-line message}: empty when fine or not due. When it can't finish (an app
    unreachable or answering with an error): with no known problem, an outage is left to the steps
    that follow; otherwise (an outage while a problem is known, or any other error) it's raised: run()
    stops on it, or alerts it after the run when nothing was wrong.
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
    if not dry and not last and now - st.get("setup_checked", 0) < settings.SETUP_CHECK_EVERY \
            and all(k in st for k in ("arr_categories", "arr_directories", "clients_in_use", "torrent_clients_without_adapter",
                                      "adapters_in_use")):
        return {}
    problems, arr_cats, arr_dirs, used, torrents_used, unchecked = {}, set(), set(), set(), False, set()
    no_adapter = set()                 # "app:client name" of torrent clients without an adapter
    covered = []                       # (app, client, its category field) of torrent clients an adapter covers
    covering = {"torrent": set(), "usenet": set()}   # the adapters that cover a client in use
    several = len(settings.USERS) > 1
    for adapter in A["clients"].values():
        adapter.begin_check()
    try:
        for label, cfg in settings.USERS.items():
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
                    used.add(c.get("implementation"))
                    torrents_used |= c.get("protocol") == "torrent"
                    adapter = A["clients"].get(c.get("implementation"))
                    if adapter is not None and adapter.kind == c.get("protocol") and adapter.covers(c):
                        covering[adapter.kind].add(c.get("implementation"))
                        if adapter.kind == "torrent":
                            covered.append((app, c, catfield))  # (if its adapter is the one used: below)
                    elif c.get("protocol") == "torrent":
                        no_adapter.add(f"{app}:{c.get('name')}")
                vol = cfg["volume"]
                roots = [r.get("path") or "" for r in api.get("/rootfolder")]
                if not any(util.in_folders(r, [vol]) for r in roots):
                    problems[f"{app}:{label}:root"] = f"{name}: no root folder in {vol}"
                if not dl_clients:
                    problems[f"{app}:{label}:client"] = (f"{name}: no enabled download client (Settings > "
                                                         f"Download Clients)")
                for c in dl_clients:           # (every client of the user's instance is theirs)
                    fields = util.client_fields(c)
                    # what an adapter's check needs, the same for Sonarr's and Radarr's entries
                    entry = {"category": fields.get(catfield) or "",
                             "directory": fields.get(catfield.replace("Category", "Directory")) or "",
                             "fields": fields, "name": c.get("name") or c.get("implementation") or "?",
                             "app": name}
                    adapter = A["clients"].get(c.get("implementation"))
                    if adapter is None or adapter.kind != c.get("protocol") or not adapter.covers(c):
                        unchecked.add(entry["name"])   # (its folders can't be read here)
                    elif callable(getattr(adapter, "check_client", None)):
                        adapter.check_client(label, cfg, entry, problems)   # (the whole entry: in place of check)
                    else:
                        adapter.check(label, cfg, entry["category"], problems)
            # Seerr mustn't search a request right away: the window fetches it in order
            sid = mine.get("sonarr_id")
            srv = next((x for x in A["cfg"].get("sonarr") or [] if x.get("id") == sid), None) \
                if mine.get("sonarr") else None
            if srv is not None and not srv.get("preventSearch"):
                which = srv.get("name") or "Sonarr"
                problems[f"seerr:search:{label}" if several else "seerr:search"] = (
                    f"Seerr: 'Enable Automatic Search' is on for {which} (Settings > Services): requests get "
                    f"searched all at once")
        for label, cfg in settings.USERS.items():
            try:
                who = A["seerr"].get(f"/user/{cfg['seerr_id']}").get("jellyfinUsername")
            except RuntimeError as e:
                if "HTTP 404" not in str(e):
                    raise                  # Seerr answered with an error: can't tell, not "missing"
                who = None
            if who is None or who.casefold() != cfg["jellyfin_user"].casefold():   # (names ignore case)
                problems[f"seerr:user:{label}"] = (f"Seerr user {cfg['seerr_id']} is {who or 'missing'}, not "
                                                   f"{cfg['jellyfin_user']} ([users.{label}] seerr_id in the config)")
    except util.Outage:
        if last:
            raise                      # can't tell if it's fixed: the run stops as an outage (its own alert)
        return {}                      # reported as an outage by the steps that follow
    # one adapter per kind is used: the first (built-ins first) that covers a client in use. Another
    # torrent adapter's clients count as clients without one (their re-grabs are pushed instead)
    in_use = {kind: next((impl for impl, a in A["clients"].items() if a.kind == kind and impl in covering[kind]), None)
              for kind in ("torrent", "usenet")}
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
    return problems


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

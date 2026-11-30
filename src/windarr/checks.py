"""The setup check (settings in the other apps windarr relies on) and the shared-volume push."""

import os
import time
from . import settings, util, apps


def check_setup(A, st, dry):
    """The settings in other apps windarr relies on: a wrong one breaks things quietly, so run()
    stops before fetching or changing anything (SetupProblem: main() pushes once per distinct set of
    problems). Checked hourly, and on every run while something is wrong (the fix is picked up right
    away). Returns {key: one-line message}: empty when fine or not due. When it can't finish (an app
    unreachable or answering with an error): with no known problem, an outage is left to the steps
    that follow; otherwise (an outage while a problem is known, or any other error) it's raised: run()
    stops on it, or alerts it after the run when nothing was wrong.
    Any download client Sonarr/Radarr support will do; each user needs one (tagged for them, or an
    untagged one); a client with an adapter (CLIENTS) has its folders checked ahead of time
    (misplaced_downloads looks at every download in the queues).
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
    tagged = set()                     # the users with a tag in Sonarr or Radarr
    no_adapter = set()                 # "app:client name" of torrent clients without an adapter
    covered = []                       # (app, client, its category field) of torrent clients an adapter covers
    covering = {"torrent": set(), "usenet": set()}   # the adapters that cover a client in use
    for adapter in A["clients"].values():
        adapter.begin_check()
    try:
        for app, noun, catfield in (("sonarr", "Episodes", "tvCategory"), ("radarr", "Movies", "movieCategory")):
            if A.get(app) is None:
                continue
            name = app.capitalize()
            mm = A[app].get("/config/mediamanagement")
            if not mm.get("copyUsingHardlinks"):
                problems[f"{app}:hardlinks"] = (f"{name}: 'Use Hardlinks instead of Copy' is off (Settings > "
                                                f"Media Management): imports become copies")
            if not mm.get(f"autoUnmonitorPreviouslyDownloaded{noun}"):
                problems[f"{app}:unmonitor"] = (f"{name}: 'Unmonitor Deleted {noun}' is off (Settings > Media "
                                                f"Management): watched ones get downloaded again")
            if not A[app].get("/config/downloadclient").get("enableCompletedDownloadHandling"):
                problems[f"{app}:cdh"] = (f"{name}: 'Completed Download Handling' is off (Settings > Download "
                                          f"Clients): nothing gets imported")
            dl_clients = [c for c in A[app].get("/downloadclient") if c.get("enable")]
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
            roots = [r.get("path") or "" for r in A[app].get("/rootfolder")]
            tags = {t.get("label"): t.get("id") for t in A[app].get("/tag")}
            tagged |= set(tags)
            for label, cfg in settings.USERS.items():
                vol = cfg["volume"]
                if label not in tags:
                    continue
                if not any(util.in_folders(r, [vol]) for r in roots):
                    problems[f"{app}:{label}:root"] = f"{name}: no root folder in {vol}"
                # the clients for a user's titles, per protocol as Sonarr/Radarr pick them: those
                # tagged for the user, else that protocol's untagged ones
                mine = []
                for proto in {c.get("protocol") for c in dl_clients}:
                    same = [c for c in dl_clients if c.get("protocol") == proto]
                    mine += [c for c in same if tags[label] in (c.get("tags") or [])] or \
                        [c for c in same if not c.get("tags")]
                if not mine:
                    problems[f"{app}:{label}:client"] = (f"{name}: no enabled download client tagged '{label}' "
                                                         f"(or untagged, for a user with none of their own)")
                for c in mine:
                    fields = util.client_fields(c)
                    # what an adapter's check needs, the same for Sonarr's and Radarr's entries
                    entry = {"category": fields.get(catfield) or "",
                             "directory": fields.get(catfield.replace("Category", "Directory")) or "",
                             "fields": fields, "name": c.get("name") or c.get("implementation") or "?", "app": name}
                    adapter = A["clients"].get(c.get("implementation"))
                    if adapter is None or adapter.kind != c.get("protocol") or not adapter.covers(c):
                        unchecked.add(entry["name"])   # (its folders can't be read here)
                    elif callable(getattr(adapter, "check_client", None)):
                        adapter.check_client(label, cfg, entry, problems)   # (the whole entry: in place of check)
                    else:
                        adapter.check(label, cfg, entry["category"], problems)
        for label in settings.USERS:
            if (A.get("sonarr") or A.get("radarr")) and label not in tagged:
                problems[f"users:{label}:tag"] = (f"no tag '{label}' in Sonarr or Radarr: a user's titles are the "
                                                  f"ones with their tag ([users.{label}] in the config)")
        if A.get("sonarr") and not apps.default_server(A["cfg"]["sonarr"]).get("preventSearch"):
            problems["seerr:search"] = ("Seerr: 'Enable Automatic Search' is on for Sonarr (Settings > Services): "
                                        "requests get searched all at once")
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

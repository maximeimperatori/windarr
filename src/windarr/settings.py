"""windarr's settings: the config file (load_config) and the constants."""

import os
import re
import sys

HOME = os.path.expanduser("~")

CONFIG_PATH = os.environ.get("WINDARR_CONFIG") or os.path.join(HOME, ".config/windarr/config.toml")
# From the config file (load_config(); the values here are its defaults; tests set them directly):
USERS = {}                     # user name -> {"volume" (their volume or folder), "downloads", "jellyfin_user",
                               # "seerr_id", "sonarr" and "radarr" (their own servers in Seerr's settings: a
                               # name or an id; None: Seerr's default, one user only), optional "margin" and
                               # "cap" (bytes), "mount": False for a folder}
SEERR_URL = "http://localhost:5055"
SEERR_SETTINGS = None          # Seerr's settings.json (Sonarr/Radarr addresses, API keys)
JELLYFIN_URL = "http://localhost:8096"
QBIT_URL = "http://localhost:8080"   # [clients.QBittorrent] url
QBIT_USERNAME = QBIT_PASSWORD = None  # [clients.QBittorrent] username, password: its Web UI login (None: it
                                      # bypasses authentication for clients on localhost)
SAB_INI = None                 # [clients.Sabnzbd] config: sabnzbd.ini, its category folders are checked when it's set
TRANSMISSION_URL = "http://localhost:9091/transmission"   # [clients.Transmission] url (its RPC: <url>/rpc)
TRANSMISSION_USERNAME = TRANSMISSION_PASSWORD = None      # [clients.Transmission] username, password (None: no login)

CLIENT_OPTIONS = {}            # [clients.<name>] sections: the settings of adapters other packages add

NOTIFIER_OPTIONS = {}          # [notifiers.<name>] sections: the settings of notifiers other packages add

CONFIG_FORMAT = 3              # 3 (0.7): each user has their own Sonarr/Radarr ([users.<name>] sonarr, radarr);
                               # 2 (2026-11-29): the built-in plugins' settings are under their group, like any
                               # plugin's ([clients.QBittorrent], [notifiers.ntfy]); 1: [qbittorrent], [ntfy]
MIGRATION_NOTES = "the README's \"Migrating from 0.6\" section"   # (where a format 2 config is sent)
MOVED_SECTIONS = {"ntfy": "notifiers.ntfy", "qbittorrent": "clients.QBittorrent", "sabnzbd": "clients.Sabnzbd"}
                               # (format 1's sections: refused, with where they went)

FOLDER_MARKER = ".windarr"     # made in a user's folder ([users.<tag>] folder) the first time: once it was
                               # there, a folder without it is missing (util.space_problem)

NTFY_URL = None                # the built-in ntfy notifier's topic URL ([notifiers.ntfy] url, $NTFY_URL or
                               # notify-on-fail's); None: ntfy is off
SHARED_VOLUME = None           # push when this volume's free space drops below LOW_SPACE_ALERT...
LOW_SPACE_ALERT = 50e9
LOW_SPACE_CLEAR = 60e9         # ...and again only after it went back above this
MARGIN = 5e9                   # bytes kept free on a user's volume (a user's "margin" overrides it)
AHEAD_HOURS = 3.0              # every series keeps its next this many hours of unwatched episodes ready
                               # (an episode is among them while the runtime before it is under this, so
                               # 9 of 20 minutes, 3 of an hour; at least one); they go before movies, and
                               # nothing past them is fetched ([window] ahead_hours)
AHEAD = None                   # set: a fixed count of episodes instead of AHEAD_HOURS ([window] ahead)
NEXT_SEASON_AT = 2             # start on the next season when this many unwatched are left (or sooner:
                               # once the show's next AHEAD_HOURS reach past the current season)
FUTURE_DAYS = 7                # unaired episodes hold space only once they air within this many days
PRUNE_AFTER = 7 * 86400        # empty entries are removed from Radarr/Sonarr after this (0: never)
PACK_AFTER = 3 * 86400         # an episode in the window still not found this long after its search:
                               # look for a season pack and grab one that fits (0: never)
WHOLE_SEASON_PACKS = True      # a season only found as a season pack is planned, grabbed and kept as one item
                               # ([window] whole_season_packs; needs PACK_AFTER: its lookups find the pack)
WHOLE_SEASON_ALERT = 14 * 86400  # push once when a whole season has waited this long for its pack (0: never)
FREE_PACKS_EARLY = True        # a finished torrent goes (stops seeding) as soon as one of its videos leaves the
                               # library, not once all of them have: the rest keep their bytes through their
                               # library hardlinks, and each frees its space when it goes ([window] free_packs_early)
FOLLOW_SEASONS = False         # later seasons beyond what Seerr monitors: a season announced when a request for
                               # every season out then was made, and every later season of a show its user
                               # is caught up with (requested season by season) ([seerr] follow_new_seasons)
BLOCK_FAKES = False            # a queued torrent holding an executable, or no video at all, is removed and
                               # blocklisted as soon as its file list is known ([downloads] block_fakes)
FAKE_EXT = (".exe", ".lnk", ".scr", ".bat", ".cmd", ".com", ".msi", ".pif", ".vbs", ".js", ".jar", ".ps1",
            ".hta", ".wsf", ".apk")   # what makes a torrent a fake ([downloads] fake_extensions)
BLOCKED = 6 * 3600             # a finished download Sonarr/Radarr refuse to import (for anything but free
                               # space) this long is removed and blocklisted ([downloads]
                               # blocked_import_hours; 0: never)
BLOCKED_TEMP = 54 * 3600       # an import block that clears by itself (TEMP_BLOCK_RE: Sonarr holds a just-aired
                               # episode with a TBA title for up to 48 h) waits this long instead
TEMP_BLOCK_RE = re.compile(r"\bTBA\b|recently aired", re.I)
STALL = 24 * 3600              # a queued torrent downloading with no progress this long is removed and
                               # blocklisted ([downloads] stall_hours; 0: never). Packs: PACK_STALL at least
# size estimate for missing episodes when a series has no files yet: bytes per minute of runtime by
# Sonarr quality profile id; the default suits 1080p WEB
EST_PER_MIN = {}
EST_PER_MIN_DEFAULT = 60e6
SKIP_TAG = "no-window"
# load_config's defaults: the values above, as they were before any config was read
CONFIG_DEFAULTS = {k: globals()[k] for k in (
    "SEERR_URL", "JELLYFIN_URL", "QBIT_URL", "TRANSMISSION_URL", "LOW_SPACE_ALERT", "LOW_SPACE_CLEAR", "MARGIN", "AHEAD",
    "AHEAD_HOURS", "NEXT_SEASON_AT", "FUTURE_DAYS", "PRUNE_AFTER", "PACK_AFTER", "WHOLE_SEASON_PACKS", "WHOLE_SEASON_ALERT",
    "FREE_PACKS_EARLY", "FOLLOW_SEASONS", "BLOCK_FAKES", "FAKE_EXT", "STALL", "BLOCKED", "EST_PER_MIN_DEFAULT")}
TOO_BIG = 1.5                  # a dropped release this much above a series' usual episode size is blocklisted
KEEP_SLACK = 2e9               # of that margin, episodes already on disk, queued or searched may
                               # use this much before being dropped (stops flip-flopping when a
                               # real release turns out bigger than the estimate)
PACK_RETRY = 7 * 86400         # look for a season pack again this often while episodes stay unfound
PACK_STALL = 3 * 86400         # a grabbed pack with no progress this long is removed and blocklisted
METADATA_STALL = 6 * 3600      # a queued magnet still fetching its file list this long counts as stalled
                               # (STALL if that's shorter)
STALL_GAP = 3600               # a torrent not seen this long (windarr or the client down): its stall clock
                               # starts again
FAKE_ALERT = 3                 # a push once one episode or movie got this many fake releases...
FAKE_ALERT_WINDOW = 7 * 86400  # ...within this long (and at most once in this long)
WAITING_STATES = ("pausedDL", "stoppedDL", "queuedDL")   # torrents nobody expects progress from (qBittorrent's)
METADATA_STATES = ("metaDL", "forcedMetaDL")             # a magnet fetching its file list
WHOLE_GRAB_RETRY = 6 * 3600    # a whole season with room but no pack that fits it: look again this often
PACK_OK_REJECTIONS = ("monitored", "free space", "disk space", "existing file", "upgrade")
MAX_PRUNE_PER_RUN = 10
MAX_EVICT_PER_RUN = 10
FULL_RUN_EVERY = 30 * 60       # full run at least this often even if nothing seems changed
RECENT_AIR = 48 * 3600         # don't search episodes that aired this recently (RSS gets them)
SEASON_FALLBACK = 3600         # after a season search, episodes still missing get their own search
OUTAGE_ALERT_AFTER = 15 * 60   # only alert when an app has been unreachable this long
REQUEST_GIVEUP = 3600          # how long to wait for a Seerr request's series to show up in Sonarr
ORPHAN_AGE = 15 * 60           # finished torrents must be this old before cleanup looks at them
GRAB_PROTECT = 3 * 86400       # cleanup keeps an untracked torrent this long after its Sonarr/Radarr grab
REGRAB_PING_AFTER = 3 * 3600   # ...and pushes once if it's still not imported this long after finishing
LOOKUP_ALERT_RUNS = 3          # full runs in a row with a failed history lookup before a push
GHOST_BLOCKLIST_GIVEUP = 86400  # a ghost whose grab still can't be marked failed this long after it: removed
SETUP_CHECK_EVERY = 3600       # how often the settings of other apps windarr relies on are checked
MEDIA_EXT = (".mkv", ".mp4", ".m4v", ".avi", ".ts", ".m2ts", ".mov", ".wmv", ".webm", ".mpg", ".mpeg",
             ".divx", ".flv", ".ogm", ".mk3d")     # (no .vob: DVD folders aren't imported)
# other video formats: never counted as library files, but a torrent holding one isn't a fake ("no video")
OTHER_VIDEO_EXT = (".iso", ".img", ".vob", ".ifo", ".rmvb", ".rm", ".3gp", ".ogv", ".m2v", ".asf", ".dv",
                   ".wtv", ".dvr-ms", ".nrg")
ARCHIVE_RE = re.compile(r"\.(rar|r\d\d|zip|7z|\d{3})$", re.I)   # archives: an unpacker may extract them, so
                                                                # a torrent of them isn't a fake ("no video")
# a Sample folder, or "sample" right before the extension: sample.mkv, x-sample.mkv, sample1.mkv. Kept
# narrow on purpose: a missed sample only costs the quick "every video file linked" check (the
# episode check decides then), but an episode taken for a sample ("Sample Size.mkv", "The.Sample.
# S01E01.mkv", "Show - S01E05 - Sample.mkv": no space before it) could let a pack ghost count as
# imported without it
SAMPLE_RE = re.compile(r"(^|/)samples?/|(^|/|[-._])sample\d*\.[a-z0-9]{2,4}$", re.I)
GHOST_TRIES = 3                # Manual Import attempts for a ghost download before giving up on it
GHOST_MIN_AGE = 5 * 60         # a ghost added this recently may be a grab Sonarr's queue doesn't show yet:
                               # its space counts, but it's neither removed nor imported before that
UNSETTLED = ("missingFiles", "error", "checkingUP", "checkingDL", "checkingResumeData", "moving")
FAILED_AGE = 3600              # _FAILED_ and empty _UNPACK_ SABnzbd folders must be this old (their newest
                               # change anywhere in them) before they're removed
PLAYED_MEMORY = 30 * 86400     # how long a played file is remembered after Jellyfin stops listing it
DELETED_MAX_BACK = 2 * 86400   # Sonarr's MissingFromDisk history is never read further back than this
# how often to look up releases for a requested movie that's out but still missing: often right
# after release (when releases appear), weekly after that (Radarr's RSS sync still grabs a new
# release on its own when there's room; the lookup only matters when space is tight)
MOVIE_NEW_DAYS = 30
MOVIE_LOOKUP_NEW = 6 * 3600
MOVIE_LOOKUP_OLD = 7 * 86400
MOVIE_LOOKUP_RETRY = 3600      # after a failed lookup


class ConfigError(Exception):
    pass


def load_config(path):
    """Read this setup's settings from the TOML file at `path` (see config.example.toml) into the
    module's globals. Unknown keys are refused (a typo would otherwise be ignored silently)."""
    import tomllib
    D = CONFIG_DEFAULTS
    try:
        with open(path, "rb") as f:
            c = tomllib.load(f)
    except FileNotFoundError:
        raise ConfigError(f"no config file at {path} (copy config.example.toml there and fill it in)") from None
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: {e}") from None

    def section(name, keys, required=()):
        return check(c.get(name, {}), name, keys, required)

    def check(sec, name, keys, required=()):
        if not isinstance(sec, dict):
            raise ConfigError(f"{path}: [{name}] must be a table")
        unknown = set(sec) - set(keys)
        missing = [k for k in required if k not in sec]
        if unknown or missing:
            raise ConfigError(f"{path}: [{name}]: " + "; ".join(
                ([f"unknown key(s) {', '.join(sorted(unknown))}"] if unknown else [])
                + ([f"missing {', '.join(missing)}"] if missing else [])))
        return sec

    def num(sec, name, key, default, scale=1, minimum=0):
        """sec[key] in the config's unit (GB, days, MB per minute) times `scale`; `default` is
        already in windarr's unit (bytes, seconds) and returned as is."""
        v = sec.get(key)
        if v is None:
            return default
        if isinstance(v, bool) or not isinstance(v, (int, float)) or v < minimum:
            raise ConfigError(f"{path}: [{name}] {key} must be a number >= {minimum}")
        return v * scale

    def flag(sec, name, key, default):
        v = sec.get(key, default)
        if not isinstance(v, bool):
            raise ConfigError(f"{path}: [{name}] {key} must be true or false")
        return v

    def text(sec, name, key, default=None, as_path=False):
        v = sec.get(key, default)
        if v is not None and (not isinstance(v, str) or not v):
            raise ConfigError(f"{path}: [{name}] {key} must be a non-empty string")
        return os.path.expanduser(v) if as_path and v else v

    def volume(v, where):
        if not isinstance(v, str) or not v.startswith("/"):
            raise ConfigError(f"{path}: {where} must be an absolute path")
        return v.rstrip("/") + "/"

    old = [k for k in MOVED_SECTIONS if k in c]
    if old:
        raise ConfigError(f"{path}: " + "; ".join(f"[{k}] is called [{MOVED_SECTIONS[k]}] now" for k in old))
    unknown = set(c) - {"users", "seerr", "jellyfin", "clients", "notifiers", "shared_volume",
                        "window", "downloads", "prune", "size_estimates"}
    if unknown:
        raise ConfigError(f"{path}: unknown section(s) {', '.join(sorted(unknown))}")
    users = c.get("users")
    if not isinstance(users, dict) or not users:
        raise ConfigError(f"{path}: no [users.<name>] sections: at least one user is needed")
    new_users = {}
    for label, u in users.items():
        if not re.fullmatch(r"[a-z0-9-]+", label):   # (in messages, the state file and --migrate-state)
            raise ConfigError(f"{path}: [users.{label}]: user names are lowercase letters, digits and -")
        sec = check(u, f"users.{label}", ("volume", "folder", "downloads", "jellyfin_user", "seerr_id", "margin_gb",
                                          "cap_gb", "sonarr", "radarr"), ("downloads", "jellyfin_user", "seerr_id"))
        if ("volume" in sec) == ("folder" in sec):
            raise ConfigError(f"{path}: [users.{label}]: " + ("volume or folder, not both" if "volume" in sec else
                              "missing volume (a mounted volume of their own) or folder (any folder)"))
        if isinstance(sec["seerr_id"], bool) or not isinstance(sec["seerr_id"], int):
            raise ConfigError(f"{path}: [users.{label}] seerr_id must be a whole number")
        key = "volume" if "volume" in sec else "folder"
        vol = volume(sec[key], f"[users.{label}] {key}")
        dls = sec["downloads"] if isinstance(sec["downloads"], list) else [sec["downloads"]]
        dls = [volume(x, f"[users.{label}] downloads") for x in dls]
        if not dls or any(not x.startswith(vol) for x in dls):
            raise ConfigError(f"{path}: [users.{label}] downloads: one or more folders in their {key} ({vol}): "
                              f"imports are hardlinks, so downloads and library share it")
        servers = {}
        for app in ("sonarr", "radarr"):    # a server's name in Seerr's settings, or its id there
            v = sec.get(app)
            if v is not None and (isinstance(v, bool) or not isinstance(v, (str, int)) or v == ""):
                raise ConfigError(f"{path}: [users.{label}] {app} must be the name (or id) of a {app.capitalize()} "
                                  f"server in Seerr (Settings > Services)")
            servers[app] = v
        new_users[label] = {"volume": vol, "downloads": tuple(dls),
                            "jellyfin_user": text(sec, f"users.{label}", "jellyfin_user"),
                            "seerr_id": sec["seerr_id"], **servers}
        if key == "folder":
            new_users[label]["mount"] = False   # (a volume must be mounted; a folder keeps its marker: util.space_problem)
        if "margin_gb" in sec:
            new_users[label]["margin"] = num(sec, f"users.{label}", "margin_gb", None, 1e9)
        if "cap_gb" in sec:
            new_users[label]["cap"] = num(sec, f"users.{label}", "cap_gb", None, 1e9, minimum=1)
    vols = [u["volume"] for u in new_users.values()]
    fold = str.casefold if sys.platform == "darwin" else str   # (macOS paths ignore case, Linux's don't)
    for i, a in enumerate(vols):
        if any(j != i and fold(b).startswith(fold(a)) for j, b in enumerate(vols)):
            raise ConfigError(f"{path}: users' volumes and folders can't be the same or contain one another ({a})")
    for key in ("seerr_id", "jellyfin_user"):   # (Jellyfin user names ignore case)
        values = [u[key].casefold() if isinstance(u[key], str) else u[key] for u in new_users.values()]
        if len(set(values)) != len(values):
            raise ConfigError(f"{path}: two users have the same {key}")
    # several users: each has their own Sonarr/Radarr, named here (one user may go with Seerr's defaults)
    bare = [label for label, u in new_users.items() if u["sonarr"] is None and u["radarr"] is None]
    if len(new_users) > 1 and bare:
        if len(bare) == len(new_users):
            raise ConfigError(f"{path}: several users and no sonarr/radarr in [users.<name>]: a config for one shared "
                              f"Sonarr/Radarr (windarr 0.6). Each user needs their own instances now: see "
                              f"{MIGRATION_NOTES}")
        raise ConfigError(f"{path}: [users.{bare[0]}]: missing sonarr and radarr (with several users, each names "
                          f"their own servers in Seerr: one of them at least)")
    seerr = section("seerr", ("url", "settings", "follow_new_seasons"), ("settings",))
    jf = section("jellyfin", ("url",))
    # plugins' settings: [clients.<name>] and [notifiers.<name>]. The built-in ones' (each class's
    # config_keys) are checked and read here; the others go to their plugin, which checks them
    from . import clients, notifiers   # (not at the top: they import this module)
    client_opts, notifier_opts, built = {}, {}, {}
    for group, opts, builtin in (("clients", client_opts, clients.CLIENTS), ("notifiers", notifier_opts, notifiers.BUILTIN)):
        given = c.get(group, {})
        if not isinstance(given, dict) or any(not isinstance(v, dict) for v in given.values()):
            raise ConfigError(f"{path}: [{group}] holds one table per plugin: [{group}.<name>]")
        for name, sec in given.items():
            near = [b for b in builtin if b.casefold() == name.casefold() and b != name]
            if near:
                raise ConfigError(f"{path}: [{group}.{name}]: the built-in one is [{group}.{near[0]}] (letter case "
                                  f"counts)")
            if name in builtin:
                built[name] = check(sec, f"{group}.{name}", builtin[name].config_keys)
            else:
                opts[name] = dict(sec)
    qb, sab, tr, ntfy = (built.get(n, {}) for n in ("QBittorrent", "Sabnzbd", "Transmission", "ntfy"))
    shared = section("shared_volume", ("path", "alert_below_gb", "clear_above_gb"), ("path",) if "shared_volume" in c else ())
    for name, sec in (("QBittorrent", qb), ("Transmission", tr)):
        if ("username" in sec) != ("password" in sec):
            raise ConfigError(f"{path}: [clients.{name}] username and password go together")
    win = section("window", ("ahead", "ahead_hours", "next_season_at", "margin_gb", "future_days", "season_pack_after_days",
                             "whole_season_packs", "whole_season_alert_days", "free_packs_early"))
    dsec = section("downloads", ("block_fakes", "fake_extensions", "stall_hours", "blocked_import_hours"))
    fake_ext = dsec.get("fake_extensions", D["FAKE_EXT"])
    if not isinstance(fake_ext, (list, tuple)) or any(not isinstance(x, str) or not x.strip().lstrip(".")
                                                       for x in fake_ext):
        raise ConfigError(f'{path}: [downloads] fake_extensions must be a list of extensions, e.g. ["exe", "lnk"]')
    fake_ext = tuple(sorted({"." + x.strip().lower().lstrip(".") for x in fake_ext}))
    video = [x for x in fake_ext if x in MEDIA_EXT]
    if video:
        raise ConfigError(f"{path}: [downloads] fake_extensions can't hold a video extension ({', '.join(video)}): "
                          f"every release would be a fake")
    if "ahead" in win and "ahead_hours" in win:
        raise ConfigError(f"{path}: [window] set ahead (episodes) or ahead_hours, not both")
    if num(win, "window", "ahead_hours", 1) <= 0:
        raise ConfigError(f"{path}: [window] ahead_hours must be a number above 0")
    prune = section("prune", ("after_days",))
    sizes = section("size_estimates", ("default_mb_per_min", "profiles"))
    if ntfy.get("url") == "":
        ntfy_url = None                    # url = "": ntfy off (with no other notifier, none of windarr's
                                           # own pushes; notify-on-fail, if it wraps the job, still pushes
                                           # failed runs to its topic)
    else:
        ntfy_url = text(ntfy, "notifiers.ntfy", "url") or os.environ.get("NTFY_URL") or notify_on_fail_url()
    alert = num(shared, "shared_volume", "alert_below_gb", D["LOW_SPACE_ALERT"], 1e9)
    clear = num(shared, "shared_volume", "clear_above_gb", D["LOW_SPACE_CLEAR"], 1e9)
    if shared and clear < alert:
        raise ConfigError(f"{path}: [shared_volume] clear_above_gb must be at least alert_below_gb")
    profiles = sizes.get("profiles", {})
    if not isinstance(profiles, dict) or any(not k.isdigit() or isinstance(v, bool) or not isinstance(v, (int, float))
                                             or v <= 0 for k, v in profiles.items()):
        raise ConfigError(f"{path}: [size_estimates] profiles must map Sonarr quality profile ids to MB per "
                          f"minute (above 0)")

    # everything is checked before anything is set: a refused config changes nothing
    new = {"USERS": new_users,
           "SEERR_URL": text(seerr, "seerr", "url", D["SEERR_URL"]).rstrip("/"),
           "SEERR_SETTINGS": text(seerr, "seerr", "settings", as_path=True),
           "FOLLOW_SEASONS": flag(seerr, "seerr", "follow_new_seasons", D["FOLLOW_SEASONS"]),
           "JELLYFIN_URL": text(jf, "jellyfin", "url", D["JELLYFIN_URL"]).rstrip("/"),
           "QBIT_URL": text(qb, "clients.QBittorrent", "url", D["QBIT_URL"]).rstrip("/"),
           "QBIT_USERNAME": text(qb, "clients.QBittorrent", "username"),
           "QBIT_PASSWORD": text(qb, "clients.QBittorrent", "password"),
           "SAB_INI": text(sab, "clients.Sabnzbd", "config", as_path=True),
           "TRANSMISSION_URL": text(tr, "clients.Transmission", "url", D["TRANSMISSION_URL"]).rstrip("/"),
           "TRANSMISSION_USERNAME": text(tr, "clients.Transmission", "username"),
           "TRANSMISSION_PASSWORD": text(tr, "clients.Transmission", "password"),
           "CLIENT_OPTIONS": client_opts,
           "NOTIFIER_OPTIONS": notifier_opts,
           "NTFY_URL": ntfy_url,
           "SHARED_VOLUME": volume(shared["path"], "[shared_volume] path") if shared else None,
           "LOW_SPACE_ALERT": alert, "LOW_SPACE_CLEAR": clear,
           "MARGIN": num(win, "window", "margin_gb", D["MARGIN"], 1e9),
           "AHEAD": int(num(win, "window", "ahead", 0, minimum=1)) if "ahead" in win else None,
           "AHEAD_HOURS": num(win, "window", "ahead_hours", D["AHEAD_HOURS"]),
           "NEXT_SEASON_AT": int(num(win, "window", "next_season_at", D["NEXT_SEASON_AT"])),
           "FUTURE_DAYS": num(win, "window", "future_days", D["FUTURE_DAYS"]),
           "PACK_AFTER": num(win, "window", "season_pack_after_days", D["PACK_AFTER"], 86400),
           "WHOLE_SEASON_PACKS": flag(win, "window", "whole_season_packs", D["WHOLE_SEASON_PACKS"]),
           "WHOLE_SEASON_ALERT": num(win, "window", "whole_season_alert_days", D["WHOLE_SEASON_ALERT"], 86400),
           "FREE_PACKS_EARLY": flag(win, "window", "free_packs_early", D["FREE_PACKS_EARLY"]),
           "BLOCK_FAKES": flag(dsec, "downloads", "block_fakes", D["BLOCK_FAKES"]),
           "FAKE_EXT": fake_ext,
           "STALL": num(dsec, "downloads", "stall_hours", D["STALL"], 3600),
           "BLOCKED": num(dsec, "downloads", "blocked_import_hours", D["BLOCKED"], 3600),
           "PRUNE_AFTER": num(prune, "prune", "after_days", D["PRUNE_AFTER"], 86400),
           "EST_PER_MIN": {int(k): v * 1e6 for k, v in profiles.items()},
           "EST_PER_MIN_DEFAULT": num(sizes, "size_estimates", "default_mb_per_min", D["EST_PER_MIN_DEFAULT"], 1e6,
                                      minimum=0.001)}
    globals().update(new)


def notify_on_fail_url():
    """The ntfy topic URL in notify-on-fail's config (NTFY_URL=...), so it can live in one place."""
    path = os.environ.get("NOTIFY_ON_FAIL_CONFIG") or os.path.join(HOME, ".config/notify-on-fail/config")
    try:
        with open(path) as f:
            urls = [line.strip()[len("NTFY_URL="):] for line in f if line.startswith("NTFY_URL=")]
    except OSError:
        return None
    return urls[-1] if urls and urls[-1] else None

"""The state file: what windarr remembers between runs."""

import json
import os
import time
from . import settings

STATE_PATH = os.path.join(settings.HOME, ".local/state/windarr/state.json")


LOST = None    # (where an unreadable state file was moved, why): set by load_state, said by main()


def load_state(dry=False):
    """The state, None without one. One that can't be read (cut short by a power cut, say) is
    moved aside (LOST: (where, why)), and windarr starts afresh rather than failing every run. A
    dry run leaves it where it is (LOST: (None, why)): the next real run deals with it."""
    global LOST
    try:
        with open(STATE_PATH) as f:
            st = json.load(f)
        if not isinstance(st, dict):
            raise ValueError("not a JSON object")
        return st
    except FileNotFoundError:
        return None
    except (ValueError, UnicodeDecodeError) as e:
        why = f"{type(e).__name__}: {str(e)[:100]}"
        if dry:
            LOST = (None, why)
            return None
        aside = f"{STATE_PATH}.unreadable-{int(time.time())}"
        os.replace(STATE_PATH, aside)
        LOST = (aside, why)
        return None


def backup(st, suffix=".before-migrate"):
    """A copy of the state as it is, next to the state file (<state><suffix>, a number added when
    that's taken), before a manual command changes it. Returns where."""
    dest, n = STATE_PATH + suffix, 1
    while os.path.exists(dest):
        dest, n = f"{STATE_PATH}{suffix}.{n}", n + 1
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    tmp = dest + ".tmp"                # (written whole, then put in place: a stop leaves no empty copy)
    with open(tmp, "w") as f:
        json.dump(st, f, indent=1, sort_keys=True)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, dest)
    return dest


def save_state(st):
    """Written to a temp file, flushed to disk, then put in place: a crash leaves the old or new one."""
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f, indent=1, sort_keys=True)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, STATE_PATH)
    try:
        fd = os.open(os.path.dirname(STATE_PATH), os.O_RDONLY)
        try:
            os.fsync(fd)               # (the rename itself)
        finally:
            os.close(fd)
    except OSError:
        pass


# what's kept per user (st["users"][<name>]): records keyed by their own Sonarr's/Radarr's ids, or
# about their own instances' downloads and history. Ids of two instances can be the same number, so
# these never mix. Everything else is global (the setup check, the fingerprint, outages, Jellyfin
# ids and played files, the shared volume's alert, lookup failures, the misplaced and stuck re-grab
# pushes, which go by download id, the torrent client's progress clocks and "stuck" push: one
# client for everyone, and the pushes about Seerr requests, by request id: misrouted_seen,
# route_pushed)
USER_KEYS = ("deferred", "paused_upgrades", "searched", "season_searched", "packs", "whole_seasons",
             "whole_migrated", "dropped", "forgiven", "following", "movie_lookup", "movie_searched",
             "movie_reserved", "prune_seen", "requests_done", "baseline_done", "ghosts", "ghosts_done",
             "deleted_since", "deleted_done", "blocked_since", "blocked_pushed", "fakes", "fakes_checked",
             "fakes_alerted", "linked_seen", "rescanned", "resumed",
             "warned", "manual_import", "regrab_pinged", "folder_markers", "stuck_leftovers")
DROPPED_KEYS = ("shared_seen", "mon_movies")   # (0.6's records of whose a shared title was: gone)


def user_state(st, label):
    """User `label`'s part of the state: what windarr remembers about their own instances (USER_KEYS)."""
    return st.setdefault("users", {}).setdefault(label, {})


def legacy_keys(st):
    """The per-user records a 0.6 state file holds at its top level (one shared Sonarr/Radarr): with
    several users, a run refuses to start until --migrate-state gives them to the user who keeps
    those instances; with one, a run gives them to that user by itself (cli.state_problems)."""
    return sorted(k for k in USER_KEYS if k in st)


def migrate(st, label, users):
    """--migrate-state USER: give the top-level per-user records (legacy_keys) to `label`, the user
    who keeps the old instances (their ids are theirs). Others' entries in them go: a show dropped or
    followed for another user (their titles leave these instances), stuck leftovers in another
    user's folders, folder markers of another user's space (each goes to its user). 0.6's records of
    shared titles are dropped, and so are its marks of titles logged as stored elsewhere (warned:
    they'd keep those titles from being pushed). The moved follows and drops lose 0.6's "user" field
    (a record in a user's state is theirs). Refuses (ValueError) to overwrite a record the user
    already has.
    Returns (what moved, what was dropped), for the log."""
    keys = legacy_keys(st)
    mine = user_state(st, label)
    both = [k for k in keys if k in mine and k not in ("folder_markers", "stuck_leftovers", "warned")]
    if both:
        raise ValueError(f"{label} already has {', '.join(both)} in the state: not overwritten")
    for k in keys:
        v = st.pop(k)
        if k == "warned":              # (0.6's "stored elsewhere" log marks: a push now, stray_titles)
            continue
        if k in ("dropped", "following") and isinstance(v, dict):
            v = {sid: ({f: y for f, y in x.items() if f != "user"} if isinstance(x, dict) else x)
                 for sid, x in v.items() if not isinstance(x, dict) or x.get("user") in (None, label)}
        if k == "folder_markers":      # (each to the user whose space it is)
            for vol in v or []:
                who = next((u for u, cfg in users.items() if cfg["volume"] == vol), None)
                if who is not None and vol not in user_state(st, who).setdefault(k, []):
                    user_state(st, who)[k].append(vol)
            continue
        if k == "stuck_leftovers":     # ({user: {path: why}}: each user's {path: why} to them)
            for who, x in (v or {}).items():
                if who in users and isinstance(x, dict):
                    user_state(st, who).setdefault(k, {}).update(x)
            continue
        mine[k] = v
    for k in DROPPED_KEYS:
        st.pop(k, None)
    st.pop("fp", None)                 # (the next run is a full one)
    return [k for k in keys if k != "warned"], [k for k in keys if k == "warned"]

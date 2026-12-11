"""Small helpers every part of windarr uses: logging, pushes, the API client, paths and users."""

import errno
import http.client
import json
import os
import shutil
import stat
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from importlib import metadata
from datetime import datetime, timezone
from . import settings


class Outage(Exception):
    pass


class ApiError(RuntimeError):
    """An app or download client answered with an error (an HTTP error, a failed RPC): a RuntimeError,
    so everything that handles those still does; told apart from a bug where that matters."""


class SetupProblem(Exception):
    """A setting in another app windarr relies on is wrong (check_setup): the run stops before
    changing anything. main() logs the problems (no traceback) and alerts once per distinct set."""
    def __init__(self, problems):
        super().__init__("\n".join(f"- {m}" for m in problems.values()))
        self.sig = "setup: " + ", ".join(sorted(problems))


def log(msg, dry=False):
    print(f"{datetime.now():%Y-%m-%d %H:%M:%S} {'[dry-run] ' if dry else ''}{msg}", flush=True)


def nfc(path):
    return unicodedata.normalize("NFC", path or "")


def parse_ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")) if s else None


class Api:
    def __init__(self, name, base, headers):
        self.name, self.base, self.headers = name, base.rstrip("/"), headers

    def call(self, method, path, params=None, body=None, form=None, timeout=30):
        url = self.base + path + ("?" + urllib.parse.urlencode(params) if params else "")
        headers = dict(self.headers)
        data = None
        if form is not None:
            data = urllib.parse.urlencode(form).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        elif body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
        except urllib.error.HTTPError as e:
            raise ApiError(f"{self.name} {method} {path}: HTTP {e.code} {error_body(e)!r}")
        except (OSError, http.client.HTTPException) as e:  # refused, timeouts, an answer cut off (a restart)
            raise Outage(f"{self.name} unreachable: {type(e).__name__}: {e}")
        return answer_json(self.name, raw)

    def get(self, path, timeout=30, **params):
        return self.call("GET", path, params or None, timeout=timeout)


def error_body(e):
    """The start of an HTTP error's body (b"" when it can't be read)."""
    try:
        return e.read()[:300]
    except (OSError, http.client.HTTPException):
        return b""


def answer_json(name, raw):
    """An answer's JSON (None when empty); one that isn't JSON (cut off, a proxy's page while the
    app restarts) counts as the app not answering: an outage, alerted only if it lasts."""
    if not raw.strip():
        return None
    try:
        return json.loads(raw)
    except ValueError:
        raise Outage(f"{name} answered with something that isn't JSON: {raw[:80]!r}") from None


def has_files(it, is_tv):
    """Anything of this show/movie on disk (per Sonarr/Radarr)?"""
    return (it.get("statistics") or {}).get("episodeFileCount") if is_tv else it.get("hasFile")


def kept_ids(st):
    """Episodes we unmonitored but still count as wanted: deferred, or upgrades paused."""
    return set(st.get("deferred", [])) | set(st.get("paused_upgrades", []))


def requester(r):
    """Seerr request -> user label, by Seerr user id (display names can be changed by the users
    themselves). A Seerr user windarr doesn't know counts as the owner of the folder Seerr
    stored with the request (None if that's on no user's volume, or there's none)."""
    uid = (r.get("requestedBy") or {}).get("id")
    return next((label for label, cfg in settings.USERS.items() if cfg["seerr_id"] == uid), None) \
        or owner_of(r.get("rootFolder"))


def client_fields(client):
    """A Sonarr/Radarr download client entry's settings (its "fields" list) as a dict."""
    return {x.get("name"): x.get("value") for x in client.get("fields") or []}


def client_at(url, client):
    """Is Sonarr/Radarr's download client entry `client` the one at `url` (same host, port and
    path; localhost, 127.0.0.1 and ::1 are one)? An entry without a host can't tell: taken as it."""
    f = client_fields(client)
    if not f.get("host"):
        return True
    me = urllib.parse.urlsplit(url)
    local = ("localhost", "127.0.0.1", "::1")

    def host(h):
        return "localhost" if (h or "").lower() in local else (h or "").lower()
    port = me.port or (443 if me.scheme == "https" else 80)
    return host(f.get("host")) == host(me.hostname) and str(f.get("port")) == str(port) \
        and (f.get("urlBase") or "").strip("/") == me.path.strip("/")


def in_folders(path, folders):
    """Is `path` inside one of `folders` (config paths, ending in /)?"""
    p = (path or "").rstrip("/") + "/"
    return any(p.startswith(f) for f in folders)


def owner_of(path):
    """The user whose space (volume or folder) `path` is in, else None."""
    for label, cfg in settings.USERS.items():
        if (path or "").startswith(cfg["volume"]):
            return label
    return None


def ep_label(eps):
    """[(season, episode)] -> 'S1E1, S1E4-6, S2E1'"""
    out, run = [], []
    for s, e in sorted(eps):
        if run and s == run[-1][0] and e == run[-1][1] + 1:
            run.append((s, e))
            continue
        if run:
            out.append(run)
        run = [(s, e)]
    if run:
        out.append(run)
    return ", ".join(f"S{r[0][0]}E{r[0][1]}" + (f"-{r[-1][1]}" if len(r) > 1 else "") for r in out)


def utc_iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def paged(api, path, **params):
    """All results of a paged Seerr list endpoint."""
    out = []
    while True:
        page = api.get(path, take=500, skip=len(out), **params)
        out += page["results"]
        if not page["results"] or len(out) >= page["pageInfo"]["results"]:
            return out


NOTIFIERS = []                 # the notifiers set up (main() builds them from the config: notifiers.build)
PUSHES_ON = False              # whether the config sets a notifier up (one that's broken too): main()
UNSENT = []                    # (title, body) of this run's pushes no notifier got, while PUSHES_ON


def notify(title, body, urgent=False):
    """Push to every notifier that's set up (NOTIFIERS); True when one of them got it. With pushes
    on (PUSHES_ON), one none got (every one failed or is broken) goes into UNSENT: main() then prints
    it last and exits 1, so notify-on-fail (if it wraps the job) pushes it. With no notifier set up
    at all, pushes are off: only the log. urgent: an error, a setup problem or an outage (ntfy:
    priority 4)."""
    sent = False
    for n in NOTIFIERS:
        try:
            n.send(title, body, urgent=urgent)
            sent = True
        except Exception as e:
            log(f"({n.name} push failed: {e})")
    if not sent and PUSHES_ON:
        UNSENT.append((title, body))
    return sent


def report_once(st, key, problems, title, what, dry):
    """Logs and pushes each of `problems` ({name: why}: plugins that can't be used) once: remembered
    in st[key] until it's gone or changes. windarr goes on without them."""
    seen = st.get(key) or {}
    for name, why in sorted(problems.items()):
        if seen.get(name) != why:
            log(f"{what} {name}: {why} (windarr goes on without it)", dry)
            if not dry:
                notify(title, f"{name}: {why}")
    if problems:
        st[key] = dict(problems)
    else:
        st.pop(key, None)


def missing_plugins(options, classes, problems, section, what):
    """Adds to `problems` the config's [<section>.<name>] sections (`options`) no installed plugin
    (`classes`) is for."""
    for name in options:
        if name not in classes and name not in problems and "?" not in problems:   # ("?": none could be listed)
            problems[name] = (f"the config has [{section}.{name}], but no installed {what} is called {name} "
                              f"(installed: {', '.join(sorted(classes))})")


def load_plugins(group, builtin, problem, only=None):
    """The classes `builtin` ({name: class}) plus the ones installed packages add through the entry
    point group `group` (a built-in's name stays built-in; `only`: just these names are loaded).
    `problem(cls)` says why a class can't be used (None: it can). Returns (classes, problems);
    problems maps a name to why it was left out ("?": the installed ones couldn't be listed)."""
    found, problems = dict(builtin), {}
    try:
        eps = list(metadata.entry_points(group=group))
    except Exception as e:             # (a broken installed distribution's metadata)
        return found, {"?": f"the installed plugins can't be listed: {type(e).__name__}: {e}"}
    for ep in eps:
        if ep.name in found or ep.name in problems or (only is not None and ep.name not in only):
            continue
        try:
            cls = ep.load()
        except Exception as e:
            problems[ep.name] = f"{ep.value} can't be loaded: {type(e).__name__}: {e}"
            continue
        why = problem(cls)
        if why:
            problems[ep.name] = f"{ep.value} {why}"
            continue
        found[ep.name] = cls
    return found, problems


def space_there(vol, mount=True):
    """Is a user's volume mounted (mount) or folder there (it holds its marker file)?"""
    path = vol.rstrip("/") or "/"
    return os.path.ismount(path) if mount else os.path.isfile(os.path.join(path, settings.FOLDER_MARKER))


def space_problem(cfg, st, roots, dry=False):
    """Why a user's volume or folder isn't there (None: it is), so that what's missing in it would
    not really be gone: on a drive that isn't mounted every show would look deleted, and dropped.
    A volume must be mounted. A folder gets a marker file (settings.FOLDER_MARKER) the first time,
    made once the Sonarr/Radarr root folders in it (`roots`) exist, and remembered in
    st["folder_markers"]; from then on it must still be there. (With its drive unplugged, a download
    client may make the download folders again on the system disk, but nothing makes the
    library's root folders, or the marker.) A dry run doesn't make it."""
    vol = cfg["volume"]
    mount = cfg.get("mount", True)
    if not mount:
        try:
            os.listdir(vol)
        except PermissionError:
            return None               # (there, but unreadable: window() reports that)
        except OSError:
            pass                      # (missing: below)
    if space_there(vol, mount):
        if not mount and vol not in st.get("folder_markers", []):
            st.setdefault("folder_markers", []).append(vol)   # (seen again, e.g. after the state was reset)
        return None
    if mount:
        return f"{vol} is not mounted"
    marker = os.path.join(vol.rstrip("/") or "/", settings.FOLDER_MARKER)
    if vol in st.get("folder_markers", []):
        return (f"{marker} is gone: is the drive mounted? (If {vol} is the right folder, put the file "
                f"back: touch '{marker}')")
    if not os.path.isdir(vol):
        return f"{vol} is missing (is the drive mounted?)"
    if not roots:
        return f"no Sonarr/Radarr root folder in {vol} (Settings > Media Management > Root Folders)"
    missing = [r for r in roots if not os.path.isdir(r)]
    if missing:
        return (f"{', '.join(missing)} missing: windarr starts on {vol} once its Sonarr/Radarr root folders "
                f"exist (is the drive mounted?)")
    if not dry:
        try:
            open(marker, "x").close()
        except FileExistsError:
            pass
        except OSError as e:
            return (f"can't make {marker} ({e.strerror}): windarr marks the folder so it can tell when it's "
                    f"gone. Let it write there, or make the file yourself: touch '{marker}'")
        st.setdefault("folder_markers", []).append(vol)
        log(f"(made {marker}: windarr leaves {vol} alone if it's ever gone)")
    return None


SYSTEM_FOLDERS = {".Trashes", ".Spotlight-V100", ".fseventsd", ".DocumentRevisions-V100", ".TemporaryItems",
                  "lost+found"}   # (folder_bytes: unreadable for a job, not anyone's media)


def folder_bytes(path):
    """Disk use of a folder, every file counted once however many hardlinks it has (an imported
    download and its library copy are the same bytes). Everything under it counts, a filesystem
    mounted in it too (a btrfs subvolume is one: leaving those out would let the cap be passed
    unseen). Files vanishing meanwhile are skipped, and so are the system folders a job may not
    read (SYSTEM_FOLDERS: a volume's .Trashes or .Spotlight-V100, lost+found); any other
    unreadable folder raises (its files would go uncounted)."""
    def fail(e):
        if isinstance(e, FileNotFoundError):
            return
        if isinstance(e, PermissionError) and os.path.basename(e.filename or "") in SYSTEM_FOLDERS:
            return
        raise e
    seen, total = set(), 0
    for root, _, files in os.walk(path, onerror=fail):
        for f in files:
            try:
                st = os.lstat(os.path.join(root, f))
            except FileNotFoundError:
                continue
            if st.st_nlink > 1:
                if (st.st_dev, st.st_ino) in seen:
                    continue
                seen.add((st.st_dev, st.st_ino))
            total += st.st_blocks * 512
    return total


JUNK_FILES = (".DS_Store",)        # (and "._*": macOS metadata, not content)


def junk(name):
    return name in JUNK_FILES or name.startswith("._")


def tree_state(path, stop_at_content=False):
    """(newest mtime anywhere in `path`, whether it holds content: a file other than macOS's
    metadata files, or a link), without following links. (None, True) when any of it can't be
    read (a part vanishing meanwhile isn't that: it's skipped). stop_at_content: stop walking at
    the first content (its newest mtime is then partial)."""
    try:
        top = os.lstat(path)
    except OSError:
        return None, True
    if not stat.S_ISDIR(top.st_mode):
        return top.st_mtime, True
    newest, content, bad = top.st_mtime, False, []

    def fail(e):
        if not isinstance(e, FileNotFoundError):
            bad.append(e)
    for root, dirs, fs in os.walk(path, onerror=fail):
        for names, are_files in ((dirs, False), (fs, True)):
            for n in names:
                try:
                    st = os.lstat(os.path.join(root, n))
                except FileNotFoundError:
                    continue
                except OSError:
                    return None, True
                newest = max(newest, st.st_mtime)
                if stat.S_ISLNK(st.st_mode) or (are_files and not junk(n)):
                    content = True
                    if stop_at_content:
                        return newest, True
    return (None, True) if bad else (newest, content)


def remove_empty_tree(path):
    """Remove a folder holding nothing but folders and macOS metadata files, bottom up with rmdir,
    which refuses a folder something was written into meanwhile. Returns True once it's gone, False
    when there's something in it (a file, a link) or it isn't a plain folder; raises OSError when
    it can't be removed (permissions, a read-only disk)."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return True
    if not stat.S_ISDIR(st.st_mode):
        return False                   # (a link, or a file: not what was judged empty)

    def fail(e):
        raise e
    try:
        for root, dirs, fs in os.walk(path, topdown=False, onerror=fail):
            for f in fs:
                if not junk(f):
                    return False
                os.remove(os.path.join(root, f))
            for n in dirs:
                p = os.path.join(root, n)
                if os.path.islink(p):
                    return False
                os.rmdir(p)
        os.rmdir(path)
    except FileNotFoundError:
        return not os.path.lexists(path)
    except OSError as e:
        if e.errno in (errno.ENOTEMPTY, errno.EEXIST):
            return False               # (written into meanwhile)
        raise
    return True


def remove_whole(path):
    """Remove a file, a link (not what it points to) or a whole folder. Returns True; raises OSError
    when it can't."""
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path)
    else:
        os.remove(path)
    return True


def tree_bytes(path):
    """Disk use of a file or folder, counting only single-link files (hardlinked ones are in the
    library already). Files vanishing meanwhile are skipped; unreadable folders raise."""
    def fail(e):
        if not isinstance(e, FileNotFoundError):
            raise e
    if os.path.isdir(path):
        paths = (os.path.join(r, f) for r, _, fs in os.walk(path, onerror=fail) for f in fs)
    else:
        paths = [path]
    total = 0
    for p in paths:
        try:
            st = os.lstat(p)
        except FileNotFoundError:
            continue
        if st.st_nlink == 1:
            total += st.st_blocks * 512
    return total

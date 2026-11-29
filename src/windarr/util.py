"""Small helpers every part of windarr uses: logging, pushes, the API client, paths and users."""

import json
import os
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from . import settings


class Outage(Exception):
    pass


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
            raise RuntimeError(f"{self.name} {method} {path}: HTTP {e.code} {e.read()[:300]!r}")
        except OSError as e:  # connection refused, timeouts, ...
            raise Outage(f"{self.name} unreachable: {e}")
        return json.loads(raw) if raw.strip() else None

    def get(self, path, timeout=30, **params):
        return self.call("GET", path, params or None, timeout=timeout)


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


def in_folders(path, folders):
    """Is `path` inside one of `folders` (config paths, ending in /)?"""
    p = (path or "").rstrip("/") + "/"
    return any(p.startswith(f) for f in folders)


def owner_of(path):
    """The user whose volume `path` is on, else None."""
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


def notify(title, body):
    """Push to NTFY_URL: [ntfy] url in the config, else $NTFY_URL or notify-on-fail's topic; with
    none (or url = "") it's only in the log. (Header values must be ASCII: a non-ASCII title is sent
    in the body's first line instead.)"""
    if not settings.NTFY_URL:
        return
    try:
        if not title.isascii():
            title, body = "windarr", f"{title}\n{body}"
        req = urllib.request.Request(settings.NTFY_URL, data=body.encode(), headers={"Title": title, "Tags": "windarr"})
        urllib.request.urlopen(req, timeout=20).read()
    except Exception as e:
        log(f"(ntfy push failed: {e})")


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

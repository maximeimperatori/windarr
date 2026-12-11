"""The SABnzbd adapter (the usenet extras). See clients/__init__.py."""

import json
import os
import ssl
import time
import urllib.parse
import urllib.request
from .. import settings, util


class SABnzbd:
    """The usenet extras: removing what it leaves behind (failed jobs' _FAILED_ folders, empty
    _UNPACK_ folders while it's idle) from the users' download folders (cleanup_downloads); plus a setup check of its category folders, read from
    sabnzbd.ini ([clients.Sabnzbd] config: Sonarr/Radarr hide its API key)."""
    kind, name = "usenet", "SABnzbd"
    config_keys = ("config",)          # [clients.Sabnzbd] (read into settings.SAB_INI)

    def __init__(self):
        self.dirs, self.read = None, False

    @classmethod
    def create(cls, options):
        return cls()                   # (its settings: [clients.Sabnzbd] config, settings.SAB_INI)

    def begin_check(self):
        self.dirs, self.read = None, False

    def covers(self, client):
        return True                    # (reads SABnzbd's config file, not a server)

    def check(self, label, cfg, cat, problems):
        if not self.read:
            self.dirs, self.read = sab_category_dirs(), True
        if self.dirs is None:
            return                     # (not configured, or unreadable: check_setup says so once)
        where = self.dirs.get(cat.lower(), "")
        if not util.in_folders(where, cfg["downloads"]):
            problems[f"sab:{cat}"] = (f"SABnzbd category '{cat}' saves to "
                                      f"{where or 'no folder (not set up in SABnzbd)'}: not in {label}'s download folders")

    def leftovers(self, folders):
        """Failed jobs' _FAILED_ folders in `folders`, or one level down (e.g. Downloads/complete),
        once FAILED_AGE old (their newest change anywhere in them; one that can't be read all the
        way down by its top's age, so removing it fails and is pushed). And _UNPACK_ folders as
        old with no file in them (Finder's .DS_Store and ._* aside), which SABnzbd leaves behind
        now and then (a job with nothing to unpack and a very long name), but only while SABnzbd
        is idle (sab_idle): it reuses an existing _UNPACK_ folder for a job of the same name, and
        a job must download before it's unpacked, so none can start using one while it goes.
        Links are left alone."""
        def entries(folder):
            try:
                return os.listdir(folder)
            except OSError:
                return []                  # gone, or unreadable (e.g. a volume's system folders)
        places = []
        for top in folders:
            places.append(top.rstrip("/"))
            places += [os.path.join(top, x) for x in entries(top) if not x.startswith((".", "_FAILED_", "_UNPACK_"))
                       and os.path.isdir(os.path.join(top, x))]
        found, idle = [], None
        for c in dict.fromkeys(os.path.realpath(x) for x in places):   # (each folder once)
            for n in entries(c):
                path = os.path.join(c, n)
                unpack = n.startswith("_UNPACK_")
                if not (unpack or n.startswith("_FAILED_")) or os.path.islink(path):
                    continue
                try:                       # (young at the top: young, no walk needed)
                    if time.time() - os.lstat(path).st_mtime <= settings.FAILED_AGE:
                        continue
                except OSError:
                    continue
                if unpack:
                    if not os.path.isdir(path):
                        continue
                    newest, content = util.tree_state(path, stop_at_content=True)
                    if newest is None or content or time.time() - newest <= settings.FAILED_AGE:
                        continue           # (unreadable, holds something, or changed lately)
                    if idle is None:
                        idle = sab_idle()
                    if not idle:
                        continue           # (busy, or can't be asked: next run)
                else:
                    newest, _ = util.tree_state(path)
                    if newest is not None and time.time() - newest <= settings.FAILED_AGE:
                        continue
                found.append(path)
        return found

    def remove(self, path):
        """Remove one leftover: an _UNPACK_ folder only while SABnzbd is still idle (asked again
        right before, so only the moment between the answer and the rmdir remains) and folder by
        folder (util.remove_empty_tree: anything in it now leaves it be), a _FAILED_ one whole.
        Returns whether it's gone (False: not now); raises OSError when it can't be removed."""
        if os.path.basename(path).startswith("_UNPACK_"):
            return sab_idle() and util.remove_empty_tree(path)
        return util.remove_whole(path)


def sab_misc():
    """sabnzbd.ini's [misc] settings ({key: value}); None when it can't be read."""
    if not settings.SAB_INI:
        return None
    try:
        with open(settings.SAB_INI) as f:
            lines = f.read().splitlines()
    except OSError:
        return None
    out, section = {}, None
    for line in lines:
        s = line.strip()
        if s.startswith("[") and not s.startswith("[["):
            section = s.strip("[]")
        elif section == "misc" and "=" in s:
            k, v = (x.strip() for x in s.split("=", 1))
            out[k] = v.strip('"')
    return out


def sab_idle():
    """Is SABnzbd idle: nothing in its queue (Direct Unpack works on downloading jobs), nothing
    being verified, repaired or unpacked? Asked through its API on this machine (address and key
    from sabnzbd.ini; https when it serves only that, its own certificate accepted). False when it
    can't be asked, or an answer lacks either count."""
    misc = sab_misc() or {}
    key, port = misc.get("api_key"), misc.get("port")
    if not key or not port:
        return False
    host = misc.get("host") or "127.0.0.1"
    host = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
    host = f"[{host}]" if ":" in host else host
    https = misc.get("enable_https") == "1" and not misc.get("https_port")   # (else plain http on port)
    base = f"{'https' if https else 'http'}://{host}:{port}{(misc.get('url_base') or '').rstrip('/')}/api"
    ctx = ssl._create_unverified_context() if https else None
    try:
        def ask(mode):
            q = urllib.parse.urlencode({"mode": mode, "output": "json", "limit": 1, "apikey": key})
            with urllib.request.urlopen(f"{base}?{q}", timeout=10, context=ctx) as r:
                return json.load(r)
        queue, hist = ask("queue")["queue"], ask("history")["history"]
        return int(queue["noofslots_total"]) == 0 and int(hist["ppslots"]) == 0
    except Exception:
        return False


def sab_category_dirs():
    """SABnzbd's category folders ({lowercased name: absolute dir}) from its config file: Sonarr/Radarr
    hide its API key. A category without a folder uses complete_dir, a relative one lies under it (as
    SABnzbd does). None when it can't be read (launchd jobs may be kept out of other apps' folders)."""
    if not settings.SAB_INI:
        return None
    try:
        with open(settings.SAB_INI) as f:
            lines = f.read().splitlines()
    except OSError:
        return None
    raw, complete, section, cat = {}, "", None, None
    for line in lines:
        s = line.strip()
        if s.startswith("[[") and section == "categories":
            cat = s.strip("[]").lower()
        elif s.startswith("[") and not s.startswith("[["):
            section, cat = s.strip("[]"), None
        elif "=" in s:
            k, v = (x.strip() for x in s.split("=", 1))
            v = v.strip('"')
            if section == "misc" and k == "complete_dir":
                complete = v
            elif section == "categories" and cat and k == "dir":
                raw[cat] = v
    # (relative folders: SABnzbd resolves them against the home folder, and ~ as usual)
    complete = os.path.expanduser(complete)
    if complete and not os.path.isabs(complete):
        complete = os.path.join(settings.HOME, complete)
    return {c: (os.path.expanduser(v) if os.path.isabs(os.path.expanduser(v)) else os.path.join(complete, v))
            if v else complete for c, v in raw.items()}

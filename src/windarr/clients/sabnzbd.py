"""The SABnzbd adapter (the usenet extras). See clients/__init__.py."""

import os
import time
from .. import settings, util


class SABnzbd:
    """The usenet extras: removing failed jobs' leftovers (its _FAILED_ folders) from the users'
    download folders (cleanup_downloads); plus a setup check of its category folders, read from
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
        """Failed jobs' _FAILED_ folders older than FAILED_AGE in `folders`, or one level down (e.g.
        Downloads/complete), and _UNPACK_ folders as old with no file in them: SABnzbd leaves an
        empty one behind now and then (a job with nothing to unpack and a very long name). One
        still unpacking holds files, or is younger."""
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
        found = []
        for c in dict.fromkeys(os.path.realpath(x) for x in places):   # (each folder once)
            for n in entries(c):
                path = os.path.join(c, n)
                if n.startswith(("_FAILED_", "_UNPACK_")):
                    try:
                        if time.time() - os.lstat(path).st_mtime <= settings.FAILED_AGE:
                            continue
                    except OSError:
                        continue
                    if n.startswith("_UNPACK_") and (not os.path.isdir(path) or os.path.islink(path)
                                                     or any(fs for _, _, fs in os.walk(path))):
                        continue           # (files in it: unpacking, or not ours to judge)
                    found.append(path)
        return found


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
    return {c: v if os.path.isabs(v) else os.path.join(complete, v) if v else complete for c, v in raw.items()}

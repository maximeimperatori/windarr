"""The SABnzbd adapter (the usenet extras). See clients/__init__.py."""

import os
import time
from .. import settings, util


class SABnzbd:
    """The usenet extras: removing what it leaves behind (failed jobs' _FAILED_ folders, empty
    _UNPACK_ folders) from the users' download folders (cleanup_downloads); plus a setup check of its category folders, read from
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
        and _UNPACK_ folders with no file in them (Finder's .DS_Store and ._* aside): SABnzbd
        leaves an empty one behind now and then (a job with nothing to unpack and a very long
        name). Each must be FAILED_AGE old, judged by the newest change anywhere in it. Links, and
        folders that can't be read all the way down, are left alone. (windarr removes an empty
        one folder by folder, util.remove_empty_tree, so one SABnzbd starts using meanwhile stays.)"""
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
                if not n.startswith(("_FAILED_", "_UNPACK_")) or os.path.islink(path):
                    continue
                try:                       # (young at the top: young, no walk needed)
                    if time.time() - os.lstat(path).st_mtime <= settings.FAILED_AGE:
                        continue
                except OSError:
                    continue
                newest, files = util.tree_state(path)
                if newest is None or time.time() - newest <= settings.FAILED_AGE:
                    continue               # (unreadable somewhere, or changed lately)
                if n.startswith("_UNPACK_") and (not os.path.isdir(path) or files):
                    continue               # (files in it: unpacking, or not ours to judge)
                found.append(path)
        return found


    def remove(self, path):
        """Remove one leftover: an _UNPACK_ folder only folder by folder (util.remove_empty_tree), so
        one SABnzbd started using since leftovers() looked stays; a _FAILED_ one whole. Returns
        whether it's gone (False: not now); raises OSError when it can't be removed."""
        if os.path.basename(path).startswith("_UNPACK_"):
            return util.remove_empty_tree(path)
        return util.remove_whole(path)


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

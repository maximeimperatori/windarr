"""The qBittorrent adapter (the torrent extras). See clients/__init__.py."""

import os
import urllib.error
import urllib.parse
import urllib.request
from .. import settings, util


class QBittorrent:
    """The torrent extras: removing seeding copies once the library copy is gone and downloads
    that were never imported (cleanup_downloads), re-grabs Sonarr never imports ("ghosts":
    add_ghost_downloads), resuming torrents stuck after a full disk (resume_errored), exact
    in-flight bytes (inflight_bytes); plus a setup check of its category folders.
    Another torrent client's adapter has the same methods and gives torrents in the same shape:
    qBittorrent's /torrents/info fields (hash, name, category, state, progress, content_path,
    save_path, download_path, completion_on, added_on, size, amount_left), its states ("error",
    and UNSETTLED for ones that can't be judged now), and files as /torrents/files (name relative
    to save_path, size, priority: 0 = not downloaded)."""
    kind, name = "torrent", "qBittorrent"
    config_keys = ("url",)             # [clients.QBittorrent] (read into settings.QBIT_URL)
    partial_suffix = ".!qB"            # what it appends to unfinished files (when set to)

    def __init__(self, api, url=None):
        self.api, self.url, self.read = api, url or settings.QBIT_URL, None

    @classmethod
    def create(cls, options):         # (its settings: [clients.QBittorrent] url, settings.QBIT_URL)
        return cls(util.Api("qBittorrent", f"{settings.QBIT_URL}/api/v2", {}), settings.QBIT_URL)   # (localhost auth bypass)

    def begin_check(self):
        self.read = None               # (read again by every setup check)

    def covers(self, client):
        """Is Sonarr/Radarr's client entry `client` this qBittorrent (same host, port and path)?
        A second instance elsewhere isn't: the adapter can't see its torrents."""
        f = util.client_fields(client)
        if not f.get("host"):
            return True                # (can't tell: taken as this one)
        me = urllib.parse.urlsplit(self.url)
        local = ("localhost", "127.0.0.1", "::1")
        host = lambda h: "localhost" if (h or "").lower() in local else (h or "").lower()
        port = me.port or (443 if me.scheme == "https" else 80)
        return host(f.get("host")) == host(me.hostname) and str(f.get("port")) == str(port) \
            and (f.get("urlBase") or "").strip("/") == me.path.strip("/")

    def torrents(self):
        return self.api.get("/torrents/info")

    def files(self, h):
        return self.api.get("/torrents/files", hash=h)

    def delete(self, hashes):
        """Remove torrents, with their files."""
        self.api.call("POST", "/torrents/delete", form={"hashes": "|".join(h.lower() for h in hashes),
                                                        "deleteFiles": "true"})

    def resume(self, h):
        try:
            self.api.call("POST", "/torrents/start", form={"hashes": h.lower()})
        except RuntimeError as e:
            if "HTTP 404" not in str(e):
                raise
            self.api.call("POST", "/torrents/resume", form={"hashes": h.lower()})   # (qBittorrent 4)

    def check(self, label, cfg, cat, problems):
        """Setup check: category `cat` (what Sonarr/Radarr's client for `label` uses) saves into
        their download folders, finished and unfinished; and category folders are used at all."""
        if self.read is None:
            prefs, cats = self.api.get("/app/preferences"), self.api.get("/torrents/categories")
            if not (prefs.get("auto_tmm_enabled") or prefs.get("use_category_paths_in_manual_mode")):
                problems["qbit:category-paths"] = ("qBittorrent: 'Use Category paths in Manual Mode' is off (Options > "
                                                   "Downloads): every torrent lands in its default folder")
            self.read = (prefs, cats)
        prefs, cats = self.read
        qsave = prefs.get("save_path") or ""
        qtemp = (prefs.get("temp_path") or "") if prefs.get("temp_path_enabled") else ""
        qc = cats.get(cat) or {}
        # relative folders lie under qBittorrent's default ones (an unfinished one under its
        # download-folder setting, on or off), and a category without a folder of its own uses one
        # named after it there. Unfinished torrents: the category's own folder, none (False: straight
        # into the save folder), or unset ("" too): the global one's, if that's on
        save = os.path.join(qsave, qc.get("savePath") or cat)
        dp = qc.get("download_path")
        unfinished = os.path.join(prefs.get("temp_path") or qsave, dp) if isinstance(dp, str) and dp \
            else "" if dp is False else os.path.join(qtemp, cat) if qtemp else ""
        if not util.in_folders(save, cfg["downloads"]) or (unfinished and not util.in_folders(unfinished, cfg["downloads"])):
            problems[f"qbit:{cat}"] = (f"qBittorrent category '{cat}' saves to {save or 'no folder'}"
                                       + (f", unfinished to {unfinished}" if unfinished else "")
                                       + f": not in {label}'s download folders")

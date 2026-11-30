"""The Transmission adapter (the torrent extras, as for qBittorrent). Transmission 4.0 or newer:
from 4.0 on, Sonarr/Radarr put their category on a torrent as a label, and tell their torrents
apart by it. See clients/__init__.py."""

import base64
import json
import os
import urllib.error
import urllib.request
from .. import settings, util
from .login import LoginFailed, refused_before, remember_refused, forget_refused

MIN_RPC = 17                           # Transmission 4.0's RPC version: labels as Sonarr/Radarr use them
FIELDS = ["hashString", "name", "labels", "status", "error", "errorString", "percentDone", "leftUntilDone",
          "sizeWhenDone", "downloadDir", "doneDate", "addedDate", "rateDownload", "rateUpload",
          "metadataPercentComplete"]


class Rpc:
    """Transmission's RPC (POST <url>/rpc, {"method", "arguments"}), with the API's call() shape
    (util.Api) so the adapter and the tests see one interface. Its CSRF handshake: an answer 409
    carries the X-Transmission-Session-Id to send from then on (once more when it changes). With a
    username, HTTP basic auth; a refused login (401) is remembered and not tried again until the
    url, username or password changes (login.py: Transmission 4 bans an address after repeated
    failures)."""

    def __init__(self, url, username=None, password=None):
        self.url, self.username, self.password = url.rstrip("/") + "/rpc", username, password
        self.session_id, self.cleared, self.ok = None, False, False

    def call(self, method, path, params=None, body=None, form=None, timeout=30):
        who = (self.url, self.username, self.password)
        refused = (f"Transmission refused the login as '{self.username}' ([clients.Transmission] username and "
                   f"password); not tried again until they change (failed logins get this address banned)")
        if not self.cleared:
            if self.username and refused_before("transmission", *who):
                raise LoginFailed(refused)
            self.cleared = True
        for attempt in range(2):
            headers = {"Content-Type": "application/json"}
            if self.session_id:
                headers["X-Transmission-Session-Id"] = self.session_id
            if self.username:
                token = base64.b64encode(f"{self.username}:{self.password or ''}".encode()).decode()
                headers["Authorization"] = f"Basic {token}"
            req = urllib.request.Request(self.url, data=json.dumps(body or {}).encode(), method="POST",
                                         headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    raw = r.read()
                break
            except urllib.error.HTTPError as e:
                if e.code == 409 and attempt == 0 and e.headers.get("X-Transmission-Session-Id"):
                    self.session_id = e.headers["X-Transmission-Session-Id"]   # (new, or changed: a restart)
                    continue
                if e.code == 401:
                    if self.username:
                        remember_refused("transmission", *who)
                        raise LoginFailed(refused) from None
                    raise LoginFailed("Transmission wants a login: set [clients.Transmission] username and "
                                      "password") from None
                if e.code == 403:
                    raise RuntimeError("Transmission refused this address (Settings > Remote: only allow "
                                       "these addresses)") from None
                raise RuntimeError(f"Transmission {(body or {}).get('method')}: HTTP {e.code} {e.read()[:300]!r}") from None
            except OSError as e:
                raise util.Outage(f"Transmission unreachable: {e}") from None
        if self.username and not self.ok:
            forget_refused("transmission")   # (logged in: a refusal remembered before is over)
            self.ok = True
        return json.loads(raw) if raw.strip() else None


class Transmission:
    """The torrent extras for Transmission 4.0+, as QBittorrent's: its torrents and files in
    qBittorrent's shape (see QBittorrent). Its category: the torrent's first label (Sonarr/Radarr's
    category, or their post-import one); Sonarr 4 can't give a Transmission entry both a Category
    and a Directory, so with per-user Directories there's none, and the setup check's Directories
    tell their torrents apart (downloads.arr_owned). Its state, from Transmission's status:
    a local error (a full disk) "error", missing data "missingFiles", a magnet without its file
    list "metaDL", stopped "stoppedDL"/"stoppedUP", verifying "checkingDL"/"checkingUP", queued
    "queuedDL"/"queuedUP", downloading "downloading" ("stalledDL" at 0 B/s), seeding "uploading"
    ("stalledUP" at 0 B/s). Unfinished files end in .part ("Append .part to incomplete files' names",
    on by default); with an incomplete folder, an unfinished torrent's files are there (its
    download_path), though the setup check wants that off: it's one folder for every user."""
    kind, name = "torrent", "Transmission"
    config_keys = ("url", "username", "password")   # [clients.Transmission] (settings.TRANSMISSION_*)
    partial_suffix = ".part"

    def __init__(self, api, url=None):
        self.api, self.url = api, url or settings.TRANSMISSION_URL
        self.read = self.session = None

    @classmethod
    def create(cls, options):
        return cls(Rpc(settings.TRANSMISSION_URL, settings.TRANSMISSION_USERNAME, settings.TRANSMISSION_PASSWORD),
                   settings.TRANSMISSION_URL)

    def rpc(self, method, arguments=None):
        answer = self.api.call("POST", "/rpc", body={"method": method, "arguments": arguments or {}})
        if not isinstance(answer, dict) or answer.get("result") != "success":
            what = answer.get("result") if isinstance(answer, dict) else answer
            raise RuntimeError(f"Transmission {method}: {what!r}"[:300])
        return answer.get("arguments") or {}

    def session_settings(self):
        """session-get, once per adapter (one is built for every run)."""
        if self.session is None:
            self.session = self.rpc("session-get", {"fields": [
                "version", "rpc-version", "download-dir", "incomplete-dir-enabled", "incomplete-dir"]})
        return self.session

    def begin_check(self):
        self.read, self.session = None, None

    def covers(self, client):
        """Is Sonarr/Radarr's client entry `client` this Transmission (same host, port and path,
        e.g. url http://localhost:9091/transmission and URL Base /transmission/)?"""
        return util.client_at(self.url, client)

    def torrents(self):
        s = self.session_settings()
        incomplete = (s.get("incomplete-dir") or "").rstrip("/") if s.get("incomplete-dir-enabled") else ""
        return [self.record(t, incomplete) for t in self.rpc("torrent-get", {"fields": FIELDS}).get("torrents") or []]

    @staticmethod
    def record(t, incomplete=""):
        """A torrent-get record in qBittorrent's shape (QBittorrent's docstring lists the fields)."""
        progress = t.get("percentDone") or 0
        meta = (t.get("metadataPercentComplete") if t.get("metadataPercentComplete") is not None else 1) >= 1
        done = meta and progress >= 1
        status, error = t.get("status"), t.get("error") or 0
        down, up = t.get("rateDownload") or 0, t.get("rateUpload") or 0
        if error == 3:                 # a local error: Transmission stops the torrent
            state = "missingFiles" if (t.get("errorString") or "").startswith("No data found") else "error"
        elif not meta:
            state = "stoppedDL" if status == 0 else "metaDL"
        elif status == 0:
            state = "stoppedUP" if done else "stoppedDL"
        elif status in (1, 2):
            state = "checkingUP" if done else "checkingDL"
        elif status == 3:
            state = "queuedDL"
        elif status == 4:
            state = "downloading" if down else "stalledDL"
        elif status == 5:
            state = "queuedUP"
        else:
            state = "uploading" if up else "stalledUP"
        save = (t.get("downloadDir") or "").rstrip("/")
        base = incomplete if incomplete and not done else save
        labels = t.get("labels") or []
        return {"hash": (t.get("hashString") or "").lower(), "name": t.get("name") or "",
                "category": labels[0] if labels else "", "state": state, "progress": progress if meta else 0,
                "content_path": os.path.join(base, t.get("name") or ""), "save_path": save,
                "download_path": base if base != save else "", "completion_on": t.get("doneDate") or 0,
                "added_on": t.get("addedDate") or 0, "size": t.get("sizeWhenDone") or 0,
                "amount_left": t.get("leftUntilDone") or 0, "dlspeed": down, "upspeed": up}

    def files(self, h):
        """A torrent's files as qBittorrent lists them: name (relative to its download folder),
        size, priority (0: not downloaded). [] while a magnet has no file list, or once it's gone."""
        ts = self.rpc("torrent-get", {"ids": [h.lower()], "fields": ["files", "wanted"]}).get("torrents") or []
        if not ts:
            return []
        files, wanted = ts[0].get("files") or [], ts[0].get("wanted") or []
        return [{"name": f.get("name") or "", "size": f.get("length") or 0,
                 "priority": 1 if i >= len(wanted) or wanted[i] else 0} for i, f in enumerate(files)]

    def delete(self, hashes):
        """Remove torrents, with their files."""
        self.rpc("torrent-remove", {"ids": [h.lower() for h in hashes], "delete-local-data": True})

    def resume(self, h):
        self.rpc("torrent-start", {"ids": [h.lower()]})

    def check(self, label, cfg, cat, problems):
        """The plain setup check (check_setup uses check_client): without the client's Directory,
        Transmission's default folder is where it saves."""
        self.check_client(label, cfg, {"category": cat, "directory": "", "fields": {}, "name": cat or "?"}, problems)

    def check_client(self, label, cfg, client, problems):
        """Setup check: Transmission 4.0+; where Sonarr/Radarr's client for `label` saves (its
        Directory, else Transmission's default folder) is in their download folders; and no
        incomplete folder outside them (one folder for every user's unfinished downloads)."""
        if self.read is None:
            try:
                self.read = self.session_settings()
            except LoginFailed as e:
                problems["transmission:login"] = str(e)
                self.read = {}
                return
            if (self.read.get("rpc-version") or 0) < MIN_RPC:
                problems["transmission:version"] = (f"Transmission {self.read.get('version') or '?'}: windarr needs "
                                                    f"4.0 or newer (Sonarr/Radarr tell their torrents apart by label "
                                                    f"from 4.0 on)")
        s = self.read
        if not s:
            return                     # (the login failed: said above)
        where = client.get("directory") or s.get("download-dir") or ""
        if not util.in_folders(where, cfg["downloads"]):
            how = "its Directory" if client.get("directory") else "its Directory is empty: Transmission's default folder"
            problems[f"transmission:{label}:{client.get('name')}"] = (
                f"Transmission saves {label}'s downloads from '{client.get('name')}' to {where or 'no folder'} "
                f"({how}): not in {label}'s download folders")
        incomplete = s.get("incomplete-dir") or ""
        if s.get("incomplete-dir-enabled") and not util.in_folders(incomplete, cfg["downloads"]):
            problems[f"transmission:incomplete:{label}"] = (
                f"Transmission keeps unfinished downloads in {incomplete} (Settings > Transfers: 'Keep "
                f"incomplete files in'): not in {label}'s download folders. Turn it off: it's one folder for "
                f"every user")

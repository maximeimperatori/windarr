# Writing a windarr plugin

windarr has two kinds of plugin:

- a **download client adapter**, for what only a download client itself can tell or do (its
  torrents and their files, removing them, cleaning up failed usenet jobs), and
- a **notifier**, which sends windarr's pushes somewhere.

A plugin is a Python class in a package of its own. windarr finds it through an entry point,
builds it from its section of windarr's config, and calls the methods below. qBittorrent,
Transmission, SABnzbd and ntfy are built in the same way. Their source is the best worked
example: [`src/windarr/clients/`](../src/windarr/clients/) and
[`src/windarr/notifiers/`](../src/windarr/notifiers/).

## Compatibility

windarr is in early development (0.x), and the plugin interface can still change between
versions, without keeping older plugins working. Every change is listed here and in the release
notes:

| version | change |
| --- | --- |
| 0.3.0 | added `check_client()`, in place of `check()`; the `labels` torrent key |
| 0.5.2 | added `remove(path)` for usenet adapters |
| 0.6.0 | the client's error answers are `windarr.util.ApiError`; any other exception, a plain `RuntimeError` included, is a bug |
| 0.7.0 | `check()` / `check_client()` is called once per download client entry in each user's own Sonarr and Radarr (every user has their own now); the `app` in `check_client()`'s `client` is `"Sonarr (alice)"` when there are several users; `windarr.util.ApiError` takes optional `app=` and `status=` keyword arguments |

Only what this page describes is part of the interface: the methods and attributes below, and
from windarr itself `windarr.util.Outage`, `windarr.util.ApiError` and `windarr.util.client_at`.
Anything else in windarr can change between versions.

## Packaging and setup

Register the class in the plugin package's `pyproject.toml`, under one of two entry point groups:

```toml
[project.entry-points."windarr.clients"]
Deluge = "windarr_deluge:Deluge"

[project.entry-points."windarr.notifiers"]
gotify = "windarr_gotify:Gotify"
```

- An **adapter's** entry point name is the implementation name Sonarr and Radarr report for that
  client in their `/api/v3/downloadclient` records, such as `Deluge`, `Nzbget` or `RTorrent`.
  That's how windarr matches it to the clients Sonarr and Radarr use.
- A **notifier's** entry point name is its config section's name.
- A built-in's name always stays built-in: a plugin can't replace `QBittorrent`,
  `Transmission`, `Sabnzbd` or `ntfy`.

Install it into windarr's environment, and give it a section in windarr's config:

```sh
pipx inject windarr windarr-deluge
```

```toml
[clients.Deluge]
url = "http://localhost:8112"
password = "..."

[notifiers.gotify]
url = "https://gotify.example.org"
token = "..."
```

The section is passed to the plugin as a dict, exactly as written. windarr doesn't check it:
the plugin does, in `create()`.

**When a plugin can't be used**, windarr goes on without it and sends one push saying why (and
another only if the reason changes). That covers a plugin that can't be imported, a class
missing a required method, a `create()` that raises, and a config section no installed plugin
is for.

## Download client adapters

### How windarr uses one

windarr itself works with any client Sonarr and Radarr can use: what it needs to know about
downloads comes from their queues. An adapter adds the extras only the client can provide.

1. **Every run** (every minute), windarr builds every available adapter with `create()`, in use
   or not. So `create()` must not contact the client.
2. **The setup check** (every hour) calls `begin_check()` once. Then, for each user, it goes
   through the enabled download client entries in that user's own Sonarr and Radarr (every user
   has their own): `covers()` for each, and `check()` (or `check_client()`) for each entry this
   adapter covers. So a client that several users' instances have entries for is checked once per
   entry, with that user's `label`.
3. **One adapter per kind is used:** the first (built-ins first) that covers a client Sonarr or
   Radarr use, as the last setup check found. Only that adapter's extras are called: for a
   torrent adapter `torrents()`, `files()`, `delete()` and `resume()`, and for a usenet one
   `leftovers()` and, when it has one, `remove()`. Clients of another adapter of the same kind
   are handled like clients without one.

### Errors

- **The client can't be reached:** raise `windarr.util.Outage("...")`. windarr then goes on
  without that adapter's extras for the run, or skips a user whose space it can't measure without
  them. A long outage gets its own push. Raised from a setup check, it leaves that one user's
  setup unchecked for the run (their last result stands); the other users are checked.
- **The client answers with an error:** raise `windarr.util.ApiError("...")`. windarr skips that
  action for the run, logs it, and tries again later. Raised from a setup check, it's handled like
  an outage: that user is left unchecked for the run.
- **Telling errors apart:** `ApiError` takes two optional keyword arguments, `app` (which app or
  client answered, such as `"Deluge"`) and `status` (its HTTP status, an int). windarr uses them to
  tell one app's error answer from another's when a failed run is pushed only once: an error is
  named by where it happened in windarr and, when given, by its `app` and `status`, so another
  app's (or another user's instance's) error is another push. Any 5xx status counts as the same
  one. An adapter may leave both out: `ApiError("message")` still works.
- **Anything else that raises** is a bug: the run stops and you get a push. Return empty
  results rather than raising for "nothing there".

### Required for every adapter

| member | what it is |
| --- | --- |
| `kind` | `"torrent"` or `"usenet"` (class attribute) |
| `name` | a name for messages, such as `"Deluge"` (class attribute) |
| `create(options)` | a classmethod that returns the adapter. `options` is its `[clients.<name>]` section as a dict, `{}` without one. Must not contact the client. |
| `begin_check()` | forget anything read during the previous setup check |
| `covers(client)` | whether Sonarr/Radarr's download client record `client` is the client this adapter talks to. `windarr.util.client_at(url, client)` compares host, port and path the way the built-ins do. A second instance elsewhere isn't covered: the adapter can't see its downloads. |
| `check(label, cfg, cat, problems)` | the setup check for one user. See below. |

**The setup check.** `check(label, cfg, cat, problems)` runs for each download client entry this
adapter covers in a user's own Sonarr or Radarr (`label`, such as `"alice"`, is that user's name),
so up to twice per user and client. `cat` is that entry's category (the
`tvCategory` or `movieCategory` setting, `""` when it has none). `cfg` is the user's settings: a
dict with `volume` (their space) and `downloads` (a tuple of their download folders), among
others. Check that the client saves that category's downloads into one of `cfg["downloads"]`,
and for each problem add a one-line message to the dict `problems`, under a key of your own that
stays the same while the problem lasts, such as `f"deluge:{label}:{cat}"`:

```python
problems[f"deluge:{label}:{cat}"] = f"Deluge: label {cat} saves to {where}, not in {label}'s download folders"
```

A problem stops windarr changing anything until it's fixed, and gets one push.

**Optional, in place of `check()`:** `check_client(label, cfg, client, problems)` for a client
whose download folder isn't (only) set by its category. windarr calls it instead of `check()`
when an adapter has it. `client` is a dict:

| key | value |
| --- | --- |
| `category` | what `check()` would get as `cat` |
| `directory` | the entry's Directory setting, `""` when it has none |
| `fields` | all the entry's settings, as a dict |
| `name` | the entry's name in Sonarr/Radarr |
| `app` | `"Sonarr"` or `"Radarr"`; with several users, with the user's name: `"Sonarr (alice)"` |

### Torrent adapters (`kind = "torrent"`)

| member | what it does |
| --- | --- |
| `partial_suffix` | what the client appends to unfinished files' names, such as `".part"` (`""` if nothing). Class attribute. |
| `torrents()` | every torrent in the client, as a list of the records below |
| `files(hash)` | one torrent's files, as a list of the records below. `[]` while a magnet has no file list yet, or once the torrent is gone. |
| `delete(hashes)` | remove these torrents (a list of hashes) **with their files** |
| `resume(hash)` | start one stopped torrent again (windarr resumes torrents that hit a full disk once there's room) |

**A torrent record** is a dict in qBittorrent's shape:

| key | type | meaning |
| --- | --- | --- |
| `hash` | str | the info hash (any case: windarr compares hashes case-insensitively) |
| `name` | str | the torrent's name |
| `category` | str | its category or label, `""` for none. A torrent in the category of a download client of any user's Sonarr or Radarr is theirs. |
| `labels` | list of str | optional: every label, for clients that allow several (any one can match) |
| `state` | str | one of the states below |
| `progress` | float | 0 to 1, where 1 is finished. 0 for a magnet still fetching its file list. |
| `size` | int | bytes of the files being downloaded |
| `amount_left` | int | bytes still to download |
| `save_path` | str | the folder the torrent is saved in. A torrent saved in the Directory of a download client of any user's Sonarr or Radarr is theirs too, so report the real folder. |
| `content_path` | str | its file, or its top folder for several files, where the finished data is |
| `download_path` | str | the folder unfinished data is in when the client uses a separate one, else `""` |
| `added_on` | int | when it was added (Unix time) |
| `completion_on` | int | when it finished (Unix time), 0 while unfinished |
| `dlspeed`, `upspeed` | int | current download and upload speed, bytes per second |

**States** use qBittorrent's names. windarr only distinguishes these groups:

| state | windarr treats it as |
| --- | --- |
| `"error"` | stopped by a local error, such as a full disk: resumed once its rest fits |
| `"missingFiles"`, `"checkingUP"`, `"checkingDL"`, `"checkingResumeData"`, `"moving"` | can't be judged now: left alone this run |
| `"pausedDL"`, `"stoppedDL"`, `"queuedDL"` | waiting: nobody expects progress, so it isn't stalled |
| `"metaDL"`, `"forcedMetaDL"` | a magnet fetching its file list |
| `"downloading"`, `"stalledDL"`, or any other unfinished state | downloading |
| `"uploading"`, `"stalledUP"`, `"stoppedUP"`, `"queuedUP"` | finished (with `progress` 1) |

Map the client's own states to the closest of these. The Transmission adapter
([`transmission.py`](../src/windarr/clients/transmission.py), `record()`) is an example of a
client whose states and fields differ from qBittorrent's.

**A file record** is a dict:

| key | type | meaning |
| --- | --- | --- |
| `name` | str | its path relative to the torrent's `save_path` |
| `size` | int | bytes |
| `priority` | int | 0 if it isn't being downloaded (deselected), anything else if it is |

### Usenet adapters (`kind = "usenet"`)

| member | what it does |
| --- | --- |
| `leftovers(folders)` | paths (folders or files) that windarr should remove from a user's download folders: what the client left behind and won't use again, such as failed jobs. `folders` is that user's download folders. Return only what's safe to delete: a job the client may still be working on must not be in the list. windarr removes each with `remove()` when the adapter has one, else whole (a link: just the link), and logs each one it removes with its size. |
| `remove(path)` | optional (0.5.2): remove one of those leftovers. Return `True` once it's gone, or `False` to leave it for now (the client started using it again since `leftovers()` looked). Raise `OSError` when it can't be removed: windarr pushes once (until it's removed or gone) and tries again every run. SABnzbd's removes an `_UNPACK_` folder only while it's empty, folder by folder, and only while SABnzbd is idle (asked through its API with the address and `api_key` in sabnzbd.ini), and a `_FAILED_` one whole. |

## Notifiers

| member | what it is |
| --- | --- |
| `name` | a name for messages (class attribute) |
| `create(options)` | a classmethod that returns the notifier. `options` is its `[notifiers.<name>]` section as a dict. Return `None` when it isn't set up (no URL, say): windarr then doesn't use it. |
| `send(title, body, urgent=False)` | send one push. `urgent` is true for an error, a setup problem or an outage, which should get through (ntfy sends those at a higher priority). Raise when it can't be sent: windarr logs it. |

windarr only loads an installed notifier when the config has a `[notifiers.<name>]` section for
it. Every notifier that's set up gets every push.

## Examples

A notifier for [Gotify](https://gotify.net), complete:

```python
# windarr_gotify/__init__.py
import json
import urllib.request


class Gotify:
    name = "Gotify"

    def __init__(self, url, token):
        self.url, self.token = url.rstrip("/"), token

    @classmethod
    def create(cls, options):
        if not options.get("url"):
            return None                # not set up
        if not options.get("token"):
            raise ValueError("[notifiers.gotify] needs a token")
        return cls(options["url"], options["token"])

    def send(self, title, body, urgent=False):
        data = json.dumps({"title": title, "message": body, "priority": 8 if urgent else 5}).encode()
        req = urllib.request.Request(f"{self.url}/message", data=data, method="POST",
                                     headers={"Content-Type": "application/json",
                                              "X-Gotify-Key": self.token})
        urllib.request.urlopen(req, timeout=10).close()   # raises when it can't be sent
```

The outline of a torrent adapter. The client calls are left out, since they depend on the
client's API:

```python
# windarr_deluge/__init__.py
from windarr import util


class Deluge:
    kind, name = "torrent", "Deluge"
    partial_suffix = ""                # Deluge doesn't rename unfinished files

    def __init__(self, url, password):
        self.url, self.password, self.read = url, password, None

    @classmethod
    def create(cls, options):          # no contact with the client here
        return cls(options.get("url", "http://localhost:8112"), options.get("password", ""))

    def begin_check(self):
        self.read = None

    def covers(self, client):
        return util.client_at(self.url, client)

    def check(self, label, cfg, cat, problems):
        where = self.label_folder(cat)          # ask Deluge where this label saves
        if not any(where.startswith(d) for d in cfg["downloads"]):
            problems[f"deluge:{label}:{cat}"] = (f"Deluge: label {cat} saves to {where}, "
                                                 f"not in {label}'s download folders")

    def torrents(self):
        return [self.record(t) for t in self.call("core.get_torrents_status", ...)]

    def files(self, hash):
        ...                            # [{"name": ..., "size": ..., "priority": ...}]

    def delete(self, hashes):
        ...                            # remove with data

    def resume(self, hash):
        ...

    def call(self, method, *args):
        try:
            ...                        # the client's API
        except OSError as e:
            raise util.Outage(f"Deluge unreachable: {e}") from None
```

## Trying it

`windarr --dry-run` loads every plugin and prints what it would do, without changing anything. A
plugin that can't be used shows up there, with the reason. The setup check, and so `check()`,
runs once an hour (and on every run while something is wrong), so a new adapter's check comes
with the next one.

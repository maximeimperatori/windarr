"""Download client adapters: what's specific to one download client.

windarr works with any client Sonarr and Radarr can use: what it needs to know about downloads comes
from their queues. An adapter adds what only the client itself can do: see qbittorrent.py (the
torrent extras) and sabnzbd.py (the usenet extras). The setup check (checks.check_setup) records
which clients Sonarr/Radarr use, and a run only uses those adapters (client_adapters), one per
kind: a client without an adapter (or whose adapter isn't the one used for its kind) works too,
minus its extras.

An adapter is a class with:
  kind, name        "torrent" or "usenet"; a name for messages
  create(options)   a classmethod that builds it; `options` is its [clients.<name>] section of
                    the config ({} without one). It's built for every run, in use or not, so it
                    mustn't contact the client
  begin_check()     forgets what the previous setup check read
  covers(client)    whether Sonarr/Radarr's client entry (a /downloadclient record) is this one
  check(label, cfg, cat, problems)
                    the setup check: category `cat`, the one user `label`'s downloads use (`cfg`:
                    their settings.USERS entry), saves into their download folders; problems go
                    into the dict `problems` ({key: one-line message})
and for kind "torrent": torrents(), files(hash), delete(hashes), resume(hash) and partial_suffix,
with torrents in qBittorrent's shape (see QBittorrent); for kind "usenet": leftovers(folders),
the failed jobs to remove. When the client can't be reached, these raise util.Outage (the run
then goes on without the extras, or stops for a user whose space can't be measured).

One adapter per kind is used: the first (built-ins first) that covers a client Sonarr/Radarr use
(checks.check_setup records it). The clients of another adapter of that kind are handled like
clients without an adapter.

CLIENTS holds the built-in adapters, by the implementation name Sonarr/Radarr report for a client.
Other installed packages can add one through the "windarr.clients" entry point group (name: that
implementation name, value: the class), e.g. in their pyproject.toml:

    [project.entry-points."windarr.clients"]
    Transmission = "windarr_transmission:Transmission"

and its settings go in the config as [clients.Transmission] (passed to create() unchecked: the
adapter checks them).
"""

from importlib import metadata

from .. import util
from . import qbittorrent, sabnzbd

CLIENTS = {"QBittorrent": qbittorrent.QBittorrent, "Sabnzbd": sabnzbd.SABnzbd}


def available():
    """The adapter classes: CLIENTS, plus the ones installed packages add (entry points; a
    built-in's name stays built-in). Returns (classes, problems); problems maps the name of an
    installed adapter that can't be used to why."""
    found, problems = dict(CLIENTS), {}
    needs = {"torrent": ("torrents", "files", "delete", "resume"), "usenet": ("leftovers",)}
    try:
        eps = list(metadata.entry_points(group="windarr.clients"))
    except Exception as e:             # (a broken installed distribution's metadata)
        return found, {"?": f"the installed adapters can't be listed: {type(e).__name__}: {e}"}
    for ep in eps:
        if ep.name in found or ep.name in problems:
            continue
        try:
            cls = ep.load()
        except Exception as e:
            problems[ep.name] = f"{ep.value} can't be loaded: {type(e).__name__}: {e}"
            continue
        kind = getattr(cls, "kind", None)
        if kind not in needs:
            problems[ep.name] = f"{ep.value} isn't a download client adapter (no kind \"torrent\" or \"usenet\")"
            continue
        missing = [m for m in ("create", "begin_check", "covers", "check") + needs[kind]
                   if not callable(getattr(cls, m, None))]
        missing += [m for m in ("name",) + (("partial_suffix",) if kind == "torrent" else ()) if not hasattr(cls, m)]
        if missing:
            problems[ep.name] = f"{ep.value} isn't a complete {kind} adapter (missing {', '.join(missing)})"
            continue
        found[ep.name] = cls
    return found, problems


def build(options):
    """An adapter for every available class, each made by its create() with its [clients.<name>]
    settings (`options`). Returns (adapters, problems), problems as available() gives them, plus
    the adapters whose create() fails and [clients.<name>] sections no installed adapter is for."""
    classes, problems = available()
    adapters = {}
    for name, cls in classes.items():
        try:
            adapters[name] = cls.create(options.get(name, {}))
        except Exception as e:
            problems[name] = f"its create() fails: {type(e).__name__}: {e}"
    for name in options:
        if name not in classes and name not in problems and "?" not in problems:   # ("?": none could be listed)
            problems[name] = (f"the config has [clients.{name}], but no installed adapter is called {name} "
                              f"(installed: {', '.join(sorted(classes))})")
    return adapters, problems


def report(st, problems, dry):
    """Logs and pushes each adapter problem (from build()) once: remembered in st["adapter_problems"]
    until it's gone or changes. windarr goes on without that adapter."""
    seen = st.get("adapter_problems") or {}
    for name, why in sorted(problems.items()):
        if seen.get(name) != why:
            util.log(f"download client adapter {name}: {why} (windarr goes on without it)", dry)
            if not dry:
                util.notify("windarr: a download client adapter doesn't work", f"{name}: {why}")
    if problems:
        st["adapter_problems"] = dict(problems)
    else:
        st.pop("adapter_problems", None)


def client_adapters(A, st):
    """The adapter used for each kind: A["torrent"] and A["usenet"] (None: no extras for that), as
    check_setup recorded them (st["adapters_in_use"]: the adapters that cover a client Sonarr/Radarr
    use). None until it has: no extras before the first setup check that got through."""
    chosen = st.get("adapters_in_use") or {}
    for kind in ("torrent", "usenet"):
        impl = chosen.get(kind)
        A[kind] = A["clients"].get(impl) if impl else None

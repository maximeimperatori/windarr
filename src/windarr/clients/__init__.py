"""Download client adapters: what's specific to one download client.

windarr works with any client Sonarr and Radarr can use: what it needs to know about downloads comes
from their queues. An adapter adds what only the client itself can do: see qbittorrent.py and
transmission.py (the torrent extras) and sabnzbd.py (the usenet extras). The setup check
(checks.check_setup) records which clients Sonarr/Radarr use, and a run only uses those adapters
(client_adapters), one per kind: a client without an adapter (or whose adapter isn't the one used
for its kind) works too, minus its extras.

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
or, in its place (used instead of check() when an adapter has it)
  check_client(label, cfg, client, problems)
                    the same, for a client whose folder isn't (only) its category: `client` is
                    Sonarr/Radarr's whole entry for that user, as {"category" (what check() gets),
                    "directory" (its Directory setting, "" when it has none), "fields" (all its
                    settings), "name", "app" ("Sonarr" or "Radarr")}
and for kind "torrent": torrents(), files(hash), delete(hashes), resume(hash) and partial_suffix,
with torrents in qBittorrent's shape (see QBittorrent; Transmission maps its own to it); for kind
"usenet": leftovers(folders),
what the client left behind to remove (failed jobs, empty unpack folders), and optionally
remove(path) to remove one (else removed whole). docs/plugins.md is the spec for plugin authors. When the client can't be reached, these raise util.Outage (the run
then goes on without the extras, or stops for a user whose space can't be measured).

One adapter per kind is used: the first (built-ins first) that covers a client Sonarr/Radarr use
(checks.check_setup records it). The clients of another adapter of that kind are handled like
clients without an adapter.

CLIENTS holds the built-in adapters, by the implementation name Sonarr/Radarr report for a client.
Other installed packages can add one through the "windarr.clients" entry point group (name: that
implementation name, value: the class), e.g. in their pyproject.toml:

    [project.entry-points."windarr.clients"]
    Deluge = "windarr_deluge:Deluge"

and its settings go in the config as [clients.Deluge] (passed to create() unchecked: the adapter
checks them). The built-in ones' sections ([clients.QBittorrent], [clients.Transmission],
[clients.Sabnzbd]) hold their class's config_keys, which settings.load_config checks and reads into
the settings.
"""

from .. import util
from . import qbittorrent, sabnzbd, transmission

CLIENTS = {"QBittorrent": qbittorrent.QBittorrent, "Transmission": transmission.Transmission,
           "Sabnzbd": sabnzbd.SABnzbd}


def _problem(cls):
    """Why `cls` can't be a download client adapter (None: it can)."""
    needs = {"torrent": ("torrents", "files", "delete", "resume"), "usenet": ("leftovers",)}
    kind = getattr(cls, "kind", None)
    if kind not in needs:
        return "isn't a download client adapter (no kind \"torrent\" or \"usenet\")"
    missing = [m for m in ("create", "begin_check", "covers") + needs[kind] if not callable(getattr(cls, m, None))]
    if not callable(getattr(cls, "check", None)) and not callable(getattr(cls, "check_client", None)):
        missing.append("check")
    missing += [m for m in ("name",) + (("partial_suffix",) if kind == "torrent" else ()) if not hasattr(cls, m)]
    return f"isn't a complete {kind} adapter (missing {', '.join(missing)})" if missing else None


def available():
    """The adapter classes: CLIENTS, plus the ones installed packages add (entry points; a
    built-in's name stays built-in). Returns (classes, problems); problems maps the name of an
    installed adapter that can't be used to why."""
    return util.load_plugins("windarr.clients", CLIENTS, _problem)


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
            continue
        if name not in CLIENTS:
            guard(adapters[name])
    util.missing_plugins(options, classes, problems, "clients", "adapter")
    return adapters, problems


GUARDED = ("covers", "begin_check", "check", "check_client", "torrents", "files", "delete", "resume",
           "leftovers", "remove")


def guard(adapter):
    """An installed (not built-in) adapter's methods, wrapped so a plain RuntimeError counts as the
    client answering with an error (util.ApiError), as it always has for plugins: windarr skips
    that action for the run. The built-in adapters raise util.ApiError themselves."""
    def wrap(fn):
        def call(*a, **k):
            try:
                return fn(*a, **k)
            except RuntimeError as e:
                if type(e) is RuntimeError:
                    raise util.ApiError(str(e)) from e
                raise
        return call
    for m in GUARDED:
        fn = getattr(adapter, m, None)
        if callable(fn):
            try:
                setattr(adapter, m, wrap(fn))
            except (AttributeError, TypeError):
                pass                   # (a class that doesn't take attributes: left as it is)
    return adapter


def report(st, problems, dry):
    """Logs and pushes each adapter problem (from build()) once: remembered in st["adapter_problems"]
    until it's gone or changes. windarr goes on without that adapter."""
    util.report_once(st, "adapter_problems", problems, "windarr: a download client adapter doesn't work",
                     "download client adapter", dry)


def client_adapters(A, st):
    """The adapter used for each kind: A["torrent"] and A["usenet"] (None: no extras for that), as
    check_setup recorded them (st["adapters_in_use"]: the adapters that cover a client Sonarr/Radarr
    use). None until it has: no extras before the first setup check that got through."""
    chosen = st.get("adapters_in_use") or {}
    for kind in ("torrent", "usenet"):
        impl = chosen.get(kind)
        A[kind] = A["clients"].get(impl) if impl else None

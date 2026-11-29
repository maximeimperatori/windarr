"""Notifiers: where windarr's pushes go (util.notify).

ntfy is built in (ntfy.py: [notifiers.ntfy] url in the config, or $NTFY_URL, or notify-on-fail's
topic). Other installed packages can add one through the "windarr.notifiers" entry point group
(name: its config section's name, value: the class), set up in the config as [notifiers.<name>]
(passed to create() unchecked: the notifier checks it). Every notifier that's set up gets every
push.

A notifier is a class with:
  name               a name for messages
  create(options)    a classmethod that builds it from its [notifiers.<name>] settings (the
                     built-in ntfy reads settings.NTFY_URL); None when it isn't set up
  send(title, body, urgent=False)
                     sends one push (urgent: an error, a setup problem or an outage, which should get
                     through; ntfy sends those at priority 4); raises when it can't
"""

import inspect

from .. import util
from . import ntfy

BUILTIN = {"ntfy": ntfy.Ntfy}   # (their settings: their class's config_keys, read by settings.load_config)


def _problem(cls):
    """Why `cls` can't be a notifier (None: it can)."""
    missing = [m for m in ("create", "send") if not callable(getattr(cls, m, None))]
    missing += [m for m in ("name",) if not hasattr(cls, m)]
    if missing:
        return f"isn't a notifier (missing {', '.join(missing)})"
    try:
        params = inspect.signature(cls.send).parameters
    except (TypeError, ValueError):
        return None                    # (can't tell: a send() that fails is logged on every push)
    if "urgent" not in params and not any(p.kind is p.VAR_KEYWORD for p in params.values()):
        return "isn't a notifier: its send() has no urgent parameter (send(title, body, urgent=False))"
    return None


def build(options):
    """The notifiers that are set up: ntfy when it has a URL, and one per [notifiers.<name>]
    section (`options`). Returns (notifiers, problems); problems maps a name to why it can't be
    used. Installed notifiers are only looked for when the config has a section for one."""
    classes, problems = (util.load_plugins("windarr.notifiers", BUILTIN, _problem, only=set(options)) if options
                         else (dict(BUILTIN), {}))
    out = []
    for name, cls in classes.items():
        if name not in BUILTIN and name not in options:
            continue                   # (installed, not set up)
        try:
            n = cls.create(options.get(name, {}))
        except Exception as e:
            problems[name] = f"its create() fails: {type(e).__name__}: {e}"
            continue
        if n is not None:
            out.append(n)
    util.missing_plugins(options, classes, problems, "notifiers", "notifier")
    return out, problems


def report(st, problems, dry):
    """Logs (and pushes, through the notifiers that work) each notifier problem once."""
    util.report_once(st, "notifier_problems", problems, "windarr: a notifier doesn't work", "notifier", dry)

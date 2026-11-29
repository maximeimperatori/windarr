"""The ntfy notifier (https://ntfy.sh, or a server of your own). See notifiers/__init__.py."""

import urllib.request

from .. import settings


class Ntfy:
    name = "ntfy"
    config_keys = ("url",)             # [notifiers.ntfy] (read into settings.NTFY_URL)

    def __init__(self, url):
        self.url = url

    @classmethod
    def create(cls, options):          # (its settings: [notifiers.ntfy] url, settings.NTFY_URL)
        return cls(settings.NTFY_URL) if settings.NTFY_URL else None

    def send(self, title, body, urgent=False):
        # header values must be ASCII: a non-ASCII title is sent in the body's first line instead
        if not title.isascii():
            title, body = "windarr", f"{title}\n{body}"
        headers = {"Title": title, "Tags": "warning,windarr" if urgent else "windarr"}
        if urgent:
            headers["Priority"] = "4"      # (gets through like notify-on-fail's pushes)
        req = urllib.request.Request(self.url, data=body.encode(), headers=headers)
        urllib.request.urlopen(req, timeout=20).read()

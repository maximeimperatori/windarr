# windarr

windarr makes Sonarr download each user's shows a few episodes at a time, in order, within that
user's own space: a volume of their own, or a folder with a size cap. Movies requested in Radarr
get the room that's left after every show's next episodes. It's meant for a small home media
server shared by a few people, each with their own Jellyfin (or Emby) account and Seerr
requests. It runs on macOS and Linux.

**The problem it solves.** Sonarr downloads everything that's monitored, as soon as it can. With
limited space, one big request fills the disk, and a season pack lands where only one episode
was wanted. Meanwhile seeding copies of watched episodes keep taking up room.

**What windarr does instead.** It runs every minute and decides what Sonarr may download right
now: the next few unwatched episodes of every show you're watching, and the movies you
requested, as long as they fit. As you watch, the next episodes come in.

## How it works

- **A window per user.** Every show keeps its next 3 unwatched episodes ready, on disk or
  downloading. Each show gets its next episode before any show gets two, so a new request can't
  push out a show someone is in the middle of. The next season joins once the current one is
  nearly done. Nothing past the window is downloaded, so free space stays free.
- **Monitoring is the switch.** windarr monitors episodes once they're in the window, and
  searches for each one once when it enters. It unmonitors the rest and remembers them. They
  come back as you watch.
- **Season packs.** When a whole season is in the window, windarr asks Sonarr for a season
  search, so Sonarr can pick a pack if your profiles prefer one. When an episode still isn't found
  3 days after its search (common for anime that only comes out as season batches), windarr
  looks for a season pack that Sonarr would accept and grabs the one Sonarr ranks highest that
  fits. The furthest-out episodes make way for it. If none fits, you get a push, and it looks
  again every week. A pack that stalls for 3 days is removed and blocklisted, and so is a pack
  early in its download that's too big for the room the window has for it. To never grab
  packs this way, set `season_pack_after_days = 0` under `[window]`.
- **Seerr requests decide what's wanted.** The seasons someone requested are fetched, and new
  seasons too if they asked for all of them. Shows nobody requested follow Sonarr's own
  monitoring. Requested movies get space right after every show's next episodes, and are
  searched once there's room.
- **Watched means played in Jellyfin or Emby.** windarr never deletes watched episodes itself.
  Something else has to, such as the [Media Cleaner](https://github.com/shemanaev/jellyfin-plugin-media-cleaner)
  plugin for Jellyfin, or the space never comes back.
- **Dropped shows.** If someone deletes everything a show has on disk while some of it is still
  unwatched, windarr treats the show as dropped and fetches nothing more of it.
  `windarr --undrop TITLE` undoes that.
- **Housekeeping.**
  - With qBittorrent, it removes finished torrents once the library copy is gone (watched and
    deleted).
  - It imports downloads that Sonarr/Radarr refuse only because of their free-space check. That
    check is pointless for a hardlink, which takes no extra space.
  - It handles re-grabs that Sonarr/Radarr won't import (see [Download clients](#download-clients)).
  - It removes titles that stayed empty for a week from Sonarr/Radarr, and clears them in Seerr.
  - It keeps each title's tag in line with whose space the title is in.
  - When someone requests a title that's in another user's library and has nothing on disk,
    it moves the title to them.
- **Checks and pushes.** Every hour it checks the settings it relies on in the other apps (see
  [Settings windarr checks](#settings-windarr-checks)). While one is wrong, it changes nothing,
  and it sends a push about each problem once (see [Pushes](#pushes)).

`windarr --dry-run` shows every user's window and what windarr would do, without changing
anything:

```
alice: 120.0 GB free, 3.2 GB in Downloads, 0.0 GB other downloads queued; 140.0 GB usable for requested movies + series, window uses 46.1 GB
  Some Show (fetching season 1, ~2.5 GB/ep): S1E4F S1E5Q S1E6M S1E7M- S1E8M- S1E9M-
  Another Show (fetching season 2, ~1.4 GB/ep): S2E1F S2E2F S2E3F S2E4M-
  (F on disk, Q queued, M missing; '-' = outside the window)
```

The full rules are described at the top of [`src/windarr/cli.py`](https://gitlab.com/mimperatori/windarr/-/blob/main/src/windarr/cli.py).

## What you need

- **macOS or Linux, with Python 3.11 or newer.** windarr uses only the standard library.
- **Sonarr v4, Radarr v5, or both.** The TV parts need Sonarr and the movie parts need Radarr.
- **[Seerr](https://github.com/seerr-team/seerr)** (or Jellyseerr), with a default server for
  Sonarr, Radarr or both. windarr reads their addresses and API keys, and the media server's API
  key, from Seerr's `settings.json`. So the machine running windarr must be able to read that
  file.
- **Jellyfin or Emby**, with one account per user.
- **Something that deletes watched files**, such as Media Cleaner for Jellyfin.
- **Any download client** Sonarr/Radarr support. qBittorrent and SABnzbd get extras (see
  [Download clients](#download-clients)).
- **A space of their own for each user**, holding that user's library and download folders.
  Both must be on the same disk, because imports are hardlinks. The space is either:
  - **a volume**: a disk, a partition, or an APFS volume with a quota. windarr uses its free
    space.
  - **a folder** on a disk shared with others, such as `/srv/media/alice/`, usually with a size
    cap (`cap_gb`). windarr counts what's in the folder, a hardlinked file once, and uses what's
    left under the cap, or the disk's free space if that's less.

## Install

```
pipx install windarr
```

[pipx](https://pipx.pypa.io) puts windarr in its own environment and links the `windarr` command
into `~/.local/bin`. To upgrade, use `pipx upgrade windarr`. You can also install the latest
code from the repository: `pipx install git+https://gitlab.com/mimperatori/windarr.git`.

The source is on [GitLab](https://gitlab.com/mimperatori/windarr), with a mirror on
[GitHub](https://github.com/maximeimperatori/windarr).

## Set up the other apps

windarr only steers Sonarr and Radarr. Each user's downloads still have to land in that user's
space, which is set up in the apps themselves:

1. **Spaces.** Each user gets a volume or folder, with a library folder in it (as a
   Sonarr/Radarr root folder) and one or more download folders.
2. **Tags.** In Sonarr and Radarr, create a tag named after each user. A user's titles are the
   ones that carry their tag and are stored in their space.
3. **Download clients.** Give each user a download client, or a category in a shared one, that
   saves to their download folders and carries their tag in Sonarr/Radarr. A user without
   download clients of their own uses the untagged ones.
4. **Seerr.** Add override rules that give each user's requests their root folder, quality
   profile and tag. Admins skip override rules, so give each person a normal (non-admin) Seerr
   account. Turn off "Enable Automatic Search" for Sonarr in Seerr, because windarr does the
   searching.
5. **Deleting watched files.** Set up Media Cleaner (or similar) to delete what each user has
   watched in their space.

### Settings windarr checks

windarr checks these settings every hour, and stops changing anything while one is wrong:

- In Sonarr/Radarr: "Use Hardlinks instead of Copy", "Unmonitor Deleted Episodes/Movies" and
  "Completed Download Handling" are on.
- In Seerr: "Enable Automatic Search" is off for Sonarr, and each user's `seerr_id` is the Seerr
  account of their Jellyfin user.
- For qBittorrent and SABnzbd: each category's folder is in its user's download folders. For
  qBittorrent, "Use Category paths in Manual Mode" is on too.

Separately, windarr sends a push once about each queued download that isn't in its user's
download folders, since it counts against the wrong space and may be copied instead of
hardlinked. That one doesn't stop it.

## Configure

Copy [`config.example.toml`](https://gitlab.com/mimperatori/windarr/-/blob/main/config.example.toml)
to `~/.config/windarr/config.toml` and fill it in. Every option is documented in that file:

```
mkdir -p ~/.config/windarr
curl -o ~/.config/windarr/config.toml https://gitlab.com/mimperatori/windarr/-/raw/main/config.example.toml
``` Only the users and Seerr's `settings.json` are
required:

```toml
[users.alice]                      # named after alice's Sonarr/Radarr tag
volume = "/Volumes/Alice/"         # a volume of her own
downloads = "/Volumes/Alice/Downloads/"
jellyfin_user = "alice"
seerr_id = 2

[users.bob]
folder = "/srv/media/bob/"         # or a folder, here with a 500 GB cap
cap_gb = 500
downloads = "/srv/media/bob/downloads/"
jellyfin_user = "bob"
seerr_id = 3

[seerr]
settings = "~/.config/seerr/settings.json"
```

- Write paths exactly as Sonarr, Radarr and your download clients report them, letter case
  included. windarr compares them as written.
- windarr reads the files at those paths too, and has no path mapping. If Sonarr, Radarr or a
  download client runs in a container, mount the media at the same path everywhere, or run
  windarr where those paths exist.
- windarr leaves a user alone while their space isn't there. On a drive that isn't mounted,
  everything would look deleted and every show dropped. A volume has to be mounted. In a
  folder, windarr makes an empty `.windarr` file the first time, once the Sonarr/Radarr root
  folders in it exist, and remembers it. If that file is gone later, windarr stops for that
  user. If the folder moved on purpose, put the file back (`touch <folder>/.windarr`).
- If the file holds your ntfy topic or qBittorrent password, make it readable only by you
  (`chmod 600`).

Then run `windarr --dry-run` and read what it would do.

## Run it every minute

windarr is meant to run every minute. A run prints only what it changes, so a log stays short.

windarr pushes the problems it finds itself (see [Pushes](#pushes)).
[`examples/notify-on-fail`](https://gitlab.com/mimperatori/windarr/-/blob/main/examples/notify-on-fail) is an optional safety net for when it can't.
It's a wrapper that sends an ntfy push when a run exits with an error. windarr only does that
when its own push didn't go out: it has no config, can't read it, has no working notifier, or
crashed. To use it, put it in `~/.local/bin`, and put `NTFY_URL=https://ntfy.sh/<your-topic>` in
`~/.config/notify-on-fail/config`:

```
curl -o ~/.local/bin/notify-on-fail https://gitlab.com/mimperatori/windarr/-/raw/main/examples/notify-on-fail
chmod 755 ~/.local/bin/notify-on-fail
```

windarr then uses the same topic for its own pushes, unless its config's `[notifiers.ntfy]`
section says otherwise. The other examples below are in the repository too: open one and
download it, or fetch its raw file with `curl -O`.

**macOS (launchd):** edit and load [`examples/windarr.plist`](https://gitlab.com/mimperatori/windarr/-/blob/main/examples/windarr.plist); its
comment says how. A launchd job may only read external volumes if the program itself was given
access to removable volumes. Here that program is the Python of windarr's pipx environment (a
link to the Python pipx used). If macOS shows a prompt on the Mac's screen, approve it; otherwise
grant access under System Settings > Privacy & Security (Files and Folders, or Full Disk Access).

**Linux (systemd):** copy [`examples/windarr.service`](https://gitlab.com/mimperatori/windarr/-/blob/main/examples/windarr.service) and
[`examples/windarr.timer`](https://gitlab.com/mimperatori/windarr/-/blob/main/examples/windarr.timer) to `~/.config/systemd/user/`, then:

```
systemctl --user daemon-reload
systemctl --user enable --now windarr.timer
loginctl enable-linger "$USER"     # keep it running while you're logged out
journalctl --user -u windarr       # its output
```

**cron** (either system):

```
* * * * * $HOME/.local/bin/notify-on-fail windarr $HOME/.local/bin/windarr >> $HOME/windarr.log 2>&1
```

## Usage

```
windarr                  normal run (prints only what it changes)
windarr --dry-run        show the windows and what it would do; changes nothing
windarr -v               a normal run that also prints the windows
windarr --release        monitor everything it held back again, and forget it
windarr --undrop TITLE   stop treating a show as dropped
windarr --config FILE    another config file (or set $WINDARR_CONFIG)
```

- Tag a series or movie `no-window` in Sonarr/Radarr to keep windarr away from it.
- windarr keeps its state in `~/.local/state/windarr/state.json`. Deleting that file starts
  over, but it also forgets what was held back, so run `windarr --release` first.
- To stop using windarr, run `windarr --release` and stop running it. Sonarr then downloads
  everything that's monitored again.
- The exit code is 1 when a scheduled run hit a problem nobody was told about, because no
  notifier got its push. A problem windarr pushed itself exits 0, so `notify-on-fail` doesn't
  push it twice. A run by hand exits 1 for any problem, and prints it instead of pushing it.

## Pushes

windarr pushes only when something needs a look, and each problem once. That covers a setting
that's wrong, an app it can't reach for a while, a download that won't be imported, a request
for a title in someone else's library, or an error. Every notifier that's set up gets every
push.

- **ntfy** is built in: set `[notifiers.ntfy] url` in the config to your topic's URL, on
  [ntfy.sh](https://ntfy.sh) or a server of your own (or set `$NTFY_URL`).
- **Other notifiers** can come from packages (see [Writing a plugin](#writing-a-plugin)), set
  up in a `[notifiers.<name>]` section.

## Download clients

windarr works with any download client Sonarr and Radarr can use. It learns what it needs about
downloads from their queues. An adapter adds what only the client itself can do:

- **qBittorrent** (the instance at `[clients.QBittorrent] url`; another instance counts as a client
  without an adapter):
  - removes seeding copies once the library copy is deleted, and downloads that were never
    imported
  - imports re-grabs Sonarr/Radarr won't import by themselves
  - resumes torrents stuck after a full disk
  - measures in-flight downloads exactly
  - checks its category folders ahead of time

  windarr logs in with `username` and `password` under `[clients.QBittorrent]`. Without them, turn
  on the Web UI's "Bypass authentication for clients on localhost". A login qBittorrent refuses
  isn't tried again until the username or password changes: failed logins get the address
  banned, and Sonarr's and Radarr's with it if they run on the same machine.
- **SABnzbd:** removes failed jobs' `_FAILED_` folders, and checks its category folders ahead of
  time, read from `sabnzbd.ini` (see `[clients.Sabnzbd]` in the config).

**Re-grabs with another torrent client.** Sonarr/Radarr remember every download they've imported
until they restart, and a torrent of the same release has the same id. So when one is grabbed
again, they won't import it. Without an adapter, windarr sends a push about each such re-grab
once, so you can import it by hand. Usenet doesn't have this problem.

windarr uses one adapter per kind (torrent and usenet). With two torrent clients that both have
an adapter, the second one is handled like a client without an adapter.

## Writing a plugin

Download client adapters and notifiers are plugins: classes a separate package can add through
an entry point group. The built-in ones (qBittorrent, SABnzbd and ntfy) ship with windarr and
are set up in the same kind of section, such as `[clients.QBittorrent]` or `[notifiers.ntfy]`.
They show what's needed:

| plugin | entry point group | built in | the methods one needs | its config section |
| --- | --- | --- | --- | --- |
| download client adapter | `windarr.clients` | [`src/windarr/clients/`](https://gitlab.com/mimperatori/windarr/-/blob/main/src/windarr/clients/) | [`clients/__init__.py`](https://gitlab.com/mimperatori/windarr/-/blob/main/src/windarr/clients/__init__.py) | `[clients.<name>]` |
| notifier | `windarr.notifiers` | [`src/windarr/notifiers/`](https://gitlab.com/mimperatori/windarr/-/blob/main/src/windarr/notifiers/) | [`notifiers/__init__.py`](https://gitlab.com/mimperatori/windarr/-/blob/main/src/windarr/notifiers/__init__.py) | `[notifiers.<name>]` |

An adapter's entry point is named after the implementation name Sonarr/Radarr report for its
client. A notifier's is named after its config section:

```toml
# the plugin package's pyproject.toml
[project.entry-points."windarr.clients"]
Transmission = "windarr_transmission:Transmission"
```

Install it into windarr's environment with `pipx inject windarr windarr-transmission`. Its
settings go in windarr's config and are passed to the plugin:

```toml
[clients.Transmission]
url = "http://localhost:9091"
```

windarr goes on without a plugin it can't load or that fails, and pushes once about it.

## Development

```
git clone https://gitlab.com/mimperatori/windarr.git && cd windarr
python3 tests/test_windarr.py              # scenario tests against fake Sonarr/Radarr/qBittorrent/Jellyfin/Seerr
python3 tests/test_windarr.py --base REV   # also run them on an older git revision, to see what a change fixes
python3 tests/namecheck.py                 # undefined names (what pyflakes would catch, standard library only)
pipx install --force .                     # install this checkout
```

The tests never touch a real app, config, state file or push.

The code is in [`src/windarr/`](https://gitlab.com/mimperatori/windarr/-/blob/main/src/windarr/):

| module | what's in it |
| --- | --- |
| `cli.py` | the command line, and a run from start to finish |
| `settings.py` | the config file and the constants |
| `apps.py` | connecting to Sonarr, Radarr, Seerr and Jellyfin, and what a run reads from them |
| `titles.py` | Seerr requests and seasons, shared titles, pruning empty titles |
| `window.py` | the windows: each user's next episodes, dropped shows, season packs, the report |
| `downloads.py` | queues and history, cleanup, re-grabs, imports refused for free space |
| `checks.py` | the hourly setup check |
| `clients/` | the download client adapters |
| `notifiers/` | where pushes go (ntfy built in) |
| `state.py`, `util.py` | the state file; logging, pushes, the API client |

GitLab CI runs the tests and the name check on Linux for every push, on Python 3.11 and the newest
Python. To release, set `__version__` in `src/windarr/__init__.py`, commit, then push a tag that names
it (`git tag -a v0.2.0 -m "windarr 0.2.0" && git push origin v0.2.0`). The tag's pipeline builds
windarr and publishes it to PyPI through [Trusted Publishing](https://docs.pypi.org/trusted-publishers/),
so no PyPI token is stored anywhere.

## License

MIT, see [LICENSE](https://gitlab.com/mimperatori/windarr/-/blob/main/LICENSE).

# windarr

windarr is a download and import manager for the *arr stack. It sits between Seerr and
Sonarr/Radarr: Seerr says what each user wants, and windarr decides what Sonarr and Radarr may
download and when, imports what they won't, replaces downloads that go bad, and cleans up after
them. It's made for a small home media server shared by a few people, each with their own
requests and their own space: a volume of their own, or a folder with a size cap.

It learns what's been watched from Jellyfin or Emby, and works with qBittorrent, Transmission and
SABnzbd out of the box. A plugin system adds other download clients and push services. It runs
every minute, on macOS and Linux.

**The problem it solves.** Sonarr downloads everything that's monitored, as soon as it can. With
limited space, one big request fills the disk, and a season pack lands where only one episode
was wanted. Meanwhile seeding copies of watched episodes keep taking up room.

## Features

- **Downloads in viewing order.** Every show a user is watching keeps its next 3 hours of
  unwatched episodes on disk or downloading. As they watch, the next ones come in. Nothing
  further ahead is downloaded, so free space stays free.
- **Requested movies** get the room that's left after every show's next episodes, and are
  searched once it's really free.
- **Seerr requests decide what's wanted,** per user. Optionally, new seasons keep coming for
  shows they follow, the way Sonarr's "monitor new seasons" would (`follow_new_seasons`).
- **Season packs** for shows that only come out as whole seasons (common for anime): the season
  waits for room as one item, and the pack is grabbed once it fits.
- **Room is made from what's furthest ahead.** Unwatched episodes far past the window are deleted
  first, and never one whose space wouldn't come back because a torrent still seeds it.
- **Imports Sonarr and Radarr refuse:** downloads they block only for their free-space check (a
  hardlink takes no space), and Sonarr's re-grabs it won't import by itself.
- **Bad downloads replaced:** stalled torrents, and optionally fakes (an executable, or no video
  at all), are removed and blocklisted, and another release is searched for.
- **Cleanup:** finished torrents once their episodes are watched and deleted (a season pack as
  soon as its first episode goes), failed and empty SABnzbd leftovers, titles that stayed empty
  in Sonarr/Radarr, and stale entries in Seerr.
- **Each user's space is kept apart:** titles, tags and downloads follow whose space they're in,
  and a download landing in the wrong place gets a push.
- **Checks and pushes:** every hour it checks the settings it relies on in the other apps, and it
  sends a push (ntfy, or a notifier plugin) only when something needs you.
- **Plugins** add other download clients and push services.

The details of each are below.

## How it works

- **A window per user.** Every show keeps its next 3 hours of unwatched episodes ready, on disk
  or downloading: 9 episodes of a 20-minute anime, 4 of a 45-minute drama, 3 of an hour-long
  one (`ahead_hours`; `ahead` sets a fixed number of episodes instead). Room goes by viewing time: each show gets
  its next hour before any show gets two, so a new request can't push out a show someone is in
  the middle of. The next season joins once those hours reach
  past the current one. Nothing past the window is downloaded, so free space stays free.
- **Monitoring is the switch.** windarr monitors episodes once they're in the window, and
  searches for each one once when it enters. It unmonitors the rest and remembers them. They
  come back as you watch.
- **Season packs.** When a whole season is in the window, aired and missing (with the default
  `ahead_hours = 3`, a season of up to 3 hours), windarr asks Sonarr for a season search, so Sonarr
  can pick a pack if your profiles prefer one. When an episode still isn't found
  3 days after its search (common for anime that only comes out as season batches), windarr
  looks for a season pack that Sonarr would accept. That season then becomes one item, like a
  requested movie:
  - It takes the size of the pack Sonarr ranks highest among those that fit in the user's space,
    and waits for room after every show's next episodes and the requested movies. Files past
    the window make room for it, as they do for a movie.
  - Once the room is really free, windarr grabs that pack.
  - Once it's on disk, the whole season stays until it's watched. None of it is deleted to make
    room.
  - While it waits, its next 3 hours of episodes stay monitored. If single episodes turn up after all,
    Sonarr grabs them, and the season goes back to episode by episode.
  - You get a push if no pack is usable, if none fits in the user's space at all, or if the
    season has waited 14 days (`whole_season_alert_days`).

  A pack that stalls for 3 days is removed and blocklisted, and another one is tried. So is a
  pack early in its download that's too big for the room the window has for it. With
  `whole_season_packs = false` under `[window]`, windarr grabs a pack only if it fits at the
  show's own place in the window, and pushes otherwise. To never grab packs this way, set
  `season_pack_after_days = 0`.
- **Seerr requests decide what's wanted.** The seasons someone requested are fetched, and new
  seasons too if they asked for all of them. Shows nobody requested follow Sonarr's own
  monitoring. Requested movies get space right after every show's next episodes, and are
  searched once there's room.
- **Watched means played in Jellyfin or Emby.** windarr never deletes watched episodes itself.
  Something else has to, such as the [Media Cleaner](https://github.com/shemanaev/jellyfin-plugin-media-cleaner)
  plugin for Jellyfin, or the space never comes back.
- **What it does delete.** To make room for a show's next episodes or a requested movie, it
  deletes unwatched episode files past the window, furthest out in viewing time first, at most 10 a run, through
  Sonarr. It never deletes one whose space wouldn't come back, because a seeding torrent still
  holds the same file. It removes queued downloads that fall outside the window, with their
  files. With qBittorrent or Transmission, it removes finished torrents once their library copy
  is gone.
- **Stalled torrents.** A stalled download holds its episode's place in the window, and
  nothing else gets searched for while it's queued. So with qBittorrent or Transmission, a
  torrent that made no progress for 24 hours (`stall_hours`), or a magnet that couldn't fetch its
  file list in 6 hours, is removed with its files and blocklisted, and another release gets
  picked and searched for. A pack gets 3 days. Paused and queued torrents, and torrents waiting for room
  after a full disk, aren't stalled. After windarr or the client was down, the clock starts
  again. If every download in the client stalls at once and nothing transfers at all (a lost
  connection, not bad releases), windarr removes none of them and sends a push instead.
- **Fakes (off by default).** With `block_fakes = true`, a queued torrent is removed and
  blocklisted the same way as soon as its file list shows it's a fake: it holds an executable
  (`.exe`, `.lnk`, `.scr`, ...) or no video at all (say, a password `.txt`). Archives
  (`.rar`, `.zip`, ...) don't count as fakes, since an unpacker may extract them. That's before
  most of it has downloaded. You get a push when one episode or movie gets 3 fakes in a
  week, with the indexers they came from: that's when an indexer should go.
- **Downloads that won't import.** A finished download that Sonarr or Radarr refuse to import,
  for any reason other than free space (only a sample, the wrong episode, packed files nothing
  unpacks, not an upgrade after all), would otherwise sit in the queue for good, holding its
  episode's place. After 6 hours (`blocked_import_hours`) it's removed and blocklisted the same
  way, with any client, and counts with the fakes for that push. If windarr can't read the
  download's folder either, or the reason is about access, that's a setup problem, not a bad
  release: you get one push and nothing is removed.

  These settings go under `[downloads]`, and only touch the titles in a user's space. If another
  tool (Cleanuparr, decluttarr) already cleans your queue, set `stall_hours = 0` and
  `blocked_import_hours = 0` and leave `block_fakes` off, so the two don't both act on the same
  downloads.
- **Dropped shows.** If someone deletes everything a show has on disk while some of it is still
  unwatched, windarr treats the show as dropped and fetches nothing more of it. A new Seerr
  request for it by that user undoes that, and so does `windarr --undrop TITLE`.
- **Housekeeping.**
  - With qBittorrent or Transmission, it removes finished torrents once the library copy is
    gone (watched and deleted). A season pack goes as soon as its first episode is gone from
    the library: the other episodes keep their library copy, and each one frees its space as
    soon as it's deleted. That stops the pack seeding early. To keep seeding until every episode is gone,
    set `free_packs_early = false` under `[window]`.
  - It imports downloads that Sonarr/Radarr refuse only because of their free-space check. That
    check is pointless for a hardlink, which takes no extra space.
  - It imports Sonarr's re-grabs that Sonarr won't import by itself, and tells you about Radarr's
    (see [Download clients](#download-clients)).
  - It removes titles that stayed empty for a week from Sonarr/Radarr, and clears them in Seerr.
  - It keeps each title's tag in line with whose space the title is in.
  - With `follow_new_seasons = true` under `[seerr]`, new seasons keep coming the way Sonarr's
    "monitor new seasons" would have them. When a Seerr request covered every season out at the
    time, it monitors the seasons already announced then, which Seerr leaves unmonitored. And
    once someone who requested a show season by season is caught up (they requested the newest
    season out and watched everything aired in their seasons), they follow it: every later
    season counts as requested, including ones not announced yet. Following stops if they drop
    the show.
  - When someone requests a title that's in another user's library and has nothing on disk,
    it moves the title to them.
  - Also for titles in no user's space: it searches new Seerr TV requests (Seerr's own search is
    off), switches off Sonarr seasons whose episodes are all unmonitored with nothing on disk
    once they're done (so Seerr stops showing them as processing), and clears Seerr's entries
    for titles with nothing on disk that Seerr shows as deleted, or as processing with nothing
    monitored.
- **Checks and pushes.** Every hour it checks the settings it relies on in the other apps (see
  [Settings windarr checks](#settings-windarr-checks)). While one is wrong, it changes nothing,
  and it sends a push about each problem once (see [Pushes](#pushes)).

`windarr --dry-run` shows every user's window and what windarr would do, without changing
anything:

```
alice: 120.0 GB free, 3.2 GB in Downloads, 0.0 GB other downloads queued; 140.0 GB usable for requested movies + series, window uses 46.1 GB
  Some Show (fetching season 1, ~2.5 GB/ep): S1E4F S1E5Q S1E6M S1E7M- S1E8M- S1E9M-
  Another Show (fetching season 2, ~1.4 GB/ep): S2E1F S2E2F S2E3F S2E4M-
  Some Anime (fetching season 1, ~1.4 GB/ep): S1E1M- S1E2M- S1E3M- S1E4M- S1E5M- S1E6M-
    S1 whole season (9.2 GB): waiting for room since 2026-12-03, outside the window (does not fit)
  (F on disk, Q queued, M missing; '-' = outside the window)
```

The full rules are described at the top of [`src/windarr/cli.py`](https://gitlab.com/mimperatori/windarr/-/blob/main/src/windarr/cli.py).

## What you need

- **macOS or Linux, with Python 3.11 or newer.** windarr uses only the standard library.
- **Sonarr v4, Radarr v5, or both.** The TV parts need Sonarr and the movie parts need Radarr.
- **[Seerr](https://github.com/seerr-team/seerr)** (or Jellyseerr), with a default server for
  Sonarr, Radarr or both. windarr reads their addresses and API keys, and the media server's API
  key, from Seerr's `settings.json`. So the machine running windarr must be able to read that
  file, and reach Sonarr and Radarr at the addresses Seerr has for them.
- **Jellyfin or Emby**, with one account per user.
- **Something that deletes watched files**, such as Media Cleaner for Jellyfin.
- **Any download client** Sonarr/Radarr support. qBittorrent, Transmission and SABnzbd get extras (see
  [Download clients](#download-clients)).
- **A space of their own for each user**, holding that user's library and download folders.
  Both must be on the same disk, because imports are hardlinks. The space is either:
  - **a volume**: a disk, a partition, or an APFS volume with a quota, given as its mount point
    (such as `/Volumes/Alice/`). windarr uses its free space.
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
   searching. For Radarr it's your choice. With it off, windarr searches for a requested movie
   once there's room for it after every show's next episodes, usually within minutes. With it
   on, Radarr grabs the movie right away, and windarr makes room around the download. It never
   cancels one, so a big movie on a nearly full volume can leave too little space.
5. **Deleting watched files.** Set up Media Cleaner (or similar) to delete what each user has
   watched in their space.
6. **The settings below.** Turn on what the list below asks for. Some are off by default:
   "Unmonitor Deleted Episodes/Movies" in Sonarr and Radarr, and "Use Category paths in Manual
   Mode" in qBittorrent. Each user's Seerr account must be their Jellyfin user (signed in with
   Jellyfin), not a local Seerr account.

### Settings windarr checks

windarr checks these settings every hour, and on every run while one is wrong. While one is
wrong, it changes nothing:

- In Sonarr/Radarr: "Use Hardlinks instead of Copy", "Unmonitor Deleted Episodes/Movies" and
  "Completed Download Handling" are on.
- For each user: a tag named after them in Sonarr or Radarr. In each app that has their tag, a
  root folder in their space, and an enabled download client tagged for them (or an untagged one).
- In Seerr: a default (non-4K) server for Sonarr and/or Radarr (checked on every run), "Enable
  Automatic Search" off for Sonarr, and each user's `seerr_id` is the Seerr account of their
  Jellyfin user.
- For qBittorrent: it accepts windarr's login, "Use Category paths in Manual Mode" (or
  Automatic Torrent Management) is on, and each category's folders, unfinished ones too, are in
  its user's download folders.
- For Transmission: it's 4.0 or newer and accepts windarr's login; where each client saves (its
  Directory, or Transmission's default folder when that's empty) is in its user's download
  folders; and "Keep incomplete files in" is off, since it's one folder for every user.
- For SABnzbd, when `[clients.Sabnzbd] config` is set: each category's folder is in its user's
  download folders.

Separately, windarr sends a push once about each queued download that isn't in its user's
download folders, since it counts against the wrong space and may be copied instead of
hardlinked. That one doesn't stop it.

## Configure

Copy [`config.example.toml`](https://gitlab.com/mimperatori/windarr/-/blob/main/config.example.toml)
to `~/.config/windarr/config.toml` and fill it in. Every option is documented in that file:

```
mkdir -p ~/.config/windarr
curl -o ~/.config/windarr/config.toml https://gitlab.com/mimperatori/windarr/-/raw/main/config.example.toml
```

Only the users and Seerr's `settings.json` are required, plus `[seerr] url` and `[jellyfin] url`
when Seerr or Jellyfin isn't on this machine at its default port:

```toml
[users.alice]                      # named after alice's Sonarr/Radarr tag
volume = "/Volumes/Alice/"         # a volume of her own (its mount point)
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
when its own push didn't go out: no notifier works, or it crashed before it could push. The
examples below use it. Without it, leave it out of the command (the plist's
`ProgramArguments`, the service's `ExecStart`, the cron line). To use it:

```
curl -o ~/.local/bin/notify-on-fail https://gitlab.com/mimperatori/windarr/-/raw/main/examples/notify-on-fail
chmod 755 ~/.local/bin/notify-on-fail
mkdir -p ~/.config/notify-on-fail
echo 'NTFY_URL=https://ntfy.sh/<your-topic>' > ~/.config/notify-on-fail/config
chmod 600 ~/.config/notify-on-fail/config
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
* * * * * $HOME/.local/bin/windarr >> $HOME/windarr.log 2>&1     # (without notify-on-fail)
```

## Usage

```
windarr                  normal run (prints only what it changes)
windarr --dry-run        show the windows and what it would do; changes nothing
windarr -v               a normal run that also prints the windows, when it plans them
windarr --release        monitor everything it held back again, and forget it
windarr --undrop TITLE   stop treating a show as dropped
windarr --config FILE    another config file (or set $WINDARR_CONFIG)
```

- A run only plans the windows when something changed, or every 30 minutes, so `-v` usually
  prints nothing while the job runs every minute. `--dry-run` always shows them.
- Tag a series or movie `no-window` in Sonarr/Radarr to keep it out of its user's window:
  windarr doesn't monitor, unmonitor, search or delete its episodes. It still keeps its tag in
  line with its space, may move it to someone who requests it, removes it once it has stayed
  empty for a week, and searches new Seerr requests for it.
- To stop using windarr, stop the job first (unload the plist, disable the timer or remove the
  cron line), then run `windarr --release`. Sonarr then downloads everything that's monitored
  again. Shows windarr treats as dropped and seasons nobody requested stay unmonitored
  (`windarr --undrop` a show first to get it back).
- windarr keeps its state in `~/.local/state/windarr/state.json`. Deleting that file starts
  over, but it also forgets what was held back: stop the job and run `windarr --release` first.
- Exit codes: a scheduled run exits 1 when something went wrong that no notifier was told
  about. A problem windarr pushed itself exits 0, so `notify-on-fail` doesn't push it twice. A
  run by hand (`--dry-run`, `--release`, `--undrop`, or in a terminal) prints errors, setup and
  config problems and apps it can't reach instead of pushing them, and exits 1 for them.

## Pushes

windarr pushes only when something needs a look, and each problem once:

- a setting it relies on is wrong (see [Settings windarr checks](#settings-windarr-checks)), or
  the config has a problem
- an app has been unreachable for 15 minutes, or a run failed with an error
- a download that won't be imported, or one that isn't in its user's download folders
- a request for a title that's in someone else's library
- episodes that can't be found, with no usable season pack, or none that fits in the user's
  space
- a whole season that has waited 14 days for its season pack
- the torrent client downloading nothing at all for 24 hours (`stall_hours`)
- an episode or movie that got 3 bad releases in a week (fakes, or downloads that wouldn't
  import; with the indexers they came from)
- a finished download that can't be imported because its folder can't be read
- the drive in `[shared_volume]` running low on space
- a plugin that can't be used
- lookups for leftover downloads failing for a while

Every notifier that's set up gets every push. With no notifier at all, they only go to the
output.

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
    imported. A pack goes once its first episode is deleted (see `free_packs_early`).
  - imports Sonarr's re-grabs that it won't import by itself (one still not imported after 3
    tries is marked failed, so another release gets picked). For a Radarr re-grab it sends a
    push 3 hours after it finished, and removes it 3 days after the grab unless you imported it
    with Radarr's Manual Import.
  - resumes torrents stuck after a full disk
  - removes and blocklists stalled torrents, and fakes if you turn that on (`[downloads]` in the
    config)
  - measures in-flight downloads exactly
  - checks its category folders ahead of time

  windarr logs in with `username` and `password` under `[clients.QBittorrent]`. Without them, turn
  on the Web UI's "Bypass authentication for clients on localhost". A login qBittorrent refuses
  isn't tried again until the username or password changes: failed logins get the address
  banned, and Sonarr's and Radarr's with it if they run on the same machine.
- **Transmission** 4.0 or newer (the instance at `[clients.Transmission] url`, by default
  `http://localhost:9091/transmission`): the same extras as qBittorrent. Give each user's client
  entry in Sonarr/Radarr a Directory in their download folders, a different one per app (say
  `<volume>/Downloads/complete/sonarr` and `…/radarr`), and leave its Category empty: Sonarr 4
  can't combine the two for Transmission, and finds its torrents by their Directory then.
  windarr does the same: the torrents in Sonarr's/Radarr's Directories, or with their category
  as a label, are theirs. Turn off "Keep incomplete files in": it's one folder for every user's
  unfinished downloads. Turn on remote access, and
  if it requires authentication, set `username` and `password` under `[clients.Transmission]`.
  A refused login isn't tried again until they change, as with qBittorrent.
- **SABnzbd:** removes failed jobs' `_FAILED_` folders and the empty `_UNPACK_` folders it sometimes leaves, and checks its category folders ahead of
  time, read from `sabnzbd.ini` (see `[clients.Sabnzbd]` in the config).

**Re-grabs with another torrent client.** Sonarr/Radarr remember every download they've imported
until they restart, and a torrent of the same release has the same id. So when one is grabbed
again, they won't import it. Without an adapter, windarr sends a push about each such re-grab
once, so you can import it by hand. Usenet doesn't have this problem.

windarr uses one adapter per kind (torrent and usenet). With two torrent clients that both have
an adapter, the second one is handled like a client without an adapter.

## Writing a plugin

Download client adapters and notifiers are plugins: classes a separate package can add through
an entry point group. The full spec, with every method, the record formats, the compatibility
promise and examples, is in
[docs/plugins.md](https://gitlab.com/mimperatori/windarr/-/blob/main/docs/plugins.md). The
built-in ones (qBittorrent, Transmission, SABnzbd and ntfy) ship with windarr and are set up in
the same kind of section, such as `[clients.QBittorrent]` or `[notifiers.ntfy]`.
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
Deluge = "windarr_deluge:Deluge"
```

Install it into windarr's environment with `pipx inject windarr windarr-deluge`. Its
settings go in windarr's config and are passed to the plugin:

```toml
[clients.Deluge]
url = "http://localhost:8112"
```

windarr goes on without a plugin it can't load or set up, and pushes once about it. Once it's
running, an adapter method that raises (other than `util.Outage`, for a client that can't be
reached) is an error like any other: the run stops, and you get a push.

## Development

```
git clone https://gitlab.com/mimperatori/windarr.git && cd windarr
python3 tests/test_windarr.py              # scenario tests against fake Sonarr/Radarr/Seerr/Jellyfin and clients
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
| `downloads.py` | queues and history, cleanup, re-grabs, imports refused for free space, fakes and stalls |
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

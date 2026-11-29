# windarr

Keeps every user's TV a few episodes ahead in Sonarr, in order, within the space on their own
volume, and manages requested movies the same way in Radarr. Meant for a small home media server
with a few people, each with their own Jellyfin (or Emby) account and Seerr requests.

Sonarr downloads everything that's monitored, as soon as it can. On a volume with limited space
that means one big request can fill it, a season pack lands where one episode was wanted, and
seeding copies of watched episodes keep taking space. windarr runs every minute and decides what
Sonarr may download for each user right now:

- **A window per user.** Every show keeps its next 3 unwatched episodes ready (on disk or
  downloading), filled one episode per show at a time, so a new request doesn't push out the
  show someone is in the middle of. The next season joins once the current one is nearly done.
  Nothing past the window is downloaded: free space stays free.
- **Monitoring is the switch.** Episodes inside the window are monitored and searched once when
  they enter it; the rest are unmonitored and remembered, and come back as you watch.
- **Watched = played in Jellyfin (or Emby).** windarr never deletes watched episodes itself: it
  needs something that does, such as the Media Cleaner plugin for Jellyfin, or the space never
  comes back. Delete everything a show has on disk while some of it is unwatched, and it counts
  as dropped: nothing more of it comes.
- **Seerr requests decide what's wanted.** The seasons someone requested (all seasons: new ones
  too). Shows without a request follow Sonarr's monitoring. Requested movies get space right
  after every show's next episodes and are searched once there's room.
- **Housekeeping.** With qBittorrent, finished torrents are removed once their files aren't
  hardlinked into the library anymore (watched and deleted); downloads Sonarr/Radarr refuse to import only because of
  their free-space check (a pointless check for a hardlink on the same volume) are imported via
  Manual Import; "ghost" re-grabs Sonarr never imports are handled; titles that stayed empty for
  a week are removed from Sonarr/Radarr; tags are kept in line with whose volume a title is on;
  a title requested by someone whose library it isn't in is moved to them when it has nothing
  on disk.
- **Checks and pushes.** Before changing anything, it checks the settings of the other apps it
  relies on and stops if one is wrong. Problems are pushed through [ntfy](https://ntfy.sh).

`windarr --dry-run` shows every user's window and what it would do, without changing anything.

## Requirements

- Python 3.11 or newer (standard library only).
- [Seerr](https://github.com/seerr-team/seerr) (or Jellyseerr) with a default Sonarr server, a
  default Radarr server, or both. windarr reads their addresses and API keys, and the media
  server's API key, from Seerr's `settings.json`.
- Sonarr v4 and/or Radarr v5, and Jellyfin or Emby.
- Something that deletes watched files (e.g. Media Cleaner for Jellyfin; see above).
- Any download client Sonarr/Radarr support. For some, windarr has an adapter with extras
  (see [Download clients](#download-clients)).
- One volume per user, holding that user's library and download folders (hardlinks need both on
  the same volume). APFS volumes with a quota on one drive work well; so do separate disks.
- Per user: a Sonarr/Radarr tag with the user's name, a download client (or category) saving to
  their download folders, and Seerr override rules that give their requests their root folder,
  quality profile and tag. A user without download clients of their own uses the untagged ones.
- Settings windarr checks for you: Sonarr/Radarr "Use Hardlinks instead of Copy", "Unmonitor
  Deleted Episodes/Movies" and "Completed Download Handling" on; Seerr's Sonarr "Enable Automatic
  Search" off (windarr does the searching); every queued download in its user's download folders.
  For qBittorrent and SABnzbd it also checks each category's folder ahead of time, and
  qBittorrent's "Use Category paths in Manual Mode".

## Download clients

windarr works with any client Sonarr and Radarr can use: what it needs to know about downloads it
gets from their queues. An adapter adds what only the client itself can do:

- **qBittorrent** (the one at `[qbittorrent] url`, Web UI with "Bypass authentication for
  clients on localhost"; another instance counts as a client without an adapter): removes seeding
  copies once the library copy is deleted (and downloads that were never imported), imports
  re-grabs Sonarr/Radarr won't import by themselves, resumes torrents stuck after a full disk,
  measures in-flight downloads exactly, and checks its category folders ahead of time.
- **SABnzbd**: removes failed jobs' `_FAILED_` folders, and checks its category folders ahead of
  time (from `sabnzbd.ini`, see `[sabnzbd]` in the config).

With another torrent client, a re-grab Sonarr/Radarr won't import (they remember every download
they've imported until they restart, and a torrent of the same release has the same id) is
pushed once, so you can import it by hand; usenet doesn't have that problem.

An adapter is one class in `windarr` (see `QBittorrent` and `SABnzbd`, and the notes above them):
it gives torrents in qBittorrent's shape and can list, delete and resume them, and check a
category's folder. Add it to `CLIENTS` under the implementation name Sonarr/Radarr report.

## Setup

1. Put `windarr` (and `notify-on-fail` if you want pushes when a run fails) somewhere on your
   PATH, e.g. `~/.local/bin`.
2. Copy `config.example.toml` to `~/.config/windarr/config.toml` and fill in your users, the path
   to Seerr's `settings.json` and whatever differs from the defaults. Every option is documented
   in that file. Write paths exactly as Sonarr, Radarr and your clients report them (letter case
   included): windarr compares them as written. Keep it readable only by you (`chmod 600`) if it holds your ntfy topic.
3. Run `windarr --dry-run` and read what it would do.
4. Run it every minute. On macOS with launchd, see `examples/windarr.plist`; with cron (whose
   PATH is short: point it at a Python 3.11+, which on macOS isn't `/usr/bin/python3`):

   ```
   PATH=/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin
   * * * * * $HOME/.local/bin/notify-on-fail windarr python3 -I $HOME/.local/bin/windarr >> $HOME/windarr.log 2>&1
   ```

   For pushes, put `NTFY_URL=https://ntfy.sh/<your-topic>` in `~/.config/notify-on-fail/config`.
   windarr uses the same topic for its own pushes unless `[ntfy]` in its config says otherwise.

On macOS, a launchd job may only read external volumes if the program itself (here: the Python
binary it starts) was given access to removable volumes; approve the prompt on the screen, or
add it under System Settings > Privacy & Security > Files and Folders.

## Usage

```
windarr                  normal run (prints only what it changes)
windarr --dry-run        show the windows and what it would do; changes nothing
windarr -v               a normal run that also prints the windows
windarr --release        monitor everything it held back again, and forget it
windarr --undrop TITLE   stop treating a show as dropped
windarr --config FILE    another config file (or set $WINDARR_CONFIG)
```

Tag a series or movie `no-window` in Sonarr/Radarr to keep windarr away from it.

State is kept in `~/.local/state/windarr/state.json`; delete it to start over (what was held back
is then forgotten: run `windarr --release` first).

## Tests

```
tests/test_windarr.py              scenario tests against fake Sonarr/Radarr/qBittorrent/Jellyfin/Seerr
tests/test_windarr.py --base REV   also run them on an older git revision, to see what a change fixes
tests/namecheck.py                 undefined names (what pyflakes would catch, standard library only)
```

The tests never touch a real app, config, state file or push.

## License

MIT, see [LICENSE](LICENSE).

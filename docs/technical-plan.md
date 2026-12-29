# AIOLineup — Technical Plan

## Overview

A self-hosted filter between public IPTV sources (iptv-org M3U playlists, XMLTV guides such as
iptv-epg.org) and AIOStreams' built-in M3U addon. One admin whitelists channels; the service serves a filtered
`playlist.m3u` and `epg.xml` at stable, token-protected URLs. Constraints that shape everything:
it runs in a 256 MiB container (low memory is a goal), upstream guides reach ~487 MiB of XML, AIOStreams by default reads at most a 16 MB playlist
and a 128 MB guide (200 000 programmes), never more than 10 000 entries, merges streams into one channel only
when `tvg-id` and title both match, and matches the guide by lowercase `tvg-id`, then by name. Metadata only: no stream proxying, no DRM/geo circumvention.

## Architecture

One Python 3.13 process, standard library only, in one container:

```
web.py (http.server, ≤32 connections) ── queues jobs ──> engine.py worker thread (one)
   │ serves static feed files                               │ fetch.py → m3u.py / xmltv.py
   └── /data: SQLite (db.py), cached guides, feeds  <───────┘ atomic os.replace
```

A timer queues refreshes every `REFRESH_SECONDS` (6 h). Conditional requests (ETag /
Last-Modified) make an unchanged source cost one request. Selection changes rebuild the guide
from the cache after a 15 s debounce. The worker also looks up the latest GitHub release once a
day (`updates.py`, off with `UPDATE_CHECK=false`) and keeps the answer in `kv`.

## Repository layout

See the Development section of the [README](../README.md) (layout block).

## Security

Single admin with a signed session cookie (HttpOnly, SameSite=Strict, 30 days), login rate limit
(10 failures / 15 min, in memory) per browser that has signed in before, known by a signed marker cookie
(90 days, `Path=/api/login`, its own key), and one shared limit for all others. Client addresses are not
used, because they depend on the proxies in front. CSRF blocked by `X-Requested-With` + same-origin, data only as a JSON body. Feeds need
only the path token (constant-time compare against every row of `feed_tokens`). The application logs fixed route labels, and for failures
the category or error type (some with file and line), never the error's text. Configure proxy logging separately as described in [Deployment](deployment.md#logs).
SSRF: http/https only, public
address check on every hop unless `ALLOW_PRIVATE_SOURCES` (embedded IPv4 checked for NAT64 and similar forms), connection
pinned to the checked addresses, ≤5 redirects, size limits during
download and decompression. Expat loads no external entities or external DTDs and rejects expansion bombs. Strict
CSP, upstream text via `textContent` only. Secrets from env or `/data` only.

Catch-up addresses in the playlist carry the reader's feed token, so the built file holds a
placeholder instead (`secrets.token_hex(32)`, new for each build, so no playlist can plant it) and
its first line says `#EXTM3U <placeholder> <count>`. `web.serve_feed` sends its own first line,
puts the reader's token in while streaming 256 KiB blocks (the end of each held back, so a split
placeholder still matches and a long line cannot grow memory), and counts the token in
`Content-Length` and the `ETag`. `GET /feed/<token>/catchup/<source>/<stream>.<ts|m3u8>` checks
the token first, then that the provider is enabled and the channel selected with that stream on
and an archive (else 404), then `start` and `end` in Unix seconds (else 400). It answers 302 with
`Cache-Control: no-store` to the provider's `timeshift` address, which holds the provider login;
nothing is fetched or proxied, and the log label is `/feed/***/catchup`.

## Data model

SQLite tables: `sources`, `streams`, `selections`, `stream_prefs`, `channel_edits`,
`epg_mappings`, `epg_channels`, `epg_schedule`, `category_overrides`, `meta_languages`,
`feed_tokens`, `kv` (with `catchup`, the archive days per channel of the built playlist). Schema version in `PRAGMA user_version` (currently 9),
migrated in `db.py` on start; every start queues a rebuild of both feeds from cached data on
the worker (a missing file is built before the server starts), since a release usually changes the
output rules. `epg_schedule` holds every guide channel's programmes from scan
time to 48 hours later (title, start, stop), so Selected channels can show what is on now; a scan
streams them to a temp file and they replace the source's rows in the same transaction as
`epg_channels`, before the cached files are swapped. An unchanged guide (HTTP 304) is
re-scanned from its cached copy once its schedule is 12 hours old. Channel identity: `tvg-id`, else the cleaned name, both compared ignoring case and accents. A
stream is a duplicate only when URL and directives match (`#EXTGRP` is a category, not a
directive, and is ignored).

Feed tokens (schema 9, `feed_tokens.py`). The database owns them, readable because the UI shows
the URLs; one row per consumer, for now one. `FEED_TOKEN`, then the older `/data/feed_token`, is
read only when the table is empty; else a token is generated. `POST /api/feed-token` takes the `id`
and `created_at` that `GET /api/settings` gave, replaces that token and returns the new URLs; a pair
that is no longer current gets 409. The write is synced to disk, since a power cut could otherwise
revive the old token, and the old file is deleted. Requests read the table each time, so the old
token is refused at once. No feed file holds a token: `serve_feed` replaces the playlist's first line
with one that carries the requester's own token in `x-tvg-url`. Separate accounts would each have
their own database, and so their own rows.

Xtream sources (schema 8; `timezone` since schema 10). `sources.url` is the
provider's base address without the login; `username` and `password` are columns of their own, and
the API returns the name and `has_password`, never the password. A pasted `player_api.php`,
`get.php` or `xmltv.php` address is cut to its base and its login moved to those columns; any other
query, and a channel address (`/live/U/P/...`), is refused. `provider_key` (host, port unless default, base path) is set when the source is
added and kept on edits, so a new login or address keeps the admin's channels. An edit of the
address, login or guide switch makes a refresh that is already running store nothing
(`Engine._origin`) and queues a new one. The provider's guide has status columns of its own
(`guide_*`), and switching it off deletes its cached files and rows. `timezone` is the admin's own
time zone for the provider, NULL for the one it reports; changing it downloads nothing.
`xtream.time_zone` gives the zone in use (own, reported, else UTC marked as unknown).
`timezones.py` matches names ignoring case, and takes older ones (`Europe/Kiev`) from the links in
`tzdata.zi`, because the image's `tzdata` has no files for them. The API sends the own zone,
the known zone the provider reports and `timezone_warning` (no usable zone and a stream with
`_archive_days`), never the reported text; `GET /api/timezones` lists the names to suggest.

Xtream refresh (`xtream.py` parses, `Engine.refresh_xtream` stores; live TV only): the account
answer, `get_live_categories` and `get_live_streams`, each downloaded to the playlist's temp file
within `M3U_MAX_MB` (the account answer 1 MiB) and the lists decoded one entry at a time.
`sources.account` keeps `status`, `exp_date`, `max_connections`, `allowed_output_formats` and
`timezone` only, since `user_info` repeats the login. A refused login (`auth` not 1, or a status
other than Active), an empty list or a failure keeps the stored channels and skips the guide. A
channel's key is `xc:<provider_key>:<stream_id>`: guide ids are shared by unrelated channels, so
they never identify one. `streams.url` holds `xtream://<source>/<stream>`; only `build_playlist`
turns it into `BASE/live/U/P/ID.m3u8` (`.ts` without HLS). Channel lists are refreshed before
guides. Each channel's guide order is the picked one, its own provider's, then priority. Status
columns keep diagnostic details with the password replaced by `***`. Application logs record
the operation, numeric source ID and failure category or error type (unexpected, database and I/O
failures add file and line), never the error's text. 50 000 channels (17 MiB of JSON) peaked at
29 MiB, against 26 MiB for the interpreter alone (2026-12-27, `measure_memory.py`).

Output `group-title`: the playlist feed carries up to 8 categories per channel as
`group-title="A;B;C"`, the same on every stream of it; AIOStreams turns each `;`-separated part
into a group row and keeps the first 8. The shown list is the admin's own list (schema 7:
`category_overrides(channel_key, position, category)`, 1 to 8 items in the admin's order, set
with the chips editor in the channel panel; each item stored as typed after a
case-insensitive match to another channel's category, so a channel can re-case its own; no
`;`, `|`, `"` or control characters; repeats ignoring case refused), which replaces the source
categories completely, or else every source category (`m3u.categories` order: split on `;` and
`|`, Undefined/Other dropped, source priority). The feed sends the shown list without
case-insensitive repeats (first spelling kept), cut to 8. With no category, no `group-title`
is written. Any upstream `group-title` (any case) and `#EXTGRP` line (any spelling) is
dropped. Editing an unselected channel does not rebuild the feed. The v7 upgrade turned each
saved single category into a one-item list, so those channels' feeds did not change. In the
app the shown list is what the tags, Category filter and facets use; hidden source categories
never match.

Channel lineup (schema 6): every selection has a `number` (`NOT NULL UNIQUE`, at least 1; the
API takes 1 to 9999). A new selection gets the highest number + 1 (past 9999 the lowest free
one), a bulk select appends in name order, and deselecting forgets the number and the stream
choices. A number in use is refused with the holder's name; nothing renumbers, and a missing
channel keeps its number (the feed skips it, so gaps are normal). The v6 upgrade numbered
existing selections 1..N by the feed's old order (folded catalogue name, then key).
`stream_prefs(channel_key, signature, position, enabled)` holds a selected channel's stream
order and on/off, keyed by `m3u.signature_key` (URL plus request directives, the dedup
identity); streams without a row follow the ranked ones in source order, on. A save that leaves
no stream of an enabled playlist on is refused; if the on ones later vanish upstream, the
channel sends no stream (and is not counted in the playlist stats) until one returns. A save
keeps the rows of streams it cannot list (a disabled playlist, gone upstream) after the listed
ones, so an off stream stays off when it comes back; null forgets them too.
`channel_edits(channel_key, name, logo)` holds the admin's own name (1 to 200 characters) and
logo URL (https when set or changed in the app, an older or imported http one is kept; at most 2048 characters, no `"`); neither holds a control character or one
XML 1.0 forbids (U+FFFE, U+FFFF, surrogates), which would make the whole guide unreadable. NULL
means the source value; it is kept on deselect. `Channel.name` stays the source
name and `feed_name`/`feed_logo` apply the edit, so exported ids and guide matching never
change with a rename. API: `PUT /api/channel/number`, `PUT /api/channel/streams`
(`[{sig, on}]` in feed order, or null), `PUT /api/channel/edit` (`name`, `logo`; `""` or null
resets); `GET /api/channel` lists `feed_streams` with their `sig` and `url_repeat` (an earlier
on stream has the same address, compared up to the first `|`), and the own name and logo also for
a selected channel missing upstream; `GET /api/channels` takes
`sort=number`. A number or stream change rebuilds the playlist; a name or logo change on a
selected channel also queues the guide (15 s debounce).

## Integrations

- M3U playlists added by the user (a new install starts with no sources)
  and iptv-org `feeds.json` for language metadata (can be turned off).
- XMLTV guides added by the user, plain or gzip.
- Xtream providers added by the user: `player_api.php` for the account and live channels,
  `xmltv.php` for the guide.
- AIOStreams' M3U addon consumes the feeds (playlist cached `BUILTIN_M3U_LINEUP_TTL`, guide
  `BUILTIN_M3U_GUIDE_TTL`). Its behaviour is checked against its source (commit `89f03f6`).
  Playlist: every stream of a channel gets the channel's name (the own name if set) as title and
  the shared `tvg-id` (upstream titles and `tvg-name` are dropped), because AIOStreams keys a
  channel on both. Channels are listed by number and every stream carries `tvg-chno="<number>"`,
  which AIOStreams reads as the channel number (`playlist.ts`: `tvg-chno`, else `ch-number`);
  upstream `tvg-chno` and `ch-number` are dropped. An own logo replaces `tvg-logo` on every
  stream and is the guide icon. AIOStreams keeps a channel's streams in playlist order, one per
  URL (the first; `lineup.ts` compares the URL alone, so the same URL with other headers is
  dropped), and offers the first 8 distinct URLs.
  U+FFFE and U+FFFF, legal in a playlist but not in XML, are removed from ids, names and logos
  when the catalogue is built; the stored rows and channel keys keep them, so selections stay.
  Exported ids: the id is `tvg_id` or the name, and `engine.assign_export_ids` makes it unique the
  way AIOStreams compares ids (cut to 256 UTF-16 units, lowercase; an `@sd|hd|fhd|uhd|4k` tail
  is a fallback to the id without it). Walking selections by `added_at`, the first channel keeps
  its id and a clashing later one gets `~2`, `~3`, ...; an id over 256 units becomes 240 units,
  `~` and 8 hex of its sha1. Computed at each build, never stored; playlist and guide use
  the same result, and guide matching still uses the plain id.
  Guide: a selected channel whose name collides with another's under AIOStreams' name key
  (lowercase, whitespace and `_` as one space) gets `display-name` `<name> (<id>)`, so a channel
  without programmes never takes a namesake's through the name fallback. The UI warns when a feed
  passes an AIOStreams limit.
  Catch-up: with `PUBLIC_URL`, each switched-on Xtream stream with an archive gets
  `catchup="default"`, `catchup-days` (at most 30) and a `catchup-source` on the app's own route
  with `{utc}` and `{utcend}`. The extension is `m3u8` only when the account allows HLS and not
  MPEG-TS, since some players pick the format by it. M3U entries keep their own attributes. The
  provider's address is `timeshift/<user>/<password>/<minutes>/<YYYY-MM-DD:HH-MM>/<id>.<ext>`, in
  its own time zone (the autumn hour that repeats is ambiguous there), 1 to 2880 minutes.
  Past programmes: a channel with catch-up keeps the longer of `epg_past_hours` and its archive
  days (`Engine.archive_days`: highest among switched-on streams, at most 30). Those that ended
  before the normal window go to one temp file per day of age (`xmltv._Day`), each with its own
  duplicate set, and are appended after all other programmes, newest day first, while the guide
  stays within 200 000 programmes and 128 MB. Guide choice and coverage use the normal window.
  Assembling 199 500 programmes with the history cut peaked at 63 MiB (2026-12-29,
  `measure_memory.py`, synthetic guide, 500 channels).
- A failed fetch keeps the last good data and is shown per source. A failed build keeps the old
  files, except that where no hard link could be made a failed gzip swap keeps the new plain
  guide and removes the gzip copy.

## Background jobs

One worker thread runs refreshes, parsing and builds sequentially; duplicate requests merge.

## Features

See [features](features.md).

## UI

Vanilla JS single page in `aiolineup/static/`, five screens (Overview, Selected channels, Add channels,
Sources, Settings), no build step. Details live in `DESIGN.md`.

## Backups

Manual only. Settings → Backup exports the admin's own data (sources with their ids, selections
with `added_at` and `number`, own categories, names and logos, stream prefs, guide mappings,
settings) as JSON with its own format version (`aiolineup-backup`, version 3; 2 added the
Xtream columns of `sources`, 3 their `timezone`; versions 1 and 2 still import; a newer version, another format or an
unknown key is refused). Not a SQLite copy, and never the cache, stats, feed token, admin
password or session secret. Source URLs and Xtream logins, passwords included, are exported
exactly.

- `aiolineup/backup.py`: `export` (one read transaction, rows streamed to an anonymous temp
  file, sent with `Content-Length`), `check` (every row validated with the rules the API uses,
  which live in `aiolineup/rules.py`; a mapping that names a guide must name one in the file;
  numbers unique),
  `apply` (one transaction).
- Routes: `GET /api/backup`; `POST /api/backup/import` (the file as the JSON body, 12 MiB cap;
  `?check=1` validates and returns the summary only).
- Apply replaces everything and keeps source ids, so `epg_mappings.source_id` stays right. It
  runs only while the worker's `Engine.job_lock` is free (else 409); the worker holds that lock
  around each job and drops a job it took before an import (`_generation`). After the commit the
  cache files of every source id are deleted (a new id can equal an old one), the pending set is
  replaced by a refresh of all enabled sources plus the playlist and guide builds, so the feeds
  rebuild after the downloads in one job.
- Logs hold counts only. Peak memory is measured in `docs/deployment.md` → Backups.

See `docs/deployment.md` → Backups for how to use it.

## Testing

`unittest` suites per module (parsing, identity, dedup, persistence, auth, failure recovery, XML
safety, a memory ceiling test), no network. No browser e2e.

CI runs on demand, when a commit is pushed to a temporary `ci/<level>/...` branch; pushing `dev`
or `main` starts nothing. `small` and `flow` run the Check job (syntax check, Ruff format and lint,
pinned, through `uvx`) and the tests; `full` adds the Docker build. `main` only moves to a commit
with a green `full` run.

## Roadmap

The service is complete for its scope: sources, channel selection, guide matching, the two feeds,
backups and the admin UI are built and in use.

## Open questions

None.

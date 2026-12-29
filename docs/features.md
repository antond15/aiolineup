# Features in detail

The README gives the overview. This page lists the exact rules the service follows.

## Sources

* M3U playlists and XMLTV guides can be added, edited, enabled, disabled, deleted and
  refreshed. Each source shows its status, last success time and last error.
* Refreshes run on a schedule (`REFRESH_SECONDS`, every 6 h by default) and send the source's
  last `ETag`/`Last-Modified`, so an unchanged source that supports them is not downloaded again.
* A failed refresh never replaces the last good data.
* A new install starts with no sources.

## Xtream providers

* Sources shows channel and guide status and counts side by side, channels first. A dash
  replaces the guide status and count when the guide is off. HTTP addresses carry a
  warning because the login travels unencrypted.
* Only admin sign-in offers 1Password autofill. Other fields, including the provider
  username and password, ask 1Password to skip them.

* A provider is added with its server address, username and password. A pasted `player_api.php`,
  `get.php` or `xmltv.php` address fills the login by itself. The password is never shown again.
* Live TV only. Each channel of a provider is its own channel, named as the provider names it,
  tags included; nothing is merged by name or guide id. Two logins to one provider share its
  channels, so the second is a fallback stream.
* Feed addresses have the form `server/live/username/password/id.m3u8` (`.ts` when the account
  has no HLS). Your player connects to the provider directly, so the playlist holds your login.
* The provider's guide can be switched off per source. Its own channels try it first, then the
  other guides by priority; other channels may use it too. A guide picked by hand wins.
* The expiry date is on the source's row, and Overview warns in the last 7 days and afterwards.
* The optional "Time zone" field is for catch-up: left blank, the zone the provider reports is
  used. If no zone is known and the provider has catch-up channels, its row and Overview say that
  catch-up uses UTC.
* **Catch-up** plays past programmes of channels for which the provider keeps an archive. It
  needs `PUBLIC_URL`: the playlist points your player at AIOLineup, which answers with a
  redirect to the provider's archive address. The video goes from the provider to your player.
  The provider refuses programmes older than it keeps.
* A refused login or an empty channel list keeps the channels from the last good refresh.
* A provider's channel list has no `ETag`, so every refresh downloads it again.

## Channel identity

* With a `tvg-id`, the id is the identity, compared ignoring case and accents. Feeds of one channel
  with different `@feed` suffixes, such as `France24.fr@English` and `France24.fr@French`, stay
  separate channels, because they are different feeds.
* Without a `tvg-id`, the identity is the name after removing quality and status tags such as
  `(1080p)`, `[Geo-blocked]` or `[Not 24/7]`, compared the same way. Similar names are never
  merged.
* Entries with the same identity from any source become one channel with several streams. A
  stream counts as a duplicate only when its URL *and* its `#EXTVLCOPT`/`#KODIPROP`/`#EXTHTTP`
  directives match. Every other alternative is kept.

## Whitelist

* Nothing is selected automatically. Selections are stored in SQLite and survive restarts and
  refreshes.
* If a selected channel disappears upstream, it stays selected and is shown as "missing". It
  comes back by itself when it reappears.
* The Add channels page searches by name (the own name and the source name) or `tvg-id`,
  filters by source, category, country, language, selection and guide coverage, can select or
  deselect everything a filter matches (up to 2000 at once), and shows the number of each selected channel that a
  playlist still has.
* The Selected channels page lists the selected channels by number. A row's number is a field (type,
  Enter, the list re-sorts); a click on the row opens a panel with the number, own name and
  logo, category, streams (order, on/off, a divider after the 8th stream AIOStreams offers)
  and the guide match, plus Remove from Selected channels.
* Channels with catch-up carry a "Catch-up N days" tag, the filter "Catch-up" lists them, and the
  panel says the days under each stream that has it. This covers M3U entries with catch-up too.
* Every selected channel has a number from 1 to 9999 that sets its place in the feed. A newly
  selected channel goes to the end (highest number + 1); selecting everything a filter matches
  adds them in name order. Numbers can have gaps, a number already in use is refused ("Number 1
  is used by Red Bull TV."), and nothing is renumbered. Deselecting a channel forgets its
  number and stream choices; selecting it again puts it at the end.
* A selected channel's streams can be put in another order and switched off. At least one
  stream stays on. A stream that appears later upstream goes after the ordered ones, on.
* A channel can get its own name and logo URL; clearing either goes back to the source value.
  Both are kept when the channel is deselected.

## Metadata

* Category comes from `group-title`, or else `#EXTGRP`.
* Country comes from `tvg-country`, or else from the country code in ids like `CNN.us`.
* Language comes from `tvg-language`, or else from the iptv-org channel database
  (`feeds.json`) when **Settings → Look up language metadata** is on.

## Output playlist

* Original attributes and `#EXTVLCOPT`/`#KODIPROP`/`#EXTHTTP` directives are kept. Two invisible
  characters that XML forbids (U+FFFE and U+FFFF) are removed from ids, names and other
  attributes, because one would make the guide unreadable. Upstream URL
  changes appear after the next refresh.
* Every channel carries a `tvg-id` that matches its entry in the generated guide. A channel
  without an upstream id gets a generated one, so players group its alternatives into one
  channel.
* Every stream of a channel has the channel's name (its own name, if set) as its title, and
  upstream `tvg-name` is dropped: AIOStreams merges streams only when `tvg-id` and title both
  match. Renaming never changes the `tvg-id`.
* Channels are listed by number, and every stream carries `tvg-chno` with it, which AIOStreams
  shows as the channel number. Upstream `tvg-chno` and `ch-number` are dropped.
* Streams follow the channel's stream order; switched-off ones are left out. AIOStreams keeps
  one stream per URL (the first, so a later copy with other headers is ignored) and offers the
  first 8 distinct URLs of a channel.
* An own logo replaces `tvg-logo` on every stream of the channel and is its guide icon; an own
  name is also its guide `display-name`.
* `tvg-country` and `tvg-language` are added where known.
* Xtream streams with an archive get `catchup`, `catchup-days` (at most 30) and `catchup-source`
  when `PUBLIC_URL` is set. Without it, Overview and Selected channels warn how many channels
  lose catch-up.
* Optionally, the `#EXTM3U` header gets an `x-tvg-url` pointing at the guide (needs
  `PUBLIC_URL`).

## Guide (EPG)

* Guides can be plain XML or `.gz`. They are downloaded to disk and parsed incrementally, and
  every element that isn't needed is discarded as soon as it is read.
* **Automatic matching** tries the exact `tvg-id`, then the id without its `@feed` suffix
  (`CNN.us@East` → `CNN.us`). A channel without a `tvg-id` uses its source name as the id.
  Ids are compared ignoring case and accents, and leftover
  character references are decoded, so `TéléQuébec.ca` and a double-escaped
  `T&#xE9;l&#xE9;Qu&#xE9;bec.ca` both match `TeleQuebec.ca@SD`.
* **Manual mappings** cover everything else. A channel's panel on Selected channels searches the
  guides' channel lists by id or display name, ignoring accents. A mapped id is the only id tried.
* **One guide per channel.** Guides are tried in this order: the one a manual mapping was picked
  from, the guide of the channel's own Xtream provider, then the enabled guides by priority;
  within a guide, the full id comes first. The channel takes its programmes from the first guide
  with at least one programme for it inside the output window. Guides are never merged into overlapping schedules.
* **Coverage report.** Selected channels (filter "Needs guide") marks a channel that still needs a guide as
  "Not found", "No current data", waiting for a rebuild, or with its number of suggested matches,
  and the channel's panel says what the guides list for it. It warns when a guide failed to
  download; Sources shows each guide's channel count. Guide channels with a similar name are
  clickable suggestions, never applied automatically.
* Channel ids in the guide are rewritten to the playlist's `tvg-id`, so clients match them
  exactly.
* Duplicate programmes are dropped. The window (days ahead, hours back) is set in Settings.
* **Channels with catch-up** keep more of the past: as many days as their longest archive among
  the switched-on streams, at most 30. M3U entries say it with `catchup-days`, `timeshift` or
  `tvg-rec` (a catch-up type alone means 5 days); an Xtream provider's archive counts only with
  `PUBLIC_URL` set. Past programmes are the ones the guide still lists, and nothing is saved across
  refreshes. A guide that only has old programmes for a channel is not picked for it.
* When the older programmes would take the guide past AIOStreams' limits, whole days are left out,
  oldest first and for every channel alike, and the UI says so.
* When only the selection changes, the guide is rebuilt from the cached copy after a 15 s pause
  that collects further changes, or at once if a selected channel's exported id changed. Nothing
  is downloaded again.

## Feeds

* `playlist.m3u`, `epg.xml` and `epg.xml.gz` under `/feed/<token>/`.
* Feeds are static files, written to a temp file and moved into place atomically. Clients
  never trigger upstream fetches and never see a half-written file. The playlist file holds no
  feed token: catch-up addresses get the reader's token when the file is sent.
* `catchup/<source>/<stream>.ts` (or `.m3u8`) under the same prefix redirects to a past
  programme at the provider. It accepts only selected channels' streams that are on.
* Responses carry an `ETag`. `epg.xml` is sent gzipped to clients that accept gzip
  (uncompressed if the gzip file is missing). A feed answers 503 while its file does not exist.
* **Settings → Feed links** replaces all three links after a confirmation. The old links stop
  working at once, with no overlap period. The new links are shown there, hidden until you choose
  Show, and Overview shows them too.

## Architecture

* Python 3.13, standard library only: `http.server`, `sqlite3`, expat-based
  `ElementTree.iterparse`. One container runs one process.
* One background worker thread runs all downloads, playlist and guide parsing and feed builds,
  so jobs never overlap. HTTP handlers queue this work, and repeated requests merge into one job.
  The exception: a missing feed file is built before the server starts, and a failed build does
  not stop the app.
* The UI is vanilla JS and CSS with no build step (`aiolineup/static/`).
* The version tag beside the name opens the repository. Once a day the worker asks GitHub for
  the latest release (`updates.py`); when it is newer, the tag shows that version and opens its
  release notes. On phones the same links end the Settings page. A failed check is only logged,
  and `UPDATE_CHECK=false` turns the check off. Nothing updates by itself.

## Security

* **Admin UI:** signed session cookie (HttpOnly, `SameSite=Strict`, 30 days). Logins are
  rate-limited to 10 failures per 15 minutes. A sign-in also leaves a signed marker cookie for 90
  days, which signs nobody in: it gives that browser a limit of its own, while all browsers
  without one share a single limit. Signing out keeps the marker, and changing the admin password
  ends all markers. Every change needs an `X-Requested-With` header,
  and requests from another origin are refused, which blocks CSRF. Data is accepted only as a
  JSON body sent as `application/json`, and an unclear body length is refused.
* **Feeds:** only the token in the path is needed, so clients can fetch without logging in.
  Tokens are compared in constant time. Application access logs use fixed route labels,
  such as `/feed/***/playlist.m3u`, with no query strings. Application failure logs name the
  category or error type, some with file and line, never the error's text. Proxies and players can record the original URLs. [Deployment log settings](deployment.md#logs)
* **Upstream fetching (SSRF):**
  * Only `http`/`https` URLs without embedded credentials are allowed.
  * Every hop, redirects included, is resolved and refused if any of its addresses is
    non-public (unless `ALLOW_PRIVATE_SOURCES=true`). For NAT64 and other IPv6 forms that embed
    an IPv4 address, the embedded address is checked.
  * The connection is pinned to the addresses that passed the check, which defeats DNS
    rebinding.
  * At most 5 redirects are followed.
  * Size limits are enforced while downloading and again while decompressing.
* **XML:** expat loads no external entities or external DTDs and rejects entity-expansion bombs.
* **UI:** strict Content Security Policy with no inline scripts or styles. Upstream text is
  only ever inserted with `textContent`.
* **Server:** request bodies are capped at 1 MiB (12 MiB for a backup import), socket timeouts
  are 30 s, and at most 32 connections are handled at once.
* **Secrets** come only from the environment or files in the data directory.

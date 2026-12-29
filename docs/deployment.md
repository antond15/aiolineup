# Deployment

One Docker Compose service (`aiolineup`) publishes no host port: a reverse proxy or hosting panel
routes HTTPS traffic to container port 8080. The container runs as uid 10001 with
`mem_limit: 256m` and `restart: unless-stopped`. Memory use matters, because small hosts often run
other services alongside it.

## First-time setup

[Coolify](https://coolify.io) is one example host. Any other Docker host works too (see the
README's Quick start).

1. In Coolify, create a resource from the repository with the **Docker Compose** build pack and
   `docker-compose.yml`.
2. Set the domain on the `aiolineup` service to `https://aiolineup.example.com`.
3. Deploy. Coolify generates `SERVICE_PASSWORD_ADMIN` (admin password) and
   `SERVICE_HEX_64_FEEDTOKEN` (the feed URL secret a new install starts with); both persist across
   redeploys. The proxy routes
   to port 8080 through `SERVICE_URL_AIOLINEUP_8080`, and its plain sibling
   `SERVICE_URL_AIOLINEUP` (without the port) is passed to the app as `PUBLIC_URL` so the UI shows
   the public feed URLs.
4. Sign in; the Overview page shows the feed URLs to add to your player (see README, "Using the
   feeds"). Other variables are listed in the README's configuration table.

## Updating

Pull the new version (or point the host at the branch), rebuild the image and redeploy. Schema
migrations run on startup; downgrades are not supported (see Migrations). Afterwards check
`GET /health` and the Overview page.

## Migrations

The SQLite schema is versioned with `PRAGMA user_version`; `db.py` migrates on startup. There is
no separate migration step, and a downgrade is not supported. Each upgrade runs in one
transaction, so a failed one keeps the old data and schema version (new empty tables may already
have been added) and the app does not start. Schema 6 (channel
numbers) makes the number required: an older image on a v6 file cannot select channels, so a
rollback past it needs a copy of `/data` taken before the upgrade. Schema 8 rebuilds the `sources`
table, which four tables reference, so the upgrade runs with foreign keys off (switched off before
its transaction opens) and checks the references before it commits. Schema 9 moves the feed token
into the database: the first start copies it from `FEED_TOKEN`, else from `/data/feed_token`, so the
feed URLs stay the same. After that neither is read. An older image on a v9 file still uses them,
so a rollback brings a replaced token back. When updating from an older version, replace the feed
links only after the old container has stopped, because it accepts the old token until then.

## Healthchecks

`GET /health` from inside the container every 30 s (5 s timeout, 30 s start period, 3 retries),
defined in both the `Dockerfile` and `docker-compose.yml`. Both use the container's `PORT`, by
default 8080.

## Logs

AIOLineup writes application logs to the container's standard streams. At `LOG_LEVEL=INFO`
(the default), each final HTTP response records the socket peer IP, method, fixed route label and
status. The peer may be the proxy. Recognized feed paths use `/feed/***/` and the feed filename;
catch-up requests use `/feed/***/catchup`, without the ids, the query or the address they redirect
to (which holds the provider login).
Unknown fields use `-`. Request and worker diagnostics use fixed messages, source IDs when
available, and the failure's category or error type, even at `DEBUG`. Unexpected, database and
I/O failures add the file and line in AIOLineup's code, for example `EOFError at engine.py:225 >
fetch.py:401`. The error's text is never logged. Admin status can still include upstream error
details, with the existing Xtream password masking.

### Coolify proxy logs

The proxy receives the original URL before AIOLineup can label it. Traefik or Caddy access
logs, proxy error and debug logs, upstream gateways and log collectors may record it.
AIOStreams and players may also record feed or direct playback URLs.

1. In Coolify, open the target server's **Proxy → Configuration**. Identify the running
   proxy type and version from its image and version output. Inspect the active configuration
   for AIOLineup's host and aliases, HTTPS routes, HTTP redirect routes, and fallback or error
   handlers. Check the proxy's runtime log level and every output that receives its logs.
   [Coolify proxy overview](https://coolify.io/docs/core/networking/proxy/overview)
2. **Traefik.** On versions that support router-level access log settings (v3.3 and later), set
   `traefik.http.routers.<actual-router-name>.observability.accessLogs=false` on each
   applicable Docker router. For a file-provider router, use `observability.accessLogs: false`
   inside that router. Use the existing router names from Coolify's generated configuration so
   the setting applies to the actual routes. Include separate HTTP redirect routers, if present.
   An entry-point redirect can use an internal router, so check the installed version's
   `accessLog.addInternals` setting and test that path separately. Keep the shared access-log
   configuration for other apps. [Traefik v3.3 router observability](https://doc.traefik.io/traefik/v3.3/reference/routing-configuration/http/router/observability/)
3. **Caddy.** For a dedicated AIOLineup site, remove any site-specific `log` directive that
   enables access logging there, for example a resource label such as `caddy_0.log.output`.
   If a shared logger covers the site, use a host-scoped `log_skip` in the matching site or
   route where the installed build supports it. The directive was named `skip_log` before
   Caddy 2.8. Use the resource's managed configuration and inspect the effective Caddy config
   after adaptation. Test automatic HTTP redirects and error handlers separately because they
   can run outside the site route. Preserve logging for other sites.
   [Coolify Caddy configuration](https://coolify.io/docs/core/networking/proxy/caddy/overview)
   [Caddy log_skip](https://caddyserver.com/docs/caddyfile/directives/log_skip)

Verify in an isolated proxy and app setup with synthetic data before relying on the settings.
Use a unique fake feed token and query marker, and check both raw and percent-encoded forms.
Exercise successful and refused feeds, HTTP redirects, HTTPS, malformed requests and
proxy-generated errors. Check the application output separately from proxy access logs,
proxy error and debug output, and downstream collectors. Check the runtime log level used in
production as well as any debug logging you intend to use. As positive controls, confirm
AIOLineup emits its fixed route and status and that an unrelated route with access logging
enabled still reaches the expected proxy sink. Check response statuses too, so a dropped
request cannot pass the test. Treat unsupported settings, untested outputs and routes that
bypass the configured handler as uncovered until verified.

## Backups

All state is in the data volume (`/data`): the SQLite database (sources, selections, EPG
mappings, settings, the feed token), `session_secret`, cached raw guides and the
generated feeds. The app limits the database files to its own user (mode 0600). A refresh cannot
rebuild the database or the secret: a lost database changes the feed URLs, and a lost
`session_secret` only signs you out and forgets the browsers that have signed in before.

Settings → Backup keeps the admin's own work as one JSON file (manual backups only):

- **Export:** "Export backup" downloads `aiolineup-backup-YYYY-MM-DD.json`. It is read in one
  transaction, so it is consistent while a refresh runs.
- **Import:** "Import backup…" picks such a file. The server checks it first and writes
  nothing; the panel shows the date, the counts (sources, channels, guide mappings, settings)
  and asks to confirm. "Replace with backup" then replaces all current sources, channels and
  settings in one transaction (a file with any bad row is refused whole, naming the row), clears
  the cached playlists, guides and stats, and queues a refresh of every enabled source, then the
  feeds are rebuilt. It is refused with "A refresh is running" while the worker has a job; try
  again when it finishes. The file may be up to 12 MiB (a real one is tens of KiB). An export over
  that is refused with a message instead of downloaded, because no import would take it.
- **What the file holds:** sources (id, kind, name, URL, enabled, priority, created time, and the
  Xtream login, provider key, guide switch and time zone),
  selected channels (with their numbers and the time they were added), own categories, names
  and logos, saved stream order and on/off (these name stream URLs), guide mappings and
  settings. It holds no cache, stats, feed token, admin password or session secret.
- **Logins of sources.** Source URLs are exported exactly, so a login or key in a source's query
  string is in the file, and so are the username and password of an Xtream source. Keep the file private, like the feed URLs.
- **Versions.** The file has format version 3. Version 1 and 2 files still import; an older AIOLineup
  refuses a version 3 file.
- **Keep the feed URLs.** The feed token is not in the file. It is the long part after `/feed/` in
  the feed URLs. Set `FEED_TOKEN` (with the Compose file, `SERVICE_HEX_64_FEEDTOKEN`) to it before
  the first start of a new deployment, or the feed URLs change and must be entered again in
  AIOStreams, which then sees new channels. The variable counts only while the database has no token.
  After replacing the feed links it still holds the replaced token, so put the new one there before
  you rebuild a lost server, or the old links work again. The tvg-ids in the feeds follow the order
  channels were added, which the file keeps (`added_at`), so they survive.
- **Memory:** `scripts/measure_memory.py <backup.json>` runs the import and an export into a
  throwaway database. In one measurement (2026-12-26), an 11.9 MiB file of 213 000 one-word
  category rows peaked at 114 MiB RSS (interpreter baseline 26 MiB) and took 2.0 s to read, check
  and apply. This is one measurement, not a worst case; the container's limit is 256 MiB. Rows are
  held as tuples and each section of the parsed file is freed once it is checked.

The data volume itself is not backed up by the service. If it is lost: deploy a fresh instance
with the same environment variables (check `FEED_TOKEN`, above), sign in, and import the last exported file; the refresh that
follows fetches the sources again.

## Trying the stack locally

```sh
cp .env.example .env    # set SERVICE_PASSWORD_ADMIN
docker compose up -d --build    # add ports: ["127.0.0.1:8080:8080"] to reach it from the host
```

-- db.SCHEMA as it was at schema version 9.
CREATE TABLE IF NOT EXISTS sources (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('m3u', 'xmltv', 'xtream')),
    name TEXT NOT NULL,
    url TEXT NOT NULL,  -- xtream: the server's base address, never with the login
    enabled INTEGER NOT NULL DEFAULT 1,
    priority INTEGER NOT NULL DEFAULT 100,
    created_at REAL NOT NULL,
    last_attempt REAL,
    last_success REAL,
    last_error TEXT,
    etag TEXT,
    last_modified TEXT,
    item_count INTEGER NOT NULL DEFAULT 0,
    size_bytes INTEGER NOT NULL DEFAULT 0,
    fragment_key TEXT,
    -- The rest is for xtream sources only (NULL or 0 on the others).
    username TEXT,
    password TEXT,  -- sent to the provider, never shown by the API or logged
    provider_key TEXT,  -- rules.provider_key(url) when added; part of the channel keys
    use_guide INTEGER NOT NULL DEFAULT 0,  -- take the provider's guide as well
    account TEXT,  -- JSON of what the provider last said about the account
    -- The guide has its own status: a failing guide must not mark the channels as failing.
    guide_last_attempt REAL,
    guide_last_success REAL,
    guide_last_error TEXT,
    guide_item_count INTEGER NOT NULL DEFAULT 0,
    guide_size_bytes INTEGER NOT NULL DEFAULT 0,
    guide_etag TEXT,
    guide_last_modified TEXT
);

-- Last successfully parsed playlist entries per M3U source.
CREATE TABLE IF NOT EXISTS streams (
    source_id INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    pos INTEGER NOT NULL,
    channel_key TEXT NOT NULL,
    title TEXT NOT NULL,
    url TEXT NOT NULL,
    duration TEXT NOT NULL,
    attrs TEXT NOT NULL,
    directives TEXT NOT NULL,
    PRIMARY KEY (source_id, pos)
);
CREATE INDEX IF NOT EXISTS streams_channel ON streams(channel_key);

-- Whitelist. Survives refreshes; rows stay even while a channel is missing upstream.
CREATE TABLE IF NOT EXISTS selections (
    channel_key TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    added_at REAL NOT NULL,
    -- Sets the feed order and is sent as tvg-chno; unique, gaps allowed.
    number INTEGER NOT NULL UNIQUE CHECK (number >= 1)
);

-- The admin's stream order and on/off for a selected channel, forgotten on deselect.
-- signature = m3u.signature_key(url, directives). A stream without a row goes after the
-- ranked ones in source order, on.
CREATE TABLE IF NOT EXISTS stream_prefs (
    channel_key TEXT NOT NULL,
    signature TEXT NOT NULL,
    position INTEGER NOT NULL,
    enabled INTEGER NOT NULL,
    PRIMARY KEY (channel_key, signature)
);

-- The admin's own name and logo for a channel (NULL = the source value). Kept on deselect,
-- like category_overrides and epg_mappings.
CREATE TABLE IF NOT EXISTS channel_edits (
    channel_key TEXT PRIMARY KEY,
    name TEXT,
    logo TEXT
);

-- Manual channel -> XMLTV id overrides. Empty epg_id = "no guide for this channel".
-- source_id = the guide the id was picked from: tried first, other guides follow by
-- priority (NULL = priority order only, e.g. a typed id or a deleted source).
CREATE TABLE IF NOT EXISTS epg_mappings (
    channel_key TEXT PRIMARY KEY,
    epg_id TEXT NOT NULL,
    source_id INTEGER REFERENCES sources(id) ON DELETE SET NULL
);

-- The admin's own categories for a channel (1 to 8, in order); together they replace its
-- source categories in the app and are the group-title in the playlist feed. Keyed like
-- selections, so they survive refreshes. No rows = the source categories.
CREATE TABLE IF NOT EXISTS category_overrides (
    channel_key TEXT NOT NULL,
    position INTEGER NOT NULL CHECK (position >= 1),  -- the admin's order, 1 first
    category TEXT NOT NULL,
    PRIMARY KEY (channel_key, position)
);

-- Channel index of the last successfully parsed version of each XMLTV source.
CREATE TABLE IF NOT EXISTS epg_channels (
    source_id INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    epg_id TEXT NOT NULL,
    epg_id_lc TEXT NOT NULL,
    display_name TEXT NOT NULL,
    programmes INTEGER NOT NULL DEFAULT 0,
    first_start INTEGER,  -- programme time span of every id in the guide
    last_stop INTEGER,
    PRIMARY KEY (source_id, epg_id_lc)
);
CREATE INDEX IF NOT EXISTS epg_channels_lc ON epg_channels(epg_id_lc);

-- Programmes of every guide channel from scan time to 48 hours later, for "now playing".
CREATE TABLE IF NOT EXISTS epg_schedule (
    source_id INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    epg_id_lc TEXT NOT NULL,
    start INTEGER NOT NULL,
    stop INTEGER NOT NULL,
    title TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS epg_schedule_ch ON epg_schedule(source_id, epg_id_lc, start);

-- Languages from the iptv-org API, keyed by lowercase tvg-id (with and without @feed).
CREATE TABLE IF NOT EXISTS meta_languages (
    tvg_id_lc TEXT PRIMARY KEY,
    languages TEXT NOT NULL
);

-- The secrets in the feed URLs, one row per consumer (feed_tokens.py; for now one row).
CREATE TABLE IF NOT EXISTS feed_tokens (
    id INTEGER PRIMARY KEY,
    token TEXT NOT NULL UNIQUE,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

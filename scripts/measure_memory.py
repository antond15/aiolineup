#!/usr/bin/env python3
"""Measure time and peak RSS of one refresh path, in a fresh process.

    python scripts/measure_memory.py path/to/guide.xml.gz [comma,separated,ids]
    python scripts/measure_memory.py path/to/playlist.m3u[8][.gz]
    python scripts/measure_memory.py path/to/aiolineup-backup.json
    python scripts/measure_memory.py path/to/live-streams.json

A .json file holding an array is an Xtream `get_live_streams` answer: it runs the channel refresh
of an xtream source on a local copy. A backup (.json) runs the import the server runs (parse,
check, apply) into a throwaway database, then an export. An XMLTV guide runs the scan the server
runs, then builds the output guide for the given ids with 30 days of catch-up history; a playlist
(.m3u, .m3u8, optionally .gz) runs the whole M3U refresh (download from a local
copy, parse, insert) into a throwaway database.
"""

import gzip
import os
import resource
import shutil
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from aiolineup import xmltv  # noqa: E402
from aiolineup.engine import AIOSTREAMS_GUIDE_BYTES, AIOSTREAMS_PROGRAMMES  # noqa: E402


def rss_mib() -> float:
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024


def measure_playlist(playlist: Path) -> None:
    from aiolineup import config, fetch
    from aiolineup.db import Database
    from aiolineup.engine import Engine

    with tempfile.TemporaryDirectory() as tmp:
        os.environ.update(DATA_DIR=tmp, ADMIN_PASSWORD="measure-only", FEED_TOKEN="m" * 20)
        cfg = config.load()
        db = Database(cfg.db_path)
        engine = Engine(cfg, db)
        with db.conn() as c:
            c.execute(
                "INSERT INTO sources (id, kind, name, url, created_at)"
                " VALUES (1, 'm3u', 'measure', 'https://example.invalid/p.m3u', 0)"
            )

        def local_copy(url, dest, **kwargs):
            shutil.copyfile(playlist, dest)
            return fetch.FetchResult(None, None, playlist.stat().st_size)

        fetch.download_to_file = local_copy
        # The cap applies to the expanded text, so count that, one chunk at a time.
        opener = gzip.open if playlist.suffix.lower() == ".gz" else open
        with opener(playlist, "rb") as fh:
            expanded = sum(len(chunk) for chunk in iter(lambda: fh.read(1 << 20), b""))
        cfg_limit = max(cfg.m3u_max_bytes, expanded)
        object.__setattr__(cfg, "m3u_max_bytes", cfg_limit)
        before = rss_mib()
        started = time.monotonic()
        changed = engine.refresh_m3u(db.one("SELECT * FROM sources WHERE id = 1"))
        elapsed = time.monotonic() - started
        src = db.one("SELECT * FROM sources WHERE id = 1")
        print(f"playlist:         {playlist} ({playlist.stat().st_size / 2**20:.1f} MiB on disk)")
        print(
            f"stored:           {src['item_count']} entries (stored: {changed}, error: {src['last_error']})"
        )
        print(f"time:             {elapsed:.1f} s")
        print(f"peak RSS:         {rss_mib():.1f} MiB (interpreter baseline {before:.1f} MiB)")
        db.close()
        if not src["last_success"]:  # last_error alone may only report skipped entries
            raise SystemExit(f"Refresh failed: {src['last_error']}")


def measure_channel_list(path: Path) -> None:
    from aiolineup import config, fetch
    from aiolineup.db import Database
    from aiolineup.engine import Engine

    with tempfile.TemporaryDirectory() as tmp:
        os.environ.update(DATA_DIR=tmp, ADMIN_PASSWORD="measure-only", FEED_TOKEN="m" * 20)
        cfg = config.load()
        db = Database(cfg.db_path)
        engine = Engine(cfg, db)
        with db.conn() as c:
            c.execute(
                "INSERT INTO sources (id, kind, name, url, created_at, username, password,"
                " provider_key) VALUES (1, 'xtream', 'measure', 'https://example.invalid', 0,"
                " 'u', 'p', 'example.invalid')"
            )

        def local_copy(url, dest, **kwargs):
            if url.endswith("get_live_streams"):
                shutil.copyfile(path, dest)
            elif url.endswith("get_live_categories"):
                Path(dest).write_text("[]")
            else:
                Path(dest).write_text('{"user_info": {"auth": 1, "status": "Active"}}')
            return fetch.FetchResult(None, None, Path(dest).stat().st_size)

        fetch.download_to_file = local_copy
        object.__setattr__(cfg, "m3u_max_bytes", max(cfg.m3u_max_bytes, path.stat().st_size))
        before = rss_mib()
        started = time.monotonic()
        changed = engine.refresh_xtream(db.one("SELECT * FROM sources WHERE id = 1"))
        elapsed = time.monotonic() - started
        src = db.one("SELECT * FROM sources WHERE id = 1")
        print(f"channel list:     {path} ({path.stat().st_size / 2**20:.1f} MiB on disk)")
        print(f"stored:           {src['item_count']} channels (error: {src['last_error']})")
        print(f"time:             {elapsed:.1f} s")
        print(f"peak RSS:         {rss_mib():.1f} MiB (interpreter baseline {before:.1f} MiB)")
        db.close()
        if not changed:
            raise SystemExit(f"Refresh failed: {src['last_error']}")


def measure_backup(path: Path) -> None:
    import json

    from aiolineup import backup, config
    from aiolineup.db import Database
    from aiolineup.engine import Engine

    with tempfile.TemporaryDirectory() as tmp:
        os.environ.update(DATA_DIR=tmp, ADMIN_PASSWORD="measure-only", FEED_TOKEN="m" * 20)
        cfg = config.load()
        db = Database(cfg.db_path)
        engine = Engine(cfg, db)
        before = rss_mib()
        started = time.monotonic()
        with open(path, "rb") as fh:
            doc = json.loads(fh.read())  # what the server does with the request body
        parsed = backup.check(doc)
        del doc
        refreshing = backup.apply(engine, parsed)
        elapsed = time.monotonic() - started
        print(f"backup:           {path} ({path.stat().st_size / 2**20:.1f} MiB on disk)")
        print(f"imported:         {parsed.summary()['counts']}, {refreshing} sources to refresh")
        print(f"time:             {elapsed:.1f} s (check + apply)")
        print(f"peak RSS:         {rss_mib():.1f} MiB (interpreter baseline {before:.1f} MiB)")
        del parsed  # the server has dropped it by the time anyone exports
        with tempfile.TemporaryFile() as out:
            backup.export(db, out)
            print(f"export:           {out.tell() / 2**20:.1f} MiB written")
            print(f"peak RSS:         {rss_mib():.1f} MiB after export")
        db.close()


def main() -> None:
    if len(sys.argv) < 2:
        raise SystemExit(__doc__)
    guide = Path(sys.argv[1])
    if guide.suffix.lower() == ".json":
        with open(guide, "rb") as fh:  # a backup is an object, a channel list an array
            is_list = fh.read(64).lstrip().startswith(b"[")
        return (measure_channel_list if is_list else measure_backup)(guide)
    if guide.name.lower().removesuffix(".gz").endswith((".m3u", ".m3u8")):
        return measure_playlist(guide)
    wanted = {
        xmltv.norm_id(i) for i in (sys.argv[2] if len(sys.argv) > 2 else "").split(",") if i.strip()
    }
    before = rss_mib()
    started = time.monotonic()
    with tempfile.TemporaryDirectory() as tmp:
        sched = Path(tmp) / "schedule.jsonl"
        result = xmltv.scan(
            guide, wanted, Path(tmp) / "fragment.xml", 4 * 1024**3, schedule_path=sched
        )
        with open(sched, encoding="utf-8") as fh:
            sched_lines = sum(1 for _ in fh)
        sched_bytes = sched.stat().st_size
        elapsed = time.monotonic() - started
        scan_peak = rss_mib()
        now = int(time.time())
        started = time.monotonic()
        built = xmltv.assemble(
            [(1, Path(tmp) / "fragment.xml")],
            {(1, i): [i] for i in wanted},
            [xmltv.OutputChannel(i, i) for i in sorted(wanted)],
            Path(tmp) / "epg.xml",
            Path(tmp) / "epg.xml.gz",
            not_before=now - 6 * 3600,
            not_after=None,
            history=xmltv.History(
                {i: now - 30 * 86400 for i in wanted},
                now,
                AIOSTREAMS_PROGRAMMES,
                AIOSTREAMS_GUIDE_BYTES,
            ),
        )
        assemble_time = time.monotonic() - started
    print(f"guide:            {guide} ({guide.stat().st_size / 2**20:.1f} MiB on disk)")
    print(f"decompressed:     {result.decompressed_bytes / 2**20:.1f} MiB")
    print(f"channels indexed: {len(result.index)}")
    print(
        f"programmes:       {sum(e.programmes for e in result.index.values())} total, {result.kept} kept"
    )
    print(f"schedule (48 h):  {sched_lines} programmes, {sched_bytes / 2**20:.1f} MiB as text")
    print(f"time:             {elapsed:.1f} s")
    print(f"peak RSS:         {scan_peak:.1f} MiB (interpreter baseline {before:.1f} MiB)")
    print(
        f"output guide:     {built.programmes} programmes, {built.size_bytes / 2**20:.1f} MiB"
        f" (history cut: {built.history_cut}), {assemble_time:.1f} s"
    )
    print(f"peak RSS:         {rss_mib():.1f} MiB with the output guide built (scan included)")


if __name__ == "__main__":
    main()

"""Local karaoke metadata and bounded, channel-scoped YouTube lookups."""
import asyncio
import json
import logging
import re
import time
import unicodedata
from urllib.parse import quote

from ..ytdlp_runner import YtDlpBusyError
from ..models import SearchResponse, TrackSearchResult
from .base import youtube_thumbnail_url
from .karaoke import STARTERS

log = logging.getLogger(__name__)
DAY = 86400
SCHEMA = """
CREATE TABLE IF NOT EXISTS karaoke_tracks(
    source TEXT, video TEXT, title TEXT, words TEXT, duration INTEGER, channel TEXT, owner TEXT,
    PRIMARY KEY(source, video));
CREATE TABLE IF NOT EXISTS karaoke_names(source TEXT PRIMARY KEY, name TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS karaoke_counts(source TEXT PRIMARY KEY, total INTEGER, checked INTEGER);
CREATE TABLE IF NOT EXISTS karaoke_sync(source TEXT PRIMARY KEY, updated INTEGER, full_scan INTEGER);
"""


def words(text):
    plain = unicodedata.normalize('NFKD', text.casefold())
    plain = ''.join(c for c in plain if not unicodedata.combining(c) and c not in "'’")
    return ' '.join(re.findall(r'[^\W_]+', plain))


def channel_url(source):
    key = STARTERS.get(source, source)
    path = quote(key, safe='@') if key.startswith('@') else 'channel/' + key
    return 'https://www.youtube.com/' + path


def parse(source, output, *, uploads):
    for line in output.splitlines():
        yield from parse_entry(source, json.loads(line), uploads=uploads)


def parse_entry(source, item, *, uploads):
    expected = STARTERS.get(source, source)
    owner = item.get('channel_id')
    handle = item.get('uploader_id')
    # The uploads tab omits per-video identity. Search results may include
    # recommendations, so never trust the enclosing playlist alone there.
    if uploads and not owner and not handle:
        owner = item.get('playlist_channel_id')
        handle = item.get('playlist_uploader_id')
    if expected.startswith('@'):
        if not handle and owner and owner == item.get('playlist_channel_id'):
            handle = item.get('playlist_uploader_id')
        if (handle or '').casefold() != expected:
            return
    elif owner != expected:
        return
    video, title = item.get('id'), item.get('title')
    if not title or not re.fullmatch('[A-Za-z0-9_-]{11}', video or ''):
        return
    duration = int(item.get('duration') or 0)
    if (duration > 900 or '/shorts/' in (item.get('url') or '') or '#shorts' in title.casefold()
            or item.get('live_status') in ('is_live', 'is_upcoming')):
        return
    channel = item.get('channel') or item.get('playlist_channel') or source
    yield (source, video, title, words(title), duration, channel, owner)


def track(row, cached):
    source, video, title, _, duration, channel, owner = row
    return TrackSearchResult(
        id='youtube:' + video, provider='karaoke', videoId=video, title=title,
        channelName=channel, channelUrl=channel_url(owner or source),
        durationSeconds=duration or None, durationText=f'{duration//60}:{duration%60:02d}' if duration else None,
        thumbnailUrl=youtube_thumbnail_url(video), watchUrl='https://www.youtube.com/watch?v=' + video,
        cached=cached)


class KaraokeCatalogue:
    def __init__(self, library):
        self.library = library
        self.active = None
        self.scanned = 0
        self.target = None
        self.counting = set()
        self.failed = {}
        self.recent = {}
        self.worker = None
        self.lock = asyncio.Lock()
        self.slots = asyncio.Semaphore(3)

    async def restart(self):
        async with self.lock:
            if self.worker and not self.worker.done():
                self.worker.cancel()
                await asyncio.gather(self.worker, return_exceptions=True)
                self.worker = None
            self.failed.clear()
            if self.library.search_source() == 'karaoke':
                self.worker = asyncio.create_task(self.run())

    def dates(self):
        with self.library.db() as db:
            return {s: (updated, full) for s, updated, full in db.execute('SELECT * FROM karaoke_sync')}

    def counts(self):
        with self.library.db() as db:
            return {s: (n, checked) for s, n, checked in db.execute('SELECT * FROM karaoke_counts')}

    def remember_name(self, source, name):
        if source in STARTERS or not name or name == source:
            return
        with self.library.db() as db:
            db.execute('INSERT OR REPLACE INTO karaoke_names VALUES (?,?)', (source, name))

    def display_names(self, sources):
        # Keep saved handles/IDs stable. Existing catalogues already have verified
        # uploader names on their tracks, even before the first count refresh.
        with self.library.db() as db:
            names = dict(db.execute('SELECT source, name FROM karaoke_names'))
            for source in sources:
                if source in STARTERS or source in names:
                    continue
                row = db.execute("""SELECT channel FROM karaoke_tracks
                    WHERE source=? AND channel<>source AND channel<>'' LIMIT 1""", (source,)).fetchone()
                if row:
                    names[source] = row[0]
        return names

    async def upload_count(self, source):
        # YouTube's Videos playlist provides a count without enumerating the channel.
        key = STARTERS.get(source, source)
        if key.startswith('@'):
            output = await self.library.runner.channel_metadata(channel_url(source) + '/videos', limit=1)
            item = json.loads(output)
            if (item.get('playlist_uploader_id') or '').casefold() != key:
                raise ValueError('Channel handle mismatch')
            self.remember_name(source, item.get('playlist_channel'))
            key = item.get('playlist_channel_id')
        if not re.fullmatch('UC[A-Za-z0-9_-]{22}', key or ''):
            raise ValueError('Missing channel ID')
        url = 'https://www.youtube.com/playlist?list=UULF' + key[2:]
        item = json.loads(await self.library.runner.channel_metadata(url, limit=1, timeout=25))
        total = item.get('playlist_count')
        if item.get('playlist_channel_id') != key or type(total) is not int or total <= 0:
            raise ValueError('No verified video count')
        self.remember_name(source, item.get('playlist_channel'))
        return total

    async def check_counts(self, sources):
        previous = self.counts()
        slots = asyncio.Semaphore(2)

        async def check(source):
            total, checked = previous.get(source, (None, 0))
            if time.time() - checked < (DAY if total else 1800):
                return
            async with slots:
                self.counting.add(source)
                try:
                    total = await self.upload_count(source)
                except Exception as exc:
                    log.warning('Video count unavailable for %s: %s', source, exc)
                    total = None
                finally:
                    self.counting.discard(source)
                with self.library.db() as db:
                    db.execute('INSERT OR REPLACE INTO karaoke_counts VALUES (?,?,?)',
                               (source, total, int(time.time())))

        async with asyncio.TaskGroup() as group:
            for source in sources:
                group.create_task(check(source))

    def status(self, sources, disabled=()):
        dates = self.dates()
        with self.library.db() as db:
            counts = dict(db.execute('SELECT source, count(*) FROM karaoke_tracks GROUP BY source'))
        totals = self.counts()
        names = self.display_names([*sources, *disabled])
        channels = {}
        now = time.time()
        for source in [*sources, *disabled]:
            updated, full = dates.get(source, (0, None))
            if source in disabled:
                state = 'disabled'
            elif source in self.counting:
                state = 'counting'
            elif source == self.active:
                state = 'scanning'
            elif source in self.failed:
                state = 'retry'
            elif not full or now - updated >= DAY or now - full >= 30 * DAY:
                state = 'queued'
            else:
                state = 'synced'
            channels[source] = {'state': state, 'videos': counts.get(source, 0)}
            if source in names:
                channels[source]['displayName'] = names[source]
            if source in totals:
                channels[source]['total'] = totals[source][0]
            if state == 'scanning':
                channels[source].update(scanned=self.scanned, target=self.target)
        return {'channels': channels, 'active': self.active, 'failed': [s for s in sources if s in self.failed],
                'tracks': sum(counts.get(s, 0) for s in sources),
                'indexed': sum(bool(dates.get(s, (0, 0))[1]) for s in sources),
                'total': len(sources)}

    def store(self, source, rows, *, full=False, sync=False):
        with self.library.db() as db:
            if full:
                db.execute('DELETE FROM karaoke_tracks WHERE source=?', (source,))
            db.executemany('INSERT OR REPLACE INTO karaoke_tracks VALUES (?,?,?,?,?,?,?)', rows)
            if sync:
                now = int(time.time())
                db.execute('''INSERT INTO karaoke_sync VALUES (?,?,?) ON CONFLICT(source)
                    DO UPDATE SET updated=excluded.updated,
                    full_scan=coalesce(excluded.full_scan,karaoke_sync.full_scan)''',
                    (source, now, now if full else None))

    async def sync(self, source, full):
        self.scanned = 0
        total = self.counts().get(source, (None, 0))[0]
        self.target = total if full else min(100, total or 100)
        rows = []

        async def collect(line):
            item = json.loads(line)
            self.scanned += 1
            total = item.get('playlist_count')
            if isinstance(total, int) and total > 0:
                self.target = total if full else min(100, total)
            before = len(rows)
            rows.extend(parse_entry(source, item, uploads=True))
            # Publish verified batches immediately. Only prune old entries after success.
            if full and len(rows) > before and len(rows) % 100 == 0:
                await asyncio.to_thread(self.store, source, rows[-100:])

        await self.library.runner.channel_metadata(
            channel_url(source) + '/videos', limit=None if full else 100,
            timeout=900 if full else 40, on_entry=collect)
        if not rows:
            raise ValueError('No verified uploads')
        await asyncio.to_thread(self.store, source, rows, full=full, sync=True)
        self.remember_name(source, rows[0][5])

    async def run(self):
        # Seed all channels before fetching older uploads from large catalogues.
        while True:
            try:
                sources = self.library.karaoke_channels()
                await self.check_counts(sources)
                dates = self.dates()
                now = time.time()
                due = [s for s in sources if now - self.failed.get(s, 0) > 1800]
                fresh = [s for s in due if now - dates.get(s, (0, 0))[0] >= DAY]
                deep = [s for s in due if now - (dates.get(s, (0, 0))[1] or 0) >= 30 * DAY]
                if not (fresh or deep):
                    await asyncio.sleep(60)
                    continue
                self.active = source = (fresh or deep)[0]
                try:
                    await self.sync(source, full=not fresh)
                    self.failed.pop(source, None)
                except YtDlpBusyError:
                    self.active = None
                    await asyncio.sleep(10)
                except Exception:
                    self.failed[source] = time.time()
                    log.exception('Karaoke catalogue sync failed for %s', source)
                finally:
                    self.active = None
            except Exception:
                log.exception('Could not schedule karaoke catalogue sync')
                await asyncio.sleep(60)
            await asyncio.sleep(2)

    def local(self, sources, terms):
        marks = ','.join('?' for _ in sources)
        filters = ' AND '.join('instr(words, ?) > 0' for _ in terms)
        with self.library.db() as db:
            return db.execute(f'SELECT * FROM karaoke_tracks WHERE source IN ({marks}) AND {filters}',
                              [*sources, *terms]).fetchall()

    async def search(self, query, limit, timeout):
        sources = self.library.karaoke_channels()
        terms = [t for t in words(query).split() if t != 'karaoke']
        if not terms:
            return SearchResponse(query=query, provider='karaoke', cached=True, results=[])
        dates = self.dates()
        now = time.time()
        key = ' '.join(terms)
        # Completed, current upload lists are searchable without network access.
        pending = [s for s in sources if (not dates.get(s, (0, 0))[1] or now - dates[s][0] >= DAY)
                   and self.recent.get((s, key), 0) < now - 900]
        done = set()

        async def lookup(source):
            async with self.slots:
                try:
                    output = await self.library.runner.channel_metadata(
                        channel_url(source) + '/search?query=' + quote(key, safe=''), limit=10)
                    rows = list(parse(source, output, uploads=False))
                    await asyncio.to_thread(self.store, source, rows)
                    done.add(source)
                    self.recent[source, key] = time.time()
                except Exception as exc:
                    log.warning('Karaoke search failed for %s: %s', source, exc)

        if pending:
            self.recent = {k: t for k, t in self.recent.items() if t > now - 900}
            try:
                async with asyncio.timeout(timeout):
                    async with asyncio.TaskGroup() as group:
                        for source in pending:
                            group.create_task(lookup(source))
            except TimeoutError:
                log.warning('Karaoke search deadline reached after %d/%d channels', len(done), len(pending))
        local = await asyncio.to_thread(self.local, sources, terms)

        def rank(row):
            title = row['words']
            return (not all(t in title.split() for t in terms), key not in title,
                    len(title), title, row['video'])

        results, seen = [], set()
        for row in sorted(local, key=rank):
            if row['video'] not in seen:
                results.append(track(row, not pending))
                seen.add(row['video'])
                if len(results) == limit:
                    break
        failed = not results and bool(pending) and not done
        return SearchResponse(query=query, provider='karaoke', cached=not pending, results=results,
                              error='Channel search unavailable.' if failed else None)

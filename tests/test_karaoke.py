import asyncio
import json
from types import SimpleNamespace

import pytest

from backend.app.library import Library
from backend.app.search.karaoke import DEFAULT_CHANNELS, STARTERS
from backend.app.search.catalogue import channel_url
from backend.app.ytdlp_runner import YtDlpRunner


@pytest.fixture
def library(tmp_path):
    lib = Library(tmp_path / 'library', SimpleNamespace(), tmp_path)
    lib.initialize()
    lib.set_search_source('karaoke')
    return lib


def output(*rows):
    return '\n'.join(json.dumps({'title': 'Wonderwall Karaoke', **row}) for row in rows)


async def test_direct_search_is_concurrent_verified_and_cached(library, monkeypatch):
    from backend.app import main
    monkeypatch.setattr(main, 'library', library)
    calls = []
    active = peak = 0

    async def fetch(url, limit):
        nonlocal active, peak
        assert limit == 10
        calls.append(url)
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(.005)
        active -= 1
        return output(
            dict(id='aaaaaaaaaaa', channel='Sing King', channel_id='wrong'),
            dict(id='bbbbbbbbbbb', playlist_channel_id=STARTERS['Sing King']),
            dict(id='eeeeeeeeeee', title='Another song', channel_id=STARTERS['Sing King']),
            dict(id='fffffffffff', duration=1800, channel_id=STARTERS['Sing King']),
            dict(id='ggggggggggg', url='/shorts/ggggggggggg', channel_id=STARTERS['Sing King']),
            dict(id='ccccccccccc', channel='Sing King', channel_id=STARTERS['Sing King']),
            dict(id='ddddddddddd', channel='Custom', uploader_id='@MyChannel'))

    library.runner.channel_metadata = fetch
    assert (await main.vdj_source_search('Wonderwall', 25)).body.decode().splitlines()[0].startswith('ccccccccccc\t')
    assert [r.videoId for r in (await main.search('Wonderwall karaoke', 25)).results] == ['ccccccccccc']
    assert peak == 3
    assert sorted(calls) == sorted(channel_url(s) + '/search?query=wonderwall' for s in DEFAULT_CHANNELS)
    library.set_karaoke_channels(['@mychannel'])
    assert (await main.vdj_source_search('Wonderwall', 1)).body.startswith(b'ddddddddddd\t')
    assert calls[-1].endswith('/@mychannel/search?query=wonderwall')
    library.set_karaoke_channels(['KaraFun'])
    assert not (await main.vdj_source_search('Wonderwall', 25)).body.strip()


async def test_catalogue_survives_restart_refresh_and_failure(library):
    library.set_karaoke_channels(['Sing King'])
    catalogue = library.catalogue
    responses = [
        output(dict(id='aaaaaaaaaaa', playlist_channel_id=STARTERS['Sing King'])),
        output(dict(id='bbbbbbbbbbb', title='Beyoncé – Déjà Vu', duration=200, playlist_channel_id=STARTERS['Sing King'])),
        output(dict(id='ccccccccccc', playlist_channel_id='wrong')),
    ]

    async def fetch(url, limit, timeout, on_entry):
        assert url == channel_url('Sing King') + '/videos'
        assert limit == (100 if len(responses) == 3 else None)
        await on_entry(responses.pop(0))

    library.runner.channel_metadata = fetch
    await catalogue.sync('Sing King', False)
    assert library.state()['karaokeCatalogue']['indexed'] == 0
    await catalogue.sync('Sing King', True)
    with pytest.raises(ValueError):
        await catalogue.sync('Sing King', True)
    restarted = Library(library.root, None, library.ffmpeg)
    restarted.initialize()
    status = restarted.state()['karaokeCatalogue']
    assert status['tracks'] == status['indexed'] == 1
    result = await restarted.catalogue.search('deja vu beyonce', 10, 1)
    assert result.cached and result.results[0].durationSeconds == 200
    assert not (await restarted.catalogue.search('Wonderwall', 5, 1)).results
    assert not list((library.root / 'media').iterdir())


async def test_partial_search_timeout_returns_successes(library):
    library.set_karaoke_channels(['Sing King', 'KaraFun', 'Sing2Piano'])

    async def fetch(url, limit):
        if STARTERS['KaraFun'] in url:
            raise RuntimeError('offline')
        if STARTERS['Sing2Piano'] in url:
            await asyncio.Event().wait()
        return output(dict(id='aaaaaaaaaaa', channel_id=STARTERS['Sing King']))

    library.runner.channel_metadata = fetch
    result = await library.catalogue.search('Wonderwall', 10, .2)
    assert [r.videoId for r in result.results] == ['aaaaaaaaaaa']
    library.set_karaoke_channels(['KaraFun'])
    assert (await library.catalogue.search('Wonderwall', 10, .2)).error


async def test_background_sync_stops_when_source_changes(library):
    entered = asyncio.Event()
    stopped = asyncio.Event()

    async def fetch(*args, **kwargs):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    library.runner.channel_metadata = fetch
    await library.catalogue.restart()
    await asyncio.wait_for(entered.wait(), 1)
    library.set_search_source('youtube')
    await library.catalogue.restart()
    assert stopped.is_set() and library.catalogue.active is None


def test_existing_custom_selection_gets_unchecked_additions(library):
    with library.db() as db:
        db.execute("INSERT INTO config VALUES ('karaoke_channels', ?)", (json.dumps(['Sing King']),))
    assert library.karaoke_channels() == ['Sing King']
    assert library.disabled_channels() == list(DEFAULT_CHANNELS[1:])
    library.set_karaoke_channels(['Sing King'], ['Sing2Guitar'])
    assert library.disabled_channels() == ['Sing2Guitar']
    with pytest.raises(ValueError):
        library.set_karaoke_channels(['Sing King'], [STARTERS['Sing King']])


async def test_metadata_does_not_use_playback_slots(monkeypatch, tmp_path):
    runner = YtDlpRunner(tmp_path / 'yt-dlp', concurrency=1)
    async def execute(*args, **kwargs):
        assert '--flat-playlist' in args and '--print' in args
        assert runner._metadata == 1 and runner._active == 1
        return ''
    monkeypatch.setattr(runner, '_execute', execute)
    async with runner._slot(False, 1):
        await runner.channel_metadata(channel_url('KaraFun') + '/videos')
    assert runner._metadata == 0


async def test_update_preempts_full_catalogue_scan(monkeypatch, tmp_path):
    from backend.app.ytdlp_runner import YtDlpBusyError
    runner = YtDlpRunner(tmp_path / 'yt-dlp')
    entered = asyncio.Event()

    async def execute(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(runner, '_execute', execute)
    scan = asyncio.create_task(runner.channel_metadata(channel_url('KaraFun') + '/videos'))
    async with asyncio.timeout(2):
        await entered.wait()
        async with runner.exclusive():
            assert runner._metadata == 0
        with pytest.raises(YtDlpBusyError):
            await scan


async def test_per_channel_progress_counts_only_saved_videos(library):
    catalogue = library.catalogue
    library.set_karaoke_channels(['Sing King', 'KaraFun', 'Sunfly Karaoke'], ['Sing2Piano'])
    catalogue.failed['KaraFun'] = 1

    def details():
        return library.state()['karaokeCatalogue']['channels']

    assert details()['KaraFun']['state'] == 'retry'
    assert details()['Sunfly Karaoke']['state'] == 'queued'
    assert details()['Sing2Piano']['state'] == 'disabled'

    async def fetch(url, limit, timeout, on_entry):
        await on_entry(output(dict(id='aaaaaaaaaaa', playlist_channel_id=STARTERS['Sing King'])))
        assert details()['Sing King'] == dict(state='scanning', videos=0, scanned=1, target=None)
        await on_entry(output(dict(id='bbbbbbbbbbb', playlist_count=3, channel_id='other')))
        assert details()['Sing King'] == dict(state='scanning', videos=0, scanned=2, target=3)
        await on_entry(output(dict(id='ccccccccccc', playlist_count=3, playlist_channel_id=STARTERS['Sing King'])))

    catalogue.active = 'Sing King'
    library.runner.channel_metadata = fetch
    await catalogue.sync('Sing King', True)
    catalogue.active = None
    assert details()['Sing King'] == dict(state='synced', videos=2)
    library.set_karaoke_channels(['KaraFun'], ['Sing King'])
    assert details()['Sing King'] == dict(state='disabled', videos=2)
    assert library.state()['karaokeCatalogue']['tracks'] == 0


async def test_counts_precede_scans_and_publish_searchable_batches(library):
    catalogue = library.catalogue
    library.set_karaoke_channels(['Sing King', 'KaraFun'])
    channel = STARTERS['Sing King']
    calls = []

    async def fetch(url, limit, timeout, on_entry=None):
        calls.append(url)
        if limit == 1:
            assert 'playlist?list=UULF' in url
            return json.dumps(dict(playlist_count=204, playlist_channel_id=channel))
        assert limit is None
        for i in range(100):
            await on_entry(output(dict(id=f'{i:011}', channel_id=channel)))
        details = library.state()['karaokeCatalogue']['channels']['Sing King']
        assert details == dict(state='scanning', videos=100, total=204, scanned=100, target=204)
        assert len(catalogue.local(['Sing King'], ['wonderwall'])) == 100
        raise TimeoutError()

    library.runner.channel_metadata = fetch
    await catalogue.check_counts(library.karaoke_channels())
    await catalogue.check_counts(library.karaoke_channels())
    assert len(calls) == 2
    assert library.state()['karaokeCatalogue']['channels']['KaraFun']['total'] is None
    catalogue.active = 'Sing King'
    with pytest.raises(TimeoutError):
        await catalogue.sync('Sing King', True)
    assert catalogue.dates() == {}
    restarted = Library(library.root, None, library.ffmpeg)
    restarted.initialize()
    assert restarted.state()['karaokeCatalogue']['channels']['Sing King'] == dict(
        state='queued', videos=100, total=204)


async def test_count_resolves_custom_handles(library):
    async def fetch(url, limit, **kwargs):
        assert limit == 1
        if url.endswith('/@custom/videos'):
            return json.dumps(dict(playlist_uploader_id='@Custom', playlist_channel_id='UC' + 'a' * 22))
        assert url.endswith('UULF' + 'a' * 22)
        return json.dumps(dict(playlist_count=1234, playlist_channel_id='UC' + 'a' * 22))
    library.runner.channel_metadata = fetch
    assert await library.catalogue.upload_count('@custom') == 1234


async def test_display_names_preserve_existing_keys_and_refresh(library):
    source = '@musicaltheatrekaraoke'
    owner = 'UCj7S40KeV1AHEz9CEGNJ34w'
    library.set_karaoke_channels([source])
    catalogue = library.catalogue
    catalogue.store(source, [(source, 'aaaaaaaaaaa', 'Title', 'title', 180, 'CurtainUp Karaoke', owner)])
    assert library.state()['karaokeCatalogue']['channels'][source]['displayName'] == 'CurtainUp Karaoke'

    async def fetch(url, **kwargs):
        return json.dumps(dict(playlist_channel_id=owner, playlist_uploader_id=source,
                               playlist_channel='Updated name', playlist_count=25))

    library.runner.channel_metadata = fetch
    await catalogue.check_counts([source])
    library.set_karaoke_channels(['Sing King'], [source])
    restarted = Library(library.root, None, library.ffmpeg)
    restarted.initialize()
    state = restarted.state()
    assert state['karaokeDisabled'] == [source]
    info = state['karaokeCatalogue']['channels'][source]
    assert info['displayName'] == 'Updated name' and info['videos'] == 1
    assert info['state'] == 'disabled'
    assert restarted.catalogue.status([owner])['channels'][owner]['videos'] == 0

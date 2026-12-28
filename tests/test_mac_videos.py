from pathlib import Path
from types import SimpleNamespace
import xml.etree.ElementTree as ET

import pytest

from backend.app.library import Library
from backend.app.mac_videos import LIST_PATH, MacVideos

TRACK = 'abcdefghijk'
ORIGINAL = b'<?xml version="1.0" encoding="UTF-8"?>\r\n<VirtualDJ_Database Version="2025">\r\n <Song FilePath="/other.mp4" Flag="64"/>\r\n</VirtualDJ_Database>\r\n'


@pytest.fixture
def setup(tmp_path, monkeypatch):
    home = tmp_path / 'VirtualDJ'
    home.mkdir()
    db = home / 'database.xml'
    db.write_bytes(ORIGINAL)
    monkeypatch.setattr('backend.app.mac_videos.virtualdj_running', lambda: False)
    lib = Library(tmp_path / 'DJ & music', None, tmp_path, history_home=home)
    lib.mac_videos = MacVideos(home, lib.root)
    lib.initialize()
    lib.remember([SimpleNamespace(videoId=TRACK, title='Á & <test>', channelName='Artist', durationSeconds=5, thumbnailUrl='')])
    for key, name in [(TRACK, 'audio-abcdefghijk.m4a'), ('video:' + TRACK, 'video-abcdefghijk.mp4')]:
        (lib.root / 'media' / name).write_bytes(b'fixture')
        with lib.db() as connection:
            connection.execute("INSERT INTO downloads(track,state,filename) VALUES (?,'ready',?)", (key, name))
    return lib, home / LIST_PATH, db


async def test_local_videos_while_running_then_apply_tags_and_remove(setup, monkeypatch):
    lib, playlist, db = setup
    with monkeypatch.context() as patch:
        patch.setattr('backend.app.mac_videos.virtualdj_running', lambda: True)
        assert lib.refresh_local_playlist()['macVideos'] == {'count': 1, 'pending': True, 'pendingCount': 1}
        assert db.read_bytes() == ORIGINAL
    song, = ET.parse(playlist).getroot()
    assert song.get('title') == 'Á & <test>'
    assert Path(song.get('path')) == lib.media('video:' + TRACK)
    assert lib.refresh_local_playlist()['macVideos'] == {'count': 1, 'pending': False}
    assert (lib.root / 'virtualdj-backups/original.xml').read_bytes() == ORIGINAL
    tagged = db.read_bytes()
    assert b'Flag="96"' in tagged
    assert ET.parse(db).getroot()[1].get('FilePath') == song.get('path')
    lib.set_karaoke_enabled(False)
    assert db.read_bytes() == tagged.replace(b'Flag="96"', b'Flag="64"')
    assert (lib.root / 'virtualdj-backups/previous.xml').read_bytes() == tagged
    lib.set_karaoke_enabled(True)
    assert db.read_bytes() == tagged
    await lib.delete('video:' + TRACK)
    assert len(ET.parse(playlist).getroot()) == 0
    assert lib.local_playlist.status['tracks'] == 1
    assert lib.media(TRACK).exists()


@pytest.mark.parametrize('flags,expected', [(b' Flag="1088"', b' Flag="1120"'), (b'', b' Flag="96"')])
def test_preserve_cues_other_flags_and_unrelated_bytes(setup, flags, expected):
    lib, playlist, db = setup
    path = str(lib.media('video:' + TRACK)).replace('&', '&amp;').encode()
    def content(attr):
        return (b'<VirtualDJ_Database><Song' + attr + b' FilePath="' + path +
                b'"><Poi Name="cue" Pos="1.0" /></Song><!--keep--></VirtualDJ_Database>')
    db.write_bytes(content(flags))
    lib.refresh_local_playlist()
    assert db.read_bytes() == content(expected)
    stamp = db.stat().st_mtime_ns
    lib.refresh_local_playlist()
    assert db.stat().st_mtime_ns == stamp


def test_preserve_edited_mylist(setup):
    lib, playlist, db = setup
    playlist.write_bytes(b'<VirtualFolder><song path="mine"/></VirtualFolder>')
    assert lib.refresh_local_playlist()['macVideos']['error']
    assert b'mine' in playlist.read_bytes()
    assert db.read_bytes() == ORIGINAL


def test_refuse_corrupt_database_and_racing_virtualdj_start(setup, monkeypatch):
    lib, playlist, db = setup
    db.write_bytes(b'<broken')
    assert lib.refresh_local_playlist()['macVideos']['error']
    assert db.read_bytes() == b'<broken'
    db.write_bytes(ORIGINAL)
    answers = iter([False, True])
    monkeypatch.setattr('backend.app.mac_videos.virtualdj_running', lambda: next(answers))
    assert lib.refresh_local_playlist()['macVideos']['error']
    assert db.read_bytes() == ORIGINAL


def test_filed_videos_stay_out_of_youtube_after_restart_and_new_download(setup):
    lib, playlist, db = setup
    lib.refresh_local_playlist()
    brand = playlist.with_name('Brand.vdjfolder')
    brand.write_bytes(playlist.read_bytes())
    original = brand.read_bytes()
    playlist.write_bytes(b'<VirtualFolder />')
    lib.mac_videos = MacVideos(db.parent, lib.root)
    assert lib.refresh_local_playlist()['macVideos']['count'] == 0
    added = lib.root / 'media/video-12345678901.mp4'
    added.write_bytes(b'fixture')
    with lib.db() as connection:
        connection.execute("INSERT INTO downloads(track,state,filename) VALUES ('video:12345678901','ready',?)", (added.name,))
    assert lib.refresh_local_playlist()['macVideos']['count'] == 1
    song, = ET.parse(playlist).getroot()
    assert song.get('path') == str(added)
    assert brand.read_bytes() == original
    assert not (db.parent / 'MyLists').exists()


def test_existing_youtube_folder_untouched(setup):
    lib, playlist, db = setup
    (lib.root / 'youtube-downloads.json').unlink()
    original = playlist.read_bytes()
    assert lib.refresh_local_playlist()['macVideos']['error']
    assert playlist.read_bytes() == original


@pytest.mark.parametrize('channel,expected', [
    ('Sing King Karaoke', 'SingKing'), ('SingKing', 'SingKing'),
    ('Mr. Entertainer Karaoke', 'MrEntertainer'), ('MrEntertainer', 'MrEntertainer'),
    ('KaraFun Karaoke', 'Karafun'), ('KaraFun - Official', 'Karafun'),
    ('Zoom Karaoke Official', 'Zoom Karaoke'), ('Other Channel', 'Other Channel'),
    ('../../other', 'Youtube'), ('N/A', 'Youtube'), ('', 'Youtube'),
])
def test_channel_names(channel, expected):
    from backend.app.mac_videos import brand_name
    assert brand_name(channel, 'Artist') == expected


def test_migrate_existing_youtube_list_to_brand_and_keep_manual_moves(setup):
    import json
    lib, playlist, db = setup
    lib.refresh_local_playlist()
    video = str(lib.media('video:' + TRACK))
    (lib.root / 'youtube-downloads.json').write_text(json.dumps([video]))
    with lib.db() as connection:
        connection.execute("UPDATE tracks SET artist='Easy Karaoke' WHERE id=?", (TRACK,))
    assert lib.refresh_local_playlist()['macVideos']['count'] == 1
    assert not list(ET.parse(playlist).getroot())
    brand = playlist.with_name('Easy Karaoke.vdjfolder')
    assert ET.parse(brand).getroot()[0].get('path') == video
    assert 'Easy Karaoke' in (brand.parent / 'order').read_text().splitlines()
    brand.write_bytes(b'<VirtualFolder />')
    lib.mac_videos = MacVideos(db.parent, lib.root)
    assert lib.refresh_local_playlist()['macVideos']['count'] == 0
    assert not list(ET.parse(brand).getroot())


async def test_download_channel_wins_over_search_artist_and_survives_restart(setup, monkeypatch):
    lib, playlist, db = setup
    track = 'video:' + TRACK
    await lib.delete(track)
    brand = playlist.with_name('MrEntertainer.vdjfolder')
    brand.write_text('<VirtualFolder><song path="existing.mp4" title="User entry" /></VirtualFolder>')

    async def download(*args):
        assert 'after_move:%(.{channel,uploader})j' in args
        Path(args[args.index('-o') + 1].replace('%(ext)s', 'mp4')).write_bytes(b'fixture')
        return '{"channel":"Mr Entertainer Karaoke","uploader":"Something else"}'

    async def validate(*args):
        pass

    monkeypatch.setattr(lib, 'run_download', download)
    monkeypatch.setattr(lib, 'validate_media', validate)
    lib.enqueue(track)
    await lib.tasks[track]
    lib.mac_videos = MacVideos(db.parent, lib.root)
    lib.initialize()
    assert [s.get('path') for s in ET.parse(brand).getroot()] == ['existing.mp4', str(lib.media(track))]
    assert not list(ET.parse(playlist).getroot())
    await lib.delete(track)
    assert [s.get('path') for s in ET.parse(brand).getroot()] == ['existing.mp4']


def test_running_host_only_reports_tracks_that_need_changes(setup, monkeypatch):
    lib, playlist, db = setup
    lib.refresh_local_playlist()
    lib.mac_videos = MacVideos(db.parent, lib.root)
    monkeypatch.setattr('backend.app.mac_videos.virtualdj_running', lambda: True)
    assert not lib.refresh_local_playlist()['macVideos']['pending']
    second = lib.root / 'media/video-12345678901.mp4'
    second.write_bytes(b'fixture')
    with lib.db() as conn:
        conn.execute("INSERT INTO downloads(track,state,filename) VALUES ('video:12345678901','ready',?)", (second.name,))
    original = db.read_bytes()
    result = lib.refresh_local_playlist()['macVideos']
    assert result['count'] == 2 and result['pendingCount'] == 1
    assert db.read_bytes() == original


async def test_pending_tags_apply_promptly_after_quit(setup, monkeypatch):
    import asyncio
    lib, playlist, db = setup
    running = True
    monkeypatch.setattr('backend.app.mac_videos.virtualdj_running', lambda: running)
    monkeypatch.setattr('backend.app.library.virtualdj_running', lambda: running)
    await lib.start()
    try:
        assert lib.local_playlist.status['macVideos']['pendingCount'] == 1
        await asyncio.sleep(.15)
        assert db.read_bytes() == ORIGINAL
        running = False
        async with asyncio.timeout(5):
            while lib.local_playlist.status['macVideos']['pending']:
                await asyncio.sleep(.1)
        assert ET.parse(db).getroot()[-1].get('Flag') == '96'
    finally:
        await lib.close()

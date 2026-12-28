"""Publish local MP4s to NatList → Karaoke by channel and tag them between sessions."""
import json
import logging
import os
from pathlib import Path
import re
import stat
import tempfile
import unicodedata
import xml.etree.ElementTree as ET
from xml.parsers import expat

from .macos_updates import virtualdj_running

log = logging.getLogger(__name__)
VIDEO = 0x40
KARAOKE = 0x20
LIST_PATH = Path('Folders/NatList.subfolders/Karaoke.subfolders/Youtube.vdjfolder')


BRANDS = ('SingKing', 'MrEntertainer', 'Karafun')
ALIASES = {
    'singking': 'SingKing', 'singkingkaraoke': 'SingKing',
    'mrentertainer': 'MrEntertainer',
    'mrentertainerkaraoke': 'MrEntertainer', 'mrentertainerkaraokechannel': 'MrEntertainer',
    'karafun': 'Karafun', 'karafunkaraoke': 'Karafun', 'karaokekarafun': 'Karafun',
    'zoomkaraoke': 'Zoom Karaoke',
    'karaokeytv': 'KaraokeyTV', 'easykaraoke': 'Easy Karaoke',
}


def _safe_name(name):
    return (isinstance(name, str) and name and name == name.strip(' .')
            and len(name.encode()) <= 160 and not re.search(r'[<>:"/\\|?*\x00-\x1f\x7f]', name))


def brand_name(channel, artist):
    # Before channel capture the artist field could also be a song performer.
    name = ' '.join(unicodedata.normalize('NFC', channel or artist or '').split())
    key = re.sub(r'[\W_]', '', name.casefold()).removesuffix('official')
    if key in ALIASES:
        return ALIASES[key]
    if (not channel and 'karaoke' not in key) or not _safe_name(name):
        return 'Youtube'
    if key in ('', 'na', 'none', 'unknown', 'unknownchannel', 'youtube', 'variousartists'):
        return 'Youtube'
    return name


def _write(path, data, *, check=None, mode=0o600):
    output = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    temporary = Path(output.name)
    try:
        with output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        os.chmod(temporary, mode)
        if check:
            check()
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _replace_if_unchanged(path, previous, data):
    def unchanged():
        if path.is_symlink() or (path.read_bytes() if path.exists() else None) != previous:
            raise RuntimeError('Karaoke folders changed during sync.')
    _write(path, data, check=unchanged)


def _database(data, videos, karaoke, *, pending=None):
    """Patch only matching Song flags. Preserve all other bytes, including cue points."""
    remaining = dict(videos)
    edits = []
    parser = expat.ParserCreate()
    depth = 0
    end = None

    def start(name, attrs):
        nonlocal depth
        depth += 1
        if depth == 1 and name != 'VirtualDJ_Database':
            raise ValueError('Unexpected VirtualDJ database format.')
        path = attrs.get('FilePath')
        if depth != 2 or name != 'Song' or path not in videos:
            return
        remaining.pop(path, None)
        flags = int(attrs.get('Flag', '0'))
        updated = (flags | VIDEO | KARAOKE) if karaoke else ((flags | VIDEO) & ~KARAOKE)
        if flags == updated:
            return
        if pending is not None:
            pending.add(path)
            return
        offset = parser.CurrentByteIndex + len(b'<Song')
        if 'Flag' in attrs:
            # Match attribute boundaries, skipping quoted values such as file paths.
            match = re.match(rb"""(?:\s+[\w:.-]+\s*=\s*(?:"[^"]*"|'[^']*'))*?\s+Flag\s*=\s*['"](\d+)['"]""",
                             data[offset:data.index(b'>', offset)])
            if not match:
                raise ValueError('Unsupported VirtualDJ flag format.')
            edits.append((offset + match.start(1), offset + match.end(1), str(updated).encode()))
        else:
            edits.append((offset, offset, f' Flag="{updated}"'.encode()))

    def finish(name):
        nonlocal depth, end
        depth -= 1
        if depth == 0:
            end = parser.CurrentByteIndex

    if b'<!DOCTYPE' in data or b'\x00' in data:
        raise ValueError('Unsupported database encoding or DTD.')
    parser.StartElementHandler = start
    parser.EndElementHandler = finish
    parser.Parse(data, True)
    if pending is not None:
        pending.update(remaining)
        return data
    if remaining:
        if end is None or not data.startswith(b'</VirtualDJ_Database>', end):
            raise ValueError('Missing database closing tag.')
        newline = b'\r\n' if b'\r\n' in data else b'\n'
        additions = []
        for path, info in remaining.items():
            song = ET.Element('Song', FilePath=path, FileSize=info['size'],
                              Flag=str(VIDEO | KARAOKE if karaoke else VIDEO))
            ET.SubElement(song, 'Tags', Author=info['artist'], Title=info['title'])
            ET.SubElement(song, 'Infos', SongLength=info['songlength'])
            ET.indent(song, space=' ', level=1)
            additions.append(b' ' + ET.tostring(song, encoding='utf-8').replace(b'\n', newline) + newline)
        edits.append((end, end, b''.join(additions)))
    if not edits:
        return data
    result = bytearray()
    pos = 0
    for begin, stop, replacement in edits:
        result.extend(data[pos:begin])
        result.extend(replacement)
        pos = stop
    result.extend(data[pos:])
    expat.ParserCreate().Parse(bytes(result), True)
    return bytes(result)


class MacVideos:
    def __init__(self, home: Path, root: Path):
        self.home = home
        self.root = root
        self.synced = None

    def refresh(self, items, karaoke):
        try:
            videos = {}
            brands = {}
            for title, artist, seconds, path, video, channel in items:
                if video and path.suffix.lower() == '.mp4' and path.parent == (self.root / 'media').resolve():
                    brands[str(path)] = brand_name(channel, artist)
                    videos[str(path)] = dict(size=str(path.stat().st_size), artist=artist,
                                             title=title, songlength=str(int(seconds or 0)))
            listed = self._publish(videos, brands)
            status = {'count': listed, 'pending': False}
            if videos:
                waiting = self._tag(videos, karaoke)
                if waiting:
                    status.update(pending=True, pendingCount=waiting)
            else:
                self.synced = None
            return status
        except (OSError, ValueError, RuntimeError, expat.ExpatError, ET.ParseError) as exc:
            log.warning('VirtualDJ local video sync paused: %s', exc)
            return {'error': 'Local video sync paused. Check Live logs, then retry Refresh playlists.'}

    def _publish(self, videos, brands):
        if not self.home.is_dir():
            raise RuntimeError('Check the VirtualDJ home directory.')
        folder = self.home
        for part in LIST_PATH.parent.parts:
            folder /= part
            if folder.is_symlink():
                raise RuntimeError('Refusing a symlink in the VirtualDJ folder tree.')
            if part.endswith('.subfolders'):
                parent = folder.with_suffix('.vdjfolder')
                if not parent.exists():
                    with parent.open('xb') as output:
                        output.write(b'<?xml version="1.0" encoding="UTF-8"?>\r\n<VirtualFolder />\r\n')
            folder.mkdir(exist_ok=True)

        state = self.root / 'youtube-downloads.json'
        known = json.loads(state.read_text(encoding='utf-8')) if state.exists() else {}
        if isinstance(known, list):  # Upgrade the original single Youtube folder.
            known = dict.fromkeys(known, 'Youtube')
        if not isinstance(known, dict) or not all(_safe_name(n) for n in known.values()):
            raise ValueError('Invalid saved channel folders.')
        names = {n.casefold(): n for n in (*BRANDS, 'Youtube', *known.values())}
        for filename, name in brands.items():
            brands[filename] = names.setdefault(name.casefold(), name)
        folders = {}
        for name in names.values():
            path = folder / (name + '.vdjfolder')
            if path.is_symlink():
                raise RuntimeError('Refusing a symlink in a karaoke folder.')
            previous = path.read_bytes() if path.exists() else None
            if previous is None:
                root = ET.Element('VirtualFolder', noDuplicates='yes')
            else:
                if name == 'Youtube' and not state.exists():
                    raise RuntimeError('An existing Youtube folder is not managed by Companion.')
                root = ET.fromstring(previous)
                if root.tag != 'VirtualFolder' or any(
                        s.tag != 'song' or not s.get('path') or
                        (name == 'Youtube' and s.get('path') not in known) for s in root):
                    raise RuntimeError(f'Cannot safely update {name}. Check its contents.')
            folders[name] = path, previous, root, {s.get('path') for s in root}

        # A user may have filed a download elsewhere in VirtualDJ. Never put it
        # back just because it is still on disk, even during the first migration.
        listed = 0
        for filename, name in brands.items():
            old = known.get(filename)
            if old and folders[old][1] is not None and filename not in folders[old][3]:
                brands[filename] = old
                continue
            root, paths = folders[name][2:]
            if filename not in paths:
                ET.SubElement(root, 'song', path=filename, **videos[filename])
            listed += 1

        # Publish destinations before retiring entries in the old Youtube list.
        for name in sorted(folders, key=lambda n: n == 'Youtube'):
            path, previous, root, paths = folders[name]
            for song in list(root):
                filename = song.get('path')
                if known.get(filename) == name and brands.get(filename) != name:
                    root.remove(song)
            if previous is not None and paths == {s.get('path') for s in root}:
                continue
            for i, song in enumerate(root):
                song.set('idx', str(i))
            ET.indent(root, space='\t')
            body = ET.tostring(root, encoding='utf-8')
            data = b'<?xml version="1.0" encoding="UTF-8"?>\r\n' + body.replace(b'\n', b'\r\n') + b'\r\n'
            ET.fromstring(data)
            _replace_if_unchanged(path, previous, data)

        order = folder / 'order'
        if not order.is_symlink():
            previous = order.read_bytes() if order.exists() else None
            lines = (previous or b'').decode('utf-8').splitlines()
            existing = {n.casefold() for n in lines}
            missing = [n for n in folders if n.casefold() not in existing]
            if missing:
                data = (previous or b'')
                if data and not data.endswith(b'\n'):
                    data += b'\n'
                _replace_if_unchanged(order, previous, data + ('\n'.join(missing) + '\n').encode())
        if known != brands or not state.exists():
            _write(state, json.dumps(brands, sort_keys=True).encode())
        return listed

    def _tag(self, videos, karaoke):
        path = self.home / 'database.xml'
        if path.is_symlink() or not path.is_file():
            raise RuntimeError('No regular VirtualDJ database.xml found.')
        stamp = path.stat()
        key = (stamp.st_ino, stamp.st_mtime_ns, stamp.st_size, tuple(videos), karaoke)
        if key == self.synced:
            return 0
        if virtualdj_running():
            # Read-only while the host owns the database. A changed timestamp
            # alone does not mean that any downloaded track needs retagging.
            pending = set()
            _database(path.read_bytes(), videos, karaoke, pending=pending)
            if not pending:
                self.synced = key
            return len(pending)
        original = path.read_bytes()
        updated = _database(original, videos, karaoke)
        if original != updated:
            def unchanged():
                if virtualdj_running() or path.is_symlink() or path.read_bytes() != original:
                    raise RuntimeError('VirtualDJ started or its database changed during sync.')
            backup = self.root / 'virtualdj-backups'
            backup.mkdir(mode=0o700, exist_ok=True)
            if not (backup / 'original.xml').exists():
                _write(backup / 'original.xml', original)
            _write(backup / 'previous.xml', original)
            _write(path, updated, check=unchanged, mode=stat.S_IMODE(stamp.st_mode))
            stamp = path.stat()
        self.synced = (stamp.st_ino, stamp.st_mtime_ns, stamp.st_size, tuple(videos), karaoke)
        return 0

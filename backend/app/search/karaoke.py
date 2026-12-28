"""Match starter channels by stable YouTube ID and custom channels by ID or handle."""
import re
from urllib.parse import unquote

STARTERS = {
    'Sing King': 'UCwTRjvjVge51X-ILJ4i22ew',
    'Mr Entertainer': 'UC8saA2uSz4hIUAo31Y5cM2w',
    'KaraFun': 'UCbqcG1rdt9LMwOJN4PyGTKg',
    'Zoom Karaoke': 'UCrk8mp-ugqtAbjif6JARjlw',
    'KaraokeyTV': 'UCNbFgUCJj2Ls6LVzBbL8fqA',
    'Easy Karaoke': 'UC-tDkOgdiO7FPav2sF5nkUg',
    'Sunfly Karaoke': 'UCcKX_cqJR4RwW5dxeqHbseQ',
    'Stingray Karaoke': 'UCYi9TC1HC_U2kaRAK6I4FSQ',
    'Party Tyme Karaoke': 'UCWLqO9ztz16a_Ko4YB9PnFQ',
    'Sing2Piano': 'UCIk6z4gxI5ADYK7HmNiJvNg',
    'Sing2Guitar': 'UCIMP9AS5MlyBae2C82wtV4A',
}
# Retain the original source keys so restoring the list reuses indexed tracks.
DEFAULT_NAMES = {
    '@cckaraoke': 'CC Karaoke',
    '@bellysings': 'BellySings Karaoke',
    '@songjam': 'Songjam: Official Karaoke',
    '@musicaltheatrekaraoke': 'CurtainUp Karaoke',
    '@punkmediakaraoke': 'Punk Media Karaoke',
    '@dracscaribbeankaraoke': 'Dracs Caribbean Karaoke',
}
DEFAULT_CHANNELS = (
    'Sing King', 'Mr Entertainer', 'KaraFun', 'Zoom Karaoke', 'KaraokeyTV',
    'Easy Karaoke', 'Sunfly Karaoke', 'Stingray Karaoke', 'Party Tyme Karaoke',
    *DEFAULT_NAMES,
)
BY_ID = {key: name for name, key in STARTERS.items()}
LABELS = {name.casefold(): name for name in STARTERS}
CHANNEL_URL = re.compile(r'https?://(?:(?:www|m)\.)?youtube\.com/(?:channel/)?([^/?#]+)(?:[/?#].*)?', re.I)


def normalize_channels(entries, *, optional=False):
    channels = {}
    for entry in entries:
        value = entry.strip()
        if not value:
            continue
        if match := CHANNEL_URL.fullmatch(value):
            value = unquote(match[1])
        value = BY_ID.get(value, LABELS.get(value.casefold(), value))
        if value.startswith('@'):
            value = value.casefold()
        if value not in STARTERS and not re.fullmatch(r'UC[A-Za-z0-9_-]{22}|@[\w.·-]{1,100}', value):
            raise ValueError('Enter a YouTube @handle, channel ID or channel URL.')
        channels.setdefault(STARTERS.get(value, value), value)
    if len(channels) > 100 or (not optional and not channels):
        raise ValueError('Choose between 1 and 100 karaoke channels.')
    return list(channels.values())

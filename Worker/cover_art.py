"""Download missing cover art as a 256x256 square JPEG.

Sources, in order, both public:
  1. titledb (github.com/blawar/titledb) maps title IDs to Nintendo's eShop icon.
     Only a compact id/name -> icon index is kept (refreshed monthly).
  2. The icon itself, from Nintendo's image CDN.
A cover that already exists is never replaced. Misses are remembered for a week
so a title no source knows does not trigger a request on every library refresh.
Only the title ID and title are ever looked up; nothing else leaves the Mac.
"""
from pathlib import Path
import json
import re
import subprocess
import tempfile
import time
import urllib.request

from core import Failure, atomic, read

SIZE = 256
INDEX_URL = 'https://raw.githubusercontent.com/blawar/titledb/master/US.en.json'
IMAGE_HOSTS = ('img-eshop.cdn.nintendo.net',)
INDEX_DAYS = 30
MISS_DAYS = 7
MAX_INDEX = 400 << 20
MAX_IMAGE = 12 << 20
TIMEOUT = 60
DAY = 86400
USER_AGENT = 'LumaNX'


def normalize(name):
    """Compare titles without trademark signs, punctuation, case or edition suffixes."""
    name = re.split(r'\s[–—+-]\s', name or '', maxsplit=1)[0]
    return re.sub(r'[^0-9a-z]+', ' ', re.sub(r'[™®©]', '', name).lower()).strip()


def download(url, limit):
    request = urllib.request.Request(url, headers={'User-Agent': USER_AGENT})
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
        data = response.read(limit + 1)
    if len(data) > limit: raise ValueError('response too large')
    return data


def build_index(raw):
    ids, names = {}, {}
    for entry in json.loads(raw).values():
        icon = entry.get('iconUrl')
        if not icon or not allowed(icon): continue
        if entry.get('id'): ids[entry['id'].upper()] = icon
        key = normalize(entry.get('name'))
        if key: names.setdefault(key, icon)
    return dict(fetched=time.time(), ids=ids, names=names)


def index(c, refresh=False):
    path = c.private/'cover-art/index.json'
    current = read(path, None)
    if current and not refresh and time.time() - current.get('fetched', 0) < INDEX_DAYS * DAY: return current
    try: value = build_index(download(INDEX_URL, MAX_INDEX))
    except (OSError, ValueError) as error:
        c.emit('message', f'封面索引下载失败：{error}')
        return current
    atomic(path, value)
    return value


def allowed(url):
    match = re.fullmatch(r'https://([^/:@]+)/[^\s]+', url or '')
    return bool(match) and match.group(1) in IMAGE_HOSTS


def find(idx, game):
    return idx['ids'].get(game.get('titleId',game['id']).upper()) or idx['names'].get(normalize(game.get('name')))


def sips(*args):
    return subprocess.run(['/usr/bin/sips', *args], capture_output=True, text=True, timeout=60)


def square(data, destination):
    """Centre-crop to a square, scale to SIZE and write a JPEG. False when the data isn't an image."""
    if not (data.startswith(b'\xff\xd8\xff') or data.startswith(b'\x89PNG\r\n\x1a\n')): return False
    with tempfile.TemporaryDirectory(prefix='.cover-') as directory:
        source = Path(directory)/'source'; target = Path(directory)/'cover.jpg'
        source.write_bytes(data)
        probe = sips('-g', 'pixelWidth', '-g', 'pixelHeight', str(source))
        sizes = dict(re.findall(r'pixel(Width|Height): (\d+)', probe.stdout))
        if probe.returncode or len(sizes) != 2: return False
        side = min(int(sizes['Width']), int(sizes['Height']))
        if side <= 0: return False
        cropped = Path(directory)/'cropped'
        result = sips('-c', str(side), str(side), str(source), '--out', str(cropped))
        if not result.returncode:
            result = sips('-z', str(SIZE), str(SIZE), '-s', 'format', 'jpeg', '-s', 'formatOptions', '85',
                          str(cropped), '--out', str(target))
        if result.returncode or not target.is_file() or target.stat().st_size == 0: return False
        destination.parent.mkdir(parents=True, exist_ok=True)
        staged = destination.with_name(destination.name + '.part')
        staged.write_bytes(target.read_bytes()); staged.replace(destination)
    return True


def missing(c, ids=None, everything=False):
    wanted = set(ids or [])
    for game in c.catalog().get('games', []):
        if wanted and game['id'] not in wanted: continue
        cover = c.library/'games'/game['id']/'cover.jpg'
        if everything or not cover.is_file() or cover.stat().st_size == 0: yield game, cover


def fetch(c):
    """Op `fetchCovers`: fill in missing covers. Optional request keys: ids, force, replace (also redo covers that exist)."""
    force = c.r.get('force') is True
    misses_path = c.private/'cover-art/misses.json'
    misses = read(misses_path, {})
    now = time.time()
    todo = [(g, p) for g, p in missing(c, c.r.get('ids'), everything=c.r.get('replace') is True)
            if force or now - misses.get(g['id'], 0) > MISS_DAYS * DAY]
    if not todo: return dict(fetched=[], missing=[])
    idx = index(c, refresh=force)
    if not idx: return dict(fetched=[], missing=[g['id'] for g, _ in todo], offline=True)
    fetched, absent = [], []
    for game, cover in todo:
        c.check()
        url = find(idx, game)
        try: ok = bool(url) and allowed(url) and square(download(url, MAX_IMAGE), cover)
        except (OSError, ValueError, subprocess.SubprocessError): ok = False
        if ok: fetched.append(game['id']); misses.pop(game['id'], None)
        else: absent.append(game['id']); misses[game['id']] = now
    atomic(misses_path, misses)
    return dict(fetched=fetched, missing=absent)


def replace(c):
    """Op `replaceCover`: use a user-chosen image (gameId, path) as the cover."""
    game, path = c.r.get('gameId'), Path(c.r.get('path') or '')
    if game not in {g['id'] for g in c.catalog().get('games', [])}: raise Failure('找不到此游戏。')
    if not path.is_file() or path.stat().st_size > MAX_IMAGE: raise Failure('请选择小于 12 MB 的图片文件。')
    if not square(path.read_bytes(), c.library/'games'/game/'cover.jpg'): raise Failure('无法读取此图片。请选择 JPEG 或 PNG 文件。')
    return dict(fetched=[game])

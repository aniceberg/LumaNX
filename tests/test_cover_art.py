"""Missing cover art is fetched as a 256x256 JPEG, and existing covers are never replaced."""
from pathlib import Path
import json
import struct
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zlib

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'Worker'))
import cover_art

ICON = 'https://img-eshop.cdn.nintendo.net/i/abc.jpg'


def png(width, height):
    def chunk(kind, data):
        body = kind + data
        return struct.pack('>I', len(data)) + body + struct.pack('>I', zlib.crc32(body))
    rows = b''.join(b'\x00' + b'\x30\x90\xc0' * width for _ in range(height))
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(rows)) + chunk(b'IEND', b''))


def dimensions(path):
    out = subprocess.run(['/usr/bin/sips', '-g', 'pixelWidth', '-g', 'pixelHeight', '-g', 'format', str(path)],
                         capture_output=True, text=True).stdout
    return [line.split(': ')[1] for line in out.splitlines()[1:]]


@unittest.skipUnless(sys.platform == 'darwin', 'sips')
class CoverArtTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='cover-art-')
        base = Path(self.tmp.name)
        self.library = base/'library'; self.private = base/'private'
        self.messages = []
        games = [dict(id='0100AAAA00000000', name='Alpha'), dict(id='0100BBBB00000000', name='Beta™ – Deluxe'),
                 dict(id='0100CCCC00000000', name='Gamma')]
        self.c = SimpleNamespace(library=self.library, private=self.private, r={}, check=lambda: None,
                                 catalog=lambda: {'games': games},
                                 emit=lambda kind, message='', **k: self.messages.append(message))
        self.index = dict(fetched=time.time(), ids={'0100AAAA00000000': ICON}, names={'beta': ICON})
        self.patches = [patch.object(cover_art, 'index', lambda c, refresh=False: self.index),
                        patch.object(cover_art, 'download', lambda url, limit: png(300, 200))]
        for p in self.patches: p.start()
    def tearDown(self):
        for p in self.patches: p.stop()
        self.tmp.cleanup()

    def cover(self, tid): return self.library/'games'/tid/'cover.jpg'

    def test_normalize_ignores_marks_case_and_edition_suffix(self):
        self.assertEqual(cover_art.normalize('Splatoon™ 3 + Online Membership'), 'splatoon 3')
        self.assertEqual(cover_art.normalize('Super Mario Bros.™ Wonder – Edition'), 'super mario bros wonder')

    def test_square_crops_and_scales_to_256_jpeg(self):
        out = self.library/'c.jpg'
        self.assertTrue(cover_art.square(png(300, 200), out))
        self.assertEqual(dimensions(out), ['256', '256', 'jpeg'])
        self.assertFalse(list(self.library.glob('*.part')))

    def test_square_rejects_data_that_is_not_an_image(self):
        out = self.library/'c.jpg'
        self.assertFalse(cover_art.square(b'<html>nope</html>', out))
        self.assertFalse(out.exists())

    def test_fetch_fills_only_missing_covers_by_id_then_name(self):
        existing = self.cover('0100CCCC00000000'); existing.parent.mkdir(parents=True); existing.write_bytes(b'mine')
        result = cover_art.fetch(self.c)
        self.assertEqual(sorted(result['fetched']), ['0100AAAA00000000', '0100BBBB00000000'])
        self.assertEqual(existing.read_bytes(), b'mine')
        self.assertEqual(dimensions(self.cover('0100AAAA00000000')), ['256', '256', 'jpeg'])

    def test_a_title_no_source_knows_is_remembered_for_a_week(self):
        self.index = dict(fetched=time.time(), ids={}, names={})
        self.assertEqual(len(cover_art.fetch(self.c)['missing']), 3)
        calls = []
        with patch.object(cover_art, 'download', lambda url, limit: calls.append(url) or png(8, 8)):
            self.index = dict(fetched=time.time(), ids={'0100AAAA00000000': ICON}, names={})
            self.assertEqual(cover_art.fetch(self.c), dict(fetched=[], missing=[]))
            self.assertEqual(calls, [])
            self.c.r = {'force': True}
            self.assertEqual(cover_art.fetch(self.c)['fetched'], ['0100AAAA00000000'])

    def test_only_https_urls_on_the_image_host_are_downloaded(self):
        for url in ('http://img-eshop.cdn.nintendo.net/i/a.jpg', 'https://evil.example/i/a.jpg',
                    'https://img-eshop.cdn.nintendo.net@evil.example/a.jpg', 'file:///etc/passwd'):
            self.assertFalse(cover_art.allowed(url), url)
        self.assertTrue(cover_art.allowed(ICON))

    def test_replace_uses_the_chosen_image_and_rejects_others(self):
        src = Path(self.tmp.name)/'mine.png'; src.write_bytes(png(50, 80))
        self.c.r = dict(gameId='0100CCCC00000000', path=str(src))
        cover_art.replace(self.c)
        self.assertEqual(dimensions(self.cover('0100CCCC00000000')), ['256', '256', 'jpeg'])
        src.write_bytes(b'text')
        with self.assertRaises(cover_art.Failure): cover_art.replace(self.c)
        self.c.r = dict(gameId='nope', path=str(src))
        with self.assertRaises(cover_art.Failure): cover_art.replace(self.c)

    def test_offline_index_is_not_an_error(self):
        self.index = None
        self.assertEqual(cover_art.fetch(self.c)['offline'], True)
        self.assertFalse(self.cover('0100AAAA00000000').exists())

    def test_build_index_keeps_only_allowed_icons(self):
        raw = json.dumps({'1': dict(id='0100AAAA00000000', name='Alpha™', iconUrl=ICON),
                          '2': dict(id='0100BBBB00000000', name='Beta', iconUrl='https://evil.example/x.jpg'),
                          '3': dict(id='0100CCCC00000000', name='Gamma')})
        built = cover_art.build_index(raw)
        self.assertEqual(built['ids'], {'0100AAAA00000000': ICON})
        self.assertEqual(built['names'], {'alpha': ICON})


if __name__ == '__main__':
    unittest.main()

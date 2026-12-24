"""资源更新与页面渲染的安全回归测试（不联网、不启动浏览器）。

运行：python -m unittest tests.test_resource_safety
"""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx

from hikari_core.core import js_render
from hikari_core.features import system

_REAL_CLIENT = httpx.Client


class ResourceUpdateTest(unittest.TestCase):
    """下载失败时：好的文件不能被覆盖，并且下次更新要会重试。"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.routes = {}
        self.requested = []
        transport = httpx.MockTransport(self._handle)
        for target, name, value in (
            (system.httpx, 'Client', lambda *args, **kwargs: _REAL_CLIENT(transport=transport)),
            (system, 'template_path', self.root),
            (system, 'get_cache_file', lambda: self.root),
        ):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _handle(self, request):
        name = request.url.path.rsplit('/', 1)[-1]
        self.requested.append(name)
        status, body = self.routes.get(name, (404, b'<Error>NoSuchKey</Error>'))
        return httpx.Response(status, content=body)

    def _no_leftovers(self):
        self.assertEqual(list(self.root.rglob('*.part')), [])

    def test_error_page_never_replaces_a_template(self):
        (self.root / 'a.html').write_text('GOOD', encoding='utf-8')
        (self.root / 'b.html').write_text('OLD', encoding='utf-8')
        manifest = [{'a.html': 'https://oss.test/a.html', 'b.html': 'https://oss.test/b.html'}]
        self.routes = {'template-v2.json': (200, json.dumps(manifest).encode()), 'b.html': (200, b'NEW')}

        for status, body in ((404, b'<Error/>'), (503, b'busy'), (200, b'')):
            self.routes['a.html'] = (status, body)
            self.assertFalse(system.update_template())
            self.assertEqual((self.root / 'a.html').read_text(encoding='utf-8'), 'GOOD')
        self.assertEqual((self.root / 'b.html').read_text(encoding='utf-8'), 'NEW')

        self.routes['a.html'] = (200, b'NEWER')
        self.assertTrue(system.update_template())
        self.assertEqual((self.root / 'a.html').read_text(encoding='utf-8'), 'NEWER')
        self._no_leftovers()

    def _prepare_ships(self):
        ships = self.root / 'ship_cache'
        ships.mkdir()
        (ships / 's1.png').write_bytes(b'OLD1')
        (ships / 's2.png').write_bytes(b'OLD2')
        (self.root / 'ship_cache.zip').write_bytes(b'zip')
        self._write_hash({'s1.png': 'h1', 's2.png': 'h1'})
        return ships

    def _write_hash(self, hashes):
        data = [{'key': key, 'value': value} for key, value in hashes.items()]
        (self.root / 'ship_cache_hash.json').write_text(json.dumps(data), encoding='utf-8')
        return json.dumps(data).encode()

    def test_failed_ship_image_is_retried_next_time(self):
        ships = self._prepare_ships()
        remote = json.dumps([{'key': 's1.png', 'value': 'h2'}, {'key': 's2.png', 'value': 'h2'}]).encode()
        self.routes = {'ship_cache_hash.json': (200, remote), 's1.png': (503, b'busy'), 's2.png': (200, b'NEW2')}

        self.assertFalse(system.update_ship_cache())
        self.assertEqual((ships / 's1.png').read_bytes(), b'OLD1')
        self.assertEqual((ships / 's2.png').read_bytes(), b'NEW2')

        self.routes['s1.png'] = (200, b'NEW1')
        self.requested.clear()
        self.assertTrue(system.update_ship_cache())
        self.assertEqual((ships / 's1.png').read_bytes(), b'NEW1')
        self.assertEqual(self.requested, ['ship_cache_hash.json', 's1.png'], '只重试失败的那张')

        self.requested.clear()
        self.assertTrue(system.update_ship_cache())
        self.assertEqual(self.requested, ['ship_cache_hash.json'], '都成功后不再重复下载')
        self._no_leftovers()

    def test_missing_ship_image_is_downloaded_even_if_hash_matches(self):
        ships = self._prepare_ships()
        (ships / 's1.png').unlink()
        self.routes = {
            'ship_cache_hash.json': (200, self._write_hash({'s1.png': 'h1', 's2.png': 'h1'})),
            's1.png': (200, b'NEW1'),
        }

        self.assertTrue(system.update_ship_cache())
        self.assertEqual((ships / 's1.png').read_bytes(), b'NEW1')
        self.assertEqual((ships / 's2.png').read_bytes(), b'OLD2')

    def test_interrupted_download_keeps_the_old_image(self):
        ships = self._prepare_ships()

        def broken_body():
            yield b'HALF'
            raise httpx.ReadError('connection lost')

        def handle(request):
            return httpx.Response(200, content=broken_body())

        with mock.patch.object(system.httpx, 'Client', lambda: _REAL_CLIENT(transport=httpx.MockTransport(handle))):
            self.assertFalse(system.write_ship_cache(ships, 'https://oss.test/s1.png'))
        self.assertEqual((ships / 's1.png').read_bytes(), b'OLD1')
        self._no_leftovers()


class EscapeDataTest(unittest.TestCase):
    """玩家能写的文本进页面前必须转义。"""

    def test_markup_and_quotes_are_escaped_everywhere(self):
        data = {'list': [{'name': '<img src=x onerror="a()">', 'tag': "a'b"}], 'count': 3, 'none': None, 'on': True}
        self.assertEqual(
            js_render.escape_data(data),
            {'list': [{'name': '&lt;img src=x onerror=&quot;a()&quot;&gt;', 'tag': 'a&#39;b'}], 'count': 3, 'none': None, 'on': True},
        )
        self.assertEqual(data['list'][0]['tag'], "a'b", '不能改调用方的数据')

    def test_urls_keep_their_ampersands(self):
        url = 'https://img.test/a.png?x=1&y=2'
        self.assertEqual(js_render.escape_data(url), url)

    def test_payload_uses_escaped_data(self):
        payload = js_render.build_payload('select-clan-v6.html', [{'tag': 'T', 'name': '<script>a()</script>'}])
        self.assertEqual(payload['data'][0]['name'], '&lt;script&gt;a()&lt;/script&gt;')


if __name__ == '__main__':
    unittest.main()

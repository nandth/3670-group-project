"""Regression tests across the real socket server, cache, and static file engine."""
import gzip
import http.client
import json
import threading
import time
import unittest

from http_server.integration import HOOKS
from http_server.metrics import build_server
from http_server.static_files import STATIC_ROOT


class LiveIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.server = build_server(port=0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        deadline = time.monotonic() + 3
        while not self.server.port:
            if time.monotonic() > deadline:
                self.fail('Server did not start')
            time.sleep(.01)

    def tearDown(self):
        self.server.shutdown()
        self.thread.join(3)
        HOOKS.reset()

    def request(self, path, method='GET', headers=None, body=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.server.port, timeout=3)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            res = conn.getresponse()
            return res.status, {k.lower(): v for k,v in res.getheaders()}, res.read()
        finally:
            conn.close()

    def test_gzip_identity_and_range_with_cache_enabled(self):
        path = '/files/big.txt'
        expected = (STATIC_ROOT / 'files/big.txt').read_bytes()
        status, headers, body = self.request(path, headers={'Accept-Encoding':'gzip'})
        self.assertEqual(status, 200)
        self.assertEqual(headers['content-encoding'], 'gzip')
        self.assertEqual(gzip.decompress(body), expected)
        status, headers, body = self.request(path, headers={'Accept-Encoding':'identity'})
        self.assertEqual(status, 200)
        self.assertNotIn('content-encoding', headers)
        self.assertEqual(body, expected)
        status, headers, body = self.request(path, headers={'Range':'bytes=0-99'})
        self.assertEqual(status, 206)
        self.assertEqual(body, expected[:100])
        self.assertEqual(headers['content-range'], f'bytes 0-99/{len(expected)}')

    def test_static_conditional_get_retains_own_etag(self):
        status, headers, body = self.request('/files/big.txt')
        self.assertEqual(status, 200)
        status, _, body = self.request('/files/big.txt', headers={'If-None-Match':headers['etag']})
        self.assertEqual((status, body), (304, b''))

    def test_persistent_connections_setting_controls_tcp(self):
        self.assertEqual(self.request('/health')[1]['connection'], 'keep-alive')
        for value, expected in [(False, 'close'), (True, 'keep-alive')]:
            status, _, body = self.request('/api/config', 'PUT', {'Content-Type':'application/json'}, json.dumps({'persistent_connections':value}))
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)['persistent_connections'], value)
            self.assertEqual(self.request('/health')[1]['connection'], expected)

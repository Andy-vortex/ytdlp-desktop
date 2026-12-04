"""(2.0.6 D2) The bundled yt-dlp reaches a local fixture through a local forward proxy with a user name and a
password that the app hands it in its environment only.

    python -X utf8 -B test_proxy_engine.py

Not marked "# quick": it runs the bundled engine (vendor).  No website: the fixture server and the proxy are
both on 127.0.0.1; the proxy answers 407 without the right Proxy-Authorization and forwards nothing but
requests for the fixture server.  subprocess.Popen is wrapped (the real one starts the engine) to read the
command and the environment the engine got.  The account is made up here.
"""
import _sandbox
import base64
import http.server
import os
import socketserver
import subprocess
import threading
import unittest
import urllib.error
import urllib.request
from unittest import mock

import engine
import updater
from engine import MODES, Options

USER, PASSWORD = 'tester', 'pr0xy-only-here'
REAL_POPEN = subprocess.Popen


class Proxy(http.server.BaseHTTPRequestHandler):
    seen = []
    allowed = ''

    def do_GET(self):
        self.forward('GET')

    def do_HEAD(self):
        self.forward('HEAD')

    def forward(self, method):
        authorization = self.headers.get('Proxy-Authorization', '')
        Proxy.seen.append((self.path, authorization))
        if authorization != 'Basic ' + base64.b64encode(f'{USER}:{PASSWORD}'.encode()).decode():
            self.send_response(407)
            self.send_header('Proxy-Authenticate', 'Basic realm="test"')
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
        if not self.path.startswith(Proxy.allowed + '/'):
            self.send_error(403)
            return
        request = urllib.request.Request(self.path, method=method, headers={name: value for name, value in self.headers.items()
                                                              if name.lower() in ('range', 'user-agent', 'accept')})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            response = opener.open(request, timeout=30)
        except urllib.error.HTTPError as error:
            response = error
        body = response.read()
        self.send_response(response.code)
        for name in ('Content-Type', 'Content-Range', 'Last-Modified', 'Accept-Ranges'):
            if response.headers.get(name):
                self.send_header(name, response.headers[name])
        self.send_header('Content-Length', response.headers.get('Content-Length') if method == 'HEAD' else str(len(body)))
        self.end_headers()
        if method == 'GET':
            self.wfile.write(body)

    def log_message(self, *arguments):
        pass


class ProxyEngineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base, cls.site = _sandbox.fixture_site()
        Proxy.allowed = cls.base
        cls.proxy = socketserver.ThreadingTCPServer(('127.0.0.1', 0), Proxy)
        cls.proxy.daemon_threads = True
        threading.Thread(target=cls.proxy.serve_forever, daemon=True).start()
        cls.address = f'http://{USER}:{PASSWORD}@127.0.0.1:{cls.proxy.server_address[1]}'

    @classmethod
    def tearDownClass(cls):
        cls.proxy.shutdown()
        cls.proxy.server_close()
        cls.site.shutdown()
        cls.site.server_close()

    def setUp(self):
        Proxy.seen.clear()
        engine.Runner.reset_pacing()
        self.addCleanup(engine.Runner.reset_pacing)

    def download(self, name, environment):
        starts, events = [], []

        def popen(command, **keywords):
            if str(command[0]) != str(updater.engine_path()):
                return REAL_POPEN(command, **keywords)      # not the engine (taskkill, a probe)
            starts.append((list(command), dict(keywords['env'])))
            return REAL_POPEN(command, **keywords)
        with mock.patch.dict(os.environ, environment), mock.patch.object(engine.subprocess, 'Popen', side_effect=popen):
            engine.Runner(lambda kind, value: events.append((kind, value))).download(
                [self.base + '/fixture.mp4'], Options(_sandbox.out('proxy-engine', name), MODES[3], batch_safe=False,
                                                      proxy=self.address))
        done = events[-1]
        self.assertEqual(done[0], 'done')
        return starts, events, done[1]

    def check(self, starts, events, done):
        self.assertEqual((done['success'], done['failed']), (1, 0), [value for kind, value in events if kind == 'log'])
        self.assertTrue(done['files'] and all(os.path.isfile(path) for path in done['files']))
        self.assertTrue(starts)
        for command, environment in starts:
            self.assertNotIn('--proxy', command)
            self.assertFalse(any(PASSWORD in word or str(self.proxy.server_address[1]) in word for word in command),
                             'neither the password nor the proxy port is on the command line')
            proxies = {name: value for name, value in environment.items() if name.upper().endswith('_PROXY')}
            self.assertEqual(proxies, {'HTTP_PROXY': self.address, 'HTTPS_PROXY': self.address,
                                       'ALL_PROXY': self.address})
        good = 'Basic ' + base64.b64encode(f'{USER}:{PASSWORD}'.encode()).decode()
        fetched = [path for path, authorization in Proxy.seen if authorization == good]
        self.assertIn(self.base + '/fixture.mp4', fetched, 'the engine went through the proxy with the account')
        self.assertNotIn(PASSWORD, repr(events), 'no event carries the password')

    def test_the_engine_uses_the_proxy_from_its_environment(self):
        self.check(*self.download('plain', {}))

    def test_a_no_proxy_of_the_window_process_does_not_bypass_the_proxy(self):
        # The target's own address is excepted in the window's environment: without the clean-up of
        # engine_environment the engine would go straight to the fixture server.
        self.check(*self.download('no-proxy', {'NO_PROXY': '127.0.0.1,localhost', 'HTTP_PROXY': 'http://127.0.0.1:9'}))


if __name__ == '__main__':
    unittest.main()

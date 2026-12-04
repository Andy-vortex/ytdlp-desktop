# quick
"""(2.0.6 D2) The proxy reaches the engine through its environment, never its command line.

    python -X utf8 -B test_proxy_environment.py

engine.engine_environment (pure): without a proxy the environment is returned as it is; with one, every
inherited *_PROXY variable (any case, NO_PROXY too) goes and HTTP_PROXY, HTTPS_PROXY and ALL_PROXY are the
proxy.  Runner.download: subprocess.Popen is a spy that records the command and the environment and starts
a stand-in child (this Python, printing what the test needs), never the engine and no network.  With a
proxy, no command holds it and every run (the main run, the 429 rerun, the rerun without subtitles) gets it
in its environment; os.environ never changes.  Without one, the child's environment is exactly
procutil.process_environment() plus the run's TEMP and TMP, the owner's own *_PROXY variables included.
"""
import _sandbox
import os
import subprocess
import sys
import unittest
from unittest import mock

import engine
import procutil
import updater
from engine import MODES, Options

_sandbox.private_bin()   # the children start in paths.BIN

URL = 'https://media.example.invalid/proxy-clip'
PROXY = 'http://someone:pa55word@127.0.0.1:1'
INHERITED = {'HTTP_PROXY': 'http://owner.example.invalid:3128', 'NO_PROXY': 'media.example.invalid',
             'FTP_PROXY': 'http://owner.example.invalid:21', 'ALL_PROXY': 'socks5://owner.example.invalid:1080'}
REAL_POPEN = subprocess.Popen


def is_engine(command):
    return isinstance(command, (list, tuple)) and bool(command) and str(command[0]) == str(updater.engine_path())


class EnvironmentFunctionTests(unittest.TestCase):
    def test_without_a_proxy_nothing_changes(self):
        environment = {'PATH': 'x', 'HTTP_PROXY': 'http://own:1', 'no_proxy': 'a'}
        for proxy in ('', '   ', None):
            result = engine.engine_environment(environment, proxy)
            self.assertIs(result, environment)
            self.assertEqual(result, {'PATH': 'x', 'HTTP_PROXY': 'http://own:1', 'no_proxy': 'a'})

    def test_with_a_proxy_only_the_three_variables_carry_it(self):
        environment = {'PATH': 'x', 'HTTP_PROXY': 'h', 'https_proxy': 'h', 'NO_PROXY': 'n', 'no_proxy': 'n',
                       'Ftp_Proxy': 'f', 'ALL_PROXY': 'a', 'PROXY_HOME': 'kept', 'MYPROXY': 'kept'}
        before = dict(environment)
        result = engine.engine_environment(environment, '  ' + PROXY + ' ')
        self.assertEqual(result, {'PATH': 'x', 'PROXY_HOME': 'kept', 'MYPROXY': 'kept',
                                  'HTTP_PROXY': PROXY, 'HTTPS_PROXY': PROXY, 'ALL_PROXY': PROXY})
        self.assertEqual(environment, before, 'the given environment is not changed')
        self.assertIsNot(result, environment)


class RunnerTests(unittest.TestCase):
    def setUp(self):
        for patcher in (mock.patch.object(engine, 'PACE_SECONDS', (0, 0)),
                        mock.patch.dict(os.environ, INHERITED)):
            patcher.start()
            self.addCleanup(patcher.stop)
        engine.Runner.reset_pacing()
        self.addCleanup(engine.Runner.reset_pacing)

    def download(self, options, outputs):
        """[(command, env)] of the engine starts of one download; ``outputs`` are the stand-in's
        (printed lines, exit code) per start."""
        calls, script = [], list(outputs)

        def spy(command, **kwargs):
            if not is_engine(command):
                return REAL_POPEN(command, **kwargs)      # not the engine (a probe of a finished file)
            calls.append((list(command), dict(kwargs['env'])))
            lines, code = script.pop(0)
            body = ''.join(f'print({line!r}, flush=True)\n' for line in lines) + f'raise SystemExit({code})\n'
            return REAL_POPEN([sys.executable, '-c', body], **kwargs)
        environ = dict(os.environ)
        runner = engine.Runner(lambda kind, value: None)
        with mock.patch.object(engine.subprocess, 'Popen', side_effect=spy), \
                mock.patch.object(runner, '_wait', return_value=True):
            runner.download([URL], options)
        self.assertEqual(script, [], 'every scripted start was used')
        self.assertEqual(dict(os.environ), environ, 'os.environ is never changed')
        return calls

    def assert_proxy_only_in_the_environment(self, calls, proxy):
        for command, environment in calls:
            self.assertNotIn('--proxy', command)
            self.assertFalse(any('pa55word' in word or '127.0.0.1:1' in word for word in command), command)
            proxies = {name: value for name, value in environment.items() if name.upper().endswith('_PROXY')}
            self.assertEqual(proxies, {'HTTP_PROXY': proxy, 'HTTPS_PROXY': proxy, 'ALL_PROXY': proxy})

    def test_a_proxy_goes_into_the_environment_of_the_run(self):
        calls = self.download(Options(_sandbox.out('proxy-env', 'one'), proxy=PROXY), [([], 0)])
        self.assertEqual(len(calls), 1)
        self.assert_proxy_only_in_the_environment(calls, PROXY)

    def test_the_reruns_of_the_item_carry_the_same_proxy(self):
        """A 429 run again after the cooldown (_cooled), then a failed subtitle run again without subtitles."""
        calls = self.download(Options(_sandbox.out('proxy-env', 'reruns'), MODES[4], subtitles=True, proxy=PROXY),
                              [(['ERROR: HTTP Error 429: Too Many Requests'], 1),
                               (['ERROR: ' + engine.SUBTITLE_FAILURE + ': HTTP Error 404'], 1),
                               ([], 0)])
        self.assertEqual(len(calls), 3)
        self.assertIn('--embed-subs', calls[1][0])
        self.assertNotIn('--embed-subs', calls[2][0], 'the third start is the rerun without subtitles')
        self.assert_proxy_only_in_the_environment(calls, PROXY)

    def test_the_next_item_without_a_proxy_gets_none(self):
        other = 'https://media.example.invalid/proxy-clip-2'
        out = _sandbox.out('proxy-env', 'two')
        calls, script = [], [([], 0), ([], 0)]

        def spy(command, **kwargs):
            if not is_engine(command):
                return REAL_POPEN(command, **kwargs)
            calls.append(dict(kwargs['env']))
            lines, code = script.pop(0)
            return REAL_POPEN([sys.executable, '-c', f'raise SystemExit({code})'], **kwargs)
        runner = engine.Runner(lambda kind, value: None)
        with mock.patch.object(engine.subprocess, 'Popen', side_effect=spy):
            runner.download([URL, other], Options(out, proxy=PROXY), {other: Options(out)})
        self.assertEqual([environment.get('ALL_PROXY') for environment in calls], [PROXY, INHERITED['ALL_PROXY']])
        self.assertEqual(calls[1].get('NO_PROXY'), INHERITED['NO_PROXY'], "the owner's own variables stay")

    def test_without_a_proxy_the_environment_is_the_process_environment(self):
        calls = self.download(Options(_sandbox.out('proxy-env', 'none')), [([], 0)])
        self.assertEqual(len(calls), 1)
        _command, environment = calls[0]
        expected = procutil.process_environment()
        expected.update(TEMP=environment['TEMP'], TMP=environment['TMP'])
        self.assertEqual(environment, expected)
        for name, value in INHERITED.items():
            self.assertEqual(environment[name], value, "the owner's own proxy variables stay")
        self.assertNotIn('--proxy', calls[0][0])


if __name__ == '__main__':
    unittest.main()

# quick
"""(2.0.6 C1) Failures that stay silent for the owner but leave a line in the log file.

    python -X utf8 -B test_quiet_failures.py

Runner._file_receipt: the video receipt of a file that was there before the item cannot be read from the
library: no receipt, as before, and a warning of the 'engine' logger.  SettingsUI.daily_engine_check: the
check fails: no event, no notice, as before, and a warning of the 'updater' logger.  (StudioApp.destroy's
library_closing failure is logged with logger.exception; it needs a window and is covered by reading.)
No window, no network.
"""
import _sandbox
import queue
import types
import unittest
from unittest import mock

import applog
import engine
import formats
import ui_settings
import updater
from engine import Options


class QuietFailureTests(unittest.TestCase):
    def test_a_receipt_that_cannot_be_read_is_logged(self):
        class Broken:
            def find_download(self, keys, format):
                raise RuntimeError('library locked')
        runner = engine.Runner(lambda kind, value: None, library=Broken())
        video = next(preset for preset in formats.PRESETS if preset.kind == 'video')
        item = engine.QueueItem(1, 'https://media.example.invalid/kept', Options(_sandbox.out('quiet'), video.id))
        path = _sandbox.out('quiet', 'kept [abc].mp4')
        runner._existing = {engine._normal(path)}
        with self.assertLogs(applog.get('engine'), 'WARNING') as logged:
            self.assertIsNone(runner._file_receipt(str(path), item))
        self.assertEqual(len(logged.output), 1)
        self.assertIn('video receipt could not be read (RuntimeError: library locked)', logged.output[0])

    def test_a_daily_check_that_fails_is_logged_and_stays_silent(self):
        events = queue.Queue()
        owner = types.SimpleNamespace(smoke_mode=False, check_engine_updates=types.SimpleNamespace(get=lambda: True),
                                      prefs={'last_engine_check': 0}, events=events)

        class Inline:
            def __init__(self, target, daemon=None):
                self.target = target

            def start(self):
                self.target()
        with mock.patch.object(updater, 'check_latest', side_effect=OSError('no route')), \
                mock.patch.object(ui_settings, 'engine_version', return_value='2026.11.23'), \
                mock.patch.object(ui_settings.threading, 'Thread', Inline), \
                self.assertLogs(applog.get('updater'), 'WARNING') as logged:
            ui_settings.SettingsUI.daily_engine_check(owner)
        self.assertTrue(events.empty(), 'nothing reaches the window')
        self.assertEqual(len(logged.output), 1)
        self.assertIn('daily engine check failed: no route', logged.output[0])


if __name__ == '__main__':
    unittest.main()

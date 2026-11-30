# quick
"""Subscription-only durable creation: external locks, restart, crash, replay and write failures."""
import _sandbox
from dataclasses import asdict
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

import library
import library_ui
import paths
import procutil
from collector import CollectOptions
from subscription_requests import SubscriptionRequests


CHILD = '''
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import library, subscription_requests, paths
if sys.argv[4] == 'locked-crash':
    library.set_ui_thread()
store = library.Library(sys.argv[2])
requests = subscription_requests.SubscriptionRequests(store)
path = Path(sys.argv[3])
if sys.argv[4] == 'commit-crash':
    def die(*args, **kwargs):
        __import__('os')._exit(17)
    paths.atomic_write_text = die
if sys.argv[4] == 'locked-crash':
    try:
        requests.apply(path)
    except library.sqlite3.OperationalError as error:
        if not library.is_busy(error):
            raise
        __import__('os')._exit(18)
elif sys.argv[4] == 'concurrent':
    import time
    for _ in range(100):
        try:
            requests.apply(path)
            break
        except library.sqlite3.OperationalError as error:
            if not library.is_busy(error):
                raise
            time.sleep(0.02)
    else:
        raise RuntimeError('replay did not finish')
else:
    requests.apply(path)
'''


class RequestTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        patcher = _sandbox.state_patch(self.root / 'state')
        patcher.start()
        self.addCleanup(patcher.stop)
        self.store = library.Library(self.root / 'library.sqlite3')
        self.requests = SubscriptionRequests(self.store)
        self.options = CollectOptions(['https://example.org/feed'], proxy='http://user:secret@example.org')
        self.values = ('feed', asdict(self.options), 3600, True, True)

    def child(self, request, mode='normal'):
        env = os.environ.copy()
        env['YTDLP_DESKTOP_STATE'] = str(paths.STATE_DIR)
        return subprocess.run([sys.executable, '-X', 'utf8', '-B', '-c', CHILD, str(_sandbox.SRC),
                               str(self.store.path), str(request), mode], env=env,
                              creationflags=procutil.HIDDEN, capture_output=True, text=True, timeout=15)

    def test_external_lock_then_restart_keeps_request_and_saves_once(self):
        request = self.requests.create(self.values)
        self.assertNotIn('secret', request.read_text(encoding='utf-8'))
        code = "import sqlite3,sys; d=sqlite3.connect(sys.argv[1]); d.execute('BEGIN EXCLUSIVE'); print('ready',flush=True); sys.stdin.readline(); d.rollback()"
        process = subprocess.Popen([sys.executable, '-B', '-c', code, str(self.store.path)],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   text=True, creationflags=procutil.HIDDEN)
        try:
            self.assertEqual(process.stdout.readline().strip(), 'ready')
            with library.worker_wait(0.01), self.assertRaises(sqlite3.OperationalError):
                self.requests.apply(request)
            self.assertTrue(request.exists())
            crashed = self.child(request, 'locked-crash')
            self.assertEqual(crashed.returncode, 18, crashed.stderr)
            self.assertTrue(request.exists())
        finally:
            process.communicate('\n', timeout=10)
        restarted = SubscriptionRequests(library.Library(self.store.path))
        key = restarted.apply(restarted.pending()[0])
        self.assertEqual([r['id'] for r in self.store.subscriptions()], [key])
        self.assertEqual(restarted.pending(), [])
        self.assertEqual(list(restarted.folder.glob('*.done')), [])

    def test_crash_after_commit_is_idempotent_and_keeps_later_edits(self):
        request = self.requests.create(self.values)
        result = self.child(request, 'commit-crash')
        self.assertEqual(result.returncode, 17, result.stderr)
        key = self.store.subscriptions()[0]['id']
        self.store.rename_subscription(key, 'renamed')
        self.store.configure_subscription(key, False, 0)
        self.requests.apply(request)
        rows = self.store.subscriptions()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]['name_text'], rows[0]['enabled'], rows[0]['interval']), ('renamed', 0, 0))

    def test_delete_after_commit_crash_invalidates_request_before_restart(self):
        request = self.requests.create(self.values)
        result = self.child(request, 'commit-crash')
        self.assertEqual(result.returncode, 17, result.stderr)
        self.assertFalse(list(self.requests.folder.glob('*.done')))
        key = self.store.subscriptions()[0]['id']
        self.assertTrue(self.store.delete_subscription(key))
        self.assertFalse(request.exists())
        result = self.child(request)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.store.subscriptions(), [])

    def test_delete_and_replay_share_the_process_lock(self):
        request = self.requests.create(self.values)
        result = self.child(request, 'commit-crash')
        self.assertEqual(result.returncode, 17, result.stderr)
        key = self.store.subscriptions()[0]['id']
        with self.requests._lock():
            # A replayer owns the lock: deletion must leave both row and request intact.
            with self.assertRaises(sqlite3.OperationalError):
                self.store.delete_subscription(key)
            self.assertTrue(request.exists())
            self.assertEqual(len(self.store.subscriptions()), 1)
        self.assertTrue(self.store.delete_subscription(key))
        self.assertEqual(self.child(request, 'concurrent').returncode, 0)
        self.assertEqual(self.store.subscriptions(), [])

    def test_receipt_prevents_leftover_request_resurrecting_deleted_subscription(self):
        request = self.requests.create(self.values)
        real = Path.unlink
        def locked(path, *args, **kwargs):
            if path == request:
                raise PermissionError('request in use')
            return real(path, *args, **kwargs)
        with mock.patch.object(Path, 'unlink', locked), self.assertRaises(PermissionError):
            self.requests.apply(request)
        self.store.delete_subscription(self.store.subscriptions()[0]['id'])
        self.requests.apply(request)
        self.assertEqual(self.store.subscriptions(), [])
        self.assertEqual(list(self.requests.folder.glob('*.done')), [])

    def test_saved_request_replayed_in_another_process_does_not_duplicate(self):
        request = self.requests.create(self.values)
        saved = request.read_text(encoding='utf-8')
        self.requests.apply(request)
        request.write_text(saved, encoding='utf-8')
        result = self.child(request)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.store.subscriptions()), 1)

    def test_two_processes_replaying_one_request_create_one_subscription(self):
        request = self.requests.create(self.values)
        env = os.environ.copy()
        env['YTDLP_DESKTOP_STATE'] = str(paths.STATE_DIR)
        processes = [subprocess.Popen([sys.executable, '-X', 'utf8', '-B', '-c', CHILD, str(_sandbox.SRC),
                                       str(self.store.path), str(request), 'concurrent'], env=env,
                                      creationflags=procutil.HIDDEN, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                      text=True) for _ in range(2)]
        try:
            for process in processes:
                _, errors = process.communicate(timeout=15)
                self.assertEqual(process.returncode, 0, errors)
        finally:
            for process in processes:
                if process.poll() is None:
                    process.kill()
                    process.communicate(timeout=5)
        self.assertEqual(len(self.store.subscriptions()), 1)
        self.assertEqual(self.requests.pending(), [])
        self.assertEqual(list(self.requests.folder.glob('*.done')), [])

    def test_request_for_another_library_and_nonobject_json_are_retained(self):
        request = self.requests.create(self.values)
        record = json.loads(request.read_text(encoding='utf-8'))
        for value in ([], dict(record, database='another library')):
            request.write_text(json.dumps(value), encoding='utf-8')
            with self.assertRaises(ValueError):
                self.requests.apply(request)
            self.assertTrue(request.exists())
        self.assertEqual(self.store.subscriptions(), [])

    def test_oversized_request_is_rejected_before_it_is_acknowledged(self):
        values = list(self.values)
        values[0] = 'x' * (1024 * 1024)
        with self.assertRaises(ValueError):
            self.requests.create(values)
        self.assertEqual(self.requests.pending(), [])

    def window(self):
        return SimpleNamespace(busy=False, library=self.store, subscription_requests=self.requests,
                               collection_options=lambda: self.options,
                               subscription_interval=SimpleNamespace(get=lambda: 3600),
                               subscription_media_only=SimpleNamespace(get=lambda: True),
                               subscription_first_new=SimpleNamespace(get=lambda: True),
                               refresh_library=mock.Mock(), subscription_tree=mock.Mock(),
                               subscription_selection=mock.Mock(), library_tabs=mock.Mock(),
                               show_page=mock.Mock(), append_log=mock.Mock(), history_writer=mock.Mock(),
                               library_busy=mock.Mock())

    def test_writable_library_saves_without_any_outbox_write(self):
        window = self.window()
        with mock.patch.object(self.requests, 'create', side_effect=PermissionError('read only')) as create:
            library_ui.LibraryUI.save_subscription(window)
        create.assert_not_called()
        self.assertEqual(len(self.store.subscriptions()), 1)
        self.assertFalse(self.requests.folder.exists())

    def test_ordinary_delete_needs_no_writable_outbox(self):
        key = self.store.subscription(*self.values)
        with mock.patch.object(SubscriptionRequests, '_lock', side_effect=PermissionError('read only')) as lock:
            self.assertTrue(self.store.delete_subscription(key))
        lock.assert_not_called()
        self.assertFalse(self.requests.folder.exists())

    def test_delete_invalidation_failure_is_visible_and_keeps_subscription(self):
        request = self.requests.create(self.values)
        self.assertEqual(self.child(request, 'commit-crash').returncode, 17)
        row = self.store.subscriptions()[0]
        window = self.window()
        window.selected_subscription = lambda: row
        window.subscription_checking = lambda _: False
        window.subscription_backoff = {}
        window.subscription_hint = mock.Mock()
        with mock.patch.object(Path, 'unlink', side_effect=PermissionError('request in use')), \
                mock.patch.object(library_ui.messagebox, 'askyesno', return_value=True), \
                mock.patch.object(library_ui.messagebox, 'showwarning') as warning:
            library_ui.LibraryUI._delete_subscription(window)
        warning.assert_called_once()
        self.assertTrue(request.exists())
        self.assertEqual(len(self.store.subscriptions()), 1)

    def test_failed_outbox_write_reports_failure_and_keeps_input(self):
        window = self.window()
        with mock.patch.object(self.store, 'subscription', side_effect=sqlite3.OperationalError('database is locked')), \
                mock.patch.object(paths, 'atomic_write_text', side_effect=PermissionError('read only')), \
                mock.patch.object(library_ui.messagebox, 'showwarning') as warning:
            library_ui.LibraryUI.save_subscription(window)
        warning.assert_called_once()
        window.history_writer.defer.assert_not_called()
        self.assertEqual(window.collection_options().urls, self.options.urls)
        self.assertEqual(self.requests.pending(), [])

    def test_startup_replays_and_refreshes_without_replacing_draft_input(self):
        self.requests.create(self.values)
        window = self.window()
        window.history_write = lambda task: (task(), True)[1]
        window.show_library_problem = mock.Mock()
        library_ui.LibraryUI.restore_subscriptions(window)
        window.refresh_library.assert_called_once()
        window.show_library_problem.assert_not_called()
        self.assertEqual(window.collection_options().urls, self.options.urls)
        self.assertEqual(len(self.store.subscriptions()), 1)


if __name__ == '__main__':
    unittest.main()

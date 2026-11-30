# quick
"""Explicit retry intent survives stop/failure; ordinary alias completion and replay stay idempotent."""
import _sandbox
from dataclasses import replace
from types import MethodType, SimpleNamespace
import unittest
from unittest import mock

import engine
import library
import library_ui
import ui_download
import unfinished
import urls
from test_queue import QueueCase, A, B, ok, fail


class ExplicitRetryTests(QueueCase):
    def setUp(self):
        super().setUp()
        self.store = library.Library(self.root / 'library.sqlite3')
        self.options = replace(self.options, skip_downloaded=True, batch_safe=False)
        self.old = self.root / 'old' / 'saved.opus'
        self.old.parent.mkdir()
        self.old.write_bytes(b'old')
        self.store.record_download([urls.link_key(A)], 'audio_best', A, 'old', str(self.old), 'older')
        self.job = self.store.create_job('download', '', dict(self.options.to_dict(), urls=[A, B]))

    def history(self, runner, kind, value):
        self.store.download_event(self.job, kind, value)

    def explicit(self, runner):
        own = replace(self.options, skip_downloaded=False, force_download=True)
        requests = runner.enqueue_retry([A], own)
        accepted = [request['url'] for request in requests]
        self.assertEqual(accepted, [A])
        self.store.extend_job(self.job, accepted, {A: own.to_dict()}, retries=requests)

    def test_skipped_then_explicit_retry_stopped_before_start_is_recoverable(self):
        def stop(runner, *_):
            self.explicit(runner)
            runner.cancel()
            return 1, False, None
        self.run_queue([A, B], [stop], library=self.store, hook=self.history)
        self.assertIn(A, self.of('done')[0]['pending_urls'])
        self.assertIn(A, [item['url'] for item in unfinished.load()])
        entry = next(item for item in library.job_downloads(self.store.job(self.job)['data']) if item['url'] == A)
        self.assertFalse(entry['done'])
        self.assertFalse(entry['options']['skip_downloaded'])
        self.assertEqual(entry['options']['output'], str(self.out))
        self.assertTrue(self.old.is_file())

    def test_skipped_then_explicit_retry_failed_or_succeeded(self):
        for succeeded in (False, True):
            with self.subTest(succeeded=succeeded):
                self.events.clear()
                self.job = self.store.create_job('download', '', dict(self.options.to_dict(), urls=[A, B]))
                def enqueue(runner, *_):
                    self.explicit(runner)
                    return 0, False, None
                self.run_queue([A, B], [enqueue, ok if succeeded else fail], library=self.store, hook=self.history)
                self.assertEqual(A in self.of('done')[0]['pending_urls'], not succeeded)
                self.assertEqual(A in [item['url'] for item in unfinished.load()], not succeeded)
                entry = next(item for item in library.job_downloads(self.store.job(self.job)['data']) if item['url'] == A)
                self.assertEqual(entry['done'], succeeded)

    def test_late_terminal_and_replayed_request_do_not_change_new_attempt(self):
        own = replace(self.options, skip_downloaded=False)
        request = dict(index=3, key=urls.link_key(A), format='audio_best', url=A, playlist=False)
        def done(index, success=False, skipped=''):
            self.store.download_event(self.job, 'item_done',
                                     dict(index=index, url=A, format='audio_best', success=success, skipped=skipped))
        done(1, skipped='downloaded')
        self.store.extend_job(self.job, [A], {A: own.to_dict()}, retries=[request])
        done(1, skipped='downloaded')       # the old event reaches storage after immediate retry recording
        self.assertFalse(library.job_downloads(self.store.job(self.job)['data'])[0]['done'])
        done(3, success=True)
        self.store.extend_job(self.job, [A], {A: own.to_dict()}, retries=[request])
        self.store.download_event(self.job, 'queued', dict(items=[dict(url=A, options=own.to_dict(), retry=request)]))
        self.assertTrue(library.job_downloads(self.store.job(self.job)['data'])[0]['done'])
        newer = dict(request, index=5)
        self.store.extend_job(self.job, [A], {A: own.to_dict()}, retries=[newer])
        done(3, success=True)
        self.store.extend_job(self.job, [A], {A: own.to_dict()}, retries=[request])
        self.assertFalse(library.job_downloads(self.store.job(self.job)['data'])[0]['done'])

    def test_row_retry_records_before_the_worker_drains_its_inbox(self):
        runner = engine.Runner(lambda *_: None)
        runner.items = [engine.QueueItem(1, A, self.options)]
        runner.items[0].state = 'skipped'
        runner.base_options, runner.opened, runner.closed = self.options, True, False
        window = SimpleNamespace(row_model=[dict(url=A, state='skipped', options=self.options)], busy=True,
                                 operation='download', runner=runner, library=self.store, download_job=self.job,
                                 proxy=SimpleNamespace(get=lambda: ''), cookies=SimpleNamespace(get=lambda: ''),
                                 append_rows=mock.Mock(), totals_changed=mock.Mock(), set_hint=mock.Mock())
        window.record_enqueued = MethodType(ui_download.DownloadUI.record_enqueued, window)
        ui_download.DownloadUI.retry_row(window, 0)
        self.assertTrue(runner.inbox[0].retry)
        self.assertEqual(self.store.job(self.job)['data']['retry_attempts'][0]['index'], 2)

    def test_worker_completion_before_immediate_ui_record_stays_completed(self):
        own = replace(self.options, skip_downloaded=False)
        request = dict(index=3, key=urls.link_key(A), format='audio_best', url=A, playlist=False)
        self.store.download_event(self.job, 'queued', dict(items=[dict(url=A, options=own.to_dict(), retry=request)]))
        self.store.download_event(self.job, 'item_done', dict(index=3, url=A, format='audio_best', success=True))
        self.store.extend_job(self.job, [A], {A: own.to_dict()}, retries=[request])
        self.assertTrue(library.job_downloads(self.store.job(self.job)['data'])[0]['done'])

    def resume_window(self):
        window = SimpleNamespace(busy=False, closing=False, bot_retry=None, library=self.store,
                                 history_tree=SimpleNamespace(selection=lambda: [self.job]),
                                 library_job=self.store.job, history_create=lambda task: task(),
                                 history_write=lambda task: (task(), True)[1],
                                 proxy=SimpleNamespace(get=lambda: ''), cookies=SimpleNamespace(get=lambda: ''),
                                 batch_safe=SimpleNamespace(get=lambda: False),
                                 skip_downloaded=SimpleNamespace(get=lambda: True))
        for name in ('save_settings', 'populate_queue', 'show_unfinished_tail', 'animate', 'clear_wait',
                     'place_task_actions', 'set_window_title', 'append_log', 'refresh_shell', 'show_page',
                     'after', 'append_rows', 'totals_changed', 'collection_contexts'):
            setattr(window, name, mock.Mock())
        for name in ('metrics', 'progress', 'current_title'):
            setattr(window, name, mock.Mock())
        window.set_busy = lambda value: setattr(window, 'busy', value)
        window.download_emit = lambda job, **_: lambda kind, value: self.store.download_event(job, kind, value)
        window.launch = MethodType(ui_download.DownloadUI.launch, window)
        for name in ('resume_launch', 'resume_options', 'resume_later', '_resume_later_step'):
            setattr(window, name, MethodType(getattr(library_ui.LibraryUI, name), window))
        return window

    def test_history_resume_launch_keeps_retry_intent_across_formats_and_another_stop(self):
        for other_retry in (False, True):
            with self.subTest(other_retry=other_retry):
                forced = replace(self.options, skip_downloaded=False, force_download=True)
                other = replace(self.options, mode='audio_mp3', skip_downloaded=not other_retry,
                                force_download=other_retry)
                self.job = self.store.create_job('download', '', dict(self.options.to_dict(), urls=[A, B]))
                self.store.extend_job(self.job, [A], {A: forced.to_dict()})
                self.store.extend_job(self.job, [A], {A: other.to_dict()})
                self.store.download_event(self.job, 'done', dict(cancelled=True))
                self.store.record_download([urls.link_key(A)], 'audio_mp3', A, 'old', str(self.old), 'older')
                self.store.record_download([urls.link_key(B)], 'audio_best', B, 'old', str(self.old), 'older')
                window = self.resume_window()
                for stop in (True, False):
                    window.busy = False
                    with mock.patch.object(ui_download.threading, 'Thread') as thread:
                        library_ui.LibraryUI.resume_history(window)
                    self.assertTrue(window.busy)
                    links, options, overrides = thread.call_args.kwargs['args']
                    self.job = window.download_job
                    entries = library.job_downloads(self.store.job(self.job)['data'])
                    self.assertEqual([(e['url'], e['format'], e['options'].get('force_download', False))
                                      for e in entries], [(A, 'audio_best', True), (B, 'audio_best', False),
                                                           (A, 'audio_mp3', other_retry)])
                    self.assertFalse(overrides[A].skip_downloaded)
                    self.assertTrue(options.skip_downloaded)
                    later = [(A, window.resume_options(entries[-1]['options'], [A]))]
                    self.assertEqual(later[0][1].skip_downloaded, not other_retry)
                    if stop:
                        window.runner.cancel()
                    def hook(runner, kind, value):
                        self.history(runner, kind, value)
                        if kind == 'item' and value['index'] == 1:
                            window._resume_later_step(runner, later)
                    before = len(self.commands)
                    steps = [] if stop else [ok] * (2 if other_retry else 1)
                    self.run_queue(links, steps, options=options, overrides=overrides,
                                   runner=window.runner, hook=hook)
                    self.assertEqual(len(self.commands) - before, len(steps))

    def test_idle_row_retry_persists_intent_and_only_true_is_accepted(self):
        window = self.resume_window()
        window.row_model = [dict(url=A, state='skipped', options=self.options)]
        with mock.patch.object(ui_download.threading, 'Thread'):
            ui_download.DownloadUI.retry_row(window, 0)
        stored = self.store.job(window.download_job)['data']['options']
        self.assertTrue(stored['force_download'])
        self.assertTrue(engine.Options.from_dict(stored).force_download)
        self.assertFalse(window.resume_options(stored, [A]).skip_downloaded)
        self.assertNotIn('force_download', self.options.to_dict())
        for value in (False, 1, 'true', None):
            raw = dict(stored, force_download=value)
            self.assertFalse(engine.Options.from_dict(raw).force_download)
            self.assertTrue(window.resume_options(raw, [A]).skip_downloaded)

    def test_alias_success_and_other_formats_keep_their_existing_meaning(self):
        def row(key, outcome, **more):
            return dict(url=A, key=key, format='audio_best', options=self.options.to_dict(), outcome=outcome, **more)
        failed = row('youtube:AAA', 'failed')
        alias = row('https://example.org/alias', 'done', media_keys=['youtube:AAA'])
        self.assertEqual(unfinished.merge([], [failed, alias]), [])
        self.assertEqual(unfinished.merge([], [alias, failed]), [])
        retry = dict(failed, retry=True)
        self.assertEqual([r['key'] for r in unfinished.merge([], [alias, retry])], ['youtube:AAA'])
        self.assertEqual(unfinished.merge([], [retry, alias]), [])
        other = dict(failed, format='audio_mp3')
        self.assertEqual([r['format'] for r in unfinished.merge([], [other, alias])], ['audio_mp3'])


if __name__ == '__main__':
    unittest.main()

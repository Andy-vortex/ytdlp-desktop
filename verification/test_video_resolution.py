# tier: all
# serial: Checks cancellation deadlines for a native probe and a blocked local HLS request.
"""Real local media checks for video request identities, old files and history evidence."""
import _sandbox

from collections import Counter
from dataclasses import replace
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import hashlib
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

import engine
import formats
from library import Library
import naming
import paths
import procutil
import unfinished
import urls


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class Handler(SimpleHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_GET(self):
        self.server.requests[self.path] += 1
        if self.path == self.server.block_at:
            self.server.block_at = None
            self.server.blocked.set()
            self.server.release.wait(20)
        try:
            super().do_GET()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass


class VideoResolutionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _sandbox.assert_isolated()
        cls.site = _sandbox.OUT / 'resolution-site'
        cls.site.mkdir(parents=True, exist_ok=True)
        variants = []
        for height, width in ((480, 854), (720, 1280), (1080, 1920)):
            folder = cls.site / str(height)
            folder.mkdir()
            subprocess.run(
                [str(paths.BIN / 'ffmpeg.exe'), '-y', '-v', 'error',
                 '-f', 'lavfi', '-i', f'testsrc2=size={width}x{height}:rate=10',
                 '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=48000',
                 '-t', '1.6', '-c:v', 'libx264', '-preset', 'ultrafast', '-crf', '30',
                 '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-b:a', '64k', '-g', '5',
                 '-hls_time', '0.5', '-hls_playlist_type', 'vod',
                 '-hls_segment_filename', str(folder / 'seg-%02d.ts'), str(folder / 'media.m3u8')],
                check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60,
                creationflags=procutil.HIDDEN, env=procutil.process_environment())
            variants += [f'#EXT-X-STREAM-INF:BANDWIDTH={height * 2000},RESOLUTION={width}x{height},CODECS="avc1.42c01f,mp4a.40.2"',
                         f'{height}/media.m3u8']
        master = '#EXTM3U\n' + '\n'.join(variants) + '\n'
        for name in ('master', 'first', 'second'):
            (cls.site / (name + '.m3u8')).write_text(master, encoding='utf-8')
        (cls.site / 'limited.m3u8').write_text('#EXTM3U\n' + '\n'.join(variants[2:4]) + '\n', encoding='utf-8')
        (cls.site / 'playlist.html').write_text(
            '<html><head><title>Resolution playlist</title></head><body>'
            '<video src="first.m3u8"></video><video src="second.m3u8"></video></body></html>', encoding='utf-8')
        cls.server = ThreadingHTTPServer(('127.0.0.1', 0), partial(Handler, directory=str(cls.site)))
        cls.server.daemon_threads = True
        cls.server.requests = Counter()
        cls.server.block_at = None
        cls.server.blocked = threading.Event()
        cls.server.release = threading.Event()
        cls.server.release.set()
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.base = f'http://127.0.0.1:{cls.server.server_port}'

    @classmethod
    def tearDownClass(cls):
        cls.server.release.set()
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(dir=_sandbox.OUT))
        self.store = Library(self.root / 'library.sqlite3')
        self.events = []
        self.link = self.base + '/master.m3u8'
        self.options = engine.Options(self.root / 'out', 'video_mp4', '720p', naming='title_id',
                                      batch_safe=False, embed_metadata=False, embed_cover=False)
        unfinished.save([])
        self.server.requests.clear()
        self.server.block_at = None
        self.server.blocked.clear()
        self.server.release.set()
        engine.Runner.reset_pacing()

    def start(self, options=None, link=None):
        options, link = options or self.options, link or self.link
        self.events = []
        job = self.store.create_job('download', '', dict(options.to_dict(), urls=[link]))

        def emit(kind, value):
            self.events.append((kind, value))
            self.store.download_event(job, kind, value)

        runner = engine.Runner(emit, self.store)
        return runner, lambda: runner.download([link], options)

    def run_download(self, options=None, link=None):
        runner, run = self.start(options, link)
        run()
        ended = [value for kind, value in self.events if kind == 'done']
        self.assertEqual(len(ended), 1, self.events)
        self.assertEqual(ended[0]['failed'], 0, self.events)
        self.assertFalse(ended[0]['cancelled'], self.events)
        return ended[0]

    def height(self, path):
        info = engine._video_info(path)
        self.assertIsNotNone(info, path)
        return info['height']

    def test_title_id_separates_720_1080_and_best(self):
        saved = []
        for resolution, expected in (('720p', 720), ('1080p', 1080), ('best', 1080), ('480p', 480)):
            result = self.run_download(replace(self.options, resolution=resolution))
            self.assertEqual(result['success'], 1)
            path = result['files'][0]
            self.assertEqual(self.height(path), expected)
            self.assertNotIn(path, [old for old, _hash in saved])
            for old, checksum in saved:
                self.assertEqual(digest(old), checksum)
            saved.append((path, digest(path)))

    def test_mkv_uses_its_own_work_identity_and_requested_height(self):
        low = self.run_download()['files'][0]
        mkv = self.run_download(replace(self.options, mode='video_mkv', resolution='1080p'))['files'][0]
        self.assertEqual(Path(mkv).suffix, '.mkv')
        self.assertEqual((self.height(low), self.height(mkv)), (720, 1080))

    def test_audio_names_and_readable_final_video_names_keep_their_contract(self):
        for preset in formats.PRESETS:
            for resolution in engine.RESOLUTIONS:
                scope = naming.video_scope(preset, resolution)
                if preset.kind == 'audio':
                    self.assertEqual(scope, '')
                    self.assertEqual(naming.output_template(scope), naming.OUTPUT_TEMPLATE)
                else:
                    work = 'Title [literal] [' + scope + '] [id]'
                    self.assertEqual(naming.target_stem(work, 'id', 'title', audio=False, scope=scope),
                                     'Title [literal]')
                    self.assertIsNone(naming.target_stem(work, 'id', 'title_id', scope=scope))

    def test_a_lower_source_earns_evidence_from_this_request_not_from_its_name(self):
        link = self.base + '/limited.m3u8'
        for resolution, key in (('1080p', 'video_mp4@1080p'), ('best', 'video_mp4')):
            with self.subTest(resolution=resolution):
                own = replace(self.options, naming='title', resolution=resolution)
                path = self.run_download(own, link)['files'][0]
                self.assertEqual(self.height(path), 720)
                row = self.store.find_download([urls.link_key(link)], key)
                item = engine.QueueItem(1, link, own)
                self.assertEqual(row['video']['height'], 720)
                self.assertTrue(engine._history_matches(row, item))
                unproven = {name: value for name, value in row.items() if name != 'video'}
                self.assertFalse(engine._history_matches(unproven, item))
                stale = dict(row, video=dict(row['video'], size=row['video']['size'] + 1))
                self.assertFalse(engine._history_matches(stale, item))
                self.assertEqual(self.run_download(replace(own, skip_downloaded=True), link)['skipped'], 1)

    def test_default_names_and_recorded_evidence_keep_skip_downloaded_working(self):
        plain = replace(self.options, naming='title')
        first = self.run_download(plain)['files'][0]
        self.assertNotIn('mp4-720p', Path(first).name)
        high = replace(plain, resolution='1080p')
        second = self.run_download(high)['files'][0]
        self.assertNotEqual(first, second)
        self.assertEqual((self.height(first), self.height(second)), (720, 1080))
        row = self.store.find_download([urls.link_key(self.link)], 'video_mp4@1080p')
        self.assertEqual(row['video']['height'], 1080)
        self.server.requests.clear()
        skipped = self.run_download(replace(high, skip_downloaded=True))
        self.assertEqual((skipped['success'], skipped['skipped']), (0, 1))
        self.assertEqual(self.server.requests, {})

    def test_old_incorrect_history_is_not_accepted_for_a_higher_resolution_or_best(self):
        low = self.run_download()['files'][0]
        old = self.root / 'out' / 'master [master].mp4'
        shutil.copyfile(low, old)
        checksum = digest(old)
        for resolution, key in (('1080p', 'video_mp4@1080p'), ('best', 'video_mp4')):
            job = self.store.create_job('download', '', {'urls': [self.link]})
            self.store.record_download([urls.link_key(self.link)], key, self.link, 'master', str(old), job)
            result = self.run_download(replace(self.options, resolution=resolution, skip_downloaded=True))
            self.assertEqual((result['success'], result['skipped']), (1, 0))
            self.assertEqual(self.height(result['files'][0]), 1080)
            self.assertEqual(digest(old), checksum)

    def test_a_legacy_file_at_the_exact_cap_can_still_be_skipped(self):
        low = self.run_download()['files'][0]
        job = self.store.create_job('download', '', {'urls': [self.link]})
        self.store.record_download([urls.link_key(self.link)], 'video_mp4@720p', self.link, 'master', low, job)
        result = self.run_download(replace(self.options, skip_downloaded=True))
        self.assertEqual((result['success'], result['skipped']), (0, 1))

    def test_playlist_and_archive_keep_each_resolution(self):
        for archived in (False, True):
            with self.subTest(archived=archived):
                own = replace(self.options, output=self.root / ('archived' if archived else 'playlist'),
                              playlist=not archived,
                              archive_root=str(self.root / 'archive') if archived else '')
                link = self.link if archived else self.base + '/playlist.html'
                low = self.run_download(own, link)['files']
                self.assertEqual(len(low), 1 if archived else 2)
                before = {path: digest(path) for path in low}
                high = self.run_download(replace(own, resolution='1080p'), link)['files']
                self.assertEqual(len(high), len(low))
                self.assertEqual({self.height(path) for path in low}, {720})
                self.assertEqual({self.height(path) for path in high}, {1080})
                self.assertTrue(set(low).isdisjoint(high))
                self.assertEqual({path: digest(path) for path in low}, before)
                high_before = {path: digest(path) for path in high}
                again = self.run_download(replace(own, resolution='1080p'), link)
                self.assertEqual({path: digest(path) for path in high}, high_before)
                self.assertEqual(again['failed'], 0)

    def test_stopped_hls_resumes_its_own_quality_after_another_quality_finishes(self):
        self.options = replace(self.options, batch_safe=True)  # one fragment at a time: the preceding one is durable
        pace = mock.patch.object(engine, 'PACE_SECONDS', (0, 0))
        pace.start()
        self.addCleanup(pace.stop)
        self.server.block_at = '/720/seg-01.ts'
        self.server.release.clear()
        runner, run = self.start()
        worker = threading.Thread(target=run)
        worker.start()
        try:
            self.assertTrue(self.server.blocked.wait(20), self.events)
            runner.cancel()
        finally:
            self.server.release.set()
            worker.join(20)
        self.assertFalse(worker.is_alive())
        self.assertTrue(any(Path(self.options.output).glob('*.part')))
        first_count = self.server.requests['/720/seg-00.ts']
        high = self.run_download(replace(self.options, resolution='1080p'))['files'][0]
        self.assertEqual(self.height(high), 1080)
        low = self.run_download()['files'][0]
        self.assertEqual(self.height(low), 720)
        self.assertEqual(self.server.requests['/720/seg-00.ts'], first_count, 'the completed fragment is reused')

    def test_probe_is_cancelled_and_its_child_is_reaped(self):
        path = self.root / 'existing.mp4'
        path.write_bytes(b'fixture')
        cancelled = threading.Event()
        processes = []
        real_popen = subprocess.Popen

        def sleeping(_command, **kwargs):
            process = real_popen([sys.executable, '-c', 'import time; time.sleep(60)'], **kwargs)
            processes.append(process)
            return process

        timer = threading.Timer(0.3, cancelled.set)
        timer.start()
        try:
            before = time.monotonic()
            with mock.patch.object(engine.subprocess, 'Popen', sleeping):
                self.assertIsNone(engine._video_info(path, cancelled))
            self.assertLess(time.monotonic() - before, 5)
            self.assertIsNotNone(processes[0].poll())
        finally:
            timer.cancel()
            for process in processes:
                if process.poll() is None:
                    process.kill()
                    process.wait()


if __name__ == '__main__':
    unittest.main()

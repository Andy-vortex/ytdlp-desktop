"""Durable creation requests for subscriptions only; no general history-event journal.

Each click has a random primary key. Pending files are fsynced before acknowledgement and
bound to one database path. A committed receipt prevents a leftover request from recreating
a subscription that was subsequently edited or deleted. The per-library OS lock serializes
replay by different processes without making the window wait.
"""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import uuid

import paths
from messages import msg

MAX_REQUEST_BYTES = 1024 * 1024


class SubscriptionRequests:
    def __init__(self, library):
        self.library = library
        self.database = os.path.normcase(str(Path(library.path).resolve()))
        digest = hashlib.sha256(self.database.encode('utf-8')).hexdigest()
        self.folder = paths.STATE_DIR / 'subscription-requests' / digest

    def pending(self):
        return sorted(self.folder.glob('*.pending.json'))

    def create(self, values):
        name, options, interval, media_only, first_new = values
        options = dict(options, proxy='')
        for key in ('resume', 'job_id', 'history_path'):
            options.pop(key, None)
        key = uuid.uuid4().hex
        path = self.folder / (key + '.pending.json')
        payload = {'version': 1, 'database': self.database, 'id': key,
                   'values': [name, options, interval, bool(media_only), bool(first_new)]}
        text = json.dumps(payload, ensure_ascii=False)
        if len(text.encode('utf-8')) > MAX_REQUEST_BYTES:
            raise ValueError(msg('core.library.request_too_large'))
        paths.atomic_write_text(path, text)
        return path

    @contextmanager
    def _lock(self):
        # This application and its CI run on Windows. Byte locks are released on a hard kill;
        # the permanent lock file avoids unlink/recreate races between replaying processes.
        import msvcrt
        self.folder.mkdir(parents=True, exist_ok=True)
        with open(self.folder / '.lock', 'a+b') as handle:
            handle.seek(0, os.SEEK_END)
            if not handle.tell():
                handle.write(b'\0')
                handle.flush()
            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as error:
                raise sqlite3.OperationalError('database is locked') from error
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)

    def apply(self, path):
        path = Path(path)
        key = path.name.removesuffix('.pending.json')
        if path.parent.resolve() != self.folder.resolve() or not re.fullmatch('[0-9a-f]{32}', key):
            raise ValueError(msg('core.library.request_invalid'))
        with self._lock():
            receipt = self.folder / (key + '.done')
            if receipt.is_file():
                path.unlink(missing_ok=True)
                receipt.unlink(missing_ok=True)
                return key
            try:
                if path.stat().st_size > MAX_REQUEST_BYTES:
                    raise ValueError(msg('core.library.request_too_large'))
                record = json.loads(path.read_text(encoding='utf-8'))
            except FileNotFoundError:
                # Another process already committed and removed this request.
                return key
            if not isinstance(record, dict):
                raise ValueError(msg('core.library.request_invalid'))
            values = record.get('values')
            if not (record.get('version') == 1 and record.get('database') == self.database
                    and record.get('id') == key and isinstance(values, list) and len(values) == 5
                    and isinstance(values[0], str) and isinstance(values[1], dict)
                    and isinstance(values[2], int) and all(type(v) is bool for v in values[3:])):
                raise ValueError(msg('core.library.request_invalid'))
            # Do not trust session credentials even if somebody edited the local request.
            values[1] = dict(values[1], proxy='')
            self.library.subscription(*values, key=key)
            # A receipt covers a failed pending-file unlink followed by deletion of the
            # subscription. Once the pending file is gone it can be collected safely too.
            paths.atomic_write_text(receipt, key + '\n')
            path.unlink(missing_ok=True)
            receipt.unlink(missing_ok=True)
            return key

    @contextmanager
    def deleting(self, key):
        """Invalidate a committed-but-unacknowledged creation before deleting its database row.

        Replay uses the same OS lock, so it cannot recreate the row between invalidation and
        deletion. Ordinary subscriptions have no request and need no state-directory write.
        """
        path = self.folder / (key + '.pending.json')
        if not re.fullmatch('[0-9a-f]{32}', key) or not path.exists():
            yield
            return
        with self._lock():
            path.unlink(missing_ok=True)
            (self.folder / (key + '.done')).unlink(missing_ok=True)
            yield

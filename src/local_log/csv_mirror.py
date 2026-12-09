"""Continuous daily CSV mirror of committed SQLite rows.

SQLite is authoritative. Healthy CSVs are reconciled and appended to.
A damaged daily file is preserved in recovery/ and rebuilt from committed rows.
"""
import csv
import json
import os
import re
import tempfile
import threading
import uuid
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from .log_store import FIELDS
from daily_log import FIELD_SOURCES

FORMAT = 'qchip.tec.raw-mirror.v1'
CSV_FIELDS = ('local_time_utc8',) + FIELDS
META = [('#format', FORMAT), ('#source', 'per-row hardware or simulation'), ('#timezone', 'UTC+08:00'),
        ('#field_sources', json.dumps(FIELD_SOURCES,separators=(',',':'))),
        ('#point_time', 'read_complete; sequential T/R/I/V; cached Tset/output/mode approximately 2 seconds')]
TZ = timezone(timedelta(hours=8))
RETRY_DELAY_SECONDS = 15


def local_time(ms):
    return datetime.fromtimestamp(ms / 1000, TZ).isoformat(timespec='milliseconds')


def cells(row):
    return [local_time(row['ts_ms'])] + ['' if row[key] is None else str(row[key]) for key in FIELDS]


def validate_settings(directory, prefix, allowed_root=None):
    path = Path(directory)
    if not path.is_absolute() or str(directory).startswith(('\\\\', '//')):
        raise ValueError('日志目录须为本机绝对路径')
    path = path.resolve()
    if allowed_root is not None:
        try:
            path.relative_to(Path(allowed_root).resolve())
        except ValueError:
            raise ValueError('模拟 Demo 只允许候选 runtime 目录内的独立日志文件夹') from None
    if (not isinstance(prefix, str) or not 1 <= len(prefix) <= 80
            or re.search(r'[<>:"/\\|?*\x00-\x1f]', prefix) or prefix.endswith((' ', '.'))):
        raise ValueError('文件名前缀为空或包含无效字符')
    return path, prefix


class CsvMirror:
    def __init__(self, store, directory, prefix='Arroyo_trace_SIMULATION'):
        self.store = store
        self.lock = threading.Lock()
        self.config_lock = threading.Lock()
        self.thread = None
        self.configure(directory, prefix)

    def configure(self, directory, prefix):
        directory, prefix = validate_settings(directory, prefix)
        with self.config_lock:
            self.close()
            with self.lock:
                self.directory, self.prefix = directory, prefix
                self.error = None
                self.mirrored = self.last_rowid = 0
                self.reconciling = True
                self.filename = None
                self.last_backup = None
            self.stop_event = threading.Event()
            self.thread = threading.Thread(target=self._run, name='daily-csv-mirror', daemon=True)
            self.thread.start()

    def status(self):
        with self.lock:
            return dict(directory=str(self.directory), prefix=self.prefix, format=FORMAT,
                        filename=self.filename, mirrored=self.mirrored,
                        pending=max(0, self.store.status()['records'] - self.mirrored),
                        reconciling=self.reconciling, error=self.error, last_backup=self.last_backup,
                        active=not self.error and self.thread is not None and self.thread.is_alive())

    def _identity(self, row):
        return row['session_id'], int(row['seq']), int(row['channel'])

    @staticmethod
    def _file_stamp(path):
        try:
            stat = path.stat()
        except FileNotFoundError:
            return None
        return stat.st_ino, stat.st_size, stat.st_mtime_ns

    def _validate_day(self, connection, path, day):
        with path.open('rb') as binary:
            if not binary.seek(0, os.SEEK_END):
                raise ValueError('CSV 为空')
            binary.seek(-1, os.SEEK_END)
            if binary.read(1) != b'\n':
                raise ValueError('CSV 尾行不完整')
        with path.open('r', encoding='utf-8-sig', newline='') as stream:
            reader = csv.reader(stream, strict=True)
            first = next(reader, None)
            if first and (re.fullmatch(r'CH\d+_time', first[0]) or first[0] == '#schema'):
                raise RuntimeError('该日期已有旧版格式的 CSV，请更换镜像目录或前缀：' + path.name)
            metadata = [first] + [next(reader, None) for _ in META[1:]]
            if metadata != [list(item) for item in META] or next(reader, None) != list(CSV_FIELDS):
                raise ValueError('CSV 格式不兼容')
            count = 0
            for values in reader:
                if count % 256 == 0 and self.stop_event.is_set():
                    raise InterruptedError('CSV 核对已取消')
                if len(values) != len(CSV_FIELDS):
                    raise ValueError('CSV 行不完整')
                identity = self._identity(dict(zip(CSV_FIELDS, values)))
                stored = connection.execute('SELECT * FROM samples WHERE session_id=? AND seq=? AND channel=?', identity).fetchone()
                if stored is None or cells(stored) != values or values[0][:10].replace('-', '') != day:
                    raise ValueError('CSV 与 SQLite 原始记录不一致')
                if not connection.execute('INSERT OR IGNORE INTO temp.csv_seen VALUES (?,?,?)', identity).rowcount:
                    raise ValueError('CSV 存在重复记录标识')
                count += 1
        return count

    def _rebuild_day(self, connection, path, start_ms, original_stamp):
        # The SELECT cursor fixes the snapshot. Only mark rows actually written;
        # new commits will be picked up by the usual rowid catch-up.
        recovery = self.directory / 'recovery'
        recovery.mkdir(exist_ok=True)
        fd, name = tempfile.mkstemp(dir=self.directory, prefix='.qchip-rebuild-', suffix='.tmp')
        temporary = Path(name)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8-sig', newline='') as stream:
                writer = csv.writer(stream)
                writer.writerows(META)
                writer.writerow(CSV_FIELDS)
                count = 0
                rows = connection.execute('SELECT * FROM samples WHERE ts_ms>=? AND ts_ms<? ORDER BY rowid',
                                          (start_ms, start_ms + 86400000))
                for batch in iter(lambda: rows.fetchmany(256), []):
                    if self.stop_event.is_set():
                        raise InterruptedError('CSV 重建已取消')
                    writer.writerows(cells(row) for row in batch)
                    connection.executemany('INSERT INTO temp.csv_seen VALUES (?,?,?)', map(self._identity, batch))
                    count += len(batch)
                stream.flush()
                os.fsync(stream.fileno())
            if self._file_stamp(path) != original_stamp:
                raise OSError('重建期间 CSV 已被修改，将重新核对：' + path.name)
            backup = recovery / (path.name + '.' + uuid.uuid4().hex + '.bak')
            path.rename(backup)
            with self.lock:
                self.last_backup = str(backup.relative_to(self.directory))
            os.replace(temporary, path)
            return count
        finally:
            temporary.unlink(missing_ok=True)

    def _reconcile(self, connection):
        connection.execute('CREATE TEMP TABLE IF NOT EXISTS csv_seen(session_id TEXT,seq INTEGER,channel INTEGER,PRIMARY KEY(session_id,seq,channel))')
        with connection:
            connection.execute('DELETE FROM temp.csv_seen')
        self.file_stamps = {}
        mirrored = 0
        with self.lock:
            self.mirrored = self.last_rowid = 0
            self.reconciling = True
        pattern = re.compile(re.escape(self.prefix) + r'_(\d{8})\.csv$')
        for path in sorted(self.directory.iterdir()):
            match = pattern.fullmatch(path.name)
            if not match:
                continue
            try:
                date = datetime.strptime(match[1], '%Y%m%d').replace(tzinfo=TZ)
            except ValueError:
                continue
            stamp = self._file_stamp(path)
            try:
                # Roll back identities from the whole file if a later row is bad.
                with connection:
                    count = self._validate_day(connection, path, match[1])
            except (ValueError, csv.Error, OverflowError):
                with connection:
                    count = self._rebuild_day(connection, path, int(date.timestamp()) * 1000, stamp)
                stamp = self._file_stamp(path)
            mirrored += count
            self.file_stamps[path] = stamp
        with self.lock:
            self.mirrored = mirrored

    def _append(self, path, rows):
        try:
            stream = path.open('x', encoding='utf-8-sig', newline='')
        except FileExistsError:
            stream = path.open('a', encoding='utf-8', newline='')
            new = False
        else:
            new = True
        with stream:
            writer = csv.writer(stream)
            if new:
                writer.writerows(META)
                writer.writerow(CSV_FIELDS)
            writer.writerows(cells(row) for row in rows)
            stream.flush()
            os.fsync(stream.fileno())

    def _mirror_to_disk(self):
        sink_lock = connection = None
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            sink_lock = (self.directory / (self.prefix + '.csv-mirror.lock')).open('a+b')
            if os.name == 'nt':
                import msvcrt
                if sink_lock.seek(0, 2) == 0:
                    sink_lock.write(b'0')
                    sink_lock.flush()
                sink_lock.seek(0)
                msvcrt.locking(sink_lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(sink_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            connection = self.store.read()
            connection.execute('PRAGMA temp_store=FILE')
            self._reconcile(connection)
            while not self.stop_event.is_set():
                rows = connection.execute('SELECT rowid AS mirror_rowid,* FROM samples WHERE rowid>? ORDER BY rowid LIMIT 256', (self.last_rowid,)).fetchall()
                groups = defaultdict(list)
                for row in rows:
                    if not connection.execute('SELECT 1 FROM temp.csv_seen WHERE session_id=? AND seq=? AND channel=?',self._identity(row)).fetchone():
                        day = local_time(row['ts_ms'])[:10].replace('-', '')
                        groups[self.directory / (self.prefix + '_' + day + '.csv')].append(row)
                if any(self._file_stamp(path) != self.file_stamps.get(path) for path in groups):
                    # Refresh seen IDs if a daily file was externally changed.
                    self._reconcile(connection)
                    continue
                for path, batch in groups.items():
                    self._append(path, batch)
                    self.file_stamps[path] = self._file_stamp(path)
                    connection.executemany('INSERT INTO temp.csv_seen VALUES (?,?,?)',[self._identity(row) for row in batch])
                    connection.commit()
                    with self.lock:
                        self.mirrored += len(batch)
                        self.filename = path.name
                if rows:
                    self.last_rowid = rows[-1]['mirror_rowid']
                else:
                    with self.lock:
                        self.reconciling = False
                    self.stop_event.wait(.1)
        finally:
            if connection is not None:
                connection.close()
            if sink_lock is not None:
                sink_lock.close()

    def _run(self):
        while not self.stop_event.is_set():
            try:
                self._mirror_to_disk()
                return
            except Exception as error:
                if self.stop_event.is_set():
                    return
                with self.lock:
                    self.error = 'CSV_MIRROR_FAILED: {}: {}'.format(type(error).__name__, error)
                    self.reconciling = False
                if not isinstance(error, OSError) or self.stop_event.wait(RETRY_DELAY_SECONDS):
                    return
                with self.lock:
                    self.error = None
                    self.reconciling = True

    def flush(self, timeout=20):
        import time
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            status = self.status()
            if status['error']:
                raise RuntimeError(status['error'])
            if not status['pending'] and not status['reconciling']:
                return
            time.sleep(.01)
        raise TimeoutError('CSV mirror is not caught up')

    def close(self):
        if self.thread is not None:
            self.stop_event.set()
            self.thread.join(20)
            if self.thread.is_alive():
                raise RuntimeError('CSV writer has not stopped')
            self.thread = None

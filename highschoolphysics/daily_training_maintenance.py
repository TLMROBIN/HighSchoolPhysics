"""Private online SQLite recovery points and exact-copy scratch cleanup."""
import argparse
from contextlib import contextmanager, ExitStack
from datetime import date
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
import time

from .batch_files import Halt, atomic_json, check_lock, digest_file, locked, sync_directory


DAY_NAME = re.compile(r"daily-\d{4}-\d{2}-\d{2}\.sqlite3")
LABEL = re.compile(r"[A-Za-z0-9_-]{1,60}")
MIGRATION_NAME = re.compile(r"migration-\d{4}-\d{2}-\d{2}-[A-Za-z0-9_-]{1,60}\.sqlite3")


# SQLite result codes are stable. Python 3.9/3.10 lack the sqlite3 constants.
SQLITE_OK, SQLITE_BUSY, SQLITE_LOCKED, SQLITE_DONE = 0, 5, 6, 101
SQLITE_STATUS = {0: "OK", 5: "BUSY", 6: "LOCKED", 10: "IOERR", 101: "DONE"}
MIB = 1024 * 1024
COPY_PAGES = 128
SIDECARS = ("-wal", "-shm", "-journal")
DEFAULTS = dict(rate_mib_s=12, copy_seconds=2100, stall_seconds=240,
                open_seconds=15, finalize_journal_seconds=180,
                integrity_check_seconds=900, graph_check_seconds=1800, sha256_seconds=600, manifest_seconds=30)


class BackupRun:
    def __init__(self):
        self.settings = {}
        for key, default in DEFAULTS.items():
            name = f"HSP_BACKUP_{key.upper()}"
            value = float(os.environ.get(name, default))
            if not math.isfinite(value) or value <= 0:
                raise Halt(f"{name} must be a positive finite number")
            self.settings[key] = value
        self.started = time.monotonic()

    def log(self, stage, event, started, **fields):
        now = time.monotonic()
        print(json.dumps(dict(stage=stage, event=event,
                              elapsed_s=round(now - self.started, 3),
                              stage_elapsed_s=round(now - started, 3), **fields)),
              file=sys.stderr, flush=True)

    @contextmanager
    def phase(self, stage):
        started = time.monotonic()
        deadline = started + self.settings[f"{stage}_seconds"]

        def check():
            if time.monotonic() >= deadline:
                raise Halt(f"backup_{stage}_timeout")

        self.log(stage, "start", started)
        try:
            yield check
            check()
        except BaseException as exc:
            self.log(stage, "error", started, error=str(exc),
                     sqlite_status=getattr(exc, "sqlite_errorcode", None))
            raise
        self.log(stage, "done", started)

    def digest(self, path):
        with self.phase("sha256") as check:
            return digest_file(path, check=check)


class CopyProgress:
    def __init__(self, run, page_size):
        self.run = run
        self.page_size = page_size
        self.started = self.last_step = self.last_net = self.last_log = time.monotonic()
        self.total = self.remaining = self.min_remaining = None
        self.busy = self.locked = self.recopies = self.net_pages = self.logged_pages = 0
        self.status = self.reported_remaining = self.reported_total = None

    def emit(self, event, *, error=None):
        now = time.monotonic()
        self.run.log("copy", event, self.started, sqlite_status=self.status,
                     sqlite_status_name=SQLITE_STATUS.get(self.status & 255, "ERROR")
                     if self.status is not None else None,
                     total_pages=self.total, remaining=self.remaining, min_remaining=self.min_remaining,
                     sqlite_remaining=self.reported_remaining, sqlite_total=self.reported_total,
                     window_progress_pages=self.net_pages - self.logged_pages, recopy_steps=self.recopies, busy=self.busy,
                     locked=self.locked, no_net_progress_s=round(now - self.last_net, 3),
                     mib_s=round(self.net_pages * self.page_size / MIB / max(now - self.started, 1e-9), 3),
                     error=error)
        self.logged_pages, self.last_log = self.net_pages, now

    def __call__(self, status, remaining, total):
        now = time.monotonic()
        self.status, self.reported_remaining, self.reported_total = status, remaining, total
        primary = status & 255
        done = primary == SQLITE_DONE or (primary == SQLITE_OK and total > 0 and remaining == 0)
        if not done and primary not in (SQLITE_OK, SQLITE_BUSY, SQLITE_LOCKED):
            self.emit("sqlite_error")
            return  # CPython propagates the native SQLite failure after the callback.

        if done or primary == SQLITE_OK:
            if self.total == total and self.remaining is not None and not done:
                if remaining > max(0, self.remaining - COPY_PAGES):
                    self.recopies += 1
            self.total, self.remaining = total, remaining
            previous_min = total if self.min_remaining is None else self.min_remaining
            if self.min_remaining is None or remaining < self.min_remaining:
                self.net_pages += previous_min - remaining
                self.min_remaining, self.last_net = remaining, now
        elif primary == SQLITE_BUSY:
            self.busy += 1
        else:
            self.locked += 1

        if done:
            self.emit("done")
            return
        blocked = primary in (SQLITE_BUSY, SQLITE_LOCKED)
        error = None
        if now - self.last_net >= self.run.settings["stall_seconds"]:
            error = "backup_busy_timeout" if blocked else "backup_stalled_no_net_progress"
        elif now - self.started >= self.run.settings["copy_seconds"]:
            error = "backup_busy_timeout" if blocked else "backup_copy_timeout"
        if error:
            self.emit("error", error=error)
            raise Halt(f"{error}: sqlite_status={status} remaining={self.remaining}")

        if now - self.last_log >= 10:
            self.emit("progress")
        if not blocked:
            # One CPython backup handle is kept across callbacks. Charge a full
            # step even when a competing writer forced these pages to be recopied.
            step_seconds = COPY_PAGES * self.page_size / MIB / self.run.settings["rate_mib_s"]
            budget_left = min(self.started + self.run.settings["copy_seconds"],
                              self.last_net + self.run.settings["stall_seconds"]) - now
            delay = min(step_seconds - (now - self.last_step), budget_left)
            if delay > 0:
                time.sleep(delay)
        self.last_step = time.monotonic()


@contextmanager
def database(path, mode="ro", *, timeout=2):
    connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode={mode}", uri=True, timeout=timeout)
    try:
        if mode == "ro":
            connection.execute("pragma query_only=on")
        yield connection
    finally:
        connection.close()


@contextmanager
def sqlite_deadline(connection, check):
    expired = False

    def progress():
        nonlocal expired
        try:
            check()
        except Halt:
            expired = True
        return int(expired)

    connection.set_progress_handler(progress, 1000)
    try:
        yield
    except sqlite3.OperationalError:
        if expired:
            check()
        raise
    finally:
        connection.set_progress_handler(None, 0)


def verify_copy(path, *, run=None):
    if path.is_symlink() or not path.is_file():
        raise Halt("恢复点文件不存在或不是受管文件")
    run = run or BackupRun()
    with run.phase("integrity_check") as check, database(path) as conn, sqlite_deadline(conn, check):
        if conn.execute("pragma integrity_check").fetchall() != [("ok",)]:
            raise Halt("恢复点完整性校验失败")
        check()
        if conn.execute("pragma foreign_key_check").fetchone():
            raise Halt("恢复点外键校验失败")
        check()
        if not conn.execute("select 1 from sqlite_master where type='table' and name='assessment_sessions'").fetchone():
            raise Halt("恢复点不是已初始化的 HighSchoolPhysics 数据库")
        conn.execute("select count(*) from assessment_sessions").fetchone()

        has_graph = conn.execute("""select 1 from sqlite_master where name in
            ('learning_graph_releases','learning_graph_heads','hsp_graph_migration')""").fetchone()
        if not has_graph and conn.execute("select 1 from sqlite_master where name='app_schema_migrations'").fetchone():
            has_graph = conn.execute("""select 1 from app_schema_migrations
                where feature='connected_learning_graph'""").fetchone()
    if has_graph:
        with run.phase("graph_check") as check, database(path) as conn, sqlite_deadline(conn, check):
            conn.row_factory = sqlite3.Row
            conn.execute("begin")
            try:
                from . import learning_graph_storage as storage
                storage.preflight(conn)
                storage.verify(conn)
            except (ImportError, RuntimeError, ValueError) as exc:
                raise Halt("恢复点图谱校验失败") from exc


def source_page_size(path):
    # Read the fixed DB header without waiting on a rollback-mode exclusive lock.
    # WAL mode cannot change page size. Invalid headers get the most conservative rate.
    with path.open("rb") as stream:
        header = stream.read(18)
    size = int.from_bytes(header[16:18], "big")
    if header.startswith(b"SQLite format 3\x00") and size in (512, 1024, 2048, 4096, 8192, 16384, 32768):
        return size
    return 65536


def create_copy(source, destination, *, run, prepare=None):
    # A kill can leave this private, hidden directory, never a named restore point.
    with tempfile.TemporaryDirectory(prefix=".copy-", dir=destination.parent) as directory:
        temp = Path(directory) / "snapshot.sqlite3"
        temp.touch(mode=0o600)
        with ExitStack() as stack:
            with run.phase("open"):
                incoming = stack.enter_context(database(source, timeout=0))
                outgoing = stack.enter_context(database(temp, "rw", timeout=0))
                progress = CopyProgress(run, source_page_size(source))
            # Busy waits are done by backup() at 50 ms, outside the progress callback.
            # A healthy step's explicit wait is inside the callback, between step calls.
            progress.emit("start")
            try:
                incoming.backup(outgoing, pages=COPY_PAGES, progress=progress, sleep=.05)
            except (OSError, sqlite3.Error, KeyboardInterrupt) as exc:
                progress.emit("error", error=str(exc))
                raise
            with run.phase("finalize_journal") as check:
                with sqlite_deadline(outgoing, check):
                    if outgoing.execute("pragma journal_mode=delete").fetchone() != ("delete",):
                        raise Halt("backup_finalize_journal_not_delete")
                stack.close()
                if any(temp.with_name(temp.name + suffix).exists() for suffix in SIDECARS):
                    raise Halt("backup_finalize_journal_sidecars_present")
                with temp.open("rb") as stream:
                    os.fsync(stream.fileno())
        verify_copy(temp, run=run)
        if prepare:
            prepare(temp)
        else:
            with run.phase("manifest") as check:
                os.link(temp, destination)
                try:
                    sync_directory(destination.parent)
                    check()
                except BaseException:
                    destination.unlink()
                    raise


class Maintenance:
    def __init__(self, source, root):
        source = source.resolve() if source is not None else None
        self.source, self.root = source, root.resolve()
        state = self.root / "maintenance.json"
        if source is None:
            if not state.is_file() or state.is_symlink():
                raise Halt("恢复需要已登记的受管备份目录")
            self.owner = json.loads(state.read_text())
            if (not isinstance(self.owner, list) or len(self.owner) != 3
                    or not isinstance(self.owner[0], str) or not Path(self.owner[0]).is_absolute()
                    or any(type(value) is not int for value in self.owner[1:])):
                raise Halt("备份目录的归属凭据无效")
            return
        stat = source.stat()
        self.owner = [str(source), stat.st_dev, stat.st_ino]
        if state.exists():
            if state.is_symlink() or json.loads(state.read_text()) != self.owner:
                raise Halt("维护目录已绑定其他主库")
        else:
            atomic_json(state, self.owner)

    def exists(self, path, kind, *, run=None):
        meta = path.with_suffix(".json")
        if path.is_symlink() or meta.is_symlink() or not path.is_file() or not meta.is_file():
            return False
        record = json.loads(meta.read_text())
        return (isinstance(record, dict) and record.get("kind") == kind and record.get("owner") == self.owner
                and record.get("file") == path.name and record.get("sha256") == (run.digest(path) if run else digest_file(path)))

    def eligible(self, *, run=None):
        result = []
        for path in sorted(self.root.glob("daily-*.sqlite3"), reverse=True):
            if DAY_NAME.fullmatch(path.name):
                try:
                    if self.verified(path, "daily", run=run):
                        result.append(path)
                except (Halt, OSError, sqlite3.Error, ValueError):
                    continue
        return result

    def verified(self, path, kind, *, run=None):
        if any(path.with_name(path.name + suffix).exists() for suffix in SIDECARS) or not self.exists(
                path, kind, run=run):
            return False
        verify_copy(path, run=run)
        return True

    @staticmethod
    def removable(path):
        return not any(path.with_name(path.name + suffix).exists()
                       for suffix in ("-wal", "-shm", "-journal", ".keep", ".lock"))

    def remove(self, path, kind, *, run=None):
        if not self.removable(path):
            return False
        try:
            with database(path, "rw") as connection:
                connection.execute("begin exclusive")
                if not self.exists(path, kind, run=run):
                    return False
                check_lock(self.root)
                path.unlink()
                path.with_suffix(".json").unlink()
            sync_directory(path.parent)
        except (Halt, sqlite3.OperationalError):
            return False
        return True

    def backup(self, day, migration=None, *, rotate=False):
        run = BackupRun()
        kind = "migration" if migration else "daily"
        name = f"migration-{day}-{migration}.sqlite3" if migration else f"daily-{day}.sqlite3"
        path = self.root / name
        meta = path.with_suffix(".json")
        pending = self.root / f".pending-{name}.json"

        def publish(record, temp=None):
            # A crash between the data link and final manifest leaves a recoverable
            # pending pair. The existing restore command ignores that pair.
            linked_manifest = False
            try:
                with run.phase("manifest") as check:
                    if temp is not None:
                        atomic_json(pending, record, before_replace=check)
                        os.link(temp, path)
                        sync_directory(path.parent)
                    check()
                    check_lock(self.root)
                    os.link(pending, meta)
                    linked_manifest = True
                    sync_directory(path.parent)
            except BaseException:
                if linked_manifest:
                    meta.unlink()
                    sync_directory(path.parent)
                if not os.path.lexists(path):
                    pending.unlink(missing_ok=True)
                raise

        has_pending = pending.is_file() and not pending.is_symlink()
        if path.is_file() and not path.is_symlink() and not os.path.lexists(meta) and has_pending:
            record = json.loads(pending.read_text())
            expected = dict(kind=kind, owner=self.owner, file=name, sha256=run.digest(path))
            if record != expected or any(path.with_name(path.name + suffix).exists() for suffix in SIDECARS):
                raise Halt("中断副本与待发布凭据不匹配，已保留")
            verify_copy(path, run=run)
            publish(record)
        elif os.path.lexists(path) or os.path.lexists(meta):
            if not self.verified(path, kind, run=run):
                raise Halt("同名文件缺少有效受管凭据，已保留")
        else:
            if pending.is_symlink():
                raise Halt("待发布凭据不是受管文件")

            def prepare(temp):
                publish(dict(kind=kind, owner=self.owner, file=name, sha256=run.digest(temp)), temp)

            create_copy(self.source, path, run=run, prepare=prepare)
        pending.unlink(missing_ok=True)
        removed, protected = [], []
        if rotate and not migration:
            eligible = self.eligible(run=run)
            if path not in eligible[:2]:
                raise Halt("本次备份不是最新两个已验证点之一，保留既有备份")
            if len(eligible) > 2:
                with tempfile.TemporaryDirectory(prefix=".restore-check-", dir=self.root.parent) as directory:
                    self.restore(name, Path(directory) / "school.sqlite3", run=run)
                for old in eligible[2:]:
                    (removed if self.remove(old, "daily", run=run) else protected).append(old.name)
        return dict(backup=str(path), verified=True, retained=path.exists(), removed=removed, protected=protected)

    def restore(self, name, output, *, run=None):
        run = run or BackupRun()
        if DAY_NAME.fullmatch(name):
            kind = "daily"
        elif MIGRATION_NAME.fullmatch(name):
            kind = "migration"
        else:
            raise Halt("请选择受管日备份或迁移前备份的文件名")
        point = self.root / name
        if not self.verified(point, kind, run=run):
            raise Halt("恢复点校验失败")
        output = output.parent.resolve() / output.name
        if (output == Path(self.owner[0]) or output.is_relative_to(self.root) or not output.parent.is_dir()
                or output.parent.stat().st_mode & 0o077):
            raise Halt("恢复目标须位于备份目录之外的 0700 私有目录")
        if any(os.path.lexists(str(output) + suffix) for suffix in ("", *SIDECARS)):
            raise Halt("恢复目标或同名 SQLite 旁文件已存在")
        create_copy(point, output, run=run)
        return dict(restored=str(output), backup=name, verified=True)

    def scratch(self, label):
        copies = self.eligible()
        if not copies:
            raise Halt("需要有效日恢复点")
        path = self.root / f"scratch-{label}.sqlite3"
        meta = path.with_suffix(".json")
        if meta.exists() or path.exists():
            raise Halt("临时副本编号已使用")
        fd, temp_name = tempfile.mkstemp(prefix=".scratch-", dir=self.root)
        try:
            with os.fdopen(fd, "wb") as stream, copies[0].open("rb") as source:
                while data := source.read(1024 * 1024):
                    stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            verify_copy(Path(temp_name))
            os.link(temp_name, path)
            atomic_json(meta, dict(kind="scratch", owner=self.owner, file=path.name, status="active",
                                   sha256=digest_file(path), recovery=copies[0].name, references=[]))
        finally:
            Path(temp_name).unlink(missing_ok=True)
        return dict(scratch=str(path), status="active")

    def finish(self, label):
        path = self.root / f"scratch-{label}.sqlite3"
        meta = path.with_suffix(".json")
        if not meta.is_file() or meta.is_symlink():
            raise Halt("临时副本未登记")
        data = json.loads(meta.read_text())
        if data.get("kind") != "scratch" or data.get("owner") != self.owner or data.get("references") != []:
            raise Halt("临时副本仍有引用或归属不明")
        if not self.removable(path):
            raise Halt("临时副本仍活动或被锁定")
        with database(path, "rw") as connection:
            connection.execute("begin exclusive")
            atomic_json(meta, dict(data, status="ended"))
        return dict(scratch=str(path), status="ended")

    def cleanup(self, apply):
        known = {digest_file(path) for path in self.eligible()}
        candidates, protected, removed = [], [], []
        for path in sorted(self.root.glob("scratch-*.sqlite3")):
            meta = path.with_suffix(".json")
            try:
                allowed = (self.exists(path, "scratch") and self.removable(path)
                           and self._scratch_ended(meta, known))
            except (OSError, ValueError):
                allowed = False
            if not allowed:
                protected.append(path.name)
                continue
            candidates.append(path.name)
            if apply:
                if self.remove(path, "scratch"):
                    removed.append(path.name)
                else:
                    protected.append(path.name)
        return dict(candidates=candidates, protected=protected, removed=removed)

    @staticmethod
    def _scratch_ended(meta, known):
        data = json.loads(meta.read_text())
        return data.get("status") == "ended" and data.get("references") == [] and data.get("sha256") in known


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, help="源库路径，恢复命令可省略")
    parser.add_argument("--store", type=Path, required=True)
    sub = parser.add_subparsers(dest="command", required=True)
    job = sub.add_parser("backup")
    job.add_argument("--date", type=date.fromisoformat, default=date.today())
    job.add_argument("--before-migration", metavar="LABEL")
    job.add_argument("--rotate", action="store_true", help="隔离恢复成功后，保留最近两个已验证日备份")
    sub.add_parser("scratch").add_argument("label")
    sub.add_parser("finish-scratch").add_argument("label")
    sub.add_parser("cleanup").add_argument("--apply", action="store_true")
    restore = sub.add_parser("restore", help="从已验证恢复点生成全新的本机数据库文件")
    restore.add_argument("--from", dest="restore_from", required=True, metavar="BACKUP_FILENAME")
    restore.add_argument("--output", type=Path, required=True, metavar="NEW_SQLITE_FILE")
    args = parser.parse_args(argv)
    db, root = args.db.resolve() if args.db else None, args.store.resolve()
    label = getattr(args, "label", None) or getattr(args, "before_migration", None)
    if label is not None and not LABEL.fullmatch(label):
        parser.error("标识只能包含英文字母、数字、横线与下划线")
    if getattr(args, "rotate", False) and args.before_migration:
        parser.error("--rotate 只适用于日备份")
    if db is None and args.command != "restore":
        parser.error("此命令需要 --db")
    if db is not None and (not db.is_file() or db.is_relative_to(root)):
        parser.error("使用独立私有备份目录，主库不能位于该目录内")
    try:
        with locked(root):
            if root.stat().st_mode & 0o077:
                raise Halt("备份目录权限过宽，请使用 0700")
            maintenance = Maintenance(db, root)
            if args.command == "backup":
                result = maintenance.backup(args.date.isoformat(), args.before_migration, rotate=args.rotate)
            elif args.command == "scratch":
                result = maintenance.scratch(args.label)
            elif args.command == "finish-scratch":
                result = maintenance.finish(args.label)
            elif args.command == "restore":
                result = maintenance.restore(args.restore_from, args.output)
            else:
                result = maintenance.cleanup(args.apply)
    except (Halt, OSError, sqlite3.Error, ValueError, KeyboardInterrupt) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

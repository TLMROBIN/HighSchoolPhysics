"""Private online SQLite recovery points and exact-copy scratch cleanup."""
import argparse
from contextlib import contextmanager
from datetime import date
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
import time

from .batch_files import Halt, atomic_json, digest_file, locked, sync_directory


DAY_NAME = re.compile(r"daily-\d{4}-\d{2}-\d{2}\.sqlite3")
LABEL = re.compile(r"[A-Za-z0-9_-]{1,60}")
MIGRATION_NAME = re.compile(r"migration-\d{4}-\d{2}-\d{2}-[A-Za-z0-9_-]{1,60}\.sqlite3")


@contextmanager
def database(path, mode="ro"):
    connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode={mode}", uri=True, timeout=2)
    try:
        if mode == "ro":
            connection.execute("pragma query_only=on")
        yield connection
    finally:
        connection.close()


def verify_copy(path):
    if path.is_symlink() or not path.is_file():
        raise Halt("恢复点文件不存在或不是受管文件")
    with database(path) as conn:
        if conn.execute("pragma integrity_check").fetchall() != [("ok",)]:
            raise Halt("恢复点完整性校验失败")
        if conn.execute("pragma foreign_key_check").fetchone():
            raise Halt("恢复点外键校验失败")
        if not conn.execute("select 1 from sqlite_master where type='table' and name='assessment_sessions'").fetchone():
            raise Halt("恢复点不是已初始化的 HighSchoolPhysics 数据库")
        conn.execute("select count(*) from assessment_sessions").fetchone()


def create_copy(source, destination, *, prepare=None):
    fd, filename = tempfile.mkstemp(prefix=".copy-", dir=destination.parent)
    os.close(fd)
    temp = Path(filename)
    try:
        with database(source) as incoming, database(temp, "rw") as outgoing:
            deadline = time.monotonic() + 300

            def check_timeout(status, remaining, total):
                if time.monotonic() >= deadline:
                    raise Halt("在线备份等待超时")

            incoming.backup(outgoing, pages=512, progress=check_timeout, sleep=.05)
            outgoing.execute("pragma journal_mode=delete")
        verify_copy(temp)
        with temp.open("rb") as stream:
            os.fsync(stream.fileno())
        if prepare:
            prepare(temp)
        # A manual file with the same name must be preserved.
        os.link(temp, destination)
        sync_directory(destination.parent)
    finally:
        temp.unlink(missing_ok=True)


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

    def exists(self, path, kind):
        meta = path.with_suffix(".json")
        if path.is_symlink() or meta.is_symlink() or not path.is_file() or not meta.is_file():
            return False
        record = json.loads(meta.read_text())
        return (isinstance(record, dict) and record.get("kind") == kind and record.get("owner") == self.owner
                and record.get("file") == path.name and record.get("sha256") == digest_file(path))

    def eligible(self):
        result = []
        for path in sorted(self.root.glob("daily-*.sqlite3"), reverse=True):
            if DAY_NAME.fullmatch(path.name):
                try:
                    if self.verified(path, "daily"):
                        result.append(path)
                except (Halt, OSError, sqlite3.Error, ValueError):
                    continue
        return result

    def verified(self, path, kind):
        if not self.exists(path, kind) or any(
                path.with_name(path.name + suffix).exists() for suffix in ("-wal", "-journal")):
            return False
        verify_copy(path)
        return True

    @staticmethod
    def removable(path):
        return not any(path.with_name(path.name + suffix).exists()
                       for suffix in ("-wal", "-shm", "-journal", ".keep", ".lock"))

    def remove(self, path, kind):
        if not self.removable(path):
            return False
        try:
            with database(path, "rw") as connection:
                connection.execute("begin exclusive")
                if not self.exists(path, kind):
                    return False
                path.unlink()
                path.with_suffix(".json").unlink()
            sync_directory(path.parent)
        except sqlite3.OperationalError:
            return False
        return True

    def backup(self, day, migration=None):
        kind = "migration" if migration else "daily"
        name = f"migration-{day}-{migration}.sqlite3" if migration else f"daily-{day}.sqlite3"
        path = self.root / name
        meta = path.with_suffix(".json")
        pending = self.root / f".pending-{name}.json"

        def finish_pending():
            record = json.loads(pending.read_text())
            expected = dict(kind=kind, owner=self.owner, file=name, sha256=digest_file(path))
            if record != expected:
                raise Halt("中断副本与待发布凭据不匹配，已保留")
            verify_copy(path)
            atomic_json(meta, record)

        has_pending = pending.is_file() and not pending.is_symlink()
        if path.is_file() and not path.is_symlink() and not os.path.lexists(meta) and has_pending:
            finish_pending()
        if os.path.lexists(path) or os.path.lexists(meta):
            if not self.verified(path, kind):
                raise Halt("同名文件缺少有效受管凭据，已保留")
        else:
            def prepare(temp):
                atomic_json(pending, dict(kind=kind, owner=self.owner, file=name, sha256=digest_file(temp)))

            create_copy(self.source, path, prepare=prepare)
            finish_pending()
        pending.unlink(missing_ok=True)
        removed, protected = [], []
        if not migration:
            eligible = self.eligible()
            if path not in eligible:
                raise Halt("本次备份不可用于恢复，保留既有备份")
            for old in eligible[2:]:
                (removed if self.remove(old, "daily") else protected).append(old.name)
        return dict(backup=str(path), verified=True, retained=path.exists(), removed=removed, protected=protected)

    def restore(self, name, output):
        if DAY_NAME.fullmatch(name):
            kind = "daily"
        elif MIGRATION_NAME.fullmatch(name):
            kind = "migration"
        else:
            raise Halt("请选择受管日备份或迁移前备份的文件名")
        point = self.root / name
        if not self.verified(point, kind):
            raise Halt("恢复点校验失败")
        output = output.parent.resolve() / output.name
        if (output == Path(self.owner[0]) or output.is_relative_to(self.root) or not output.parent.is_dir()
                or output.parent.stat().st_mode & 0o077):
            raise Halt("恢复目标须位于备份目录之外的 0700 私有目录")
        if any(os.path.lexists(str(output) + suffix) for suffix in ("", "-wal", "-shm", "-journal")):
            raise Halt("恢复目标或同名 SQLite 旁文件已存在")
        create_copy(point, output)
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
                result = maintenance.backup(args.date.isoformat(), args.before_migration)
            elif args.command == "scratch":
                result = maintenance.scratch(args.label)
            elif args.command == "finish-scratch":
                result = maintenance.finish(args.label)
            elif args.command == "restore":
                result = maintenance.restore(args.restore_from, args.output)
            else:
                result = maintenance.cleanup(args.apply)
    except (Halt, OSError, sqlite3.Error, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Private, immutable answer media. The SHA-256 identifies the original bytes."""

import argparse
import base64
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
import tempfile
import zlib

from .batch_files import Halt, sync_directory


PREFIX = "hsp-response-v1:"
REFERENCE = re.compile(PREFIX + r"([0-9a-f]{64})")
MAX_BYTES = 160 * 1024 * 1024
BACKUP_DIR = "response-media-v1"


def root_for_db(path):
    path = Path(path)
    return path.with_name(path.name + ".response-media")


def root_for_connection(conn):
    path = conn.execute("pragma database_list").fetchone()[2]
    return root_for_db(path) if path else None


def write_root(conn):
    if os.environ.get("HSP_RESPONSE_MEDIA_EXTERNAL") == "1":
        return root_for_connection(conn)
    return None


def reference(raw):
    return PREFIX + hashlib.sha256(raw).hexdigest()


def key_for(ref):
    match = REFERENCE.fullmatch(ref)
    if not match:
        raise Halt("答卷图片引用格式无效")
    return match[1]


def pack(raw):
    compressed = zlib.compress(raw)
    if len(compressed) + 1 < len(raw):
        return b"z" + compressed
    return b"r" + raw


def unpack(ref, stored):
    if stored[:1] == b"z":
        decoder = zlib.decompressobj()
        try:
            raw = decoder.decompress(stored[1:], MAX_BYTES + 1)
        except zlib.error as exc:
            raise Halt("答卷图片压缩内容无效") from exc
        if not decoder.eof or decoder.unused_data:
            raise Halt("答卷图片压缩内容无效")
    elif stored[:1] == b"r":
        raw = stored[1:]
    else:
        raise Halt("答卷图片存储格式无效")
    if len(raw) > MAX_BYTES or reference(raw) != ref:
        raise Halt("答卷图片完整性校验失败")
    return raw


def private_dir(path, create=False):
    if create:
        try:
            path.mkdir(mode=0o700)
        except FileExistsError:
            pass
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o077:
        raise Halt("答卷图片目录必须为私有目录")
    if create:
        # Another writer may have created the directory just before this one.
        sync_directory(path.parent)


def object_path(root, ref, create=False):
    key = key_for(ref)
    if root is None:
        raise Halt("答卷图片存储不可用")
    shard = root / key[:2]
    private_dir(root, create)
    private_dir(shard, create)
    return shard / key


def load_object(root, ref, *, durable=False):
    path = object_path(root, ref)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_size > MAX_BYTES + 1:
            raise Halt("答卷图片文件无效")
        stored = stream.read(MAX_BYTES + 2)
    raw = unpack(ref, stored)
    if durable:
        sync_directory(path.parent)
    return stored, raw


def publish_object(root, ref, stored):
    path = object_path(root, ref, create=True)
    fd, name = tempfile.mkstemp(prefix=".media-", dir=path.parent)
    temp = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(stored)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temp, path)
        except FileExistsError:
            load_object(root, ref, durable=True)
            return 0
        sync_directory(path.parent)
        return len(stored)
    finally:
        temp.unlink()


def write_image(root, raw):
    if root is None or not 0 < len(raw) <= MAX_BYTES:
        return raw
    ref = reference(raw)
    try:
        load_object(root, ref, durable=True)
    except FileNotFoundError:
        publish_object(root, ref, pack(raw))
    return ref


def read_image(root, value):
    if isinstance(value, bytes):
        return value
    return load_object(root, value)[1]


def read_scan_file(root, value):
    if value.startswith(PREFIX):
        return read_image(root, value)
    return base64.b64decode(value)


def scan_items(value):
    try:
        files = json.loads(value)
    except (ValueError, TypeError) as exc:
        raise Halt("扫描原件索引格式无效") from exc
    if not isinstance(files, list) or not all(
        isinstance(item, dict) and isinstance(item.get("data"), str) for item in files
    ):
        raise Halt("扫描原件索引格式无效")
    return files


def scan_files(value, replace):
    """Keep uploaded file metadata and noncanonical legacy base64 values verbatim."""
    files = scan_items(value)
    changed = False
    external = False
    for item in files:
        old = item["data"]
        new = replace(old)
        item["data"] = new
        changed |= old != new
        external |= new.startswith(PREFIX)
    if not changed:
        return value
    encoded = json.dumps(files, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    # Use BLOB to distinguish external indexes from legacy JSON text.
    return encoded.encode() if external else encoded


def encode_scan_file(value, store):
    if value.startswith(PREFIX):
        raise Halt("扫描上传原始编码无效")
    raw = base64.b64decode(value, validate=True)
    if not raw or len(raw) > MAX_BYTES or base64.b64encode(raw).decode() != value:
        return value
    return store(raw)


def columns(conn, table):
    return {row[1] for row in conn.execute(f"pragma table_info({table})")}


def image_fields(conn):
    if "png" in columns(conn, "exam_assets"):
        yield "exam_assets", ("png",), "student_id is not null"
    if {"front_image", "back_image"} <= columns(conn, "unmatched_answer_cards"):
        yield "unmatched_answer_cards", ("front_image", "back_image"), "1"


def snapshot_references(conn):
    refs = set()
    for table, fields, scope in image_fields(conn):
        for field in fields:
            for (ref,) in conn.execute(
                f"select {field} from {table} where {scope} and typeof({field})='text'"
            ):
                key_for(ref)
                refs.add(ref)
    if "files_json" in columns(conn, "response_scan_jobs"):
        # Also catch a reference that has been reserialized as legacy TEXT.
        for (files,) in conn.execute(
            "select files_json from response_scan_jobs where typeof(files_json)='blob' "
            "or instr(files_json, ?) > 0", (PREFIX,)
        ):
            external = False
            for item in scan_items(files):
                value = item["data"]
                if value.startswith(PREFIX):
                    key_for(value)
                    refs.add(value)
                    external = True
            if not external and isinstance(files, bytes):
                raise Halt("扫描原件索引缺少外部引用")
    return refs


def migrate(conn, root, *, apply=False, inline=False, limit=None):
    """Move one row per transaction. Already converted rows are their own checkpoint."""
    stats = dict(rows_changed=0, new_objects=0, new_object_bytes=0,
                 inline_before=0, inline_after=0, reached_limit=False)
    seen = set()

    def store(raw):
        ref = reference(raw)
        if ref not in seen:
            try:
                load_object(root, ref, durable=apply)
            except FileNotFoundError:
                stored = pack(raw)
                added = publish_object(root, ref, stored) if apply else len(stored)
                stats["new_objects"] += bool(added)
                stats["new_object_bytes"] += added
            seen.add(ref)
        return ref

    groups = list(image_fields(conn))
    if "files_json" in columns(conn, "response_scan_jobs"):
        groups.append(("response_scan_jobs", ("files_json",), "1"))
    for table, fields, scope in groups:
        scan = table == "response_scan_jobs"
        storage_type = "blob" if inline == scan else "text"
        candidates = " or ".join(f"typeof({field})='{storage_type}'" for field in fields)
        if scan and inline:
            candidates += " or instr(files_json, ?) > 0"
        next_rowid = -(1 << 63)
        select = ",".join(fields)
        while next_rowid < (1 << 63):
            if apply:
                conn.execute("begin immediate")
            try:
                row = conn.execute(f"""select rowid,{select} from {table}
                    where {scope} and ({candidates}) and rowid>=? order by rowid limit 1""",
                    (PREFIX, next_rowid) if scan and inline else (next_rowid,)).fetchone()
                if row is None:
                    if apply:
                        conn.rollback()
                    break
                rowid, *before = row
                next_rowid = rowid + 1
                if scan:
                    def replace_scan(value):
                        if inline:
                            return base64.b64encode(read_image(root, value)).decode() if value.startswith(PREFIX) else value
                        return value if value.startswith(PREFIX) else encode_scan_file(value, store)
                    after = [scan_files(before[0], replace_scan)]
                else:
                    after = []
                    for value in before:
                        if inline and isinstance(value, str):
                            value = read_image(root, value)
                        elif not inline and isinstance(value, bytes) and 0 < len(value) <= MAX_BYTES:
                            value = store(value)
                        after.append(value)
                if before != after:
                    if apply:
                        assignments = ",".join(field + "=?" for field in fields)
                        conn.execute(f"update {table} set {assignments} where rowid=?", (*after, rowid))
                    stats["rows_changed"] += 1
                    stats["inline_before"] += sum(len(v.encode() if isinstance(v, str) else v) for v in before)
                    stats["inline_after"] += sum(len(v.encode() if isinstance(v, str) else v) for v in after)
                if apply:
                    conn.commit()
            except BaseException:
                if apply:
                    conn.rollback()
                raise
            if limit is not None and stats["rows_changed"] >= limit:
                stats["reached_limit"] = True
                return stats
    return stats


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--apply", action="store_true", help="写入，省略时只做预演")
    parser.add_argument("--inline", action="store_true", help="将外置内容恢复到 SQLite")
    parser.add_argument("--limit", type=int, help="最多处理多少行")
    args = parser.parse_args(argv)
    if args.limit is not None and args.limit <= 0:
        parser.error("--limit 须为正数")
    db = args.db.resolve()
    mode = "rw" if args.apply else "ro"
    try:
        with closing(sqlite3.connect(f"{db.as_uri()}?mode={mode}", uri=True)) as conn:
            conn.execute("pragma foreign_keys=on")
            if not args.apply:
                conn.execute("pragma query_only=on")
                conn.execute("begin")
            if "assessment_sessions" not in {
                row[0] for row in conn.execute("select name from sqlite_master where type='table'")
            }:
                raise Halt("数据库不是已初始化的 HighSchoolPhysics 数据库")
            result = migrate(conn, root_for_db(db), apply=args.apply, inline=args.inline, limit=args.limit)
            result.update(db_page_bytes=conn.execute("pragma page_size").fetchone()[0],
                          db_pages=conn.execute("pragma page_count").fetchone()[0],
                          db_free_pages=conn.execute("pragma freelist_count").fetchone()[0],
                          preview=not args.apply, inline=args.inline)
    except (Halt, OSError, sqlite3.Error, ValueError, TypeError, KeyError) as exc:
        # Legacy malformed JSON and base64 may expose source metadata through error details.
        print(str(exc) if isinstance(exc, Halt) else "答卷图片迁移失败，请在私有环境核对库与存储状态",
              file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

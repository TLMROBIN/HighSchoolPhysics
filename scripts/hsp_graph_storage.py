"""Offline, closed SQLite files only. Stop all users, checkpoint and close first.

python3 -B scripts/hsp_graph_storage.py [inspect] --source CLOSED
python3 -B scripts/hsp_graph_storage.py build --source CLOSED --target NEW --version 19
Use resume, verify or reverse with the same path flags. No in-place switch.
Keep NEW.graph.json private with NEW. Supply the larger measured additional
peak via --peak-bytes (20% is added), including logs, growth and temporary files.
"""
import argparse
from contextlib import closing, contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import struct
import subprocess
import sys
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))

from highschoolphysics import learning_graph_storage as storage, response_media
from highschoolphysics.batch_files import Halt, atomic_json, digest_file, sync_directory

GRAPH = "learning_graph_releases"
HEADS = "learning_graph_heads"
FEATURES = "app_schema_migrations"
FEATURE = "connected_learning_graph"
MARKER = "hsp_graph_migration"
SEQUENCE = "sqlite_sequence"
FIELDS = ("id", "school_id", "version", "graph_json", "author_id", "source", "created_at")
PRAGMAS = ("page_size", "auto_vacuum", "application_id", "user_version")
MIB = 1024 ** 2
BATCH_BYTES = 64 * MIB
SIDECARS = ("-wal", "-shm", "-journal")


def require(ok, code):
    if not ok:
        raise Halt(code)


def checked_path(path):
    path = Path(os.path.abspath(path))
    require(path == path.resolve() and not path.is_symlink() and not path.name.endswith(SIDECARS),
            "unsafe_path")
    return path


def identity(path):
    st = path.lstat()
    require(path.is_file() and not path.is_symlink() and st.st_nlink == 1, "unsafe_file")
    return [str(path), st.st_dev, st.st_ino]


def closed(path, *, recovery=False):
    for suffix in SIDECARS:
        side = Path(str(path) + suffix)
        if os.path.lexists(side):
            require(recovery and suffix == "-journal" and identity(side)
                    and not side.stat().st_mode & 0o077, "database_not_closed")


def fingerprint(path):
    closed(path)
    st = path.stat()
    return [*identity(path), st.st_size, st.st_mtime_ns, st.st_ctime_ns]


def journal(path):
    with path.open("rb") as stream:
        header = stream.read(20)
    require(header[:16] == b"SQLite format 3\0" and header[18:20] in (b"\1\1", b"\2\2"),
            "invalid_sqlite_header")
    return "wal" if header[18] == 2 else "delete"


@contextmanager
def readonly(path):
    stamp = fingerprint(path)
    # A closed WAL-format file opened normally, even mode=ro, creates -wal/-shm.
    # Only use immutable after refusing *all* sidecars on this offline source.
    mode = "?mode=ro" + ("&immutable=1" if journal(path) == "wal" else "")
    with closing(sqlite3.connect(path.as_uri() + mode, uri=True, timeout=0)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("pragma query_only=on")
        conn.execute("begin")
        yield conn
    require(stamp == fingerprint(path), "file_changed")


def quote(name):
    return '"' + name.replace('"', '""') + '"'


def scalar(conn, sql):
    return conn.execute(sql).fetchone()[0]


def pragmas(conn):
    return {p: scalar(conn, "pragma " + p) for p in PRAGMAS}


def schema(conn):
    return [tuple(r) for r in conn.execute(
        "select type,name,tbl_name,sql from sqlite_master where sql is not null order by rowid")
        if r[1] != MARKER]


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def layout(conn):
    require(scalar(conn, "pragma encoding") == "UTF-8", "unsupported_encoding")
    items = schema(conn)
    tables = {}
    for kind, name, table, sql in items:
        if kind != "table":
            require(table != HEADS, "unsupported_head_object")
            continue
        if name == HEADS:
            continue
        require(not name.startswith("sqlite_") or name == SEQUENCE, "unsupported_internal_table")
        cols = list(conn.execute("pragma table_xinfo(" + quote(name) + ")"))
        require(cols and all(not col["hidden"] and col["name"].lower() not in ("rowid", "oid", "_rowid_")
                             for col in cols), "generated_or_shadowed_columns")
        require(not sql.upper().startswith("CREATE VIRTUAL"), "virtual_table")
        try:
            conn.execute("select rowid from " + quote(name) + " limit 0")
        except sqlite3.Error as exc:
            raise Halt("without_rowid") from exc
        tables[name] = [col["name"] for col in cols]
    require(GRAPH in tables and FEATURES in tables and
            any(r[:3] == ("trigger", "graph_release_no_update", GRAPH) for r in items),
            "missing_graph_schema")
    return {t: tables[t] for t in sorted(tables, key=lambda t: (
        0 if t == FEATURES else 1 if t == GRAPH else 3 if t == SEQUENCE else 2, t))}


def rows(conn, table, columns, version):
    if table == GRAPH:
        ids = conn.execute("select rowid,id from learning_graph_releases order by school_id,version")
        for row in storage.iter_releases(conn):
            key = next(ids, None)
            require(key and key[1] == row["id"], "release_order")
            yield (key[0], *(row[k] for k in FIELDS))
        require(next(ids, None) is None, "release_count")
        return
    sql = "select rowid," + ",".join(map(quote, columns)) + " from " + quote(table) + " order by rowid"
    for row in conn.execute(sql):
        if table == FEATURES and row["feature"] == FEATURE:
            values = list(row)
            values[1 + columns.index("version")] = version
            yield tuple(values)
        else:
            yield tuple(row)


def update_hash(h, row):
    size = 0
    for value in row:
        if value is None:
            tag, data = b"N", b""
        elif isinstance(value, str):
            tag, data = b"T", value.encode("utf-8")
        elif isinstance(value, bytes):
            tag, data = b"B", value
        elif isinstance(value, int):
            tag, data = b"I", struct.pack(">q", value)
        else:
            tag, data = b"R", struct.pack(">d", value)
        h.update(tag + struct.pack(">Q", len(data)))
        h.update(data)
        size += len(data)
    return size


def checkpoint(n, key, h):
    return [n, key, h.hexdigest()]


def check_database(conn, *, building=False):
    if not building:
        storage.preflight(conn)
    require([r[0] for r in conn.execute("pragma integrity_check")] == ["ok"], "integrity_check")
    require(conn.execute("pragma foreign_key_check").fetchone() is None, "foreign_key_check")
    return storage.verify(conn)


def inventory(conn, *, building=False):
    count = check_database(conn, building=building)
    actual = storage.schema_version(conn)
    tables = layout(conn)
    result = dict(pragmas=pragmas(conn), tables={}, releases=[], schools={}, features={},
                  schema=digest(sorted(r for r in schema(conn) if r[1] not in (GRAPH, HEADS, SEQUENCE))))
    for table, columns in tables.items():
        h, n, key = hashlib.sha256(), 0, None
        for row in rows(conn, table, columns, actual):
            n += 1
            key = row[0]
            update_hash(h, row)
            if table == GRAPH:
                release = dict(zip(FIELDS, row[1:]))
                raw = release.pop("graph_json").encode("utf-8")
                school, v = release["school_id"], release["version"]
                result["schools"].setdefault(school, [v, v])[1] = v
                result["releases"].append(dict(release, rowid=key, size=len(raw),
                                               sha256=hashlib.sha256(raw).hexdigest()))
            elif table == FEATURES:
                entry = dict(zip(columns, row[1:]))
                result["features"][entry["feature"]] = entry["version"]
        result["tables"][table] = checkpoint(n, key, h)
    require(count == len(result["releases"]), "release_count")
    require(type(actual) is int and result["features"].get(FEATURE) == actual, "missing_feature")
    if "diagnostic_sessions" in tables and "graph_release_id" in tables["diagnostic_sessions"]:
        result["references"] = [list(r) for r in conn.execute(
            "select rowid,school_id,graph_release_id from diagnostic_sessions "
            "where graph_release_id is not null order by rowid")]
    return result


def sizes(conn, path):
    page = scalar(conn, "pragma page_size")
    st = path.stat()
    result = dict(file_bytes=st.st_size, allocated_bytes=st.st_blocks * 512,
                  page_bytes=scalar(conn, "pragma page_count") * page,
                  freelist_count=scalar(conn, "pragma freelist_count"),
                  available_bytes=shutil.disk_usage(path.parent).free)
    if scalar(conn, "select sqlite_compileoption_used('ENABLE_DBSTAT_VTAB')"):
        result["objects"] = {name: n * page for name, n in conn.execute(
            "select name,count(*) from dbstat group by name")}
    return result


def report(conn, path, data):
    return dict(version=storage.schema_version(conn), tables=len(data["tables"]),
                releases=len(data["releases"]), schools=len(data["schools"]),
                raw_bytes=sum(r["size"] for r in data["releases"]), **sizes(conn, path))


class Budget:
    def __init__(self, path, reserve, peak):
        require(min(reserve, peak) >= 0, "negative_budget")
        self.path, self.reserve = path, reserve
        self.stats = dict(min_free=shutil.disk_usage(path.parent).free, peak_allocated=0, peak_files={})
        self.check((peak * 6 + 4) // 5)

    def check(self, upcoming=0):
        free = shutil.disk_usage(self.path.parent).free
        self.stats["min_free"] = min(free, self.stats["min_free"])
        files = {}
        for suffix in ("", *SIDECARS, ".graph.json"):
            p = Path(str(self.path) + suffix)
            if p.exists():
                files[suffix or "db"] = p.stat().st_blocks * 512
        total = sum(files.values())
        if total > self.stats["peak_allocated"]:
            self.stats.update(peak_allocated=total, peak_files=files)
        require(free >= self.reserve + upcoming, "insufficient_disk")


def tool_id():
    head = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "HEAD"],
                          capture_output=True, text=True, check=False)
    return dict(commit=head.stdout.strip(), tool=digest_file(__file__),
                codec=digest_file(storage.__file__), sqlite=sqlite3.sqlite_version)


def create_target(src, dst, task, objects):
    for key, value in pragmas(src).items():
        dst.execute(f"pragma {key}={value}")
    dst.execute("create table hsp_graph_migration(binding text primary key, progress text not null)")
    dst.execute("begin immediate")
    for kind, name, table, sql in objects:
        if kind == "table" and name not in (GRAPH, HEADS, SEQUENCE):
            dst.execute(sql)
    storage.create_schema(dst, task["version"])
    state = dict(done={}, schema=digest(schema(dst)), ready=False)
    dst.execute("insert into hsp_graph_migration values(?,?)", (digest(task), json.dumps(state)))
    dst.commit()
    return state


def save(dst, state, budget):
    require(dst.in_transaction, "lost_transaction")
    dst.execute("update hsp_graph_migration set progress=?", (json.dumps(state),))
    budget.check()
    dst.commit()


def progress(dst, task):
    records = dst.execute("select * from hsp_graph_migration").fetchall()
    require(len(records) == 1 and records[0]["binding"] == digest(task), "task_changed")
    state = json.loads(records[0]["progress"])
    require(digest(schema(dst)) == state["schema"], "schema_changed")
    return state


def compare_prefix(src, dst, tables, state, version):
    require(set(state["done"]) <= tables.keys(), "unknown_cursor")
    for table, columns in tables.items():
        h, n, key = hashlib.sha256(), 0, None
        source = rows(src, table, columns, version)
        for actual in rows(dst, table, columns, version):
            expected = next(source, None)
            require(actual == expected, "target_row_changed")
            update_hash(h, actual)
            key, n = actual[0], n + 1
        require(checkpoint(n, key, h) == state["done"].get(
            table, checkpoint(0, None, hashlib.sha256())), "cursor_mismatch")
    if FEATURES in state["done"]:
        require(storage.schema_version(dst) == version, "version_changed")
        require(storage.verify(dst) == state["done"].get(GRAPH, [0])[0], "prefix_graph_changed")


def copy_rows(src, dst, task, state, budget, check_source):
    version = task["version"]
    tables = layout(src)
    if state["done"]:
        compare_prefix(src, dst, tables, state, version)
    else:
        for table in (*tables, *([HEADS] if version == 20 else [])):
            require(not dst.execute("select 1 from " + quote(table) + " limit 1").fetchone(),
                    "unexpected_target_rows")
    if state["ready"]:
        return
    page = scalar(dst, "pragma page_size")
    for table, columns in tables.items():
        h = hashlib.sha256()
        skip = state["done"].get(table, [0])[0]
        sql = ("insert into " + quote(table) + "(rowid," + ",".join(map(quote, columns))
               + ") values(?" + ",?" * len(columns) + ")")
        def flush():
            # SQLite maintains these automatically. Only the source high-water
            # marks, loaded last, may survive a checkpoint.
            if SEQUENCE in tables and table != SEQUENCE:
                dst.execute("delete from sqlite_sequence")
            check_source()
            save(dst, state, budget)

        batch, size = 0, 0
        for n, row in enumerate(rows(src, table, columns, version), 1):
            if n <= skip:
                update_hash(h, row)
                continue
            row_size = update_hash(h, row)
            if batch and size + row_size > BATCH_BYTES:
                flush()
                batch, size = 0, 0
            if not batch:
                check_source()
                dst.execute("begin immediate")
            if table == GRAPH or not batch or size // MIB != (size + row_size) // MIB:
                budget.check((size + row_size) * (4 if table == GRAPH else 2) + page * 8)
            if table == GRAPH:
                release = dict(zip(FIELDS, row[1:]))
                storage.insert_release(dst, release, rowid=row[0],
                                       policy={18: "raw", 19: "zlib", 20: "b8"}[version])
                require(storage.get_release(dst, release["school_id"], release["id"]) == release,
                        "release_readback")
            else:
                dst.execute(sql, row)
            batch += 1
            size += row_size
            state["done"][table] = checkpoint(n, row[0], h)
            if batch >= (8 if table == GRAPH else 1024) or size >= BATCH_BYTES:
                flush()
                batch, size = 0, 0
        if batch:
            flush()

    dst.execute("begin immediate")
    for kind, name, table, sql in schema(src):
        if kind != "table":
            check_source()
            budget.check()
            dst.execute(sql)
    state.update(ready=True, schema=digest(schema(dst)))
    save(dst, state, budget)


def expected(src, data, version):
    # Only the graph feature value differs in the logical inventory.
    columns = layout(src)[FEATURES]
    h, n, key = hashlib.sha256(), 0, None
    for row in rows(src, FEATURES, columns, version):
        update_hash(h, row)
        n += 1
        key = row[0]
    return dict(data, tables={**data["tables"], FEATURES: checkpoint(n, key, h)},
                features={**data["features"], FEATURE: version})


def random_reads(conn, data):
    releases = data["releases"]
    if not releases:
        return
    for i in sorted({0, len(releases) // 2, len(releases) - 1}):
        expected_row = releases[i]
        row = storage.get_release(conn, expected_row["school_id"], expected_row["id"])
        require(row and all(row[k] == expected_row[k] for k in FIELDS if k != "graph_json")
                and hashlib.sha256(row["graph_json"].encode()).hexdigest() == expected_row["sha256"],
                "random_readback")


def sealing_record(conn, binding):
    return dict(stage="SEALING", binding=binding, schema=digest(schema(conn)))


def verify_target(path, task_hash):
    with readonly(path) as conn:
        building = conn.execute("select 1 from sqlite_master where name=?", (MARKER,)).fetchone()
        if building:
            record = conn.execute("select binding, progress from hsp_graph_migration").fetchone()
            require(record and record[0] == task_hash and json.loads(record[1])["ready"], "not_ready")
        else:
            gate = Path(str(path) + ".graph-pending")
            require(json.loads(gate.read_text()) == sealing_record(conn, task_hash), "missing_seal")
        data = inventory(conn, building=bool(building))
        random_reads(conn, data)
        return dict(checksum=digest(data), version=storage.schema_version(conn))


def migrate(src, source, target, info, task, args, budget):
    manifest = Path(str(target) + ".graph.json")
    gate = Path(str(target) + ".graph-pending")
    accepted = None
    resume = args.command == "resume"
    if resume:
        require(identity(manifest) and not manifest.stat().st_mode & 0o077, "unsafe_manifest")
        saved = json.loads(manifest.read_text())
        accepted = saved.pop("acceptance", None)
        require(identity(target) == saved["target"] and not target.stat().st_mode & 0o077,
                "wrong_target")
        task.update(target=saved["target"], batch=saved["batch"], version=saved["version"],
                    k=saved["k"])
        require(task == saved and (args.version is None or args.version == task["version"]),
                "source_or_tool_changed")
        require(os.path.lexists(gate) and identity(gate), "migration_not_pending")
        phase = json.loads(gate.read_text())
        require(phase == task["batch"] or (isinstance(phase, dict)
                and phase.get("binding") == digest(task) and phase.get("stage") == "SEALING"), "gate_mismatch")
        closed(target, recovery=True)
    else:
        require(not os.path.lexists(manifest) and not os.path.lexists(target), "target_exists")
        closed(target)
        version = 18 if args.command == "reverse" else args.version or 19
        current = storage.schema_version(src)
        require((args.command == "reverse" and current > 18 and args.version in (18, None))
                or (args.command == "build" and version > current), "invalid_direction")
        if version == 18:
            budget.check(sum(r["size"] for r in info["releases"]))
        budget.check(len(json.dumps(task).encode()) * 2 + MIB)
        batch = uuid.uuid4().hex
        require(not os.path.lexists(gate), "maintenance_conflict")
        atomic_json(gate, batch, exclusive=True)
        require(identity(gate) and json.loads(gate.read_text()) == batch, "maintenance_conflict")
        fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
        os.close(fd)
        task.update(batch=batch, version=version, k=8 if version == 20 else 0,
                    target=identity(target))
        atomic_json(manifest, task, exclusive=True)
        require(identity(manifest) and json.loads(manifest.read_text()) == task, "manifest_conflict")

    evidence = fingerprint(manifest)
    gate_stamp = fingerprint(gate)

    def check_source():
        require(fingerprint(source) == task["source"], "source_changed")
        require(identity(target) == task["target"], "target_changed")
        require(fingerprint(manifest) == evidence, "manifest_changed")
        require(fingerprint(gate) == gate_stamp, "gate_changed")

    with manifest.open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        check_source()
        with closing(sqlite3.connect(target.as_uri() + "?mode=rw", uri=True, timeout=0)) as dst:
            dst.row_factory = sqlite3.Row
            dst.execute("pragma foreign_keys=off")
            dst.execute("pragma synchronous=full")
            sealed = resume and not dst.execute("select 1 from sqlite_master where name=?", (MARKER,)).fetchone()
            if sealed:
                require(phase == sealing_record(dst, digest(task)), "unverified_seal")
                require(journal(target) == task["journal"], "journal_mode_mismatch")
            else:
                require(not accepted, "inconsistent_seal")
                state = progress(dst, task) if resume else create_target(src, dst, task, schema(src))
            try:
                require(pragmas(dst) == pragmas(src), "pragmas_changed")
                if not sealed:
                    copy_rows(src, dst, task, state, budget, check_source)
            finally:
                dst.rollback()
                dst.execute("pragma foreign_keys=on")
                require(scalar(dst, "pragma foreign_keys"), "foreign_keys_disabled")

        check_source()
        closed(target)
        stamp = fingerprint(target)
        child = subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()),
                                "--source", str(target), "--pending", digest(task)],
                               capture_output=True, text=True)
        require(child.returncode == 0, "independent_verification_failed")
        comparison = expected(src, info, task["version"])
        require(json.loads(child.stdout) == dict(checksum=digest(comparison), version=task["version"]),
                "full_database_mismatch")
        require(digest_file(source) == task["sha256"], "source_changed")
        check_source()
        require(stamp == fingerprint(target), "target_changed")
        budget.check(MIB)
        if accepted:
            require(accepted["sha256"] == digest_file(target)
                    and accepted["logical_sha256"] == digest(comparison), "changed_after_seal")
        if not sealed:
            with closing(sqlite3.connect(target.as_uri() + "?mode=rw", uri=True, timeout=0)) as dst:
                dst.row_factory = sqlite3.Row
                dst.execute("pragma foreign_keys=on")
                require(progress(dst, task)["ready"], "not_ready")
                # If the process dies after DROP, the external gate still binds
                # this batch and schema. Resume repeats independent full verification.
                atomic_json(gate, sealing_record(dst, digest(task)))
                gate_stamp = fingerprint(gate)
                require(scalar(dst, "pragma journal_mode=" + task["journal"]) == task["journal"],
                        "journal_mode_mismatch")
                with dst:
                    dst.execute("begin exclusive")
                    dst.execute("drop table hsp_graph_migration")
                    storage.preflight(dst)
                    require(not dst.execute("pragma foreign_key_check").fetchone(), "foreign_key_check")
                    check_source()
                    budget.check()
        closed(target)
        with target.open("rb") as stream:
            os.fsync(stream.fileno())
        sync_directory(target.parent)
        with readonly(target) as dst:
            storage.preflight(dst)
            result = report(dst, target, comparison)
        budget.check()
        result.update(batch=task["batch"], **budget.stats)
        if accepted:
            result = {k: v for k, v in accepted.items() if k not in ("sha256", "logical_sha256")}
        check_source()
        atomic_json(manifest, dict(task, acceptance=dict(result, sha256=digest_file(target),
                                                        logical_sha256=digest(comparison))))
        require(fingerprint(gate) == gate_stamp and fingerprint(source) == task["source"], "seal_changed")
        gate.unlink()
        sync_directory(target.parent)
        return result


def run(args):
    source = checked_path(args.source)
    if args.pending:
        return verify_target(source, args.pending)
    stamp = fingerprint(source)
    with readonly(source) as src:
        # Graph conversion copies SQLite alone. Inline any external media first.
        if args.command in ("build", "resume", "reverse"):
            require(not response_media.snapshot_references(src), "inline_response_media_before_conversion")
        data = inventory(src)
        if args.command == "inspect" or (args.command == "verify" and not args.target):
            require(args.version in (None, storage.schema_version(src)), "version_mismatch")
            require(not args.target, "unexpected_target")
            random_reads(src, data)
            return report(src, source, data)
        require(args.target, "missing_target")
        target = checked_path(args.target)
        require(target != source and not (target.exists() and target.samefile(source)), "same_file")
        if args.command == "verify":
            with readonly(target) as dst:
                actual = inventory(dst)
                require(args.version in (None, storage.schema_version(dst)), "version_mismatch")
                require(actual == expected(src, data, storage.schema_version(dst)), "full_database_mismatch")
                require(journal(target) == journal(source), "journal_mode_mismatch")
                random_reads(dst, actual)
                return report(dst, target, actual)
        require(target.parent.is_dir() and not target.parent.stat().st_mode & 0o077,
                "private_target_directory_required")
        budget = Budget(target, args.reserve_bytes, args.peak_bytes)
        task = dict(source=stamp, sha256=digest_file(source), journal=journal(source),
                    encoding="UTF-8", schema=digest(schema(src)), inventory=data, tool=tool_id())
        require(fingerprint(source) == stamp, "source_changed")
        result = migrate(src, source, target, data, task, args, budget)
        result["source"] = report(src, source, data)
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", nargs="?", default="inspect",
                        choices=("inspect", "build", "resume", "verify", "reverse"))
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--target", type=Path)
    parser.add_argument("--version", type=int, choices=(18, 19, 20))
    parser.add_argument("--reserve-bytes", type=int, default=12 * 1024 ** 3)
    parser.add_argument("--peak-bytes", type=int, default=0)
    parser.add_argument("--pending", help=argparse.SUPPRESS)
    args = parser.parse_args()
    start = time.monotonic()
    try:
        result = run(args)
        if not args.pending:
            result.update(verified=True, elapsed_s=round(time.monotonic() - start, 3))
        print(json.dumps(result))
        return 0
    except Exception as exc:
        print(json.dumps(dict(error=str(exc) if isinstance(exc, Halt) else type(exc).__name__)))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

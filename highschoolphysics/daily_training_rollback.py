"""Transactional batch deltas and guarded reversal for daily training."""
import base64
from contextlib import contextmanager
import hashlib
import json
import sqlite3

from . import response_media
from .errors import StateConflict
from .response_workflow import digest, identifier

# Upload source files, conversions and audit events survive a rollback.
TRACKED = frozenset({
    "parsed_question_items", "question_import_batches", "question_bank_imports",
    "content_operation_keys", "import_item_publications", "question_content_groups",
    "question_content_revisions", "question_content_bindings", "content_asset_refs",
    "questions", "papers", "paper_questions", "answer_card_templates",
    "assessment_sessions", "assessment_participants", "question_version_snapshots",
    "snapshot_content_bindings", "exam_assets", "response_import_batches",
    "student_responses", "response_evidence", "response_decisions", "response_review_items",
})
ACTIONS = ("insert", "update", "delete")
IMMUTABLE_HISTORY = frozenset({"response_evidence", "response_decisions"})
APPEND_TRACKED = frozenset({
    "assessment_participants", "student_responses", "response_evidence", "response_decisions",
    "wrong_questions", "response_publications",
})


def quoted(identifier):
    return '"' + identifier.replace('"', '""') + '"'


def literal(value):
    return "'" + value.replace("'", "''") + "'"


def encoded(values, fingerprint=False):
    items = []
    for value in values:
        if isinstance(value, bytes):
            binary = hashlib.sha256(value).hexdigest() if fingerprint else base64.b64encode(value).decode()
            items.append({"blob": binary})
        else:
            items.append(value)
    return json.dumps(items, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def decoded(text):
    return tuple(base64.b64decode(value["blob"]) if isinstance(value, dict) else value for value in json.loads(text))


def row_hash(values):
    return hashlib.sha256(encoded(values, True).encode()).hexdigest()


def original_asset(root, columns, values):
    image = columns.index("png")
    return (*values[:image], response_media.read_image(root, values[image]), *values[image + 1:])


def shape(conn, table):
    info = conn.execute(f"pragma table_info({quoted(table)})").fetchall()
    cols = [row["name"] for row in info]
    pk = [row["name"] for row in sorted(info, key=lambda row: row["pk"]) if row["pk"]]
    return cols, pk or ["rowid"]


def _fields(ref, columns):
    return ",".join(f"{ref}.{quoted(col)}" for col in columns)


@contextmanager
def journal(conn, user, batch, *, response_append=False):
    """Keep row deltas in the same transactions as existing domain mutations."""
    conn.create_function("daily_pack", -1, lambda *args: encoded(args))
    conn.create_function("daily_hash", -1, lambda *args: row_hash(args))
    media_root = response_media.root_for_connection(conn)
    active = []
    tracked = APPEND_TRACKED if response_append else TRACKED
    resource = "response_append" if response_append else "daily_training"
    try:
        for table in sorted(tracked):
            cols, pk = shape(conn, table)
            if not cols:
                raise StateConflict(f"日常训练需要当前数据库结构 ({table})")
            pack, hash_row = "daily_pack", "daily_hash"
            if table == "exam_assets":
                # Keep prior row hashes and archived before-images independent of storage format.
                asset_cols = tuple(cols)
                conn.create_function("daily_pack_asset", -1,
                                     lambda *args: encoded(original_asset(media_root, asset_cols, args)))
                conn.create_function("daily_hash_asset", -1,
                                     lambda *args: row_hash(original_asset(media_root, asset_cols, args)))
                pack, hash_row = "daily_pack_asset", "daily_hash_asset"
            for action in ACTIONS:
                name = f"daily_log_{table}_{action}"
                row = "old" if action == "delete" else "new"
                before = "null" if action == "insert" else f"{pack}({_fields('old', cols)})"
                after = "null" if action == "delete" else f"{hash_row}({_fields('new', cols)})"
                archive = f"daily_pack({_fields('new', cols)})" if action == "insert" and table in IMMUTABLE_HISTORY else "null"
                columns = literal(json.dumps(cols, ensure_ascii=False))
                conn.execute(f"""create temp trigger {quoted(name)} after {action} on main.{quoted(table)}
                    begin
                        insert into audit_events(id,school_id,actor_id,action,resource_type,resource_id,detail_json)
                        values ('daily-delta-'||lower(hex(randomblob(16))),{literal(user['school_id'])},
                            {literal(user['id'])},{literal(resource + '_delta')},{literal(resource)},{literal(batch)},
                            json_object('table',{literal(table)},'op',{literal(action)},'columns',{columns},
                                        'key',daily_pack({_fields(row, pk)}),'old',{before},'after',{after},'archive',{archive}));
                    end""")
                active.append(name)
        yield
    finally:
        if conn.in_transaction:
            conn.rollback()
        for name in reversed(active):
            conn.execute(f"drop trigger temp.{quoted(name)}")


def _where(pk):
    return " and ".join(f"{quoted(column)} is ?" for column in pk)


def _row(conn, table, pk, values):
    return conn.execute(f"select * from {quoted(table)} where {_where(pk)}", values).fetchone()


@contextmanager
def _guard(conn):
    """Abort unexpected cascades, including dependencies from outside the batch."""
    allowed = []
    conn.create_function("daily_undo_ok", -1, lambda *args: int(bool(allowed) and args == allowed[0]))
    names = []
    try:
        tables = conn.execute("""select name from sqlite_master where type='table' and name not like 'sqlite_%'
                              and sql not like 'CREATE VIRTUAL TABLE%'""").fetchall()
        for (table,) in tables:
            _, pk = shape(conn, table)
            for action in ACTIONS:
                name = f"daily_guard_{table}_{action}"
                ref = "new" if action == "insert" else "old"
                conn.execute(f"""create temp trigger {quoted(name)} before {action} on main.{quoted(table)}
                    when daily_undo_ok({literal(table)},{literal(action)},{_fields(ref, pk)})=0
                    begin
                        select raise(abort,'daily_undo_external_dependency');
                    end""")
                names.append(name)
        yield allowed
    finally:
        for name in reversed(names):
            conn.execute(f"drop trigger temp.{quoted(name)}")


def _undo(conn, delta, allowed, tracked):
    table, op = delta["table"], delta["op"]
    if table not in tracked or op not in ACTIONS:
        raise StateConflict("回滚台账不匹配")
    cols, pk = shape(conn, table)
    if cols != json.loads(delta["columns"]):
        raise StateConflict(f"数据库结构已变化 ({table})")
    values = decoded(delta["key"])
    current = _row(conn, table, pk, values)
    fields = tuple(current) if current else None
    if fields is not None and table == "exam_assets":
        fields = original_asset(response_media.root_for_connection(conn), cols, fields)
    observed = row_hash(fields) if fields is not None else None
    if observed != delta["after"]:
        raise StateConflict(f"检测到后续修改 ({table})")
    before = decoded(delta["old"]) if delta["old"] else None
    if op == "insert":
        if table in IMMUTABLE_HISTORY and (not delta.get("archive") or tuple(current) != decoded(delta["archive"])):
            raise StateConflict("不可变作答证据未完整归档")
        allowed[:] = [(table, "delete", *values)]
        conn.execute(f"delete from {quoted(table)} where {_where(pk)}", values)
    elif op == "update":
        allowed[:] = [(table, "update", *values)]
        cols_set = ",".join(f"{quoted(col)}=?" for col in cols)
        conn.execute(f"update {quoted(table)} set {cols_set} where {_where(pk)}", (*before, *values))
    else:
        allowed[:] = [(table, "insert", *values)]
        names = ",".join(map(quoted, cols))
        conn.execute(f"insert into {quoted(table)}({names}) values({','.join('?' for _ in cols)})", before)
    restored = _row(conn, table, pk, values)
    if (tuple(restored) if restored else None) != before:
        raise StateConflict(f"回滚回读失败 ({table})")


def was_rolled_back(conn, scope):
    return conn.execute(
        """select 1 from audit_events where action='daily_training_rolled_back'
           and school_id=? and actor_id=? and resource_id=?""", scope).fetchone() is not None


def rollback(conn, user, batch_id, token=None, *, response_append=False):
    scope = user["school_id"], user["id"], batch_id
    resource = "response_append" if response_append else "daily_training"
    conn.execute("begin immediate")
    try:
        if conn.execute("""select 1 from audit_events where action=? and school_id=? and actor_id=? and resource_id=?""",
                        (resource + "_rolled_back", *scope)).fetchone():
            conn.rollback()
            return dict(batch_id=batch_id, already_rolled_back=True)
        if response_append:
            batch = conn.execute("""select b.assessment_id,e.detail_json from response_import_batches b
                join audit_events e on e.resource_id=b.id and e.school_id=b.school_id and e.actor_id=b.created_by
                where b.school_id=? and b.created_by=? and b.id=? and b.status='published'
                and e.action='response_appended'""", scope).fetchone()
            if not batch:
                raise StateConflict("找不到已发布的追加批次")
            latest = conn.execute("""select id from response_publications where assessment_id=?
                order by version desc limit 1""", (batch["assessment_id"],)).fetchone()
            if not latest or latest["id"] != json.loads(batch["detail_json"])["publication_id"]:
                raise StateConflict("本考试已有后续发布或更正，须从最近一次追加开始核对")
        rows = conn.execute(
            """select id,detail_json from audit_events where action=?
               and school_id=? and actor_id=? and resource_id=? order by rowid desc""",
            (resource + "_delta", *scope)).fetchall()
        if not rows:
            raise StateConflict("批次没有可回滚的写入")
        prefix = "response-append-undo-" if response_append else "daily-undo-"
        expected = prefix + digest([batch_id, [tuple(row) for row in rows]])[:32]
        if token is not None and token != expected:
            raise StateConflict("回滚预览已变更，请重做预演")
        deltas = [json.loads(row["detail_json"]) for row in rows]
        for delta in deltas:
            if delta["table"] != "assessment_sessions":
                continue
            aid = decoded(delta["key"])[0]
            current = conn.execute("select grading_status from assessment_sessions where id=?", (aid,)).fetchone()
            if current and current[0] == "published":
                raise StateConflict("关联考试已经发布")
        conn.execute("pragma defer_foreign_keys=on")
        # Only the undo transaction can remove its own immutable history. Retain
        # exact archived rows in the append-only audit trail before allowing deletes.
        protections = conn.execute("""select name,sql from sqlite_master where type='trigger'
                                    and name in ('evidence_no_delete','decisions_no_delete')""").fetchall()
        if len(protections) != 2:
            raise StateConflict("不可变作答证据保护与已知结构不一致")
        for name, _ in protections:
            conn.execute(f"drop trigger {quoted(name)}")
        with _guard(conn) as allowed:
            for delta in deltas:
                _undo(conn, delta, allowed, APPEND_TRACKED if response_append else TRACKED)
        for _, ddl in protections:
            conn.execute(ddl)
        if conn.execute("pragma foreign_key_check").fetchone():
            raise StateConflict("检测到跨批次数据库依赖")
        output = dict(batch_id=batch_id, deltas=len(deltas))
        if token:
            if response_append:
                conn.execute("update response_import_batches set status='rolled_back' where id=?", (batch_id,))
            conn.execute(
                """insert into audit_events(id,school_id,actor_id,action,resource_type,resource_id,detail_json)
                values(?,?,?,?,?,?,?)""",
                (identifier("daily-undo"), *scope[:2], resource + "_rolled_back", resource, batch_id, json.dumps(output)))
            conn.commit()
            return dict(output, rolled_back=True)
        conn.rollback()
        return dict(output, rollback_token=expected)
    except sqlite3.IntegrityError as exc:
        conn.rollback()
        raise StateConflict("回滚存在跨批次依赖或后续关联") from exc
    except BaseException:
        conn.rollback()
        raise

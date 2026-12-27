"""Backup export, restore, and consistency checks."""

import base64
from contextlib import contextmanager
import json

from . import learning_graph_storage as storage, response_media
from .security import hash_password


BACKUP_TABLES = [
    "schools",
    "class_groups",
    "users",
    "teacher_classes",
    "role_assignments",
    "access_policies",
    "identity_accounts",
    "auth_provider_configs",
    "llm_provider_configs",
    "knowledge_ontology_versions",
    "mastery_inference_versions",
    "knowledge_nodes",
    "knowledge_edges",
    "ability_tags",
    "literacy_tags",
    "taxonomy_sources",
    "taxonomy_source_links",
    "curriculum_topics",
    "knowledge_curriculum_mappings",
    "taxonomy_replacements",
    "original_papers",
    "question_import_batches",
    "document_parser_configs",
    "questions",
    "question_tag_candidates",
    "question_tags",
    "papers",
    "paper_questions",
    "answer_card_templates",
    "assessment_sessions",
    "assessment_participants",
    "question_version_snapshots",
    "scan_batches",
    "student_responses",
    "wrong_questions",
    "mastery_marks",
    "knowledge_mastery_marks",
    "student_mastery_metrics",
    "document_parse_tasks",
    "parsed_question_items",
    "export_tasks",
    "privacy_consent_records",
    "grading_revisions",
    "grading_revision_items",
    "redo_attempts",
    "error_reason_tags",
    "wrong_question_error_tags",
    "export_profiles",
    "audit_events",
    "identity_audit_logs",
    "diagnostic_cards",
    "diagnostic_jobs",
    "learning_graph_releases",
    "diagnostic_sessions",
    "diagnostic_events",
    "student_weak_knowledge_events",
]


def _table_exists(conn, table):
    return (
        conn.execute(
            "select 1 from sqlite_master where type = 'table' and name = ?",
            (table,),
        ).fetchone()
        is not None
    )


def _ordered_rows(table, rows):
    if table in ("knowledge_nodes", "literacy_tags"):
        return sorted(
            rows,
            key=lambda row: (
                int(row.get("level") or 0),
                row.get("parent_id") or "",
                row.get("stable_code") or "",
                row.get("id") or "",
            ),
        )
    return rows


GRAPH = "learning_graph_releases"
METADATA = {"format": "highschoolphysics-backup-v2", "tables": BACKUP_TABLES}


@contextmanager
def snapshot(conn):
    owned = not conn.in_transaction
    if owned:
        conn.execute("begin")
    try:
        storage.preflight(conn)
        yield
    finally:
        if owned:
            conn.rollback()


# The original list omitted FK parents. Include just the referenced records,
# including earlier decisions and parent files, never all stored images.
_DECISIONS = """
    with recursive required(id) as (
        select effective_decision_id from student_responses where effective_decision_id is not null
        union
        select d.supersedes_id from response_decisions d join required r on r.id=d.id
    ) select id from required
"""
_EVIDENCE = f"select evidence_id from response_decisions where id in ({_DECISIONS})"
_CONVERSIONS = "select conversion_id from document_parse_tasks union select conversion_id from parsed_question_items"
_REQUIRED = {
    "response_decisions": _DECISIONS,
    "response_evidence": _EVIDENCE,
    "response_import_batches": f"select batch_id from response_evidence where id in ({_EVIDENCE})",
    "exam_assets": f"select source_asset_id from response_evidence where id in ({_EVIDENCE})",
    "document_conversions": _CONVERSIONS,
    "document_files": f"""
        with recursive required(id) as (
            select input_document_id from document_parse_tasks
            union select document_file_id from document_conversions where id in ({_CONVERSIONS})
            union select d.parent_file_id from document_files d join required r on r.id=d.id
        ) select id from required
    """,
}


# Only the in-process restore path can carry extra FK parents. Downloading
# v2 must never add scans, evidence, raw imports or document storage keys.
RESTORE_TABLES = [*BACKUP_TABLES, *_REQUIRED]


def _rows(conn, table):
    if not _table_exists(conn, table):
        return
    if table == GRAPH:
        yield from storage.iter_releases(conn)
        return
    if table == "exam_assets" and not _table_exists(conn, "response_evidence"):
        return
    sql = "select * from " + table
    if table in ("knowledge_nodes", "literacy_tags"):
        sql += " order by cast(level as integer), coalesce(parent_id,''), coalesce(stable_code,''), id"
    elif table in _REQUIRED:
        sql += " where id in (" + _REQUIRED[table] + ")"
    for item in conn.execute(sql):
        row = dict(item)
        if table == "exam_assets":
            raw = response_media.read_image(response_media.root_for_connection(conn), row["png"])
            row["png"] = base64.b64encode(raw).decode("ascii")
        if table == "users":
            row["password_hash"] = "<redacted>"
        yield row


def export_tables(conn):
    with snapshot(conn):
        return {table: list(_rows(conn, table)) for table in RESTORE_TABLES}


def iter_json(conn):
    """Call within one snapshot, including both passes for HTTP/1.0."""
    def encode(value):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    yield b"{"
    for table in BACKUP_TABLES:
        yield encode(table) + b":["
        for index, row in enumerate(_rows(conn, table)):
            if index:
                yield b","
            yield encode(row)
        yield b"],"
    yield b'"_metadata":' + encode(METADATA) + b"}"


def _insert_row(conn, table, row):
    columns = ['"' + name.replace('"', '""') + '"' for name in row]
    placeholders = ",".join("?" for _ in columns)
    conn.execute(
        "insert into %s(%s) values(%s)" % (table, ",".join(columns), placeholders),
        tuple(row.values()),
    )


def _restore_graph(conn, rows):
    fields = {"id", "school_id", "version", "graph_json", "author_id", "source", "created_at"}
    for row in rows:
        if (row.keys() != fields or type(row["version"]) is not int or row["version"] <= 0
                or any(not isinstance(row[k], str) for k in fields - {"version", "author_id"})
                or (row["author_id"] is not None and not isinstance(row["author_id"], str))):
            raise ValueError("Invalid v2 graph release")
    for row in sorted(rows, key=lambda r: (r["school_id"], r["version"])):
        storage.insert_release(conn, row)
        if storage.get_release(conn, row["school_id"], row["id"]) != row:
            raise ValueError("Graph restore mismatch")


def restore_backup(conn, backup):
    """Restore a logical v2 export into a freshly initialized isolated database."""
    if conn.in_transaction:
        raise ValueError("Restore requires a separate idle connection")
    source = backup.get("tables", backup)
    metadata = backup.get("_metadata", source.get("_metadata", {}))
    if (metadata.get("format", METADATA["format"]) != METADATA["format"]
            or not {"schools", "users"} <= source.keys()
            or any(t not in source for t in metadata.get("tables", []))
            or any(t not in RESTORE_TABLES and t != "_metadata" for t in source)):
        raise ValueError("Invalid v2 backup")
    placeholder_hash = hash_password("RestoredPlaceholder123")
    restored_rows = 0
    fk = conn.execute("pragma foreign_keys").fetchone()[0]
    conn.execute("pragma foreign_keys = off")
    try:
        conn.execute("begin immediate")
        storage.preflight(conn)
        for table in RESTORE_TABLES:
            if _table_exists(conn, table) and conn.execute("select 1 from " + table + " limit 1").fetchone():
                raise ValueError("Restore requires an empty destination")
        if _table_exists(conn, "learning_graph_heads"):
            conn.execute("delete from learning_graph_heads")
        for table in RESTORE_TABLES:
            rows = source.get(table, [])
            if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
                raise ValueError("Invalid backup rows")
            if not rows:
                continue
            if table == GRAPH:
                _restore_graph(conn, rows)
            else:
                for row in _ordered_rows(table, rows):
                    if table == "users" and row.get("password_hash") == "<redacted>":
                        row = dict(row, password_hash=placeholder_hash, must_change_password=1)
                    if table == "exam_assets":
                        row = dict(row, png=base64.b64decode(row["png"], validate=True))
                    _insert_row(conn, table, row)
            restored_rows += len(rows)
        if _table_exists(conn, GRAPH) and storage.verify(conn) != len(source.get(GRAPH, [])):
            raise ValueError("Graph restore count mismatch")
        if conn.execute("pragma foreign_key_check").fetchone():
            raise ValueError("Backup foreign key mismatch")
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.execute("pragma foreign_keys = %d" % fk)
    return {"restored_rows": restored_rows, "tables": len(RESTORE_TABLES)}


def consistency_check(conn):
    issues = []
    fk_issues = conn.execute("pragma foreign_key_check").fetchall()
    for issue in fk_issues:
        issues.append(
            "foreign_key:%s:%s:%s"
            % (issue["table"], issue["rowid"], issue["parent"])
        )

    required_tables = {
        "schools": "school",
        "users": "user",
        "knowledge_nodes": "knowledge_node",
        "knowledge_ontology_versions": "ontology",
    }
    for table, label in required_tables.items():
        if _table_exists(conn, table):
            count = conn.execute("select count(*) from %s" % table).fetchone()[0]
            if count <= 0:
                issues.append("missing:%s" % label)

    dangling = conn.execute(
        """
        select count(*)
        from student_responses r
        left join question_version_snapshots s on s.id = r.snapshot_id
        left join questions q on q.id = r.question_id
        left join users u on u.id = r.student_id
        where s.id is null or q.id is null or u.id is null
        """
    ).fetchone()[0]
    if dangling:
        issues.append("dangling:student_responses:%s" % dangling)

    mastery_dangling = conn.execute(
        """
        select count(*)
        from student_mastery_metrics m
        left join users u on u.id = m.student_id
        where u.id is null
        """
    ).fetchone()[0]
    if mastery_dangling:
        issues.append("dangling:student_mastery_metrics:%s" % mastery_dangling)

    snapshot_tag_errors = 0
    for row in conn.execute(
        "select id, tag_snapshot_json from question_version_snapshots"
    ).fetchall():
        try:
            json.loads(row["tag_snapshot_json"])
        except json.JSONDecodeError:
            snapshot_tag_errors += 1
    if snapshot_tag_errors:
        issues.append("invalid:snapshot_tags:%s" % snapshot_tag_errors)

    return {
        "status": "ok" if not issues else "failed",
        "issues": issues,
    }

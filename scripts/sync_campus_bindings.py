#!/usr/bin/env python3
"""Reconcile an audited campus roster against a local HSP database."""

import argparse
from collections import Counter, defaultdict
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from highschoolphysics import campus_sso as campus
from highschoolphysics.learning_graph_storage import preflight


INPUT_SCHEMA = """Input JSON: [{campus_school_id, external_id, number, name, grade_level, class_name}]
or {"students": [same records], "blocked_student_numbers": ["..."]}.
Required fields are nonempty strings. grade_level is one of 高一, 高二, 高三.
Optional unique_name_in_class (boolean) attests that a name is unique in the full class roster.

To merge HSP's existing roster with separately audited IDs, pass a manifest
{"roster": "hsp-roster.json", "bindings": "audited-bindings.json"}.
File paths are relative to the manifest. The roster JSON uses
{"school_id": "...", "roster": {"student": {"<number>": {name, grade_level, class_name}}}}
with optional local_school_id, blocked_student_numbers, and roster entry number
and unique_name_in_class. The bindings JSON is [{number, external_id}], with
optional campus_school_id matching the roster school_id.
"""
REQUIRED_FIELDS = {
    "campus_school_id": 128, "external_id": 128, "number": 64,
    "name": 100, "grade_level": 8, "class_name": 100,
}
OPERATIONS = {
    "created_class": "new_classes",
    "created_user": "new_users",
    "claimed_user": "claimed_users",
    "upgraded_prebinding": "upgraded_prebindings",
    "created_binding": "new_bindings",
}
COUNTS = (*OPERATIONS.values(), "skipped", "conflicts")


def _read_json(path):
    def unique_keys(items):
        result = dict(items)
        if len(result) != len(items):
            raise ValueError
        return result
    with path.open(encoding="utf-8") as file:
        return json.load(file, object_pairs_hook=unique_keys)


def _load_input(path):
    source = _read_json(path)
    if isinstance(source, list):
        return source, {}
    if "students" in source:
        return source["students"], source

    roster = _read_json(path.parent / source["roster"])
    bindings = _read_json(path.parent / source["bindings"])
    students = roster["roster"]["student"]
    if not isinstance(students, dict) or not isinstance(bindings, list):
        raise ValueError
    rows = []
    for binding in bindings:
        if not isinstance(binding, dict):
            rows.append({})
            continue
        number = binding.get("number")
        entry = students.get(number, {}) if isinstance(number, str) else {}
        school = binding.get("campus_school_id", roster["school_id"])
        if not isinstance(entry, dict) or school != roster["school_id"]:
            rows.append({})
            continue
        rows.append(dict(entry, campus_school_id=school, external_id=binding.get("external_id"),
                         number=entry.get("number", number)))
    return rows, roster


def _record(row, blocked):
    if not isinstance(row, dict):
        raise ValueError
    for key, limit in REQUIRED_FIELDS.items():
        value = row.get(key)
        if (not isinstance(value, str) or not value.strip() or len(value) > limit
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
            raise ValueError
    grade = campus._compact_text(row["grade_level"])
    name = campus.normalized_name(row["name"])
    class_name = campus._compact_text(row["class_name"])
    class_grade = class_name[:2]
    number = row["number"].strip()
    unique = row.get("unique_name_in_class", False)
    if (grade not in campus._GRADE_NUMBERS or "," in class_name or not isinstance(unique, bool)
        or number in blocked or (class_grade in campus._GRADE_NUMBERS and class_grade != grade)):
        raise ValueError
    identity = dict(school_id=row["campus_school_id"], external_id=row["external_id"],
                    number=number, name=name, role="student")
    entry = dict(grade_level=grade, class_name=class_name, unique_name_in_class=unique)
    return identity, entry


def _excluded_class(grade, name, excluded):
    name = campus._compact_text(name)
    return name in excluded or grade + name in excluded


def _sync(conn, rows, config, school_year, excluded, blocked, expected_school):
    summary = defaultdict(lambda: Counter(dict.fromkeys(COUNTS, 0)))
    allowed = set()
    operations = []
    numbers, external_ids = set(), set()
    for row in rows:
        grade = campus._compact_text(row["grade_level"]) if (
            isinstance(row, dict) and isinstance(row.get("grade_level"), str)
        ) else ""
        count = summary[grade if grade in campus._GRADE_NUMBERS else "unknown"]
        changes = []
        conn.execute("savepoint campus_binding")
        try:
            identity, entry = _record(row, blocked)
            expected_school = expected_school or identity["school_id"]
            if (identity["school_id"] != expected_school or identity["number"] in numbers
                or identity["external_id"] in external_ids):
                raise ValueError
            numbers.add(identity["number"])
            external_ids.add(identity["external_id"])
            if _excluded_class(grade, entry["class_name"], excluded):
                count["skipped"] += 1
                continue
            user = campus._resolve_user(conn, identity, entry, config, school_year=school_year, changes=changes)
            class_name = "".join(conn.execute(
                "select name from class_groups where id=?", (user["class_id"],),
            ).fetchone()[0].split())
            if "," in class_name or not class_name.isprintable():
                raise ValueError
            if _excluded_class(grade, class_name, excluded):
                conn.execute("rollback to campus_binding")
                count["skipped"] += 1
                continue
        except (ValueError, campus.CampusLoginError, sqlite3.IntegrityError):
            conn.execute("rollback to campus_binding")
            count["conflicts"] += 1
        else:
            allowed.add(class_name)
            operations.extend(changes)
            for change in changes:
                category = OPERATIONS.get(change["operation"])
                if category:
                    count[category] += 1
            if not changes:
                count["skipped"] += 1
        finally:
            conn.execute("release campus_binding")
    conflicts = any(count["conflicts"] for count in summary.values())
    report = {"by_grade": summary}
    if allowed and not conflicts:
        report["INTEGRATION_ALLOWED_CLASSES"] = ",".join(sorted(allowed))
    return report, None if conflicts else operations


def _open_database(path, apply):
    if os.path.lexists(str(path) + ".graph-pending"):
        raise ValueError
    mode = "rw" if apply else "ro"
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=" + mode, uri=True)
    try:
        preflight(conn, startup=False)
        if apply:
            return conn
    except Exception:
        conn.close()
        raise
    with closing(conn):
        copy = sqlite3.connect(":memory:")
        try:
            conn.backup(copy)
        except Exception:
            copy.close()
            raise
    return copy


def _apply(conn, path, operations):
    if not operations and path.is_file():
        conn.rollback()
        return
    descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            json.dump({"operations": operations}, file, ensure_ascii=False, indent=2)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
        conn.commit()
    except Exception:
        path.unlink()
        raise


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, epilog=INPUT_SCHEMA,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--db", type=Path, required=True, help="existing HSP SQLite database")
    parser.add_argument("--school-year", help="YYYY-YYYY, defaults to HSP's inferred school year")
    parser.add_argument("--exclude-classes", default="高三压测班", help="skip these comma-separated classes")
    parser.add_argument("--expected-school-id", help="required campus school ID for every input record")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="commit only if there are no conflicts")
    mode.add_argument("--dry-run", action="store_true", help="simulate without changing the database (default)")
    parser.add_argument("--rollback-out", type=Path, help="new 0600 rollback file, required with --apply")
    parser.add_argument("--local-school-id", help="HSP school ID, defaults to HSP campus configuration")
    args = parser.parse_args(argv)
    if args.apply and not args.rollback_out:
        parser.error("--apply requires --rollback-out")
    if args.expected_school_id is not None and not args.expected_school_id.strip():
        parser.error("--expected-school-id must not be empty")
    try:
        rows, input_config = _load_input(args.input)
        if not isinstance(rows, list) or not rows:
            raise ValueError
        config = campus.load_campus_config() if campus.config_file_path().is_file() else {}
        if any(not isinstance(obj.get("blocked_student_numbers", []), (list, str))
               for obj in (config, input_config)):
            raise ValueError
        blocked = campus._blocked_student_numbers(config) | campus._blocked_student_numbers(input_config)
        expected_school = args.expected_school_id or config.get("school_id") or input_config.get("school_id")
        local_id = args.local_school_id or input_config.get("local_school_id") or config.get("local_school_id")
        excluded = {campus._compact_text(name) for name in args.exclude_classes.split(",") if name.strip()}
        with closing(_open_database(args.db, args.apply)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("pragma foreign_keys=on")
            conn.execute("begin immediate")
            school = campus._resolve_local_school_id(conn, {"local_school_id": local_id})
            if local_id and school != local_id:
                raise ValueError
            year = args.school_year or campus._infer_school_year(conn, school)
            if not re.fullmatch(r"[0-9]{4}-[0-9]{4}", year) or int(year[-4:]) != int(year[:4]) + 1:
                raise ValueError
            report, operations = _sync(conn, rows, {"local_school_id": school}, year, excluded, blocked,
                                       expected_school)
            if operations is not None and args.apply:
                _apply(conn, args.rollback_out, operations)
            else:
                conn.rollback()
    except (OSError, sqlite3.Error, TypeError, ValueError, KeyError, RuntimeError, campus.CampusLoginError):
        print("Campus binding sync could not complete.", file=sys.stderr)
        return 2
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return 0 if operations is not None else 1


if __name__ == "__main__":
    raise SystemExit(main())

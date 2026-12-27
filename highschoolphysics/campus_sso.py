"""Validate campus portal identities against an independently supplied roster."""

from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
from time import time
from unicodedata import normalize
from urllib.error import URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
import uuid

from .auth_timing import auth_stage

CONFIRM_SECONDS = 120
CAMPUS_REOPEN = "请从学校中控重新打开"
DEFAULT_CONFIG_FILE = "/home/yub/.hsp-campus-sso/config.json"
_GRADE_NUMBERS = {"高一": "1", "高二": "2", "高三": "3"}


class CampusLoginError(Exception):
    """Error raised during campus portal verification or account binding."""

    def __init__(self, message, status=403):
        super().__init__(message)
        self.status = status


class _RejectRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def migrate(conn):
    """Create campus SSO binding and confirmation attempt tables."""
    conn.executescript(
        """
        create table if not exists campus_accounts (
            id integer primary key autoincrement,
            school_id text not null,
            external_id text,
            number text not null,
            user_id text not null references users(id) on delete cascade,
            created_at text default current_timestamp,
            unique (school_id, external_id),
            unique (school_id, number),
            unique (school_id, user_id)
        );

        create table if not exists campus_login_attempts (
            ticket_hash text primary key,
            identity_json text not null,
            expires_at integer not null
        );

        create index if not exists idx_campus_login_attempts_expires
            on campus_login_attempts(expires_at);
        """
    )
    from .db import _ensure_column
    with conn:
        conn.execute("begin immediate")
        _ensure_column(conn, "auth_sessions", "campus_epoch_hash text")
        _ensure_column(conn, "auth_sessions", "campus_owner_ts integer")
        conn.execute("""update auth_sessions set campus_owner_ts=rowid
                        where source='campus_sso' and campus_owner_ts is null""")


def config_file_path():
    """Return the configured campus SSO JSON config file path."""
    return Path(os.environ.get("HSP_CAMPUS_SSO_CONFIG_FILE") or DEFAULT_CONFIG_FILE)


def campus_sso_allow_http():
    """Return whether campus portal callbacks over plain HTTP are accepted."""
    raw = os.environ.get("HSP_CAMPUS_SSO_ALLOW_HTTP", "true")
    return str(raw).strip().lower() not in ("0", "false", "no", "off")


def normalized_name(value):
    """Normalize NFKC full/half-width characters and outer whitespace."""
    return normalize("NFKC", value or "").strip()


def _compact_text(value):
    return "".join(normalized_name(value).split())


def load_campus_config():
    """Load and validate the local campus SSO config file."""
    try:
        config = json.loads(config_file_path().read_text(encoding="utf-8"))
        if not isinstance(config, dict):
            raise ValueError
        url = urlsplit(config["token_url"])
        if (
            url.scheme != "https"
            or not url.hostname
            or url.username is not None
            or url.password is not None
            or url.query
            or url.fragment
            or not isinstance(config["school_id"], str)
            or not config["school_id"]
            or not isinstance(config["project_id"], str)
            or not config["project_id"]
            or not isinstance(config["roster"], dict)
        ):
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise CampusLoginError("校园中台登录暂不可用", 503) from exc
    return config


def verify_campus_token(token, config):
    """Validate an opaque campus portal token via getTokenInfo."""
    invalid = "登录凭证无效，请从校园中台重新打开高中物理闭环系统"
    if not isinstance(token, str) or not token or len(token) > 4096 or any(ch.isspace() for ch in token):
        raise CampusLoginError(invalid, 401)
    query = urlencode({"cmd": "API", "mode": "getTokenInfo", "cfg": token})
    request = Request(
        f'{config["token_url"]}?{query}',
        headers={"Accept": "application/json"},
    )
    try:
        with build_opener(_RejectRedirects()).open(request, timeout=5) as response:
            body = response.read(512 * 1024 + 1)
        if len(body) > 512 * 1024:
            raise ValueError("response too large")
        result = json.loads(body)
    except (URLError, OSError, ValueError):
        raise CampusLoginError("校园中台暂不可用，请稍后重试", 503) from None

    if not isinstance(result, dict) or str(result.get("result")) != "0":
        raise CampusLoginError(invalid, 401)
    data = result.get("data")
    if (
        not isinstance(data, dict)
        or data.get("scid") != config["school_id"]
        or data.get("projectID") != config["project_id"]
    ):
        raise CampusLoginError("该身份未获准通过此入口登录", 403)
    code = data.get("userType")
    role = {3: "student", 2: "teacher"}.get(code) if type(code) is int else None
    external_id, number, name = (data.get(key) for key in ("_id", "number", "name"))
    if not role or not all(
        isinstance(value, str) and value.strip() and len(value) <= limit
        for value, limit in ((external_id, 128), (number, 64), (name, 100))
    ):
        raise CampusLoginError("该身份未获准通过此入口登录", 403)
    return {
        "school_id": config["school_id"],
        "external_id": external_id,
        "number": number,
        "role": role,
        "name": normalized_name(name),
    }


def campus_roster_entry(identity, config):
    """Look up and verify an authenticated identity against the approved roster."""
    roster = config["roster"].get(identity["role"], {})
    if not isinstance(roster, dict):
        raise CampusLoginError("当前身份未匹配开通名册，请联系管理员", 403)
    entry = roster.get(identity["number"])
    if entry is None and identity["role"] == "teacher":
        entry = roster.get(identity["external_id"])
        if entry and not entry.get("uses_staff_id"):
            entry = None
    if not isinstance(entry, dict) or normalized_name(entry.get("name", "")) != identity["name"]:
        raise CampusLoginError("当前身份未匹配开通名册，请联系管理员", 403)
    canonical_number = entry.get("number") if "number" in entry else identity["number"]
    if not isinstance(canonical_number, str) or not canonical_number.strip():
        raise CampusLoginError("当前身份未匹配开通名册，请联系管理员", 403)
    return entry


def _canonical_number(identity, entry):
    if "number" in entry:
        return entry["number"].strip()
    return identity["number"]


def _ticket_hash(ticket):
    return hashlib.sha256(ticket.encode("utf-8")).hexdigest()


def prepare_campus_login(conn, token):
    """Verify the campus token against the roster and store a short-lived ticket."""
    config = load_campus_config()
    with auth_stage("campus_token"):
        identity = verify_campus_token(token, config)
    campus_roster_entry(identity, config)
    now = int(time())
    if conn.in_transaction:
        conn.commit()
    conn.execute("delete from campus_login_attempts where expires_at <= ?", (now,))
    ticket = secrets.token_urlsafe(32)
    conn.execute(
        "insert into campus_login_attempts(ticket_hash, identity_json, expires_at) values(?,?,?)",
        (_ticket_hash(ticket), json.dumps(identity, ensure_ascii=False), now + CONFIRM_SECONDS),
    )
    conn.commit()
    return ticket


def pending_campus_login(conn, ticket):
    """Return the pending campus identity dict if the ticket is valid and unexpired."""
    if not isinstance(ticket, str) or not ticket:
        return None
    row = conn.execute(
        "select identity_json, expires_at from campus_login_attempts where ticket_hash = ?",
        (_ticket_hash(ticket),),
    ).fetchone()
    if row is None or int(row["expires_at"]) <= int(time()):
        return None
    return json.loads(row["identity_json"])


def _resolve_local_school_id(conn, config):
    configured_school = config.get("local_school_id")
    if isinstance(configured_school, str) and configured_school:
        row = conn.execute("select id from schools where id = ?", (configured_school,)).fetchone()
        if row is not None:
            return row["id"]
    provider = conn.execute(
        "select school_id from auth_provider_configs where enabled = 1 order by created_at, id limit 1"
    ).fetchone()
    if provider is not None:
        return provider["school_id"]
    platform = conn.execute("select id from schools where id = 'school-platform'").fetchone()
    if platform is not None:
        return platform["id"]
    first = conn.execute("select id from schools order by created_at, id limit 1").fetchone()
    if first is None:
        raise CampusLoginError("系统尚未完成学校初始化，请联系管理员", 503)
    return first["id"]


def _canonical_class_key(grade, class_name):
    g = _compact_text(grade)
    c = _compact_text(class_name)
    if not c:
        return ""
    rest = c[len(g):] if g and c.startswith(g) else c
    match = re.fullmatch(r"([1-9]\d*)班?", rest)
    body = match.group(1) if match else rest
    return f"{g}:{body}" if g else body


def _class_matches(entry_grade, entry_class, group_grade, group_name):
    eg = _compact_text(entry_grade)
    ec = _compact_text(entry_class)
    gg = _compact_text(group_grade)
    gn = _compact_text(group_name)
    if not ec or not gn:
        return False
    if eg and gg and eg != gg:
        return False
    return _canonical_class_key(eg or gg, ec) == _canonical_class_key(gg or eg, gn)


def _normalized_grade(value):
    if not isinstance(value, str):
        return None
    compact = _compact_text(value)
    return compact if compact in _GRADE_NUMBERS else None


def _class_grade(grade, class_name):
    if (grade is not None and not isinstance(grade, str)) or (
        class_name is not None and not isinstance(class_name, str)
    ):
        return None
    raw_grade = _compact_text(grade) if grade else ""
    raw_class = _compact_text(class_name) if class_name else ""
    class_prefix = raw_class[:2] if raw_class[:2] in _GRADE_NUMBERS else None
    if raw_grade:
        if raw_grade not in _GRADE_NUMBERS or (class_prefix and class_prefix != raw_grade):
            return None
        return raw_grade
    return class_prefix


def _infer_school_year(conn, local_school_id):
    row = conn.execute(
        """
        select school_year
        from class_groups
        where school_id = ? and status = 'active' and trim(school_year) != ''
        group by school_year
        order by school_year desc
        limit 1
        """,
        (local_school_id,),
    ).fetchone()
    if row is not None:
        return row["school_year"]
    now = datetime.now()
    start_year = now.year if now.month >= 8 else now.year - 1
    return f"{start_year}-{start_year + 1}"


def _resolve_or_create_student_class(conn, local_school_id, grade_level, class_name, *, school_year=None,
                                     changes=None):
    compact_name = _compact_text(class_name)
    if not compact_name:
        return None
    compact_grade = _compact_text(grade_level)
    school_year = school_year or _infer_school_year(conn, local_school_id)
    rows = conn.execute(
        """
        select cg.id, cg.name, cg.grade,
               sum(case when u.id is not null and u.status = 'active' and u.role = 'student' then 1 else 0 end) as student_count
        from class_groups cg
        left join users u on u.class_id = cg.id
        where cg.school_id = ? and cg.status = 'active' and cg.school_year = ?
        group by cg.id, cg.name, cg.grade
        """,
        (local_school_id, school_year),
    ).fetchall()
    matches = [
        dict(row)
        for row in rows
        if _class_matches(grade_level, class_name, row["grade"], row["name"])
    ]
    if matches:
        matches.sort(
            key=lambda row: (
                0 if _compact_text(row["name"]) == compact_name else 1,
                0 if int(row["student_count"] or 0) > 0 else 1,
                0 if row["id"].startswith("studyagent-class-") else 1,
                0 if (compact_grade and _compact_text(row["name"]).startswith(compact_grade)) else 1,
                row["id"],
            )
        )
        return matches[0]["id"]

    grade_value = normalized_name(grade_level) or "未分班"
    base_id = "campus-class-" + hashlib.sha256(
        f"{local_school_id}:{school_year}:{grade_value}:{compact_name}".encode("utf-8")
    ).hexdigest()[:12]
    class_id = base_id
    suffix = 1
    while conn.execute("select 1 from class_groups where id = ?", (class_id,)).fetchone():
        suffix += 1
        class_id = f"{base_id}-{suffix}"
    conn.execute(
        """
        insert into class_groups(id, school_id, name, grade, school_year, status)
        values(?,?,?,?,?,'active')
        """,
        (class_id, local_school_id, compact_name, grade_value, school_year),
    )
    if changes is not None:
        changes.append({"operation": "created_class", "id": class_id})
    return class_id


def _blocked_student_numbers(config):
    blocked = set()
    configured = config.get("blocked_student_numbers")
    if isinstance(configured, str):
        blocked.update(part.strip() for part in configured.split(",") if part.strip())
    elif isinstance(configured, (list, tuple, set)):
        blocked.update(str(part).strip() for part in configured if str(part).strip())
    env_raw = os.environ.get("HSP_CAMPUS_SSO_BLOCKED_STUDENT_NUMBERS", "")
    blocked.update(part.strip() for part in env_raw.split(",") if part.strip())
    return frozenset(blocked)


def _validated_user(row, identity, local_school_id):
    if (
        row is None
        or row["status"] != "active"
        or row["role"] != identity["role"]
        or row["school_id"] != local_school_id
    ):
        raise CampusLoginError("高中物理闭环系统账号状态或角色需要核对，请联系管理员", 403)
    user = dict(row)
    user.pop("password_hash", None)
    return user


def _account_by_number(conn, local_school_id, identity, entry):
    identifiers = {identity["number"], _canonical_number(identity, entry)}
    if identity["role"] == "teacher" and entry.get("uses_staff_id"):
        identifiers.add(identity["external_id"])
    ident_list = sorted(item for item in identifiers if item)
    if ident_list:
        placeholders = ",".join("?" for _ in ident_list)
        exact = conn.execute(
            f"""
            select *
            from users
            where school_id = ?
              and (
                username in ({placeholders})
                or (student_no is not null and student_no != '' and student_no in ({placeholders}))
              )
            limit 2
            """,
            [local_school_id, *ident_list, *ident_list],
        ).fetchall()
        if exact:
            if len(exact) == 1 and normalized_name(exact[0]["display_name"]) == identity["name"]:
                return dict(exact[0])
            raise CampusLoginError("高中物理闭环系统原账号需要核对，请联系管理员", 403)
    return None


def _existing_account(conn, local_school_id, identity, entry, *, school_year=None):
    exact = _account_by_number(conn, local_school_id, identity, entry)
    if exact:
        return exact
    conn.create_function("campus_normalized_name", 1, normalized_name, deterministic=True)
    same_name = conn.execute(
        """
        select u.*, cg.name as class_name, cg.grade as class_grade, cg.school_year as class_year,
               cg.status as class_status, cg.school_id as class_school
        from users u
        left join class_groups cg on cg.id = u.class_id
        where u.school_id = ? and u.role = ? and campus_normalized_name(u.display_name) = ?
        """,
        (local_school_id, identity["role"], identity["name"]),
    ).fetchall()
    same_name = [dict(row) for row in same_name]
    if same_name:
        class_name = entry.get("class_name")
        if (
            identity["role"] == "student"
            and entry.get("unique_name_in_class") is True
            and isinstance(class_name, str)
            and normalized_name(class_name)
        ):
            school_year = school_year or _infer_school_year(conn, local_school_id)
            same_class = [
                row
                for row in same_name
                if row["class_year"] == school_year and row["class_status"] == "active"
                and row["class_school"] == local_school_id
                and _class_matches(entry.get("grade_level"), class_name, row["class_grade"], row["class_name"])
            ]
            if len(same_class) == 1:
                return same_class[0]
            if not same_class:
                entry_grade = (
                    _class_grade(entry.get("grade_level"), class_name)
                    if _normalized_grade(entry.get("grade_level"))
                    else None
                )
                if entry_grade and all(
                    row["status"] == "active"
                    and row["class_year"] == school_year
                    and row["class_status"] == "active"
                    and row["class_school"] == local_school_id
                    and (row_grade := _class_grade(row["class_grade"], row["class_name"])) is not None
                    and row_grade != entry_grade
                    for row in same_name
                ):
                    return None
        raise CampusLoginError("发现同名的高中物理闭环系统账号，请联系管理员核对", 403)
    return None


def _record_identity_audit(conn, school_id, action, user_id, detail):
    audit_id = "identity-audit-" + uuid.uuid4().hex[:12]
    conn.execute(
        """
        insert into identity_audit_logs(id, school_id, actor_id, action, user_id, detail_json)
        values(?,?,?,?,?,?)
        """,
        (
            audit_id,
            school_id,
            None,
            action,
            user_id,
            json.dumps(detail, ensure_ascii=False),
        ),
    )
    return audit_id


def _align_student_class(conn, user, entry, school_year, changes):
    if user["role"] != "student" or not entry.get("class_name"):
        return user
    school = user["school_id"]
    year = school_year or _infer_school_year(conn, school)
    current = conn.execute(
        "select name,grade from class_groups where id=? and school_id=? and school_year=? and status='active'",
        (user["class_id"], school, year),
    ).fetchone()
    if current:
        if changes is not None and not _class_matches(
            entry.get("grade_level"), entry["class_name"], current["grade"], current["name"],
        ):
            raise CampusLoginError("本学年班级与审核名册冲突")
        return user
    new_class = _resolve_or_create_student_class(
        conn, school, entry.get("grade_level"), entry["class_name"], school_year=year, changes=changes,
    )
    if new_class:
        conn.execute("update users set class_id=? where id=?", (new_class, user["id"]))
        if changes is not None:
            changes.append({"operation": "updated_user_class", "id": user["id"],
                            "previous_class_id": user["class_id"], "class_id": new_class})
        user["class_id"] = new_class
    return user


def _resolve_user(conn, identity, entry, config, *, school_year=None, changes=None):
    school_id = identity["school_id"]
    external_id = identity["external_id"]
    number = _canonical_number(identity, entry)
    local_school_id = _resolve_local_school_id(conn, config)

    by_external_id = conn.execute(
        "select * from campus_accounts where school_id = ? and external_id = ?",
        (school_id, external_id),
    ).fetchone()
    known = by_external_id or conn.execute(
        "select * from campus_accounts where school_id = ? and number = ?",
        (school_id, number),
    ).fetchone()
    if known is not None:
        if known["number"] != number or known["external_id"] not in (None, external_id):
            raise CampusLoginError("中台身份与已有绑定冲突，请联系管理员", 403)
        user_row = conn.execute("select * from users where id = ?", (known["user_id"],)).fetchone()
        user = _validated_user(user_row, identity, local_school_id)
        if changes is not None:
            exact = _account_by_number(conn, local_school_id, identity, entry)
            if (normalized_name(user["display_name"]) != identity["name"]
                or user["student_no"] not in (None, "", number)
                or (exact and exact["id"] != user["id"])):
                raise CampusLoginError("原绑定身份需要核对")
        _align_student_class(conn, user, entry, school_year, changes)
        if by_external_id:
            return user
        updated = conn.execute(
            "update campus_accounts set external_id = ? where id = ? and external_id is null",
            (external_id, known["id"]),
        )
        if updated.rowcount != 1:
            raise CampusLoginError("中台身份已绑定，请重新从中台打开", 403)
        audit_id = _record_identity_audit(
            conn,
            local_school_id,
            "campus_sso_identity_bound",
            user["id"],
            {"campus_school_id": school_id, "number": number, "prebound": True},
        )
        if changes is not None:
            changes.extend(({"operation": "upgraded_prebinding", "id": known["id"], "user_id": user["id"]},
                            {"operation": "created_identity_audit", "id": audit_id}))
        return user

    matched = _existing_account(conn, local_school_id, identity, entry, school_year=school_year)
    if matched is not None:
        user = _validated_user(matched, identity, local_school_id)
        conflict = conn.execute(
            "select 1 from campus_accounts where school_id = ? and (number = ? or user_id = ?) limit 1",
            (school_id, number, user["id"]),
        ).fetchone()
        if conflict is not None:
            raise CampusLoginError("该校园身份或高中物理闭环系统账号已绑定，请联系管理员", 403)
        if changes is not None and user["student_no"] not in (None, "", number):
            raise CampusLoginError("原账号学号与审核名册冲突")
        _align_student_class(conn, user, entry, school_year, changes)
        if changes is not None:
            changes.append({"operation": "claimed_user", "id": user["id"]})
        audit_action = "campus_sso_identity_bound"
    else:
        if identity["role"] == "student" and number in _blocked_student_numbers(config):
            raise CampusLoginError("当前学生身份未获准自动开通，请联系管理员", 403)
        username = number
        if len(username) > 50 or conn.execute(
            "select 1 from users where username = ?", (username,)
        ).fetchone() is not None:
            digest = hashlib.sha256(f"{school_id}:{external_id}".encode("utf-8")).hexdigest()[:32]
            username = f"campus-{digest}"
        user_id = "campus-user-" + uuid.uuid4().hex[:12]
        password_hash = "!campus-sso:" + secrets.token_urlsafe(32)
        if identity["role"] == "student":
            grade_level = normalized_name(entry.get("grade_level") or "")
            class_id = _resolve_or_create_student_class(
                conn, local_school_id, grade_level, entry.get("class_name") or "",
                school_year=school_year, changes=changes,
            )
            student_no = number
            enrollment_year = _GRADE_NUMBERS.get(grade_level, "")
        else:
            class_id = None
            student_no = None
            enrollment_year = None
        conn.execute(
            """
            insert into users(
                id, school_id, username, display_name, role, class_id,
                student_no, enrollment_year, status, password_hash, must_change_password
            ) values(?,?,?,?,?,?,?,?,?,?,0)
            """,
            (
                user_id,
                local_school_id,
                username,
                identity["name"],
                identity["role"],
                class_id,
                student_no,
                enrollment_year,
                "active",
                password_hash,
            ),
        )
        user_row = conn.execute("select * from users where id = ?", (user_id,)).fetchone()
        user = dict(user_row)
        user.pop("password_hash", None)
        if changes is not None:
            changes.append({"operation": "created_user", "id": user_id})
        audit_action = "campus_sso_user_created"

    inserted = conn.execute(
        "insert into campus_accounts(school_id, external_id, number, user_id) values(?,?,?,?)",
        (school_id, external_id, number, user["id"]),
    )
    audit_id = _record_identity_audit(
        conn,
        local_school_id,
        audit_action,
        user["id"],
        {"campus_school_id": school_id, "number": number},
    )
    if changes is not None:
        changes.extend(({"operation": "created_binding", "id": inserted.lastrowid, "user_id": user["id"]},
                        {"operation": "created_identity_audit", "id": audit_id}))
    return user


def bind_campus_account(conn, school_id, number, user_id):
    """Pre-bind a verified local user to a campus roster number before first login."""
    if conn.in_transaction:
        conn.commit()
    conn.execute(
        "insert into campus_accounts(school_id, external_id, number, user_id) values(?, null, ?, ?)",
        (school_id, number, user_id),
    )
    conn.commit()


def confirm_campus_login(conn, ticket, *, commit=True, with_binding=False):
    """Consume a one-time confirmation ticket and return the resolved local user."""
    if not isinstance(ticket, str) or not ticket:
        raise CampusLoginError(CAMPUS_REOPEN, 401)
    ticket_hash = _ticket_hash(ticket)
    now = int(time())
    if conn.in_transaction:
        conn.commit()
    conn.execute("begin immediate")
    row = conn.execute(
        "select identity_json from campus_login_attempts where ticket_hash = ? and expires_at > ?",
        (ticket_hash, now),
    ).fetchone()
    if row is None:
        conn.rollback()
        raise CampusLoginError(CAMPUS_REOPEN, 401)
    deleted = conn.execute(
        "delete from campus_login_attempts where ticket_hash = ? and expires_at > ?",
        (ticket_hash, now),
    )
    if deleted.rowcount != 1:
        conn.rollback()
        raise CampusLoginError(CAMPUS_REOPEN, 401)
    conn.commit()

    identity = json.loads(row["identity_json"])
    config = load_campus_config()
    entry = campus_roster_entry(identity, config)
    number = _canonical_number(identity, entry)
    local_school_id = _resolve_local_school_id(conn, config)

    conn.execute("begin immediate")
    try:
        user = _resolve_user(conn, identity, entry, config)
        if commit:
            conn.commit()
    except sqlite3.IntegrityError:
        conn.rollback()
        binding = conn.execute(
            "select * from campus_accounts where school_id = ? and external_id = ?",
            (identity["school_id"], identity["external_id"]),
        ).fetchone()
        if binding is None or binding["number"] != number:
            raise CampusLoginError("账号绑定冲突，请联系管理员", 403) from None
        user_row = conn.execute("select * from users where id = ?", (binding["user_id"],)).fetchone()
        user = _validated_user(user_row, identity, local_school_id)
    except CampusLoginError:
        conn.rollback()
        raise
    if with_binding:
        return user, (identity["school_id"], identity["external_id"])
    return user

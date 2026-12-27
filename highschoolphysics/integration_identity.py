"""Resolve independent school identities without creating or changing any binding."""

import logging
import os
import re
import stat
import threading
from pathlib import Path

from .campus_sso import load_campus_config, CampusLoginError, _infer_school_year
from .integration_protocol import Error, env, flag, jcs, key, origin, parse, require, sha, validate

_cache = {}
_lock = threading.RLock()


def user_key(user):
    return sha(jcs([user["school_id"], "hsp", str(user["id"])]))


def nav_owner(user):
    """Browser-only comparison tag, separate from the server's identity key."""
    return sha("hsp-nav-owner-v1\n" + user_key(user))


def issuer(c, school):
    rows = c.execute(
        "select issuer from auth_provider_configs where school_id=? and enabled=1", (school,)
    ).fetchall()
    require(len(rows) == 1 and rows[0][0], "identity_unbound")
    return rows[0][0]


def scid():
    try:
        return load_campus_config()["school_id"]
    except (CampusLoginError, KeyError):
        raise Error("identity_unbound") from None


def directory(c, school):
    path = env("IDENTITY_FILE")
    if not path:
        return []
    p = Path(path)
    require(p.is_absolute(), "identity_unbound")
    with _lock:
        try:
            info = p.lstat()
            require(stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o600, "identity_unbound")
            stamp = (info.st_ino, info.st_mtime_ns, info.st_size)
            if path not in _cache or _cache[path][0] != stamp:
                data = validate("IdentityFile", parse(p.read_bytes()))
                require(
                    data["school_id"] == school and data["issuer"] == issuer(c, school), "identity_unbound"
                )
                for attr in (
                    "local_user_id",
                    "expected_subject",
                    "oidc_username",
                    "expected_user_key",
                    "campus_external_id",
                ):
                    values = [r[attr] for r in data["rows"] if r[attr] is not None]
                    require(len(values) == len(set(values)), "identity_unbound")
                if any(r["campus_school_id"] for r in data["rows"]):
                    trusted = scid()
                    require(
                        all(r["campus_school_id"] in (None, trusted) for r in data["rows"]),
                        "identity_unbound",
                    )
                _cache[path] = (stamp, data)
        except FileNotFoundError:
            if path not in _cache:
                return []
            logging.error("Integration identity file unavailable. Keeping last verified constraints.")
        except (OSError, Error):
            raise Error("identity_unbound") from None
        data = _cache[path][1]
        require(data["school_id"] == school and data["issuer"] == issuer(c, school), "identity_unbound")
        return data["rows"]


def included(row):
    raw = env("USER_KEYS")
    if raw == "*":
        return True
    keys = raw.split(",")
    if not raw or len(keys) != len(set(keys)):
        return False
    for value in keys:
        validate("Uuid", value)
    return bool(row and row["expected_user_key"] in keys)


def class_allowed(c, user):
    raw = env("ALLOWED_CLASSES").strip()
    if not raw:
        return True
    school = user["school_id"]
    if env("SCHOOL_ID") and school != env("SCHOOL_ID"):
        return False
    group = c.execute(
        """select g.name from users u join class_groups g
           on g.id=u.class_id and g.school_id=u.school_id
           where u.id=? and u.school_id=? and u.role='student' and u.status='active'
             and g.status='active' and g.school_year=?""",
        (user["id"], school, _infer_school_year(c, school)),
    ).fetchone()
    allowed = {"".join(name.split()) for name in raw.split(",") if name.strip()}
    return bool(group and "".join(group[0].split()) in allowed)


def practice_enabled(c, user):
    if (
        os.getenv("HSP_SELF_PRACTICE_ENABLED") != "1"
        or not user
        or user["role"] != "student"
        or user.get("status") != "active"
        or user.get("must_change_password")
        or not class_allowed(c, user)
    ):
        return False
    if env("SCHOOL_ID") and user["school_id"] != env("SCHOOL_ID"):
        return False
    if env("USER_KEYS") == "*":
        return True
    try:
        row = next((r for r in directory(c, user["school_id"]) if r["local_user_id"] == user["id"]), None)
        return included(row) and resolve(c, identity_for_row(c, user, row))["id"] == user["id"]
    except Error:
        return False


def identity_for_row(c, user, row, channel=None):
    sub = row["expected_subject"]
    return dict(
        school_id=user["school_id"],
        expected_user_key=row["expected_user_key"],
        integration_auth=channel or ("oidc" if sub else "campus"),
        expected_subject=sub,
        oidc_issuer=issuer(c, user["school_id"]) if sub else None,
        campus_school_id=row["campus_school_id"],
        campus_external_id=row["campus_external_id"],
    )


def pairs(identity):
    return {
        "oidc": (identity["oidc_issuer"], identity["expected_subject"]),
        "campus": (identity["campus_school_id"], identity["campus_external_id"]),
    }


def auto(school, channel, pair):
    return "auto:" + sha(jcs([school, channel, *pair]))


def campus_epoch_tag(pair):
    return sha("campus-epoch-tag-v1:" + auto(env("SCHOOL_ID"), "campus", pair))[:16]


def extract_campus_epoch_tag(epoch):
    if isinstance(epoch, str) and re.fullmatch(r"[0-9a-f]{48}", epoch):
        return epoch[32:48]
    return None


def legacy_campus_epoch_tag(c, user_id, binding):
    pairs = [tuple(row) for row in c.execute(
        "select school_id,external_id from campus_accounts where user_id=? and external_id != ''",
        (user_id,),
    )]
    if binding:
        pairs = [pair for pair in pairs if sha(jcs(list(pair))) == binding]
    elif len(pairs) > 1:
        try:
            authority = scid()
        except Error:
            return None
        pairs = [pair for pair in pairs if pair[0] == authority]
    return campus_epoch_tag(pairs[0]) if len(pairs) == 1 else None


def look(c, channel, authority, uid=None, sub=None):
    if channel == "campus":
        sql = """select user_id,external_id,'active' from campus_accounts
            where school_id=? and (user_id=? or external_id=?)"""
    else:
        sql = """select user_id,subject,status from identity_accounts
            where provider='oidc' and issuer=? and (user_id=? or subject=?)"""
    rows = c.execute(sql, (authority, uid, sub)).fetchall()
    if not rows:
        return None
    require(
        len(rows) == 1
        and rows[0][2] == "active"
        and rows[0][1]
        and (uid is None or uid == rows[0][0])
        and (sub is None or sub == rows[0][1]),
        "identity_unbound",
    )
    return tuple(rows[0][:2])


def resolve(c, identity, *, frozen=None, username=None, allow_return=False):
    validate("Identity", identity)
    school = identity["school_id"]
    require(school == env("SCHOOL_ID"), "identity_unbound")
    channel = identity["integration_auth"]
    bindings = pairs(identity)
    route_key = identity["expected_user_key"]
    automatic = route_key.startswith("auto:")
    if automatic:
        require(route_key == auto(school, channel, bindings[channel]), "identity_mismatch")
    hits = set()
    for ch, (authority, sub) in bindings.items():
        if not sub:
            continue
        require(authority == (issuer(c, school) if ch == "oidc" else scid()), "identity_unbound")
        local = look(c, ch, authority, sub=sub)
        if local:
            hits.add(local[0])
    rows = [
        r
        for r in directory(c, school)
        if r["local_user_id"] in hits
        or r["expected_user_key"] == route_key
        or (r["expected_subject"] and r["expected_subject"] == identity["expected_subject"])
        or (r["campus_external_id"] and r["campus_external_id"] == identity["campus_external_id"])
    ]
    require(len(rows) <= 1, "identity_mismatch")
    row = rows[0] if rows else None
    if row:
        hits.add(row["local_user_id"])
        require(automatic or row["expected_user_key"] == route_key, "identity_mismatch")
        if username and row["oidc_username"]:
            require(username == row["oidc_username"], "identity_mismatch")
    require(len(hits) == 1, "identity_unbound")
    uid = hits.pop()
    for ch, (authority, sub) in bindings.items():
        if row:
            verified = row["expected_subject" if ch == "oidc" else "campus_external_id"]
            require(sub == verified or (automatic and not sub), "identity_mismatch")
            if verified and not sub:
                look(c, ch, issuer(c, school) if ch == "oidc" else scid(), uid, verified)
        if sub:
            require(look(c, ch, authority, uid, sub) or row, "identity_unbound")
    user = c.execute(
        "select id,school_id,role,status,class_id from users where id=? and school_id=? and role='student' and status='active'",
        (uid, school),
    ).fetchone()
    require(user, "identity_unbound")
    require(class_allowed(c, user), "forbidden")
    require(not frozen or user_key(user) == frozen, "identity_mismatch")
    require(allow_return or included(row), "disabled")
    return dict(user)


def local_identity(c, user, channel, *, allow_return=False):
    school = user["school_id"]
    require(school == env("SCHOOL_ID") and channel in ("campus", "oidc"), "identity_unbound")
    row = next((r for r in directory(c, school) if r["local_user_id"] == user["id"]), None)
    if row:
        identity = identity_for_row(c, user, row, channel)
    else:
        authority = issuer(c, school) if channel == "oidc" else scid()
        local = look(c, channel, authority, user["id"])
        require(local, "identity_unbound")
        sub = local[1]
        identity = dict(
            school_id=school,
            expected_user_key=auto(school, channel, (authority, sub)),
            integration_auth=channel,
            expected_subject=sub if channel == "oidc" else None,
            oidc_issuer=authority if channel == "oidc" else None,
            campus_school_id=authority if channel == "campus" else None,
            campus_external_id=sub if channel == "campus" else None,
        )
    resolve(c, identity, frozen=user_key(user), allow_return=allow_return)
    return identity


def session_identity(c, user, *, allow_return=False):
    require(user, "login_required")
    ch = {"sso": "oidc", "campus_sso": "campus"}.get(user.get("session_source"))
    result = local_identity(c, user, ch, allow_return=allow_return)
    expected = sha(jcs(list(pairs(result)[ch])))
    if ch == "oidc" or user.get("integration_binding"):
        require(user.get("integration_binding") == expected, "identity_unbound")
    else:
        # Legacy campus sessions must still possess a real, unique campus binding.
        authority, sub = pairs(result)[ch]
        require(look(c, ch, authority, user["id"], sub), "identity_unbound")
    return result


def require_live_session_binding(c, user):
    """Check the actual login channel separately from directory-based admission."""
    school = user["school_id"]
    ch = {"sso": "oidc", "campus_sso": "campus"}.get(user.get("session_source"))
    require(school == env("SCHOOL_ID") and ch, "identity_unbound")
    authority = issuer(c, school) if ch == "oidc" else scid()
    live = look(c, ch, authority, user["id"])
    require(live, "identity_unbound")
    subject = live[1]
    require(user.get("integration_binding") == sha(jcs([authority, subject]))
            and look(c, ch, authority, user["id"], subject), "identity_unbound")

    subject_field = "expected_subject" if ch == "oidc" else "campus_external_id"
    rows = [r for r in directory(c, school)
            if r["local_user_id"] == user["id"] or r[subject_field] == subject]
    require(len(rows) <= 1, "identity_mismatch")
    row = rows[0] if rows else None
    require(included(row), "disabled")
    if row:
        require(row["local_user_id"] == user["id"] and row[subject_field] in (None, subject),
                "identity_mismatch")
        resolve(c, identity_for_row(c, user, row), frozen=user_key(user))


_SWITCHES = (
    "INTEGRATION_ENABLED", "INTEGRATION_HANDOFF_ENABLED", "INTEGRATION_RECEIPTS_ENABLED",
    "INTEGRATION_RECOMMENDATIONS_ENABLED", "INTEGRATION_CAMPUS_BRIDGE_ENABLED",
    "INTEGRATION_ALLOW_INTRANET_HTTP", "HSP_SELF_PRACTICE_ENABLED",
)


def active():
    if any(os.getenv(name, "0") not in ("0", "1") for name in _SWITCHES):
        return False
    if not flag("ENABLED") or os.getenv("INTEGRATION_ENABLED_SUBJECTS", "physics") != "physics":
        return False
    try:
        origin(env("PUBLIC_ORIGIN"))
        validate("Id", env("SCHOOL_ID"))
        return True
    except Error:
        return False


def config(c, user):
    enabled = False
    if active():
        try:
            session_identity(c, user)
            enabled = True
        except Error:
            pass

    def available(peer):
        try:
            key(peer)
            key()
            origin(env(peer.upper() + "_BASE_URL"), True)
            return True
        except Error:
            return False

    pref = c.execute(
        "select auto_expand from integration_preference where user_key=?", (user_key(user),)
    ).fetchone()
    receipts = enabled and flag("RECEIPTS_ENABLED")
    jump = enabled and flag("HANDOFF_ENABLED")
    return dict(
        enabled=enabled,
        practice=practice_enabled(c, user),
        auto_expand=bool(pref and pref[0]),
        recommendations=jump and flag("RECOMMENDATIONS_ENABLED") and available("edusimu"),
        ask=jump and receipts and available("studyagent"),
        receipts=receipts,
    )

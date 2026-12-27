"""HSP v1 endpoints. Never wait for another service inside a write transaction."""

import hmac
import json
import logging
import re
import sqlite3
import uuid
from urllib.parse import quote, urlsplit

from . import self_practice as sp, integration_resources as resources, integration_identity as identities
from . import integration_protocol as wire
from .integration_protocol import Error, validate, require, ms, sha, jcs, env, flag, key, prf, opaque, path
from .auth import AuthService
from .repository import PhysicsRepository
from .errors import DomainError
from .db import connect

API = "/api/integration/v1/"
PRACTICE = "/api/learning/practice/"
INTERNAL = "/api/internal/v1/"
PROOF = "campus_handoff_proof_"
EPOCH = "campus_handoff_epoch"
FLOW = "campus_flow_hsp"
ROUTES = {
    "handoffs": ("Create", "Created"),
    "contexts/check": ("Check", "Checked"),
    "questions/search": ("Search", "Questions"),
    "questions/feed": ("FeedRequest", "FeedResponse"),
    "hints/shown": ("Receipt", "Ack"),
}


def cookies(h):
    out = {}
    for raw in h.get_all("Cookie", []):
        for item in raw.split(";"):
            name, _, value = item.strip().partition("=")
            if name in (FLOW, EPOCH, "hsp_session") or name.startswith(PROOF):
                require(name not in out, "invalid_request")
                if name.startswith(PROOF):
                    validate("Uuid", name[len(PROOF) :])
                if name == EPOCH and identities.extract_campus_epoch_tag(value):
                    out[name] = value
                elif name == EPOCH:
                    # Previously issued epochs remain usable in an already-issued proof.
                    try:
                        out[name] = validate("Opaque", value)
                    except Error:
                        out[name] = ""
                else:
                    out[name] = validate("Opaque", value)
    return out


def cookie(name, value, age=None, *, public=None):
    s = f"{name}={value}; Path=" + ("/physics" if name == FLOW else "/") + "; HttpOnly; SameSite=Lax"
    if age is not None:
        s += "; Max-Age=" + str(age)
    if (public or env("PUBLIC_ORIGIN")).startswith("https://"):
        s += "; Secure"
    return s


def clear_login(h, c, *, epoch=None, public=None):
    items = []
    for raw in h.get_all("Cookie", []):
        for entry in raw.split(";"):
            name, _, value = entry.strip().partition("=")
            if re.fullmatch(PROOF + r"[a-f0-9-]{36}", name):
                items.append(cookie(name, "", 0, public=public))
            if (
                name == FLOW
                and c.execute("select 1 from sqlite_master where name='integration_flow'").fetchone()
            ):
                c.execute("delete from integration_flow where browser_hash=?", (sha(value),))
    items.append(cookie(FLOW, "", 0, public=public))
    items.append(cookie(EPOCH, epoch or "", None if epoch else 0, public=public))
    return items


def trusted(handler):
    return (
        handler.client_address[0] in ("127.0.0.1", "::1")
        and handler.headers.get_all("X-Forwarded-Prefix") == ["/physics"]
        and handler._request_scheme() == urlsplit(env("PUBLIC_ORIGIN")).scheme
    )


def cleanup(c, now):
    c.execute("delete from integration_nonce where expires_ms<=?", (now,))
    c.execute("delete from integration_flow where expires_ms<=?", (now,))
    c.execute("""delete from sso_login_states where id like 'sso-flow-%' and not exists
                 (select 1 from integration_flow where state_hash=sso_login_states.state)""")
    c.execute(
        "update integration_nav set create_json=null where issued_ms<=? and create_json is not null",
        (now - 300000,),
    )
    c.execute(
        "update integration_nav set path='',target_key='',parent_id=null where expires_ms<=? and path!=''",
        (now,),
    )
    c.execute(
        """update integration_handoff set payload_json=null,proof_hash=null,epoch_hash=null,proof_expires_ms=null
                 where expires_ms<=? and consumed_ms is null and payload_json is not null""",
        (now,),
    )
    c.execute(
        "update integration_handoff set result_json=null,return_path=null where nav_expires_ms<=?", (now,)
    )
    for table in ("integration_nav", "integration_handoff"):
        c.execute(f"delete from {table} where issued_ms<=?", (now - 86400000,))


def ticket(row):
    return prf(
        key(),
        "ticket-v1",
        row["source_app"],
        "hsp",
        row["request_id"],
        row["nav_id"],
        row["issued_ms"],
        row["body_hash"],
    )


def target(repo, user, d):
    require(d["app"] == "hsp", "service_denied")
    require(sp.learning.enabled(repo.conn) and identities.practice_enabled(repo.conn, user), "disabled")
    q = sp.current(repo, user["school_id"], d["question_id"], d["version"])
    school = user["school_id"]
    require(sp.tags(repo.conn, school, sp.nodes(repo.conn, school), [q["question_id"]]), "resource_withdrawn")


def create(repo, peer, p, raw):
    c = repo.conn
    require(flag("HANDOFF_ENABLED") and flag("RECOMMENDATIONS_ENABLED"), "disabled")
    require(peer == p["source_app"] and p["target"]["app"] == "hsp", "service_denied")
    require(jcs(p).encode() == raw, "invalid_request")
    digest = sha(raw)
    old = c.execute(
        "select * from integration_handoff where source_app=? and request_id=?", (peer, p["request_id"])
    ).fetchone()
    if old:
        require(digest == old["body_hash"], "idempotency_conflict")
        require(old["consumed_ms"] is None, "handoff_used")
    now = ms()
    issued = p["issued_ms"]
    if not old:
        require(issued <= now + 60000, "clock_skew")
    require(now < issued + 300000, "handoff_expired")
    user = identities.resolve(c, p["identity"], frozen=old["user_key"] if old else None)
    target(repo, user, p["target"])
    handoff = ticket(dict(p, body_hash=digest))
    if old:
        require(hmac.compare_digest(sha(handoff), old["ticket_hash"]), "handoff_used")
    else:
        require(
            not c.execute("select 1 from integration_nav where nav_id=?", (p["nav_id"],)).fetchone(),
            "idempotency_conflict",
        )
        try:
            c.execute(
                """insert into integration_handoff(ticket_hash,source_app,request_id,body_hash,user_key,
                nav_id,payload_json,issued_ms,expires_ms,proof_hash,epoch_hash,proof_expires_ms,identity_json,
                return_path,nav_expires_ms) values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    sha(handoff),
                    peer,
                    p["request_id"],
                    digest,
                    identities.user_key(user),
                    p["nav_id"],
                    jcs(p),
                    issued,
                    issued + 300000,
                    p["proof_hash"],
                    p["epoch_hash"],
                    p["proof_expires_ms"],
                    jcs(p["identity"]),
                    p["return_to"],
                    issued + 7200000,
                ),
            )
        except sqlite3.IntegrityError:
            raise Error("idempotency_conflict") from None
    return dict(handoff_id=handoff, expires_at=issued + 300000)


def internal(repo, route, peer, p, raw):
    require(identities.active(), "disabled")
    c = repo.conn
    if route not in ("handoffs", "questions/search"):
        require(peer == "studyagent", "service_denied")
    if route == "handoffs":
        return create(repo, peer, p, raw)
    if route == "hints/shown":
        require(flag("RECEIPTS_ENABLED"), "disabled")
        from .integration_receipts import receive

        return receive(c, p)
    if route == "contexts/check":
        require(flag("RECEIPTS_ENABLED"), "disabled")
        user = identities.resolve(c, p["identity"])
        t = resources.source(repo, user, p["source"])
        require(sp.version(t) == p["version"] and t["child_key"] == p["child_key"], "version_changed")
        return {"allowed": True}
    require(flag("RECOMMENDATIONS_ENABLED") and env("USER_KEYS"), "disabled")
    require(p["school_id"] == env("SCHOOL_ID"), "service_denied")
    if route == "questions/search":
        return resources.search(repo, p, peer)
    if not c.execute("select 1 from integration_feed where school_id=?", (p["school_id"],)).fetchone():
        resources.scan(repo, p["school_id"])
    return resources.feed(repo, p)


def frame(c, nav, back=None):
    validate("Uuid", nav)
    a = c.execute("select * from integration_nav where nav_id=?", (nav,)).fetchone()
    b = c.execute(
        "select * from integration_handoff where nav_id=? and consumed_ms is not null", (nav,)
    ).fetchone()
    require(bool(a) != bool(b) and (back is None or bool(a) == back), "not_found")
    row = dict(a or b)
    expiry = row["expires_ms"] if a else row["nav_expires_ms"]
    row["identity"] = json.loads(row["identity_json"])
    require(ms() < expiry, "campus_session_invalidated" if pure_campus(row["identity"]) else "flow_expired")
    identities.resolve(c, row["identity"], frozen=row["user_key"], allow_return=True)
    row["dest"] = row["path"] if a else json.loads(row["result_json"])["path"]
    row["return_to"] = row["path"] if a else row["return_path"]
    row["deadline"] = expiry
    return row


def same(c, user, row):
    if not user or identities.user_key(user) != row["user_key"]:
        return False
    try:
        identities.session_identity(c, user, allow_return=True)
    except Error:
        return False
    return True


def matches_destination(c, row, dest):
    """Re-entering the same question can legitimately create a new trial."""
    if row["dest"] == dest:
        return True
    pattern = r"/physics/app\?trial=([A-Za-z0-9_-]{1,128})"
    old, new = re.fullmatch(pattern, row["dest"]), re.fullmatch(pattern, dest)
    if not old or not new or "ticket_hash" not in row:
        return False
    return bool(c.execute(
        """select 1 from student_bank_trials a join student_bank_trials b
           on a.school_id=b.school_id and a.student_id=b.student_id and a.question_id=b.question_id
           where a.id=? and b.id=? and b.source in ('self','studyagent','edusimu')""", (old[1], new[1])
    ).fetchone())


def outbound(repo, user, p, jar, bridge, updates):
    c = repo.conn
    validate("Open", p)
    ref = p["source"]
    validate("HRef", ref)
    require("parameters" not in p)
    target_app = p["target"]["app"]
    require(target_app in ("studyagent", "edusimu"), "service_denied")
    setting = "ask" if target_app == "studyagent" else "recommendations"
    require(identities.config(c, user)[setting], "disabled")
    route = path(p["return_to"], True)
    require(p["return_to"].split("?")[0].split("#")[0] == "/physics/app")
    if ref["kind"] == "trial":
        require(route.get("trial") == ref["trial_id"])
    if ref["kind"] == "bank":
        require(route.get("module") == "bank")
    if ref["kind"] == "wrong":
        if "practice" in route:
            groups = sp.sl.group_wrongs(repo, user, include_difficulty=False)
            require(
                any(
                    route["practice"] == g["id"] and any(w["id"] == ref["wrong_id"] for w in g["members"])
                    for g in groups
                ),
                "not_found",
            )
        else:
            require(route.get("module") in ("today", "wrong"))
    if "knowledge" in route:
        require(route["knowledge"] in sp.nodes(c, user["school_id"]))
    if "queue" in route:
        valid = {w["id"] for w in sp.sl.wrongs(repo, user, include_difficulty=False)}
        require(set(route["queue"].split(",")) <= valid, "not_found")
    t = resources.source(repo, user, ref)
    if setting == "recommendations":
        require(
            any(
                (item["animation_id"], item["version"])
                == (p["target"]["animation_id"], p["target"]["version"])
                for item in resources.animation_query(t)
            ),
            "version_changed",
        )
    # The outer URL encodes the already-canonical return path once more.
    return_path = p["return_to"]
    prefix = env("PUBLIC_ORIGIN") + (
        "/studyagent/student"
        if setting == "ask"
        else "/edusimu/animations/" + str(p["target"]["animation_id"])
    )
    if len(prefix + "?handoff_id=&nav_id=&return_to=" + quote(return_path, safe="")) + 43 + 36 > 4096:
        return_path = return_path.split("&", 1)[0].split("#")[0]
    uid = identities.user_key(user)
    digest = sha(jcs(dict(p, parent_id=p.get("parent_id"))))
    with c:
        c.execute("begin immediate")
        current_user = AuthService(c).user_from_token(jar.get("hsp_session"))
        require(current_user and current_user["id"] == user["id"], "login_required")
        identity = identities.session_identity(c, user)
        if p.get("parent_id"):
            require(frame(c, p["parent_id"], False)["user_key"] == uid, "not_found")
        old = c.execute(
            "select * from integration_nav where user_key=? and request_id=?", (uid, p["request_id"])
        ).fetchone()
        now = ms()
        fresh = resources.source(repo, user, ref)
        require(sp.version(t) == sp.version(fresh) and fresh["codes"] == t["codes"], "version_changed")
        if old:
            require(old["input_hash"] == digest, "idempotency_conflict")
            require(old["create_json"] and old["issued_ms"] + 300000 > now, "handoff_expired")
            body = json.loads(old["create_json"])
            require(identity == body["identity"], "identity_mismatch")
            nav = old["nav_id"]
        else:
            nav = str(uuid.uuid4())
            body = dict(
                v=1,
                request_id=nav,
                source_app="hsp",
                subject="physics",
                identity=identity,
                source=ref,
                target=p["target"],
                nav_id=nav,
                return_to=return_path,
                issued_ms=now,
                proof_hash=None,
                epoch_hash=None,
                proof_expires_ms=None,
                context=resources.context(c, user["school_id"], fresh) if setting == "ask" else None,
            )
            epoch_tag = identities.extract_campus_epoch_tag(jar.get(EPOCH))
            if (
                bridge
                and identity["integration_auth"] == "campus"
                and epoch_tag == identities.campus_epoch_tag(identities.pairs(identity)["campus"])
                and sum(k.startswith(PROOF) for k in jar) < 5
            ):
                epoch = sha(jar[EPOCH])
                proof = prf(key(), "proof-v1", "hsp", target_app, nav, now, epoch)
                body.update(epoch_hash=epoch, proof_hash=sha(proof), proof_expires_ms=now + 120000)
            validate("Create", body)
            c.execute(
                """insert into integration_nav(nav_id,user_key,request_id,identity_json,input_hash,path,parent_id,
                target_key,create_json,issued_ms,expires_ms) values(?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    nav,
                    uid,
                    p["request_id"],
                    jcs(identity),
                    digest,
                    return_path,
                    p.get("parent_id"),
                    jcs(p["target"]),
                    jcs(body),
                    now,
                    now + 7200000,
                ),
            )
        if body["epoch_hash"]:
            require(bridge and body["epoch_hash"] == sha(jar.get(EPOCH, "")), "identity_mismatch")
    result = wire.call(target_app, "handoffs", body, "Created")
    require(
        result["expires_at"] == body["issued_ms"] + 300000 and result["expires_at"] > ms(), "upstream_error"
    )
    if body["proof_hash"]:
        seconds = (body["proof_expires_ms"] - ms()) // 1000
        if seconds > 0 and (PROOF + nav in jar or sum(k.startswith(PROOF) for k in jar) < 5):
            proof = prf(key(), "proof-v1", "hsp", target_app, nav, body["issued_ms"], body["epoch_hash"])
            require(hmac.compare_digest(sha(proof), body["proof_hash"]), "identity_mismatch")
            updates.append(cookie(PROOF + nav, proof, min(seconds, 120)))
    url = (
        prefix
        + "?handoff_id="
        + result["handoff_id"]
        + "&nav_id="
        + nav
        + "&return_to="
        + quote(body["return_to"], safe="")
    )
    return validate("Opened", dict(nav_id=nav, url=url, expires_at=result["expires_at"]))


def recovery(c, user, jar, updates, dest, *, row=None, back=None, nav=None, by_ticket=False):
    wire.origin(env("PUBLIC_ORIGIN"))
    require(dest.split("?")[0].split("#")[0] == "/physics/app")
    path(dest)
    now = ms()
    browser = jar.get(FLOW) or opaque()
    identity = row["identity"] if row else None
    require(not pure_campus(identity) and not (user and user.get("session_source") == "campus_sso")
            and not (not identity and identities.extract_campus_epoch_tag(jar.get(EPOCH))),
            "campus_session_invalidated")
    require(not user or (row and not same(c, user, row)), "invalid_transition")
    if identity:
        require(identity["expected_subject"], "identity_unbound")
    th = row["ticket_hash"] if by_ticket else None
    expiry = min(now + 300000, row["deadline"] if row else now + 300000)
    require(expiry > now, "flow_expired")
    target_hash = sha(jcs([dest, th, nav, back]))
    old = c.execute(
        "select * from integration_flow where browser_hash=? and target_hash=?", (sha(browser), target_hash)
    ).fetchone()
    if old and old["expires_ms"] <= now:
        c.execute("delete from integration_flow where resume_hash=?", (old["resume_hash"],))
        old = None
    if old:
        require(not old["used_ms"] and not old["interactive_used"], "sso_expired")
        expiry = min(expiry, old["expires_ms"])
    data = validate(
        "Flow",
        dict(
            target_path=dest,
            return_to=row["return_path"] if by_ticket else None,
            nav_id=nav,
            back_id=back,
            ticket_hash=th,
            identity=identity,
            nonce=opaque(),
        ),
    )
    resume = opaque()
    c.execute(
        """insert into integration_flow(resume_hash,browser_hash,target_hash,flow_json,expires_ms)
        values(?,?,?,?,?) on conflict(browser_hash,target_hash) do update set resume_hash=excluded.resume_hash,
        state_hash=null,flow_json=excluded.flow_json""",
        (sha(resume), sha(browser), target_hash, jcs(data), expiry),
    )
    updates.append(cookie(FLOW, browser, 300))
    return resume


def pure_campus(identity):
    return identity and identity["integration_auth"] == "campus" and not identity["expected_subject"]


def consume(repo, user, hid, p, jar, bridge, updates, *, nav_headers=None):
    c = repo.conn
    validate("Consume", p)
    validate("Opaque", hid)
    now = ms()
    row = c.execute("select * from integration_handoff where ticket_hash=?", (sha(hid),)).fetchone()
    require(row, "not_found")
    row = dict(row)
    nav = row["nav_id"]
    digest = sha(jcs(p))
    done = row["consumed_ms"] is not None
    row["identity"] = json.loads(row["identity_json"])
    if done:
        require(row["consume_hash"] == digest and now < row["consumed_ms"] + 300000, "handoff_used")
    else:
        require(now < row["expires_ms"],
                "campus_session_invalidated" if pure_campus(row["identity"]) else "handoff_expired")
    require(nav == p["nav_id"] and p["return_to"] == row["return_path"])
    mine = same(c, user, row)
    if nav_headers is not None and mine and user.get("campus_owner_ts") is not None:
        nav_headers["X-HSP-Nav-Owner-Ts"] = str(user["campus_owner_ts"])
    clear = cookie(PROOF + nav, "", 0)
    if done:
        require(mine or not user, "handoff_used")
        owner = identities.resolve(c, row["identity"], frozen=row["user_key"], allow_return=True)
        result = json.loads(row["result_json"])
        old = sp.trial(c, owner, path(result["path"])["trial"])
        sp.current(repo, owner["school_id"], old["question_id"], sp.version(old))
        if mine:
            if nav_headers is not None:
                nav_headers["X-HSP-Nav-Owner"] = identities.nav_owner(owner)
            updates.append(clear)
            return result
        row["deadline"] = row["consumed_ms"] + 300000
        resume = recovery(c, None, jar, updates, result["path"], row=row, nav=nav)
        return Error("login_required", resume)
    require(identities.active() and flag("HANDOFF_ENABLED") and flag("RECOMMENDATIONS_ENABLED"), "disabled")
    d = json.loads(row["payload_json"])["target"]
    require(p["target_path"] == "/physics/app?start_question=" + d["question_id"])
    epoch_tag = identities.extract_campus_epoch_tag(jar.get(EPOCH))
    proven = (
        bridge
        and row["identity"]["integration_auth"] == "campus"
        and row["proof_hash"]
        and row["proof_expires_ms"] > now
        and hmac.compare_digest(sha(jar.get(PROOF + nav, "")), row["proof_hash"])
        and hmac.compare_digest(sha(jar.get(EPOCH, "")), row["epoch_hash"])
        and (not epoch_tag or epoch_tag == identities.campus_epoch_tag(identities.pairs(row["identity"])["campus"]))
    )
    if not mine and not proven:
        row["deadline"] = row["expires_ms"]
        resume = recovery(c, user, jar, updates, p["target_path"], row=row, nav=nav, by_ticket=True)
        return Error("identity_mismatch" if user else "login_required", resume)
    owner = identities.resolve(c, row["identity"], frozen=row["user_key"])
    target(repo, owner, d)
    if nav_headers is not None:
        nav_headers["X-HSP-Nav-Owner"] = identities.nav_owner(owner)
        if user and identities.user_key(user) != row["user_key"]:
            nav_headers["X-HSP-Nav-Switched"] = "1"
    next_result = sp.execute(
        repo,
        owner,
        "next",
        dict(request_id=nav, question_id=d["question_id"], version=d["version"]),
        source=row["source_app"],
    )
    result = dict(
        path="/physics/app?trial=" + next_result["trial"]["trial_id"],
        nav_id=nav,
        return_to=row["return_path"],
        session=None,
    )
    now = ms()
    sql = """update integration_handoff set consumed_ms=?,consume_id=?,consume_hash=?,result_json=?,payload_json=null,
       proof_hash=null,epoch_hash=null,proof_expires_ms=null where ticket_hash=? and consumed_ms is null and expires_ms>?"""
    args = [now, nav, digest, jcs(result), sha(hid), now]
    if not mine:
        sql += " and proof_hash=? and epoch_hash=? and proof_expires_ms>?"
        args.extend([row["proof_hash"], row["epoch_hash"], now])
    require(c.execute(sql, args).rowcount == 1, "handoff_used")
    if not mine:
        auth = AuthService(c)
        if user:
            auth.logout(jar["hsp_session"], user["id"], commit=False)
        session = auth.session_for_user(
            owner["id"],
            source="campus_sso",
            commit=False,
            binding=identities.pairs(row["identity"])["campus"],
            campus_epoch_hash=sha(jar[EPOCH]),
        )
        if nav_headers is not None:
            nav_headers["X-HSP-Nav-Owner-Ts"] = str(session.campus_owner_ts)
        updates.extend([cookie("hsp_session", session.token, 2592000), cookie("hsp_id_token_hint", "", 0)])
        if FLOW in jar:
            c.execute("delete from integration_flow where browser_hash=?", (sha(jar[FLOW]),))
            updates.append(cookie(FLOW, "", 0))
    updates.append(clear)
    return validate("Consumed", result)


def browser(handler, repo, route, p, updates, *, nav_headers=None):
    c = repo.conn
    method = handler.command
    jar = cookies(handler.headers)
    bridge = identities.active() and flag("CAMPUS_BRIDGE_ENABLED") and trusted(handler)
    with c:
        if method != "GET" and route not in (API + "open", API + "recommendations"):
            c.execute("begin immediate")
        user = handler._current_user(c)
        match = re.fullmatch(API + r"handoffs/([A-Za-z0-9_-]+)/consume", route)
        if method == "POST" and match:
            if nav_headers is not None and getattr(handler, "_clear_campus_session", False):
                nav_headers["X-HSP-Nav-Switched"] = "1"
            return consume(repo, user, match[1], p, jar, bridge, updates, nav_headers=nav_headers)
        if method == "GET" and route.startswith(API + "navigation/"):
            row = frame(c, route[len(API + "navigation/") :])
            if not same(c, user, row):
                raise Error("campus_session_invalidated" if pure_campus(row["identity"]) else "identity_mismatch")
            return dict(return_to=row["return_to"], expires_at=row["deadline"])
        if user and user["role"] == "student" and route.startswith(API):
            require(identities.class_allowed(c, user), "forbidden")
        if method == "POST" and route == API + "resume":
            validate("Resume", p)
            back, nav = p["back_id"], p["nav_id"]
            row = frame(c, back or nav, bool(back)) if back or nav else None
            if row:
                require(matches_destination(c, row, p["target_path"]))
            return dict(resume=recovery(c, user, jar, updates, p["target_path"], row=row, nav=nav, back=back))
        require(user, "login_required")
        require(user["role"] == "student" and not user.get("must_change_password"), "forbidden")
        if route.startswith(PRACTICE):
            part = route[len(PRACTICE) :]
            base = handler._base_path()
            if (method, part) in (("GET", "filters"), ("POST", "next")):
                return sp.execute(repo, user, part, p, base=base)
            match = re.fullmatch(r"trials/([A-Za-z0-9_-]{1,128})(?:/(reveal|submit))?", part)
            require(match and method == ("POST" if match[2] else "GET"), "not_found")
            return sp.execute(repo, user, match[2] or "get", p, match[1], base=base)
        if method == "GET" and route == API + "config":
            return identities.config(c, user)
        if method == "PUT" and route == API + "preference":
            require(identities.active(), "disabled")
            validate("Preference", p)
            c.execute(
                "insert or replace into integration_preference values(?,?)",
                (identities.user_key(user), int(p["auto_expand"])),
            )
            return p
        if method == "POST" and route == API + "recommendations":
            validate("Recommend", p)
            require(identities.config(c, user)["recommendations"], "disabled")
            t = resources.source(repo, user, p["source"])
            try:
                items = resources.animation_query(t)
            except Error:
                items = []
            return dict(questions=[], animations=items)
        if method == "POST" and route == API + "open":
            return outbound(repo, user, p, jar, bridge, updates)
        raise Error("not_found")


def read(handler, limit):
    h = handler.headers
    require(
        not h.get_all("Transfer-Encoding") and h.get_all("Content-Encoding", ["identity"]) == ["identity"],
        "unsupported_media",
    )
    if handler.command == "GET":
        require(h.get_all("Content-Length", ["0"]) == ["0"], "invalid_request")
        return b""
    require(
        wire.single(h, "Content-Type", "unsupported_media").lower().split(";")[0] == "application/json",
        "unsupported_media",
    )
    length = wire.single(h, "Content-Length", "invalid_request")
    require(re.fullmatch(r"[0-9]{1,10}", length), "invalid_request")
    require(int(length) <= limit, "too_large")
    raw = handler.rfile.read(int(length))
    require(len(raw) == int(length), "invalid_request")
    return raw


def handles(url):
    return url.lower().startswith(("/api/integration/", "/api/internal", "/api/learning/practice"))


def handle(handler):
    route = handler.path
    h = handler.headers
    signed = None
    updates = []
    nav_headers = {}
    status = 200
    c = connect(handler.db_path)
    try:
        if route.startswith(INTERNAL):
            sub = route[len(INTERNAL) :]
            require(
                sub in ROUTES
                and handler.command == "POST"
                and handler.client_address[0] in ("127.0.0.1", "::1")
                and not any(
                    k in h
                    for k in (
                        "Origin",
                        "Referer",
                        "Cookie",
                        "Authorization",
                        "X-Forwarded-Prefix",
                        "X-Forwarded-For",
                        "Forwarded",
                        "Sec-Fetch-Site",
                        "X-Campus-Request",
                    )
                ),
                "not_found",
            )
            raw = read(handler, 8388608 if sub == "handoffs" else 65536)
            peer, nonce = wire.verify(h, route, raw)
            signed = (peer, nonce, raw)
            wire.register_nonce(c, peer, nonce)
            incoming, outgoing = ROUTES[sub]
            p = validate(incoming, wire.parse(raw))
            if sub in ("questions/feed", "questions/search"):
                # The initial feed scan owns its snapshot and short append.
                data = validate(outgoing, internal(PhysicsRepository(c), sub, peer, p, raw))
            else:
                with c:
                    c.execute("begin immediate")
                    cleanup(c, ms())
                    data = validate(outgoing, internal(PhysicsRepository(c), sub, peer, p, raw))
        else:
            require(
                route.startswith((API, PRACTICE))
                and not any(k in route for k in ("?", "#", "%", "//", ";", "\\")),
                "not_found",
            )
            require("Authorization" not in h, "forbidden")
            if handler.command != "GET":
                expected = env("PUBLIC_ORIGIN")
                wire.origin(expected)
                require(
                    h.get_all("Origin") == [expected] and h.get_all("X-Campus-Request") == ["1"],
                    "origin_denied",
                )
            raw = read(handler, 65536)
            p = wire.parse(raw) if handler.command != "GET" else None
            data = browser(handler, PhysicsRepository(c), route, p, updates, nav_headers=nav_headers)
            if isinstance(data, Error):
                status, data = data.status, data.data
    except Exception as exc:
        c.rollback()
        updates = []
        if isinstance(exc, Error):
            error = exc
        elif isinstance(exc, DomainError):
            error = Error(
                {403: "forbidden", 404: "not_found", 409: "invalid_transition"}.get(
                    exc.status, "invalid_request"
                )
            )
        elif isinstance(exc, sqlite3.OperationalError):
            error = Error("unavailable")
        else:
            logging.error("HSP integration request failed (%s)", type(exc).__name__)
            error = Error("internal_error")
        status, data = error.status, error.data
        if error.code in (
            "handoff_expired",
            "handoff_used",
            "campus_session_invalidated",
            "resource_withdrawn",
            "version_changed",
        ) and route.endswith("/consume"):
            row = c.execute(
                "select nav_id from integration_handoff where ticket_hash=?", (sha(route.split("/")[-2]),)
            ).fetchone()
            if row:
                updates.append(cookie(PROOF + row[0], "", 0))
    finally:
        c.close()
    if status != 200 and getattr(handler, "_clear_campus_session", False) and route.endswith("/consume"):
        error = Error("campus_session_invalidated")
        status, data = error.status, error.data
    body = jcs(data).encode()
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Referrer-Policy", "no-referrer")
    handler.send_header("Content-Length", str(len(body)))
    if status == 200:
        for name, value in nav_headers.items():
            handler.send_header(name, value)
    if signed:
        peer, nonce, raw = signed
        for k, v in wire.headers(peer, nonce, route, body, status, raw).items():
            handler.send_header(k, v)
    for line in updates:
        handler.send_header("Set-Cookie", line)
    handler.end_headers()
    handler.wfile.write(body)


def maintenance(db_path, stop):
    while not stop.is_set():
        c = connect(db_path)
        try:
            with c:
                c.execute("begin immediate")
                cleanup(c, ms())
            if identities.active() and flag("RECOMMENDATIONS_ENABLED") and env("USER_KEYS"):
                resources.scan(PhysicsRepository(c), env("SCHOOL_ID"))
        except Exception as exc:
            logging.error("HSP integration maintenance failed (%s)", type(exc).__name__)
        finally:
            c.close()
        stop.wait(60)


def launch(handler, c, user, parsed):
    """No user HTML in a navigation response until the browser has resolved the destination."""
    from html import escape
    from urllib.parse import parse_qs

    query = parse_qs(parsed.query, keep_blank_values=True)
    incoming = bool(set(query).intersection(("handoff_id", "nav_id", "back_id", "return_to")))
    if not incoming and user and user["role"] == "student" and not identities.class_allowed(c, user):
        guarded = "drill" in query.get("module", []) or set(query).intersection(
            ("handoff_id", "nav_id", "back_id", "return_to", "start_question")
        )
        if "trial" in query and sp.learning.enabled(c):
            trial = c.execute(
                "select source from student_bank_trials where id=? and student_id=? and school_id=?",
                (query["trial"][0], user["id"], user["school_id"]),
            ).fetchone()
            guarded = guarded or not trial or trial[0] in sp.NEW
        if guarded:
            error = Error("forbidden")
            handler._send_json(error.data, error.status, no_store=True)
            return True
    if not set(query).intersection(
        ("handoff_id", "nav_id", "back_id", "return_to", "start_question", "trial", "practice")
    ):
        return False
    if handler.headers.get("X-Campus-Request") != "1":
        switched = getattr(handler, "_clear_campus_session", False)
        campus_only = bool(
            switched or (user and user.get("session_source") == "campus_sso")
            or (not user and trusted(handler) and identities.extract_campus_epoch_tag(handler._cookie_value(EPOCH)))
        )
        handler._send_html(
            '<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<link rel="stylesheet" href="/assets/student-learning.css?v=challenge-v2"><title>正在打开练习</title>'
            '<body><main class="drill" data-campus-launch="' + escape(env("PUBLIC_ORIGIN"), quote=True) + '"'
            + (' data-campus-only="1"' if campus_only else '')
            + (' data-campus-switched="1"' if switched else '') +
            '><p role="status">正在核对练习…</p><a href="/app">返回首页</a></main>'
            '<script src="/assets/campus-owner.js?v=2"></script>'
            '<script src="/assets/campus-navigation.js?v=integration-v141-7"></script></body></html>',
            no_store=True,
        )
        return True
    try:
        require(user and user["role"] == "student", "login_required")
        require(not set(query).intersection(("handoff_id", "return_to", "start_question")), "invalid_request")
        require(all(len(v) == 1 for v in query.values()) and not ("back_id" in query and "nav_id" in query))
        k = "back_id" if "back_id" in query else "nav_id"
        if k in query:
            nav = query[k][0]
            row = frame(c, nav, k == "back_id")
            require(same(c, user, row),
                    "campus_session_invalidated" if pure_campus(row["identity"]) else "identity_mismatch")
            clean = parsed.query.split("&" + k + "=")[0] if not parsed.query.startswith(k + "=") else ""
            require(parsed.query == (clean + "&" if clean else "") + k + "=" + nav)
            dest = "/physics/app" + ("?" + clean if clean else "")
            require(row["dest"].split("#")[0] == dest or matches_destination(c, row, dest), "not_found")
            handler._campus_parent = row.get("parent_id") if k == "back_id" else nav
        return False
    except Error as exc:
        handler._send_json(exc.data, exc.status, no_store=True)
        return True

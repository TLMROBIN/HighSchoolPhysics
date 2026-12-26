"""Browser-bound OIDC recovery. Persist only opaque digests across the redirect."""

import json
from urllib.parse import quote

from . import integration as api, integration_identity as identities
from .integration_protocol import env, origin, sha, ms, jcs, validate, require, opaque
from .auth import AuthService
from .sso import exchange_oidc_code_for_claims


def callback_uri():
    public = env("PUBLIC_ORIGIN")
    origin(public)
    return public + "/physics/sso/callback"


def authorize(c, repo, provider, query, jar):
    redirect_uri = callback_uri()
    require(
        set(query) <= {"resume", "interactive"} and all(len(v) == 1 for v in query.values()), "state_invalid"
    )
    resume = validate("Opaque", query["resume"][0])
    browser = sha(jar.get(api.FLOW, ""))
    interactive = "interactive" in query
    require(not interactive or query["interactive"] == ["1"], "state_invalid")
    require(
        provider["client_config"]["client_id"] == "highschoolphysics"
        and provider["school_id"] == env("SCHOOL_ID"),
        "service_denied",
    )
    with c:
        c.execute("begin immediate")
        row = c.execute(
            """select * from integration_flow where resume_hash=? and browser_hash=?
            and expires_ms>? and used_ms is null""",
            (sha(resume), browser, ms()),
        ).fetchone()
        require(row, "flow_expired")
        flow = json.loads(row["flow_json"])
        require(not row["interactive_used"] and bool(row["silent_used"]) == interactive, "state_invalid")
        if flow["identity"]:
            identities.resolve(c, flow["identity"], allow_return=True)
            require(flow["identity"]["oidc_issuer"] == provider["issuer"], "identity_unbound")
        flow["nonce"] = opaque()
        login = repo.start_sso_login(provider["id"], redirect_uri, flow_nonce=flow["nonce"])
        c.execute("update integration_flow set state_hash=null where browser_hash=?", (browser,))
        field = "interactive_used" if interactive else "silent_used"
        require(
            c.execute(
                f"""update integration_flow set {field}=1,state_hash=?,flow_json=?
           where resume_hash=? and {field}=0 and used_ms is null""",
                (sha(login["state"]), jcs(flow), row["resume_hash"]),
            ).rowcount,
            "state_invalid",
        )
    return login["authorization_url"] + "&prompt=" + ("login" if interactive else "none")


def destination(c, flow, uid):
    dest = flow["target_path"]
    if flow["ticket_hash"]:
        row = c.execute(
            "select * from integration_handoff where ticket_hash=?", (flow["ticket_hash"],)
        ).fetchone()
        require(
            row and row["user_key"] == uid and row["expires_ms"] > ms() and row["consumed_ms"] is None,
            "handoff_expired",
        )
        token = api.ticket(row)
        require(sha(token) == flow["ticket_hash"], "state_invalid")
        return (
            dest
            + "&handoff_id="
            + token
            + "&nav_id="
            + flow["nav_id"]
            + "&return_to="
            + quote(flow["return_to"], safe="")
        )
    for k in ("nav_id", "back_id"):
        if flow[k]:
            row = api.frame(c, flow[k], k == "back_id")
            require(row["user_key"] == uid and api.matches_destination(c, row, dest), "identity_mismatch")
            main, sep, frag = dest.partition("#")
            return main + ("&" if "?" in main else "?") + k + "=" + flow[k] + sep + frag
    return dest


def callback(handler, c, repo, query, state):
    jar = api.cookies(handler.headers)
    browser = sha(jar.get(api.FLOW, ""))
    digest = sha(validate("Opaque", state))
    with c:
        c.execute("begin immediate")
        row = c.execute(
            """select * from integration_flow where browser_hash=? and state_hash=? and used_ms is null
                         and expires_ms>?""",
            (browser, digest, ms()),
        ).fetchone()
        require(row, "state_invalid")
        state_row = c.execute("select * from sso_login_states where state=?", (digest,)).fetchone()
        flow = validate("Flow", json.loads(row["flow_json"]))
        require(
            state_row and state_row["nonce"] == flow["nonce"] and state_row["redirect_uri"] == callback_uri(),
            "state_invalid",
        )
        require(
            c.execute("update integration_flow set state_hash=null where state_hash=?", (digest,)).rowcount,
            "state_invalid",
        )
        require(
            c.execute(
                "update sso_login_states set status='exchanging' where state=? and status='pending'",
                (digest,),
            ).rowcount,
            "state_invalid",
        )
        if (
            "error" in query
            and "code" not in query
            and not row["interactive_used"]
            and query["error"][0] in ("login_required", "interaction_required")
        ):
            new = opaque()
            c.execute(
                "update integration_flow set resume_hash=? where resume_hash=?",
                (sha(new), row["resume_hash"]),
            )
            return None, new
        c.execute("update integration_flow set used_ms=? where resume_hash=?", (ms(), row["resume_hash"]))
    require("code" in query and query["code"][0] and "error" not in query, "state_invalid")
    provider = repo.enabled_oidc_provider()
    require(
        provider
        and provider["id"] == state_row["provider_config_id"]
        and provider["client_config"]["client_id"] == "highschoolphysics",
        "service_denied",
    )
    require(query.get("iss", [provider["issuer"]]) == [provider["issuer"]], "state_invalid")
    config = dict(provider["client_config"], issuer=provider["issuer"], nonce=flow["nonce"])
    claims, hint = exchange_oidc_code_for_claims(
        config,
        provider["client_secret"],
        query["code"][0],
        state_row["code_verifier"],
        callback_uri(),
        include_id_token_hint=True,
    )
    with c:
        c.execute("begin immediate")
        require(
            c.execute(
                """select 1 from integration_flow where resume_hash=? and browser_hash=? and expires_ms>?
            and not exists(select 1 from integration_flow where browser_hash=? and state_hash is not null)""",
                (row["resume_hash"], browser, ms(), browser),
            ).fetchone(),
            "flow_expired",
        )
        if flow["identity"]:
            identity = flow["identity"]
            require((claims["iss"], claims["sub"]) == identities.pairs(identity)["oidc"], "identity_mismatch")
        else:
            identity = dict(
                school_id=env("SCHOOL_ID"),
                integration_auth="oidc",
                expected_subject=claims["sub"],
                oidc_issuer=claims["iss"],
                campus_school_id=None,
                campus_external_id=None,
                expected_user_key=identities.auto(env("SCHOOL_ID"), "oidc", (claims["iss"], claims["sub"])),
            )
        user = identities.resolve(c, identity, username=claims.get("preferred_username"), allow_return=True)
        dest = destination(c, flow, identities.user_key(user))
        auth = AuthService(c)
        old = auth.user_from_token(jar.get("hsp_session"))
        if old:
            auth.logout(jar["hsp_session"], old["id"], commit=False)
        session = auth.session_for_user(
            user["id"], source="sso", binding=(claims["iss"], claims["sub"]), commit=False
        )
        c.execute(
            "update sso_login_states set status='consumed',consumed_at=current_timestamp where state=?",
            (digest,),
        )
        updates = api.clear_login(handler.headers, c) + [
            api.cookie("hsp_session", session.token, 2592000),
            api.cookie("hsp_id_token_hint", hint, 2592000),
        ]
    return env("PUBLIC_ORIGIN") + dest, updates

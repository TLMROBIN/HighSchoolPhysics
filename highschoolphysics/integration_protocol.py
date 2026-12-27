"""Frozen v1 wire types, signed backend transport and public path grammar."""

import base64
import hashlib
import hmac
import http.client
import ipaddress
import json
import math
import os
import re
import secrets
import ssl
import time
import unicodedata
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit, parse_qsl, urlencode, quote

from jsonschema import Draft202012Validator, FormatChecker, validators

DEFS = json.loads(Path(__file__).with_name("data").joinpath("integration_v1.schema.json").read_bytes())[
    "$defs"
]
CODES = frozenset(DEFS["Code"]["enum"])
STATUS = {
    code: n
    for n, names in {
        400: "invalid_request state_invalid",
        413: "too_large",
        415: "unsupported_media",
        422: "invalid_field",
        401: "login_required sso_expired bad_signature clock_skew nonce_replayed campus_session_invalidated",
        403: "forbidden origin_denied identity_unbound subject_denied service_denied",
        404: "not_found disabled",
        409: "identity_mismatch idempotency_conflict invalid_transition version_changed handoff_used",
        410: "handoff_expired flow_expired resource_withdrawn",
        429: "rate_limited",
        500: "internal_error",
        502: "upstream_error",
        503: "unavailable",
        504: "upstream_timeout",
    }.items()
    for code in names.split()
}


class Error(Exception):
    def __init__(self, code="invalid_field", resume=None):
        super().__init__(code)
        self.code, self.status = code, STATUS[code]
        self.data = dict(
            error=code,
            resume=resume,
            message={
                "login_required": "请确认本人身份继续。",
                "campus_session_invalidated": "请从学校中控重新打开",
                "identity_mismatch": "请确认本人身份继续。",
                "handoff_expired": "链接已过期，请回原页重新打开。",
                "resource_withdrawn": "这道题暂不可用。",
                "version_changed": "题目已更新，请重新选择。",
                "invalid_transition": "当前状态下不能进行此操作。",
                "identity_unbound": "请先从学校中控打开一次目标应用完成首次确认，之后即可免登互通",
                "upstream_timeout": "连接超时，请重试。",
                "unavailable": "服务暂不可用，请稍后重试。",
            }.get(code, "暂时无法继续，请返回原页。"),
        )


def require(ok, code="invalid_field"):
    if not ok:
        raise Error(code)


def ms():
    return time.time_ns() // 1000000


def sha(b):
    return hashlib.sha256(b.encode() if isinstance(b, str) else b).hexdigest()


def jcs(x):
    # All HSP signed, hashed and stored objects have ASCII field names and integer numbers.
    return json.dumps(x, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))


def parse(raw):
    def obj(pairs):
        d = dict(pairs)
        require(len(d) == len(pairs), "invalid_request")
        return d

    try:
        x = json.loads(
            raw.decode("utf8") if isinstance(raw, bytes) else raw,
            object_pairs_hook=obj,
            parse_constant=lambda _: require(False, "invalid_request"),
        )
        clean(x)
        return x
    except (ValueError, TypeError, OverflowError, RecursionError):
        raise Error("invalid_request") from None


def clean(x):
    if isinstance(x, str):
        require(
            unicodedata.is_normalized("NFC", x)
            and not re.search(r"[\x00-\x09\x0b-\x1f\x7f-\x9f\ud800-\udfff]", x)
        )
    elif isinstance(x, dict):
        for k, v in x.items():
            clean(k)
            clean(v)
    elif isinstance(x, list):
        for v in x:
            clean(v)
    elif type(x) is int:
        require(abs(x) < 2**53)
    elif isinstance(x, float):
        require(math.isfinite(x))


Strict = validators.extend(
    Draft202012Validator,
    type_checker=Draft202012Validator.TYPE_CHECKER.redefine("integer", lambda _, x: type(x) is int),
)


@lru_cache(None)
def validator(kind):
    return Strict({"$defs": DEFS, "$ref": "#/$defs/" + kind}, format_checker=FormatChecker())


def validate(kind, x):
    clean(x)
    require(validator(kind).is_valid(x))

    def walk(v, key=""):
        if isinstance(v, dict):
            for k, item in v.items():
                if k in ("v", "version", "page_size") and type(item) in (float, bool):
                    raise Error()
                if k in ("path", "target_path", "return_to") and isinstance(item, str):
                    path(item, k == "return_to")
                walk(item, k)
        elif isinstance(v, list):
            for item in v:
                walk(item, key)
        elif isinstance(v, str):
            if key == "version" and v.startswith("q:"):
                require(int(v[2:]) < 2**53)
            if key == "preview":
                require(len(v) <= 1200 and not re.search(r"[\n\u2028\u2029]", v))
            if "\n" in v:
                require(
                    key.endswith(("_md", "_html"))
                    or key
                    in (
                        "child_key",
                        "answer",
                        "markdown",
                        "index_text",
                        "child_label",
                        "summary",
                        "student_answer",
                        "option_explanation",
                        "likely_misconception",
                    )
                )

    walk(x)
    if kind == "Create":
        require(x["nav_id"] == x["request_id"])
        require(x["proof_hash"] is None or x["proof_expires_ms"] == x["issued_ms"] + 120000)
        ref = x["source"]
        p = path(x["return_to"], True)
        if ref["kind"] == "chat":
            require(p.get("c") == str(ref["conversation_id"]))
        elif ref["kind"] == "animation":
            require(x["return_to"].split("#")[0] == "/edusimu/animations/" + str(ref["animation_id"]))
        else:
            require(x["return_to"].split("?")[0].split("#")[0] == "/physics/app")
        if x["context"]:
            field = "animation_id" if ref["kind"] == "animation" else "question_id"
            require(x["context"][field] == ref[field])
    if kind == "Consume":
        require(x["nav_id"] == x["consume_id"])
    if kind == "Opaque":
        decode(x)
    return x


def path(value, returning=False):
    require(len(value.encode()) <= 1536 and not re.search(r"//|\\|\s|[\x00-\x1f]", value))
    try:
        u = urlsplit(value)
        pairs = parse_qsl(u.query, keep_blank_values=True, strict_parsing=True, errors="strict") if u.query else []
    except ValueError:
        raise Error() from None
    d = dict(pairs)
    require(len(d) == len(pairs) and not u.scheme and not u.netloc)
    require(not u.fragment or re.fullmatch(r"msg-[1-9][0-9]{0,15}|q-[A-Za-z0-9_-]{1,128}", u.fragment))
    if u.fragment.startswith("msg-"):
        require(int(u.fragment[4:]) < 2**53)
    require(
        value
        == u.path
        + ("?" + urlencode(pairs, quote_via=quote) if pairs else "")
        + ("#" + u.fragment if u.fragment else "")
    )

    def positive(s):
        return re.fullmatch("[1-9][0-9]{0,15}", s) and int(s) < 2**53

    if u.path == "/studyagent/student":
        require((not returning and not d) or (set(d) == {"c"} and positive(d["c"])))
    elif u.path.startswith("/edusimu/animations/"):
        require(not d and positive(u.path[len("/edusimu/animations/") :]))
    else:
        require(u.path == "/physics/app")
        if not d:
            return d
        key, v = pairs[0]
        rest = dict(pairs[1:])
        if key == "module":
            require(v in ("home", "today", "wrong", "history", "bank", "drill"))
            require(not rest or v in ("wrong", "bank", "drill"))
            require("search" not in rest)
            for k in ("page", "page_size"):
                if k in rest:
                    require(positive(rest[k]))
                    rest[k] = int(rest[k])
            validate("NavFilters", rest)
        else:
            require(
                key in ("trial", "practice", "start_question") and not (key == "start_question" and returning)
            )
            validate("Id", v)
            require(not rest or (key != "start_question" and rest.pop("back", "today") == "today"))
            if rest:
                require(key == "practice" and set(rest) == {"queue"})
                ids = rest["queue"].split(",")
                require(len(set(ids)) == len(ids) <= 30)
                for i in ids:
                    validate("Id", i)
    return d


def env(k):
    return os.environ.get("INTEGRATION_" + k, "")


def flag(k):
    return env(k) == "1"


def origin(s, internal=False):
    try:
        u = urlsplit(s)
        require(
            u.scheme in ("http", "https")
            and u.hostname
            and s == u.scheme + "://" + u.hostname + (":" + str(u.port) if u.port else ""),
            "disabled",
        )
        require(re.fullmatch(r"[a-z0-9.-]+", u.hostname), "disabled")
        if internal and u.scheme == "http":
            ip = ipaddress.IPv4Address(u.hostname)
            require(
                u.port
                and flag("ALLOW_INTRANET_HTTP")
                and s in env("HTTP_ORIGINS").split(",")
                and any(
                    ip in ipaddress.ip_network(n)
                    for n in ("127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
                ),
                "disabled",
            )
        return u
    except ValueError:
        raise Error("disabled") from None


def opaque(b=None):
    return base64.urlsafe_b64encode(b if b is not None else secrets.token_bytes(32)).rstrip(b"=").decode()


def decode(s):
    require(re.fullmatch(DEFS["Opaque"]["pattern"], s))
    b = base64.urlsafe_b64decode(s + "=")
    require(len(b) == 32 and opaque(b) == s)
    return b


def key(peer=""):
    name = {"studyagent": "HSP_STUDYAGENT_KEY", "edusimu": "HSP_EDUSIMU_KEY", "": "LOCAL_KEY"}.get(peer)
    require(name, "service_denied")
    s = env(name)
    require(
        s and all(s != env(n) for n in ("HSP_STUDYAGENT_KEY", "HSP_EDUSIMU_KEY", "LOCAL_KEY") if n != name),
        "disabled",
    )
    return decode(s)


def prf(secret, label, *fields):
    return opaque(hmac.digest(secret, jcs([label, *fields]).encode(), "sha256"))


def signature(secret, src, dst, stamp, nonce, route, body, status=None, request=None):
    directional = hmac.digest(secret, f"v1/{src}/{dst}".encode(), "sha256")
    lines = [src, dst, str(stamp), nonce]
    lines += ["RESPONSE", route, str(status), sha(request)] if status else ["POST", route, ""]
    return hmac.digest(directional, "\n".join(lines + [sha(body)]).encode(), "sha256").hex()


def headers(peer, nonce, route, body, status=None, request=None):
    stamp = str(ms() // 1000)
    values = [
        "hsp",
        peer,
        stamp,
        nonce,
        signature(key(peer), "hsp", peer, stamp, nonce, route, body, status, request),
    ]
    return {"X-Integration-" + k: v for k, v in zip(("From", "To", "Time", "Nonce", "Signature"), values)}


def single(h, name, code="bad_signature"):
    rows = h.get_all(name, [])
    require(len(rows) == 1, code)
    return rows[0]


def verify(h, route, body, status=None, request=None, expected=None):
    peer, dst, stamp, nonce, mac = [
        single(h, "X-Integration-" + k) for k in ("From", "To", "Time", "Nonce", "Signature")
    ]
    require(
        peer in ("studyagent", "edusimu")
        and dst == "hsp"
        and re.fullmatch("[0-9]{1,12}", stamp)
        and re.fullmatch(DEFS["Opaque"]["pattern"], nonce)
        and re.fullmatch("[a-f0-9]{64}", mac),
        "bad_signature",
    )
    try:
        decode(nonce)
    except Error:
        raise Error("bad_signature") from None
    require(not expected or expected == (peer, nonce), "bad_signature")
    require(abs(ms() // 1000 - int(stamp)) <= 60, "clock_skew")
    require(
        hmac.compare_digest(mac, signature(key(peer), peer, dst, stamp, nonce, route, body, status, request)),
        "bad_signature",
    )
    return peer, nonce


def register_nonce(c, peer, nonce):
    now = ms()
    with c:
        c.execute("begin immediate")
        c.execute("delete from integration_nonce where expires_ms<=?", (now,))
        require(
            c.execute(
                "insert or ignore into integration_nonce values(?,?,?)", (peer, nonce, now + 121000)
            ).rowcount,
            "nonce_replayed",
        )


def call(peer, route, payload, result_type):
    u = origin(env(peer.upper() + "_BASE_URL"), True)
    route = "/api/internal/v1/" + route
    data = jcs(payload).encode()
    require(len(data) <= (8 * 1024**2 if route.endswith("/handoffs") else 65536), "too_large")
    nonce = opaque()
    h = headers(peer, nonce, route, data)
    h["Content-Type"] = "application/json"
    ca = env("CA_FILE")
    require(not ca or os.path.isabs(ca), "disabled")
    conn = None
    try:
        if u.scheme == "https":
            conn = http.client.HTTPSConnection(
                u.hostname, u.port, timeout=0.8, context=ssl.create_default_context(cafile=ca or None)
            )
        else:
            conn = http.client.HTTPConnection(u.hostname, u.port, timeout=0.8)
        conn.connect()
        conn.sock.settimeout(1.5)
        conn.request("POST", route, data, h)
        r = conn.getresponse()
        raw = r.read(65537)
        require(
            len(raw) <= 65536
            and r.getheader("Content-Encoding", "identity") == "identity"
            and single(r.headers, "Content-Type").split(";")[0] == "application/json"
        )
        verify(r.headers, route, raw, r.status, data, (peer, nonce))
        result = validate(result_type if r.status == 200 else "Error", parse(raw))
    except TimeoutError:
        raise Error("upstream_timeout") from None
    except (OSError, http.client.HTTPException, Error):
        raise Error("upstream_error") from None
    finally:
        if conn:
            conn.close()
    if r.status != 200:
        require(STATUS[result["error"]] == r.status, "upstream_error")
        raise Error(result["error"])
    return result

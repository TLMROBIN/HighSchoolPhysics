"""Start only a disposable, loopback HSP server for joint acceptance."""

import os
from pathlib import Path
import tempfile
from urllib.parse import urlsplit

from highschoolphysics import db, integration_protocol as wire, server
from highschoolphysics.repository import PhysicsRepository
from tests.test_self_practice import question


def loopback(url):
    u = urlsplit(url)
    if (
        u.scheme not in ("http", "https")
        or u.hostname != "127.0.0.1"
        or not u.port
        or u.username
        or u.password
        or u.query
        or u.fragment
    ):
        raise SystemExit("Wave 4 只允许明确指定 127.0.0.1 和端口")
    return url


def prepare():
    # Always allocate a new directory, never accept an existing database or config path.
    parent = os.getenv("HSP_WAVE4_DATA_DIR")
    root = Path(tempfile.mkdtemp(prefix="hsp-wave4-", dir=parent)).resolve()
    db_path = root / "synthetic.sqlite3"
    os.environ.update(
        HSP_DOCUMENT_ROOT=str(root / "documents"),
        HSP_CAMPUS_SSO_CONFIG_FILE=str(root / "campus.json"),
        INTEGRATION_IDENTITY_FILE=str(root / "identities.json"),
        INTEGRATION_SCHOOL_ID="school-demo",
    )
    os.environ.setdefault("HSP_SELF_PRACTICE_ENABLED", "1")
    os.environ.setdefault("INTEGRATION_USER_KEYS", "*")
    os.environ.setdefault("INTEGRATION_PUBLIC_ORIGIN", "http://127.0.0.1:18080")
    os.environ.setdefault("INTEGRATION_LOCAL_KEY", wire.opaque())
    loopback(wire.env("PUBLIC_ORIGIN"))
    for name in ("STUDYAGENT_BASE_URL", "EDUSIMU_BASE_URL"):
        if wire.env(name):
            wire.origin(loopback(wire.env(name)), True)
    issuer = loopback(os.getenv("HSP_WAVE4_ISSUER", "http://127.0.0.1:18088/auth/realms/school")).rstrip("/")
    campus = loopback(os.getenv("HSP_WAVE4_TOKEN_URL", "https://127.0.0.1:18443/getTokenInfo"))
    if not campus.startswith("https://"):
        raise SystemExit("中控模拟入口必须使用本机受信 HTTPS")
    identity = dict(
        version=1,
        school_id="school-demo",
        issuer=issuer,
        rows=[
            dict(
                expected_user_key="00000000-0000-4000-8000-000000000008",
                expected_subject="s1",
                oidc_username=None,
                campus_school_id="school1",
                campus_external_id="ext1",
                local_user_id="stu-1001",
            )
        ],
    )
    profile = dict(
        school_id="school1",
        project_id="highschoolphysics",
        token_url=campus,
        roster={"student": {"1001": dict(number="1001", role="student", name="张明")}},
    )
    for name, data in (("campus", profile), ("identities", wire.validate("IdentityFile", identity))):
        dest = root / (name + ".json")
        dest.touch(mode=0o600, exist_ok=False)
        dest.write_text(wire.jcs(data), encoding="utf-8")
    server.ensure_database(db_path, demo_mode=True)
    conn = db.connect(db_path)
    try:
        repo = PhysicsRepository(conn)
        endpoint = issuer + "/protocol/openid-connect"
        repo.save_oidc_provider_config(
            "user-admin",
            "Wave 4",
            issuer,
            "highschoolphysics",
            "",
            endpoint + "/auth",
            endpoint + "/token",
            endpoint + "/userinfo",
            enabled=True,
        )
        conn.execute(
            """insert into identity_accounts(id,user_id,provider,issuer,subject,status)
             values('wave4','stu-1001','oidc',?,'s1','active')""",
            (issuer,),
        )
        conn.execute("""insert into campus_accounts(school_id,external_id,number,user_id)
            values('school1','ext1','1001','stu-1001')""")
        conn.commit()
        qid = question(repo, stem="合成联调样例")
        print("Wave 4 local directory", root, "question_id", qid, "version q:1", flush=True)
    finally:
        conn.close()
    return db_path


if __name__ == "__main__":
    server.run(
        host="127.0.0.1", port=int(os.getenv("HSP_WAVE4_PORT", "18765")), db_path=prepare(), demo_mode=False
    )

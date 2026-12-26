"""Synthetic, loopback-only browser smoke. Run as python3 -m scripts.verify_hsp_practice_browser."""

from pathlib import Path
import tempfile
import os
from unittest.mock import patch
from playwright.sync_api import sync_playwright
from highschoolphysics import learning, db
from highschoolphysics.repository import PhysicsRepository
from tests.http_support import LivePhysicsServer
from tests.test_self_practice import question, CODE


def run(server, host):
    errors = []
    with db.connect(server.db_path) as c:
        learning.migrate(c)
        repo = PhysicsRepository(c)
        q = question(repo)
        other = question(repo, "solution", "合成参考答案", False, "合成主观题")
    c.close()
    status, session, _ = server.login("stu_1001", "student123")
    assert status == 303
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        ctx = browser.new_context(viewport=dict(width=1920, height=1130), has_touch=True)
        ctx.add_cookies([dict(name="hsp_session", value=session.split("=", 1)[1], url=host)])

        # Only model the /physics prefix rewrite. Never access external hosts.
        def proxy(route, request):
            if not request.url.startswith(host + "/physics/"):
                errors.append("Unexpected request " + request.url.split("?")[0])
                return route.abort()
            route.continue_(
                url=request.url.replace(host + "/physics/", host + "/", 1),
                headers={**request.all_headers(), "x-forwarded-prefix": "/physics"},
            )

        ctx.route("**/*", proxy)
        page = ctx.new_page()
        page.set_default_timeout(4500)
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on(
            "response",
            lambda r: errors.append(str(r.status) + " " + r.url.split("?")[0]) if r.status >= 400 else None,
        )
        app = host + "/physics/app"
        drill = page.locator("[data-drill]")

        def inspect():
            rects = drill.locator("select,button,input,label,textarea").evaluate_all(
                "els=>els.map(e=>[e.tagName,e.offsetWidth,e.offsetHeight])"
            )
            assert rects and all(min(w, h) >= 44 for _, w, h in rects), rects
            assert page.evaluate("document.documentElement.scrollWidth<=1920")
            print("Touch areas", rects)

        try:
            page.goto(app + "?module=drill")
            drill.locator("select").first.select_option(CODE)
            inspect()
            drill.get_by_text("开始练习").tap()
            drill.locator("input[value=A]").wait_for()
            inspect()
            assert "参考答案" not in drill.inner_text()
            drill.locator("input[value=A]").tap()
            drill.get_by_text("提交答案").tap()
            drill.get_by_text("已加入错题本").wait_for()
            inspect()
            url = page.url
            assert url.startswith(app + "?trial=")
            page.reload()
            drill.get_by_text("参考答案", exact=True).wait_for()
            page.goto(app + "?start_question=" + q)
            drill.get_by_text("参考答案", exact=True).wait_for()
            assert page.url == url
            page.goto(app + "?start_question=" + other)
            drill.locator("textarea").wait_for()
            inspect()
            assert "合成参考答案" not in page.content()
            drill.get_by_text("查看参考答案和评分标准").tap()
            drill.get_by_text("本题未收录评分标准").wait_for()
            drill.get_by_text("已掌握，下一题").tap()
            drill.locator("select").first.wait_for()
            with db.connect(server.db_path) as c:
                assert c.execute("select count(*) from student_personal_wrongs").fetchone()[0] == 1
                assert (
                    c.execute(
                        "select count(*) from student_bank_trials where source='self' and submitted_at is not null"
                    ).fetchone()[0]
                    == 2
                )
            c.close()
            handoff(server, host, ctx, page, q)
            assert not errors, errors
            print("Browser", browser.version, "1920x1130", "OK")
        except Exception:
            print(errors, page.locator("body").inner_text()[:600])
            raise
        finally:
            ctx.close()
            browser.close()


def handoff(server, host, ctx, page, q):
    # Exercise a real HTTP consumption with an old student cookie and a synthetic campus proof.
    from urllib.parse import quote
    from highschoolphysics import (
        integration as api,
        integration_identity as identity,
        integration_protocol as wire,
    )
    from tests.test_integration_v1 import ENV, DATA, VECTOR, ISSUER, SCHOOL

    env = dict(ENV, INTEGRATION_PUBLIC_ORIGIN=host)

    def upstream(peer, endpoint, payload, schema):
        assert peer == "edusimu" and endpoint == "animations/search"
        return dict(DATA)["Animations"]

    with (
        patch.dict(os.environ, env),
        patch.object(identity, "scid", return_value="school1"),
        patch.object(wire, "call", side_effect=upstream),
    ):
        now = wire.ms()
        epoch, proof = wire.opaque(), wire.opaque()
        p = dict(
            VECTOR,
            issued_ms=now,
            proof_expires_ms=now + 120000,
            epoch_hash=wire.sha(epoch),
            proof_hash=wire.sha(proof),
            identity=dict(VECTOR["identity"], school_id=SCHOOL),
            target=dict(app="hsp", question_id=q, version="q:1"),
        )
        with db.connect(server.db_path) as c:
            repo = PhysicsRepository(c)
            repo.save_oidc_provider_config(
                "user-admin",
                "test",
                ISSUER,
                "highschoolphysics",
                "",
                ISSUER + "/authorize",
                ISSUER + "/token",
                enabled=True,
            )
            c.execute(
                "insert into identity_accounts(id,user_id,provider,issuer,subject,status) values('binding','stu-1001','oidc',?,'s1','active')",
                (ISSUER,),
            )
            c.execute(
                "insert into campus_accounts(school_id,external_id,number,user_id) values('school1','ext1','1001','stu-1001')"
            )
            token = api.create(repo, "edusimu", p, wire.jcs(p).encode())["handoff_id"]
        c.close()
        status, old, _ = server.login("stu_1002", "student123")
        assert status == 303
        nav = p["nav_id"]
        ctx.add_cookies(
            [
                dict(name=k, value=v, url=host, httpOnly=True)
                for k, v in [
                    ("hsp_session", old.split("=", 1)[1]),
                    (api.EPOCH, epoch),
                    (api.PROOF + nav, proof),
                ]
            ]
        )
        path = (
            "/physics/app?start_question="
            + q
            + "&handoff_id="
            + token
            + "&nav_id="
            + nav
            + "&return_to="
            + quote(p["return_to"], safe="")
        )
        page.goto(host + path)
        page.locator(".campus-return").wait_for()
        assert page.locator(".campus-return").get_attribute("href") == "/edusimu/animations/9?back_id=" + nav
        assert page.locator(".campus-return").bounding_box()["height"] >= 44
        page.get_by_text("问这道题", exact=True).first.wait_for()
        page.get_by_text("相关动画（1）", exact=True).first.wait_for()
        assert "handoff_id" not in page.url and "&nav_id=" + nav in page.url
        assert not any(c["name"] == api.PROOF + nav for c in ctx.cookies())
        page.reload()
        page.locator(".campus-return").wait_for()
        assert "张明" in page.locator("body").inner_text()
        print("Campus proof switch, clean URL, recovery, return link and local mock animation OK")


def main():
    with tempfile.TemporaryDirectory() as tmp, LivePhysicsServer(Path(tmp) / "synthetic.sqlite3") as server:
        host = "http://%s:%d" % server.address
        with patch.dict(
            os.environ,
            dict(
                INTEGRATION_PUBLIC_ORIGIN=host,
                INTEGRATION_USER_KEYS="*",
                INTEGRATION_ENABLED="0",
                HSP_SELF_PRACTICE_ENABLED="1",
                INTEGRATION_SCHOOL_ID="school-demo",
                HSP_DOCUMENT_ROOT=str(Path(tmp) / "documents"),
            ),
        ):
            run(server, host)


if __name__ == "__main__":
    main()

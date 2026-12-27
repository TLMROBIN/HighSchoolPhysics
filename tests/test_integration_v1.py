import json
import http.client
import os
import subprocess
import tempfile
import unittest
import uuid
from datetime import datetime, timezone
from contextlib import closing
from email.message import Message
from http.cookies import SimpleCookie
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote, urlsplit, parse_qs

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from jsonschema import Draft202012Validator

from highschoolphysics import (
    integration as api,
    integration_protocol as wire,
    integration_resources as resources,
    integration_receipts as receipts,
    integration_identity as identity,
    integration_flow as flow,
    self_practice as sp,
    db,
    learning,
    sso,
)
from highschoolphysics.auth import AuthService
from highschoolphysics.html_prefix import prefix
from highschoolphysics.repository import PhysicsRepository
from tests.http_support import LivePhysicsServer
from tests.test_self_practice import question, SCHOOL, CODE, TEACHER, req

FIX = Path(__file__).with_name("fixtures")
EXAMPLES = (FIX / "integration_v1.json").read_bytes()
DATA = wire.parse(EXAMPLES)
VECTOR = DATA[0][1]
ISSUER = "https://id.example.test/r"
HOST = "http://127.0.0.1:18080"
HANDOFF = "/api/internal/v1/handoffs"


def secret(n):
    return bytes([n]) * 32


def signed(raw, nonce, stamp, path=HANDOFF, status=None, request=None):
    signature = wire.signature(secret(4), "edusimu", "hsp", stamp, nonce, path, raw, status, request)
    headers = Message()
    for k, v in zip(
        ("From", "To", "Time", "Nonce", "Signature"), ("edusimu", "hsp", str(stamp), nonce, signature)
    ):
        headers["X-Integration-" + k] = v
    return headers


ENV = dict(
    INTEGRATION_SCHOOL_ID=SCHOOL,
    INTEGRATION_USER_KEYS="*",
    INTEGRATION_PUBLIC_ORIGIN=HOST,
    INTEGRATION_IDENTITY_FILE="",
    HSP_SELF_PRACTICE_ENABLED="1",
    INTEGRATION_ENABLED="1",
    INTEGRATION_RECEIPTS_ENABLED="1",
    INTEGRATION_RECOMMENDATIONS_ENABLED="1",
    INTEGRATION_HANDOFF_ENABLED="1",
    INTEGRATION_CAMPUS_BRIDGE_ENABLED="1",
    INTEGRATION_LOCAL_KEY=wire.opaque(secret(3)),
    INTEGRATION_HSP_EDUSIMU_KEY=wire.opaque(secret(4)),
    INTEGRATION_HSP_STUDYAGENT_KEY=wire.opaque(secret(5)),
    INTEGRATION_ALLOW_INTRANET_HTTP="1",
    INTEGRATION_HTTP_ORIGINS="http://127.0.0.1:18000,http://127.0.0.1:18002",
    INTEGRATION_STUDYAGENT_BASE_URL="http://127.0.0.1:18002",
    INTEGRATION_EDUSIMU_BASE_URL="http://127.0.0.1:18000",
)


class Contract(unittest.TestCase):
    def test_navigation_contract(self):
        subprocess.run(["node", str(Path(__file__).with_name("campus_navigation_contract.js"))],
                       check=True, timeout=15)

    @patch.dict(os.environ, ENV)
    def test_flags_are_binary(self):
        self.assertTrue(identity.active())
        for key in ("INTEGRATION_ENABLED", "INTEGRATION_RECEIPTS_ENABLED",
                    "INTEGRATION_RECOMMENDATIONS_ENABLED", "INTEGRATION_HANDOFF_ENABLED",
                    "INTEGRATION_CAMPUS_BRIDGE_ENABLED", "INTEGRATION_ALLOW_INTRANET_HTTP",
                    "HSP_SELF_PRACTICE_ENABLED"):
            for value in ("", "2", "true", " 1", "0\n"):
                with self.subTest(key=key, value=value), patch.dict(os.environ, {key: value}):
                    self.assertFalse(identity.active())
            with patch.dict(os.environ, {key: "0"}):
                self.assertEqual(key != "INTEGRATION_ENABLED", identity.active())

    def test_single_line_preview_limits(self):
        self.assertEqual("甲 [含图] 乙 丙", resources.preview("甲\r\n![图 1](asset:abc)\t 乙\x00\x7f\x9f 丙"))
        self.assertEqual("甲" * 600 + " " + "乙" * 599, resources.preview("甲" * 800, "乙" * 800))
        self.assertEqual("甲" * 1200, resources.preview("甲" * 1201))
        for bad in ("\n", "\r", "\t", "\x1f", "\x7f", "\x80", "\u2028", "字" * 1201):
            with self.subTest(bad=bad[:1]), self.assertRaises(wire.Error):
                wire.validate("QCard", dict(dict(DATA)["Questions"]["questions"][0], preview="甲" + bad))

    def test_hashes_58_round_trips_and_closed_objects(self):
        raw = (FIX / "integration_v1.schema.json").read_bytes()
        self.assertEqual("6689145cd340f6debec130066a50f114677cf6b96bbabee1674dac88fd00a4f4", wire.sha(raw))
        self.assertEqual(
            "6ff5f7cc975004c944318e6d68b75172c09de729593aa0fae891100fc52c6b20", wire.sha(EXAMPLES)
        )
        self.assertEqual(
            raw, Path(sp.__file__).with_name("data").joinpath("integration_v1.schema.json").read_bytes()
        )
        Draft202012Validator.check_schema(json.loads(raw))
        self.assertEqual(58, len(DATA))
        self.assertEqual(wire.CODES, {r["stable_code"] for r in sp.MANIFEST})
        self.assertEqual(158, len(wire.CODES))
        for kind, p in DATA:
            with self.subTest(kind=kind):
                wire.validate(kind, p)
                self.assertEqual(p, wire.parse(wire.jcs(p)))
                with self.assertRaises(wire.Error):
                    wire.validate(kind, dict(p, unexpected_field=True))
                for k in p:
                    if (
                        k
                        in ("parent_id", "parameters", "again", "version", "limit", "skip_trial_id", "answer")
                        or kind == "ParameterSchema"
                    ):
                        continue
                    with self.assertRaises(wire.Error, msg=kind + "." + k):
                        wire.validate(kind, {a: v for a, v in p.items() if a != k})

    def test_invalid_variants(self):
        for raw in [
            b'{"v":1,"v":1}',
            b'{"x":[1,NaN]}',
            b'{"a":1e999}',
            b'"\xff"',
            b'"\x03"',
            b'"\\ud800"',
            b"9007199254740992",
        ]:
            with self.assertRaises(wire.Error):
                wire.parse(raw)
        for k, v in [
            ("Int", True),
            ("Int", 1.0),
            ("Id", "x\n"),
            ("Code", "K.PEP2019.R1.C00"),
            ("Opaque", "A" * 42 + "B"),
            ("Create", dict(VECTOR, epoch_hash=None)),
            ("Create", dict(VECTOR, identity=dict(VECTOR["identity"], integration_auth="oidc"))),
            ("Create", dict(VECTOR, nav_id=str(uuid.uuid4()))),
            ("Create", dict(VECTOR, target=dict(VECTOR["target"], version="anim:" + "a" * 64))),
            ("Identity", dict(VECTOR["identity"], campus_external_id="")),
            ("Receipt", dict(dict(DATA)["Receipt"], day="2027-02-29")),
            ("Context", {"context": DATA[3][1]["context"]}),
            ("Resume", dict(dict(DATA)["Resume"], nav_id=VECTOR["nav_id"], back_id=VECTOR["nav_id"])),
        ]:
            with self.assertRaises(wire.Error, msg=k):
                wire.validate(k, v)

    @patch.dict(os.environ, ENV)
    def test_frozen_bytes(self):
        raw = wire.jcs(VECTOR).encode()
        digest = wire.sha(raw)
        self.assertEqual("684817f01bb4450585b7c8b1fa67fc0c1b91c6389a5eae02ec76857ce78ecb4d", digest)
        nonce = wire.opaque(secret(0))
        stamp = 1800000000
        self.assertEqual(
            "27bd6c679d97927819bba71046d2df1a9f8082b759ae82f62b4ec2b20b05b433",
            wire.signature(secret(4), "edusimu", "hsp", stamp, nonce, HANDOFF, raw),
        )
        ticket = api.ticket(dict(VECTOR, body_hash=digest))
        self.assertEqual("b32c7c98deb30cddc7765e0ba96855121fa6157e99d4d1be676c17ae959e04c0", wire.sha(ticket))
        created = dict(DATA)["Created"]
        self.assertEqual(created["handoff_id"], ticket)
        self.assertEqual(
            "5863051753bf94754f1671d183db8a1666e08e42a5ca29fff5903b7f0501210e",
            wire.signature(
                secret(4), "hsp", "edusimu", stamp, nonce, HANDOFF, wire.jcs(created).encode(), 200, raw
            ),
        )
        self.assertEqual(wire.sha(wire.opaque(secret(1))), VECTOR["epoch_hash"])
        self.assertEqual(
            VECTOR["proof_hash"],
            wire.sha(
                wire.prf(
                    secret(2),
                    "proof-v1",
                    "edusimu",
                    "hsp",
                    VECTOR["nav_id"],
                    VECTOR["issued_ms"],
                    VECTOR["epoch_hash"],
                )
            ),
        )

    @patch.dict(os.environ, ENV)
    def test_signature_response_duplicate_and_time(self):
        nonce = wire.opaque()
        stamp = wire.ms() // 1000
        h = signed(b"{}", nonce, stamp)
        self.assertEqual(("edusimu", nonce), wire.verify(h, HANDOFF, b"{}"))
        for bad, raw in [
            (h, b"{} "),
            (signed(b"{}", nonce, stamp - 61), b"{}"),
            (signed(b"{}", nonce, stamp, path="/other"), b"{}"),
        ]:
            with self.assertRaises(wire.Error):
                wire.verify(bad, HANDOFF, raw)
        h["X-Integration-Time"] = str(stamp)
        with self.assertRaises(wire.Error):
            wire.verify(h, HANDOFF, b"{}")
        response = signed(b"{}", nonce, stamp, status=200, request=b"request")
        wire.verify(response, HANDOFF, b"{}", 200, b"request", ("edusimu", nonce))
        for args in [
            (201, b"request", ("edusimu", nonce)),
            (200, b"request ", ("edusimu", nonce)),
            (200, b"request", ("studyagent", nonce)),
        ]:
            with self.assertRaises(wire.Error):
                wire.verify(response, HANDOFF, b"{}", *args)

    def test_byte_preserving_html_parser(self):
        raw = """<body><a href='/app?a=1&amp;b=2#q-A' data-src="/api/x"><form action = "/sso/confirm">
<img src=/assets/x><a href="/"><script>const s='href="/app"';</script><!-- href="/login" -->"""
        expected = (
            raw.replace("<body>", '<body data-base-path="/physics">')
            .replace("'/app?", "'/physics/app?")
            .replace('"/sso/', '"/physics/sso/')
            .replace("=/assets/", "=/physics/assets/")
            .replace('href="/"', 'href="/physics/"')
        )
        self.assertEqual(expected, prefix(raw, "/physics"))
        for url in (
            "/studyagent/student",
            "/edusimu/",
            "/platform/",
            "/auth/",
            "/physics/app",
            "//host/app",
            "https://host/app",
            "app?module=bank",
        ):
            markup = '<a href="' + url + '">'
            self.assertEqual(markup, prefix(markup, "/physics"))

    def test_empty_query_on_python_310(self):
        parse = wire.parse_qsl

        def strict(query, **kwargs):
            if not query and kwargs["strict_parsing"]:
                raise ValueError("bad query field")
            return parse(query, **kwargs)

        with patch.object(wire, "parse_qsl", side_effect=strict) as parser:
            for url in ("/edusimu/animations/232", "/physics/app"):
                self.assertEqual({}, wire.path(url, True))
                with self.assertRaises(wire.Error):
                    wire.path(url + "?", True)
            parser.assert_not_called()
            self.assertEqual({"module": "bank"}, wire.path("/physics/app?module=bank", True))
            parser.assert_called_once_with("module=bank", keep_blank_values=True, strict_parsing=True, errors="strict")

    @patch.dict(os.environ, ENV)
    def test_canonical_paths_origin_and_cookies(self):
        wire.path("/physics/app?practice=x&queue=a%2Cb&back=today#q-1")
        for value in (
            "/physics/app?trial=a&trial=b",
            "/physics/app?start_question=x",
            "/physics/app?practice=x&queue=a,b",
            "/physics/app?module=bank&search=foo",
            "/physics/app?module=wrong&url=x",
            "/studyagent/student",
            "//physics/app",
            "/physics/app?trial=%252e%252e",
            "/physics/app?trial=x#other",
            "/physics/app?trial=x&practice=y",
            "/physics/app?trial=%78",
        ):
            with self.assertRaises(wire.Error):
                wire.path(value, True)
        wire.origin("http://127.0.0.1:18000", True)
        for url in [
            "http://localhost:18000",
            "http://127.1:18000",
            "http://127.0.0.1:18000/",
            "http://0.0.0.0:8000",
            "http://169.254.1.1:8000",
            "http://example.test",
            "https://a@example.test",
        ]:
            with self.assertRaises(wire.Error):
                wire.origin(url, True)
        h = Message()
        h["Cookie"] = api.EPOCH + "=" + wire.opaque()
        h["Cookie"] = api.EPOCH + "=" + wire.opaque()
        with self.assertRaises(wire.Error):
            api.cookies(h)

    def test_signed_oidc_only(self):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
        claims = dict(sub="s1", iss=ISSUER, aud="highschoolphysics", nonce="n", exp=wire.ms() // 1000 + 120)
        cfg = dict(issuer=ISSUER, client_id=claims["aud"])

        def token(data):
            return jwt.encode(data, key, algorithm="RS256", headers={"kid": "one"})

        with patch.object(sso, "_read_json", return_value={"keys": [dict(jwk, kid="one")]}):
            self.assertEqual(claims, sso.verify_id_token(cfg, token(claims), "n"))
            for changes in (
                dict(iss="different"),
                dict(aud="other"),
                dict(exp=0),
                dict(sub=""),
                dict(nonce="wrong"),
                dict(azp="other"),
            ):
                with self.assertRaises(sso.OidcExchangeError):
                    sso.verify_id_token(cfg, token(dict(claims, **changes)), "n")
            with self.assertRaises(sso.OidcExchangeError):
                sso.verify_id_token(cfg, token(claims)[:-8] + "aaaaaaaa", "n")


class Search(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "search.sqlite3"
        self.c = db.connect(self.path)
        self.addCleanup(self.c.close)
        db.initialize_database(self.c)
        db.seed_demo_data(self.c)
        learning.migrate(self.c)
        self.repo = PhysicsRepository(self.c)
        self.nodes = sp.nodes(self.c, SCHOOL)
        self.query = dict(school_id=SCHOOL, subject="physics", terms=[], codes=[CODE], candidates=[])

    def add(self, *codes, stem="合成题面", difficulty="medium"):
        qid = question(self.repo, tag=False, stem=stem)
        self.c.execute("update questions set difficulty=? where id=?", (difficulty, qid))
        self.repo.confirm_question_tags(TEACHER, qid, knowledge_node_ids=[self.nodes[k]["id"] for k in codes])
        return qid

    def search(self, **kw):
        peer = "studyagent" if kw.get("candidates") else "edusimu"
        return resources.search(self.repo, dict(self.query, **kw), peer)["questions"]

    def exam(self, qid):
        paper = self.repo.assemble_paper(TEACHER, "测评", "test", [dict(question_id=qid, points=4)])
        return self.repo.create_assessment_from_paper(
            TEACHER, paper["paper"]["id"], "class-physics-1", "测评", "", "高二", ""
        )["id"]

    def test_exact_fallback_and_candidate_order_and_scope(self):
        second, third, fourth = (CODE[:-1] + str(i) for i in (2, 3, 4))
        terms = ["质点参考系", "时间位移"]
        high = self.add(second, stem="质点参考系", difficulty="hard")
        low = self.add(second, difficulty="easy")
        secondary = self.add(CODE, second)
        same = self.add(CODE)
        both = self.add(third, stem="质点参考系 时间位移", difficulty="hard")
        tie = self.add(CODE)
        unrelated = self.add("K.PEP2019.R1.C02.S01", stem="质点参考系 时间位移")
        # Expected cards use the original full-tag projection and single-question embargo.
        codes = sp.tags(self.c, SCHOOL, self.nodes)
        cards = {i: resources.projection(sp.current(self.repo, SCHOOL, i), codes[i])["card"]
                 for i in (high, low, secondary, same, both, tie, unrelated)}
        with patch.object(resources, "projection", wraps=resources.projection) as project:
            result = self.search(codes=[second], terms=terms)
            self.assertEqual([cards[high], cards[low], cards[secondary]], result)
            self.assertCountEqual([high, low, secondary], [x.args[0]["question_id"] for x in project.call_args_list])
            project.reset_mock()
            self.assertFalse(self.search(codes=[fourth]))
            self.assertEqual([cards[i] for i in [secondary, *sorted((both, high))]],
                             self.search(codes=[fourth], terms=terms))
            self.assertNotIn(unrelated, [x.args[0]["question_id"] for x in project.call_args_list])
            project.reset_mock()
            candidates = [dict(resource_id=i, version="q:1") for i in (unrelated, low)]
            self.assertEqual([cards[unrelated], cards[low]], self.search(candidates=candidates))
            self.assertEqual([unrelated], [x.args[0]["question_id"] for x in project.call_args_list])
        # Exact rows exist in SQL but none survives content validation.
        self.c.executemany("update questions set stem='待补' where id=?", [(high,), (low,), (secondary,)])
        self.assertEqual([cards[i] for i in [both, *sorted((same, tie))]], self.search(codes=[second], terms=terms))

    def test_partial_term_hits_stop_after_three_eligible_groups(self):
        ids = sorted(self.add(CODE) for _ in range(8))
        with self.c:
            self.c.execute("update questions set stem='待补' where id=?", (ids[0],))
        with patch.object(resources, "projection", wraps=resources.projection) as project:
            result = self.search(terms=["质点参考系", "时间位移"])
            self.assertEqual(ids[1:4], [x["question_id"] for x in result])
            self.assertEqual(3, project.call_count)

    def test_hot_cache_rechecks_content_tags_nodes_and_embargo(self):
        qid = self.add(CODE)
        other = self.add(CODE[:-1] + "2")
        c = self.c
        with patch.object(resources, "projection", wraps=resources.projection) as project:
            hits = sp._protected_sets.cache_info().hits
            self.search()[0]["codes"].clear()
            self.assertEqual([CODE], self.search()[0]["codes"])
            self.assertEqual(1, project.call_count)
            self.assertGreater(sp._protected_sets.cache_info().hits, hits)
            c.execute("update questions set stem='改题' where id=?", (qid,))
            self.assertEqual("改题", self.search()[0]["preview"])
            c.execute("update question_tags set version=version+1 where question_id=?", (qid,))
            self.search()
            self.assertEqual(3, project.call_count)
            c.execute("update question_tags set tag_id=? where question_id=?", (self.nodes[CODE[:-1] + "2"]["id"], qid))
            self.assertFalse(self.search())
            c.execute("update question_tags set tag_id=? where question_id=?", (self.nodes[CODE]["id"], qid))
            c.execute("update knowledge_nodes set enabled=0 where stable_code=?", (CODE,))
            with self.assertRaises(wire.Error) as denied:
                self.search()
            self.assertEqual("subject_denied", denied.exception.code)
            c.execute("update knowledge_nodes set enabled=1 where stable_code=?", (CODE,))
            c.commit()
            self.assertTrue(self.search())
            exam = self.exam(qid)
            self.assertFalse(self.search())
            self.assertFalse(self.search(candidates=[dict(resource_id=qid, version="q:1")]))
            c.execute("update assessment_sessions set paper_id=null where id=?", (exam,))
            c.execute("update question_version_snapshots set question_id=?,stem=? where assessment_id=?", (other, "独立合成对照题", exam))
            self.assertTrue(self.search())
            c.execute("update question_version_snapshots set question_id=? where assessment_id=?", (qid, exam))
            self.assertFalse(self.search())
            c.execute("update assessment_sessions set grading_status='published',status='已发布' where id=?", (exam,))
            c.commit()
            self.assertTrue(self.search())
        writer = db.connect(self.path)
        self.addCleanup(writer.close)
        with writer:
            writer.execute("update assessment_sessions set grading_status='pending' where id=?", (exam,))
        self.assertFalse(self.search())

    def test_paper_only_seal_removes_warm_search_and_historical_feed_cards(self):
        qid = self.add(CODE, stem="同源合成题面")
        alias = self.add(CODE, stem="同源合成题面")
        unrelated = self.add(CODE, stem="独立合成对照题")
        c = self.c
        c.commit()
        self.assertCountEqual([qid, alias, unrelated], [card["question_id"] for card in self.search()])
        resources.scan(self.repo, SCHOOL)
        params = dict(school_id=SCHOOL, after=0)
        warm = resources.feed(self.repo, params)
        self.assertCountEqual([qid, alias, unrelated], [event["resource_id"] for event in warm["items"]])
        exam = self.exam(qid)
        c.execute("delete from question_version_snapshots where assessment_id=?", (exam,))
        c.commit()
        self.assertEqual([unrelated], [card["question_id"] for card in self.search()])
        self.assertFalse(self.search(candidates=[dict(resource_id=alias, version="q:1")]))
        page = resources.feed(self.repo, params)
        self.assertEqual(warm["next_after"], page["next_after"])
        self.assertEqual({qid, alias}, {event["resource_id"] for event in page["items"] if event["op"] == "delete"})
        self.assertNotIn("同源合成题面", wire.jcs(page))
        self.assertEqual(3, c.execute("select count(*) from integration_feed where school_id=?", (SCHOOL,)).fetchone()[0])
        resources.scan(self.repo, SCHOOL)
        self.assertEqual({"delete"}, {e["op"] for e in resources.feed(self.repo, dict(params, after=warm["next_after"]))["items"]})
        c.execute("update assessment_sessions set grading_status='published',status='已发布' where id=?", (exam,))
        c.commit()
        self.assertCountEqual([qid, alias, unrelated], [card["question_id"] for card in self.search()])

    def test_warm_feed_refreshes_current_tags_without_changing_event(self):
        second = CODE[:-1] + "2"
        qid = self.add(CODE, second)
        c = self.c
        c.commit()
        resources.scan(self.repo, SCHOOL)
        params = dict(school_id=SCHOOL, after=0)
        first = resources.feed(self.repo, params)
        self.assertEqual([CODE, second], first["items"][0]["card"]["codes"])
        stored = [tuple(row) for row in c.execute("select * from integration_feed where school_id=?", (SCHOOL,))]
        tag_id = self.nodes[CODE]["id"]
        c.execute("update question_tags set enabled=0 where question_id=? and tag_id=?", (qid, tag_id))
        c.commit()
        partial = resources.feed(self.repo, params)
        self.assertEqual([second], partial["items"][0]["card"]["codes"])
        self.assertNotIn(CODE, wire.jcs(partial))
        c.execute("update question_tags set enabled=0 where question_id=?", (qid,))
        c.commit()
        withdrawn = resources.feed(self.repo, params)
        self.assertEqual("delete", withdrawn["items"][0]["op"])
        self.assertIsNone(withdrawn["items"][0]["card"])
        c.execute("update question_tags set enabled=1 where question_id=?", (qid,))
        c.commit()
        self.assertEqual(first, resources.feed(self.repo, params))
        self.assertEqual(first["next_after"], partial["next_after"])
        self.assertEqual(first["next_after"], withdrawn["next_after"])
        self.assertEqual(stored, [tuple(row) for row in c.execute("select * from integration_feed where school_id=?", (SCHOOL,))])

    def test_concurrent_embargo_discards_projection(self):
        qid = self.add(CODE)
        exam = self.exam(qid)
        with self.c:
            self.c.execute("update assessment_sessions set grading_status='published',status='已发布' where id=?", (exam,))
        writer = db.connect(self.path)
        self.addCleanup(writer.close)
        project = resources.projection

        def withdraw(q, codes):
            with writer:
                writer.execute("update assessment_sessions set grading_status='pending' where id=?", (exam,))
            return project(q, codes)

        with patch.object(resources, "projection", side_effect=withdraw) as mocked:
            self.assertFalse(self.search())
            mocked.assert_called_once()

    def test_group_and_asset_rechecked_on_warm_cache(self):
        c = self.c
        ids = [self.add(CODE), self.add(CODE)]
        doc = dict(stem_md="题图 ![图](asset:fig)", children=[
            dict(key=k, stem_md="小问", kind="fill", answer_md="甲", answer_state="verified") for k in ("a", "b")
        ])
        c.execute("insert into question_content_groups(id,school_id,created_by) values('g',?,?)", (SCHOOL, TEACHER))
        c.execute("""insert into question_content_revisions(id,group_id,revision_no,document_json,
                  content_sha256,review_state,answer_state,created_by,change_reason)
                  values('rev1','g',1,?,?,'verified','missing',?,'test')""",
                  (wire.jcs(doc), wire.sha(wire.jcs(doc)), TEACHER))
        c.execute("update question_content_groups set current_revision_id='rev1' where id='g'")
        c.executemany("insert into question_content_bindings values(?,'g',?)", zip(ids, ("a", "b")))
        file = self.path.parent / "fig.png"
        file.write_bytes(b"synthetic")
        c.execute("""insert into document_assets(id,school_id,sha256,mime_type,byte_size,width_px,height_px,storage_key)
                     values('fig',?,?,'image/png',9,1,1,'fig.png')""", (SCHOOL, wire.sha(file.read_bytes())))
        c.execute("insert into content_asset_refs values('rev1','fig','stem_md')")
        c.commit()
        with patch.dict(os.environ, HSP_DOCUMENT_ROOT=str(file.parent)), \
                patch.object(resources, "projection", wraps=resources.projection) as project:
            self.assertEqual([min(ids)], [x["question_id"] for x in self.search()])
            self.assertTrue(self.search())
            self.assertEqual(2, project.call_count)
            stamp = file.stat().st_mtime_ns + 1000000000
            os.utime(file, ns=(stamp, stamp))
            self.assertTrue(self.search())
            self.assertEqual(4, project.call_count)
            file.write_bytes(b"corrupted")
            os.utime(file, ns=(stamp, stamp))
            self.assertFalse(self.search())
            file.write_bytes(b"synthetic")
            self.assertTrue(self.search())
            self.exam(ids[0])
            self.assertTrue(sp.blocked(c, ids[1], SCHOOL))
            self.assertFalse(self.search())


class Handoff(unittest.TestCase):
    def setUp(self):
        for ctx in (patch.dict(os.environ, ENV), patch.object(identity, "scid", return_value="school1")):
            ctx.start()
            self.addCleanup(ctx.stop)
        c = self.c = db.connect(":memory:")
        self.addCleanup(c.close)
        db.initialize_database(c)
        db.seed_demo_data(c)
        learning.migrate(c)
        self.repo = PhysicsRepository(c)
        self.q = question(self.repo)
        self.repo.save_oidc_provider_config(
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
            "insert into campus_accounts(school_id,external_id,number,user_id) values('school1','ext1','n1','stu-1001')"
        )
        c.commit()
        self.who = dict(VECTOR["identity"], school_id=SCHOOL)
        self.p = dict(VECTOR, identity=self.who, target=dict(app="hsp", question_id=self.q, version="q:1"))
        self.consume = dict(dict(DATA)["Consume"], target_path="/physics/app?start_question=" + self.q)
        self.jar = {
            api.EPOCH: wire.opaque(secret(1)),
            api.PROOF + self.p["nav_id"]: wire.prf(
                secret(2),
                "proof-v1",
                "edusimu",
                "hsp",
                VECTOR["nav_id"],
                VECTOR["issued_ms"],
                VECTOR["epoch_hash"],
            ),
        }
        self.clock = patch.object(api, "ms", return_value=VECTOR["issued_ms"])
        self.time = self.clock.start()
        self.addCleanup(self.clock.stop)

    def create(self, p=None):
        d = p or self.p
        with self.c:
            self.c.execute("begin immediate")
            return api.create(self.repo, "edusimu", d, wire.jcs(d).encode())["handoff_id"]

    def use(self, hid, jar=None, user=None, body=None):
        lines = []
        with self.c:
            self.c.execute("begin immediate")
            result = api.consume(
                self.repo, user, hid, body or self.consume, self.jar if jar is None else jar, True, lines
            )
        return result, lines

    def count(self):
        return [
            self.c.execute("select count(*) from " + k).fetchone()[0]
            for k in ("auth_sessions", "student_bank_trials", "student_personal_wrongs", "student_responses")
        ]

    def test_class_change_denies_handoff_and_return(self):
        hid = self.create()
        with patch.dict(os.environ, INTEGRATION_ALLOWED_CLASSES="高三18班"):
            for operation in (self.create, lambda: self.use(hid),
                              lambda: identity.resolve(self.c, self.who, allow_return=True)):
                with self.assertRaises(wire.Error) as caught:
                    operation()
                self.assertEqual("forbidden", caught.exception.code)

    def test_bridge_over_old_account_replay_and_navigation(self):
        old = AuthService(self.c).session_for_user("stu-1002", source="campus_sso")
        token = self.create()
        self.time.return_value += 298
        self.assertEqual(token, self.create())
        with self.assertRaises(wire.Error):
            self.create(dict(self.p, issued_ms=self.p["issued_ms"] + 1))
        self.time.return_value = self.p["issued_ms"] + 119999
        result, lines = self.use(token, dict(self.jar, hsp_session=old.token), old.user)
        self.assertIsNone(result["session"])
        self.assertIsNone(AuthService(self.c).user_from_token(old.token))
        self.assertIn("hsp_id_token_hint=;", lines[1])
        new = lines[0].split(";")[0].split("=")[1]
        user = AuthService(self.c).user_from_token(new)
        self.assertEqual(user["id"], "stu-1001")
        user["session_source"] = "campus_sso"
        self.assertEqual(result, self.use(token, user=user)[0])
        self.assertEqual([2, 1], self.count()[:2])
        self.assertEqual("edusimu", self.c.execute("select source from student_bank_trials").fetchone()[0])
        self.assertEqual(result["path"], api.frame(self.c, self.p["nav_id"])["dest"])
        self.assertEqual(
            (None, None, None, None),
            tuple(
                self.c.execute(
                    "select payload_json,proof_hash,epoch_hash,proof_expires_ms from integration_handoff"
                ).fetchone()
            ),
        )
        self.assertIsInstance(self.use(token)[0], wire.Error)
        self.assertEqual([2, 1], self.count()[:2])
        with self.assertRaises(wire.Error):
            self.create()
        self.time.return_value += 300000
        with self.assertRaises(wire.Error):
            self.use(token, user=user)

    def test_return_parent_accepts_only_same_question_and_owner_on_new_trial(self):
        result, _ = self.use(self.create())
        parent = api.frame(self.c, result["nav_id"])
        owner = identity.resolve(self.c, self.who)
        other = dict(self.c.execute("select * from users where id='stu-1002'").fetchone())

        def again(user, qid):
            trial = sp.api(self.repo, user, "next", req(question_id=qid, again=True))["trial"]
            return "/physics/app?trial=" + trial["trial_id"]

        new = again(owner, self.q)
        self.assertNotEqual(parent["dest"], new)
        self.assertTrue(api.matches_destination(self.c, parent, new))
        self.assertFalse(api.matches_destination(self.c, parent, new + "&back=today"))
        self.assertFalse(api.matches_destination(self.c, parent, again(other, self.q)))
        self.assertFalse(api.matches_destination(self.c, parent, again(owner, question(self.repo))))

    def test_invalid_proof_wrong_path_and_expiry(self):
        token = self.create()
        before = self.count()
        for jar in ({}, dict(self.jar, **{api.EPOCH: wire.opaque()})):
            error, updates = self.use(token, jar)
            self.assertEqual("login_required", error.code)
            self.assertTrue(error.data["resume"])
            self.assertNotIn("hsp_session=", str(updates))
        for body in (
            dict(self.consume, return_to="/edusimu/animations/8"),
            dict(self.consume, target_path="/physics/app?trial=wrong"),
        ):
            with self.assertRaises(wire.Error):
                self.use(token, body=body)
        self.time.return_value += 120000
        self.assertIsInstance(self.use(token)[0], wire.Error)
        self.time.return_value += 180000
        with self.assertRaises(wire.Error):
            self.use(token)
        self.assertEqual(before, self.count())

    def test_gateway_handoff_replaces_out_of_scope_session_and_recovers_pure_campus(self):
        grade = self.c.execute("select class_id from users where id='stu-1001'").fetchone()[0]
        self.c.execute("update class_groups set name='高三18班' where id=?", (grade,))
        self.c.execute("""insert into class_groups(id,school_id,name,grade,school_year)
                          select 'excluded',school_id,'高三压测班',grade,school_year from class_groups where id=?""",
                       (grade,))
        self.c.execute("update users set class_id='excluded' where id='stu-1002'")
        self.c.commit()
        auth = AuthService(self.c)
        old = auth.session_for_user("stu-1002", source="sso")
        legacy = auth.session_for_user("stu-1001", source="campus_sso")
        who = dict(self.who, expected_subject=None, oidc_issuer=None,
                   expected_user_key=identity.auto(SCHOOL,"campus",("school1","ext1")))
        epoch = "a" * 32 + identity.campus_epoch_tag(("school1", "ext1"))
        proof = wire.opaque()
        with patch.dict(os.environ, INTEGRATION_ALLOWED_CLASSES="高三18班"):
            hid = self.create(dict(self.p, identity=who, epoch_hash=wire.sha(epoch), proof_hash=wire.sha(proof)))
            with tempfile.TemporaryDirectory() as tmp, LivePhysicsServer(Path(tmp) / "handoff.sqlite3", seed=False) as server:
                with closing(db.connect(server.db_path)) as c:
                    self.c.backup(c)
                    nav = self.consume["nav_id"]
                    entry = (self.consume["target_path"].removeprefix("/physics")
                             + f"&handoff_id={hid}&nav_id={nav}&return_to="
                             + quote(self.consume["return_to"], safe=""))
                    headers = {"Cookie": f"hsp_session={old.token}; {api.EPOCH}={epoch}",
                               "X-Forwarded-Prefix": "/physics"}
                    status, _, page = server.request("GET", entry, headers=headers)
                    self.assertEqual(200, status)
                    self.assertIn(b"data-campus-launch=", page)
                    self.assertNotIn("合成题面".encode(), page)
                    status, no_mint, _ = server.request("GET", api.API+"config", headers={
                        **headers, "Cookie": f"hsp_session={legacy.token}",
                    })
                    self.assertEqual(200, status)
                    self.assertNotIn("Set-Cookie", no_mint)

                    url = api.API + f"handoffs/{hid}/consume"
                    payload = wire.jcs(self.consume)
                    headers.update(Origin=HOST, **{"Content-Type":"application/json", "X-Campus-Request":"1"})
                    status, _, raw = server.request("POST", url, payload, headers)
                    self.assertEqual(401, status)
                    self.assertEqual("请从学校中控重新打开", wire.parse(raw)["message"])
                    self.assertIsNone(wire.parse(raw)["resume"])
                    self.assertIsNotNone(AuthService(c).user_from_token(old.token))
                    headers["Cookie"] += f"; {api.PROOF}{nav}={proof}"
                    self.time.return_value += 120000
                    status, _, raw = server.request("POST", url, payload, headers)
                    self.assertEqual((401, "campus_session_invalidated"), (status, wire.parse(raw)["error"]))
                    self.time.return_value -= 120000
                    with closing(http.client.HTTPConnection(*server.address, timeout=5)) as client:
                        client.request("POST", url, payload, headers)
                        response = client.getresponse()
                        data = wire.parse(response.read())
                        self.assertEqual(200, response.status)
                        self.assertEqual("1", response.getheader("X-HSP-Nav-Switched"))
                        owner_ts = int(response.getheader("X-HSP-Nav-Owner-Ts"))
                        cookies = response.headers.get_all("Set-Cookie")
                    self.assertFalse(any(value.startswith(api.EPOCH+"=") for value in cookies))
                    new_cookie = next(value.split(";", 1)[0] for value in cookies if value.startswith("hsp_session="))
                    self.assertIsNone(AuthService(c).user_from_token(old.token))
                    self.assertEqual(("stu-1001", wire.sha(epoch), owner_ts), tuple(c.execute(
                        "select user_id,campus_epoch_hash,campus_owner_ts from auth_sessions where campus_epoch_hash is not null"
                    ).fetchone()))
                    self.assertTrue(data["path"].startswith("/physics/app?trial="))
                    headers["Cookie"] = new_cookie + f"; {api.EPOCH}={epoch}"
                    status, replay_headers, _ = server.request("POST", url, payload, headers)
                    self.assertEqual(200, status)
                    self.assertEqual(str(owner_ts), replay_headers["X-HSP-Nav-Owner-Ts"])
                    self.assertEqual(200, server.request("GET", api.API+"navigation/"+nav, headers=headers)[0])
                    with c:
                        c.execute("delete from campus_accounts where user_id='stu-1001'")
                    status, _, raw = server.request("GET", api.API+"navigation/"+nav, headers=headers)
                    self.assertEqual(403, status)
                    self.assertEqual("identity_unbound", wire.parse(raw)["error"])
                    self.assertEqual("请先从学校中控打开一次目标应用完成首次确认，之后即可免登互通",
                                     wire.parse(raw)["message"])

    def test_rollback_all_and_recheck(self):
        token = self.create()
        before = self.count()
        with patch.object(AuthService, "session_for_user", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                self.use(token)
        self.assertEqual(before, self.count())
        self.c.execute("update users set status='disabled' where id='stu-1001'")
        self.c.commit()
        with self.assertRaises(wire.Error):
            self.use(token)
        self.assertEqual(before, self.count())

    def test_binding_file_auto_dual_and_conflict(self):
        who = identity.resolve(self.c, self.who)
        self.assertEqual(who["id"], "stu-1001")
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "identity.json"
            row = dict(dict(DATA)["IdentityFile"]["rows"][0], local_user_id="stu-1001")
            f.write_text(wire.jcs(dict(version=1, school_id=SCHOOL, issuer=ISSUER, rows=[row])))
            f.chmod(0o600)
            with patch.dict(os.environ, INTEGRATION_IDENTITY_FILE=str(f)):
                auto = dict(
                    self.who,
                    expected_user_key=identity.auto(SCHOOL, "campus", ("school1", "ext1")),
                    expected_subject=None,
                    oidc_issuer=None,
                )
                self.assertEqual(who, identity.resolve(self.c, auto))
                with self.assertRaises(wire.Error):
                    identity.resolve(self.c, dict(self.who, expected_subject="mismatch"))
                f.chmod(0o644)
                with self.assertRaises(wire.Error):
                    identity.resolve(self.c, self.who)
        self.c.execute(
            "insert into identity_accounts(id,user_id,provider,issuer,subject,status) values('bad','stu-1002','oidc',?,'s1','active')",
            (ISSUER,),
        )
        with self.assertRaises(wire.Error):
            identity.resolve(self.c, self.who)

    def test_multiline_native_image_and_compound_question_feed(self):
        c = self.c
        native = "小车\n  速度"
        c.execute("update questions set stem=? where id=?", (native, self.q))
        c.execute("insert into exam_assets(id,school_id,question_id,png) values('fig',?,?,?)",
                  (SCHOOL, self.q, b"synthetic"))
        qid = question(self.repo)
        doc = dict(stem_md="公共条件\n如下", children=[
            dict(key="a", stem_md="另一问", kind="fill", answer_md="甲", answer_state="verified"),
            dict(key="b", stem_md="目标\n 小问", kind="fill", answer_md="乙", answer_state="verified"),
        ])
        c.execute("insert into question_content_groups(id,school_id,created_by) values('g',?,?)",
                  (SCHOOL, TEACHER))
        c.execute("""insert into question_content_revisions(id,group_id,revision_no,document_json,
                  content_sha256,review_state,answer_state,created_by,change_reason)
                  values('rev1','g',1,?,?,'verified','missing',?,'test')""",
                  (wire.jcs(doc), wire.sha(wire.jcs(doc)), TEACHER))
        c.execute("update question_content_groups set current_revision_id='rev1' where id='g'")
        c.execute("insert into question_content_bindings values(?,'g','b')", (qid,))
        c.commit()
        search = dict(school_id=SCHOOL, subject="physics", terms=[], codes=[CODE], candidates=[])
        questions = resources.search(self.repo, search, "edusimu")
        resources.scan(self.repo, SCHOOL)
        params = dict(school_id=SCHOOL, subject="physics", after=0)
        feed = resources.feed(self.repo, params)
        expected = {self.q: "小车 速度 [含图]", qid: "公共条件 如下 目标 小问"}
        for kind, body in (("Questions", questions), ("FeedResponse", feed)):
            self.assertEqual(body, wire.validate(kind, wire.parse(wire.jcs(body))))
            cards = body["questions"] if kind == "Questions" else [x["card"] for x in body["items"]]
            self.assertEqual(expected, {x["question_id"]: x["preview"] for x in cards})
            for x in cards:
                self.assertNotRegex(x["preview"], r"[\x00-\x1f\x7f-\x9f]")
                self.assertNotIn("asset:", x["preview"])
                with self.assertRaises(wire.Error):
                    wire.validate(kind, json.loads(wire.jcs(body).replace(x["preview"], "甲\\n乙")))
        original = native + "\n\n![题图](asset:fig)"
        self.assertEqual(original, sp.fields(sp.current(self.repo, SCHOOL, self.q))[0]["stem_md"])
        indexed = {x["resource_id"]: x["index_text"] for x in feed["items"]}
        self.assertTrue(indexed[self.q].startswith(original + "\n"))
        self.assertTrue(indexed[qid].startswith("公共条件\n如下\n目标\n 小问\n"))

        # A reader stuck on a pre-fix page can continue without mutating its event.
        native_event = next(x for x in feed["items"] if x["resource_id"] == self.q)
        old = json.loads(wire.jcs(native_event))
        seq = old["seq"]
        old["card"]["preview"] = original
        c.execute("update integration_feed set change_json=? where school_id=? and seq=?", (wire.jcs(old),SCHOOL,seq))
        c.commit()
        page = wire.validate("FeedResponse", resources.feed(self.repo, dict(params, after=seq-1, limit=1)))
        self.assertEqual("小车 速度 [含图]", page["items"][0]["card"]["preview"])
        self.assertEqual(seq < feed["next_after"], page["has_more"])
        self.assertEqual(seq, page["next_after"])
        self.assertEqual(feed["next_after"], resources.feed(self.repo, dict(params, after=seq))["next_after"])
        self.assertEqual(wire.jcs(old), c.execute("select change_json from integration_feed where school_id=? and seq=?",
                                                (SCHOOL,seq)).fetchone()[0])

    def test_feed_reader_allows_writer_and_discards_stale_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "feed.sqlite3"
            reader = db.connect(path)
            self.c.backup(reader)
            writer = db.connect(path, busy_timeout_ms=100)
            calls = []
            project = resources.projection

            def concurrent(q, codes):
                item = project(q, codes)
                calls.append(item["card"]["version"])
                if len(calls) == 1:
                    with writer:
                        writer.execute("begin immediate")
                        writer.execute("update questions set version=version+1,stem='新题面' where id=?", (self.q,))
                return item

            try:
                repo = PhysicsRepository(reader)
                with patch.object(resources, "projection", side_effect=concurrent):
                    resources.scan(repo, SCHOOL)
                self.assertEqual(["q:1", "q:2"], calls)
                self.assertFalse(reader.in_transaction)
                events = resources.feed(repo, dict(school_id=SCHOOL, after=0))["items"]
                self.assertEqual([(1, "q:2", "新题面")],
                                 [(x["seq"], x["version"], x["card"]["preview"]) for x in events])
                with writer:
                    writer.execute("update questions set version=version+1 where id=?", (self.q,))
                resources.scan(repo, SCHOOL)
                resources.scan(repo, SCHOOL)
                events = resources.feed(repo, dict(school_id=SCHOOL, after=1))["items"]
                self.assertEqual([(2, "delete", "q:2"), (3, "upsert", "q:3")],
                                 [(x["seq"], x["op"], x["version"]) for x in events])
            finally:
                reader.close()
                writer.close()

    def test_feed_and_search_withdraw(self):
        p = dict(school_id=SCHOOL, subject="physics", after=0)
        resources.scan(self.repo, SCHOOL)
        first = resources.feed(self.repo, p)
        resources.scan(self.repo, SCHOOL)
        self.assertEqual(first, resources.feed(self.repo, p))
        query = dict(school_id=SCHOOL, subject="physics", terms=[], codes=[CODE], candidates=[])
        self.assertEqual(self.q, resources.search(self.repo, query, "edusimu")["questions"][0]["question_id"])
        self.assertNotIn("answer", wire.jcs(first))
        self.assertFalse(
            resources.search(
                self.repo, dict(query, candidates=[dict(resource_id=self.q, version="q:2")]), "studyagent"
            )["questions"]
        )
        self.c.execute("update question_tags set enabled=0 where question_id=?", (self.q,))
        self.c.commit()
        resources.scan(self.repo, SCHOOL)
        deleted = resources.feed(self.repo, dict(p, after=first["next_after"]))
        self.assertEqual(["delete"], [r["op"] for r in deleted["items"]])
        self.assertFalse(resources.search(self.repo, query, "edusimu")["questions"])

    def test_receipt_revisions_order_and_restore(self):
        u = identity.resolve(self.c, self.who)
        tid = sp.api(self.repo, u, "next", req(question_id=self.q))["trial"]["trial_id"]
        with patch.object(learning, "now", return_value="2027-01-15T08:00:00.012999+00:00"):
            sp.api(self.repo, u, "submit", req(options=["B"]), tid)
        stamp = int(datetime(2027, 1, 15, 8, tzinfo=timezone.utc).timestamp() * 1000) + 12

        def receipt(rev, delta):
            return dict(
                dict(DATA)["Receipt"],
                identity=self.who,
                question_id=self.q,
                version="q:1",
                revision=rev,
                earliest_ms=stamp - 5000,
                latest_ms=stamp + delta,
                received_ms=stamp + 5000,
            )

        def purpose():
            return self.c.execute("select purpose from student_bank_trials where id=?", (tid,)).fetchone()[0]

        self.assertTrue(receipts.receive(self.c, receipt(1, 0))["applied"])
        self.assertEqual("verify", purpose())
        self.assertFalse(receipts.receive(self.c, receipt(1, 0))["applied"])
        with self.assertRaises(wire.Error):
            receipts.receive(self.c, receipt(1, 1))
        receipts.receive(self.c, receipt(2, -1))
        self.assertEqual("learn", purpose())
        self.assertFalse(receipts.receive(self.c, receipt(1, 0))["applied"])
        receipts.receive(self.c, dict(receipt(3, -1), day=None, status="pending"))
        self.assertEqual("verify", purpose())

    def test_exam_redo_receive_and_withdraw_preserves_submissions(self):
        self.repo.resolve_review_item(TEACHER, "resp-1001-q2", "C", "核对")
        self.repo.grade_assessment(TEACHER, "assess-week-1", publish=True)
        with patch.object(learning, "now", return_value="2027-01-15T08:00:00+00:00"):
            result = learning.submit(
                self.repo,
                "stu-1001",
                dict(
                    wrong_id="wq-assess-week-1-stu-1001-q-newton-1",
                    answer="B",
                    purpose="verify",
                    request_key="exam-test",
                ),
            )

        def read():
            return dict(self.c.execute("select * from redo_attempts where id=?", (result["id"],)).fetchone())

        before = read()
        self.assertEqual("verify", before["purpose"])
        stamp = int(datetime(2027, 1, 15, 8, tzinfo=timezone.utc).timestamp() * 1000)
        p = dict(
            dict(DATA)["Receipt"],
            identity=self.who,
            question_id="q-newton-1",
            version="q:1",
            earliest_ms=stamp - 3,
            latest_ms=stamp - 1,
            received_ms=stamp + 86400000,
        )
        receipts.receive(self.c, p)
        self.assertEqual(dict(before, purpose="learn"), read())
        receipts.receive(self.c, dict(p, revision=2, day=None, status="pending"))
        self.assertEqual(before, read())

    def test_outbound_idempotency_no_private_storage_in_url(self):
        auth = AuthService(self.c)
        session = auth.session_for_user("stu-1001", source="campus_sso", binding=("school1", "ext1"))
        user = dict(
            session.user,
            session_source="campus_sso",
            integration_binding=wire.sha(wire.jcs(["school1", "ext1"])),
        )
        jar = {"hsp_session": session.token, api.EPOCH: "b" * 32 + identity.campus_epoch_tag(("school1", "ext1"))}
        args = dict(
            request_id=str(uuid.uuid4()),
            source=dict(kind="bank", question_id=self.q),
            target=dict(app="studyagent"),
            return_to="/physics/app?module=bank",
        )
        token = wire.opaque()
        sent = []

        def fake(peer, endpoint, payload, out):
            self.assertFalse(self.c.in_transaction)
            sent.append(wire.jcs(payload))
            return dict(handoff_id=token, expires_at=payload["issued_ms"] + 300000)

        with patch.object(wire, "call", side_effect=fake):
            lines = []
            opened = api.outbound(self.repo, user, args, jar, True, lines)
            self.assertEqual(opened, api.outbound(self.repo, user, dict(args, parent_id=None), jar, True, []))
            self.assertEqual(sent[0], sent[1])
            self.assertEqual(1, len(lines))
            self.assertIn("HttpOnly", lines[0])
            self.assertNotIn("合成", opened["url"])
            self.assertNotIn(token, self.c.execute("select create_json from integration_nav").fetchone()[0])
            self.assertEqual(args["return_to"], api.frame(self.c, opened["nav_id"], True)["dest"])
            with self.assertRaises(wire.Error):
                api.outbound(
                    self.repo, user, dict(args, return_to="/physics/app?module=bank&page=2"), jar, True, []
                )
            with self.assertRaises(wire.Error):
                api.outbound(self.repo, user, dict(args, parameters={}), jar, True, [])
        api.cleanup(self.c, VECTOR["issued_ms"] + 300000)
        self.assertIsNone(self.c.execute("select create_json from integration_nav").fetchone()[0])

    def test_silent_interactive_and_single_state(self):
        # Use the same synthetic clock at both ends of a local redirect.
        with patch.object(flow, "ms", self.time):
            hid = self.create()
            error, headers = self.use(hid, {})
            jar = {api.FLOW: headers[0].split(";")[0].split("=")[1]}
            provider = self.repo.enabled_oidc_provider()
            params = {"resume": [error.data["resume"]]}
            url = flow.authorize(self.c, self.repo, provider, params, jar)
            query = parse_qs(urlsplit(url).query)
            self.assertEqual(["none"], query["prompt"])
            with self.assertRaises(wire.Error):
                flow.authorize(self.c, self.repo, provider, params, jar)
            h = Message()
            h["Cookie"] = headers[0].split(";")[0]
            handler = type("Handler", (), {"headers": h})

            def callback(state, **kw):
                return flow.callback(handler, self.c, self.repo, kw, state)

            state = query["state"][0]
            with patch.dict(os.environ, INTEGRATION_PUBLIC_ORIGIN=""), self.assertRaises(wire.Error) as err:
                callback(state, code=["x"])
            self.assertEqual("disabled", err.exception.code)
            _, resume = callback(state, error=["login_required"])
            with self.assertRaises(wire.Error):
                callback(state, code=["x"])
            second = flow.authorize(
                self.c, self.repo, provider, dict(resume=[resume], interactive=["1"]), jar
            )
            q = parse_qs(urlsplit(second).query)
            self.assertEqual(["login"], q["prompt"])
            self.assertNotEqual(query["nonce"], q["nonce"])
            with patch.object(
                flow, "exchange_oidc_code_for_claims", return_value=({"iss": ISSUER, "sub": "s1"}, "token")
            ):
                target, updates = callback(q["state"][0], code=["x"])
            self.assertIn(hid, target)
            self.assertTrue(any(x.startswith("hsp_session=") for x in updates))
            with self.assertRaises(wire.Error):
                callback(q["state"][0], code=["x"])


class Http(unittest.TestCase):
    @patch.dict(os.environ, ENV, INTEGRATION_ALLOWED_CLASSES="高三1班, 高三18班")
    def test_class_scope_on_practice_pages_and_browser_apis(self):
        with tempfile.TemporaryDirectory() as tmp, LivePhysicsServer(Path(tmp) / "test.sqlite3") as server:
            c = db.connect(server.db_path)
            self.addCleanup(c.close)
            learning.migrate(c)
            q = question(PhysicsRepository(c))
            c.execute("update class_groups set name='高三18 班'")
            c.commit()
            _, cookie, _ = server.login("stu_1001", "student123")
            headers = {"Cookie": cookie, "Origin": HOST, "X-Campus-Request": "1", "Content-Type": "application/json"}
            payload = wire.jcs(req(question_id=q))
            status, _, raw = server.request("POST", api.PRACTICE + "next", payload, headers)
            self.assertEqual(status, 200)
            tid = wire.parse(raw)["trial"]["trial_id"]
            c.execute("update class_groups set name='高一19 班'")
            c.commit()
            for path in ("/app?module=drill", "/app?start_question=" + q, "/app?trial=" + tid,
                         "/app?original=trial&id=" + tid, api.PRACTICE + "filters",
                         api.PRACTICE + "trials/" + tid, api.API + "config"):
                with self.subTest(path=path):
                    status, _, raw = server.request("GET", path, headers={"Cookie": cookie})
                    self.assertEqual(status, 403)
                    self.assertNotIn("合成题面".encode(), raw)
                    self.assertNotIn(b'"answer"', raw)
            for path in (api.PRACTICE + "next", api.API + "resume", api.API + "open"):
                self.assertEqual(403, server.request("POST", path, payload, headers)[0])
            self.assertEqual(200, server.request("GET", "/app", headers=headers)[0])

    def test_ordinary_oidc_without_integration_and_during_rollback(self):
        fixed = "http://10.50.159.62"
        off = {k: ("0" if k.endswith("_ENABLED") or k.endswith("_HTTP") else "") for k in ENV}
        off["HSP_SSO_PUBLIC_ORIGIN"] = ""
        headers = {"Host": "invalid.example.test", "X-Forwarded-Host": "spoof.example.test",
                   "X-Forwarded-Proto": "https", "X-Forwarded-Prefix": "/physics"}
        claims = {"iss": ISSUER, "sub": "s1", "preferred_username": "stu_1001"}
        with (tempfile.TemporaryDirectory() as tmp, LivePhysicsServer(Path(tmp) / "sso.sqlite3") as server,
              patch.dict(os.environ, off),
              patch("highschoolphysics.server.exchange_oidc_code_for_claims", return_value=(claims, "hint")) as exchange):
            c = db.connect(server.db_path)
            try:
                learning.migrate(c)
                PhysicsRepository(c).save_oidc_provider_config(
                    "user-admin", "test", ISSUER, "highschoolphysics", "", ISSUER + "/auth",
                    ISSUER + "/token", enabled=True)
            finally:
                c.close()

            def start(public):
                status, h, _ = server.request("GET", "/sso/login", headers=headers)
                self.assertEqual(303, status)
                self.assertTrue(h["Location"].startswith(ISSUER + "/auth?"))
                params = parse_qs(urlsplit(h["Location"]).query)
                self.assertEqual([public + "/physics/sso/callback"], params["redirect_uri"])
                return "/sso/callback?code=ok&state=" + params["state"][0]

            def finish(url, public):
                with closing(http.client.HTTPConnection(*server.address, timeout=5)) as client:
                    client.request("GET", url, headers=dict(headers, Cookie=api.EPOCH+"="+"d"*48))
                    response = client.getresponse()
                    response.read()
                    h = response.headers
                self.assertEqual(303, response.status)
                self.assertEqual("/app", h["Location"])
                self.assertEqual(public + "/physics/sso/callback", exchange.call_args.args[4])
                jar = SimpleCookie()
                for cookie in h.get_all("Set-Cookie"):
                    jar.load(cookie)
                self.assertEqual(public.startswith("https://"), bool(jar["hsp_session"]["secure"]))
                self.assertEqual("0", jar[api.EPOCH]["max-age"])
                self.assertEqual(409, server.request("GET", url, headers=headers)[0])

            finish(start(fixed), fixed)
            for path in ("/change-password", "/sso/change-password"):
                status, response, _ = server.request("GET", path, headers=headers)
                self.assertEqual((303, fixed + "/platform/"), (status, response["Location"]))
            status, _, error = server.request("GET", "/sso/login?resume=" + wire.opaque(), headers=headers)
            self.assertEqual((404, "disabled"), (status, wire.parse(error)["error"]))
            with patch.dict(os.environ, ENV):
                pending = start(HOST)
            finish(pending, HOST)
            with patch.dict(os.environ, HSP_SSO_PUBLIC_ORIGIN="https://school.example.test"):
                finish(start("https://school.example.test"), "https://school.example.test")
                with self.assertRaises(wire.Error):
                    flow.callback_uri()
            bad = start(fixed)
            c = db.connect(server.db_path)
            with c:
                c.execute("update sso_login_states set redirect_uri='https://invalid.example.test/physics/sso/callback' where status='pending'")
            c.close()
            self.assertEqual(400, server.request("GET", bad, headers=headers)[0])
            self.assertEqual(3, exchange.call_count)

    @patch.dict(os.environ, ENV)
    def test_http_signed_internal_and_browser(self):
        with tempfile.TemporaryDirectory() as tmp, LivePhysicsServer(Path(tmp) / "test.sqlite3") as server:
            c = db.connect(server.db_path)
            learning.migrate(c)
            q = question(PhysicsRepository(c))
            c.close()
            _, cookie, _ = server.login("stu_1001", "student123")
            h = {
                "Cookie": cookie,
                "Content-Type": "application/json",
                "Origin": HOST,
                "X-Campus-Request": "1",
            }
            status, _, shell = server.request("GET", "/app?trial=test", headers={"Cookie": cookie})
            self.assertEqual(status, 200)
            self.assertIn(b"data-campus-launch", shell)
            self.assertNotIn(b"session-chip", shell)
            r = server.request("POST", api.PRACTICE + "next", wire.jcs(req(question_id=q)), h)
            self.assertEqual(200, r[0])
            self.assertEqual("open", json.loads(r[2])["state"])
            for name in ("X-Campus-Request", "Origin"):
                self.assertEqual(
                    403,
                    server.request(
                        "POST", api.PRACTICE + "next", "{}", {k: v for k, v in h.items() if k != name}
                    )[0],
                )
            self.assertEqual(200, server.request("PUT", api.API + "preference", '{"auto_expand":true}', h)[0])
            self.assertTrue(
                json.loads(server.request("GET", api.API + "config", headers=h)[2])["auto_expand"]
            )
            for disabled in (dict(INTEGRATION_ENABLED="0"), dict(INTEGRATION_HANDOFF_ENABLED="on")):
                with patch.dict(os.environ, disabled):
                    status, _, raw = server.request("PUT", api.API + "preference", '{"auto_expand":false}', h)
                    self.assertEqual((404, "disabled"), (status, wire.parse(raw)["error"]))
                    cfg = wire.parse(server.request("GET", api.API + "config", headers=h)[2])
                    self.assertFalse(cfg["enabled"])
                    self.assertTrue(cfg["auto_expand"])
            route = api.INTERNAL + "questions/search"
            body = wire.jcs(
                dict(school_id=SCHOOL, subject="physics", codes=[CODE], terms=[], candidates=[])
            ).encode()
            nonce = wire.opaque()
            stamp = wire.ms() // 1000
            headers = dict(signed(body, nonce, stamp, route))
            headers["Content-Type"] = "application/json"
            self.assertEqual(404, server.request("POST", route, body, dict(headers, Origin=HOST))[0])
            status, response, data = server.request("POST", route, body, headers)
            self.assertEqual(200, status)
            self.assertEqual(q, wire.parse(data)["questions"][0]["question_id"])
            self.assertEqual(
                wire.signature(
                    secret(4), "hsp", "edusimu", response["X-Integration-Time"], nonce, route, data, 200, body
                ),
                response["X-Integration-Signature"],
            )
            self.assertEqual(
                "nonce_replayed", wire.parse(server.request("POST", route, body, headers)[2])["error"]
            )
            route = api.INTERNAL + "questions/feed"
            body = wire.jcs(dict(school_id=SCHOOL, subject="physics", after=0, limit=1)).encode()
            nonce = wire.opaque()
            sig = wire.signature(secret(5), "studyagent", "hsp", stamp, nonce, route, body)
            headers.update({"X-Integration-From": "studyagent", "X-Integration-Nonce": nonce,
                            "X-Integration-Signature": sig})
            status, _, raw = server.request("POST", route, body, headers)
            self.assertEqual(200, status, raw)
            self.assertEqual(q, wire.validate("FeedResponse", wire.parse(raw))["items"][0]["resource_id"])
            route = api.INTERNAL + "questions/search"
            headers.update(dict(signed(b"{}", wire.opaque(), stamp, route)))
            self.assertEqual(422, server.request("POST", route, b"{}", headers)[0])
            self.assertEqual(
                "nonce_replayed", wire.parse(server.request("POST", route, b"{}", headers)[2])["error"]
            )

    @patch.dict(os.environ, ENV)
    @patch.object(identity, "scid", return_value="school1")
    def test_two_parallel_consumers_only_one_session(self, _scid):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        with (
            tempfile.TemporaryDirectory() as tmp,
            LivePhysicsServer(Path(tmp) / "parallel.sqlite3") as server,
        ):
            c = db.connect(server.db_path)
            self.addCleanup(c.close)
            learning.migrate(c)
            repo = PhysicsRepository(c)
            q = question(repo)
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
                "insert into campus_accounts(school_id,external_id,number,user_id) values('school1','ext1','n1','stu-1001')"
            )
            now = wire.ms()
            nav = VECTOR["nav_id"]
            epoch, proof = wire.opaque(), wire.opaque()
            p = dict(
                VECTOR,
                identity=dict(VECTOR["identity"], school_id=SCHOOL),
                target=dict(app="hsp", question_id=q, version="q:1"),
                issued_ms=now,
                proof_expires_ms=now + 120000,
                epoch_hash=wire.sha(epoch),
                proof_hash=wire.sha(proof),
            )
            hid = api.create(repo, "edusimu", p, wire.jcs(p).encode())["handoff_id"]
            c.commit()
            body = dict(dict(DATA)["Consume"], target_path="/physics/app?start_question=" + q)
            h = {
                "Content-Type": "application/json",
                "Origin": HOST,
                "X-Campus-Request": "1",
                "X-Forwarded-Prefix": "/physics",
                "Cookie": api.EPOCH + "=" + epoch + "; " + api.PROOF + nav + "=" + proof,
            }
            start = Barrier(2, timeout=5)

            def consume():
                start.wait()
                return server.request("POST", api.API + "handoffs/" + hid + "/consume", wire.jcs(body), h)

            with ThreadPoolExecutor(max_workers=2) as pool:
                results = [pool.submit(consume) for _ in range(2)]
                self.assertEqual([200, 401], sorted(r.result()[0] for r in results))
                for future in results:
                    status, headers, _ = future.result()
                    self.assertNotIn("X-HSP-Nav-Switched", headers)
                    if status == 200:
                        self.assertEqual(identity.nav_owner({"id": "stu-1001", "school_id": SCHOOL}),
                                         headers["X-HSP-Nav-Owner"])
                    else:
                        self.assertNotIn("X-HSP-Nav-Owner", headers)
            for table in ("auth_sessions", "student_bank_trials", "practice_requests"):
                self.assertEqual(1, c.execute("select count(*) from " + table).fetchone()[0])
            self.assertEqual(
                (None, None, None),
                tuple(
                    c.execute("select proof_hash,epoch_hash,payload_json from integration_handoff").fetchone()
                ),
            )

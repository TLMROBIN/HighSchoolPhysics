"""Offline publication contracts. Corrupt only fresh synthetic databases."""
import hashlib
import json
import os
import sqlite3
import struct
import tempfile
import threading
import unittest
import zlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from highschoolphysics import diagnosis, learning_graph as graph, learning_graph_storage as storage
from highschoolphysics import learning_regions as regions
from highschoolphysics.db import connect, initialize_database
from highschoolphysics.errors import StateConflict
from highschoolphysics.repository import PhysicsRepository
from tests import test_diagnosis

ERROR = storage.GraphStorageError
FEATURE = "connected_learning_graph"
EMPTY = dict(cards={}, nodes=[], edges=[])
TEXT = ' { "z": 1.2300e+02, "未知": ["⚡🌏", "\\u4e2d", "\\n"], "nodes":[], "edges":[], "cards":{} }\n'


def release(n, school="a", body=TEXT):
    return dict(id=f"{school}-{n}", school_id=school, version=n, graph_json=body,
                author_id=None, source="system-curated", created_at="2026-01-02T03:04:05.001+08:00")


def change_format(c, version):
    """Install an empty target with the application's actual immutability trigger."""
    trigger = c.execute("select sql from sqlite_master where name='graph_release_no_update'").fetchone()[0]
    c.execute("drop table learning_graph_releases")
    storage.create_schema(c, version)
    c.execute(trigger)
    c.execute("update app_schema_migrations set version=? where feature=?", (version, FEATURE))
    c.commit()
    storage.preflight(c)


def history(n, salt="stable"):
    # Many individually distinct, unchanged objects make the short-chain path measurable.
    nodes = [dict(id=str(i), name=hashlib.sha256(f"{salt}-{i}".encode()).hexdigest())
             for i in range(600)]
    return diagnosis.dumps(dict(EMPTY, nodes=nodes, revision=n))


@patch.dict(os.environ, HSP_GRAPH_WRITE_POLICY="")
class StorageTests(unittest.TestCase):
    def database(self, version=20):
        c = connect(":memory:")
        self.addCleanup(c.close)
        c.executescript("""
            create table schools(id text primary key);
            insert into schools values ('a'),('b');
            create table users(id text primary key);
            insert into users values ('teacher');
            create table diagnostic_sessions(id text primary key,school_id text);
            create table app_schema_migrations(feature text primary key,version integer);
        """)
        graph.migrate(c)
        change_format(c, version)
        return c

    def test_strict_live_encoder_and_untrusted_imports(self):
        body = dict(EMPTY, title="合力 ⚡🌏\n"*256, nested=[None, 1.25, False])
        for version in (18, 19, 20):
            c = self.database(version)
            for bad in ([], {"x": float("nan")}, {"x": float("inf")}, {"x": float("-inf")}):
                with self.assertRaises(ERROR):
                    graph.publish(c, "a", bad, expected=None)
                with self.assertRaises(ERROR):
                    storage.insert_release(c, release(1, body=diagnosis.dumps(bad)))
            self.assertEqual(0, storage.verify(c))
            if version >= 19:
                # Even trusted in-process JSON must round-trip through the real decoder.
                with patch.object(zlib, "compress", return_value=zlib.compress(b"{}")), self.assertRaises(ERROR):
                    graph.publish(c, "a", body, expected=None)
                self.assertEqual(0, storage.verify(c))
            with patch.object(storage, "_parse", side_effect=AssertionError("redundant parse")):
                rid = graph.publish(c, "a", body, expected=None)
            self.assertEqual(diagnosis.dumps(body), storage.get_release(c, "a", rid)["graph_json"])
            self.assertEqual(1, storage.verify(c))

    def test_inflate_boundaries_across_chunks(self):
        raw = history(1).encode()
        packed = zlib.compress(raw)
        parts = [packed[i:i+101] for i in range(0, len(packed), 101)]
        self.assertEqual(raw, storage._inflate(iter(parts), len(raw)))
        for chunks, size in ((parts[:-1], len(raw)), (parts, len(raw)-1),
                             (parts+[b"junk"], len(raw)), (parts+[packed], len(raw)*2)):
            with self.assertRaises(ERROR):
                storage._inflate(iter(chunks), size)

    def test_exact_bytes_metadata_order_rowid_and_no_commit(self):
        for version in (18, 19, 20):
            with self.subTest(version=version):
                c = self.database(version)
                self.assertEqual(version, storage.schema_version(c))
                self.assertEqual((None, EMPTY), graph.latest(c, "a"))
                self.assertEqual([], list(storage.iter_releases(c)))
                c.execute("begin immediate")
                rows = [release(1, "b"), release(1),
                        dict(release(3, body=history(3)), author_id="teacher", source="teacher-reviewed"),
                        dict(release(4, body=history(4)), source="model-candidate")]
                for i, row in enumerate(rows):
                    storage.insert_release(c, row.copy(), rowid=100-i)
                    self.assertTrue(c.in_transaction)
                    self.assertEqual(100-i, c.execute("select rowid from learning_graph_releases where id=?",
                                                     (row["id"],)).fetchone()[0])
                    self.assertEqual(row, storage.get_release(c, row["school_id"], row["id"]))
                self.assertEqual(rows[1:] + rows[:1], list(storage.iter_releases(c)))
                self.assertEqual(rows[1:], list(storage.iter_releases(c, "a")))
                self.assertIsNone(storage.get_release(c, "a", "b-1"))
                meta, data = graph.latest(c, "a")
                self.assertEqual(rows[-1], meta)
                data["nodes"].clear()
                self.assertEqual(json.loads(history(4)), graph.latest(c, "a")[1])
                self.assertEqual(4, storage.verify(c))
                with self.assertRaises(sqlite3.IntegrityError):
                    c.execute("update learning_graph_releases set source='changed'")
                c.rollback()
                self.assertEqual(0, storage.verify(c))
                self.assertEqual((None, EMPTY), graph.latest(c, "a"))

    def test_reopen_preflight_future_mismatch_unknown_codec_and_marker(self):
        c = self.database(19)
        storage.insert_release(c, release(1))
        c.commit()
        for _ in range(2):
            graph.migrate(c)
            self.assertEqual(release(1), storage.get_release(c, "a", "a-1"))
        for bad in (18, 20, 21):
            c.execute("update app_schema_migrations set version=?", (bad,))
            with self.assertRaises(RuntimeError):
                storage.preflight(c)
            c.rollback()
        c.execute("create table hsp_graph_migration(step text)")
        with self.assertRaises(RuntimeError):
            storage.preflight(c)
        self.assertEqual(1, storage.verify(c))
        c.execute("drop table hsp_graph_migration")
        c.execute("drop trigger graph_release_no_update")
        c.execute("pragma ignore_check_constraints=on")
        c.execute("update learning_graph_releases set codec='future-v9'")
        with self.assertRaises(RuntimeError):
            storage.preflight(c)
        with self.assertRaises(ERROR):
            storage.get_release(c, "a", "a-1")

    def test_invalid_startup_does_not_initialize_other_tables(self):
        c = self.database(18)
        c.execute("create table hsp_graph_migration(id)")
        before = list(c.iterdump())
        with self.assertRaises(RuntimeError):
            initialize_database(c)
        self.assertEqual(before, list(c.iterdump()))

    def test_physical_invariants_and_mixed_codecs(self):
        for version in (19, 20):
            c = self.database(version)
            for n, policy in enumerate(("raw", "zlib"), 1):
                row = release(n, body=history(n))
                storage.insert_release(c, row, policy=policy)
                physical = c.execute("select * from learning_graph_releases where version=?", (n,)).fetchone()
                raw = row["graph_json"].encode()
                self.assertEqual((policy+"-v1", len(raw), hashlib.sha256(raw).digest()),
                                 (physical["codec"], physical["raw_size"], physical["raw_sha256"]))
                if policy == "raw":
                    self.assertIsNone(physical["payload"])
                    self.assertEqual(raw, physical["graph_json"].encode())
                else:
                    self.assertIsNone(physical["graph_json"])
                    self.assertEqual(zlib.compress(raw, 3), physical["payload"])
            self.assertEqual(2, storage.verify(c))
            c.execute("drop trigger graph_release_no_update")
            for assignment in ("id=null", "version=0", "version=1.5", "payload=null", "payload='text'",
                               "payload=x''", "graph_json='{}'", "raw_size=0", "raw_sha256=x'00'",
                               "codec='future'", "codec='delta-v1'"):
                with self.subTest(version=version, assignment=assignment), self.assertRaises(sqlite3.IntegrityError):
                    c.execute(f"update learning_graph_releases set {assignment} where version=2")
            with self.assertRaises(sqlite3.IntegrityError):
                c.execute("update learning_graph_releases set graph_json=x'00' where version=1")

    def test_zlib_damage_trailing_stream_bomb_and_false_digest(self):
        c = self.database(19)
        body = history(1)
        packed = zlib.compress(body.encode(), 3)
        storage.insert_release(c, release(1, body=body))
        storage.insert_release(c, release(2))
        c.execute("drop trigger graph_release_no_update")
        c.commit()
        for field, value in (("payload", packed[:-1]), ("payload", packed+b"junk"),
                             ("payload", packed+zlib.compress(b"")), ("payload", zlib.compress(b"a" * 4_000_000)),
                             ("raw_size", 1), ("raw_size", 2**40), ("raw_sha256", bytes(32))):
            with self.subTest(field=field, size=len(value) if isinstance(value, bytes) else value):
                c.execute("pragma ignore_check_constraints=on")
                c.execute(f"update learning_graph_releases set {field}=? where version=1", (value,))
                with self.assertRaises(ERROR):
                    storage.get_release(c, "a", "a-1")
                with self.assertRaises(ERROR):
                    list(storage.iter_releases(c))
                with self.assertRaises(ERROR):
                    storage.verify(c)
                self.assertEqual(release(2), storage.get_release(c, "a", "a-2"))
                c.rollback()

    def test_strict_historical_utf8_json_and_chunk_boundaries(self):
        c = self.database(18)
        storage.insert_release(c, release(1))
        c.execute("drop trigger graph_release_no_update")
        for invalid in (b'{"oops":"\xff"}', b'{"a":NaN}', b'{"a":Infinity}', b'[]', b'{}{}', b'{'):
            c.execute("update learning_graph_releases set graph_json=cast(? as text)", (invalid,))
            with self.subTest(invalid=invalid), self.assertRaises(ERROR):
                storage.verify(c)
        for version in (18, 19, 20):
            c = self.database(version)
            for n in range(1, 4):
                size = (1 << 20) + n - 2
                body = '{"x":"' + "a"*(size-12) + '🌏"}'
                self.assertEqual(size, len(body.encode()))
                row = release(n, body=body)
                storage.insert_release(c, row)
                self.assertEqual(row, storage.get_release(c, "a", row["id"]))
            self.assertEqual(3, storage.verify(c))

    def test_compression_failure_never_changes_policy_or_leaves_a_head(self):
        c = self.database()
        with patch.object(zlib, "compress", side_effect=MemoryError), self.assertRaises((MemoryError, ERROR)):
            storage.insert_release(c, release(1))
        self.assertEqual(0, storage.verify(c))
        with self.assertRaises(ERROR):
            storage.insert_release(c, release(1), policy="unknown")
        self.assertEqual(0, storage.verify(c))

    def test_wire_protocol_against_independently_packed_vectors(self):
        base = "甲乙".encode()
        digest = hashlib.sha256(base).digest()
        def header(size=4, count=2):
            return struct.pack(">4sB32sQI", b"HSGP", 1, digest, size, count)
        def copy(offset, length):
            return struct.pack(">BQQ", 0, offset, length)
        literal = struct.pack(">BQ", 1, 1) + b"!"
        good = header() + copy(3, 3) + literal
        self.assertEqual("乙!".encode(), storage.apply_patch(base, good))
        bad = [b"", good[:48], b"NOPE"+good[4:], good[:4]+b"\x02"+good[5:],
               good[:5]+bytes(32)+good[37:], good+b"x", good[:-1],
               header(count=1)+good[49:], header(count=3)+good[49:],
               header(count=2**32-1), header(size=3)+good[49:], header(size=5)+good[49:],
               header(size=2**63)+good[49:], header()+b"\x02"+good[50:],
               header()+copy(4, 3)+literal, header()+copy(2**64-1, 3)+literal,
               header(size=1)+copy(0, 0)+literal, header(size=3)+copy(0, 3)+struct.pack(">BQ", 1, 0),
               header()+copy(0, 3)+struct.pack(">BQ", 1, 2**64-1)]
        for index, blob in enumerate(bad):
            with self.subTest(vector=index), self.assertRaises(ERROR):
                storage.apply_patch(base, blob)

    def test_two_b8_cycles_random_access_gap_and_early_full(self):
        c = self.database()
        rows = [release(n, body=history(n)) for n in range(1, 18)]
        for row in rows:
            storage.insert_release(c, row)
        self.assertEqual(list(range(8))*2+[0], [r[0] for r in c.execute(
            "select depth from learning_graph_releases order by version")])
        self.assertEqual(rows, list(storage.iter_releases(c)))
        for row in reversed(rows):
            self.assertEqual(row, storage.get_release(c, "a", row["id"]))
        for n, salt, policy in [(18, "different", "b8"), (21, "different", "b8"),
                                (22, "different", "zlib"), (23, "different", "raw")]:
            storage.insert_release(c, release(n, body=history(n, salt)), policy=policy)
            r = c.execute("select base_version,depth from learning_graph_releases where version=?", (n,)).fetchone()
            self.assertEqual((None, 0), tuple(r))
        self.assertEqual(21, storage.verify(c))

    def test_policy_transition_always_resets_ancestry(self):
        c = self.database()
        for n, policy in enumerate(("b8", "b8", "b4", "b4", "zlib", "b8", "raw", "b8"), 1):
            storage.insert_release(c, release(n, body=history(n)), policy=policy)
        self.assertEqual([0, 1, 0, 1, 0, 0, 0, 0], [row[0] for row in c.execute(
            "select depth from learning_graph_releases order by version")])
        self.assertEqual(8, storage.verify(c))

    def test_incremental_chain_matches_full_scan_and_resets_at_checkpoint(self):
        c = self.database()
        for n in range(1, 11):
            with c, patch.object(storage, '_chain', wraps=storage._chain) as scan:
                c.execute('begin immediate')
                storage.insert_release(c, release(n, body=history(n)))
                # One verification of the base and a fresh chain at each checkpoint.
                self.assertEqual(int(n > 1) + int(n in (1, 9)), scan.call_count)
            self.assertEqual(n, storage.verify(c))
        c.execute('create table events(v)')
        c.execute('create trigger side_effect after insert on learning_graph_releases '
                  'begin insert into events values(new.version); end')
        with c, patch.object(storage, '_chain', wraps=storage._chain) as scan:
            c.execute('begin immediate')
            storage.insert_release(c, release(11, body=history(11)))
            self.assertEqual(2, scan.call_count)
        self.assertEqual(11, storage.verify(c))

    def test_incremental_chain_checks_new_metadata_before_commit(self):
        c = self.database()
        with c:
            storage.insert_release(c, release(1, body=history(1)))
        with self.assertRaises(ERROR), storage.write_transaction(c):
            storage.insert_release(c, dict(release(2, body=history(2)), source=b'invalid'))
        meta, data = graph.latest(c, 'a')
        prepared = graph.prepare_publication(c, 'a', data, expected=meta)
        prepared[2][1]['depth'] = 3
        with self.assertRaisesRegex(ERROR, 'Broken graph ancestry'), storage.write_transaction(c):
            graph.commit_publication(c, 'a', meta, prepared)
        self.assertEqual(1, storage.verify(c))

    def test_prepared_chain_rechecked_after_snapshot_ends(self):
        c = self.database()
        with c:
            storage.insert_release(c, release(1, body=history(1)))
        with storage._snapshot(c):
            meta, data = graph.latest(c, 'a')
            plan = graph.prepare_publication(c, 'a', data, expected=meta)
        c.execute('drop trigger graph_release_no_update')
        with c:
            c.execute("update learning_graph_releases set payload=x'01'")
        with self.assertRaises(ERROR), storage.write_transaction(c):
            graph.commit_publication(c, 'a', meta, plan)
        self.assertEqual(1, c.execute('select count(*) from learning_graph_releases').fetchone()[0])

    def test_diagnosis_reuses_view_only_after_matching_complete_chain(self):
        with tempfile.TemporaryDirectory() as folder, closing(connect(Path(folder)/'graph.db')) as c:
            self.database().backup(c)
            for n in (1, 2):
                storage.insert_release(c, release(n, body=history(n)))
            c.commit()
            storage.diagnostic_view(c, 'a', 'unknown')
            with patch.object(storage, '_head', side_effect=AssertionError), patch.object(
                    storage, '_parse', side_effect=AssertionError):
                meta, _ = storage.diagnostic_view(c, 'a', 'unknown')
                self.assertEqual('a-2', meta['id'])
            c.execute('drop trigger graph_release_no_update')
            c.execute("update learning_graph_releases set payload=x'01' where version=1")
            with self.assertRaises(ERROR):
                storage.diagnostic_view(c, 'a', 'unknown')

    def test_partial_compression_respects_full_stream_cutoff(self):
        raw = b''.join(hashlib.sha256(str(i).encode()).hexdigest().encode() for i in range(5000))
        full = zlib.compress(raw, 3)
        cutoff = len(full)*4//5
        self.assertIsNone(storage._full_payload(raw, b'x'*cutoff))
        self.assertEqual(full, storage._full_payload(raw, b'x'*(cutoff+1)))
        # A highly repetitive prefix emits too little to decide. Finish the stream.
        repeated = b'a' * 300000
        self.assertEqual(zlib.compress(repeated, 3), storage._full_payload(repeated, b'x'*2000))
        c = self.database()
        text = diagnosis.dumps(dict(EMPTY, data=raw.decode()))
        storage.insert_release(c, release(1, body=text))
        with patch.object(storage, '_inflate', wraps=storage._inflate) as inflate:
            storage.insert_release(c, release(2, body=text))
            self.assertEqual([storage.MAX_PATCH], [x.args[1] for x in inflate.call_args_list])
        self.assertEqual(2, storage.verify(c))

    def test_probe_continues_after_highly_repetitive_first_block(self):
        raw = b'a' * (128*1024) + b''.join(
            hashlib.sha256(str(i).encode()).digest() for i in range(12000))
        stream = zlib.compressobj(3)
        self.assertLess(len(stream.compress(raw[:128*1024])), 5000)
        with patch.object(zlib, 'compressobj', return_value=unittest.mock.Mock(wraps=zlib.compressobj(3))) as make:
            self.assertIsNone(storage._full_payload(raw, b'x'*4000))
            self.assertGreater(make.return_value.compress.call_count, 1)
            make.return_value.flush.assert_not_called()

    def test_live_hint_is_checked_against_current_history(self):
        c = self.database()
        storage.insert_release(c, release(1, body=history(1)))
        meta, data = graph.latest(c, "a")
        data["revision"] = 2
        with patch.object(storage, "_chunks", wraps=storage._chunks) as chunks:
            graph.publish(c, "a", data, expected=meta)
            self.assertNotIn("learning_graph_heads", [call.args[1] for call in chunks.call_args_list])
        meta, data = graph.latest(c, "a")
        data["revision"] = 3
        with patch.object(storage, "_chunks", wraps=storage._chunks) as chunks:
            graph.publish(c, "a", data, expected=dict(meta, graph_json=history(9)))
            self.assertIn("learning_graph_heads", [call.args[1] for call in chunks.call_args_list])
        self.assertEqual(3, storage.verify(c))
        meta, data = graph.latest(c, "a")
        c.execute("drop trigger graph_release_no_update")
        c.execute("update learning_graph_releases set payload=x'01' where version=1")
        with self.assertRaises(ERROR):
            graph.publish(c, "a", data, expected=meta)

    def test_fast_tail_spans_roundtrip_different_lengths(self):
        base = history(1).encode()
        for change in (b'', b'x', b'y'*2048, b'z'*2049):
            raw = base[:-1] + change
            self.assertEqual(raw, storage.apply_patch(base, zlib.decompress(storage._patch(base, raw))))

    def test_delta_cutoff_uses_compressed_size_including_wire_header(self):
        # Two valid patches for identical bytes, just below and above the 80% cutoff.
        c = self.database()
        text = history(1)
        raw = text.encode()
        threshold = len(zlib.compress(raw, 3))*4//5
        header = struct.pack(">4sB32sQI", b"HSGP", 1, hashlib.sha256(raw).digest(), len(raw), 2)
        def encoded(n):
            return zlib.compress(header + struct.pack(">BQ", 1, n) + raw[:n]
                                 + struct.pack(">BQQ", 0, n, len(raw)-n), 3)
        low, high = 1, len(raw)-1
        while high-low > 1:
            mid = (low+high)//2
            if len(encoded(mid)) <= threshold:
                low = mid
            else:
                high = mid
        self.assertLessEqual(len(encoded(low)), threshold)
        self.assertGreater(len(encoded(high)), threshold)
        storage.insert_release(c, release(1, body=text))
        for n, length, codec in ((2, low, "delta-v1"), (3, high, "zlib-v1")):
            with patch.object(storage, "_patch", return_value=encoded(length)):
                storage.insert_release(c, release(n, body=text))
            self.assertEqual(codec, c.execute("select codec from learning_graph_releases where version=?",
                                              (n,)).fetchone()[0])
        self.assertEqual(3, storage.verify(c))

    def test_broken_middle_does_not_cross_schools_or_poison_next_checkpoint(self):
        c = self.database()
        for n in range(1, 10):
            for school in ("a", "b"):
                storage.insert_release(c, release(n, school, history(n, school)))
        c.commit()
        c.execute("pragma foreign_keys=off")
        c.execute("pragma ignore_check_constraints=on")
        c.execute("drop trigger graph_release_no_update")
        for damage in ("delete from learning_graph_releases", "update learning_graph_releases set depth=7",
                       "update learning_graph_releases set base_version=4",
                       "update learning_graph_releases set raw_sha256=zeroblob(32)",
                       "update learning_graph_releases set payload=x'01'",
                       "update learning_graph_releases set payload=(select payload from learning_graph_releases where id='b-4')"):
            with self.subTest(damage=damage):
                c.execute(damage+" where id='a-4'")
                with self.assertRaises(ERROR):
                    storage.get_release(c, "a", "a-8")
                with self.assertRaises(ERROR):
                    list(storage.iter_releases(c, "a"))
                with self.assertRaises(ERROR):
                    storage.verify(c)
                self.assertEqual(history(9, "a"), storage.get_release(c, "a", "a-9")["graph_json"])
                self.assertEqual(9, len(list(storage.iter_releases(c, "b"))))
                c.rollback()

    def test_head_fallback_never_repairs_on_read_or_masks_failed_verification(self):
        c = self.database()
        for n in (1, 2):
            storage.insert_release(c, release(n, body=history(n)))
        c.commit()
        for sql in ("delete from learning_graph_heads", "update learning_graph_heads set version=1",
                    "update learning_graph_heads set raw_bytes=zeroblob(length(raw_bytes))"):
            with self.subTest(sql=sql):
                c.execute(sql)
                changes = c.total_changes
                with self.assertLogs(level="WARNING"):
                    self.assertEqual(release(2, body=history(2)), graph.latest(c, "a")[0])
                self.assertEqual(changes, c.total_changes)
                with self.assertLogs(level="WARNING"), self.assertRaises(ERROR):
                    storage.verify(c)
                c.rollback()
        c.execute("drop trigger graph_release_no_update")
        c.execute("update learning_graph_releases set payload=x'01' where version=2")
        with self.assertRaises(ERROR):
            storage.get_release(c, "a", "a-2")
        with self.assertRaises(ERROR):
            storage.insert_release(c, release(3, body=history(3)))
        c.execute("delete from learning_graph_heads")
        with self.assertLogs(level="WARNING"), self.assertRaises(ERROR):
            graph.latest(c, "a")

    def test_healthy_head_cannot_mask_damage_or_allow_reuse_of_deleted_version(self):
        c = self.database()
        for n in (1, 2):
            storage.insert_release(c, release(n, body=history(n)))
        c.commit()
        c.execute("pragma foreign_keys=off")
        c.execute("drop trigger graph_release_no_update")
        for damage in ("update learning_graph_releases set payload=x'01' where version=1",
                       "delete from learning_graph_releases where version=2",
                       "delete from learning_graph_releases"):
            with self.subTest(damage=damage):
                c.execute(damage)
                with self.assertRaises(ERROR):
                    graph.latest(c, "a")
                with self.assertRaises(ERROR):
                    storage.insert_release(c, release(3))
                c.rollback()

    def test_session_release_must_belong_to_same_school(self):
        c = self.database()
        storage.insert_release(c, release(1))
        c.execute("insert into diagnostic_sessions(id,school_id) values('s','a')")
        for school, rid in (("a", None), ("a", "a-1"), ("a", "missing"), ("b", "a-1")):
            c.execute("update diagnostic_sessions set school_id=?,graph_release_id=?", (school, rid))
            if school == "b" or rid == "missing":
                with self.assertRaises(ERROR):
                    storage.verify(c)
            else:
                self.assertEqual(1, storage.verify(c))


@patch.dict(os.environ, HSP_GRAPH_WRITE_POLICY="")
class GraphBusinessTests(unittest.TestCase):
    def setUp(self):
        test_diagnosis.DiagnosisTests.setUp(self)
        self.addCleanup(self.c.close)
        self.school = self.user["school_id"]
        self.card_id = self.c.execute("select id from diagnostic_cards").fetchone()[0]
        self.teacher = dict(self.c.execute("select * from users where id='user-teacher-li'").fetchone())
        change_format(self.c, 20)

    def start_legacy(self):
        state = diagnosis.api(self.repo, self.user, "diagnosis-start",
                              dict(self.p, protocol_version=1, mode="deep"))["state"]
        diagnosis.api(self.repo, self.user, "diagnosis-event", dict(
            self.p, protocol_version=1, session_id=state["session_id"], cursor=0,
            event="answer", answer=0, request_key="first"))
        self.c.execute("update diagnostic_sessions set graph_mapping_json=null, graph_release_id=null")
        self.c.commit()

    def legacy_history(self):
        self.start_legacy()
        for n in range(1, 10):
            content = test_diagnosis.card()
            if n == 1:  # Same ID, title and first prompt, different nested content.
                content["steps"][-1]["hints"][-1] += "不同"
            if n == 9:
                content["title"] = "末版"
            mapping = dict(node_id=f"node-{n}", knowledge_id="k", status="approved")
            entry = dict(card=content, mappings=[mapping]*len(content["steps"]), status="approved")
            body = diagnosis.dumps(dict(EMPTY, cards={self.card_id: entry}))
            storage.insert_release(self.c, release(n, self.school, body))
        self.c.commit()

    def evidence(self):
        return regions.observations(self.c, self.school, [self.user["id"]])

    def test_exact_legacy_match_frozen_or_original_and_no_persistence(self):
        self.legacy_history()
        for protocol, title, mapping, expected in (
                (1, None, None, 2), (2, "受力检查", None, 2), (1, "末版", None, 9),
                (1, "从未发布", None, None), (1, None, "[]", None), (3, None, None, None)):
            with self.subTest(protocol=protocol, title=title, mapping=mapping):
                frozen = diagnosis.dumps(dict(test_diagnosis.card(), title=title)) if title else None
                self.c.execute("update diagnostic_sessions set protocol_version=?,effective_card_json=?,"
                               "graph_mapping_json=?", (protocol, frozen, mapping))
                self.c.commit()
                before = list(self.c.iterdump())
                statements = []
                self.c.set_trace_callback(statements.append)
                try:
                    evidence = self.evidence()
                finally:
                    self.c.set_trace_callback(None)
                self.assertEqual(before, list(self.c.iterdump()))
                if expected:
                    self.assertEqual([(f"{self.school}-{expected}", f"node-{expected}", False, True)],
                                     [(e["version"], e["node_id"], e["approved"], e["passed"]) for e in evidence])
                else:
                    self.assertEqual([], evidence)
                if protocol == 3 or mapping == "[]":
                    self.assertFalse(any("learning_graph_releases" in q.lower() for q in statements))

    def test_multiple_pending_sessions_keep_order_and_stop_before_corruption(self):
        self.legacy_history()
        for table, replacements in [
            ("diagnostic_sessions", dict(id="other", wrong_id="old", effective_card_json=None)),
            ("diagnostic_events", dict(id="other-event", session_id="other"))]:
            row = dict(self.c.execute(f"select * from {table}").fetchone(), **replacements)
            self.c.execute(f"insert into {table} ({','.join(row)}) values ({','.join('?'*len(row))})",
                           tuple(row.values()))
        last = diagnosis.dumps(dict(test_diagnosis.card(), title="末版"))
        self.c.execute("update diagnostic_sessions set effective_card_json=? where id!='other'", (last,))
        self.c.commit()
        statements = []
        self.c.set_trace_callback(statements.append)
        try:
            self.assertEqual(["node-9", "node-2"], [e["node_id"] for e in self.evidence()])
        finally:
            self.c.set_trace_callback(None)
        scans = [q for q in statements if "from learning_graph_releases" in q.lower() and "order by" in q.lower()]
        self.assertEqual(1, len(scans))
        self.c.execute("drop trigger graph_release_no_update")
        self.c.execute("update learning_graph_releases set raw_sha256=zeroblob(32) where version=4")
        with self.assertRaises(ERROR):
            self.evidence()
        self.c.execute("update diagnostic_sessions set effective_card_json=null")
        self.assertEqual(["node-2", "node-2"], [e["node_id"] for e in self.evidence()])
        self.assertEqual([], regions.observations(self.c, self.school, [self.user["id"]], assessment_ids=set()))

    def file_database(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)/"graph.db"
        dest = connect(self.path)
        self.addCleanup(dest.close)
        self.c.backup(dest)
        self.assertEqual("wal", dest.execute("pragma journal_mode").fetchone()[0])
        return dest

    def race(self, *operations):
        ready = threading.Barrier(len(operations), timeout=10)
        def run(operation):
            with closing(connect(self.path)) as c:
                ready.wait()
                return operation(c)
        with ThreadPoolExecutor(max_workers=len(operations)) as pool:
            return list(pool.map(run, operations))

    def review(self, c, version=1, title="受力检查", card_id=None):
        nodes = graph.catalog(c, self.school)
        targets = {kind+"_id": next(n["id"] for n in nodes if n["kind"] == kind)
                   for kind in ("knowledge", "ability", "literacy")}
        content = dict(test_diagnosis.card(), title=title)
        mappings = [dict(targets, name="合力", definition="力的矢量和") for _ in content["steps"]]
        try:
            return graph.api(PhysicsRepository(c), self.teacher, "graph-card-save", dict(
                card_id=card_id or self.card_id, card=content, mappings=mappings, version=version))["version"]
        except StateConflict:
            self.assertFalse(c.in_transaction)
            return "stale"

    def test_two_teachers_and_duplicate_candidate_on_wal(self):
        c = self.file_database()
        def candidate(conn):
            with conn:
                conn.execute("begin immediate")
                graph.prepare_candidate(PhysicsRepository(conn), self.card_id)
        self.race(candidate, candidate)
        self.assertEqual(1, storage.verify(c))
        release1, data = graph.latest(c, self.school)
        self.assertEqual("model-candidate", release1["source"])
        self.assertEqual("draft", data["cards"][self.card_id]["status"])
        self.assertFalse(any(n["kind"] == "objective" for n in graph.student_data(
            PhysicsRepository(c), self.user)["nodes"]))
        self.assertCountEqual([2, "stale"], self.race(self.review, self.review))
        candidate(c)  # Lost response and retry must not duplicate or overwrite approval.
        self.assertEqual(2, storage.verify(c))
        meta, data = graph.latest(c, self.school)
        self.assertEqual(("teacher-reviewed", self.teacher["id"]), (meta["source"], meta["author_id"]))
        self.assertEqual("approved", data["cards"][self.card_id]["status"])
        self.assertEqual([], c.execute("pragma foreign_key_check").fetchall())

    def test_teacher_candidate_race_preserves_committed_review_and_frozen_session(self):
        self.assertEqual(1, self.review(self.c, 0, "冻结版"))
        diagnosis.api(self.repo, self.user, "diagnosis-start", dict(self.p, protocol_version=1, mode="deep"))
        frozen = dict(self.c.execute("select * from diagnostic_sessions").fetchone())
        self.assertTrue(json.loads(frozen["graph_mapping_json"]))
        self.assertEqual(graph.latest(self.c, self.school)[0]["id"], frozen["graph_release_id"])
        c = self.file_database()
        def candidate(conn):
            return diagnosis.store_generated_card(PhysicsRepository(conn), self.w["question_id"],
                                                 {"new": 1}, test_diagnosis.card(), "model:local")
        outcome, new_id = self.race(self.review, candidate)
        self.assertIn(outcome, (2, 3))
        self.assertEqual(3, storage.verify(c))
        reviewed = graph.latest(c, self.school)[1]["cards"]
        self.assertEqual("draft", reviewed[new_id]["status"])
        self.assertEqual("受力检查", reviewed[self.card_id]["card"]["title"])
        self.assertEqual(frozen, dict(c.execute("select * from diagnostic_sessions").fetchone()))
        self.assertEqual("冻结版", graph.session_card(c, frozen)["title"])

    def test_different_teacher_cards_both_commit_and_stale_same_card_refuses(self):
        other = diagnosis.store_card(self.repo, self.w['question_id'], {'other': 1},
                                     test_diagnosis.card(), 'fixture')
        self.c.commit()
        c = self.file_database()
        first, second = self.race(lambda conn: self.review(conn, 0, '第一张'),
                                  lambda conn: self.review(conn, 0, '第二张', card_id=other))
        self.assertCountEqual([1, 2], [first, second])
        self.assertEqual('stale', self.review(c, 0, '旧的第一张'))
        cards = graph.latest(c, self.school)[1]['cards']
        self.assertEqual('第一张', cards[self.card_id]['card']['title'])
        self.assertEqual('第二张', cards[other]['card']['title'])
        self.assertEqual(2, storage.verify(c))

    def test_cached_card_does_not_share_mutable_state_or_hide_corruption(self):
        c = self.file_database()
        self.assertEqual(1, self.review(c, 0, '初版'))
        _, snapshot = storage.diagnostic_view(c, self.school, self.card_id)
        snapshot['cards'][self.card_id]['card']['title'] = '请求局部变更'
        _, snapshot = storage.diagnostic_view(c, self.school, self.card_id)
        self.assertEqual('初版', snapshot['cards'][self.card_id]['card']['title'])
        self.assertEqual(2, self.review(c, 1, '新版'))
        _, snapshot = storage.diagnostic_view(c, self.school, self.card_id)
        self.assertEqual('新版', snapshot['cards'][self.card_id]['card']['title'])
        with c:
            c.execute('drop trigger graph_release_no_update')
            c.execute('update learning_graph_releases set payload=zeroblob(length(payload)) where version=2')
        with self.assertRaises(ERROR):
            storage.diagnostic_view(c, self.school, self.card_id)

    def test_same_version_different_schools_stale_id_version_and_empty_base(self):
        self.c.execute("insert into schools(id,name,org_scope) values('second','second','single-school')")
        self.c.commit()
        c = self.file_database()
        def publish(school):
            def write(conn):
                with conn:
                    conn.execute("begin immediate")
                    return graph.publish(conn, school, EMPTY, expected=None)
            return write
        one, two = self.race(publish(self.school), publish("second"))
        meta, data = graph.latest(c, self.school)
        self.assertEqual(one, meta["id"])
        self.assertEqual(1, graph.latest(c, "second")[0]["version"])
        for stale in (None, dict(meta, id=two), dict(meta, version=2), graph.latest(c, "second")[0]):
            with self.assertRaises(StateConflict), c:
                c.execute("begin immediate")
                graph.publish(c, self.school, data, expected=stale)
        self.assertEqual(2, storage.verify(c))

    def test_long_read_busy_writer_disconnect_and_disk_full(self):
        reader = self.file_database()
        with closing(connect(self.path, busy_timeout_ms=5)) as writer:
            reader.execute("begin")
            self.assertIsNone(graph.latest(reader, self.school)[0])
            writer.execute("begin immediate")
            graph.publish(writer, self.school, EMPTY, expected=None)
            writer.commit()
            self.assertIsNone(graph.latest(reader, self.school)[0])
            reader.rollback()
            meta, _ = graph.latest(reader, self.school)
            self.assertEqual(1, meta["version"])
            reader.execute("begin immediate")
            with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                writer.execute("begin immediate")
            reader.rollback()
            writer.execute("begin immediate")
            graph.publish(writer, self.school, dict(EMPTY, x=1), expected=meta)
            self.assertTrue(writer.in_transaction)
        self.assertEqual(meta, graph.latest(reader, self.school)[0])
        pages = reader.execute("pragma page_count").fetchone()[0]
        reader.execute(f"pragma max_page_count={pages}")
        with self.assertRaises((sqlite3.OperationalError, ERROR)) as failure, reader:
            reader.execute("begin immediate")
            graph.publish(reader, self.school, dict(EMPTY, data="x"*1_000_000), expected=meta)
        cause = failure.exception.__cause__ or failure.exception
        self.assertIn("full", str(cause).lower())
        self.assertEqual(1, storage.verify(reader))
        self.assertEqual(meta, graph.latest(reader, self.school)[0])

    def test_head_write_abort_rolls_back_job_card_and_publication(self):
        self.c.execute("delete from diagnostic_cards")
        diagnosis.enqueue(self.repo, self.w["question_id"], self.data)
        self.c.executescript("""
            create trigger fail_head before insert on learning_graph_heads
            begin select raise(abort,'synthetic head failure'); end;
        """)
        before = list(self.c.iterdump())
        with self.assertRaises((sqlite3.IntegrityError, ERROR)), self.c:
            self.c.execute("begin immediate")
            diagnosis.store_card(self.repo, self.w["question_id"], self.data, test_diagnosis.card(), "model:local")
        self.assertEqual(before, list(self.c.iterdump()))
        self.assertEqual(0, storage.verify(self.c))

    def worker_database(self):
        c = self.file_database()
        with c:
            c.execute("delete from diagnostic_cards")
            diagnosis.enqueue(PhysicsRepository(c), self.w["question_id"], self.data)
            c.execute("""insert into provider_configs(id,school_id,provider_kind,provider_name,model_name,enabled)
                         values('local',?,'diagnosis','fixture','fixture',1)""", (self.school,))
        return c

    def run_worker_twice(self, generated):
        with patch.object(diagnosis, "provider", return_value={"model_name": "fixture"}), \
                patch.object(diagnosis, "generate", side_effect=generated) as generate:
            diagnosis.run_once(self.path)
            diagnosis.run_once(self.path)
            generate.assert_called_once()

    def test_worker_loses_lease_during_generation(self):
        for field, value in (("lease_token", "new-owner"), ("lease_until", "2000-01-01")):
            c = self.worker_database()
            def generated(repo, cfg, job):
                with c:
                    c.execute(f"update diagnostic_jobs set {field}=? where id=?", (value, job["id"]))
                return test_diagnosis.card()
            self.run_worker_twice(generated)
            self.assertEqual([], c.execute("select id from diagnostic_cards").fetchall())
            job = c.execute("select * from diagnostic_jobs").fetchone()
            if field == "lease_token":
                self.assertEqual("new-owner", job["lease_token"])
            else:
                self.assertEqual("lease_expired", job["error_code"])
            self.assertEqual(0, storage.verify(c))

    def test_generated_candidate_is_idempotent_when_writers_race(self):
        c = self.file_database()

        def candidate(conn):
            return diagnosis.store_generated_card(PhysicsRepository(conn), self.w['question_id'],
                                                  {'same': 1}, test_diagnosis.card(), 'model:fixture')

        first, second = self.race(candidate, candidate)
        self.assertEqual(first, second)
        self.assertEqual(1, storage.verify(c))
        self.assertIn(first, graph.latest(c, self.school)[1]['cards'])

    def test_candidate_reuses_snapshot_even_with_empty_tags_and_rechecks_before_write(self):
        with patch.object(graph, 'catalog', wraps=graph.catalog) as catalog, \
                patch.object(self.repo, 'get_question_tags', return_value=[]) as tags:
            card_id = diagnosis.store_generated_card(
                self.repo, self.w['question_id'], {'empty': 1}, test_diagnosis.card(), 'model:fixture')
        self.assertEqual((2, 2), (catalog.call_count, tags.call_count))
        self.assertIn(card_id, graph.latest(self.c, self.school)[1]['cards'])

    def test_candidate_reloads_changed_catalog_before_publishing(self):
        c = self.file_database()
        prepare = graph.prepare_publication

        def rename_after_read(*args, **kwargs):
            plan = prepare(*args, **kwargs)
            with closing(connect(self.path)) as writer, writer:
                writer.execute("update ability_tags set name=name||' changed' where id='ab-model-construction'")
            return plan

        with patch.object(graph, 'prepare_publication', side_effect=rename_after_read) as calls:
            with self.assertRaises(graph.PublicationAdvanced):
                diagnosis.store_generated_card(PhysicsRepository(c), self.w['question_id'],
                                               {'changed': 1}, test_diagnosis.card(), 'model:fixture')
        self.assertEqual(3, calls.call_count)
        self.assertEqual(0, storage.verify(c))
        self.assertEqual(1, c.execute('select count(*) from diagnostic_cards').fetchone()[0])

    def test_worker_rechecks_lease_after_preparing_publication(self):
        c = self.worker_database()
        prepare = graph.prepare_publication

        def prepare_then_move_lease(*args, **kwargs):
            plan = prepare(*args, **kwargs)
            with c:
                c.execute("update diagnostic_jobs set lease_token='new-owner'")
            return plan

        with patch.object(graph, 'prepare_publication', side_effect=prepare_then_move_lease):
            self.run_worker_twice(lambda *args: test_diagnosis.card())
        self.assertEqual('new-owner', c.execute('select lease_token from diagnostic_jobs').fetchone()[0])
        self.assertIsNone(c.execute('select id from diagnostic_cards').fetchone())
        self.assertEqual(0, storage.verify(c))

    def test_worker_does_not_repeat_generation_or_blame_model_on_storage_failure(self):
        c = self.worker_database()
        c.execute("""create trigger abort_head before insert on learning_graph_heads
                     begin select raise(abort,'synthetic storage error'); end""")
        self.run_worker_twice(lambda *args: test_diagnosis.card())
        job = c.execute("select status,error_code,attempts from diagnostic_jobs").fetchone()
        self.assertEqual(("failed", "diagnosis_storage_failed", 1), tuple(job))
        self.assertEqual([], c.execute("select id from diagnostic_cards").fetchall())
        self.assertEqual(0, storage.verify(c))


class BenchmarkTests(unittest.TestCase):
    def test_repeatable_growth_and_bounded_options(self):
        from scripts import benchmark_graph_storage as bench
        args = bench.options(["--versions", "1", "32", "1127"])
        self.assertEqual([1, 32, 1127], args.versions)
        self.assertEqual(15360, bench.options(["--versions", "1", "--size-kib", "15360"]).size_kib)
        with patch("sys.stderr"), self.assertRaises(SystemExit):
            bench.options(["--versions", "1127", "--size-kib", "15360"])
        rows = list(bench.publications(32, 65536, 1))
        sizes = [len(r["graph_json"].encode()) for r in rows]
        self.assertEqual(65536, sizes[-1])
        self.assertEqual(sorted(sizes), sizes)
        self.assertEqual(rows, list(bench.publications(32, 65536, 1)))
        self.assertNotEqual(rows[-1], list(bench.publications(32, 65536, 2))[-1])

    @patch.dict(os.environ)
    def test_same_input_business_and_wal_smoke(self):
        from scripts import benchmark_graph_storage as bench
        args = bench.options(["--versions", "3", "--size-kib", "16", "--cold", "0",
                              "--warmup", "0", "--reads", "1", "--writers", "2", "--backup", "--http-writes", "1"])
        digests = set()
        for variant in args.formats:
            result = bench.run_group(args, variant, 3, 1, 2)
            digests.add(result["manifest_sha256"])
            self.assertEqual(0, result["errors"])
            self.assertEqual(2, result["ms"]["transaction"]["n"])
            self.assertEqual(3, result["ms"]["random_by_id"]["n"])
            self.assertGreater(result["disk"]["wal_bytes_per_publish"], 0)
            self.assertIn("sqlite_restore", result["ms"])
            self.assertEqual(1, result["ms"]["http_teacher_write"]["n"])
            self.assertEqual(max(result["read_span_s"], result["write_span_s"]), result["concurrency_s"])
            for name in ("locked_read", "locked_publish", "commit"):
                self.assertEqual(args.writes, result["ms"][name]["n"])
        self.assertEqual(1, len(digests))

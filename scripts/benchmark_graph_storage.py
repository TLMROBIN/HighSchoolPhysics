"""Offline synthetic graph benchmark. One JSON line per independent group.

    python3 -B scripts/benchmark_graph_storage.py
    python3 -B scripts/benchmark_graph_storage.py --versions 1 --size-kib 15360
    python3 -B scripts/benchmark_graph_storage.py --versions 1 32 1127 --size-kib 15360 \
        --rounds 3 --warmup 20 --reads 1000 --heavy 30 --cold 30 \
        --readers 1 4 8 --writers 1 2 --writes 136 --max-mib 65536

--writes counts total additional publications, shared between writers. Use
--pace hourly or daily for uniform 136/h or 716/day spacing. Default is burst.
18/19/20 are raw/zlib/B8. 20-zlib and 20-b4 retain the direct-read head.
Cold = fresh Python process, OS cache uncontrolled. --http N also times N
loopback GETs per authenticated role. --http-writes N measures teacher saves.
Direct workers checkpoint between phases. HTTP keeps application connection defaults.
No source database, provider, server or persistent output is required.
"""
import argparse
import hashlib
import json
import math
import multiprocessing
import os
import platform
import random
import resource
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import zlib
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if __name__ in ("__main__", "__mp_main__"):
    sys.path.insert(0, str(ROOT))

from highschoolphysics import diagnosis, learning, learning_goals, learning_graph as graph
from highschoolphysics import learning_graph_storage as storage, learning_regions, student_learning
from highschoolphysics.db import connect, initialize_database, seed_demo_data
from highschoolphysics.repository import PhysicsRepository

MIB = 1 << 20
SCHOOL = "school-demo"
CARD = "bench-card"
TEACHER = "user-teacher-li"
STUDENT = "stu-1001"
KNOWLEDGE = "kn-pep2019-e1-c01-s01"
GOAL_CONTENT = {"actions": [{"kind": "model", "prompt": "研究对象是什么？"}]}
CLOCK = time.perf_counter
PACE = {"burst": 0, "hourly": 3600/136, "daily": 86400/716}
FORMATS = {"18": (18, "raw"), "19": (19, "zlib"), "20": (20, "b8"),
           "20-zlib": (20, "zlib"), "20-b4": (20, "b4")}


def check(condition, message):
    if not condition:
        raise RuntimeError(message)


def summary(samples):
    ordered = sorted(samples)
    n = len(ordered)
    return dict(n=n, **{f"p{p}": round(ordered[math.ceil(n*p/100)-1], 4) for p in (50, 95, 99)},
                max=round(ordered[-1], 4), total=round(sum(ordered), 4))


@contextmanager
def timed(stats, name):
    start = CLOCK()
    yield
    stats[name].append((CLOCK()-start)*1000)


def card(n):
    return dict(title=f"合力与加速度 {n}", steps=[
        dict(stage=stage, prompt="合力为零意味着什么？", options=["加速度为零", "每个力为零"],
             correct=0, explanation="合力决定加速度。", hints=["先确定研究对象。", "再看合力。"])
        for stage in diagnosis.STAGES])


def publications(count, final_bytes, seed):
    """Grow a stable prefix of cards and nodes. Keep only one logical version."""
    rng = random.Random(seed)
    nodes, cards = [], {}
    mappings = [dict(node_id=f"step-{i}", knowledge_id=KNOWLEDGE, status="approved")
                for i in range(len(diagnosis.STAGES))]
    binding = dict(goal_id="goal", knowledge_id=KNOWLEDGE, status="approved", source="fixture")
    goal = dict(name="研究对象", definition="指出受力物体", conditions="惯性系", status="approved")
    graph_data = dict(nodes=nodes, edges=[], cards=cards, pad="", shared_goals={"goal": goal},
                      adaptive_bindings={CARD: dict(content_hash=learning_goals.content_hash(GOAL_CONTENT),
                                                    bindings=[binding])})
    for n in range(1, count+1):
        target = max(4096, final_bytes*(count+24*n)//(25*count))
        cards[CARD] = dict(card=card(n), mappings=mappings, status="approved")
        graph_data["pad"] = ""
        size = len(diagnosis.dumps(graph_data).encode())
        while size < target:
            i = len(nodes)
            key = f"synthetic-{i:06}"
            # Approximate four objectives per card and a mix of repeated and unique UTF-8.
            extra = [dict(id=f"node-{i+j}", kind="objective", name=f"检查点 {i+j}", parent=KNOWLEDGE,
                          definition="合力与加速度的关系。" * 6, status="draft") for j in range(4)]
            entry = dict(card=card(i), status="draft", mappings=[
                dict(node_id=node["id"], knowledge_id=KNOWLEDGE, status="draft",
                     context="根据受力和运动状态分析合力与加速度。" * 30,
                     locator=rng.randbytes(512).hex())
                for node in extra])
            increase = (len(diagnosis.dumps(extra).encode()) - 2 + bool(nodes)
                        + len(diagnosis.dumps({key: entry}).encode()) - 1)
            if size + increase + 4 > target:
                break
            nodes.extend(extra)
            cards[key] = entry
            size += increase
        graph_data["pad"] = "x" * (target-size)
        body = diagnosis.dumps(graph_data)
        check(len(body.encode()) == target, "synthetic size mismatch")
        yield dict(id=f"bench-{n}", school_id=SCHOOL, version=n, graph_json=body,
                   author_id=None, source="model-candidate", created_at="2026-01-01T00:00:00+00:00")


def signature(row):
    return dict(row, graph_json=hashlib.sha256(row["graph_json"].encode()).hexdigest())


def seed(c, version):
    with closing(connect(":memory:")) as src:
        initialize_database(src)
        seed_demo_data(src)
        repo = PhysicsRepository(src)
        repo.resolve_review_item(TEACHER, "resp-1001-q2", "C", "核对")
        repo.grade_assessment(TEACHER, "assess-week-1", publish=True)
        learning.migrate(src)
        user = dict(src.execute("select * from users where id=?", (STUDENT,)).fetchone())
        wrong = student_learning.wrongs(repo, user)[0]
        qid = wrong["question_id"]
        data = diagnosis.question_input(repo, qid, snapshot=wrong["snapshot"])
        src.execute("insert into diagnostic_cards values(?,?,?,?,?,?,?,?)",
                    (CARD, SCHOOL, qid, diagnosis.fingerprint(data), diagnosis.dumps(data),
                     diagnosis.dumps(card(0)), "fixture", diagnosis.now()))
        trigger = src.execute("select sql from sqlite_master where name='graph_release_no_update'").fetchone()[0]
        src.execute("drop table learning_graph_releases")
        storage.create_schema(src, version)
        src.execute(trigger)
        src.execute("update app_schema_migrations set version=? where feature='connected_learning_graph'", (version,))
        src.commit()
        src.backup(c)
    storage.preflight(c)
    return user, dict(wrong_id=wrong["id"], question_id=qid, protocol_version=1, mode="deep")


def open_db(path):
    c = connect(path)
    c.execute("pragma wal_autocheckpoint=0")
    return c


def sample_disk(c, path, disk):
    files = [p.stat() for p in path.parent.iterdir()]
    disk["min_free_bytes"] = min(disk["min_free_bytes"], shutil.disk_usage(path.parent).free)
    disk["peak_allocated_bytes"] = max(disk["peak_allocated_bytes"], sum(s.st_blocks*512 for s in files))
    wal = Path(str(path)+"-wal")
    size = wal.stat().st_size if wal.exists() else 0
    disk["peak_wal_bytes"] = max(disk["peak_wal_bytes"], size)
    disk["wal_bytes"] += size
    check(c.execute("pragma wal_checkpoint(truncate)").fetchone()[0] == 0, "busy checkpoint")


def footprint(c, version):
    pragmas = ("page_size", "page_count", "freelist_count", "journal_mode", "synchronous",
               "busy_timeout", "cache_size", "wal_autocheckpoint")
    info = {k: c.execute("pragma "+k).fetchone()[0] for k in pragmas}
    try:
        info["object_bytes"] = dict(c.execute("""select name,count(*) * ? from dbstat
            where name like '%learning_graph_%' group by name""", (info["page_size"],)))
    except sqlite3.OperationalError:  # SQLite builds without SQLITE_ENABLE_DBSTAT_VTAB.
        info["object_bytes"] = None
    codec = "codec" if version >= 19 else "'raw-v1'"
    size = "length(cast(graph_json as blob))"
    if version >= 19:
        size = f"coalesce(length(payload),{size})"
    info["codecs"] = [dict(row) for row in c.execute(f"""select {codec} as encoding,
        count(*) as n,sum({size}) as bytes from learning_graph_releases group by 1""")]
    info["head_bytes"] = (c.execute("select sum(length(raw_bytes)) from learning_graph_heads").fetchone()[0]
                          if version == 20 else 0)
    return info


def fresh_call(function, *args):
    with ProcessPoolExecutor(1, mp_context=multiprocessing.get_context("spawn")) as pool:
        return pool.submit(function, *args).result()


def cold_latest(path, count):
    with closing(open_db(path)) as c:
        start = CLOCK()
        meta, _ = graph.latest(c, SCHOOL)
        elapsed = (CLOCK()-start)*1000
        check(meta["version"] == count, "cold read mismatch")
        return elapsed


def codec_samples(c, version, depths, expected, stats, repeat):
    """Isolate costs on our own checked fixture. Not a second end-to-end read."""
    # Compare identical bytes across formats. read_cases times deepest chains separately.
    tail = len(depths)-1
    fields = ("codec,coalesce(payload,cast(graph_json as blob))" if version >= 19
              else "'raw-v1',cast(graph_json as blob)")
    for _ in range(repeat):
        raw = None
        for i in range(tail-depths[tail], tail+1):
            with timed(stats, "sample_sql_payload"):
                codec, blob = c.execute(f"select {fields} from learning_graph_releases "
                                        "where school_id=? and version=?", (SCHOOL, i+1)).fetchone()
            if codec != "raw-v1":
                with timed(stats, "sample_inflate"):
                    blob = zlib.decompress(blob)
            if codec == "delta-v1":
                with timed(stats, "sample_patch"):
                    blob = storage.apply_patch(raw, blob)
            raw = blob
            with timed(stats, "sample_digest"):
                check(hashlib.sha256(raw).hexdigest() == expected[i]["graph_json"], "codec mismatch")
        with timed(stats, "sample_json"):
            data = storage._parse(raw.decode())
        with timed(stats, "sample_serialize"):
            encoded = diagnosis.dumps(data).encode()
        check(encoded == raw, "fixture serialization mismatch")
        if version >= 19:
            with timed(stats, "sample_compress"):
                packed = zlib.compress(encoded, 3)
            with timed(stats, "sample_roundtrip"):
                check(storage._inflate([packed], len(encoded)) == encoded, "roundtrip mismatch")


def read_cases(c, path, args, expected, stats, version):
    count = len(expected)
    queries = []
    c.set_trace_callback(queries.append)
    try:
        meta, _ = graph.latest(c, SCHOOL)
    finally:
        c.set_trace_callback(None)
    check(signature(meta) == expected[-1], "latest mismatch")
    plans = [row[3] for q in queries if "learning_graph_releases" in q.lower() and
             q.strip().lower().startswith("select") and "order by" in q.lower()
             for row in c.execute("explain query plan "+q)]
    check(any("SEARCH" in p and "school_id" in p for p in plans), "latest did not use school index")
    for _ in range(args.cold):
        stats["cold_latest"].append(fresh_call(cold_latest, path, count))
    for _ in range(args.warmup):
        graph.latest(c, SCHOOL)
    for _ in range(args.reads):
        with timed(stats, "latest"):
            row, _ = graph.latest(c, SCHOOL)
        check(row["id"] == meta["id"], "hot read mismatch")
    depths = ([r[0] for r in c.execute("select depth from learning_graph_releases order by version")]
              if version == 20 else [0]*count)
    maximum = max(depths)
    order = list(range(count))
    random.Random(args.seed).shuffle(order)
    for i in order:
        with timed(stats, "random_by_id"):
            row = storage.get_release(c, SCHOOL, expected[i]["id"])
        check(signature(row) == expected[i], "random history mismatch")
        if (i+1) % 8 == 0:
            stats["every_eighth"].append(stats["random_by_id"][-1])
        if maximum and depths[i] == maximum:
            stats["deepest_chain"].append(stats["random_by_id"][-1])
    with timed(stats, "ordered_scan_verify"):
        check([signature(r) for r in storage.iter_releases(c)] == expected, "sequential mismatch")
    codec_samples(c, version, depths, expected, stats, args.heavy)
    return plans, maximum


def http_cases(path, args, stats):
    from tests.http_support import LivePhysicsServer
    with LivePhysicsServer(path, seed=False) as server:
        for name, route, username, password, marker in (
                ("http_student", "/app?module=graph", "stu_1001", "student123", b"data-starmap"),
                ("http_teacher", "/teacher?module=graph", "teacher_li", "teacher123", b"data-graph-card")):
            code, cookie, _ = server.login(username, password)
            check(code == 303, "HTTP fixture login failed")
            for i in range(args.warmup + args.http):
                start = CLOCK()
                status, _, page = server.request("GET", route, headers={"Cookie": cookie})
                elapsed = (CLOCK() - start) * 1000
                check(status == 200 and marker in page, "HTTP graph page unavailable")
                if i >= args.warmup:
                    stats[name].append(elapsed)


def review_mappings(c):
    nodes = graph.catalog(c, SCHOOL)
    targets = {kind+"_id": next(n["id"] for n in nodes if n["kind"] == kind)
               for kind in ("knowledge", "ability", "literacy")}
    return [dict(targets, name="合力", definition="力的矢量和") for _ in diagnosis.STAGES]


def http_writes(c, path, count, repeat, stats):
    """Run after contention so the measured read/modify/write input is unaffected."""
    from tests.http_support import LivePhysicsServer
    with LivePhysicsServer(path, seed=False) as server:
        code, cookie, _ = server.login("teacher_li", "teacher123")
        check(code == 303, "HTTP fixture login failed")
        headers = {"Cookie": cookie, "Content-Type": "application/json",
                   "Origin": f"http://127.0.0.1:{server.address[1]}"}
        mappings = review_mappings(c)
        for i in range(repeat):
            payload = dict(version=count+i, card_id=CARD, card=card(count+i+1), mappings=mappings)
            body = json.dumps(payload).encode()
            with timed(stats, "http_teacher_write"):
                status, _, reply = server.request("POST", "/api/learning/graph-card-save", body, headers)
            check(status == 200 and json.loads(reply)["result"]["version"] == count+i+1,
                  "HTTP publication failed")


def business_cases(c, user, params, count, args, stats):
    repo = PhysicsRepository(c)
    teacher = dict(c.execute("select * from users where id=?", (TEACHER,)).fetchone())
    row = c.execute("select * from diagnostic_cards where id=?", (CARD,)).fetchone()
    goals, rid = learning_goals.session_mapping(c, row, GOAL_CONTENT)
    check(goals and goals[0].get("goal_id") == "goal" and rid == f"bench-{count}", "goal mapping mismatch")
    for name, run in (("student_page", lambda: graph.student_page(repo, user)),
                      ("teacher_page", lambda: graph.teacher_page(repo, teacher, {})),
                      ("goal_mapping", lambda: learning_goals.session_mapping(c, row, GOAL_CONTENT))):
        for _ in range(args.warmup):
            run()
        for _ in range(args.reads):
            with timed(stats, name):
                run()
    for _ in range(args.heavy):
        with c:
            c.execute("delete from diagnostic_sessions")
        with timed(stats, "diagnosis_start"):
            state = diagnosis.api(repo, user, "diagnosis-start", params)["state"]
        check(c.execute("select graph_release_id from diagnostic_sessions").fetchone()[0] == f"bench-{count}",
              "start did not pin latest")
    diagnosis.api(repo, user, "diagnosis-event", dict(params, session_id=state["session_id"],
                  cursor=0, event="answer", answer=0, request_key="bench"))
    for label, n in (("first", 1), ("middle", (count+1)//2), ("last", count), ("miss", 0)):
        with c:
            c.execute("update diagnostic_sessions set graph_mapping_json=null,graph_release_id=null,"
                      "effective_card_json=?", (diagnosis.dumps(card(n)),))
        for _ in range(args.heavy):
            with timed(stats, "legacy_"+label):
                evidence = learning_regions.observations(c, SCHOOL, [STUDENT])
            check([e["version"] for e in evidence] == ([f"bench-{n}"] if n else []), "legacy mismatch")
    mappings = review_mappings(c)
    for i in range(args.heavy):
        payload = dict(version=count+2*i, card_id=CARD, card=card(count+i+1), mappings=mappings)
        with timed(stats, "teacher_review"):
            graph.api(repo, teacher, "graph-card-save", payload)
        with timed(stats, "candidate"), c:
            c.execute("begin immediate")
            diagnosis.store_card(repo, params["question_id"], {"synthetic": i}, card(i), "model:fixture")
    return count + 2*args.heavy


def contention(path, args, readers, writers, count, stats):
    starts = []
    gate = threading.Barrier(readers+writers, action=lambda: starts.append(CLOCK()), timeout=30)
    def worker(index):
        samples = defaultdict(list)
        with closing(open_db(path)) as c:
            gate.wait()
            start = starts[0]
            if index < readers:
                seen = count
                for _ in range(args.reads):
                    with timed(samples, "concurrent_latest"):
                        row, _ = graph.latest(c, SCHOOL)
                    check(seen <= row["version"] <= count+args.writes, "non-monotone read")
                    seen = row["version"]
            else:
                for i in range(index-readers, args.writes, writers):
                    delay = start + i*PACE[args.pace] - CLOCK()
                    if delay > 0:
                        time.sleep(delay)
                    with timed(samples, "publish"):
                        with timed(samples, "lock_wait"):
                            c.execute("begin immediate")
                        with timed(samples, "transaction"):
                            with c:
                                with timed(samples, "locked_read"):
                                    meta, data = graph.latest(c, SCHOOL)
                                data.setdefault("writes", []).append(i)
                                with timed(samples, "locked_publish"):
                                    graph.publish(c, SCHOOL, data, source="model-candidate", expected=meta)
                                commit = CLOCK()
                            samples["commit"].append((CLOCK()-commit)*1000)
            return samples, CLOCK()-start
    with ThreadPoolExecutor(max_workers=readers+writers) as pool:
        results = list(pool.map(worker, range(readers+writers)))
    for samples, _ in results:
        for name, times in samples.items():
            stats[name].extend(times)
    return max(t for _, t in results[:readers]), max(t for _, t in results[readers:])


def validate(c, count):
    check(storage.verify(c) == count, "publication count mismatch")
    check(c.execute("pragma integrity_check").fetchone()[0] == "ok", "integrity_check")
    check(not c.execute("pragma foreign_key_check").fetchall(), "foreign_key_check")


def run_group(args, variant, count, readers, writers):
    # A new worker and private directory per group isolate peak RSS and all writes.
    version, policy = FORMATS[variant]
    os.environ["HSP_GRAPH_WRITE_POLICY"] = policy
    stats = defaultdict(list)
    wall, cpu = CLOCK(), time.process_time()
    with tempfile.TemporaryDirectory(prefix="graph-bench-") as root:
        path = Path(root)/"bench.db"
        free = shutil.disk_usage(root).free
        disk = dict(peak_allocated_bytes=0, peak_wal_bytes=0, wal_bytes=0, min_free_bytes=free)
        need = estimate_bytes(args, count)
        check(need <= min(args.max_mib*MIB, free), "insufficient temporary disk budget")
        with closing(open_db(path)) as c:
            user, params = seed(c, version)
            sample_disk(c, path, disk)
            expected = []
            raw_bytes = 0
            before = disk["wal_bytes"]
            for row in publications(count, args.size_kib*1024, args.seed):
                raw_bytes += len(row["graph_json"].encode())
                expected.append(signature(row))
                with timed(stats, "insert"), c:
                    c.execute("begin immediate")
                    storage.insert_release(c, row)
                if Path(str(path)+"-wal").stat().st_size >= 32*MIB:
                    sample_disk(c, path, disk)
            sample_disk(c, path, disk)
            disk.update(history_wal_bytes=disk["wal_bytes"]-before, history_db_bytes=path.stat().st_size,
                        history_allocated_bytes=path.stat().st_blocks*512)
            db = footprint(c, version)
            plans, db["max_depth"] = read_cases(c, path, args, expected, stats, version)
            if args.backup:
                with closing(sqlite3.connect(Path(root)/"backup.db")) as backup, \
                        closing(connect(Path(root)/"restore.db")) as restored:
                    with timed(stats, "sqlite_backup"):
                        c.backup(backup)
                    with timed(stats, "sqlite_restore"):
                        backup.backup(restored)
                    validate(restored, count)
                    check([signature(r) for r in storage.iter_releases(restored)] == expected, "restore mismatch")
                    sample_disk(c, path, disk)
            if args.http:
                http_cases(path, args, stats)
            current = business_cases(c, user, params, count, args, stats)
            sample_disk(c, path, disk)
            before = disk["wal_bytes"]
            read_span, write_span = contention(path, args, readers, writers, current, stats)
            elapsed = max(read_span, write_span)
            sample_disk(c, path, disk)
            disk["wal_bytes_per_publish"] = (disk["wal_bytes"]-before)/args.writes
            check(sorted(graph.latest(c, SCHOOL)[1]["writes"]) == list(range(args.writes)), "lost writes")
            validate(c, current+args.writes)
            if args.http_writes:
                http_writes(c, path, current+args.writes, args.http_writes, stats)
                sample_disk(c, path, disk)
                validate(c, current+args.writes+args.http_writes)
            check(disk["peak_allocated_bytes"] <= args.max_mib*MIB, "disk budget exceeded")
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return dict(schema=version, policy=policy, versions=count, readers=readers, writers=writers, raw_bytes=raw_bytes,
                manifest_sha256=hashlib.sha256(diagnosis.dumps(expected).encode()).hexdigest(),
                db=db, disk=disk, latest_plan=plans, cpu_s=time.process_time()-cpu, wall_s=CLOCK()-wall,
                peak_rss_bytes=rss if sys.platform == "darwin" else rss*1024, concurrency_s=elapsed,
                read_span_s=read_span, write_span_s=write_span,
                reads_s=readers*args.reads/read_span, writes_s=args.writes/write_span,
                concurrent_ops_s=(readers*args.reads+args.writes)/elapsed,
                hot_ms_per_1000=sum(stats["latest"])*1000/args.reads,
                ms={name: summary(values) for name, values in stats.items()}, errors=0)


def estimate_bytes(args, count):
    # Conservative raw upper estimate includes heads, uncheckpointed WAL and demo pages.
    size = args.size_kib*1024
    history = count*(size+16384)
    growth = (2*args.heavy+args.writes+args.http_writes)*(size+32768+args.heavy*8192)
    wal = min(32*MIB + 3*size, 2*history)
    return 16*MIB + history + 3*growth + wal + (2*history if args.backup else 0)


def options(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--formats", nargs="+", choices=FORMATS, default=["18", "19", "20"])
    p.add_argument("--versions", nargs="+", type=int, default=[1, 32])
    p.add_argument("--readers", nargs="+", type=int, choices=(1, 4, 8), default=[1])
    p.add_argument("--writers", nargs="+", type=int, choices=(1, 2), default=[1])
    p.add_argument("--pace", choices=PACE, default="burst")
    p.add_argument("--http", type=int, default=0, help="timed loopback GETs per role")
    p.add_argument("--http-writes", type=int, default=0, help="authenticated teacher POSTs after contention")
    p.add_argument("--backup", action="store_true", help="time SQLite backup and restore, without managed rotation")
    for key, default in dict(seed=20261226, rounds=1, warmup=1, reads=3, cold=1, heavy=1,
                             writes=2, size_kib=64, max_mib=256).items():
        p.add_argument("--"+key.replace("_", "-"), type=int, default=default)
    a = p.parse_args(argv)
    if not (0 <= a.http <= 10000 and 0 <= a.http_writes <= 716
            and 1 <= min(a.versions) <= max(a.versions) <= 1127 and 4 <= a.size_kib <= 30720
            and 1 <= a.rounds <= 100 and 0 <= a.warmup <= 10000 and 1 <= a.reads <= 100000
            and 0 <= a.cold <= 1000 and 1 <= a.heavy <= 1000 and max(a.writers) <= a.writes <= 716):
        p.error("invalid workload size, check --help")
    need = math.ceil(estimate_bytes(a, max(a.versions))/MIB)
    if need > a.max_mib:
        p.error(f"estimated temporary space {need} MiB exceeds --max-mib {a.max_mib}, reduce workload or raise budget")
    return a


def main():
    a = options()
    env = dict(python=platform.python_version(), sqlite=sqlite3.sqlite_version, zlib=zlib.ZLIB_RUNTIME_VERSION,
               platform=platform.system(), machine=platform.machine(), cpus=os.cpu_count(),
               commit=subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
               os_cache="uncontrolled", config=vars(a))
    if hasattr(os, "sysconf") and "SC_PHYS_PAGES" in os.sysconf_names:
        env["ram_bytes"] = os.sysconf("SC_PHYS_PAGES")*os.sysconf("SC_PAGE_SIZE")
    for n in a.versions:
        for r in a.readers:
            for w in a.writers:
                digest = None
                for i in range(a.rounds):
                    shift = i % len(a.formats)
                    for variant in a.formats[shift:]+a.formats[:shift]:
                        label = dict(variant=variant, versions=n, readers=r, writers=w, round=i+1)
                        try:
                            result = fresh_call(run_group, a, variant, n, r, w)
                            digest = digest or result["manifest_sha256"]
                            check(digest == result["manifest_sha256"], "different inputs across formats")
                        except Exception as exc:
                            print(json.dumps(dict(env, **label, errors=1, failure=type(exc).__name__)), flush=True)
                            raise
                        print(json.dumps({**env, **label, **result}, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()

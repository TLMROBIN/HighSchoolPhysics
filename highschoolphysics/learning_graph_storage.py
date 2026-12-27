"""Lossless logical publications. The caller owns the database transaction."""
import hashlib
import json
import logging
import os
import struct
import zlib
from copy import deepcopy
from threading import Lock
from contextlib import contextmanager

TABLE = 'learning_graph_releases'
FEATURE = 'connected_learning_graph'
COLUMNS = ('id', 'school_id', 'version', 'graph_json', 'author_id', 'source', 'created_at')
EXTRA = ('codec', 'payload', 'raw_size', 'raw_sha256')
MAX_RAW = 64 << 20
MAX_PAYLOAD = 65 << 20
CHUNK = 1 << 20


class GraphStorageError(RuntimeError):
    """No publication data in error messages or logs."""


def _check(ok, message='Invalid graph publication'):
    if not ok:
        raise GraphStorageError(message)


def schema_version(c):
    row = c.execute('select version from app_schema_migrations where feature=?', (FEATURE,)).fetchone()
    _check(row and row[0] in (18, 19, 20), 'Unsupported learning graph schema')
    return row[0]


def preflight(c, *, startup=True):
    names = {r[0] for r in c.execute("""select name from sqlite_master where name in
        ('app_schema_migrations','learning_graph_releases','learning_graph_heads','hsp_graph_migration')""")}
    _check('hsp_graph_migration' not in names, 'Incomplete storage migration')
    present = 'app_schema_migrations' in names and c.execute(
        'select 1 from app_schema_migrations where feature=?', (FEATURE,)).fetchone()
    if not present and TABLE not in names and 'learning_graph_heads' not in names:
        return
    _check(present and TABLE in names, 'Missing learning graph schema or marker')
    version = schema_version(c)
    info = list(c.execute('pragma table_xinfo(learning_graph_releases)'))
    cols = tuple(r[1] for r in info)
    expected = COLUMNS + (EXTRA if version >= 19 else ())
    if version == 20:
        expected += ('base_version', 'depth')
        _check(tuple(r[1] for r in c.execute('pragma table_info(learning_graph_heads)')) ==
               ('school_id', 'version', 'write_policy', 'chain_sha256', 'raw_bytes'), 'Invalid graph head schema')
    _check(cols == expected and ('learning_graph_heads' in names) == (version == 20),
           'Graph columns do not match marker')
    types = {'version': 'INTEGER', 'raw_size': 'INTEGER', 'payload': 'BLOB',
             'raw_sha256': 'BLOB', 'base_version': 'INTEGER', 'depth': 'INTEGER'}
    _check(all(r[2].upper() == types.get(r[1], 'TEXT') and not r[6] for r in info)
           and info[3][3] == (version == 18), 'Invalid graph column definition')
    _check(c.execute('pragma encoding').fetchone()[0] == 'UTF-8', 'Unsupported database encoding')
    if startup and version >= 19:
        _check(not c.execute("""select 1 from learning_graph_releases where codec is null
            or codec not in ('raw-v1','zlib-v1',?) limit 1""", ('delta-v1' if version == 20 else 'raw-v1',)).fetchone(), 'Unknown graph codec')


def create_schema(c, version):
    """Offline only. The cloner preserves the original trigger and migration metadata."""
    _check(version in (18, 19, 20), 'Unknown target')
    if version == 18:
        c.execute("""create table learning_graph_releases (
      id text primary key, school_id text not null references schools(id), version integer not null,
      graph_json text not null, author_id text references users(id), source text not null, created_at text not null,
      unique(school_id,version))""")
        return
    chain = ""
    codecs = "'zlib-v1'"
    if version == 20:
        chain = """base_version integer, depth integer not null check(typeof(depth)='integer'),
            foreign key(school_id,base_version) references learning_graph_releases(school_id,version),
            check((codec='delta-v1' and base_version is not null and base_version=version-1
                   and depth between 1 and 31)
               or (codec!='delta-v1' and base_version is null and depth=0)),"""
        codecs += ",'delta-v1'"
    c.execute(f"""create table learning_graph_releases (
        id text primary key not null, school_id text not null references schools(id),
        version integer not null check(typeof(version)='integer' and version>0),
        graph_json text, author_id text references users(id), source text not null, created_at text not null,
        codec text not null, payload blob,
        raw_size integer not null check(typeof(raw_size)='integer' and raw_size>0),
        raw_sha256 blob not null check(typeof(raw_sha256)='blob' and length(raw_sha256)=32),
        {chain}unique(school_id,version),
        check((codec='raw-v1' and typeof(graph_json)='text' and payload is null
               and length(cast(graph_json as blob))=raw_size)
           or (codec in ({codecs}) and graph_json is null and typeof(payload)='blob' and length(payload)>0)))""")

    if version == 20:
        c.execute("""create table learning_graph_heads (
            school_id text primary key not null, version integer not null,
            write_policy text not null check(write_policy in ('b4','b8','raw','zlib')),
            chain_sha256 blob not null check(typeof(chain_sha256)='blob' and length(chain_sha256)=32),
            raw_bytes blob not null check(typeof(raw_bytes)='blob' and length(raw_bytes)>0),
            foreign key(school_id,version) references learning_graph_releases(school_id,version))""")


@contextmanager
def write_transaction(c):
    if c.in_transaction:
        yield
    else:
        with c:
            c.execute('begin immediate')
            yield


@contextmanager
def _snapshot(c):
    own = not c.in_transaction
    if own:
        c.execute('begin')
    try:
        yield
    finally:
        if own:
            c.rollback()


def _reject_constant(_):
    raise GraphStorageError('Non-JSON numeric constant')


def _parse(text):
    try:
        value = json.loads(text, parse_constant=_reject_constant)
        _check(isinstance(value, dict))
        return value
    except (ValueError, RecursionError) as exc:
        raise GraphStorageError('Invalid graph JSON') from exc


def _inflate(chunks, limit):
    stream = zlib.decompressobj()
    parts = []
    remaining = limit
    try:
        for chunk in chunks:
            part = stream.decompress(chunk, remaining + 1)
            remaining -= len(part)
            _check(remaining >= 0 and not stream.unconsumed_tail and not stream.unused_data,
                   'Oversize or trailing compressed data')
            parts.append(part)
    except zlib.error as exc:
        raise GraphStorageError('Invalid compressed graph') from exc
    _check(stream.eof, 'Truncated compressed graph')
    return b''.join(parts)


def _chunks(c, table, column, key, size):
    if hasattr(c, 'blobopen'):
        with c.blobopen(table, column, key, readonly=True) as blob:
            _check(len(blob) == size)
            for _ in range(0, size, CHUNK):
                yield blob.read(CHUNK)
    else:  # Python 3.9/3.10
        for offset in range(0, size, CHUNK):
            yield c.execute(f'select substr(cast({column} as blob),?,?) from {table} where rowid=?',
                            (offset + 1, CHUNK, key)).fetchone()[0]


HEADER = struct.Struct('>4sB32sQI')
COPY = struct.Struct('>BQQ')
LITERAL = struct.Struct('>BQ')
MAX_PATCH = 80 << 20
MAX_OPS = 200_000


def apply_patch(base, patch):
    _check(HEADER.size <= len(patch) <= MAX_PATCH, 'Invalid patch size')
    magic, protocol, digest, size, count = HEADER.unpack_from(patch)
    _check(magic == b'HSGP' and protocol == 1 and digest == hashlib.sha256(base).digest()
           and 0 < size <= MAX_RAW and 0 < count <= MAX_OPS, 'Invalid patch header')
    out = bytearray()
    pos = HEADER.size
    for _ in range(count):
        _check(pos < len(patch))
        if patch[pos] == 0:
            _check(pos + COPY.size <= len(patch))
            _, offset, length = COPY.unpack_from(patch, pos)
            pos += COPY.size
            source = base
        else:
            _check(patch[pos] == 1 and pos + LITERAL.size <= len(patch))
            _, length = LITERAL.unpack_from(patch, pos)
            pos += LITERAL.size
            source, offset = patch, pos
            pos += length
        _check(0 < length <= size - len(out) and offset + length <= len(source), 'Invalid patch span')
        out.extend(memoryview(source)[offset:offset + length])
    _check(pos == len(patch) and len(out) == size, 'Invalid patch result')
    return bytes(out)


def _blocks(raw):
    # Prefer object boundaries. Splitting inside strings is safe for byte copies.
    start = 0
    while start < len(raw):
        end = raw.find(b'},', start + 2048, start + 16384)
        if end == -1:
            end = raw.find(b',', start + 2048, start + 16384)
        end = min(start + 16384, len(raw)) if end == -1 else end + 1
        yield start, raw[start:end]
        start = end


def _spans(base, raw):
    # For a small edit near the end, avoid indexing every block of both graphs.
    start = min(len(base), len(raw)) - 2048
    if start >= 16384 and abs(len(base) - len(raw)) <= 2048 and base.startswith(memoryview(raw)[:start]):
        return [(True, 0, start), (False, start, len(raw) - start)]

    # Hashes locate candidates, equality is always checked on original bytes.
    offsets = {hash(block): start for start, block in _blocks(base)}
    spans = []
    for pos, block in _blocks(raw):
        start = offsets.get(hash(block))
        copy = start is not None and base.startswith(block, start)
        if not copy:
            start = pos
        if spans and spans[-1][0] == copy and spans[-1][1] + spans[-1][2] == start:
            spans[-1][2] += len(block)
        else:
            spans.append([copy, start, len(block)])
    return spans


def _patch(base, raw):
    spans = _spans(base, raw)
    if len(spans) > MAX_OPS:
        return None
    wire = bytearray(HEADER.pack(b'HSGP', 1, hashlib.sha256(base).digest(), len(raw), len(spans)))
    for copy, start, length in spans:
        if copy:
            wire.extend(COPY.pack(0, start, length))
        else:
            wire.extend(LITERAL.pack(1, length))
            wire.extend(memoryview(raw)[start:start + length])
    return zlib.compress(wire, 3) if len(wire) <= MAX_PATCH else None


def _metadata(version):
    extra = ("""codec,raw_size,case when typeof(raw_sha256)='blob' and length(raw_sha256)=32
             then raw_sha256 end as digest,typeof(payload) as ptype,length(payload) as psize"""
             if version >= 19 else """'raw-v1' as codec,length(cast(graph_json as blob)) as raw_size,
             null as digest,'null' as ptype,null as psize""")
    extra += ',base_version,depth' if version == 20 else ',null as base_version,0 as depth'
    return f"""select rowid as rid,id,school_id,version,author_id,source,created_at,
        typeof(graph_json) as gtype,length(cast(graph_json as blob)) as gsize,{extra}
        from learning_graph_releases """


def _validate(row, version):
    _check(all(isinstance(row[k], str) for k in ('id', 'school_id', 'source', 'created_at'))
           and (row['author_id'] is None or isinstance(row['author_id'], str))
           and type(row['version']) is int and row['version'] > 0)
    _check(type(row['raw_size']) is int and 0 < row['raw_size'] <= MAX_RAW, 'Invalid graph size')
    if version >= 19:
        _check(row['digest'] is not None, 'Invalid graph digest')
    if row['codec'] == 'delta-v1':
        _check(version == 20 and row['base_version'] == row['version'] - 1
               and type(row['depth']) is int and 1 <= row['depth'] <= 7, 'Invalid graph ancestry')
    else:
        _check(row['base_version'] is None and row['depth'] == 0)
    if row['codec'] == 'raw-v1':
        _check(row['gtype'] == 'text' and row['gsize'] == row['raw_size'] and row['ptype'] == 'null')
    else:
        _check(row['codec'] in ('zlib-v1', 'delta-v1') and row['gtype'] == 'null'
               and row['ptype'] == 'blob' and 0 < row['psize'] <= MAX_PAYLOAD, 'Invalid graph codec or payload')


def _decode(c, row, base=None):
    if row['codec'] == 'raw-v1':
        raw = b''.join(_chunks(c, TABLE, 'graph_json', row['rid'], row['raw_size']))
    else:
        delta = row['codec'] == 'delta-v1'
        raw = _inflate(_chunks(c, TABLE, 'payload', row['rid'], row['psize']),
                       MAX_PATCH if delta else row['raw_size'])
        if delta:
            _check(base is not None, 'Missing graph base')
            raw = apply_patch(base, raw)
    _check(len(raw) == row['raw_size'] and
           (row['digest'] is None or hashlib.sha256(raw).digest() == row['digest']), 'Graph digest mismatch')
    return raw


def _logical(row, raw):
    try:
        text = raw.decode('utf-8')
    except UnicodeError as exc:
        raise GraphStorageError('Invalid graph UTF-8') from exc
    return {k: text if k == 'graph_json' else row[k] for k in COLUMNS}, _parse(text)


def _chain(c, row):
    if not row['depth']:
        yield row
        return
    first = row['version'] - row['depth']
    chain = c.execute(_metadata(20) + 'where school_id=? and version between ? and ? order by version',
                      (row['school_id'], first, row['version']))
    last = None
    for i, part in enumerate(chain):
        _validate(part, 20)
        _check(part['depth'] == i and part['version'] == first + i, 'Broken graph ancestry')
        last = part['id']
        yield part
    _check(last == row['id'], 'Missing graph ancestor')


def _rebuild(c, row):
    raw = None
    for part in _chain(c, row):
        raw = _decode(c, part, raw)
    return raw


def _chain_hash(c, row, prefix=None):
    # A healthy replica must not mask corrupted authoritative bytes. Hash
    # compressed spans without replaying patches on every latest read.
    # Extend only a prefix verified in this write transaction. Checkpoints
    # always start their own chain. Never carry digest state between reads.
    extend = prefix is not None and row['depth'] > 0
    if extend:
        _validate(row, 20)
    digest = prefix.copy() if extend else hashlib.sha256()
    for part in ((row,) if extend else _chain(c, row)):
        raw = part['codec'] == 'raw-v1'
        size = part['raw_size'] if raw else part['psize']
        digest.update(struct.pack('>QQQ', part['version'], part['raw_size'], size))
        digest.update(part['digest'])
        digest.update(part['codec'].encode())
        for data in _chunks(c, TABLE, 'graph_json' if raw else 'payload', part['rid'], size):
            digest.update(data)
    return digest


def _check_watermark(c, school, latest):
    highest = c.execute('select version from learning_graph_heads where school_id=?', (school,)).fetchone()
    _check(not highest or (latest and type(highest[0]) is int and highest[0] <= latest['version']),
           'Graph head is ahead of publication history')


def _head(c, row, chain_hash=None, expected=None):
    head = c.execute("""select rowid,typeof(raw_bytes),length(raw_bytes),
                        case when length(chain_sha256)=32 then chain_sha256 end from learning_graph_heads
                        where school_id=? and version=?""", (row['school_id'], row['version'])).fetchone()
    if head and head[1] == 'blob' and head[2] == row['raw_size'] and head[3] == (chain_hash if chain_hash is not None else _chain_hash(c, row).digest()):
        # Treat the caller's previous JSON only as a hint. The current chain and
        # digest must agree even when a caller retained it across transactions.
        if (isinstance(expected, dict) and expected.get('school_id') == row['school_id'] and expected.get('id') == row['id']
                and expected.get('version') == row['version'] and isinstance(expected.get('graph_json'), str)):
            raw = expected['graph_json'].encode('utf-8')
            if len(raw) == row['raw_size'] and hashlib.sha256(raw).digest() == row['digest']:
                return raw
        raw = b''.join(_chunks(c, 'learning_graph_heads', 'raw_bytes', head[0], head[2]))
        if hashlib.sha256(raw).digest() == row['digest']:
            return raw
    logging.getLogger(__name__).warning('Invalid graph head, using publication history')
    return None


def _release_row(c, version, school, release_id=None):
    query = _metadata(version) + 'where school_id=? '
    if release_id is None:
        row = c.execute(query + 'order by version desc limit 1', (school,)).fetchone()
        if version == 20:
            _check_watermark(c, school, row)
    else:
        row = c.execute(query + 'and id=?', (school, release_id)).fetchone()
    if row is not None:
        _validate(row, version)
    return row


def read(c, school, release_id=None):
    with _snapshot(c):
        version = schema_version(c)
        row = _release_row(c, version, school, release_id)
        if row is None:
            return None, {'nodes': [], 'edges': [], 'cards': {}}
        raw = _head(c, row) if version == 20 and release_id is None else None
        return _logical(row, raw if raw is not None else _rebuild(c, row))


_diagnosis_lock = Lock()
_diagnosis_cache = None


def diagnostic_view(c, school, card_id):
    """Reuse only parsed data. Every fresh diagnosis still verifies the authoritative bytes."""
    global _diagnosis_cache
    # Serialize preparation so a classroom wave cannot retain one large buffer per caller.
    with _diagnosis_lock:
        path = c.execute('pragma database_list').fetchone()[2]
        identity = None
        if path:
            try:
                file = os.stat(path)
                identity = (path, file.st_dev, file.st_ino)
            except OSError:
                pass
        with _snapshot(c):
            version = schema_version(c)
            row = _release_row(c, version, school)
            if row is None:
                return None, {'cards': {}}
            # Verify the actual payloads, including ancestors, on every B8 hit.
            # Only a verified miss needs to materialize the full head again.
            chain = _chain_hash(c, row).digest() if version == 20 else None
            raw = None if chain else _rebuild(c, row)
            key = None
            if identity and row['raw_size'] <= 16 << 20:
                key = (identity, school, version, row['id'], row['version'],
                       chain or row['digest'] or hashlib.sha256(raw).digest())
            hit = key is not None and _diagnosis_cache is not None and _diagnosis_cache[0] == key
            if not hit and chain:
                raw = _head(c, row, chain)
                if raw is None:
                    raw = _rebuild(c, row)
        if hit:
            graph = _diagnosis_cache[1]
        else:
            graph = _logical(row, raw)[1]
            graph = {'cards': graph['cards'], 'adaptive_bindings': graph.get('adaptive_bindings', {}),
                     'shared_goals': graph.get('shared_goals', {})}
            if key is not None:
                _diagnosis_cache = key, graph
        card = {'cards': {card_id: graph.get('cards', {}).get(card_id)},
                'adaptive_bindings': {card_id: graph.get('adaptive_bindings', {}).get(card_id)},
                'shared_goals': graph.get('shared_goals', {})}
        return {'id': row['id']}, deepcopy(card)


def get_release(c, school, release_id):
    return read(c, school, release_id)[0] if release_id is not None else None


def iter_graphs(c, school=None):
    version = schema_version(c)
    query = _metadata(version) + ('' if school is None else 'where school_id=? ')
    previous = raw = None
    for row in c.execute(query + 'order by school_id,version', () if school is None else (school,)):
        _validate(row, version)
        if row['depth']:
            _check(previous and row['school_id'] == previous['school_id']
                   and row['depth'] == previous['depth'] + 1 and row['base_version'] == previous['version'],
                   'Broken graph ancestry')
        raw = _decode(c, row, raw)
        previous = row
        yield _logical(row, raw)


def iter_releases(c, school=None):
    for row, _ in iter_graphs(c, school):
        yield row


def insert_graph(c, graph, **metadata):
    write_prepared(c, prepare_graph(c, graph, **metadata), check_base=False)


def prepare_graph(c, graph, *, expected=None, **metadata):
    """Only live publications start as objects. Imports keep their exact JSON."""
    _check(isinstance(graph, dict))
    try:
        text = json.dumps(graph, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)
    except (ValueError, TypeError, RecursionError) as exc:
        raise GraphStorageError('Invalid graph JSON') from exc
    return _prepare(c, dict(metadata, graph_json=text), None, None, generated=True, expected=expected)


def insert_release(c, row, *, rowid=None, policy=None):
    write_prepared(c, _prepare(c, row, rowid, policy, generated=False), check_base=False)


def _full_payload(raw, delta):
    """Return None if the patch is at most 80% of both raw and compressed size."""
    probe = 128 * 1024
    if delta and len(raw) > probe:
        # Bytes already emitted by this stream are a lower bound on its final size.
        encoder = zlib.compressobj(3)
        data = memoryview(raw)
        parts = []
        emitted = 0
        for offset in range(0, len(raw), probe):
            part = encoder.compress(data[offset:offset + probe])
            emitted += len(part)
            if len(delta) * 5 <= min(emitted, len(raw)) * 4:
                return None
            parts.append(part)
        parts.append(encoder.flush())
        payload = b''.join(parts)
    else:
        payload = zlib.compress(raw, 3)
    if delta and len(payload) < len(raw) and len(delta) * 5 <= len(payload) * 4:
        return None
    return payload


def _prepare(c, row, rowid, policy, *, generated, expected=None):
    version = schema_version(c)
    values = {k: row[k] for k in COLUMNS}
    text = values['graph_json']
    _check(isinstance(text, str) and 0 < len(text) <= MAX_RAW)
    raw = text.encode('utf-8')
    _check(len(raw) <= MAX_RAW, 'Graph exceeds size limit')
    if not generated:
        _parse(text)
    if rowid is not None:
        values['rowid'] = rowid
    if version >= 19:
        policy = policy or os.environ.get('HSP_GRAPH_WRITE_POLICY') or ('b8' if version == 20 else 'zlib')
        _check(policy in ('raw', 'zlib') or (version == 20 and policy in ('b8', 'b4')), 'Unsupported graph write policy')
        values.update(codec='raw-v1', payload=None, raw_size=len(raw), raw_sha256=hashlib.sha256(raw).digest())
    delta = None
    guard = None
    if version == 20:
        values.update(base_version=None, depth=0)
        previous = c.execute(_metadata(version) + 'where school_id=? order by version desc limit 1',
                             (row['school_id'],)).fetchone()
        _check_watermark(c, row['school_id'], previous)
        if previous:
            _validate(previous, version)
            _check(previous['version'] < row['version'], 'Graph versions must be appended')
            guard = _chain_hash(c, previous)
            base = _head(c, previous, guard.digest(), expected)
            if base is None:
                base = _rebuild(c, previous)
            same_policy = c.execute('select 1 from learning_graph_heads where school_id=? and version=? '
                                    'and write_policy=?', (row['school_id'], previous['version'], policy)).fetchone()
            if (same_policy and policy in ('b4', 'b8') and previous['version'] + 1 == row['version']
                    and previous['codec'] != 'raw-v1' and previous['depth'] < int(policy[1]) - 1):
                delta = _patch(base, raw)
    if version >= 19 and policy != 'raw':
        payload = _full_payload(raw, delta)
        if payload is None:
            _check(apply_patch(base, _inflate([delta], MAX_PATCH)) == raw)
            values.update(codec='delta-v1', graph_json=None, payload=delta,
                          base_version=previous['version'], depth=previous['depth'] + 1)
        elif len(payload) < len(raw):
            _check(len(payload) <= MAX_PAYLOAD and _inflate([payload], len(raw)) == raw)
            values.update(codec='zlib-v1', payload=payload, graph_json=None)
    return version, values, raw, policy, guard


def write_prepared(c, prepared, *, check_base=True):
    version, values, raw, policy, guard = prepared
    if check_base:
        _check(schema_version(c) == version, 'Graph storage format changed')
        if version == 20:
            row = c.execute(_metadata(20) + 'where school_id=? order by version desc limit 1',
                            (values['school_id'],)).fetchone()
            _check_watermark(c, values['school_id'], row)
            if row is not None:
                _validate(row, version)
            current = _chain_hash(c, row) if row is not None else None
            _check((current is None and guard is None) or
                   (current is not None and guard is not None and current.digest() == guard.digest()),
                   'Graph publication bytes changed while preparing write')
            if values['depth']:
                _check(row is not None and values['depth'] == row['depth'] + 1 and
                       values['base_version'] == row['version'], 'Broken graph ancestry')
            guard = current
    names = ','.join(values)
    slots = ','.join('?' for _ in values)
    before = c.total_changes if c.in_transaction else None
    c.execute(f'insert into learning_graph_releases ({names}) values ({slots})', tuple(values.values()))

    if version == 20:
        inserted = c.execute(_metadata(20) + 'where school_id=? and version=?',
                             (values['school_id'], values['version'])).fetchone()
        # Autocommit and side effects from triggers invalidate prefix reuse.
        prefix = guard if before is not None and c.total_changes == before + 1 else None
        checksum = _chain_hash(c, inserted, prefix).digest()
        c.execute("""insert into learning_graph_heads(school_id,version,write_policy,chain_sha256,raw_bytes)
            values(?,?,?,?,?)
            on conflict(school_id) do update set version=excluded.version,
                write_policy=excluded.write_policy,chain_sha256=excluded.chain_sha256,raw_bytes=excluded.raw_bytes""",
            (values['school_id'], values['version'], policy, checksum, raw))


def verify(c):
    with _snapshot(c):
        count = sum(1 for _ in iter_releases(c))
        if schema_version(c) == 20:
            heads = 0
            for school, latest in c.execute('select school_id,max(version) from learning_graph_releases group by school_id'):
                row = c.execute(_metadata(20) + 'where school_id=? and version=?', (school, latest)).fetchone()
                _check(_head(c, row) is not None, 'Invalid graph head')
                heads += 1
            _check(heads == c.execute('select count(*) from learning_graph_heads').fetchone()[0])
        if c.execute("select 1 from sqlite_master where name='diagnostic_sessions'").fetchone():
            _check(not c.execute("""select 1 from diagnostic_sessions s where s.graph_release_id is not null
                and not exists(select 1 from learning_graph_releases r where r.id=s.graph_release_id
                    and r.school_id=s.school_id) limit 1""").fetchone(), 'Dangling graph reference')
        return count

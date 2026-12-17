"""Student-selected weak knowledge tags, independent of teacher tags and diagnosis findings."""
import hashlib
import json
import re
from urllib.parse import quote

from .diagnosis import dumps, now
from .errors import InvalidRequest, StateConflict
from .exam_views import esc
from .repository import loads
from .wrong_causes import scope

MAX_TAGS = 20


def migrate(c):
    row = c.execute(
        "select version from app_schema_migrations where feature='student_weak_knowledge'"
    ).fetchone()
    if row and row[0] > 22:
        raise RuntimeError('Student weak knowledge schema is newer than this application')
    c.execute(
        '''create table if not exists student_weak_knowledge_events(
            student_id text not null references users(id),
            school_id text not null references schools(id),
            scope_key text not null,
            group_key text not null,
            sources_json text not null,
            revision integer not null,
            tag_ids_json text not null,
            request_key text not null,
            created_at text not null,
            primary key(student_id, scope_key, revision),
            unique(student_id, request_key)
        )'''
    )
    c.execute(
        '''create index if not exists idx_student_weak_knowledge_school_student
           on student_weak_knowledge_events(school_id, student_id, scope_key, revision)'''
    )
    c.execute(
        "insert or ignore into app_schema_migrations(feature, version) values('student_weak_knowledge', 22)"
    )
    c.commit()


def catalog(repo, user):
    from .question_bank import taxonomy

    items = taxonomy(repo, user)['knowledge']
    parent_ids = {t.get('parent_id') for t in items if t.get('parent_id')}
    ordered = sorted(items, key=lambda t: (t.get('stable_code') or t['id'], t['id']))
    result = []
    for t in ordered:
        path_text = t.get('path_text') or t['name']
        parts = [p.strip() for p in path_text.split(' / ') if p.strip()]
        book = parts[0] if len(parts) >= 2 else '本校知识点'
        chapter = parts[1] if len(parts) >= 3 else ''
        selectable = (t.get('level', 0) >= 2) or (t['id'] not in parent_ids)
        result.append(
            {
                'id': t['id'],
                'name': t['name'],
                'path_text': path_text,
                'book': book,
                'chapter': chapter,
                'aliases': t.get('aliases') or '',
                'level': t.get('level', 0),
                'stable_code': t.get('stable_code') or t['id'],
                'selectable': selectable,
            }
        )
    return result


def catalog_script(catalog_items):
    selectable = [t for t in catalog_items if t.get('selectable')] or list(catalog_items)
    payload = [
        {
            'id': t['id'],
            'name': t['name'],
            'path': t['path_text'],
            'book': t['book'],
            'chapter': t['chapter'],
            'aliases': t['aliases'],
        }
        for t in selectable
    ]
    encoded = (
        json.dumps(payload, ensure_ascii=False, separators=(',', ':'))
        .replace('<', '\\u003c')
        .replace('>', '\\u003e')
        .replace('&', '\\u0026')
    )
    return '<script type="application/json" data-weak-knowledge-catalog>%s</script>' % encoded


def _school_nodes(c, school_id):
    rows = c.execute(
        '''select id, parent_id, name, stable_code
           from knowledge_nodes
           where school_id=?
           order by stable_code, id''',
        (school_id,),
    ).fetchall()
    by_id = {r['id']: dict(r) for r in rows}
    paths = {}
    for nid in by_id:
        parts = []
        seen = set()
        curr = nid
        while curr in by_id and curr not in seen:
            seen.add(curr)
            parts.append(by_id[curr]['name'])
            curr = by_id[curr].get('parent_id')
        by_id[nid]['path_text'] = ' / '.join(reversed(parts))
        paths[nid] = by_id[nid]
    return paths


def suggested_tags(c, user, group, catalog_by_id):
    found = set()
    for w in group['members']:
        for t in w.get('tag_list', []):
            if t.get('tag_type') == 'knowledge' and t.get('tag_id') in catalog_by_id:
                found.add(t['tag_id'])
        for row in c.execute(
            "select tag_id from question_tags where question_id=? and tag_type='knowledge' and enabled=1",
            (w['question_id'],),
        ).fetchall():
            if row['tag_id'] in catalog_by_id:
                found.add(row['tag_id'])
    return [t for tid, t in catalog_by_id.items() if tid in found]


def state(c, user, group, nodes_by_id=None):
    key, _ = scope(group)
    row = c.execute(
        '''select revision, tag_ids_json
           from student_weak_knowledge_events
           where student_id=? and school_id=? and scope_key=?
           order by revision desc limit 1''',
        (user['id'], user['school_id'], key),
    ).fetchone()
    tag_ids = json.loads(row['tag_ids_json']) if row else []
    tags = []
    if tag_ids:
        if nodes_by_id is None:
            nodes_by_id = _school_nodes(c, user['school_id'])
        for tid in tag_ids:
            node = nodes_by_id.get(tid)
            if node:
                tags.append(
                    {
                        'id': tid,
                        'name': node['name'],
                        'path_text': node['path_text'],
                    }
                )
    return {
        'scope_key': key,
        'revision': row['revision'] if row else 0,
        'tag_ids': tag_ids,
        'tags': tags,
    }


def save(repo, user, p):
    # Caller holds the student-learning write transaction and validates the role.
    from .student_learning import group_for

    group = group_for(repo, user, p.get('wrong_id', ''))
    key, sources = scope(group)
    if p.get('scope_key') != key:
        raise StateConflict('这道错题的记录已变化，请刷新后再选')
    raw_ids = p.get('tag_ids')
    if (
        not isinstance(raw_ids, list)
        or len(raw_ids) > MAX_TAGS
        or any(not isinstance(x, str) or not x.strip() for x in raw_ids)
    ):
        raise InvalidRequest('请选择列表中的已有知识点标签（最多 %s 个）' % MAX_TAGS)

    rows = repo.conn.execute(
        '''select id, stable_code
           from knowledge_nodes
           where school_id=? and enabled=1 and deleted_at is null
           order by stable_code, id''',
        (user['school_id'],),
    ).fetchall()
    enabled_ids = {r['id'] for r in rows}
    order_index = {r['id']: idx for idx, r in enumerate(rows)}
    current = state(repo.conn, user, group)
    existing_ids = set(current['tag_ids'])

    if any(tid not in enabled_ids and tid not in existing_ids for tid in raw_ids):
        raise InvalidRequest('请选择本校已有的知识点标签')

    tag_ids = sorted(set(raw_ids), key=lambda tid: (order_index.get(tid, 10**9), tid))
    revision = p.get('revision')
    if type(revision) is not int or revision < 0:
        raise InvalidRequest('缺少有效的记录版本，请刷新')
    request_key = p.get('request_key')
    if not isinstance(request_key, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', request_key):
        raise InvalidRequest('缺少有效的提交标识')

    old = repo.conn.execute(
        'select * from student_weak_knowledge_events where student_id=? and request_key=?',
        (user['id'], request_key),
    ).fetchone()
    if old:
        if (
            old['scope_key'] != key
            or old['tag_ids_json'] != dumps(tag_ids)
            or old['revision'] != revision + 1
        ):
            raise StateConflict('重复请求内容不一致')
        return state(repo.conn, user, group)

    if current['revision'] != revision:
        raise StateConflict('此题的薄弱知识点已在另一页面更新，请刷新后再选')

    repo.conn.execute(
        'insert into student_weak_knowledge_events values(?,?,?,?,?,?,?,?,?)',
        (
            user['id'],
            user['school_id'],
            key,
            group['key'],
            sources,
            revision + 1,
            dumps(tag_ids),
            request_key,
            now(),
        ),
    )
    return state(repo.conn, user, group)


def panel(repo, user, group, catalog_items=None, variant='wrong'):
    if catalog_items is None:
        catalog_items = catalog(repo, user)
    catalog_by_id = {t['id']: t for t in catalog_items}
    current = state(repo.conn, user, group)
    suggested = suggested_tags(repo.conn, user, group, catalog_by_id)
    selected_set = set(current['tag_ids'])

    chips = list(suggested)
    seen = {t['id'] for t in chips}
    for t in current['tags']:
        if t['id'] not in seen:
            chips.append(t)
            seen.add(t['id'])

    if chips:
        chips_html = ''.join(
            '<button type="button" class="weak-knowledge-chip" data-tag-id="%s" aria-pressed="%s" title="%s">'
            '<span class="weak-knowledge-check" aria-hidden="true">✓</span><span>%s</span></button>'
            % (
                esc(t['id']),
                'true' if t['id'] in selected_set else 'false',
                esc(t['path_text']),
                esc(t['name']),
            )
            for t in chips
        )
    else:
        chips_html = (
            '<p class="weak-knowledge-empty" data-weak-knowledge-empty>'
            '本题暂未关联知识点，可在下方从已有标签中选择。</p>'
        )

    status = (
        '已标记薄弱知识点：' + '、'.join(t['name'] for t in current['tags'])
        if current['tags']
        else '尚未标记薄弱知识点'
    )
    heading_suffix = '（可选）' if variant == 'diagnosis' else ''
    search_id = 'wk-search-%s-%s' % (
        esc(variant),
        hashlib.sha256((str(group['id']) + ':' + current['scope_key']).encode()).hexdigest()[:10],
    )
    return (
        '<section class="weak-knowledge weak-knowledge-%s" data-weak-knowledge="%s" '
        'data-scope-key="%s" data-revision="%s" data-selected-ids="%s" data-suggested-ids="%s" '
        'aria-label="主动标记薄弱知识点">'
        '<h4>主动标记薄弱知识点%s</h4>'
        '<p>点选本题涉及的知识点，或从已有知识点标签中搜索补充，点选即保存，再点取消。仅记录你的自我判断，不影响作答与重做结果。</p>'
        '<div class="weak-knowledge-chips" data-weak-knowledge-chips>%s</div>'
        '<details class="weak-knowledge-picker" data-weak-knowledge-picker>'
        '<summary>从已有知识点标签中选择</summary>'
        '<div class="weak-knowledge-browser">'
        '<label for="%s">搜索已有知识点</label>'
        '<input id="%s" type="search" data-weak-knowledge-search '
        'placeholder="输入关键词，如：牛顿、受力、动能、电场" '
        'autocomplete="off" autocorrect="off" autocapitalize="none" spellcheck="false" maxlength="60">'
        '<div class="weak-knowledge-list" data-weak-knowledge-list></div>'
        '</div>'
        '</details>'
        '<p role="status" aria-live="polite">%s</p>'
        '</section>'
    ) % (
        esc(variant),
        esc(group['id']),
        esc(current['scope_key']),
        current['revision'],
        esc(dumps(current['tag_ids'])),
        esc(dumps([t['id'] for t in suggested])),
        heading_suffix,
        chips_html,
        search_id,
        search_id,
        esc(status),
    )


def marked_tags_for_student(c, user):
    rows = c.execute(
        '''select e.tag_ids_json
           from student_weak_knowledge_events e
           where e.school_id=? and e.student_id=?
             and not exists(
                 select 1 from student_weak_knowledge_events newer
                 where newer.student_id=e.student_id
                   and newer.school_id=e.school_id
                   and newer.scope_key=e.scope_key
                   and newer.revision>e.revision
             )''',
        (user['school_id'], user['id']),
    ).fetchall()
    ids = set()
    for row in rows:
        ids.update(loads(row['tag_ids_json'], []))
    if not ids:
        return []
    nodes = _school_nodes(c, user['school_id'])
    matched = [nodes[tid] for tid in ids if tid in nodes]
    matched.sort(key=lambda n: (n.get('stable_code') or n['id'], n['id']))
    return [(n['id'], n['path_text']) for n in matched]


def matches(c, user, group, selected):
    if not selected:
        return True
    ids = state(c, user, group)['tag_ids']
    if selected == 'marked':
        return bool(ids)
    if selected == 'unmarked':
        return not ids
    return selected in ids


def summary_for_starmap(
    c,
    school_id,
    peers,
    viewed,
    cutoff=None,
    active_wrong_ids=None,
    audience='student',
):
    if not peers:
        return {}
    if viewed:
        rows = c.execute(
            '''select e.student_id, e.scope_key, e.sources_json, e.tag_ids_json, e.created_at
               from student_weak_knowledge_events e
               where e.school_id=? and e.student_id=?
                 and not exists(
                     select 1 from student_weak_knowledge_events newer
                     where newer.student_id=e.student_id
                       and newer.school_id=e.school_id
                       and newer.scope_key=e.scope_key
                       and newer.revision>e.revision
                 )
               order by e.created_at desc, e.scope_key''',
            (school_id, viewed),
        ).fetchall()
    else:
        marks = ','.join('?' for _ in peers)
        rows = c.execute(
            '''select e.student_id, e.scope_key, e.sources_json, e.tag_ids_json, e.created_at
               from student_weak_knowledge_events e
               where e.school_id=? and e.student_id in (%s)
                 and not exists(
                     select 1 from student_weak_knowledge_events newer
                     where newer.student_id=e.student_id
                       and newer.school_id=e.school_id
                       and newer.scope_key=e.scope_key
                       and newer.revision>e.revision
                 )
               order by e.created_at desc, e.scope_key'''
            % marks,
            [school_id, *peers],
        ).fetchall()

    stamp = None
    if cutoff is not None:
        from .learning_regions import _stamp as stamp

    active_wrong_ids = active_wrong_ids or set()
    if viewed:
        result = {}
        for row in rows:
            if cutoff is not None and stamp(row['created_at']) < cutoff:
                continue
            tag_ids = loads(row['tag_ids_json'], [])
            if not tag_ids:
                continue
            sources = loads(row['sources_json'], [])
            wid = sources[0][0] if sources and isinstance(sources[0], list) and sources[0] else ''
            is_active = audience == 'student' and bool(wid and wid in active_wrong_ids)
            item = {
                'wrong_id': wid,
                'url': ('app?original=wrong&id=' + quote(wid) + '&back=starmap') if is_active else '',
                'active': is_active,
            }
            for tid in tag_ids:
                entry = result.setdefault(tid, {'count': 0, 'latest_at': row['created_at'], 'items': []})
                entry['count'] += 1
                if row['created_at'] > entry['latest_at']:
                    entry['latest_at'] = row['created_at']
                if len(entry['items']) < 12:
                    entry['items'].append(item)
        return result

    students_by_tag = {}
    marks_by_tag = {}
    for row in rows:
        if cutoff is not None and stamp(row['created_at']) < cutoff:
            continue
        tag_ids = loads(row['tag_ids_json'], [])
        if not tag_ids:
            continue
        for tid in tag_ids:
            students_by_tag.setdefault(tid, set()).add(row['student_id'])
            marks_by_tag[tid] = marks_by_tag.get(tid, 0) + 1
    return {
        tid: {'students': len(students), 'marks': marks_by_tag[tid]}
        for tid, students in students_by_tag.items()
    }

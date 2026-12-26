"""Student question seal, independent of trial or challenge configuration."""
import hashlib
import json
import re

from .question_content import snapshot_content, visible_question_asset_ids

def dump(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)

def digest(value):
    return hashlib.sha256(dump(value).encode()).hexdigest()

def normalized(text):
    return re.sub(r'\s+', '', re.sub(r'^\s*(?:第\s*)?\d+(?:[.．](?!\d)|[、)）])\s*', '', text or ''))

def figure_map(c, school, qid, doc, child, solution=False):
    result = {}
    for aid in visible_question_asset_ids(doc, child, include_solution=solution):
        row = c.execute('SELECT sha256 FROM document_assets WHERE school_id=? AND id=?', (school, aid)).fetchone()
        if row:
            result[aid] = row[0]
            continue
        row = c.execute("""SELECT png FROM exam_assets WHERE school_id=? AND id=? AND question_id=?
            AND student_id IS NULL AND assessment_id IS NULL""", (school, aid, qid)).fetchone()
        if row:
            result[aid] = hashlib.sha256(row[0]).hexdigest()
    return result

def family(c, school, qid, *, frozen=None, snapshot=None, revision=None, stems=None):
    """Use every defensible alias. Keep the historical stem and revision when supplied."""
    from . import question_bank
    q = c.execute("""SELECT q.*, b.group_id, g.current_revision_id, b.child_key
        FROM questions q LEFT JOIN question_content_bindings b ON b.question_id=q.id
        LEFT JOIN question_content_groups g ON g.id=b.group_id
        WHERE q.school_id=? AND q.id=?""", (school, qid)).fetchone()
    keys = {'q:' + qid}
    if not q:
        return keys
    if q['group_id']:
        keys.add('g:' + q['group_id'])
    number = (q['original_question_number'] or '').strip()
    if q['group_id']:
        parent = c.execute('SELECT document_json FROM question_content_revisions WHERE id=?', (q['current_revision_id'],)).fetchone()
        if parent:
            number = str(json.loads(parent[0]).get('number') or number).strip()
    if q['original_paper_id'] and number:
        keys.add('p:' + dump([q['original_paper_id'], number]))
    if number and (q['original_paper_id'] or q['parser_task_id']):
        for row in c.execute("""SELECT DISTINCT f.sha256 FROM document_files f WHERE f.school_id=? AND f.role='paper'
              AND (f.original_paper_id=? OR EXISTS (SELECT 1 FROM document_conversions p
                  WHERE p.document_file_id=f.id AND p.task_id=?))""", (school, q['original_paper_id'], q['parser_task_id'])):
            keys.add('f:' + dump([row[0], number]))
    if revision:
        historic = c.execute('SELECT group_id FROM question_content_revisions WHERE id=?', (revision,)).fetchone()
        if historic:
            keys.add('g:' + historic[0])
    if snapshot:
        original = c.execute('''SELECT r.group_id FROM snapshot_content_bindings b
            JOIN question_content_revisions r ON r.id=b.revision_id WHERE b.snapshot_id=?''', (snapshot['id'],)).fetchone()
        if original:
            keys.add('g:' + original[0])
        bound = snapshot_content(c, snapshot['id'], school)
        if bound:
            frozen = {'document_json': dump(bound['document']), 'child_key': bound.get('child_key') or '',
                      'revision_id': bound.get('revision_id')}
    if frozen or (not snapshot and q['current_revision_id']):
        if frozen:
            doc = json.loads(frozen['document_json'])
            child, rev = frozen.get('child_key') or '', frozen.get('revision_id')
        else:
            binding = question_bank.content(c, qid, school)
            doc, child, rev = binding['document'], binding['child_key'], binding['current_revision_id']
        historic = c.execute('SELECT group_id FROM question_content_revisions WHERE id=?', (rev,)).fetchone()
        if historic:
            keys.add('g:' + historic[0])
        unit = next((p for p in doc.get('children', []) if p['key'] == child), doc)
        figures = figure_map(c, school, qid, doc, child)
        def clean(text):
            return normalized(re.sub(r'asset:([A-Za-z0-9_-]+)', lambda m: figures.get(m[1], m[0]), text or ''))
        parts = [clean(doc.get('stem_md')), clean(unit.get('stem_md')) if child else '',
                 sorted(clean(o['markdown']) for o in unit.get('options', []))]
    else:
        source = snapshot or q
        options = json.loads(source['options_json'])
        parts = [normalized(source['stem']), '', sorted(normalized(value) for value in
                 (options.values() if isinstance(options, dict) else options))]
        if not snapshot and not frozen:
            images = [hashlib.sha256(r[0]).hexdigest() for r in c.execute("""SELECT png FROM exam_assets
                WHERE school_id=? AND question_id=? AND student_id IS NULL AND assessment_id IS NULL""", (school, qid))]
            if images:
                parts.append(sorted(images))
    if parts[0]:
        keys.add('s:' + digest(parts))
        if stems is not None:
            stems.add(parts[0])
    return keys


# Archived results are still published when their grading publication stands.
UNPUBLISHED = """(a.grading_status IS NOT 'published' OR
    coalesce(a.status,'') NOT IN ('已发布','published','已归档','archived'))"""


class StudentSeal:
    """Build only from a school's active embargo sources, once per list or request."""

    def __init__(self, c, school):
        self.c, self.school = c, school
        self.keys = set()
        self.current = {}
        self.groups = {}
        self.stems = set()
        for row in c.execute("""SELECT s.* FROM assessment_sessions a JOIN question_version_snapshots s
             ON s.assessment_id=a.id WHERE a.school_id=? AND """ + UNPUBLISHED, (school,)):
            self.keys.update(family(c, school, row['question_id'], snapshot=dict(row), stems=self.stems))
            self.keys.update(self.current_keys(row['question_id'], roots=True))
        for row in c.execute("""SELECT DISTINCT p.question_id FROM assessment_sessions a
             JOIN paper_questions p ON p.paper_id=a.paper_id WHERE a.school_id=? AND """ + UNPUBLISHED, (school,)):
            self.keys.update(self.current_keys(row[0], roots=True))

        self.numbers = {json.loads(key[2:])[1] for key in self.keys if key.startswith(('p:', 'f:'))}

    def current_keys(self, qid, *, roots=False):
        if qid not in self.current:
            self.current[qid] = family(self.c, self.school, qid, stems=self.stems if roots else None)
        return self.current[qid]

    def blocks(self, qid, *, snapshot=None, frozen=None, revision=None, listing=None):
        if not self.keys or not qid:
            return False
        if 'q:' + qid in self.keys:
            return True
        # A native list row without any matching stem or original number cannot
        # match a material alias. Avoid loading every bank question's document.
        if (listing is not None and not listing['group_id']
                and (listing['original_question_number'] or '').strip() not in self.numbers
                and normalized(listing['stem']) not in self.stems):
            return False
        aliases = self.current_keys(qid)
        if self.keys & aliases:
            return True
        for key in aliases:
            if key.startswith('g:') and self.blocks_group(key[2:]):
                return True
        return bool((snapshot or frozen or revision) and self.keys &
                    family(self.c, self.school, qid, snapshot=snapshot, frozen=frozen, revision=revision))

    def blocks_group(self, group_id):
        # A legacy group page renders shared material and all child prompts.
        if group_id not in self.groups:
            self.groups[group_id] = any(self.keys & self.current_keys(row[0]) for row in self.c.execute(
                """SELECT b.question_id FROM question_content_bindings b
                   JOIN question_content_groups g ON g.id=b.group_id
                   WHERE g.school_id=? AND b.group_id=?""", (self.school, group_id)))
        return self.groups[group_id]


def embargo(c, school):
    return StudentSeal(c, school).keys

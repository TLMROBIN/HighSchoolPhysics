import copy
import json
from pathlib import Path
import tempfile
import unittest

from scripts.hsp_wrong_book_history import (already_exported, build_index, filter_candidates,
                                            load_history, record)


class ExportHistoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.history = self.root / 'history'
        pdf = self.root / 'book.pdf'
        pdf.write_bytes(b'%PDF-1.7\nfixture artifact')
        self.manifest = self.root / 'manifest.json'
        self.catalog = self.root / 'catalog.json'
        self.manifest.write_text(json.dumps([dict(student_id='s1', name='A', class_name='13',
                                                  total=1, keys=['k1'], path=str(pdf), pages=2)]))
        self.catalog.write_text(json.dumps([dict(key='k1', exam_id='exam1', title='Exam', number='11',
                                                kind='experiment', rate=.6, units=[dict(
                                                    snapshot_id='snap1', question_id='q1', revision_id='r1')])]))

    def register(self):
        return record(self.manifest, self.catalog, self.history, 'batch1', 'Book', '2026-11-06')

    def test_record_is_idempotent_refuses_changes_and_checks_artifact(self):
        first, created = self.register()
        self.assertTrue(created)
        second, created = self.register()
        self.assertFalse(created)
        self.assertEqual(first, second)
        self.assertEqual(first['students'][0]['questions'][0]['local_number'], 1)
        (self.root / 'book.pdf').write_bytes(b'%PDF-1.7\nchanged')
        with self.assertRaisesRegex(ValueError, 'different contents'):
            self.register()
        (self.root / 'book.pdf').unlink()
        with self.assertRaises(FileNotFoundError):
            self.register()

    def test_exclusion_opt_in_per_student_and_keeps_candidate_order(self):
        self.register()
        questions = [dict(assessment_id='exam1', original_number='11', revision_id='new_revision'),
                     dict(snapshot_ids=['snap1']), dict(question_ids=['q1']),
                     dict(assessment_id='exam2', original_number='11'), dict(question_ids=['q2'])]
        candidates = dict(students=[dict(student_id='s1', questions=questions),
                                   dict(student_id='s2', questions=questions)])
        original = copy.deepcopy(candidates)
        included = filter_candidates(candidates, self.history)
        self.assertEqual(included['students'], candidates['students'])
        filtered = filter_candidates(candidates, self.history, True)
        self.assertEqual(filtered['history_filter']['removed_count'], 3)
        self.assertEqual(filtered['students'][0]['questions'], questions[3:])
        self.assertEqual(filtered['students'][1]['questions'], questions)
        self.assertEqual(candidates, original)

    def test_grouped_child_ids_and_batch_selection(self):
        self.register()
        index = build_index(load_history(self.history, ['batch1']))
        self.assertTrue(already_exported('s1', dict(units=[dict(question_id='q1', snapshot_id='new')]), index))
        self.assertFalse(already_exported('s2', dict(question_ids=['q1']), index))
        with self.assertRaisesRegex(ValueError, 'Unknown export batch'):
            load_history(self.history, ['missing'])

    def test_corrupt_history_fails_closed(self):
        self.register()
        path = self.history / 'batch1.json'
        data = json.loads(path.read_text())
        data['students'][0]['questions'][0]['original_number'] = '99'
        path.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, 'modified export history'):
            filter_candidates(dict(students=[]), self.history, True)


if __name__ == '__main__':
    unittest.main()

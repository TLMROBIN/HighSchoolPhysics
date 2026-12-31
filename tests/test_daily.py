import json
import os
import unittest
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

from highschoolphysics import daily, learning, learning_views, student_learning
from highschoolphysics.db import connect, initialize_database, seed_demo_data
from highschoolphysics.errors import InvalidRequest, StateConflict
from highschoolphysics.repository import PhysicsRepository


def ago(days):
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()


class DailyTaskTests(unittest.TestCase):
    def setUp(self):
        self.c = connect(':memory:'); initialize_database(self.c); seed_demo_data(self.c)
        self.repo = PhysicsRepository(self.c)
        self.repo.resolve_review_item('user-teacher-li', 'resp-1001-q2', 'C', '核对')
        self.repo.grade_assessment('user-teacher-li', 'assess-week-1', publish=True)
        learning.migrate(self.c)
        self.c.execute("update student_responses set created_at='2026-01-01T00:00:00+00:00',effective_from='2026-01-01T00:00:00+00:00'")
        self.c.commit()
        self.user = dict(self.c.execute("select * from users where id='stu-1001'").fetchone())
        self.other = dict(self.c.execute("select * from users where id='stu-1002'").fetchone())
        self.wid = 'wq-assess-week-1-stu-1002-q-fill-1'

    def tearDown(self):
        self.c.close()

    def bank_question(self, knowledge, stem):
        qid = self.repo.create_question('user-teacher-li', stem, {'A': '甲', 'B': '乙'}, {'answer': 'B'}, '解析',
                                        'single_choice', '测试', '高三', '', 'medium')['id']
        self.repo.confirm_question_tags('user-teacher-li', qid, knowledge_node_ids=[knowledge],
                                        ability_tag_ids=['ab-calculation'], literacy_tag_ids=[])
        return qid

    def redo_correct(self, days_ago):
        learning.api(self.repo, self.other, 'solution', dict(wrong_id=self.wid))
        learning.submit(self.repo, self.other['id'], dict(wrong_id=self.wid, unified='1', self_outcome='correct',
                                                          request_key='redo-%s' % days_ago))
        self.c.execute('update redo_attempts set submitted_at=? where student_id=?', (ago(days_ago), self.other['id']))
        self.c.commit()

    def progress(self):
        g = student_learning.group_for(self.repo, self.other, self.wid)
        return g['members'][0]['progress']

    def test_home_is_today_plan_and_plan_is_stable_for_the_day(self):
        page = learning_views.student(self.repo, self.user, {})
        self.assertIn('今日任务', page)
        self.assertIn('daily-tasks', page)
        self.assertIn('app?module=today', page)
        self.assertIn('back=today', page)
        self.assertIn('同班', page)
        self.assertIn('周末及假期不中断', page)
        row = self.c.execute('select items_json from student_daily_plans where student_id=?', (self.user['id'],)).fetchone()
        self.assertEqual({'choice': ['wq-assess-week-1-stu-1001-q-newton-1'], 'major': []}, json.loads(row[0]))
        learning_views.student(self.repo, self.user, {})
        self.assertEqual(1, self.c.execute('select count(*) from student_daily_plans where student_id=?', (self.user['id'],)).fetchone()[0])
        # Plans never touch first-attempt evidence.
        self.assertEqual(0, self.c.execute('select count(*) from redo_attempts').fetchone()[0])

    def test_home_only_calculates_difficulty_for_a_level_preference(self):
        calculate = student_learning.statistics
        with patch.object(student_learning, 'statistics', wraps=calculate) as difficulty:
            page = learning_views.student(self.repo, self.user, {})
            difficulty.assert_not_called()
        self.assertIn('<strong>0 / 1</strong>', page)
        self.assertNotIn('student-review-count', page)

        student_learning.api(self.repo, self.user, 'student-preferences', {'levels': ['未分级']})
        with patch.object(student_learning, 'statistics', wraps=calculate) as difficulty:
            page = learning_views.student(self.repo, self.user, {})
            difficulty.assert_called_once()
        self.assertNotIn('student-review-count', page)

    def test_empty_home_omits_zero_progress_and_stats(self):
        page = daily.render(self.repo, self.user, [], [], {})
        self.assertIn('今天没有到期的错题', page)
        self.assertNotIn('daily-progress', page)
        self.assertNotIn('daily-stats', page)
        self.assertNotIn('0 / 0', page)

    def test_streak_counts_answer_days_and_bridges_weekends_and_national_holidays(self):
        cases = [
            ('2026-12-10', ['2026-12-09', '2026-12-10'], 2),
            ('2026-12-14', ['2026-12-11'], 1),
            ('2026-12-14', ['2026-12-11', '2026-12-13', '2026-12-14'], 3),
            ('2026-12-15', ['2026-12-11'], 0),
            ('2026-12-15', ['2026-12-11', '2026-12-15'], 1),
            ('2027-01-04', ['2026-12-31', '2027-01-04'], 2),
            ('2027-02-15', ['2027-02-04', '2027-02-09', '2027-02-15'], 3),
            ('2026-10-08', ['2026-09-30'], 1),
            ('2025-10-09', ['2025-09-30', '2025-10-09'], 2),
            ('2027-06-10', ['2027-06-08'], 1),
            ('2027-09-16', ['2027-09-14'], 1),
            ('2026-01-05', ['2025-12-31'], 1),  # 调休上班的周日仍可跳过。
            ('2027-02-07', [], 0),
            ('2027-02-07', ['2027-02-07'], 1),
            ('2027-02-07', ['2027-02-08'], 0),
            ('0001-01-01', ['0001-01-01'], 1),
        ]
        with patch.dict(os.environ, {'HSP_PRACTICE_HOLIDAYS': ''}):
            for as_of, submissions, expected in cases:
                with self.subTest(as_of=as_of, submissions=submissions), \
                        patch.object(daily, 'today', return_value=date.fromisoformat(as_of)), \
                        patch.object(daily, '_activity_dates', return_value={date.fromisoformat(s) for s in submissions}):
                    self.assertEqual(expected, daily.streak(self.c, self.user['id']))

    def test_streak_accepts_configured_school_holidays(self):
        self.redo_correct(0)
        uid = self.other['id']
        self.c.execute("update redo_attempts set submitted_at='2027-01-18T12:00:00+08:00' where student_id=?", (uid,))
        self.c.commit()
        with patch.object(daily, 'today', return_value=date(2027, 1, 25)):
            with patch.dict(os.environ, {'HSP_PRACTICE_HOLIDAYS': 'invalid,2027-01-22..2027-01-19'}):
                self.assertEqual(0, daily.streak(self.c, uid))
            with patch.dict(os.environ, {'HSP_PRACTICE_HOLIDAYS': '2027-01-19, 2027-01-20..2027-01-22,invalid'}):
                self.assertEqual(1, daily.streak(self.c, uid))

    def test_daily_size_uses_class_setting_and_defaults_to_three(self):
        pol = learning.class_policy(self.c, self.user['class_id'])
        self.assertEqual(5, daily.size(self.c, self.user))
        self.assertEqual(1, pol['daily_major_limit'])
        self.assertEqual([1, 3, 7, 14, 30], pol['intervals'])
        self.assertFalse(pol['reset_on_wrong'])
        learning.api(
            self.repo,
            dict(self.c.execute("select * from users where id='user-teacher-li'").fetchone()),
            'settings',
            dict(
                class_id=self.user['class_id'],
                daily_choice_limit='8',
                daily_major_limit='2',
                review_intervals='1,2,5',
                reset_on_wrong='1',
            ),
        )
        updated = learning.class_policy(self.c, self.user['class_id'])
        self.assertEqual(8, daily.size(self.c, self.user))
        self.assertEqual(2, updated['daily_major_limit'])
        self.assertEqual([1, 2, 5], updated['intervals'])
        self.assertTrue(updated['reset_on_wrong'])

    def test_pick_puts_due_spaced_reviews_first_then_easiest_points(self):
        def group(gid, count, rate_key, created):
            w = dict(id=gid, personal=False, assessment_id='a', question_id=rate_key, created_at=created,
                     progress=dict(count=count, due='2026-01-05', available=True))
            return dict(id=gid, members=[w], anchor=w)
        groups = [group('hard', 0, 'q-hard', '2026-01-03'), group('easy', 0, 'q-easy', '2026-01-01'),
                  group('review', 1, 'q-review', '2026-01-01'), group('mid', 0, 'q-mid', '2026-01-02')]
        rates = {('a', 'q-hard'): 0.2, ('a', 'q-easy'): 0.9, ('a', 'q-mid'): 0.6}
        self.assertEqual(['review', 'easy', 'mid'], [g['id'] for g in daily.pick(groups, rates, 3)])
        self.assertEqual(['easy', 'mid', 'hard'], [g['id'] for g in daily.pick(groups, rates, 3, exclude={'review'})])

    def test_similar_requires_one_original_redo_and_counts_as_verification(self):
        similar = self.bank_question('kn-pep2019-r1-c02', '相似的练习题')
        self.bank_question('kn-pep2019-e1', '无关题目')
        with self.assertRaises(StateConflict):
            student_learning.api(self.repo, self.other, 'daily-similar', dict(wrong_id=self.wid, request_key='sim1'))
        self.redo_correct(3)
        self.assertEqual(1, self.progress()['count'])
        self.assertTrue(self.progress()['available'])
        page = learning_views.student(self.repo, self.other, {'module': ['today']})
        self.assertIn('换一道相似题复测', page)
        self.assertIn('间隔复测', page)
        result = student_learning.api(self.repo, self.other, 'daily-similar', dict(wrong_id=self.wid, request_key='sim1'))
        self.assertTrue(result['url'].endswith('&back=today'))
        again = student_learning.api(self.repo, self.other, 'daily-similar', dict(wrong_id=self.wid, request_key='sim1'))
        self.assertEqual(result, again)
        tid = result['url'].split('trial=')[1].split('&')[0]
        trial = student_learning.owned_trial(self.c, self.other, tid)
        self.assertEqual(similar, trial['question_id'])
        trial_page = learning_views.student(self.repo, self.other, {'trial': [tid], 'back': ['today']})
        self.assertIn('data-next="app?module=today"', trial_page)
        submitted = student_learning.api(self.repo, self.other, 'bank-submit', dict(trial_id=tid, answer='B'))
        self.assertEqual('correct', submitted['outcome'])
        student_learning.api(self.repo, self.other, 'bank-solution', dict(trial_id=tid))
        self.assertEqual(2, self.progress()['count'])
        self.assertFalse(self.progress()['available'])
        g = student_learning.group_for(self.repo, self.other, self.wid)
        self.assertTrue(daily.done_today(self.c, self.other['id'], g))
        page = learning_views.student(self.repo, self.other, {})
        self.assertIn('original=trial&amp;id=' + tid, page)
        self.assertIn('original=wrong&amp;id=' + self.wid, page)
        before = self.c.total_changes
        seen = learning_views.student(self.repo, self.other, dict(original=['trial'], id=[tid], back=['today']))
        self.assertIn('相似的练习题', seen)
        self.assertIn('查看对应原错题', seen)
        self.assertIn('<summary>查看参考答案与解析</summary>', seen)
        self.assertIn('<p>解析</p>', seen)
        self.assertEqual(before, self.c.total_changes)
        self.assertGreaterEqual(daily.streak(self.c, self.other['id']), 1)

    def test_similar_choice_with_solution_viewed_only_counts_as_practice(self):
        self.bank_question('kn-pep2019-r1-c02', '可查看解析的相似题')
        self.redo_correct(3)
        url = student_learning.api(self.repo, self.other, 'daily-similar', dict(wrong_id=self.wid, request_key='seen-similar'))['url']
        tid = url.split('trial=')[1].split('&')[0]
        student_learning.api(self.repo, self.other, 'bank-solution', dict(trial_id=tid))
        submitted = student_learning.api(self.repo, self.other, 'bank-submit', dict(trial_id=tid, answer='B'))
        self.assertEqual('correct', submitted['outcome'])
        self.assertEqual(1, self.progress()['count'])
        group = student_learning.group_for(self.repo, self.other, self.wid)
        self.assertTrue(daily.done_today(self.c, self.other['id'], group))

    def test_wrong_similar_attempt_restarts_the_cycle(self):
        self.bank_question('kn-pep2019-r1-c02', '相似的练习题')
        self.redo_correct(3)
        tid = student_learning.api(self.repo, self.other, 'daily-similar', dict(wrong_id=self.wid, request_key='sim2'))['url'].split('trial=')[1].split('&')[0]
        student_learning.api(self.repo, self.other, 'bank-submit', dict(trial_id=tid, answer='A'))
        # Default policy preserves prior correct count and marks next-day retry priority.
        self.assertEqual(1, self.progress()['count'])
        tomorrow = learning.datetime.now(learning.TZ).date() + learning.timedelta(days=1)
        p_tomorrow = learning.progress(self.c, dict(self.c.execute('select * from wrong_questions where id=?', (self.wid,)).fetchone()), today=tomorrow)
        self.assertTrue(p_tomorrow['retry_priority'])
        # If teacher turns reset_on_wrong=1, wrong attempt resets progress back to 0.
        teacher = dict(self.c.execute("select * from users where id='user-teacher-li'").fetchone())
        learning.api(self.repo, teacher, 'settings', dict(class_id=self.other['class_id'], daily_choice_limit='5', daily_major_limit='1', review_intervals='1,3,7,14,30', reset_on_wrong='1'))
        self.assertEqual(0, self.progress()['count'])

    def test_similar_unavailable_without_matching_bank_question(self):
        self.redo_correct(3)
        with self.assertRaises(StateConflict):
            student_learning.api(self.repo, self.other, 'daily-similar', dict(wrong_id=self.wid, request_key='sim3'))

    def test_daily_actions_are_scoped_to_the_student(self):
        with self.assertRaises(StateConflict):
            student_learning.api(self.repo, self.user, 'daily-similar', dict(wrong_id=self.wid, request_key='sim4'))
        with self.assertRaises(InvalidRequest):
            student_learning.api(self.repo, self.other, 'daily-similar', dict(wrong_id=self.wid, request_key='bad key!'))

    def test_more_only_after_current_tasks_are_done(self):
        learning_views.student(self.repo, self.other, {})
        self.assertEqual({'url': 'app?module=today'}, student_learning.api(self.repo, self.other, 'daily-more', dict(request_key='more1')))
        learning.api(self.repo, self.other, 'solution', dict(wrong_id=self.wid))
        learning.submit(self.repo, self.other['id'], dict(wrong_id=self.wid, unified='1', self_outcome='correct', request_key='today-redo'))
        page = learning_views.student(self.repo, self.other, {})
        self.assertIn('今天的目标已达标！', page)
        self.assertIn('今天的任务已全部完成', page)
        self.assertIn('今日已完成', page)
        self.assertEqual('app?module=today&empty=1', student_learning.api(self.repo, self.other, 'daily-more', dict(request_key='more2'))['url'])

    def test_practice_from_today_returns_to_today(self):
        page = learning_views.student(self.repo, self.user, {'practice': ['wq-assess-week-1-stu-1001-q-newton-1'], 'back': ['today']})
        self.assertIn('data-next="app?module=today&amp;completed=1"', page.replace('&completed', '&amp;completed'))

    def test_daily_cards_render_clickable_knowledge_and_ability_links(self):
        tags = [
            {'tag_type': 'knowledge', 'tag_id': 'kn-pep2019-r1-c02', 'name': '牛顿第二定律'},
            {'tag_type': 'ability', 'tag_id': 'ab-model-construction', 'name': '模型建构'},
        ]
        self.c.execute('update question_version_snapshots set tag_snapshot_json=?', (json.dumps(tags, ensure_ascii=False),))
        self.c.commit()
        with patch.object(student_learning, 'statistics', side_effect=AssertionError('daily must not recompute difficulty')):
            page = learning_views.student(self.repo, self.user, {'module': ['today']})
        self.assertIn('class="daily-tags"', page)
        self.assertIn('app?module=bank&amp;knowledge=kn-pep2019-r1-c02', page)
        self.assertIn('app?module=bank&amp;ability=ab-model-construction', page)

    def test_dual_track_daily_target_choice_or_major_cross_entry_shortage_and_retry(self):
        teacher = dict(self.c.execute("select * from users where id='user-teacher-li'").fetchone())
        # Add 6 choice wrongs + 1 solution (major) wrong for stu-1002 in a newly published assessment.
        q_major = self.repo.create_question(teacher['id'], '牛顿第二定律计算大题', {}, {'answer': '4 m/s^2'}, '解析', 'structured', '动力学', '高三', '', 'medium')['id']
        self.repo.confirm_question_tags(teacher['id'], q_major, knowledge_node_ids=['kn-pep2019-r1-c02'], ability_tag_ids=['ab-calculation'], literacy_tag_ids=[])
        q_choices = [self.bank_question('kn-pep2019-r1-c02', f'力学选择{i}') for i in range(1, 7)]
        aid = learning.api(self.repo, teacher, 'assessment', dict(title='选择与大题双轨测试', class_id=self.other['class_id'], questions=[q_major, *q_choices]))['url'].split('=')[1]
        students = self.c.execute(
            'select u.username from users u join assessment_participants p on p.student_id=u.id where p.assessment_id=?',
            (aid,),
        ).fetchall()
        records = []
        for (uname,) in students:
            wrong_student = uname == self.other['username']
            records.append(dict(student=uname, number='1', score=0 if wrong_student else 4, max_score=4))
            for idx in range(2, 8):
                records.append(dict(student=uname, number=str(idx), answer='A' if wrong_student else 'B'))
        prev = learning.api(self.repo, teacher, 'answers', dict(assessment_id=aid, records=records, request_key='dual-import'))
        learning.api(self.repo, teacher, 'answers', dict(assessment_id=aid, records=records, request_key='dual-import', confirm=True, preview_token=prev['preview_token']))
        learning.api(self.repo, teacher, 'publish', dict(assessment_id=aid))
        self.c.execute("update student_responses set effective_from='2026-01-01T00:00:00+00:00' where assessment_id=?", (aid,))
        self.c.commit()

        pol = daily.policy(self.c, self.other)
        def check_today(stu, all_g):
            due_g = student_learning.due_groups(self.repo, stu['id'], all_g, apply_preferences=False)
            comp = daily.today_completions(self.c, stu['id'], all_g)
            # Available pool = still due items + items completed today (when done items became waiting).
            av_c = sum(1 for g in due_g if daily.group_category(g) == 'choice' and g['id'] not in comp['done_ids']) + comp['done_choice']
            av_m = sum(1 for g in due_g if daily.group_category(g) == 'major' and g['id'] not in comp['done_ids']) + comp['done_major']
            return comp, daily.daily_status(comp['done_choice'], comp['done_major'], av_c, av_m, daily.policy(self.c, stu)), due_g

        all_wrongs = student_learning.group_wrongs(self.repo, self.other, include_mastered=True, include_deleted=True)
        comp0, st0, due_all = check_today(self.other, all_wrongs)
        self.assertEqual(5, pol['daily_choice_limit'])
        self.assertEqual(1, pol['daily_major_limit'])
        self.assertEqual('none', st0)

        # Doing 1 major question directly from wrong book (unified submit) satisfies the daily target!
        major_g = next(g for g in due_all if g['anchor']['question_id'] == q_major)
        learning.api(self.repo, self.other, 'solution', dict(wrong_id=major_g['id']))
        learning.submit(self.repo, self.other['id'], dict(wrong_id=major_g['id'], unified='1', self_outcome='correct', request_key='major-cross-1'))
        all_after_major = student_learning.group_wrongs(self.repo, self.other, include_mastered=True, include_deleted=True)
        comp_m, st_m, due_m = check_today(self.other, all_after_major)
        self.assertEqual(1, comp_m['done_major'])
        self.assertEqual('met', st_m)
        self.assertIn('status-met', daily.render(self.repo, self.other, all_after_major, due_m, {}))

        # Clear that attempt and verify 5 choices from wrong book also reach met, plus retry priority after a wrong attempt.
        self.c.execute('delete from redo_attempts where student_id=?', (self.other['id'],))
        self.c.execute('delete from student_daily_plans where student_id=?', (self.other['id'],))
        self.c.commit()
        choice_gs = [g for g in due_all if daily.group_category(g) == 'choice']
        # Wrong attempt yesterday on a single_choice item puts it first as retry_priority today.
        wrong_target = next(g for g in choice_gs if g['anchor']['question_id'] in q_choices)
        wrong_attempt = dict(wrong_id=wrong_target['id'], unified='1', answer='A', request_key='yest-wrong')
        learning.api(self.repo, teacher, 'settings', dict(class_id=self.other['class_id'], review_intervals='3,7', reset_on_wrong='1'))
        result = learning.submit(self.repo, self.other['id'], wrong_attempt)
        next_due = str(daily.today() + timedelta(days=3))
        self.assertEqual(next_due, result['progress']['due'])
        self.assertIn(next_due, result['progress_message'])
        learning.api(self.repo, teacher, 'settings', dict(class_id=self.other['class_id'], review_intervals='1,3,7,14,30'))
        self.c.execute("update redo_attempts set submitted_at=? where request_key='yest-wrong'", (ago(1),))
        self.c.commit()
        refreshed = student_learning.group_wrongs(self.repo, self.other, include_mastered=True, include_deleted=True)
        refreshed_due = student_learning.due_groups(self.repo, self.other['id'], refreshed, apply_preferences=False)
        picked = daily.pick([g for g in refreshed_due if daily.group_category(g) == 'choice'], {}, 5)
        self.assertEqual(wrong_target['id'], picked[0]['id'])

        other_retry = next(g for g in choice_gs if g is not wrong_target and g['anchor']['question_id'] in q_choices)
        learning.submit(self.repo, self.other['id'], dict(wrong_attempt, wrong_id=other_retry['id'], request_key='second-retry'))
        self.c.execute("update redo_attempts set submitted_at=? where request_key='second-retry'", (ago(1),))
        self.c.commit()
        learning.api(self.repo, teacher, 'settings', dict(class_id=self.other['class_id'], daily_choice_limit=1))
        refreshed = student_learning.group_wrongs(self.repo, self.other, include_mastered=True)
        refreshed_due = student_learning.due_groups(self.c, self.other['id'], refreshed, apply_preferences=False)
        plan = daily.plan(self.repo, self.other, refreshed, refreshed_due)
        self.assertEqual(1, len(plan['choice']))
        self.assertEqual(plan, daily.plan(self.repo, self.other, refreshed, refreshed_due))
        self.c.execute('delete from student_daily_plans where student_id=?', (self.other['id'],))
        self.c.commit()
        learning.api(self.repo, teacher, 'settings', dict(class_id=self.other['class_id'], daily_choice_limit=5))

        # Completing 5 distinct choices reaches daily target met.
        for idx, cg in enumerate(choice_gs[:5]):
            payload = dict(wrong_id=cg['id'], unified='1', request_key=f'ch-cross-{idx}')
            if cg['anchor']['kind'] in student_learning.CHOICE:
                payload['answer'] = 'B'
            else:
                learning.api(self.repo, self.other, 'solution', dict(wrong_id=cg['id']))
                payload['self_outcome'] = 'correct'
            learning.submit(self.repo, self.other['id'], payload)
        refreshed2 = student_learning.group_wrongs(self.repo, self.other, include_mastered=True, include_deleted=True)
        comp_c, st_c, due_c = check_today(self.other, refreshed2)
        self.assertEqual(5, comp_c['done_choice'])
        self.assertEqual('met', st_c)

        # Shortage exemption: when a student only has 1 due choice and 0 due major, finishing that 1 meets today's goal.
        user_wrongs = student_learning.group_wrongs(self.repo, self.user, include_mastered=True, include_deleted=True)
        _, _, user_due = check_today(self.user, user_wrongs)
        self.assertEqual(1, len(user_due))
        learning.api(self.repo, self.user, 'solution', dict(wrong_id=user_due[0]['id']))
        learning.submit(self.repo, self.user['id'], dict(wrong_id=user_due[0]['id'], unified='1', answer='B', request_key='shortage-one'))
        user_wrongs_after = student_learning.group_wrongs(self.repo, self.user, include_mastered=True, include_deleted=True)
        _, st_u, _ = check_today(self.user, user_wrongs_after)
        self.assertEqual('met', st_u)


if __name__ == '__main__':
    unittest.main()

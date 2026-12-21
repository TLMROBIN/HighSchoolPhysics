import copy
import io
import sqlite3
import zipfile
import hashlib
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from highschoolphysics import ingestion_pipeline as workflow
from highschoolphysics import document_worker, document_ingestion, question_bank
from highschoolphysics.db import connect, initialize_database, seed_demo_data
from highschoolphysics.repository import PhysicsRepository


def good_review(repo, actor, purpose, packet, provider_id=None):
    patches = []
    if purpose == 'answers':
        patches = [{'target': 'parent', 'field': 'answer_md', 'value': 'A'},
                   {'target': 'parent', 'field': 'analysis_md', 'value': '由原卷参考答案得选A。'}]
    return {'verdict': 'pass', 'reason': '逐项核对题号条件选项及对应原卷答案一致。',
            'checks': {key: True for key in ('number','stem','options','formulas','figures','children','answer','tags')},
            'patches': patches, 'resolved_issue_ids': [i['id'] for i in packet.get('issues', [])] if not purpose.startswith('watchdog') else []}


def converter(source_path, original_name, store, school_id, document_id, conversion_id, work_dir, **kwargs):
    if original_name.endswith('.pdf') and not kwargs.get('api_config', {}).get('api_token'):
        raise AssertionError('The PDF pipeline must provide cloud configuration')
    answer = 'answers' in original_name
    texts = ['1. 【答案】A\n【解析】牛顿第二定律。', '2. 【答案】A\n【解析】加速度增大。'] if answer else [
        '1. 根据牛顿第二定律，小车所受合力增大，则加速度如何变化？\nA. 增大\nB. 不变\nC. 减小\nD. 无法判断',
        '2. 小车质量不变，合力增大，则加速度如何变化？\nA. 增大\nB. 不变\nC. 减小\nD. 无法判断']
    blocks = [{'id': 'b'+str(n), 'type': 'paragraph', 'page': 1, 'column': 0, 'order': n,
        'bbox': [0,0,1,1], 'markdown': text, 'asset_ids': [], 'source_locator': {'kind':'pdf', 'page':1}, 'issues': []} for n,text in enumerate(texts)]
    return {'document': {'schema_version':1, 'document_id':document_id, 'conversion_id':conversion_id,
        'source_sha256':hashlib.sha256(source_path.read_bytes()).hexdigest(),
        'pages':[{'page':1,'width':100,'height':100,'rotation_applied':0}], 'blocks':blocks,'assets':[],'issues':[]},
        'markdown':'\n\n'.join(texts), 'manifest': {'method':'synthetic','issues':[],'formula_count':0},
        'assets':[], 'adapter_name':'test','adapter_version':'1', 'preview_pdf':b'%PDF-1.7 preview fixture', 'preview_converter':'test'}


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name); self.db = self.root/'app.sqlite3'; self.run = self.root/'run'
        c = connect(self.db); initialize_database(c); seed_demo_data(c)
        self.actor = 'user-teacher-li'
        repo=PhysicsRepository(c)
        admin=c.execute("select id from users where role='admin'").fetchone()[0]
        self.mineru=repo.save_provider_config(admin,'mineru_api','MinerU recording','pipeline','synthetic-token',
                                              'https://mineru.example.invalid',True)
        self.model=repo.save_provider_config(admin,'llm','Shared recording','test-model','synthetic-key',
                                             'https://llm.example.invalid/v1',True)
        self.initial_count = c.execute('select count(*) from questions').fetchone()[0]
        self.initial_papers = c.execute('select count(*) from papers').fetchone()[0]
        self.knowledge = c.execute("select id from knowledge_nodes where enabled=1 limit 1").fetchone()[0]
        c.close()
        files = {}
        for role in ('paper','answers'):
            path = self.root/(role+'.pdf'); path.write_bytes(b'%PDF-1.7\nsynthetic fixture '+role.encode())
            files[role] = {'path': str(path), 'sha256': workflow.digest_file(path)}
        self.paper = {'title': '固定流程测试', 'files': files, 'issues': [], 'expected_numbers':['1','2'], 'partial':False}
        workflow.create_run(self.run, self.db, self.actor, self.paper)

    def tag_proposal_receipt(self, entry):
        from PIL import Image

        receipt = self.audit_receipt(entry)
        for index, role in enumerate(('paper', 'answers')):
            file = self.run/'audit-pages'/role/'page-01.png'
            file.parent.mkdir(parents=True, exist_ok=True)
            Image.new('RGB', (2, 2), (index, 0, 0)).save(file)
            receipt['pages'][role] = [{'page': 1, 'page_image_sha256': workflow.digest_file(file)}]
        receipt['questions']=[{**q,'knowledge':[self.knowledge],'ability':[],'literacy':[]}
                              for q in entry['packet']['questions']]
        return receipt

    def audit_receipt(self, entry):
        return {'binding':entry['binding'],'reviewer':'fixture Agent',
                'note':'在已固定的原卷与解析页逐项复核了题文和当前核验项目。仅为自动测试夹具。',
                'pages':entry['packet'].get('required_pages') or
                        {role:[{'page':1,'page_image_sha256':'a'*64}] for role in entry['binding']['sources']},
                'verdict':'pass','checks':{k:True for k in ('number','stem','options','formulas','figures',
                                                          'children','answer','tags')}}

    def source_receipt(self, stage, entry):
        packet=entry['packet']
        binding=entry['binding']
        role='paper' if stage=='review_paper' else 'answers'
        result=good_review(None,None,role,packet)
        issues=[i['id'] for i in packet['issues'] if i['issue'].get('state')!='resolved'
                and i['issue'].get('severity') in ('review','blocking')
                and (role=='answers' or 'answer' not in i['issue'].get('code',''))]
        return {'item_id':binding['item_id'],'review_revision':binding['review_revision'],
                'document_sha256':binding['document_sha256'],'page':1,'page_image_sha256':'a'*64,
                'reviewer':'fixture Agent','note':'按原卷及解析页核对原题号、选项、题意及标准答案，本记录是测试夹具。',
                'paper_sha256':binding['sources']['paper']['source_sha256'],
                'preview_sha256':binding['sources'][role]['preview_sha256'],
                'resolved_issue_ids':issues,'patches':result['patches'],
                **({'answers_sha256':binding['sources']['answers']['source_sha256']} if role=='answers' else {})}

    def tick(self, reviewer=good_review):
        with workflow.locked(self.run):
            p = workflow.Pipeline(self.run, reviewer=reviewer)
            try:
                if reviewer and p.state['stage']=='generate_tags':
                    for entry in p.agent_packet()['items']:
                        p.accept_agent_tag_proposal(self.tag_proposal_receipt(entry))
                stage = p.tick()
            finally:
                p.close()
        if stage in ('wait_paper','wait_answers'):
            document_worker.run_once(self.db, converter=converter)
        return stage

    def advance(self, goal):
        for _ in range(100):
            stage = self.tick()
            if stage == goal:
                return
        self.fail('did not reach '+goal)

    def test_external_agent_batches_and_legacy_provider_cannot_call_model(self):
        from highschoolphysics import ingestion_model
        from highschoolphysics.llm import LLMProviderError
        from unittest.mock import Mock
        legacy=workflow.Pipeline(self.run); self.addCleanup(legacy.close)
        legacy.state.update(review_provider_id=self.model['id'],vision_provider_id=self.model['id'],
                            inflight={'key':'legacy','at':0})
        legacy.save()
        def pdf_adapter(*args, **kwargs):
            result=converter(*args, **kwargs)
            result.pop('preview_pdf')
            return result
        recorded=Mock(side_effect=pdf_adapter)
        with patch('urllib.request.urlopen',side_effect=AssertionError('unexpected model call')) as network, \
                patch.object(PhysicsRepository,'generate_llm_candidates',side_effect=AssertionError('formal tag API')):
            with self.assertRaisesRegex(LLMProviderError,'外部 Agent'):
                ingestion_model.review(legacy.repo,legacy.actor,'paper',{},self.model['id'])
            for _ in range(25):
                p=workflow.Pipeline(self.run)
                try:
                    stage=p.tick()
                    if stage in ('wait_paper','wait_answers'):
                        document_worker.run_once(self.db,converter=recorded)
                    if stage=='complete':
                        break
                    if not p.state.get('waiting_agent'):
                        continue
                    p.state['updated_at']=time.time()-800
                    workflow.atomic_json(p.path,p.state)
                    self.assertFalse(workflow.monitor(self.run)['stopped'])
                    packet_path=self.root/'agent-packet.json'
                    with patch('sys.argv',['ingestion_pipeline','agent-packet','--run',str(self.run),
                                            '--output',str(packet_path)]), patch('sys.stdout',new_callable=io.StringIO):
                        self.assertIsNone(workflow.main())
                    batch=json.loads(packet_path.read_text())
                    self.assertTrue(all(preview['preview_key'] is None for preview in batch['previews'].values()))
                    if stage=='review_paper':
                        self.assertEqual(2,len(batch['items']))
                        self.assertEqual(self.initial_count,p.conn.execute('select count(*) from questions').fetchone()[0])
                    handler={'review_paper':p.accept_agent_paper_review,'review_answers':p.accept_agent_answer_review,
                             'watchdog_content':p.accept_agent_audit,'generate_tags':p.accept_agent_tag_proposal,
                             'watchdog_tags':p.accept_agent_audit}[stage]
                    receipts=[]
                    for entry in batch['items']:
                        if stage.startswith('review_'):
                            receipt=self.source_receipt(stage,entry)
                        elif stage=='generate_tags':
                            receipt=self.tag_proposal_receipt(entry)
                        else:
                            receipt=self.audit_receipt(entry)
                            if stage == 'watchdog_tags':
                                receipt['reviewer'] = 'independent fixture reviewer'
                            bad=copy.deepcopy(receipt)
                            bad['binding']['review_revision']+=1
                            with self.assertRaisesRegex(workflow.Halt,'binding_changed'):
                                handler(bad)
                        receipts.append(receipt)
                    receipt_path=self.root/'agent-receipts.json'
                    workflow.atomic_json(receipt_path,receipts)
                    with patch('sys.argv',['ingestion_pipeline','agent-receipts','--run',str(self.run),
                                            '--receipt',str(receipt_path)]), patch('sys.stdout',new_callable=io.StringIO) as out:
                        self.assertEqual(0,workflow.main(),out.getvalue())
                    self.assertEqual(len(receipts),len(json.loads(out.getvalue())['accepted']))
                finally:
                    p.close()
            self.assertEqual('complete',stage)
            network.assert_not_called()
        self.assertEqual(2,recorded.call_count)
        for call in recorded.call_args_list:
            self.assertEqual(self.mineru['id'],call.kwargs['api_config']['provider_config_id'])
            self.assertEqual('https://mineru.example.invalid',call.kwargs['api_config']['api_endpoint'])
        self.assertEqual(0,legacy.conn.execute("select count(*) from provider_usage_events where provider_kind='llm'").fetchone()[0])

    def test_legacy_sample_must_receive_agent_audit_before_new_publication(self):
        self.advance('publish')
        p=workflow.Pipeline(self.run);self.addCleanup(p.close)
        self.assertTrue(p.state['watchdog_content_done'])
        self.assertEqual('watchdog_content',p.tick())
        self.assertEqual(p.state['sample'],p.state['waiting_agent']['item_ids'])
        self.assertEqual(self.initial_count,p.conn.execute('select count(*) from questions').fetchone()[0])
        for entry in p.agent_packet()['items']:
            p.accept_agent_audit(self.audit_receipt(entry))
        self.assertEqual('publish',p.tick())
        self.assertEqual('generate_tags',p.tick())

    def test_legacy_supervisor_resume_cannot_clear_provider_stop(self):
        p=workflow.Pipeline(self.run);self.addCleanup(p.close)
        p.halt('LLMProviderError:budget_blocked')
        args=['ingestion_pipeline','resume','--run',str(self.run),'--reason','resume legacy model stop']
        with patch('sys.argv',args), patch('sys.stdout',new_callable=io.StringIO) as out:
            self.assertEqual(2,workflow.main())
            self.assertIn('explicit_agent_handoff_required',out.getvalue())
        self.assertEqual('LLMProviderError:budget_blocked',json.loads((self.run/'STOP.json').read_text())['reason'])
        with patch('sys.argv',args+['--agent-handoff']), patch('sys.stdout',new_callable=io.StringIO):
            self.assertIsNone(workflow.main())
        self.assertFalse((self.run/'STOP.json').exists())

    def test_formal_model_tags_require_saved_publication_receipt(self):
        self.advance('generate_tags')
        p=workflow.Pipeline(self.run);self.addCleanup(p.close)
        item=p.items()[0]
        question_id=item['published_question_ids'][0]
        p.conn.execute('delete from import_item_publications where parsed_item_id=?',(item['id'],))
        with patch.object(PhysicsRepository,'_generate_model_candidate',side_effect=AssertionError('unexpected model call')):
            from highschoolphysics.llm import LLMProviderError
            with self.assertRaisesRegex(LLMProviderError,'尚未完成题库入库'):
                p.repo.generate_llm_candidates(self.actor,question_id)
        p.conn.rollback()

    def test_attach_historical_receipt_skips_grouping_and_rendering(self):
        self.advance("attach_answers")
        pipeline = workflow.Pipeline(self.run)
        self.addCleanup(pipeline.close)
        with patch("highschoolphysics.question_rendering.render_question", side_effect=AssertionError("rendered")):
            pipeline.tick()
        actions = pipeline.state["actions"]
        self.assertEqual(2, len(actions["attach_answers"]["payload"]["mappings"]))
        with patch.object(workflow.ingestion, "_answer_groups", side_effect=AssertionError("regrouped")):
            result = workflow.ingestion.attach_answers(
                pipeline.conn, pipeline.actor, pipeline.state["paper_task"], actions["attach_answers"]["payload"], self.db)
        self.assertEqual(2, len(result["attached"]))


    def test_end_to_end_and_restart_every_step(self):
        self.advance('complete')
        p = workflow.Pipeline(self.run)
        self.addCleanup(p.close)
        self.assertEqual(p.conn.execute('select count(*) from questions').fetchone()[0], self.initial_count+2)
        self.assertEqual(p.conn.execute('select count(*) from papers').fetchone()[0], self.initial_papers+1)
        qids = [qid for i in p.items() for qid in i['published_question_ids']]
        for qid in qids:
            self.assertEqual(p.repo.get_question(qid)['answer']['answer'], 'A')
            self.assertEqual(question_bank.tag_revision(p.conn,qid), 1)
        report = json.loads((self.run/'report.json').read_text())
        self.assertEqual(report['main_questions'], 2)
        self.assertEqual(report['scope'], 'question_bank_only')
        self.assertEqual(self.tick(), 'complete')

    def test_explicit_deferral_completes_other_questions_and_preserves_source(self):
        self.advance('review_paper')
        p=workflow.Pipeline(self.run); item=p.items()[1]
        original=copy.deepcopy(item['document'])
        p.defer_item(item['id'],'原始题目缺失一部分，暂不导入并保留原件')
        row=p.conn.execute('select disposition,document_json from parsed_question_items where id=?',(item['id'],)).fetchone()
        self.assertEqual(row['disposition'],'deferred')
        self.assertEqual(json.loads(row['document_json']),original)
        self.assertEqual(p.defer_item(item['id'],'原始题目缺失一部分，暂不导入并保留原件')['status'],'deferred')
        p.close()
        self.advance('complete')
        p=workflow.Pipeline(self.run); self.addCleanup(p.close)
        self.assertEqual(p.conn.execute('select count(*) from questions').fetchone()[0],self.initial_count+1)
        report=json.loads((self.run/'report.json').read_text())
        self.assertTrue(report['partial'])
        self.assertEqual(report['deferred_items'][0]['number'],'2')
        self.assertEqual(report['main_questions'],1)
        title=p.conn.execute('select title from papers where id=?',(p.state['publication']['paper_id'],)).fetchone()[0]
        self.assertIn('部分导入，待补第2题',title)

    def test_only_exclusively_deferred_block_can_bypass_conversion_blocker(self):
        self.advance('review_paper')
        p=workflow.Pipeline(self.run); self.addCleanup(p.close)
        first,second=p.items();p.defer_item(second['id'],'原卷该题公式无法转换，暂缓并保留原件')
        layout,manifest=p.layout(p.state['paper_task'])
        deferred_block=second['document']['source_spans'][0]['block_id']
        active_block=first['document']['source_spans'][0]['block_id']
        manifest['issues']=[{'severity':'blocking','code':'formula','field':deferred_block}]
        with patch.object(p,'layout',return_value=(layout,manifest)):
            self.assertEqual(len(p.validate_inventory()),1)
        manifest['issues'].append({'severity':'blocking','code':'formula','field':active_block})
        with patch.object(p,'layout',return_value=(layout,manifest)):
            with self.assertRaisesRegex(workflow.Halt,'blocking_conversion_issue'):
                p.validate_inventory()

    def test_answer_mapping_deferral_reconfirms_remaining_items(self):
        self.advance('attach_answers')
        p=workflow.Pipeline(self.run); item=p.items()[1]
        self.assertNotIn('attach_answers',p.state.get('actions',{}))
        p.defer_item(item['id'],'答案编号存在重复，整题暂缓以免错误匹配')
        self.assertEqual(p.state['stage'],'confirm_paper')
        p.close()
        self.advance('complete')
        p=workflow.Pipeline(self.run); self.addCleanup(p.close)
        self.assertEqual(p.state['report']['main_questions'],1)
        self.assertTrue(p.state['report']['partial'])
        self.assertGreaterEqual(len([k for k in p.state['actions'] if k.startswith('confirm_paper')]),2)

    def test_duplicate_answer_only_ignored_for_deferred_question(self):
        self.advance('review_paper')
        p=workflow.Pipeline(self.run); item=p.items()[1]
        p.defer_item(item['id'],'答案有重复编号，暂缓整题保留源文件')
        p.close();self.advance('attach_answers')
        p=workflow.Pipeline(self.run);self.addCleanup(p.close)
        original=workflow.ingestion._answer_groups
        def duplicate_active(*args,**kwargs):
            groups=original(*args,**kwargs);groups['1'].append(copy.deepcopy(groups['1'][0]));return groups
        with patch.object(workflow.ingestion,'_answer_groups',side_effect=duplicate_active):
            with self.assertRaisesRegex(workflow.Halt,'answer_mapping_incomplete_or_ambiguous'):
                p.tick()
        self.assertEqual(p.items()[0]['document']['answer_state'],'missing')
        def duplicate_deferred(*args,**kwargs):
            groups=original(*args,**kwargs);groups['2'].append(copy.deepcopy(groups['2'][0]));return groups
        with patch.object(workflow.ingestion,'_answer_groups',side_effect=duplicate_deferred):
            self.assertEqual(p.tick(),'review_answers')
        self.assertEqual(p.items()[0]['document']['answer_state'],'needs_review')

    def test_deferral_recovers_commit_before_checkpoint(self):
        self.advance('review_paper')
        p=workflow.Pipeline(self.run);item=p.items()[1];original_save=p.save
        def crash_after_commit():
            action=p.state.get('actions',{}).get('defer-'+item['id'],{})
            if 'result' in action:
                raise RuntimeError('simulated crash')
            original_save()
        p.save=crash_after_commit
        with self.assertRaisesRegex(RuntimeError,'simulated crash'):
            p.defer_item(item['id'],'原卷此题缺失，保存证据并暂缓后续导入')
        p.close()
        p=workflow.Pipeline(self.run);self.addCleanup(p.close)
        p.defer_item(item['id'],'原卷此题缺失，保存证据并暂缓后续导入')
        self.assertEqual(p.validate_inventory()[0]['document']['number'],'1')
        count=p.conn.execute("select count(*) from content_operation_keys where operation='defer_import_item'").fetchone()[0]
        self.assertEqual(count,1)

    def test_deferral_refuses_last_item_or_stale_source(self):
        self.advance('review_paper')
        p=workflow.Pipeline(self.run);self.addCleanup(p.close)
        first,second=p.items()
        p.defer_item(first['id'],'题文不完整需要暂缓处理和后续核对')
        with self.assertRaisesRegex(workflow.Halt,'cannot_defer_every_item'):
            p.defer_item(second['id'],'题文不完整需要暂缓处理和后续核对')
        p.conn.execute("update parsed_question_items set document_json='{}' where id=?",(first['id'],));p.conn.commit()
        with self.assertRaisesRegex(workflow.Halt,'deferred_item_changed'):
            p.validate_inventory()

    def test_number_mismatch_stops_before_review_or_publication(self):
        self.advance('review_paper')
        p = workflow.Pipeline(self.run, reviewer=lambda *a,**k: self.fail('must not call model'))
        self.addCleanup(p.close)
        p.state['paper']['expected_numbers'] = ['1','2','3']; p.save()
        with self.assertRaisesRegex(workflow.Halt, 'question_number_or_order_mismatch'):
            p.tick()
        self.assertEqual(p.conn.execute('select count(*) from questions').fetchone()[0], self.initial_count)

    def test_adversarial_model_cannot_skip_or_change_structure(self):
        self.advance('review_paper')
        p = workflow.Pipeline(self.run); self.addCleanup(p.close)
        doc = p.items()[0]['document']
        result = good_review(None,None,'paper',{})
        result['patches'] = [{'target':'parent','field':'number','value':'99'}]
        with self.assertRaisesRegex(workflow.Halt, 'patch_outside_stage'):
            workflow.apply_patches(doc,result,'paper')
        result['patches'] = [{'target':'parent','field':'stem_md','value':'![图](asset:injected)'}]
        with self.assertRaisesRegex(workflow.Halt, 'figure_references_changed'):
            workflow.apply_patches(doc,result,'paper')
        result['patches'] = []; result['checks']['formulas'] = 'true'
        with self.assertRaisesRegex(workflow.Halt, 'review_checks_incomplete'):
            workflow.apply_patches(doc,result,'paper')

    def test_watchdog_cannot_resolve_issues_even_with_pass_verdict(self):
        self.advance('watchdog_content')
        def invalid(*args, **kwargs):
            result = good_review(*args, **kwargs)
            result['resolved_issue_ids'] = ['not-authorized']
            return result
        p = workflow.Pipeline(self.run, reviewer=invalid); self.addCleanup(p.close)
        with self.assertRaisesRegex(workflow.Halt, 'watchdog_contract_failure'):
            p.tick()
        self.assertEqual(p.conn.execute('select count(*) from questions').fetchone()[0], self.initial_count)

    def test_question_number_detection_ignores_decimal_inside_math(self):
        from highschoolphysics.question_splitter import _question_starts
        text = r"【详解】A．根据题意由图可知，$ t=0 $时，质点$ b $在波峰，$ 1.{ \rm{ 2 } }{ \rm{ s } } $时$ b $第一次回到波峰。"
        self.assertEqual(_question_starts(text), [])
        self.assertEqual([x['number'] for x in _question_starts('1. 小车速度为 $ 1.2 $ m/s')], ['1'])

    def test_tag_watchdog_requires_completed_content_audit(self):
        self.advance('watchdog_content')
        p = workflow.Pipeline(self.run, reviewer=good_review); self.addCleanup(p.close)
        item = p.items()[0]; p.state['sample'] = [item['id']]
        p.state['watchdog_content_done'] = []
        with self.assertRaisesRegex(workflow.Halt, 'watchdog_content_not_complete_for_tags'):
            p.watchdog_one(tags=True)

    def test_watchdog_visually_bound_evidence_does_not_override_text_failure(self):
        self.advance('watchdog_content')
        seen = []
        def reject(repo, actor, purpose, packet, provider_id=None):
            seen.append(packet)
            return {'verdict':'blocked', 'reason':'答案与源文件不一致'}
        p = workflow.Pipeline(self.run, reviewer=reject); self.addCleanup(p.close)
        item = p.items()[0]; p.state['sample'] = [item['id']]
        p.state['visual_receipts'] = {item['id']: {
            'paper_sha256':p.state['paper']['files']['paper']['sha256'],
            'answers_sha256':p.state['paper']['files']['answers']['sha256'],
            'document_sha256':workflow.canonical_sha256(item['document']),
            'reviewer':'visual examiner', 'note':'图中坐标和公式已与原件对照。'}}
        packet = p.packet
        def with_formula(item, include_answers=False):
            value = packet(item, include_answers); value['original_ooxml'] = [{'embedded_objects':[], 'math_xml':['x']}]; return value
        with patch.object(p, 'packet', side_effect=with_formula):
            with self.assertRaisesRegex(workflow.Halt, 'watchdog_quality_failure'):
                p.watchdog_one()
        self.assertFalse(seen[0]['visual_evidence_available'])
        self.assertEqual(seen[0]['external_visual_evidence']['reviewer'], 'visual examiner')
        self.assertEqual(p.state.get('watchdog_content_done', []), [])

    def test_watchdog_stale_visual_receipt_cannot_reach_text_audit(self):
        self.advance('watchdog_content')
        seen=[]
        p = workflow.Pipeline(self.run, reviewer=lambda *args: seen.append(args)); self.addCleanup(p.close)
        item=p.items()[0]; p.state['sample']=[item['id']]
        p.state['visual_receipts']={item['id']:{'document_sha256':'stale'}}
        packet=p.packet
        def with_formula(item, include_answers=False):
            value=packet(item, include_answers); value['original_ooxml']=[{'embedded_objects':[], 'math_xml':['x']}]; return value
        with patch.object(p, 'packet', side_effect=with_formula):
            with self.assertRaisesRegex(workflow.Halt, 'visual_review_required'):
                p.watchdog_one()
        self.assertEqual(seen, [])

    def test_stop_arriving_during_model_call_blocks_mutation(self):
        self.advance('review_paper')
        def stop(*args, **kwargs):
            workflow.atomic_json(self.run/'STOP.json', {'reason':'external watchdog'})
            return good_review(*args,**kwargs)
        p = workflow.Pipeline(self.run,reviewer=stop); self.addCleanup(p.close)
        before = p.items()[0]['review_revision']
        with self.assertRaisesRegex(workflow.Halt,'watchdog_stop'):
            p.tick()
        self.assertEqual(p.items()[0]['review_revision'], before)

    def test_watchdog_rejects_content_before_publication(self):
        self.advance('watchdog_content')
        def reject(*args,**kwargs):
            return {'verdict':'blocked','reason':'发现原卷答案和录入答案不一致'}
        p = workflow.Pipeline(self.run,reviewer=reject); self.addCleanup(p.close)
        with self.assertRaisesRegex(workflow.Halt,'watchdog_quality_failure'):
            p.tick()
        self.assertEqual(p.conn.execute('select count(*) from questions').fetchone()[0],self.initial_count)

    def test_deferral_during_content_watchdog_preserves_passes_and_blocked_evidence(self):
        self.advance('watchdog_content')
        self.assertEqual(self.tick(), 'watchdog_content')

        def reject(*args, **kwargs):
            return {'verdict': 'blocked', 'reason': '印刷答案的关键条件无法从原卷题设确定。'}

        p = workflow.Pipeline(self.run, reviewer=reject)
        first, second = p.items()
        reason = '原卷缺少支持选项的关键条件，保留印刷答案等待复核。'
        with self.assertRaisesRegex(workflow.Halt, 'content_deferral_requires_blocked_watchdog_item'):
            p.defer_item(second['id'], reason)
        with self.assertRaisesRegex(workflow.Halt, 'watchdog_quality_failure') as failure:
            p.tick()
        p.halt(str(failure.exception))
        with self.assertRaisesRegex(workflow.Halt, 'watchdog_stop'):
            p.defer_item(second['id'], reason)
        p.close()

        with patch('sys.argv', ['pipeline', 'resume', '--run', str(self.run), '--reason', reason]):
            with patch('builtins.print'):
                workflow.main()
        p = workflow.Pipeline(self.run)
        blocked_key = 'watchdog_content-'+second['id']
        blocked = p.state['rejected_reviews'][-1][blocked_key]
        self.assertEqual(p.defer_item(second['id'], reason)['status'], 'deferred')
        self.assertEqual(p.defer_item(second['id'], reason)['status'], 'deferred')
        self.assertEqual(p.state['sample'], [first['id']])
        self.assertEqual(p.state['watchdog_content_done'], [first['id']])
        self.assertNotIn(second['id'], p.state['reviewed_answers'])
        self.assertEqual(p.state['deferred_items'][second['id']]['blocked_review_sha256'],
                         workflow.canonical_sha256(blocked))
        with patch.dict(blocked, {'fingerprint': 'changed'}):
            with self.assertRaisesRegex(workflow.Halt, 'deferred_content_watchdog_evidence_changed'):
                p.validate_inventory()
        row = p.conn.execute('select document_json from parsed_question_items where id=?', (second['id'],)).fetchone()
        self.assertEqual(json.loads(row['document_json']), second['document'])
        p.close()

        self.advance('complete')
        p = workflow.Pipeline(self.run); self.addCleanup(p.close)
        self.assertEqual(p.state['watchdog_tags_done'], [first['id']])
        self.assertEqual(p.state['report']['deferred_items'], [{'number': '2', 'reason': reason}])
        self.assertEqual(p.conn.execute('select count(*) from questions').fetchone()[0], self.initial_count+1)
        self.assertFalse(workflow.monitor(self.run)['stopped'])

    def test_visual_agent_block_can_defer_and_reselect_the_content_sample(self):
        self.advance('watchdog_content')
        p = workflow.Pipeline(self.run)
        first, second = p.items()
        p.state['sample'] = [second['id']]
        packet = p.packet

        def with_formula(item, include_answers=False):
            value = packet(item, include_answers)
            value['original_ooxml'] = [{'embedded_objects': [], 'math_xml': ['x']}]
            return value

        with patch.object(p, 'packet', side_effect=with_formula):
            entry, = p.agent_packet()['items']
            self.assertTrue(entry['packet']['visual_receipt_required'])
            receipt = self.audit_receipt(entry)
            receipt['verdict'] = 'blocked'
            self.assertEqual(p.accept_agent_audit(receipt)['verdict'], 'blocked')
        self.assertTrue((self.run/'STOP.json').exists())
        p.close()

        reason = '原卷页面不能确认此题缺失的数学表达式，保留原始材料等待补录。'
        with patch('sys.argv', ['pipeline', 'resume', '--run', str(self.run), '--reason', reason]):
            with patch('builtins.print'):
                workflow.main()
        p = workflow.Pipeline(self.run); self.addCleanup(p.close)
        self.assertEqual(p.defer_item(second['id'], reason)['status'], 'deferred')
        self.assertEqual(p.state['blocked_agent_audits'], [receipt])
        self.assertEqual(p.state['deferred_items'][second['id']]['blocked_review_sha256'],
                         workflow.canonical_sha256(receipt))
        self.assertEqual([item['id'] for item in p.watchdog_items()], [first['id']])
        self.assertEqual(p.state['watchdog_content_done'], [])

    def test_replays_exact_save_after_crash_between_db_commit_and_state_save(self):
        self.advance('review_paper')
        p = workflow.Pipeline(self.run,reviewer=good_review)
        original = p.save
        def crash():
            actions = p.state.get('actions', {})
            if any('result' in a for a in actions.values()):
                raise RuntimeError('simulated power loss')
            original()
        p.save = crash
        with self.assertRaisesRegex(RuntimeError,'power loss'):
            p.tick()
        revision = p.items()[0]['review_revision']; p.close()
        self.tick()
        p = workflow.Pipeline(self.run); self.addCleanup(p.close)
        self.assertEqual(p.items()[0]['review_revision'], revision)

    def test_teacher_edit_invalidates_review(self):
        self.advance('watchdog_content')
        p = workflow.Pipeline(self.run); self.addCleanup(p.close)
        item = p.items()[0]; doc = copy.deepcopy(item['document']); doc['stem_md'] += ' changed'
        document_ingestion.save_candidate(p.conn,p.actor,item['id'],{'request_key':'teacher-edit-001','expected_revision':item['review_revision'],'document':doc})
        with self.assertRaisesRegex(workflow.Halt,'reviewed_document_changed'):
            p.tick()

    def test_source_drift_and_stale_worker_are_stopped_independently(self):
        state = json.loads((self.run/'state.json').read_text()); state['updated_at'] = time.time()-700
        workflow.atomic_json(self.run/'state.json',state)
        self.assertEqual(workflow.monitor(self.run)['reason'],'runner_stale')
        (self.run/'STOP.json').unlink()
        Path(self.paper['files']['paper']['path']).write_bytes(b'changed')
        self.assertTrue(workflow.monitor(self.run)['reason'].startswith('source_file_changed'))

    def test_watchdog_only_exempts_waiting_for_external_agent_stages(self):
        path = self.run/'state.json'
        state = json.loads(path.read_text())
        state['updated_at'] = time.time()-700
        for stage in ('review_paper', 'review_answers', 'watchdog_content', 'generate_tags', 'watchdog_tags'):
            with self.subTest(stage=stage):
                workflow.atomic_json(path, dict(state, stage=stage, waiting_agent={'stage': stage, 'item_ids': ['fixture']}))
                self.assertEqual(workflow.monitor(self.run), {'stage': stage, 'stopped': False, 'reason': None})
        workflow.atomic_json(path, dict(state, stage='adopt_tags',
                                        waiting_agent={'stage': 'adopt_tags', 'item_ids': ['fixture-old']}))
        self.assertEqual(workflow.monitor(self.run), {'stage': 'adopt_tags', 'stopped': True, 'reason': 'runner_stale'})
        self.assertEqual(json.loads((self.run/'STOP.json').read_text())['reason'], 'runner_stale')

    def test_lock_excludes_second_runner(self):
        with workflow.locked(self.run):
            with self.assertRaisesRegex(workflow.Halt,'runner_already_active'):
                with workflow.locked(self.run):
                    self.fail('second runner entered')

    def test_tag_crash_recovery_and_manual_edit_protection(self):
        self.advance('adopt_tags')
        p = workflow.Pipeline(self.run); self.addCleanup(p.close)
        entries = [{k:v for k,v in e.items() if k != 'candidate_id'} for e in p.state['tag_proposals'].values()]
        payload = {'entries':entries}
        p.adopt(payload)
        self.assertTrue(p.adopt(payload)['recovered'])
        qid = entries[0]['question_id']
        e = dict(entries[0],expected_revision=question_bank.tag_revision(p.conn,qid),knowledge=[])
        question_bank.save_tags(p.repo,p.actor,{'entries':[e]})
        with self.assertRaises(workflow.Halt):
            p.adopt(payload)

    def test_blank_preamble_requires_matching_original_pixels(self):
        from PIL import Image
        from types import SimpleNamespace
        def png(color):
            out = io.BytesIO(); Image.new('RGBA', (3,3), color).save(out, format='PNG'); return out.getvalue()
        original = png((255,255,255,255)); changed = png((0,0,0,255))
        source = self.root/'original.docx'
        with zipfile.ZipFile(source,'w') as z:
            z.writestr('word/_rels/document.xml.rels','<Relationships><Relationship Id="rId6" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="media/image1.png"/></Relationships>')
            z.writestr('word/media/image1.png',original)
        c = sqlite3.connect(':memory:'); c.row_factory=sqlite3.Row; self.addCleanup(c.close)
        c.execute('create table document_assets(id,school_id,storage_key,sha256)')
        c.execute('create table conversion_asset_refs(conversion_id,asset_id,source_locator_json)')
        c.execute('insert into document_assets values(?,?,?,?)',('asset','school','key','a'*64))
        c.execute('insert into conversion_asset_refs values(?,?,?)',('conversion','asset',json.dumps({'relationship_id':'rId6'})))
        p = object.__new__(workflow.Pipeline); p.conn=c; p.actor={'school_id':'school'}
        p.state={'paper':{'files':{'paper':{'path':str(source)}}}}
        p.store=SimpleNamespace(read=lambda *a,**k:original)
        self.assertTrue(p.blank_original_preamble_asset({'conversion_id':'conversion'},'asset'))
        p.store=SimpleNamespace(read=lambda *a,**k:changed)
        self.assertFalse(p.blank_original_preamble_asset({'conversion_id':'conversion'},'asset'))
        with zipfile.ZipFile(source,'w') as z:
            z.writestr('word/_rels/document.xml.rels','<Relationships><Relationship Id="rId6" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="media/image1.png"/></Relationships>')
            z.writestr('word/media/image1.png',changed)
        self.assertFalse(p.blank_original_preamble_asset({'conversion_id':'conversion'},'asset'))

    def test_preamble_review_binds_decorations_and_preserves_orphan_figure_validation(self):
        from PIL import Image

        source = self.root/'paper.docx'
        with zipfile.ZipFile(source, 'w') as archive:
            archive.writestr('[Content_Types].xml', '<Types/>')
            archive.writestr('word/document.xml', '<w:document xmlns:w="%s"><w:body/></w:document>'
                             % workflow.W[1:-1])
        self.paper['files']['paper'] = {'path': str(source), 'sha256': workflow.digest_file(source)}
        self.run = self.root/'preamble-run'
        workflow.create_run(self.run, self.db, self.actor, self.paper)

        def preamble_converter(source_path, original_name, store, school_id, *args, **kwargs):
            result = converter(source_path, original_name, store, school_id, *args, **kwargs)
            image = io.BytesIO()
            Image.new('RGB', (12, 10), (20, 90, 160)).save(image, format='PNG')
            locator = {'kind': 'word', 'part': 'word/document.xml', 'paragraph_index': 1}
            asset = store.store_asset(school_id, image.getvalue(), locator)
            block = {'id': 'cover', 'type': 'paragraph', 'page': 1, 'column': 0, 'order': 0,
                     'bbox': [0, 0, 1, 1],
                     'markdown': '![校徽](asset:%s)2027届高三物理限时训练（9）' % asset['id'],
                     'asset_ids': [asset['id']], 'source_locator': locator, 'issues': []}
            for existing in result['document']['blocks']:
                existing['order'] = 1 if existing['id'] == 'b0' else 3
            result['document']['blocks'][1]['page'] = 2
            result['document']['pages'].append(dict(result['document']['pages'][0], page=2))
            result['document']['blocks'].insert(0, block)
            result['document']['blocks'].insert(2, dict(block, id='repeated-title', order=2, page=2,
                source_locator=dict(locator, paragraph_index=3)))
            result['document']['assets'] = [{k: asset[k] for k in
                ('id', 'sha256', 'mime_type', 'byte_size', 'width_px', 'height_px')}]
            result['assets'] = [asset]
            return result

        p = workflow.Pipeline(self.run, reviewer=good_review)
        self.addCleanup(p.close)
        self.assertEqual(p.tick(), 'wait_paper')
        document_worker.run_once(self.db, converter=preamble_converter)
        self.assertEqual(p.tick(), 'review_paper')
        with self.assertRaisesRegex(workflow.Halt, 'unassigned_source_figure: cover'):
            p.tick()
        layout, manifest = p.layout(p.state['paper_task'])
        cover = layout['blocks'][0]
        task = document_ingestion.get_task(p.conn, p.actor, p.state['paper_task'])
        receipt = p.preamble_figure_binding(task, cover, cover, set(), 1)
        receipt.update(reviewer='视觉审核者', page=1, page_image_sha256='a'*64,
                       note='已核对原卷预览第一页，卷首蓝色校徽位于标题，第一道题及其图示另起段落。')
        before = p.items()
        for bad in (dict(receipt, assets={}), dict(receipt, page=2),
                    dict(receipt, preview_sha256='b'*64), dict(receipt, block_id='b0')):
            with self.assertRaises(workflow.Halt):
                p.accept_agent_preamble_review(bad)
        audit = p.accept_agent_preamble_review(receipt)
        self.assertEqual(p.accept_agent_preamble_review(receipt), audit)
        with self.assertRaisesRegex(workflow.Halt, 'unassigned_source_figure: repeated-title'):
            p.validate_inventory()
        repeat = next(block for block in layout['blocks'] if block['id'] == 'repeated-title')
        binding = p.preamble_figure_binding(task, repeat, cover, set(), 2)
        repeated_audit = p.accept_agent_preamble_review(dict(receipt, **binding, page=2))
        self.assertEqual(p.validate_inventory(), before)
        with self.assertRaisesRegex(workflow.Halt, 'visual_receipt_changed'):
            p.accept_agent_preamble_review(dict(receipt, reviewer='另一人'))
        with self.assertRaisesRegex(workflow.Halt, 'preamble_figure_scope_invalid'):
            p.preamble_figure_binding(task, cover, cover, {'cover'}, 1)

        orphan = copy.deepcopy(cover)
        orphan['id'] = 'orphan-question-figure'
        orphan['markdown'] = '![题图](asset:%s)第2题' % cover['asset_ids'][0]
        layout['blocks'].append(orphan)
        with patch.object(p, 'layout', return_value=(layout, manifest)):
            with self.assertRaisesRegex(workflow.Halt, 'unassigned_source_figure: orphan-question-figure'):
                p.validate_inventory()
            with self.assertRaisesRegex(workflow.Halt, 'preamble_figure_scope_invalid'):
                p.accept_agent_preamble_review(dict(receipt, block_id=orphan['id'], page=2))
            self.assertEqual(binding['assets'], receipt['assets'])
            with self.assertRaisesRegex(workflow.Halt, 'preamble_figure_scope_invalid'):
                p.preamble_figure_binding(task, dict(repeat, asset_ids=['other']), cover, set(), 2)
            cover['markdown'] += '改动'
            with self.assertRaisesRegex(workflow.Halt, 'preamble_visual_receipt_evidence_mismatch'):
                p.validate_inventory()
        self.assertEqual(p.tick(), 'review_paper')
        self.advance('complete')
        report = json.loads((self.run/'report.json').read_text())
        self.assertEqual(report['preamble_figure_reviews'], {'cover': audit, 'repeated-title': repeated_audit})

    def test_first_stop_reason_is_preserved_across_watchdog_and_runner(self):
        p = workflow.Pipeline(self.run); self.addCleanup(p.close)
        p.halt('first_quality_failure')
        p.halt('later_generic_stop')
        p.state['updated_at'] = time.time()-700
        workflow.atomic_json(p.path,p.state)
        self.assertEqual(workflow.monitor(self.run)['reason'], 'watchdog_stop')
        self.assertEqual(json.loads((self.run/'STOP.json').read_text())['reason'], 'first_quality_failure')

    def test_tag_watchdog_receives_only_selected_authoritative_names(self):
        self.advance('watchdog_tags')
        packets = []
        def capture(*args, **kwargs):
            packets.append(args[3])
            return good_review(*args, **kwargs)
        p = workflow.Pipeline(self.run, reviewer=capture); self.addCleanup(p.close)
        p.tick()
        packet = packets[0]
        self.assertNotIn('taxonomy', packet)
        self.assertEqual([t['id'] for t in packet['tag_catalog']['knowledge']], [self.knowledge])
        self.assertTrue(packet['tag_catalog']['knowledge'][0]['name'])
        self.assertTrue(packet['tag_catalog']['knowledge'][0]['path_text'])
        self.assertNotIn('reviews', packet)
        self.assertNotIn('issues', packet)
        self.assertEqual(packet['response_contract']['resolved_issue_ids'], [])

    def test_independent_watchdog_detects_completed_content_drift(self):
        self.advance('complete')
        p = workflow.Pipeline(self.run); self.addCleanup(p.close)
        qid = p.items()[0]['published_question_ids'][0]
        binding = question_bank.content(p.conn, qid, p.actor['school_id'])
        d = binding['document']; d['stem_md'] += ' changed after completion'
        p.conn.execute('update question_content_revisions set document_json=? where id=?',
                       (json.dumps(d), binding['current_revision_id'])); p.conn.commit()
        result = workflow.monitor(self.run)
        self.assertTrue(result['stopped'])
        self.assertTrue(result['reason'].startswith('published_content_drift'))

    def test_agent_visual_review_binds_source_document_and_preview(self):
        self.advance('review_paper')
        p = workflow.Pipeline(self.run); self.addCleanup(p.close)
        item = p.items()[0]
        receipt = {'item_id':item['id'], 'reviewer':'agent', 'page':1,
                   'note':'已逐项对照原卷第一页的题干、全部选项和公式。', 'page_image_sha256':'a'*64,
                   'paper_sha256':p.state['paper']['files']['paper']['sha256'],
                   'preview_sha256':hashlib.sha256(b'%PDF-1.7 preview fixture').hexdigest(),
                   'document_sha256':workflow.canonical_sha256(item['document']),
                   'review_revision':item['review_revision'],
                   'resolved_issue_ids':[workflow.canonical_sha256(i)[:20] for i in item['document']['issues'] if i.get('severity') in ('blocking','review') and i.get('state') != 'resolved' and 'answer' not in i.get('code','')]}
        wrong = dict(receipt,preview_sha256='0'*64)
        with self.assertRaisesRegex(workflow.Halt,'visual_receipt_hash_or_revision_mismatch'):
            p.accept_agent_paper_review(wrong)
        self.assertEqual(p.items()[0]['review_revision'], item['review_revision'])
        result = p.accept_agent_paper_review(receipt)
        self.assertEqual(result['review_revision'],item['review_revision']+1)
        self.assertEqual(p.state['reviewed_paper'][item['id']],workflow.canonical_sha256(p.items()[0]['document']))

    def test_agent_answer_review_is_source_bound_and_cannot_edit_stem(self):
        self.advance('review_answers')
        p=workflow.Pipeline(self.run);self.addCleanup(p.close);item=p.items()[0]
        receipt={'item_id':item['id'],'reviewer':'agent','page':1,'page_image_sha256':'a'*64,
                 'note':'已逐项对照答案原件第一页答案及解析，题号与答案一致。',
                 'paper_sha256':p.state['paper']['files']['paper']['sha256'],
                 'answers_sha256':p.state['paper']['files']['answers']['sha256'],
                 'preview_sha256':hashlib.sha256(b'%PDF-1.7 preview fixture').hexdigest(),
                 'document_sha256':workflow.canonical_sha256(item['document']),'review_revision':item['review_revision'],
                 'resolved_issue_ids':[workflow.canonical_sha256(i)[:20] for i in item['document']['issues'] if i.get('severity') in ('blocking','review') and i.get('state')!='resolved'],
                 'patches':[{'target':'parent','field':'answer_md','value':'A'}, {'target':'parent','field':'analysis_md','value':'根据答案文件选A。'}]}
        with self.assertRaisesRegex(workflow.Halt,'visual_receipt_hash_or_revision_mismatch'):
            p.accept_agent_answer_review(dict(receipt,answers_sha256='0'*64))
        with self.assertRaisesRegex(workflow.Halt,'patch_outside_stage'):
            p.accept_agent_answer_review(dict(receipt,patches=[{'target':'parent','field':'stem_md','value':'changed'}]))
        saved=p.accept_agent_answer_review(receipt)
        self.assertEqual(saved['review_revision'],item['review_revision']+1)
        self.assertEqual(p.items()[0]['document']['answer_md'],'A')
        self.assertEqual(p.items()[0]['document']['stem_md'],item['document']['stem_md'])

    def test_text_provider_cannot_grant_visual_receipt(self):
        p = workflow.Pipeline(self.run, reviewer=good_review); self.addCleanup(p.close)
        with self.assertRaisesRegex(workflow.Halt, 'visual_review_required'):
            p.visual_receipt({'id':'item-figure'})

    def test_watchdog_sample_is_frozen_and_covers_risks_and_ends(self):
        items = [{'id':str(i),'document':{'issues':[], 'asset_refs':[], 'children':[]}} for i in range(20)]
        items[8]['document']['asset_refs'] = ['figure']
        sample = workflow.sample_ids(items,'seed')
        self.assertTrue({'0','8','19'} <= set(sample))
        self.assertEqual(sample,workflow.sample_ids(items,'seed'))


if __name__ == '__main__':
    unittest.main()

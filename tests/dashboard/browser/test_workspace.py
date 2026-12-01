"""Real Firefox + real dashboard relay, backed only by deterministic mock Ops."""
import base64
import copy
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
from threading import Event, Thread
import time
import unittest
from unittest.mock import patch
from urllib.error import URLError

TESTS=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(TESTS),str(TESTS.parent.parent/'dashboard')]
from mock_ops import make_mock,fixture,native
import server
from verify_browser import request,FIREFOX
from verify_workspace import Workspace

class WorkspaceBrowserTests(unittest.TestCase):
    def test_checkpoint_queue_controls_forward_the_exact_unit_and_attempt(self):
        unit={'id':'checkpoint-unit','entry_type':'unit','label':'Checkpoint fixture','state':'running',
              'attempt':'attempt-one','can_checkpoint_pause':True,'reason':'executing'}
        queue={'entries':[unit],'job_entries':[],'unit_entries':[unit]}
        catalog=self.api.fixture['catalog']
        catalog.update(entities=[],queue=queue,revision='checkpoint-queue',
                       capabilities={'catalog_pages':True,'live_queue':True,'job_units':True})
        self.api.fixture['search_actions']={
            'dashboard_queue':{'entities':[],'queue':queue,'revision':catalog['revision']},
            'dashboard_page':{'entities':[],'revision':catalog['revision']},
            'dashboard_activity':{'days':[]},
        }
        self.ui.top();self.wd('/refresh',{});self.ui.connect()
        self.ui.click('.pa-unit-work-queue [data-queue-action=pause]')
        self.ui.wait("return document.querySelector('.pa-unit-work-queue').textContent.includes('Saving checkpoint')")
        self.assertEqual(self.api.actions[-1],{'group':'units','action':'pause','arguments':{
            'id':unit['id'],'attempt':'attempt-one','reason':'Checkpoint pause requested in Dashboard'}})

        unit.update(state='paused',reason='held',checkpoint_pause={'state':'paused'},can_resume_checkpoint=True)
        self.ui.top();self.wd('/refresh',{});self.ui.connect()
        self.ui.wait("return document.querySelector('.pa-unit-work-queue')?.textContent.includes('Paused')")
        self.ui.click('.pa-unit-work-queue [data-queue-action=resume_checkpoint]')
        self.ui.wait("return !document.querySelector('.pa-unit-work-queue [data-queue-action=resume_checkpoint]')")
        self.assertEqual(self.api.actions[-1],{'group':'units','action':'resume_checkpoint','arguments':{
            'id':unit['id'],'attempt':'attempt-one','reason':'Checkpoint resume requested in Dashboard'}})

    def test_unit_queue_status_distinguishes_recovery_ownership_and_execution(self):
        cases = [
            ('claimed', 'failed', '복구 담당자 지정됨'),
            ('pending', 'queued', '복구 예약'),
            ('executing', 'preparing', '복구 준비 중 · 2차'),
            ('executing', 'ready', '복구 실행 대기 · 2차'),
            ('executing', 'running', '복구 실행 중 · 2차'),
            ('executing', 'processing', '복구 결과 처리 중 · 2차'),
        ]
        parent, _ = native('unit-queue-parent')
        parent.update(entry_type='job', state='running')
        parent['properties']['state'] = 'running'
        parent['label'] = 'Long parent Job that should not appear in the Unit Queue ' * 8
        finished, _ = native('unit-queue-finished')
        finished['entry_type'] = 'unit'
        job = {'id':parent['id'],'entry_type':'job','state':'running','reason':'executing'}
        units = [
            {'id':phase,'label':('LongUnitName' * 36 if phase=='running' else phase),
             'entry_type':'unit','state':phase,'job_id':parent['id'],
             'reason':'ready','recovery':{'state':recovery,'rounds':2}}
            for recovery,phase,_ in cases
        ]
        catalog = self.api.fixture['catalog']
        catalog.update(entities=[parent,finished], revision='recovery-unit-queue',
                       capabilities={'catalog_pages':True,'live_queue':True,'job_units':True})
        self.api.fixture['search_actions'] = {
            'dashboard_queue':{'entities':[parent],'revision':catalog['revision'],
                               'queue':{'entries':[job,*units],'job_entries':[job],'unit_entries':units}},
            'dashboard_page':{'entities':[finished],'revision':catalog['revision']},
            'dashboard_activity':{'days':[]},
        }
        queue = "document.querySelector('.pa-unit-work-queue')"
        status = queue + "?.querySelectorAll('tbody tr td:nth-child(2) .pa-job-status-label')"
        self.ui.top()
        self.wd('/refresh', {})
        self.ui.connect()
        self.ui.wait('return ('+status+')?.length===6')
        self.assertEqual(self.ui.js('return Array.from('+status+', x=>x.textContent)'),
                         [label for _,_,label in cases])
        self.ui.wait("return !!document.querySelector('.pa-terminal-work-queue tbody td:last-child')")
        layout_script = """
          const wrap = document.querySelector('.pa-unit-work-queue .pa-table-wrap');
          const headers = [...wrap.querySelectorAll('th')];
          const row = wrap.querySelectorAll('tbody tr')[4];
          const cells = [...row.cells];
          const tables = [...document.querySelectorAll(
            ':is(.pa-current-work-queue, .pa-unit-work-queue, .pa-terminal-work-queue) .pa-table-wrap'
          )];
          if (arguments[0]) tables.forEach(table => { table.scrollLeft = table.scrollWidth; });
          const center = cell => { const rect = cell.getBoundingClientRect(); return rect.left + rect.width / 2; };
          return {
            headers: headers.map(x=>x.textContent),
            aligned: headers.every((x,i)=>Math.abs(x.offsetLeft-cells[i].offsetLeft)<1),
            widths: headers.slice(1).map(x=>x.getBoundingClientRect().width),
            tableOverflow: tables.map(table=>table.scrollWidth-table.clientWidth),
            lastCenters: tables.map(table=>center(table.querySelector('th:last-child'))),
            lastCellCenters: tables.map(table=>center(table.querySelector('td:last-child'))),
            unitOverflow: cells[0].scrollWidth-cells[0].clientWidth,
          };
        """
        layout = self.ui.js(layout_script, False)
        self.assertEqual(layout['headers'], ['Unit','상태','자원','진행','완료 예정'])
        self.assertTrue(layout['aligned'])
        self.assertEqual(len(layout['lastCenters']), 3, layout)
        self.assertLessEqual(max(layout['tableOverflow']), 2, layout)
        self.assertLessEqual(layout['unitOverflow'], 1, layout)
        self.assertNotIn(parent['label'].strip(), self.ui.js('return '+queue+'.textContent'))
        self.ui.top()
        self.wd('/window/rect', {'width':500,'height':1000})
        self.ui.js("document.querySelector('iframe').style.width='500px'")
        self.ui.frame()
        self.ui.wait('return innerWidth===500')
        narrow = self.ui.js(layout_script, True)
        self.assertGreater(min(narrow['tableOverflow']), 0, narrow)
        for measured in (layout,narrow):
            self.assertLessEqual(max(measured['widths']) - min(measured['widths']), 1, measured)
            centers = measured['lastCenters'] + measured['lastCellCenters']
            self.assertLessEqual(max(centers) - min(centers), 1, measured)

    def test_deferred_publication_displays_failure_reason_and_preserves_execution_receipt(self):
        entity, detail = native('deferred-result')
        entity['state'] = entity['properties']['state'] = 'result_failed'
        detail.update(state='result_failed', recovery={'state':'deferred','rounds':0})
        detail['result'].pop('artifact_ready')
        message = "Output 'clip' is missing required fields: relations"
        detail['result']['publication_error'] = {
            'code':'entity','message':message,'status':400,'retryable':False,
        }
        unit = {'id':entity['id'],'entry_type':'unit','job_id':None,
                'state':'result_failed','label':entity['label'],'position':None,
                'reason':'recovery_deferred',
                'progress':{'steps':[{'label':'Generating clips','state':'running'}]}}
        catalog = self.api.fixture['catalog']
        catalog.update(entities=[entity], revision='deferred-result-1',
                       capabilities={'catalog_pages':True,'live_queue':True,'job_units':True})
        self.api.fixture['jobs'][entity['id']] = detail
        self.api.fixture['search_actions'] = {
            'dashboard_queue':{'entities':[entity],'revision':catalog['revision'],
                               'queue':{'entries':[],'job_entries':[],'unit_entries':[],'attention_entries':[unit]}},
            'dashboard_page':{'entities':[],'revision':catalog['revision']},
            'dashboard_activity':{'days':[]},
        }
        queue = "[...document.querySelectorAll('.pa-panel')].find(p=>p.querySelector('h2')?.textContent.startsWith('복구 필요'))"
        self.ui.top()
        self.wd('/refresh', {})
        self.ui.connect()
        self.ui.wait('return '+queue+'?.textContent.includes("결과 처리 실패 · 복구 보류")')
        queue_text = self.ui.js('return '+queue+'.textContent')
        self.assertNotIn('실행 가능', queue_text)
        self.assertNotIn('Generating clips', queue_text)
        self.assertTrue(self.ui.js("return [...document.querySelectorAll('h2')].some(h=>h.textContent==='Unit Queue · 0')"))
        self.ui.route(entity['id'])
        self.ui.wait('return document.querySelector("#pa-content")?.textContent.includes("결과 등록 오류")')
        content = self.ui.js('return document.querySelector("#pa-content").textContent')
        self.assertIn(message, content)
        self.assertIn('Exit code', content)

    def test_queue_reloads_phase_forecasts_without_catalog_revision_change(self):
        job, _ = native('forecast-job')
        job.update(entry_type='job', state='running')
        job['properties']['state'] = 'running'
        unit = {'id':'forecast-unit','job_id':job['id'],'entry_type':'unit',
                'state':'running','label':'Train','reason':'executing'}
        catalog = self.api.fixture['catalog']
        catalog.update(entities=[job], revision='forecast-same-revision',
                       capabilities={'catalog_pages':True,'live_queue':True,'job_units':True})
        queue = {'entries':[unit],'logical_entries':[job],'job_entries':[job],'unit_entries':[unit]}
        self.api.fixture['search_actions'] = {
            'dashboard_queue':{'entities':[job],'queue':queue,'revision':catalog['revision']},
            'dashboard_page':{'entities':[],'revision':catalog['revision']},
            'dashboard_activity':{'days':[]},
        }
        def finish_cell(queue_name):
            return ("[...document.querySelectorAll('.pa-panel')].find(p=>p.querySelector('h2')?.textContent.startsWith("
                    +repr(queue_name)+"))?.querySelector('tbody tr td:last-child')")
        job_finish = finish_cell('Job Queue')
        unit_finish = finish_cell('Unit Queue')
        workspace = (server.PUBLIC/'workspace.html').read_text()
        accelerated = workspace.replace('setInterval(loomRefreshQueueProgress,300000)',
                                        'setInterval(loomRefreshQueueProgress,250)')
        self.assertNotEqual(workspace, accelerated)
        with tempfile.TemporaryDirectory() as directory:
            public = Path(directory)
            (public/'workspace.html').write_text(accelerated)
            (public/'icon.svg').write_bytes((server.PUBLIC/'icon.svg').read_bytes())
            with patch.object(server, 'PUBLIC', public):
                self.ui.top()
                self.wd('/refresh', {})
                self.ui.connect()
                for cell in (job_finish, unit_finish):
                    self.ui.wait('return '+cell+'?.textContent.includes("미지원")')
                unit['forecast'] = {'status':'unavailable','reason':'unknown_total'}
                for cell in (job_finish, unit_finish):
                    self.ui.wait('return '+cell+'?.textContent.includes("산정 불가")')
                unit['forecast'] = {'status':'measuring','phase':'training','progress':100,'total':1000,'progress_unit':'updates','as_of':time.time()}
                for cell in (job_finish, unit_finish):
                    self.ui.wait('return '+cell+'?.textContent.includes("측정 중")')
                unit['forecast'].update(status='estimated', finish_at=time.time()+600, remaining_s=600)
                for cell in (job_finish, unit_finish):
                    self.ui.wait('return '+cell+'?.textContent.includes("학습 종료 예상")')

    def test_job_units_survive_shell_refresh_and_detail_retry(self):
        job, detail = native('job-detail-refresh')
        job.update(entry_type='job', state='running')
        job['properties']['state'] = 'running'
        detail.update(entry_type='job', state='running', units=[
            {'id':'prep','label':'Verify input','phase':'prepare','status':'completed'},
            {'id':'smoke','label':'GPU smoke','phase':'prepare','status':'completed'},
            {'id':'train','label':'Train policy','phase':'run','status':'running'},
        ])
        catalog = self.api.fixture['catalog']
        catalog.update(entities=[job], revision='job-detail-1',
                       capabilities={'catalog_pages':True,'live_queue':True,'job_units':True})
        self.api.fixture['jobs'][job['id']] = detail
        queue = {'entities':[job],'queue':{'job_entries':[job],'unit_entries':[],'dispatch':{}},
                 'revision':catalog['revision']}
        self.api.fixture['search_actions'] = {
            'dashboard_queue':queue,'dashboard_page':{'entities':[],'revision':catalog['revision']},
            'dashboard_activity':{'days':[]},
        }
        refreshed = copy.deepcopy(detail)
        refreshed['units'][-1]['status'] = 'completed'
        queue_requested, detail_requested = Event(), Event()
        release_queue, release_detail = Event(), Event()
        def delay(handler, value, status=200):
            if value is queue and queue['revision'] == 'job-detail-2':
                queue_requested.set()
                release_queue.wait(8)
            if value is refreshed:
                detail_requested.set()
                release_detail.wait(8)
            return original(handler, value, status)

        original = self.api.RequestHandlerClass.send_json
        units = "[...document.querySelectorAll('.pa-panel')].find(p=>p.querySelector('h2')?.textContent==='Units')"
        reload_catalog = "parent.postMessage({type:'pai-catalog-refresh'},'*')"
        self.ui.top()
        self.wd('/refresh', {})
        self.ui.connect()
        self.ui.route(job['id'])
        self.ui.wait('return '+units+'?.querySelectorAll("tbody tr").length===3')

        try:
            with patch.object(self.api.RequestHandlerClass, 'send_json', delay):
                catalog.update(entities=[], revision='job-detail-2')
                queue['revision'] = catalog['revision']
                self.api.fixture['jobs'][job['id']] = refreshed
                self.ui.js(reload_catalog)
                self.assertTrue(queue_requested.wait(5))
                self.assertTrue(detail_requested.wait(5), 'The detail read must start before the queue restores the Job identity')
                self.assertEqual(self.ui.js('return '+units+'.querySelectorAll("tbody tr").length'), 3)
                self.assertIn('running', self.ui.js('return '+units+'.querySelector("tbody tr:last-child").textContent'))
                release_detail.set()
                self.ui.wait('return '+units+'?.querySelector("tbody tr:last-child").textContent.includes("completed")')
                release_queue.set()
        finally:
            release_queue.set()
            release_detail.set()

        path = '/api/jobs/'+job['id']
        self.api.errors[path] = 503
        catalog['revision'] = queue['revision'] = 'job-detail-3'
        self.ui.js(reload_catalog)
        self.ui.wait('return !!document.querySelector("[data-loom-detail-retry]")')
        self.assertEqual(self.ui.js('return '+units+'.querySelectorAll("tbody tr").length'), 3)
        self.ui.wait("return document.querySelector('#pa-content').textContent.includes('마지막 조회 기록을 표시합니다.')")
        del self.api.errors[path]
        refreshed['units'][-1]['label'] = 'Register policy'
        self.ui.click('[data-loom-detail-retry]')
        self.ui.wait('return '+units+'?.textContent.includes("Register policy")')
        self.assertFalse(self.ui.js('return !!document.querySelector("[data-loom-detail-retry]")'))

        self.api.errors[path] = 403
        catalog['revision'] = queue['revision'] = 'job-detail-4'
        self.ui.js(reload_catalog)
        self.ui.wait("return document.querySelector('#pa-content').textContent.includes('조회 권한이 없습니다.')")
        self.assertFalse(self.ui.js('return !!'+units))

    def test_presentation_parents_do_not_shrink_history_after_paging(self):
        records=[]
        for identity in ('original-main','later-main','original-support','later-support'):
            entity,_=native(identity)
            entity['state']=entity['properties']['state']='complete'
            entity['presentation']={'scope':'research','role':'main'}
            records.append(entity)
        for root, child in zip(records[:2],records[2:]):
            child['presentation'].update(parent_job=root['id'],role='support')
            child['group_root']=root['id']
        catalog=self.api.fixture['catalog']
        catalog.update(entities=records[2:],revision='history-boot',capabilities={'catalog_pages':True})
        actions=self.api.fixture['search_actions']={
            'dashboard_page':{'entities':records[2:],'revision':'history-boot','partial':True},
            'dashboard_activity':{'days':[]}}
        self.ui.top();self.wd('/refresh',{});self.ui.connect()
        history="[...document.querySelectorAll('.pa-panel')].find(p=>p.querySelector('h2')?.textContent.startsWith('종료 이력'))"
        self.ui.wait("return !!document.querySelector('.pa-catalog-pagination')")
        self.assertEqual(self.ui.js('return '+history+".querySelector('h2').textContent"),'종료 이력')
        actions['dashboard_page']={'entities':records,'revision':'history-boot'}
        self.ui.wait('return '+history+"?.querySelectorAll('tbody tr').length===4")
        self.assertFalse(self.ui.js('return '+history+".textContent.includes('Main Job') || "+history+".textContent.includes('Has Output')"))
        catalog.update(entities=records[:2],revision='history-refresh')
        actions['dashboard_page']={'entities':records[:2],'revision':'history-refresh','partial':True}
        self.ui.js("parent.postMessage({type:'pai-catalog-refresh'},'*')")
        self.ui.wait('return '+history+"?.textContent.includes('…')")
        self.assertEqual(self.ui.js('return '+history+".querySelectorAll('tbody tr').length"),4)
        actions['dashboard_page']={'entities':records,'revision':'history-refresh'}
        self.ui.wait('return '+history+"?.querySelectorAll('tbody tr').length===4 && !"+history+".textContent.includes('…')")

    def test_activity_fallback_counts_standalone_jobs_with_presentation_links(self):
        now=time.time();start=now-120;records=[]
        for identity,parent,ranges in [('main',None,[(0,20)]),('child','main',[(10,40)]),('grandchild','child',[(30,60),(70,80)])]:
            item,_=native(identity);item['state']='complete';item['properties']['state']='complete'
            item['presentation']={'scope':'research','role':'main' if parent is None else 'support','parent_job':parent,'visible':parent is None}
            item['execution_intervals']=[{'start':start+a,'end':start+b} for a,b in ranges];records.append(item)
        self.api.fixture['catalog'].update(entities=records,revision='nested-fallback')
        self.ui.top();self.wd('/refresh',{});self.ui.frame()
        day=time.strftime('%Y-%m-%d',time.gmtime(start+9*3600))
        self.ui.wait("return document.querySelector('[data-activity-day=\"'+arguments[0]+'\"]')?.title.includes('JOB 3개')",day)
        self.assertIn('1분 30초',self.ui.js("return document.querySelector('[data-activity-day=\"'+arguments[0]+'\"]').title",day))

    def test_activity_waits_for_rollup_before_rendering_empty_days(self):
        catalog = self.api.fixture['catalog']
        catalog.update(entities=[], revision='activity-empty', capabilities={'catalog_pages':True})
        catalog.pop('activity', None)
        unavailable = {}
        actions = self.api.fixture['search_actions'] = {
            'dashboard_page':{'entities':[],'revision':catalog['revision']},
            'dashboard_activity':unavailable,
        }
        requested, release = Event(), Event()
        original = self.api.RequestHandlerClass.send_json
        def delayed(handler, value, status=200):
            if value is unavailable:
                requested.set()
                release.wait(5)
            return original(handler, value, status)

        self.addCleanup(release.set)
        with patch.object(self.api.RequestHandlerClass, 'send_json', delayed):
            self.ui.top()
            self.wd('/refresh', {})
            self.ui.connect()
            self.assertTrue(requested.wait(5))
            self.ui.wait("return document.querySelector('[data-activity-loading] i') && !document.querySelector('.pa-activity-graph')")
            self.assertFalse(self.ui.js("return [...document.querySelectorAll('[data-activity-day]')].some(d=>d.title.includes('수집 기록 없음'))"))
            release.set()
            self.ui.wait("return !!document.querySelector('[data-home-retry=activity]') && !document.querySelector('[data-activity-loading]')")

        actions['dashboard_activity'] = {'days':[]}
        self.ui.click('[data-home-retry=activity]')
        self.ui.wait("return !!document.querySelector('.pa-activity-graph') && !document.querySelector('[data-activity-loading]')")
        self.ui.wait("""const layout=document.querySelector('.pa-activity-dashboard');
            return layout && !layout.classList.contains('loom-surface')
                && [...layout.children].every(panel=>panel.querySelector(':scope > .loom-surface-skin'));""")
        self.assertTrue(self.ui.js("return [...document.querySelectorAll('[data-activity-day]')].some(d=>d.title.includes('수집 기록 없음'))"))

    def test_user_preparation_links_runtime_and_activity_across_output_filters(self):
        main,main_record=native('preparation-main')
        child,child_record=native('preparation-repair')
        main['presentation']={'scope':'operations','role':'main','visible':False}
        child['presentation']={'scope':'operations','role':'support','parent_job':main['id'],'visible':False}
        main_record['presentation']=main['presentation'];child_record['presentation']=child['presentation']
        child['state']='failed';child['properties']['state']='failed';child_record['state']='failed'
        main['properties']['category']='other';child['properties']['category']='development'
        members=[{'id':e['id'],'parent':None if e is main else main['id'],'state':e['state'],'label':e['label'],'runtime_refs':[]} for e in [main,child]]
        main_record['family']={'root':main['id'],'complete':True,'members':members}
        item={'id':'sim','revision':1,'manifest':{'dependencies':[],'runtime':{}},'used_by_profiles':[],
              'job_usage':[{'id':child['id'],'group_root':main['id'],'profile':'sim-check.r1','stages':['prepare','runtime'],'execution_receipts':[{'attempt':'early','stage':'prepare'}],'state':'failed'}],
              'executed_jobs':[child['id']],'jobs_complete':True}
        runtime={'id':'runtime:sim:1','kind':'runtime','label':'Simulation baseline','properties':{},'loom_runtime':item}
        catalog=self.api.fixture['catalog'];catalog.update(entities=[main,child,runtime],revision='preparation-family-v1',capabilities={'catalog_pages':True})
        self.api.fixture['jobs'].update({main['id']:main_record,child['id']:child_record})
        now=time.time();day=time.strftime('%Y-%m-%d',time.gmtime(now+9*3600))
        activity={'days':[{'day':day,'jobs':[{'id':main['id'],'time':now-10}],'job_count':1,'asset_count':0,'milliseconds':40000,'live':False,'unknown_time_count':0}]}
        self.api.fixture['search_actions']={'dashboard_page':{'entities':[main,child,runtime],'revision':catalog['revision'],'next_cursor':None},'dashboard_activity':activity}
        first=Event();second=Event();release=Event();original=self.api.RequestHandlerClass.send_json
        def delayed(handler,value,status=200):
            if value is activity:
                if not first.is_set():
                    first.set();release.wait(timeout=5);value={'days':[]}
                else:second.set()
            return original(handler,value,status)
        patcher=patch.object(self.api.RequestHandlerClass,'send_json',delayed);patcher.start();self.addCleanup(patcher.stop);self.addCleanup(release.set)
        self.ui.top();self.wd('/refresh',{});self.ui.connect()
        self.assertTrue(first.wait(timeout=5))
        # A new bootstrap arrives while the initial Activity reply is outstanding.
        catalog['revision']='preparation-family-v2'
        self.api.fixture['search_actions']['dashboard_page']['revision']=catalog['revision']
        self.ui.js("parent.postMessage({type:'pai-catalog-refresh'},'*')")
        self.assertTrue(second.wait(timeout=5));release.set()
        self.ui.wait("return document.querySelector('.pa-activity-heading small')?.textContent.includes('1 JOB')")
        self.assertTrue(any(a.get('action')=='dashboard_activity' and a['arguments']['view']=='all' for a in self.api.actions))
        self.assertTrue(any(a.get('action')=='dashboard_page' and a['arguments'].get('kinds')==['job'] and a['arguments']['view']=='all' for a in self.api.actions))
        history="[...document.querySelectorAll('.pa-panel')].find(p=>p.querySelector('h2')?.textContent.startsWith('종료 이력'))"
        self.ui.wait('return '+history+"?.querySelectorAll('tbody tr').length===2")
        self.assertTrue(self.ui.js('return !!'+history+""".querySelector('[data-entity="'+arguments[0]+'"]')""",child['id']))
        # A scientific bootstrap must not erase the fetched all-work rollup.
        catalog['activity']={'days':[]}
        self.ui.top();self.wd('/refresh',{});self.ui.frame()
        self.ui.wait("return document.querySelector('.pa-activity-heading small')?.textContent.includes('1 JOB')")
        self.ui.route(main['id'])
        self.ui.wait("return document.querySelector('#pa-content').textContent.includes('Related Jobs')")
        self.assertTrue(self.ui.js("return !!document.querySelector('[data-entity=\"'+arguments[0]+'\"]')",child['id']))
        self.assertIn('failed',self.ui.js("return document.querySelector('#pa-content').textContent"))
        self.ui.route(runtime['id'])
        self.ui.wait("return document.querySelector('#pa-content').textContent.includes('Pinned Job executions')")
        self.ui.click('details.pa-execution-options summary')
        self.assertEqual(self.ui.js("const row=[...document.querySelectorAll('details tr')].find(r=>r.querySelector('[data-entity=\"'+arguments[0]+'\"]'));return [...row.cells].slice(3,5).map(c=>c.textContent)",child['id']),['prepare · run','prepare'])
        self.assertTrue(self.ui.js("return !!document.querySelector('[data-entity=\"'+arguments[0]+'\"]') && !!document.querySelector('[data-entity=\"'+arguments[1]+'\"]')",child['id'],main['id']))

    def test_research_modes_hide_operational_fixtures_but_keep_direct_evidence(self):
        model={'id':'fixture-operational-model','kind':'model','label':'Operational fixture model',
            'namespace':'fixture','properties':{},'metrics':[],'relations':[],'artifacts':[],
            'presentation':{'scope':'operations','role':'test','visible':False}}
        self.api.fixture['catalog']['entities'].append(model)
        self.ui.top();self.wd('/refresh',{});self.ui.connect();self.ui.nav('Models')
        self.ui.wait("return document.querySelector('[data-research-view]')?.value==='all' && document.querySelector('#pa-content').innerText.includes(arguments[0])",model['label'])
        self.ui.js("const e=document.querySelector('[data-research-view]');e.value='operations';e.dispatchEvent(new Event('change',{bubbles:true}))")
        self.ui.wait("return document.querySelector('#pa-content').innerText.includes(arguments[0])",model['label'])
        self.ui.js("const e=document.querySelector('[data-research-view]');e.value='research';e.dispatchEvent(new Event('change',{bubbles:true}))")
        self.ui.wait("return !document.querySelector('#pa-content').innerText.includes(arguments[0])",model['label'])
        self.ui.route(model['id'])
        self.ui.wait("return document.querySelector('#pa-content').innerText.includes(arguments[0])",model['label'])
        self.assertFalse(self.api.actions)

    @classmethod
    def setUpClass(cls):
        binary=Path(os.environ.get('LOOM_TEST_FIREFOX',str(FIREFOX/'firefox')))
        gecko=Path(os.environ.get('LOOM_TEST_GECKODRIVER',str(FIREFOX/'geckodriver')))
        if not binary.is_file() or not gecko.is_file():raise RuntimeError('Firefox/geckodriver missing; set LOOM_TEST_FIREFOX and LOOM_TEST_GECKODRIVER')
        if os.environ.get('LOOM_TEST_WORKSPACE'):
            public=patch.object(server,'PUBLIC',Path(os.environ['LOOM_TEST_WORKSPACE']).resolve().parent)
            public.start();cls.addClassCleanup(public.stop)
        cls.api=make_mock();cls.web=server.make_server('127.0.0.1',0,'http://127.0.0.1:'+str(cls.api.server_port));cls.web.development=True
        for service in [cls.api,cls.web]:
            thread=Thread(target=service.serve_forever,kwargs={'poll_interval':.02},daemon=True);thread.start()
            cls.addClassCleanup(thread.join,2);cls.addClassCleanup(service.server_close);cls.addClassCleanup(service.shutdown)
        build=patch.object(server.build_version,'status',return_value={'build_id':'fixture','image_build_id':'fixture','live_source':True})
        build.start();cls.addClassCleanup(build.stop)
        profile_root=Path.home()/'snap/firefox/common'
        profile=tempfile.TemporaryDirectory(prefix='loom-mock-test-',dir=profile_root if profile_root.is_dir() else None);cls.addClassCleanup(profile.cleanup)
        with socket.socket() as sock:sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
        driver=subprocess.Popen([str(gecko),'--port',str(port),'--profile-root',profile.name],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        cls.addClassCleanup(driver.wait,10);cls.addClassCleanup(driver.terminate)
        endpoint='http://127.0.0.1:'+str(port)
        for _ in range(70):
            try:request(endpoint+'/status');break
            except URLError:time.sleep(.1)
        session=request(endpoint+'/session',{'capabilities':{'alwaysMatch':{'browserName':'firefox','moz:firefoxOptions':{'args':['-headless'],'binary':str(binary)},'timeouts':{'pageLoad':20000,'script':10000}}}})['value']['sessionId']
        cls.session=endpoint+'/session/'+session
        cls.addClassCleanup(lambda:request(cls.session,method='DELETE'))
        cls.base='http://127.0.0.1:'+str(cls.web.server_port)
    def wd(self,path,body=None):return request(self.session+path,body)['value']
    def setUp(self):
        self.api.errors.clear();self.api.fixture=fixture();self.api.actions.clear();self.api.calls.clear();self.ui=Workspace(self.wd)
        self.wd('/window/rect',{'width':1440,'height':1000});self.wd('/url',{'url':self.base})
        # Each fixture has a separate catalog. Persisted panes from a previous
        # test must not select a hidden menu or refer to removed fixture entities.
        # Reload/persistence behavior is still exercised within its own test.
        self.ui.top();self.ui.js('localStorage.clear();sessionStorage.clear()');self.wd('/refresh',{})
        self.ui.wait("return document.querySelector('iframe')?.hidden===false");self.ui.frame()
        self.ui.wait("return document.querySelector('[data-resource-panel]')?.textContent.includes('/loom/data/0')")
    def test_readable_preview_safely_preserves_content(self):
        source=(TESTS.parent.parent/'dashboard/workspace/text-preview.js').read_text()
        script=source+r"""
const done=arguments[arguments.length-1];
(async()=>{
 const json='{"id":9007199254740993,"nested":[true,{"x":"a\\\"b"}]}';
 const view=await loomTextElement(new Blob([json],{type:'application/json'}),'fixture.json');
 document.body.append(view);
 if(!view.querySelector('pre').textContent.includes('9007199254740993')||!view.querySelector('pre').textContent.includes('\n'))throw Error('JSON precision or formatting');
 view.querySelector('button').click();if(view.querySelector('pre').textContent!==json)throw Error('Raw toggle');view.remove();
 const md=loomMarkdown('# Heading\n\n**Bold** and `code`\n\n| A | B |\n| --- | --- |\n| 1 | 2 |\n\n<script>window.previewInjected=true</script>\n<img src=x onerror="window.previewInjected=true">\n[x](javascript:alert(1))');
 document.body.append(md);
 if(!md.querySelector('h2')||!md.querySelector('strong')||md.querySelectorAll('td').length!==2)throw Error('Markdown format');
 if(md.querySelector('script,img')||md.querySelector('[href^="javascript:"]')||window.previewInjected)throw Error('Unsafe Markdown');md.remove();
 const invalid=await loomTextElement(new Blob(['{bad'],{type:'application/json'}),'bad.json');
 if(!invalid.textContent.includes('JSON 문법 오류'))throw Error('Invalid JSON');
 const empty=await loomTextElement(new Blob([''],{type:'text/plain'}),'empty.txt');if(!empty.textContent.includes('빈 파일'))throw Error('Empty text');
 try{await loomTextElement(new Blob([new Uint8Array([255])],{type:'text/plain'}),'bad.txt');throw Error('Accepted invalid UTF8');}catch(error){if(error.message==='Accepted invalid UTF8')throw error;}
 done({markdown:true,json_precision:true,raw_toggle:true,unsafe_html_inert:true,invalid_json:true,empty_text:true,invalid_utf8:true});
})().catch(error=>done({error:String(error)}));
"""
        result=self.wd('/execute/async',{'script':script,'args':[]})
        self.assertNotIn('error',result)
        self.assertTrue(all(result.values()))

    def test_research_tool_list_and_detail_are_separate_and_escape_metadata(self):
        entity={'id':'tool:owner:planner:r1','kind':'tool','label':'Motion planner','namespace':'loom',
            'summary':'Research software','properties':{},'relations':[],'artifacts':[],
            'loom_extension':{'owner':'owner','revision':1,'sha256':'a'*64,
                'manifest':{'description':'<script>window.toolInjected=true</script>',
                    'source_pins':{'planner.py':'b'*64}}}}
        self.api.fixture['catalog']['entities'].append(entity)
        self.api.fixture['catalog']['revision']='tools-fixture'
        self.ui.js("parent.postMessage({type:'pai-catalog-refresh'},'*')")
        self.ui.wait("return document.querySelector('[data-sync-control]').textContent.includes('tools-fixture')")
        self.ui.nav('Tools')
        self.ui.wait("return document.querySelector('.pa-pane-body')?.textContent.includes('Motion planner')")
        self.ui.click('[data-entity="tool:owner:planner:r1"]')
        self.ui.wait("return document.querySelector('.pa-pane-body')?.textContent.includes('Research software')")
        self.assertTrue(self.ui.js("return document.querySelector('.pa-pane-body').textContent.includes('planner.py')"))
        self.assertFalse(self.ui.js("return !!window.toolInjected"))

    def test_dependency_categories_versions_origins_runtime_links_and_responsive_layout(self):
        ui=self.ui
        ref={'id':'python-image','revision':1,'entity':'runtime:python-image:1','label':'Python Runtime','current':True,'scope':'image'}
        runtime={'id':ref['entity'],'kind':'runtime','label':ref['label'],'namespace':'loom','properties':{},'relations':[],'artifacts':[],
            'loom_runtime':{'id':ref['id'],'revision':1,'legacy':False,'manifest':{'label':ref['label'],'runtime':{'image':'sha256:'+'a'*64},'dependencies':[],'validation':{'status':'passed'}},'used_by_profiles':[],'used_by_jobs':[]}}
        unit={'id':'dependency-python','name':'python','label':'Python','category':'languages','runtimes':[ref],
              'versions':[{'version':version,'installations':[{'origin':origin,'runtimes':[ref]}]} for version,origin in
                  [('3.11',{'type':'managed-directory','path':'/chosen/dependencies/'+('long-path/'*12)+'<img src=x onerror="window.dependencyInjected=true">'}),
                   ('3.12',{'type':'image','image':'sha256:'+'a'*64})]]}
        simulation={**unit,'id':'dependency-isaacsim','name':'isaacsim','label':'Isaac Sim','category':'simulation','versions':[{'version':'6.0.1','installations':[]}]}
        for value in (unit,simulation):
            self.api.fixture['catalog']['entities'].append({'id':'dependency:'+value['id'],'kind':'dependency','label':value['label'],'namespace':'loom','loom_dependency':value,'properties':{},'relations':[],'artifacts':[]})
        self.api.fixture['catalog']['entities'].append(runtime)
        self.api.fixture['catalog']['revision']='dependency-catalog';ui.js("parent.postMessage({type:'pai-catalog-refresh'},'*')")
        ui.wait("return document.querySelector('[data-sync-control]').textContent.includes('dependency-catalog')")
        ui.nav('Dependencies')
        self.assertEqual(ui.js("return document.querySelectorAll('[data-dependency-card]').length"),2)
        self.assertLessEqual(ui.js("return new Set([...document.querySelectorAll('[data-dependency-category]')].map(e=>Math.round(e.getBoundingClientRect().top))).size"),2)
        for width in (1440,500):
            ui.top();self.wd('/window/rect',{'width':width,'height':1000});ui.frame()
            self.assertTrue(ui.js("return document.querySelector('.pa-pane-body').scrollWidth<=document.querySelector('.pa-pane-body').clientWidth+1"))
            self.assertTrue(ui.js("""return [...document.querySelectorAll('.pa-dependency-group > h2')].every(heading=>{
                const title=document.createRange();
                title.selectNodeContents(heading.firstChild);
                const label=title.getBoundingClientRect(),count=heading.querySelector('small').getBoundingClientRect();
                return count.left>=label.right&&count.top<label.bottom&&count.bottom>label.top;
            })"""))
        ui.top();self.wd('/window/rect',{'width':1440,'height':1000});ui.frame()
        self.assertEqual(ui.js("return document.querySelectorAll('[data-dependency-card=dependency-python] .pa-dependency-versions span').length"),2)
        ui.click('[data-dependency-category=simulation]')
        self.assertEqual(ui.js("return document.querySelectorAll('[data-dependency-card]').length"),1)
        self.assertTrue(ui.js("return !!document.querySelector('[data-dependency-card=dependency-isaacsim]')"))
        ui.click('[data-dependency-category=""]')
        ui.js("const e=document.querySelector('[data-dependency-query]');e.value='3.11';e.dispatchEvent(new Event('input',{bubbles:true}))")
        self.assertEqual(ui.js("return document.querySelectorAll('[data-dependency-card]').length"),1)
        if os.environ.get('LOOM_TEST_SCREENSHOTS'):
            path=Path(os.environ['LOOM_TEST_SCREENSHOTS']);path.mkdir(parents=True,exist_ok=True)
            (path/'dependencies-list.png').write_bytes(base64.b64decode(self.wd('/screenshot')))
        ui.click('[data-entity="dependency:dependency-python"]')
        ui.wait("return !!document.querySelector('[data-dependency-home]')")
        self.assertNotIn('Unassigned',ui.js("return document.querySelector('.pa-pane-body').textContent"))
        self.assertIn('/chosen/dependencies/',ui.js("return document.querySelector('.pa-pane-body').textContent"))
        self.assertFalse(ui.js("return !!window.dependencyInjected || !!document.querySelector('.pa-dependency-installation img')"))
        for width in (1440,500):
            ui.top();self.wd('/window/rect',{'width':width,'height':1000});ui.frame()
            for theme in ('light','dark'):
                ui.click('[data-theme='+theme+']')
                self.assertTrue(ui.js("return document.querySelector('.pa-pane-body').scrollWidth<=document.querySelector('.pa-pane-body').clientWidth+1"))
                if os.environ.get('LOOM_TEST_SCREENSHOTS'):
                    path=Path(os.environ['LOOM_TEST_SCREENSHOTS']);path.mkdir(parents=True,exist_ok=True)
                    (path/('dependencies-'+str(width)+'-'+theme+'.png')).write_bytes(base64.b64decode(self.wd('/screenshot')))
        ui.click('[data-entity="runtime:python-image:1"]')
        ui.wait("return !!document.querySelector('[data-runtime-inventory]')")
        self.api.fixture['catalog']['runtime_catalog']={'status':'unavailable','runtimes':[]}
        self.api.fixture['catalog']['revision']='dependency-unavailable';ui.js("parent.postMessage({type:'pai-catalog-refresh'},'*')")
        ui.wait("return document.querySelector('[data-sync-control]').textContent.includes('dependency-unavailable')")
        ui.nav('Dependencies');ui.wait("return document.querySelector('[role=alert]')?.textContent==='Runtime catalog unavailable'")
        self.assertFalse(self.api.actions)

    def test_runtime_inventory_exact_dependencies_consumers_and_narrow_layout(self):
        item={'id':'simulation','revision':2,'sha256':'a'*64,'legacy':False,
            'manifest':{'label':'Simulation 6','runtime':{'image':'sha256:'+'b'*64,'network':'none'},
                'dependencies':[{'name':'sim','version':'6.0.0','kind':'python','url':'<img src=x onerror="window.runtimeInjected=true">'}],
                'installation':{'path':'/custom-dependencies/installations/simulation/attempt'},
                'validation':{'status':'passed','checks':{'physics-step':True}}},
            'used_by_profiles':[{'kind':'owner.training.r3','stages':['runtime']}],
            'used_by_jobs':[]}
        entity={'id':'runtime:simulation:2','kind':'runtime','label':'Simulation 6','namespace':'loom','summary':'Pinned environment',
            'loom_runtime':item,'properties':{},'relations':[],'artifacts':[]}
        self.api.fixture['catalog']['entities'].append(entity)
        self.api.fixture['catalog']['revision']='runtime-inventory'
        self.api.fixture['catalog']['runtime_catalog']={'status':'ok','installations':[{'runtime':'failed-environment','state':'failed','path':'/custom-dependencies/failed-attempt'}]}
        ui=self.ui;ui.js("parent.postMessage({type:'pai-catalog-refresh'},'*')")
        ui.wait("return document.querySelector('[data-sync-control]').textContent.includes('runtime-inventory')")
        ui.nav('Runtimes')
        ui.wait("return document.querySelector('[data-extension-card=\"runtime:simulation:2\"]')!==null")
        self.assertTrue(ui.js("return document.querySelector('.pa-pane-body').textContent.includes('failed-environment')"))
        ui.click('[data-entity="runtime:simulation:2"]')
        ui.wait("return document.querySelector('.pa-pane-body').textContent.includes('owner.training.r3')")
        text=ui.js("return document.querySelector('.pa-pane-body').textContent")
        for value in ('6.0.0','/custom-dependencies/','physics-step'):
            self.assertIn(value,text)
        self.assertNotIn('Unassigned',text)
        self.assertFalse(ui.js("return !!window.runtimeInjected"))
        for width in (1440,500):
            ui.top();self.wd('/window/rect',{'width':width,'height':1000});ui.frame()
            for theme in ('light','dark'):
                ui.click('[data-theme='+theme+']')
                self.assertTrue(ui.js("return document.querySelector('.pa-pane-body').scrollWidth<=document.querySelector('.pa-pane-body').clientWidth+1"))
                self.assertEqual(ui.js("return getComputedStyle(document.querySelector('.pa-document-tabs')).scrollbarWidth"),'thin')
                if folder:=os.environ.get('LOOM_TEST_SCREENSHOTS'):
                    output=Path(folder);output.mkdir(parents=True,exist_ok=True)
                    ui.top();(output/f'runtime-{theme}-{width}.png').write_bytes(base64.b64decode(self.wd('/screenshot')));ui.frame()

    def test_profile_combinations_purpose_owner_links_and_layout(self):
        tool_id,component_id=self.software_fixture();ui=self.ui
        profile={'kind':'owner.combo.r1','label':'Generate and evaluate <img src=x onerror="window.profileInjected=true">','sha256':'a'*64,
            'description':'Mixed work <img src=x onerror="window.profileInjected=true">',
            'usage':{'categories':['sdg','evaluation'],'execution_modes':['pilot','full']},
            'observed_usage':{'categories':['evaluation'],'execution_modes':['smoke']},
            'origin':{'type':'standalone','owner':'owner','id':'combo','revision':1},
            'namespace':'owner','owner_profile':{'id':'person','display_name':'Researcher'},'owner_kind':'user',
            'component':{'owner':'owner','id':'hybrid','revision':2,'entity':component_id,'requires':{},'classification':{'tags':['training']}},
            'tools':[{'owner':'owner','id':'planner','revision':1,'sha256':'d'*64,'alias':'planner','label':'Planner','requires':{'sim':'6.0'},'classification':{'tags':['motion-planning']}}],
            'stages':[{'stage':'prepare','lane':'cpu','environment':{'type':'legacy','id':'python','dependencies':None}},
                      {'stage':'runtime','lane':'gpu','environment':{'type':'registered','id':'simulation','revision':2,'entity':'runtime:simulation:2','dependencies':[{'name':'sim','version':'6.0','kind':'python'}]}},
                      {'stage':'on_error','lane':'cpu','environment':{'type':'legacy','id':'python','dependencies':None}}],
            'inputs':{},'outputs':{'data':'dataset'},'limits':{},'steps':[],'jobs':[]}
        entity={'id':'profile:owner.combo.r1','kind':'execution_profile','label':profile['label'],'summary':profile['description'],
                'owner_profile':profile['owner_profile'],'owner_kind':'user','loom_execution_profile':profile,'properties':{}}
        runtime={'id':'runtime:simulation:2','kind':'runtime','label':'Sim 6','properties':{},'loom_runtime':{'id':'simulation','revision':2,'legacy':False,
                 'manifest':{'runtime':{'image':'sha256:'+'c'*64},'dependencies':[{'name':'sim','version':'6.0'}]},
                 'used_by_profiles':[{'kind':profile['kind'],'stages':['runtime']}],'used_by_jobs':[]}}
        legacy=copy.deepcopy(entity);legacy['id']='profile:legacy';legacy['label']='Legacy Profile';legacy['owner_profile']={'id':'other-person','display_name':'Researcher'}
        legacy['loom_execution_profile'].update(kind='legacy',label='Legacy Profile',usage=None)
        self.api.fixture['catalog']['entities'].extend([entity,legacy,runtime]);self.api.fixture['catalog']['revision']='profile-combinations'
        ui.js("parent.postMessage({type:'pai-catalog-refresh'},'*')");ui.wait("return document.querySelector('[data-sync-control]').textContent.includes('profile-combinations')")
        ui.nav('Profiles')
        self.assertEqual(ui.js("return document.querySelectorAll('[data-extension-card]').length"),2)
        self.assertIn('Researcher',ui.js("return document.querySelector('[data-extension-card]').textContent"))
        ui.js("const field=document.querySelector('[data-extension-query]');field.value='Pilot-test';field.dispatchEvent(new Event('input',{bubbles:true}))")
        self.assertEqual(ui.js("return document.querySelectorAll('[data-extension-card]').length"),1)
        ui.js("const field=document.querySelector('[data-extension-query]');field.value='';field.dispatchEvent(new Event('input',{bubbles:true}))")
        ui.js("const field=document.querySelector('[data-extension-owner]');field.value='person';field.dispatchEvent(new Event('change',{bubbles:true}))")
        self.assertEqual(ui.js("return [...document.querySelectorAll('[data-extension-card]')].map(e=>e.dataset.extensionCard)"),['profile:owner.combo.r1'])
        ui.click('[data-entity="profile:owner.combo.r1"]');ui.wait("return !!document.querySelector('[data-profile-declared]')")
        for value in ('SDG','Evaluation','Pilot-test','Full'):
            self.assertIn(value,ui.js("return document.querySelector('[data-profile-declared]').textContent"))
        self.assertNotIn('Smoke-test',ui.js("return document.querySelector('[data-profile-declared]').textContent"))
        ui.click('details:has([data-profile-observed]) summary')
        self.assertIn('Smoke-test',ui.js("return document.querySelector('[data-profile-observed]').textContent"))
        self.assertNotIn('의존성 미기록',ui.js("return document.querySelector('[data-profile-stage=prepare]').textContent"))
        self.assertFalse(ui.js("return !!window.profileInjected"))
        self.assertEqual(ui.js("return document.querySelectorAll('.pa-profile-software [data-software-kind]').length"),2)
        self.assertIn('Motion planning',ui.js("return document.querySelector('.pa-profile-software').textContent"))
        self.assertIn('sim 6.0',ui.js("return document.querySelector('[data-profile-stage=runtime]').textContent"))
        self.assertTrue(ui.js("return !!document.querySelector('[data-go=profiles][aria-current=page]')"))
        self.assertTrue(ui.js("return document.querySelector('[data-profile-stage=on_error]').classList.contains('is-conditional')"))
        self.assertFalse(ui.js("return [...document.querySelectorAll('.pa-execution-options')].find(e=>e.textContent.includes('SHA256')).open"))
        for width in (1440,500):
            ui.top();self.wd('/window/rect',{'width':width,'height':1000});ui.frame()
            for theme in ('light','dark'):
                ui.click('[data-theme='+theme+']')
                self.assertTrue(ui.js("return [...document.querySelectorAll('.pa-execution-options')].every(e=>getComputedStyle(e).display!=='none'&&e.getBoundingClientRect().height>0)"))
                self.assertTrue(ui.js("return document.querySelector('.pa-pane-body').scrollWidth<=document.querySelector('.pa-pane-body').clientWidth+1"))
                if folder:=os.environ.get('LOOM_TEST_SCREENSHOTS'):
                    output=Path(folder);output.mkdir(parents=True,exist_ok=True)
                    ui.top();(output/f'profiles-{theme}-{width}.png').write_bytes(base64.b64decode(self.wd('/screenshot')));ui.frame()
        ui.click('[data-entity="runtime:simulation:2"]');ui.wait("return document.querySelector('.pa-pane-body').textContent.includes('Dependencies')")
        ui.click('[data-entity="profile:owner.combo.r1"]');ui.wait("return !!document.querySelector('[data-profile-declared]')")
        ui.click('[data-extension-open="tool:owner:planner:r2"]')
        ui.wait("return document.querySelector('.pa-pane-body').textContent.includes('planner/old_solver.py')")

    def software_fixture(self):
        tool_id='tool:owner:planner:r2';component_id='component:owner:hybrid:r2'
        profile={'kind':'owner.hybrid.run.r2','tools':{'planner':{'owner':'owner','id':'planner','revision':1}},
                 'stages':[{'stage':'runtime','lane':'cpu','runtime':'python','command':['python3','/component/hybrid.py']}],
                 'limits':{'timeout_seconds':60,'max_attempts':1}}
        rows=[{'id':tool_id,'kind':'tool','label':'Motion planner','namespace':'owner','summary':'Reusable motion planning library',
            'properties':{},'relations':[],'artifacts':[],'loom_extension':{'owner':'owner','id':'planner','revision':2,
            'manifest':{'description':'Reusable planner','source_pins':{'planner/new_solver.py':'b'*64}},
            'revisions':[{'revision':2,'label':'Motion planner','description':'Second revision','source_pins':{'planner/new_solver.py':'b'*64},'sha256':'a'*64,'used_by':[]},
                         {'revision':1,'label':'Motion planner v1','description':'<script>window.softwareInjected=true</script>','source_pins':{'planner/old_solver.py':'c'*64},'sha256':'d'*64,
                          'used_by':[{'kind':profile['kind'],'alias':'planner','owner':'owner','component':component_id}]}]}},
            {'id':component_id,'kind':'component','label':'Hybrid lifecycle','namespace':'owner','summary':'Prepare and run a hybrid Job',
             'properties':{},'relations':[],'artifacts':[],'loom_extension':{'owner':'owner','id':'hybrid','revision':2,'manifest':{'description':'Thin lifecycle adapter'},
             'revisions':[{'revision':2,'label':'Hybrid lifecycle','source_pins':{'hybrid.py':'e'*64},'profiles':[profile]}]}},
            {'id':'tool:other:policy:r1','kind':'tool','label':'Policy runner','namespace':'other','summary':'Policy inference wrapper',
             'properties':{},'relations':[],'artifacts':[],'loom_extension':{'owner':'other','id':'policy','revision':1,'manifest':{'source_pins':{'policy.py':'f'*64}}}}]
        self.api.fixture['catalog']['entities'].extend(rows)
        self.api.fixture['catalog']['revision']='software-browser-fixture'
        self.ui.js("parent.postMessage({type:'pai-catalog-refresh'},'*')")
        self.ui.wait("return document.querySelector('[data-sync-control]').textContent.includes('software-browser-fixture')")
        self.ui.nav('Tools')
        return tool_id,component_id

    def test_software_inventory_filters_and_distinct_navigation_icon(self):
        tool_id,component_id=self.software_fixture();ui=self.ui
        self.assertTrue(ui.js("return !!document.querySelector('[data-hub-page=tools] svg[data-lucide=hammer]') && !!document.querySelector('[data-go=issues] svg[data-lucide=wrench]')"))
        ui.nav('Tools')
        self.assertEqual(ui.js("return document.querySelectorAll('[data-extension-card]').length"),2)
        ui.js("const f=document.querySelector('[data-extension-owner]');f.value='owner';f.dispatchEvent(new Event('change',{bubbles:true}))")
        self.assertEqual(ui.js("return [...document.querySelectorAll('[data-extension-card]')].map(n=>n.dataset.extensionCard)"),[tool_id])
        ui.js("const f=document.querySelector('[data-extension-query]');f.value='no match';f.dispatchEvent(new Event('input',{bubbles:true}))")
        self.assertTrue(ui.js("return document.querySelector('.pa-extension-empty').textContent.includes('조건에 맞는')"))
        ui.click('[data-extension-clear]');ui.nav('Components')
        self.assertTrue(ui.js("return !!document.querySelector('[data-extension-card=\"'+arguments[0]+'\"]')",component_id))
        self.assertTrue(ui.js("return [...document.querySelectorAll('[data-extension-card]')].every(n=>n.querySelector('[data-kind=component]'))"))
        self.assertFalse(self.api.actions)

    def test_software_category_tags_filter_without_definitions_or_mixed_kinds(self):
        tool_id,component_id=self.software_fixture();ui=self.ui
        for e in self.api.fixture['catalog']['entities']:
            if e['id']==tool_id:e['loom_extension']['classification']={'tags':['motion-planning']}
            if e['id']=='tool:other:policy:r1':e['loom_extension']['classification']={'tags':['policy']}
        self.api.fixture['catalog']['revision']='classification-tags'
        ui.js("parent.postMessage({type:'pai-catalog-refresh'},'*')")
        ui.wait("return !!document.querySelector('[data-software-tag=motion-planning]')")
        ui.click('[data-software-tag=motion-planning]')
        self.assertEqual(ui.js("return [...document.querySelectorAll('[data-extension-card]')].map(e=>e.dataset.extensionCard)"),[tool_id])
        ui.click('[data-entity="'+tool_id+'"]')
        visible=ui.js("return document.querySelector('.pa-pane-body').innerText")
        self.assertIn('Motion planning',visible)
        for unwanted in ['Job 안에서 호출하는','연구 소프트웨어입니다','Research software']:
            self.assertNotIn(unwanted,visible)
        ui.nav('Components')
        self.assertTrue(ui.js("return [...document.querySelectorAll('[data-extension-card]')].every(e=>e.dataset.extensionCard.startsWith('component:'))"))
        self.assertTrue(ui.js("return !!document.querySelector('[data-hub-page=components][aria-current=page]')"))

    def test_software_revisions_and_profile_links_keep_exact_tool_revision(self):
        tool_id,component_id=self.software_fixture();ui=self.ui
        item=next(e['loom_extension'] for e in self.api.fixture['catalog']['entities'] if e['id']==tool_id)
        item['classification']={'label':'Latest planner','tags':['policy']}
        item['revisions'][0]['classification']=item['classification']
        item['revisions'][1]['classification']={'label':'Pinned planner','tags':['motion-planning']}
        self.api.fixture['catalog']['revision']='software-revision-tags'
        ui.js("parent.postMessage({type:'pai-catalog-refresh'},'*')")
        ui.wait("return document.querySelector('[data-sync-control]').textContent.includes('software-revision-tags')")
        ui.nav('Components')
        ui.click('[data-entity="'+component_id+'"]')
        ui.wait("return !!document.querySelector('[data-extension-open]')")
        self.assertIn('/component/hybrid.py',ui.js("return document.querySelector('.pa-extension-stages').textContent"))
        ui.click('[data-extension-open="'+tool_id+'"]')
        ui.wait("return document.querySelector('[data-extension-select=\"1\"]')?.getAttribute('aria-pressed')==='true'")
        self.assertTrue(ui.js("return document.querySelector('.pa-pane-body h1').textContent.includes('Pinned planner')"))
        self.assertTrue(ui.js("return document.querySelector('.pa-pane-body').innerText.includes('Motion planning')"))
        self.assertTrue(ui.js("return document.querySelector('.pa-extension-detail-grid').textContent.includes('planner/old_solver.py')"))
        self.assertTrue(ui.js("return document.querySelector('.pa-extension-consumer').textContent.includes('owner.hybrid.run.r2')"))
        ui.click('[data-extension-select="2"]')
        self.assertTrue(ui.js("return document.querySelector('.pa-pane-body h1').textContent.includes('Latest planner')"))
        self.assertTrue(ui.js("return document.querySelector('.pa-extension-detail-grid').textContent.includes('planner/new_solver.py')"))
        self.assertFalse(ui.js("return document.querySelector('.pa-extension-detail-grid').textContent.includes('planner/old_solver.py')"))
        ui.click('[data-extension-select="1"]')
        self.api.fixture['catalog']['revision']='software-background-refresh'
        ui.js("parent.postMessage({type:'pai-catalog-refresh'},'*')")
        ui.wait("return document.querySelector('[data-sync-control]').textContent.includes('software-background-refresh')")
        self.assertEqual(ui.js("return document.querySelector('[data-extension-select=\"1\"]').getAttribute('aria-pressed')"),'true')
        ui.route('tool:owner:planner:r1')
        ui.wait("return document.querySelector('[data-extension-version]')?.value==='1'")
        self.assertTrue(ui.js("return document.querySelector('.pa-extension-detail-grid').textContent.includes('planner/old_solver.py')"))
        ui.js("const select=document.querySelector('[data-extension-version]');select.value='2';select.dispatchEvent(new Event('change',{bubbles:true}))")
        self.assertTrue(ui.js("return document.querySelector('.pa-extension-detail-grid').textContent.includes('planner/new_solver.py')"))
        self.assertFalse(ui.js("return !!window.softwareInjected"))
        ui.top()
        ui.js("const saved=structuredClone(history.state);for(const pane of saved.paiTabsV25.workspace.panes)for(const tab of pane.tabs)if(tab.view.entity)tab.view.page='experiments';history.replaceState(saved,'',location.href)")
        self.wd('/refresh',{});ui.wait("return !document.querySelector('iframe').hidden");ui.frame()
        ui.wait("return !!document.querySelector('.pa-extension-detail-grid')")
        self.assertEqual(ui.js("return document.querySelector('[data-hub-page=tools]').getAttribute('aria-current')"),'page')
        self.assertEqual(ui.js("return document.querySelector('[data-extension-version]').value"),'2')
        self.assertFalse(self.api.actions)

    def test_software_inventory_and_details_fit_light_dark_narrow_views(self):
        tool_id,_=self.software_fixture();ui=self.ui
        for width in (1440,500):
            ui.top();self.wd('/window/rect',{'width':width,'height':1000});ui.frame()
            for theme in ('light','dark'):
                ui.click('[data-theme='+theme+']')
                for view in ('list','detail'):
                    if view=='detail':ui.click('[data-entity="'+tool_id+'"]')
                    ui.wait("return [...document.querySelectorAll('.pa-pane-body')].every(p=>p.scrollWidth<=p.clientWidth+1)")
                    ui.wait("return [...document.querySelectorAll('.pa-pane-body .pa-panel')].filter(p=>p.getBoundingClientRect().top<innerHeight).every(p=>p.querySelector(':scope > .loom-surface-skin')?.hasAttribute('viewBox'))")
                    if folder:=os.environ.get('LOOM_TEST_SOFTWARE_SHOTS'):
                        output=Path(folder);output.mkdir(parents=True,exist_ok=True)
                        ui.top();(output/f'software-{view}-{theme}-{width}.png').write_bytes(base64.b64decode(self.wd('/screenshot')));ui.frame()
                    if view=='detail':ui.click('[data-extension-home]')
        self.assertFalse(self.api.actions)

    def test_dataset_properties_are_consistent_and_source_metadata_is_lazy(self):
        import copy
        entity=copy.deepcopy(next(e for e in self.api.fixture['catalog']['entities'] if e['id']=='fixture-model'))
        entity.update(id='fixture-dataset',kind='dataset',label='Fixture dataset',
            properties={'actual_adopted_membership':[{'id':'episode-private','large':'payload'}],'frames':999},
            dataset_overview={'role':'evaluation_conditions','count':0,'count_unit':'cases','frames':None,
                'frames_missing_reason':'not_applicable','inputs':[{'kind':'other','status':'absent'}],'splits':[]})
        before=copy.deepcopy(entity)
        self.api.fixture['catalog']['entities'].append(entity)
        self.api.fixture['catalog']['revision']='dataset-properties'
        ui=self.ui
        ui.js("parent.postMessage({type:'pai-catalog-refresh'},'*')")
        ui.wait("return document.querySelector('[data-sync-control]').textContent.includes('dataset-properties')")
        ui.top();self.wd('/url',{'url':self.base+'/#/entities/fixture-dataset'});ui.frame()
        ui.wait("return !!document.querySelector('details[data-output-record]')")
        facts=ui.js("return document.querySelector('.pa-research-overview').textContent")
        self.assertIn('Cases0',facts)
        self.assertNotIn('Frames999',facts)
        self.assertFalse(ui.js("return !!document.querySelector('.pa-research-overview [data-research-fact=frames]')"))
        self.assertFalse(ui.js("return document.querySelector('details[data-output-record] pre').textContent.includes('episode-private')"))
        ui.click('[data-output-sources]>summary');ui.click('details[data-output-record] summary')
        ui.wait("return document.querySelector('details[data-output-record] pre').textContent.includes('episode-private')")
        self.assertEqual(entity,before)

    def test_dataset_list_normalizes_producer_prose_and_wraps_facts(self):
        import copy
        source=next(e for e in self.api.fixture['catalog']['entities'] if e['id']=='fixture-model')
        cases=[('rich','training_observations','episodes',140,82714,[
            {'kind':'rgb','status':'present','value':'Head wrist paired 15Hz long camera provenance'},
            {'kind':'state','status':'present','value':'actual robot state 30Hz native controls'},
            {'kind':'action','status':'present','value':'FF60 normalized counters'},
            {'kind':'depth','status':'absent'}]),
            ('legacy','training_observations','clips',140,147665,[{'kind':'vision','status':'present','value':'RGB · RGB-D'}]),
            ('annotated','diagnostic_observations','episodes',1,12,[{'kind':'vision','status':'present','value':'RGB-D (recorded observations)'}]),
            ('conditions','evaluation_conditions','cases',0,None,[{'kind':'rgb','status':'absent'}])]
        for key,role,unit,count,frames,inputs in cases:
            entity=copy.deepcopy(source)
            entity.update(id='dataset-'+key,kind='dataset',label='Dataset '+key,
                summary='planned140/started140/adopted140/rejected0/internal-batch-diagnostics',
                dataset_overview={'role':role,'count_unit':unit,'count':count,'frames':frames,
                    'frames_missing_reason':'not_applicable','inputs':inputs,
                    'splits':[{'id':'train','count':100},{'id':'validation','count':20},{'id':'test','count':20}] if key=='rich' else []})
            self.api.fixture['catalog']['entities'].append(entity)
        before=copy.deepcopy(self.api.fixture['catalog']['entities'])
        self.api.fixture['catalog']['revision']='dataset-list-fixed'
        ui=self.ui;ui.js("parent.postMessage({type:'pai-catalog-refresh'},'*')")
        ui.wait("return document.querySelector('[data-sync-control]').textContent.includes('dataset-list-fixed')")
        ui.nav('Datasets')
        ui.wait("return document.querySelectorAll('.pa-dataset-row').length===4")
        ui.click('[data-output-purpose=research]');ui.wait("return document.querySelectorAll('.pa-dataset-row').length===3");ui.click('[data-output-purpose=all]');ui.wait("return document.querySelectorAll('.pa-dataset-row').length===4")
        self.assertFalse(ui.js("return !![...document.querySelectorAll('[data-catalog-task-card]')].find(e=>e.dataset.catalogTaskCard==='')"))
        text=ui.js("return ['rich','legacy','annotated','conditions'].map(id=>document.querySelector('[data-output-id=dataset-'+id+']').innerText)")
        self.assertIn('Episodes\n140',text[0])
        self.assertIn('Split\n100/20/20\nTag\n-',text[0])
        self.assertEqual(ui.js("return document.querySelector('[data-output-id=dataset-rich] [data-research-fact=split] dd').title"),
                         'train 100 / validation 20 / test 20')
        self.assertIn('Episodes\nMissing',text[1])
        self.assertIn('Episodes\n1',text[2])
        self.assertIn('Episodes\nMissing',text[3])
        for row in text:
            for raw in ['internal-batch-diagnostics','FF60','30Hz','camera provenance','82,714','Cases','RGB']:
                self.assertNotIn(raw,row)
        for width in (1440,500):
            ui.top();self.wd('/window/rect',{'width':width,'height':1000});ui.frame()
            for theme in ('light','dark'):
                ui.click('button[data-theme='+theme+']')
                self.assertTrue(ui.js("return [...document.querySelectorAll('.pa-dataset-row')].every(e=>e.scrollWidth<=e.clientWidth+1)"))
                self.assertTrue(ui.js("return [...document.querySelectorAll('.pa-dataset-row dd')].every(e=>getComputedStyle(e).wordBreak!=='break-all')"))
        ui.route('dataset-rich')
        ui.wait("return !!document.querySelector('details[data-output-record]')")
        ui.click('[data-output-sources]>summary');ui.click('details[data-output-record] summary')
        ui.wait("return document.querySelector('details[data-output-record] pre').textContent.includes('FF60')")
        self.assertEqual(self.api.fixture['catalog']['entities'],before)

    def test_release_check_is_visible_and_manual_request_does_not_mutate_jobs(self):
        ui=self.ui
        ui.wait("return document.querySelector('[data-loom-updates]')?.textContent==='Up to date'")
        ui.click('[data-loom-updates]')
        ui.wait("return document.querySelector('.loom-update-panel')?.textContent.includes('0.1.0-alpha.14')")
        ui.click('[data-update-now]')
        ui.wait("return document.querySelector('[data-loom-updates]')?.textContent==='Checking…'")
        self.assertIn(('POST','/api/updates/check'),self.api.calls)
        self.assertEqual(self.api.actions,[])
        ui.top();self.assertTrue(ui.js("return document.querySelector('#loom-entry').hidden"))
        self.assertFalse(ui.js("return !!document.querySelector('#loom-access')"))

    def test_brand_motion_has_long_empty_interval_and_shared_theme(self):
        ui=self.ui
        ui.wait("return document.querySelector('.pa-brand .loom-logo-token')?.getAnimations().length===2")
        def at(ms):
            return ui.js("""const logo=document.querySelector('.pa-brand .loom-logo');
              for(const a of logo.getAnimations({subtree:true})){a.pause();a.currentTime=arguments[0]}
              return {opacity:Number(getComputedStyle(logo.querySelector('.loom-logo-token')).opacity),
                gate:getComputedStyle(logo.querySelector('.loom-logo-gate')).transform,
                durations:logo.getAnimations({subtree:true}).map(a=>a.effect.getTiming().duration)};""",ms)
        for ms in [0,3500,10000,11900]:
            state=at(ms);self.assertEqual(state['opacity'],0)
            self.assertEqual(state['gate'],'matrix(1, 0, 0, 1, 0, 0)')
            self.assertEqual(set(state['durations']),{12000})
        self.assertEqual(at(6500)['opacity'],1)
        self.assertFalse(ui.js("return !!document.querySelector('#loom-brand-scene')"))
        for theme,color in [('light','rgb(66, 69, 72)'),('dark','rgb(225, 227, 230)')]:
            ui.js("document.querySelector('#pai-studio').style.colorScheme=arguments[0]",theme)
            self.assertEqual(ui.js("return getComputedStyle(document.querySelector('.loom-logo-base')).fill"),color)

    def test_missing_identity_does_not_restore_token_entry(self):
        self.web.development=False
        self.addCleanup(setattr,self.web,'development',True)
        self.ui.top();self.wd('/url',{'url':self.base})
        self.ui.wait("return document.querySelector('#loom-entry-retry')?.hidden===false")
        self.assertFalse(self.ui.js("return !!document.querySelector('#loom-access-token,#loom-access-form')"))
        self.assertTrue(self.ui.js("return document.querySelector('iframe').hidden"))
        self.assertIn('Tailscale',self.ui.js("return document.querySelector('#loom-access-status').textContent"))

    def test_sso_account_ui_and_reload(self):
        # Browser lifecycle uses local identity; HTTP trust and real cookies are covered in test_sso.
        class Auth:
            origin=self.base
            active=False
            def authorize(auth,network,admission=None):return {'name':'SSO Member','login':'member@example.test'}
            def issue(auth,identity,headers):auth.active=True;return 'fixture-session=1; Path=/; HttpOnly; SameSite=Lax'
            def session(auth,headers):
                return {'user':{'name':'SSO Member','login':'member@example.test'},'csrf':'fixture-csrf','expires':9999999999} if auth.active and 'fixture-session=1' in headers.get('Cookie','') else None
            def assertion(auth,identity):return 'fixture-relay'
            def logout(auth,headers):auth.active=False;return 'fixture-session=; Path=/; Max-Age=0'
        trust=patch.object(server.WebHandler,'tailnet_headers',return_value={'Tailscale-User-Login':'member@example.test'});trust.start();self.addCleanup(trust.stop)
        self.web.sso=Auth();self.addCleanup(setattr,self.web,'sso',None)
        self.wd('/frame',{'id':None});self.wd('/url',{'url':self.base})
        self.ui.wait("return document.querySelector('#loom-sso-login')?.hidden===false")
        self.assertFalse(self.ui.js("return !!document.querySelector('#loom-access-form')"))
        self.ui.js("document.querySelector('#loom-sso-login').click()")
        self.ui.wait("return !document.querySelector('iframe').hidden");self.ui.frame()
        self.ui.wait("return document.querySelector('[data-loom-session-name]')?.textContent==='SSO Member'")
        self.wd('/frame',{'id':None})
        with patch.dict(self.api.errors,{'/api/dashboard/shell':503}):
            self.wd('/refresh',{})
            self.ui.wait("return document.querySelector('#loom-access-status')?.textContent.includes('503')")
            self.assertTrue(self.ui.js("return document.querySelector('#loom-sso-login').hidden"))
            self.ui.js('window.retryProbe=1')
        self.ui.click('#loom-entry-retry')
        self.ui.wait("return !document.querySelector('iframe').hidden")
        self.assertEqual(self.ui.js('return window.retryProbe'),1)
        self.ui.wait("return !document.querySelector('iframe').hidden");self.ui.frame()
        self.ui.wait("return document.querySelector('[data-loom-session-name]')?.textContent==='SSO Member'")
        self.assertTrue(self.ui.js("return !!document.querySelector('.pa-sidebar [data-loom-session]') && !document.querySelector('.pa-top [data-loom-session]')"))
        self.ui.click('.pa-profile-trigger')
        self.ui.wait("return document.querySelector('.pa-loom-tailnet')?.textContent.includes('member@example.test')")
        self.assertFalse(self.ui.js("return !!document.querySelector('.pa-loom-access')"))
        self.assertTrue(self.ui.js("return document.querySelector('[data-go=access]').textContent==='Tailscale'"))
        self.ui.js("parent.postMessage({type:'pai-catalog-refresh'},'*')")
        self.assertFalse(self.ui.js("return !!document.querySelector('[data-loom-logout]')"))


    def test_tailnet_member_order_and_responsive_layout(self):
        import test_admission as fixture_access
        f=fixture_access.AdmissionTests();f.setUp();self.addCleanup(f.doCleanups)
        members=[{'id':'old','loginName':'a.long.member.email.for.wrapping@example.test','displayName':'Earlier Member','role':'Member','status':'ready','created':'2026-10-01T00:00:00Z'},
                 {'id':'new','loginName':'new@example.test','displayName':'New Member','role':'Member','status':'ready','created':'2026-10-03T00:00:00Z'}]
        member_patch=patch.object(f.a,'members',return_value=members);member_patch.start();self.addCleanup(member_patch.stop)
        f.a.request(f.user)
        class Auth:
            origin=self.base
            def session(auth,headers):return {'user':{**f.admin,'name':'Machine Owner'},'csrf':'fixture-admin-csrf'}
            def assertion(auth,identity):return 'fixture-relay'
        self.web.sso=Auth();self.web.admission=f.a
        self.addCleanup(setattr,self.web,'sso',None);self.addCleanup(delattr,self.web,'admission')
        ui=self.ui;ui.top();self.wd('/url',{'url':self.base})
        ui.wait("return !document.querySelector('iframe').hidden");ui.frame()
        ui.wait("return !!document.querySelector('.pa-profile-trigger')");ui.click('.pa-profile-trigger')
        ui.wait("return document.querySelectorAll('[data-tailnet-member]').length===3")
        self.assertEqual(ui.js("return [...document.querySelectorAll('[data-tailnet-member]')].slice(1).map(e=>e.dataset.tailnetMember)"),['old','new'])
        self.assertTrue(ui.js("return document.querySelector('[data-tailnet-member]').dataset.tailnetMember.startsWith('admin:')"))
        self.assertEqual(ui.js("return [...document.querySelectorAll('.pa-loom-tailnet h2')].map(e=>e.childNodes[0].textContent.trim())"),['Account','Member','SSH','Access Request','Agent Tokens'])
        self.assertEqual(ui.js("return document.querySelectorAll('[data-go=access] .pa-tailscale-symbol path').length"),9)
        self.assertFalse(ui.js("return !!document.querySelector('[data-loom-logout]')"))
        for width in [1440,390]:
            ui.top();self.wd('/window/rect',{'width':max(width,500),'height':1000});ui.js("document.querySelector('iframe').style.width=arguments[0]+'px'",width);ui.frame();ui.wait("return innerWidth===arguments[0]",width)
            for theme in ['light','dark']:
                ui.click('button[data-theme='+theme+']')
                self.assertTrue(ui.js("return [...document.querySelectorAll('.pa-pane-body')].every(p=>p.scrollWidth<=p.clientWidth+1)"))
                self.assertTrue(ui.js("return [...document.querySelectorAll('.pa-tailnet-table-wrap')].every(p=>p.scrollWidth<=p.clientWidth+1)"))
                if folder:=os.environ.get('LOOM_TEST_SCREENSHOTS'):
                    output=Path(folder);output.mkdir(parents=True,exist_ok=True);ui.top();(output/f'tailnet-{theme}-{width}.png').write_bytes(base64.b64decode(self.wd('/screenshot')));ui.frame()
        ui.top();ui.js("document.querySelector('iframe').style.width=''")

    def test_shared_machine_request_accept_approve_and_revoke(self):
        import test_sharing as fixture_sharing
        from admission_http import PublicHandler,ReceiptAuth
        from http.server import ThreadingHTTPServer
        f=fixture_sharing.SharingTests();f.setUp();self.addCleanup(f.doCleanups)
        public=ThreadingHTTPServer(('127.0.0.1',0),PublicHandler)
        origin='http://127.0.0.1:'+str(public.server_port)
        f.a.config['origin']=origin;f.a.config['dashboard_origin']=self.base
        public.admission=f.a;public.sso=ReceiptAuth(f.a);public.gateway=True
        public.sso.cookie='fixture-sharing-receipt'
        public.sso.set_cookie=lambda name,value,ttl:f'{name}={value}; Path=/; HttpOnly; SameSite=Lax; Max-Age={ttl}'
        thread=Thread(target=public.serve_forever,kwargs={'poll_interval':.02},daemon=True);thread.start()
        self.addCleanup(thread.join,2);self.addCleanup(public.server_close);self.addCleanup(public.shutdown)
        class Auth:
            origin=self.base
            active=False
            def session(auth,headers):return {'user':f.admin,'csrf':'fixture-admin-csrf'} if auth.active else None
            def assertion(auth,identity):return 'fixture-relay'
        auth=Auth();self.web.sso=auth;self.web.admission=f.a
        self.addCleanup(setattr,self.web,'sso',None);self.addCleanup(delattr,self.web,'admission')
        # An unapproved external visitor cannot reach the private probe.
        self.web.admission=None
        ui=self.ui;ui.top();self.wd('/url',{'url':origin})
        ui.wait("return !document.querySelector('#request').hidden")
        ui.wait("return document.documentElement.classList.contains('loom-scene-ready')")
        self.assertEqual(ui.js("return getComputedStyle(document.querySelector('.card')).backdropFilter"),'blur(30px) saturate(1.4)')
        self.assertEqual(ui.js("return getComputedStyle(document.querySelector('.card-shadow')).filter"),'none')
        self.assertEqual(ui.js("return document.querySelector('.loom-logo-gate').getAnimations()[0].effect.getTiming().duration"),8000)
        if folder:=os.environ.get('LOOM_TEST_SCREENSHOTS'):
            output=Path(folder);output.mkdir(parents=True,exist_ok=True)
            for theme in ['light','dark']:
                ui.js("window.LoomTheme.set(arguments[0])",theme)
                time.sleep(.6)
                (output/f'landing-applied-{theme}.png').write_bytes(base64.b64decode(self.wd('/screenshot')))
        self.assertTrue(ui.js("const b=document.querySelector('.wordmark').getBoundingClientRect(),h=document.querySelector('.hostname').getBoundingClientRect();return h.top>=b.bottom && Math.abs((h.left+h.width/2)-(b.left+b.width/2))<1"))
        self.assertTrue(ui.js("return !document.querySelector('.card #retry-connection') && !!document.querySelector('.entry-stack > #retry-connection') && !document.querySelector('h1')"))
        ui.js("document.querySelector('#email').value='typo@example.test'");ui.click('#request-form button')
        ui.wait("return !document.querySelector('#sent').hidden")
        self.assertFalse(ui.js("return !!document.querySelector('#device-form')"))
        self.assertIn('Request access via Tailscale',ui.js("return document.querySelector('#request-form button').textContent"))
        self.assertTrue(ui.js("return !!document.querySelector('#request-form button svg')"))
        ui.wait("return document.querySelector('#request-note').textContent.includes('기다려')")
        with f.a.db() as c:pending=dict(c.execute("SELECT * FROM share_requests WHERE email='typo@example.test'").fetchone())
        ui.wait("return document.querySelector('.card-shadow').getAnimations({subtree:true}).every(a=>a.constructor.name!=='Animation')")
        ui.js("""window.motionBefore={width:document.querySelector('#request-visual').getBoundingClientRect().width,font:getComputedStyle(document.querySelector('#sent .pending')).font};
          window.motionCopy=null;const observer=new MutationObserver(()=>{const ghost=document.querySelector('.motion-ghost');if(ghost){window.motionCopy={width:ghost.querySelector('svg').parentElement.getBoundingClientRect().width,font:getComputedStyle(ghost.querySelector('.pending')).font};observer.disconnect();}});
          observer.observe(document.querySelector('.card'),{childList:true});""")
        f.a.update(pending['id'],created=1)
        ui.js("window.dispatchEvent(new Event('focus'))")
        ui.wait("return document.querySelector('.pending').textContent.includes('지연')")
        ui.wait("return window.motionCopy!==null")
        self.assertTrue(ui.js("return Math.abs(window.motionBefore.width-window.motionCopy.width)<1 && window.motionBefore.font===window.motionCopy.font"))

        f.a.update(pending['id'],error='invite_delivery_uncertain')
        ui.js("window.dispatchEvent(new Event('focus'))")
        ui.wait("return document.querySelector('.pending').textContent.includes('발송을 확인')")
        f.a.update(pending['id'],error='tailscale_api_400')
        ui.js("window.dispatchEvent(new Event('focus'))")
        ui.wait("return !document.querySelector('#edit-email').hidden && document.querySelector('.pending').textContent.includes('준비하지 못')")
        self.assertNotIn('tailscale_api',ui.js("return document.body.textContent"))
        self.assertNotIn('존재하지 않는',ui.js("return document.body.textContent"))
        f.a.update(pending['id'],error=None)
        f.a.tick();self.assertEqual(len(f.api.shares),1)
        self.wd('/refresh',{});ui.wait("return !document.querySelector('#sent').hidden")
        ui.wait("return document.querySelector('.pending').textContent.includes('공유 초대 메일')")
        ui.wait("return document.querySelector('.card-shadow').getAnimations({subtree:true}).every(a=>a.constructor.name!=='Animation')")
        ui.js("window.motionStable=null;refreshRequest().then(()=>window.motionStable=document.querySelector('.card-shadow').getAnimations({subtree:true}).every(a=>a.constructor.name!=='Animation'))")
        ui.wait("return window.motionStable===true")
        self.assertTrue(ui.js("return !document.querySelector('.motion-ghost') && !document.querySelector('.card').style.height"))

        self.assertTrue(ui.js("return document.querySelector('#request-note').hidden"))
        f.a.update(pending['id'],sender_name='Sharing Admin',sender_email='sender@example.test')
        ui.js("window.dispatchEvent(new Event('focus'))")
        ui.wait("return document.querySelector('#request-note').textContent==='Sharing Admin · sender@example.test'")
        self.wd('/window/rect',{'width':390,'height':844})
        self.assertTrue(ui.js("return document.documentElement.scrollWidth<=innerWidth"))
        self.wd('/window/rect',{'width':1440,'height':1000})
        ui.js("window.dispatchEvent(new Event('focus'))")
        ui.wait("return !document.querySelector('#edit-email').hidden")
        self.assertEqual(ui.js("return document.querySelector('#request-visual [data-stage]:not([hidden])').dataset.stage"),'mail')
        self.assertEqual(ui.js("return document.querySelector('#edit-email').textContent"),'Use another email')
        ui.js("window.savedMatchMedia=window.matchMedia;window.matchMedia=q=>q==='(prefers-reduced-motion: reduce)'?{matches:true}:window.savedMatchMedia(q);clearMotion()")
        ui.click('#edit-email');ui.wait("return !document.querySelector('#request').hidden && document.querySelector('#email').value===''")
        self.assertTrue(ui.js("return document.querySelector('.card-shadow').getAnimations({subtree:true}).every(a=>a.constructor.name!=='Animation') && !document.querySelector('.motion-ghost')"))
        ui.js("window.matchMedia=window.savedMatchMedia")

        cancelled=next(r for r in f.a.rows(f.admin,admin=True) if r['id']==pending['id'])
        self.assertEqual(cancelled['state'],'revoking');self.assertTrue(cancelled['user_cancelled'])
        ui.js("document.querySelector('#email').value='member@example.test'");ui.click('#request-form button')
        ui.wait("return document.querySelector('#receipt-email').textContent==='member@example.test'")
        f.a.tick();self.assertEqual([i['email'] for i in f.api.shares],['member@example.test'])
        with f.a.db() as c:r=dict(c.execute("SELECT * FROM share_requests WHERE email='member@example.test'").fetchone())
        f.api.shares[0].update(accepted=True,acceptedBy={'id':321,'loginName':'actual@example.test'})
        f.a.update(r['id'],next_attempt=0);f.a.tick()
        self.assertNotIn('actual@example.test',str(f.api.policy))
        ui.js("window.dispatchEvent(new Event('focus'))")
        ui.wait("return document.querySelector('.pending').textContent==='관리자 승인을 기다리고 있습니다.'")
        self.assertEqual(ui.js("return document.querySelector('#request-visual [data-stage]:not([hidden])').dataset.stage"),'approval')
        self.assertTrue(ui.js("return document.querySelector('#request-spinner').hidden && document.querySelector('#request-note').textContent.includes('닫아도 됩니다')"))
        ui.js("window.savedFetch=window.fetch;window.fetch=()=>Promise.reject(new Error('offline'));window.dispatchEvent(new Event('focus'))")
        ui.wait("return document.querySelector('.pending').textContent==='최신 상태를 확인할 수 없습니다.'")
        ui.js("window.fetch=window.savedFetch;window.dispatchEvent(new Event('focus'))")
        ui.wait("return document.querySelector('.pending').textContent==='관리자 승인을 기다리고 있습니다.'")
        self.web.admission=f.a
        auth.active=True;self.wd('/url',{'url':self.base})
        ui.wait("return !document.querySelector('iframe').hidden");ui.frame()
        ui.wait("return !!document.querySelector('.pa-profile-trigger')");ui.click('.pa-profile-trigger')
        ui.wait("return document.querySelector('.pa-loom-access')?.textContent.includes('actual@example.test')")
        self.assertIn('Cancelled by user',ui.js("return document.querySelector('table[aria-label=\"Access Request\"]').textContent"))
        self.assertTrue(ui.js("return document.querySelector('[data-tailnet-member]').dataset.tailnetMember.startsWith('admin:')"))
        self.assertEqual(ui.js("return document.querySelectorAll('[data-tailnet-member]').length"),1)
        self.assertEqual(ui.js("return document.querySelector('[data-tailnet-member] [data-label=Role]').textContent"),'Admin')
        self.assertTrue(ui.js("return document.querySelector('table[aria-label=\"Access Request\"]').textContent.includes('Grant status')"))
        self.assertTrue(ui.js("return document.querySelector('[data-go=access]').textContent==='Tailscale'"))
        ui.click('[data-access-action=approve]');ui.wait("return document.querySelector('.pa-loom-access').textContent.includes('Granting access')")
        f.a.tick();ui.click('[data-access-refresh]')
        ui.wait("return document.querySelector('.pa-loom-access').textContent.includes('Granted')")
        self.assertEqual(ui.js("return [...document.querySelectorAll('[data-tailnet-member] [data-label=Role]')].map(e=>e.textContent)"),['Admin','Member'])
        ui.click('[data-share-revoke]');ui.wait("return document.querySelector('.pa-loom-access').textContent.includes('Revoking')")
        f.a.tick();ui.click('[data-access-refresh]')
        ui.wait("return document.querySelectorAll('[data-tailnet-member]').length===1 && document.querySelector('[data-tailnet-member]').dataset.tailnetMember.startsWith('admin:')")
        self.assertFalse(ui.js("return !!document.querySelector('[data-tailnet-member] [data-share-revoke]')"))
        self.assertEqual(f.api.shares,[])
        ui.wait("return !!document.querySelector('[data-access-action=remove][data-access-id=\"'+arguments[0]+'\"]')",r['id'])
        ui.click('[data-access-action=remove][data-access-id="'+r['id']+'"]')
        ui.wait("return !document.querySelector('table[aria-label=\"Access Request\"]')?.textContent.includes('member@example.test')")
        self.assertFalse(any(x['email']=='member@example.test' for x in f.a.rows(f.admin,admin=True)))
        ui.click('[data-access-action=remove]')
        ui.wait("return !document.querySelector('[data-access-action=remove]')")

        denied=f.a.request({**f.user,'subject':'denied-fixture','login':'denied@example.test'})
        f.a.decide(denied['id'],'deny',f.admin);f.a.tick();ui.click('[data-access-refresh]')
        ui.wait("return !!document.querySelector('[data-access-action=remove]')")
        ui.click('[data-access-action=remove]')
        ui.wait("return !document.querySelector('.pa-loom-access').textContent.includes('denied@example.test')")
        self.assertFalse(any(r['id']==denied['id'] for r in f.a.rows(f.admin,admin=True)))
        # Losing the receipt does not lose the last email, and never auto-submits it.
        auth.active=False;self.web.admission=None
        ui.top();self.wd('/url',{'url':origin})
        request(self.session+'/cookie/fixture-sharing-receipt',method='DELETE')
        self.wd('/refresh',{})
        ui.wait("return !document.querySelector('#request').hidden")
        self.assertEqual(ui.js("return document.querySelector('#email').value"),'member@example.test')
        self.assertEqual(f.a.rows(f.admin,admin=True),[])
        ui.js("Object.defineProperty(window,'localStorage',{get(){throw new Error('blocked')}})")
        self.assertEqual(ui.js("return savedEmail()"),'')
        ui.js("rememberEmail('other@example.test')")


    def test_reload_preserves_open_tabs_and_active_document(self):
        ui=self.ui
        for label in ('Models','Datasets','Docker','Datasets'):ui.nav(label)
        read="return [...document.querySelectorAll('.pa-document-pane')].map(p=>({id:p.dataset.pane,active:p.classList.contains('is-active'),tabs:[...p.querySelectorAll('[role=tab]')].map(t=>({id:t.dataset.doc,selected:t.getAttribute('aria-selected')}))}))"
        expected=ui.js(read)
        ui.top()
        ui.wait("return history.state?.paiTabsV25?.workspace?.panes?.some(p=>p.active==='datasets')")
        self.wd('/refresh',{})
        ui.wait("return !document.querySelector('iframe').hidden");ui.frame()
        ui.wait("return document.querySelector('.is-active [data-doc= datasets]')?.getAttribute('aria-selected')==='true'")
        self.assertEqual(ui.js(read),expected)
        ui.click('[data-close-doc="docker"]')
        expected=ui.js(read)
        ui.top();ui.wait("return history.state?.paiTabsV25?.workspace?.panes?.every(p=>p.tabs.every(t=>t.id!=='docker'))")
        self.wd('/refresh',{})
        ui.wait("return !document.querySelector('iframe').hidden");ui.frame()
        ui.wait("return document.querySelector('.is-active [data-doc= datasets]')?.getAttribute('aria-selected')==='true'")
        self.assertEqual(ui.js(read),expected)

    def test_model_owner_property(self):
        self.ui.route('fixture-model')
        self.ui.wait("return [...document.querySelectorAll('details.pa-output-source')].some(p=>p.textContent.includes('Fixture Owner'))")
        self.assertTrue(self.ui.js("return [...document.querySelectorAll('details.pa-output-source dt')].some(p=>p.textContent==='Owner')"))

    def test_account_switch_rejects_old_admin_and_enters_as_shared_member(self):
        import test_sso,test_sharing
        auth_fixture=test_sso.SSOTest();auth_fixture.setUp();self.addCleanup(auth_fixture.doCleanups)
        sharing=test_sharing.SharingTests();sharing.setUp();self.addCleanup(sharing.doCleanups);sharing.ready()
        auth=auth_fixture.auth;auth.cookie='fixture-account-switch'
        auth_fixture.claim_changes={'sub':sharing.admin['subject'],'email':sharing.admin['login']}
        old,_=auth_fixture.finish()
        auth.config['provider']='tailscale';auth.origin=self.base
        auth.set_cookie=lambda name,value,ttl:f'{name}={value}; Path=/; HttpOnly; SameSite=Lax; Max-Age={ttl}'
        self.web.sso=auth;self.web.admission=sharing.a
        self.addCleanup(setattr,self.web,'sso',None);self.addCleanup(delattr,self.web,'admission')
        # Only the trusted Serve boundary is mocked. Cookies and sessions are real.
        original=self.web.RequestHandlerClass
        class NetworkHandler(original):
            def tailnet_headers(handler):return {'Tailscale-User-Login':handler.server.fixture_login}
        self.web.fixture_login='actual@example.test';self.web.RequestHandlerClass=NetworkHandler
        self.addCleanup(setattr,self.web,'RequestHandlerClass',original);self.addCleanup(delattr,self.web,'fixture_login')
        self.ui.top();self.wd('/cookie',{'cookie':{'name':auth.cookie,'value':old['Cookie'].split('=',1)[1],'path':'/'}})
        self.wd('/url',{'url':self.base})
        self.ui.wait("return !document.querySelector('#loom-entry').hidden && document.querySelector('iframe').hidden")
        self.ui.click('#loom-sso-login')
        self.ui.wait("return !document.querySelector('iframe').hidden");self.ui.frame()
        self.ui.wait("return document.querySelector('[data-loom-session-name]')?.textContent==='actual@example.test'")
        self.ui.click('.pa-profile-trigger')
        self.ui.wait("return document.querySelector('.pa-tailnet-badge')?.textContent==='Member'")
        self.assertFalse(self.ui.js("return !!document.querySelector('.pa-loom-access')"))
        self.ui.top();self.web.fixture_login='owner@example.test';self.wd('/refresh',{})
        self.ui.wait("return !document.querySelector('#loom-entry').hidden && document.querySelector('iframe').hidden")

    def test_job_classification_is_available_in_detail(self):
        ui=self.ui
        self.assertFalse(ui.js("return !!document.querySelector('[data-job-filter],.pa-job-classification')"))
        ui.route('fixture-live')
        ui.wait("return document.querySelector('.pa-job-properties')?.textContent.includes('Fine-tuning')")
        self.assertTrue(ui.js("return document.querySelector('.pa-job-properties').textContent.includes('Fixture Owner')"))
        self.assertTrue(ui.js("return document.querySelector('.pa-job-properties').textContent.includes('Job Type') && document.querySelector('.pa-job-properties').textContent.includes('Execution Mode') && document.querySelector('.pa-job-properties').closest('.pa-panel').textContent.includes('Job Properties')"))
        self.assertTrue(ui.js("return document.querySelector('.pa-job-properties').textContent.includes('Pilot-test')"))
        self.assertFalse(ui.js("return document.querySelector('.pa-job-properties').textContent.includes('Has Output')"))

    def test_canonical_job_keeps_source_history_and_displays_internal_steps(self):
        f=self.api.fixture
        source=next(e for e in f['catalog']['entities'] if e['id']=='fixture-live')
        canonical=copy.deepcopy(source)
        canonical.update(id='fixture-canonical',label='Canonical generation',loom_job={'id':'fixture-canonical'})
        source['properties']['consolidated_into']='fixture-canonical'
        canonical['properties']['consolidates']=['fixture-live']
        canonical['properties']['internal_step_count']=14
        canonical['properties'].update(started_at=1794265780,process_exited_at=1794286039)
        f['catalog']['entities']=[e for e in f['catalog']['entities'] if not e['id'].startswith('work:')]+[canonical];f['catalog']['revision']='consolidated-fixture'
        record=copy.deepcopy(f['jobs']['fixture-live'])
        original={'job':'fixture-live','attempt':'original-attempt','role':'source','started':1794265780,'ended':1794282422}
        continuation={'job':'fixture-canonical','attempt':'index-attempt','role':'continuation','started':1794286009,'ended':1794286039}
        record.update(id='fixture-canonical',consolidation={'sources':[{'job':'fixture-live','attempt':'original-attempt'}]},
            work_timeline={'started':1794265780,'ended':1794286039,'executions':[original,continuation]},
            internal_steps={'status':'reported','authority':'producer_reported',
                'steps':[{'id':'reuse','label':'Verify <script>source</script>','state':'reused','detail':'140 preserved conditions','source_execution':original}]})
        f['jobs']['fixture-canonical']=record
        self.ui.top();self.wd('/refresh',{})
        self.ui.wait("return document.querySelector('iframe')?.hidden===false");self.ui.frame()
        self.ui.wait("return document.querySelector('#pa-content').textContent.includes('Canonical generation')")
        self.assertEqual(self.ui.js("return document.querySelector('.pa-queue-name [data-entity=fixture-canonical]').closest('.pa-queue-name').querySelector('small').textContent"),'14 Steps')
        self.assertFalse(self.ui.js("return document.querySelector('#pa-content').textContent.includes('Fixture fixture-live')"))
        self.assertEqual(self.ui.js("return document.querySelector('.pa-job-complete strong').textContent"),'2')
        self.ui.route('fixture-canonical')
        self.ui.wait("return document.querySelector('#pa-content').textContent.includes('140 preserved conditions')")
        self.assertTrue(self.ui.js("return document.querySelector('#pa-content').textContent.includes('Verify <script>source</script>') && document.querySelector('#pa-content').textContent.includes('original-attempt')"))
        self.assertEqual(self.ui.js("return [...document.querySelectorAll('[data-loom-work-time] time')].map(t=>t.getAttribute('datetime'))"),
                         ['2026-11-09T23:09:40.000Z','2026-11-10T04:47:19.000Z'])
        self.assertTrue(self.ui.js("return document.querySelector('#pa-content').textContent.includes('08:09:40') && document.querySelector('#pa-content').textContent.includes('12:47:02') && document.querySelector('#pa-content').textContent.includes('13:46:49')"))
        self.assertFalse(self.ui.js("return document.querySelector('#pa-content').textContent.includes('통합 검증')"))
        self.assertTrue(self.ui.js("return !!document.querySelector('[data-loom-work-time]').closest('.pa-panel').querySelector('[data-entity=fixture-canonical]')"))


    def test_dashboard_first_load_fetches_jobs_beyond_bootstrap_without_filter_click(self):
        entities=[]
        for i in range(15):
            entity,record=native('cold-dashboard-'+str(i));entities.append(entity)
            self.api.fixture['jobs'][entity['id']]=record
        catalog=self.api.fixture['catalog']
        catalog.update(entities=entities[:3],revision='cold-dashboard-v1',capabilities={'catalog_pages':True})
        self.api.fixture['search_actions']={
            'dashboard_page':{'entities':entities[:13],'revision':catalog['revision'],'next_cursor':'more-jobs'},
            'dashboard_activity':{'days':[]}}
        self.ui.top();self.wd('/refresh',{});self.ui.connect()
        history="[...document.querySelectorAll('.pa-panel')].find(p=>p.querySelector('h2')?.textContent.startsWith('종료 이력'))"
        self.ui.wait('return '+history+"?.querySelectorAll('tbody tr').length===10")
        self.assertEqual(self.ui.js('return '+history+'.querySelector("h2").textContent'),'종료 이력 · 13')
        self.ui.top();self.wd('/refresh',{});self.ui.connect()
        self.ui.wait('return '+history+'?.querySelector("h2").textContent===\'종료 이력 · 13\'')
        self.api.fixture['search_actions']['dashboard_page']={'entities':entities[13:],'revision':catalog['revision'],'next_cursor':None}
        self.ui.click('[data-catalog-more=job]')
        self.ui.wait('return '+history+'?.querySelector("h2").textContent===\'종료 이력 · 15\'')
        self.assertFalse(self.ui.js("return !!document.querySelector('[data-catalog-more=job]')"))
        self.assertTrue(any(a.get('action')=='dashboard_page' and a.get('arguments',{}).get('kinds')==['job'] for a in self.api.actions))
        self.assertTrue(all(a.get('group')=='system' for a in self.api.actions))

    def test_queue_merges_live_and_imported_history_and_expands(self):
        ui=self.ui
        def rows():return ui.js("return [...document.querySelectorAll('.pa-panel')].find(p=>p.querySelector('h2')?.textContent.startsWith('종료 이력'))?.querySelectorAll('tbody tr').length")
        ui.wait("return [...document.querySelectorAll('.pa-panel')].find(p=>p.querySelector('h2')?.textContent.startsWith('종료 이력'))?.querySelectorAll('tbody tr').length===10");self.assertEqual(rows(),10);ui.click('[data-history-more]');ui.wait("return document.querySelector('[data-history-collapse]')");self.assertEqual(rows(),12)
        self.assertTrue(ui.js("return !document.querySelector('#pa-content').textContent.includes('Loom Jobs')"))
        ui.click('[data-history-collapse]');ui.wait("return document.querySelector('[data-history-more]')");self.assertEqual(rows(),10)
        self.assertTrue(ui.js("return document.querySelector('[data-resource-panel]').textContent.includes('data/0') && !document.querySelector('[data-resource-panel]').textContent.includes('data/1')"))

    def test_operational_jobs_share_queue_and_history_without_filters(self):
        ui=self.ui;entities=[]
        for identity,state,scope in [('queue-operations','running','operations'),('queue-research','queued','research'),
                                     ('history-operations','complete','operations'),('history-research','failed','research')]:
            e,r=native(identity);e['state']=e['properties']['state']=r['state']=state
            e['presentation']={'scope':scope,'role':'test' if scope=='operations' else 'main','visible':scope=='research'}
            if scope=='operations':e['properties'].update(category='other',execution_mode='smoke')
            entities.append(e);self.api.fixture['jobs'][identity]=r
        self.api.fixture['catalog']['entities']=entities
        self.api.fixture['catalog']['queue']={'entries':[
            {'id':'queue-operations','state':'running','position':None,'held':False,'reason':'executing'},
            {'id':'queue-research','state':'queued','position':1,'held':False,'reason':'ready'},
            {'id':'minimal-operations','owner':'another-owner','state':'queued','position':2,'held':False,'reason':'ready',
             'presentation':{'scope':'operations','role':'test','visible':False}}]}
        ui.top();self.wd('/refresh',{});ui.connect()
        history="[...document.querySelectorAll('.pa-panel')].find(p=>p.querySelector('h2')?.textContent.startsWith('종료 이력'))"
        current=lambda:ui.js("return [...document.querySelectorAll('.pa-current-work-queue tbody tr')].map(r=>r.textContent)")
        ui.wait("return document.querySelector('.pa-current-work-queue tbody')?.children.length===3")
        before=current();self.assertTrue(any('queue-operations' in x for x in before));self.assertTrue(any('minimal-operations' in x for x in before))
        self.assertEqual(ui.js('return '+history+".querySelectorAll('tbody tr').length"),2)
        for label in ('history-operations','history-research'):
            self.assertIn(label,ui.js('return '+history+'.textContent'))
        self.assertFalse(ui.js("return !!document.querySelector('[data-job-history-view],[data-job-filter],[data-queue-history],[data-research-view]')"))
        ui.top();self.wd('/refresh',{});ui.connect()
        ui.wait("return document.querySelector('.pa-current-work-queue tbody')?.children.length===3")
        self.assertEqual(current(),before)
        self.assertEqual(ui.js('return '+history+".querySelectorAll('tbody tr').length"),2)
        self.assertFalse(self.api.actions)

    def test_history_all_includes_operational_pages_without_hiding_current_work(self):
        ui=self.ui;entities=[]
        for i in range(13):
            e,r=native('operational-'+str(i));e['presentation']={'scope':'operations','role':'test','visible':False}
            entities.append(e);self.api.fixture['jobs'][e['id']]=r
        self.api.fixture['catalog']['entities']=entities
        ui.top();self.wd('/refresh',{});ui.connect()
        rows=lambda:ui.js("return [...document.querySelectorAll('.pa-panel')].find(p=>p.querySelector('h2')?.textContent.startsWith('종료 이력'))?.querySelectorAll('tbody tr').length")
        history=" [...document.querySelectorAll('.pa-panel')].find(p=>p.querySelector('h2')?.textContent.startsWith('종료 이력'))"
        ui.wait('return '+history+"?.querySelectorAll('tbody tr').length===10")
        self.assertEqual(rows(),10);ui.click('[data-history-more]')
        ui.wait('return '+history+"?.querySelectorAll('tbody tr').length===13")
        for theme in ('light','dark'):
            ui.click('[data-theme='+theme+']')
            for width in (1440,500):
                ui.top();self.wd('/window/rect',{'width':width,'height':1000});ui.frame()
                self.assertTrue(ui.js("const p=document.querySelector('[data-pane]');return p.scrollWidth<=p.clientWidth+2"))
                ui.js('return '+history+"?.scrollIntoView({block:'start'})")
                ui.wait('return '+history+"?.getBoundingClientRect().top<300")
                if folder:=os.environ.get('LOOM_TEST_SCREENSHOTS'):
                    output=Path(folder);output.mkdir(parents=True,exist_ok=True);ui.top();(output/f'queue-history-{theme}-{width}.png').write_bytes(base64.b64decode(self.wd('/screenshot')));ui.frame()
        self.assertFalse(self.api.actions)

    def test_scheduled_jobs_remain_visible_across_legacy_group_and_followup(self):
        entities=[]
        for identity in ('parent-root','child-node','followup-root','followup-node'):
            e,r=native(identity);e['state']=e['properties']['state']=r['state']='running'
            e['presentation']={'scope':'operations','role':'test','visible':False}
            entities.append(e);self.api.fixture['jobs'][identity]=r
        entities[0]['loom_workflow']={'workflow':True,'executions':[{'job':'child-node'}]}
        entities[2]['loom_workflow']={'workflow':True,'executions':[{'job':'followup-node'}]}
        self.api.fixture['jobs']['parent-root'].update(workflow=True,executions=[
            {'id':'prepare','job':'child-node','label':'Prepare inputs','state':'running','attempts':[]}])
        entities[2]['presentation']['parent_job']='parent-root'
        self.api.fixture['catalog']['entities']=entities
        self.api.fixture['catalog']['queue']={'entries':[{'id':n,'state':'running','position':None,'held':False,'reason':'executing'} for n in ('child-node','followup-node')],
            'logical_entries':[{'id':n,'state':'running','position':None,'held':False,'reason':'executing'} for n in ('parent-root','followup-root')]}
        self.ui.top();self.wd('/refresh',{});self.ui.connect()
        self.ui.wait("return document.querySelector('.pa-current-work-queue tbody')?.children.length===2")
        names=self.ui.js("return [...document.querySelectorAll('.pa-current-work-queue tbody tr')].map(r=>r.querySelector('td').textContent)")
        self.assertTrue(any('child-node' in n for n in names));self.assertTrue(any('followup-node' in n for n in names))
        self.assertFalse(any('parent-root' in n or 'followup-root' in n for n in names));self.assertFalse(self.api.actions)
        self.ui.route('parent-root')
        self.ui.wait("return [...document.querySelectorAll('#pa-content tr')].some(r=>r.textContent.includes('Prepare inputs') && r.closest('table').querySelector('th')?.textContent==='Job')")

    def test_running_recovery_shows_execution_phase_and_historical_pause_is_separate(self):
        f=self.api.fixture;entity,record=native('fixture-running')
        entity['state']=entity['properties']['state']='running'
        entity['properties']['recovery']={'state':'executing','rounds':1,'max_rounds':3}
        record.update(state='running',status='running',recovery=entity['properties']['recovery'])
        old={'id':'work:preserved-pause','kind':'job','label':'Preserved paused work',
            'migration':{'read_only':True},'properties':{'record_role':'work','state':'paused','category':'other','category_recorded':False},'steps':[]}
        f['catalog']['entities']=[entity,old];f['jobs'][entity['id']]=record
        f['catalog']['queue']={'entries':[{'id':entity['id'],'state':'running','position':None,'held':False,'reason':'executing','lane':'gpu','stage':'run'}]}
        self.ui.top();self.wd('/refresh',{});self.ui.wait("return document.querySelector('iframe')?.hidden===false");self.ui.frame()
        self.ui.wait("return document.querySelector('.pa-current-work-queue')?.textContent.includes('Running')")
        self.assertEqual(self.ui.js("return document.querySelector('.pa-current-work-queue').closest('.pa-panel').querySelector('h2').textContent"),'현재 큐 · 1')
        self.assertEqual(self.ui.js("return document.querySelector('.pa-queue-position').textContent"),'실행 중')
        self.assertFalse(self.ui.js("return document.querySelector('.pa-current-work-queue').textContent.includes('Recovery')"))
        self.assertTrue(self.ui.js("return [...document.querySelectorAll('.pa-panel')].some(p=>p.querySelector('h2')?.textContent==='이관된 미종료 기록 · 1')"))

    def test_native_activity_counts_one_canonical_job_and_dated_registrations(self):
        now=time.time();canonical,_=native('activity-canonical');source,_=native('activity-source')
        source['properties']['consolidated_into']=canonical['id']
        canonical['execution_intervals']=[{'start':now-40,'end':now-30,'count_runtime':True},
            {'start':now-20,'end':now-10,'count_runtime':True}]
        canonical['attempts']=[{'id':'a','state':'complete','started':now-20,'ended':now-10}]
        asset={'id':'activity-dataset','kind':'dataset','label':'Native registered dataset','namespace':'loom',
            'loom_registry':{'id':'activity-dataset','revision':1},'loom_job':{'id':canonical['id']},
            'registered_at':now-10,'contribution':{'eligible':True,'key':'activity-dataset','time_kind':'registered'},'properties':{}}
        excluded={**asset,'id':'source-dataset','label':'Source dataset','contribution':{'eligible':False,'key':'source-dataset'}}
        self.api.fixture['catalog']['entities']=[canonical,source,asset,excluded]
        self.ui.top();self.wd('/refresh',{});self.ui.wait("return document.querySelector('iframe')?.hidden===false");self.ui.frame()
        self.ui.wait("return document.querySelector('.pa-activity-heading small')?.textContent.includes('1 JOB · 1 산출물')")
        self.assertTrue(self.ui.js("return document.querySelector('.pa-activity-selected').textContent.includes('Native registered dataset') && document.querySelector('.pa-activity-selected').textContent.includes('Dataset · 등록')"))
        self.assertFalse(self.ui.js("return document.querySelector('.pa-activity-selected').textContent.includes('Source dataset') || document.querySelector('.pa-activity-selected').textContent.includes('Fixture activity-source')"))
        self.assertTrue(self.ui.js("return document.querySelector('.pa-activity-heading small').textContent.includes('20초')"))
    def test_agent_navigation_removed_and_old_bookmark_redirects(self):
        ui=self.ui;ui.nav('Dashboard')
        self.assertFalse(ui.js("return !!document.querySelector('#pa-nav [data-go=agent]')"))
        ui.top();ui.js("location.hash='#/views/agent'");ui.frame()
        ui.wait("return document.querySelector('#pa-content [data-queue-history]') || document.querySelector('#pa-breadcrumb')?.textContent.includes('Dashboard')")
        self.assertFalse(ui.js("return document.querySelector('#pa-content').textContent.includes('에이전트가 사용하는 스킬')"))

    def test_detail_menu_alignment_properties_and_share(self):
        ui=self.ui
        for identity in ['fixture-model','work:fixture-0','fixture-live','fixture-imported']:
            with self.subTest(identity=identity):
                ui.route(identity)
                ui.wait("return document.querySelector('.pa-entity-title-row')")
                self.assertTrue(ui.wait("const pane=document.querySelector('.pa-document-pane.is-active'),h=pane?.querySelector('.pa-entity-title-row h1'),b=pane?.querySelector('.pa-entity-menu>summary');if(!h||!b)return false;const a=h.getBoundingClientRect(),r=b.getBoundingClientRect();return Math.abs(a.top+a.height/2-r.top-r.height/2)<2 && getComputedStyle(b).borderWidth==='0px'"))
                if identity!='fixture-model':self.assertTrue(ui.js("return document.querySelector('.pa-job-properties')?.textContent.includes('Task level')"))
                if identity=='fixture-imported':ui.wait("return document.querySelector('#pa-content').textContent.includes('Exit code')")
                ui.click('.pa-entity-menu>summary');ui.click('[data-share-route]');ui.top()
                link=ui.wait("return document.querySelector('#pai-share-url')?.value");self.assertIn('/#/entities/',link)
                ui.click('[data-share-close]');ui.frame()
    def test_new_window_opens_only_selected_item(self):
        ui=self.ui;ui.route('fixture-model');ui.click('.pa-entity-menu>summary')
        old=self.wd('/window');handles=set(self.wd('/window/handles'))
        ui.wait("return !!document.querySelector('.pa-document-pane.is-active .pa-entity-menu[open] [data-open-route]')?.getClientRects().length")
        element=self.wd('/element',{'using':'css selector','value':'.pa-document-pane.is-active .pa-entity-menu[open] [data-open-route]'})['element-6066-11e4-a52e-4f735466cecf'];self.wd('/element/'+element+'/click',{});ui.top()
        for _ in range(60):
            new=set(self.wd('/window/handles'))-handles
            if new:break
            time.sleep(.1)
        self.assertEqual(len(new),1);self.wd('/window',{'handle':new.pop()})
        try:
            ui.wait("return document.querySelector('iframe')?.hidden===false");ui.frame()
            ui.wait("return document.querySelector('.pa-entity-title-row')?.textContent.includes('Fixture Model')")
            self.assertEqual(ui.js("return document.querySelectorAll('.pa-document-tab').length"),1)
        finally:
            ui.top();request(self.session+'/window',method='DELETE');self.wd('/window',{'handle':old});ui.frame()
    def test_docker_mcp_and_narrow_light_dark_layout(self):
        ui=self.ui;ui.nav('Docker');ui.wait("return document.querySelectorAll('[data-container-row]').length===2")
        ui.click('[data-container-row]');ui.wait("return document.querySelector('[data-container-extra]')?.hidden===false")
        ui.nav('Loom Use');ui.wait("return document.querySelector('.pa-doc-detail')?.textContent.includes('jobs.get')")
        ui.route('fixture-live')
        for width in [1440,390]:
            ui.top();self.wd('/window/rect',{'width':max(width,500),'height':1000});ui.js("document.querySelector('iframe').style.width=arguments[0]+'px'",width);ui.frame();ui.wait("return innerWidth===arguments[0]",width)
            for theme in ['light','dark']:
                ui.click('button[data-theme='+theme+']')
                self.assertTrue(ui.js("return [...document.querySelectorAll('.pa-pane-body')].every(p=>p.scrollWidth<=p.clientWidth+1)"))
                if folder:=os.environ.get('LOOM_TEST_SCREENSHOTS'):
                    output=Path(folder);output.mkdir(parents=True,exist_ok=True);ui.top();(output/f'job-{theme}-{width}.png').write_bytes(base64.b64decode(self.wd('/screenshot')));ui.frame()
    def test_mcp_reference_navigation_examples_copy_and_mobile(self):
        ui=self.ui;ui.nav('Loom Use')
        ui.wait("return document.querySelector('[data-doc-action=submit]')")
        ui.click('[data-doc-action=submit]')
        self.assertTrue(ui.js("return document.querySelector('.pa-doc-detail').textContent.includes('jobs.submit')"))
        self.assertFalse(ui.js("return !!document.querySelector('.pa-doc-detail script')"))
        example=ui.js("return [...document.querySelectorAll('.pa-doc-code code')][1].textContent")
        import json
        self.assertEqual(json.loads(example)['params']['arguments']['action'],'submit')
        ui.top();ui.js("Object.defineProperty(navigator,'clipboard',{configurable:true,value:{writeText:async text=>{window.copiedDoc=text}}})");ui.frame()
        ui.js("document.querySelectorAll('[data-doc-copy]')[1].click()")
        ui.wait("return document.querySelector('.pa-doc-copy-status').textContent.includes('복사했습니다')")
        ui.top();self.assertEqual(ui.js("return window.copiedDoc"),example);ui.frame()
        for theme in ['light','dark']:
            ui.click('button[data-theme='+theme+']');ui.top()
            ui.js("document.querySelector('iframe').style.width='390px'");ui.frame()
            ui.wait("return innerWidth===390")
            self.assertTrue(ui.js("return [...document.querySelectorAll('.pa-pane-body')].every(p=>p.scrollWidth<=p.clientWidth+1)"))

    def test_resource_failure_is_visible_and_recovers(self):
        ui=self.ui;self.api.errors['/api/dashboard/resources']=503
        ui.wait("return document.querySelector('[data-resource-panel]').textContent.includes('연결 끊김')")
        self.api.errors.clear()
        ui.wait("return !document.querySelector('[data-resource-panel]').textContent.includes('연결 끊김')")
        self.assertFalse(any(method=='POST' and path not in ['/api/history/get','/mcp'] for method,path in self.api.calls))
        self.api.fixture['resources']['sections']['storage']['data'][0].pop('mount')
        ui.wait("return !document.querySelector('[data-resource-panel]').textContent.includes('/loom/data/0')")
        self.assertFalse(ui.js("return document.querySelector('[data-resource-panel]').textContent.includes('계측 대기')"))
        self.assertTrue(ui.js("return document.querySelector('[data-resource-panel]').textContent.includes('20 / 100 GiB')"))

    def test_inspector_recovers_a_missed_initial_subscription(self):
        ui=self.ui
        workspace=(server.PUBLIC/'workspace.html').read_text()
        marker='// The top-level document is the only transport and credential owner.'
        self.assertIn(marker,workspace)
        workspace=workspace.replace(marker,"""window.addEventListener('message',event=>{
          if(event.data?.type==='pai-resource-interest'&&!window.missedResourceInterest){
            window.missedResourceInterest=true;event.stopImmediatePropagation();
          }
        });
        """+marker,1)
        with tempfile.TemporaryDirectory(prefix='loom-inspector-') as directory:
            public=Path(directory)
            (public/'workspace.html').write_text(workspace)
            with patch.object(server,'PUBLIC',public):
                ui.top()
                self.wd('/refresh',{})
                ui.wait("return window.missedResourceInterest===true")
                ui.frame()
                ui.wait("return document.querySelector('[data-resource-panel]')?.textContent.includes('/loom/data/0')")

    def test_queue_order_and_existing_hold_release_keep_controls_scoped(self):
        ui=self.ui
        entity,record=native('fixture-waiting')
        entity['state']=entity['properties']['state']='queued';record['state']='queued'
        entity['attempts']=[];entity['execution_intervals']=[]
        self.api.fixture['catalog']['entities'].append(entity);self.api.fixture['jobs'][entity['id']]=record
        self.api.fixture['catalog']['queue']={'entries':[
            {'id':'other-waiting','owner':'other','state':'queued','status':'queued','position':1,'held':False,'reason':'ready','can_reorder':False,'can_hold':False,'can_resume':False},
            {'id':'fixture-waiting','owner':'owner','state':'queued','status':'queued','position':2,'held':False,'reason':'ready','can_reorder':True,'can_hold':True,'can_resume':False}]}
        ui.top();self.wd('/url',{'url':self.base});ui.wait("return document.querySelector('iframe')?.hidden===false");ui.frame()
        ui.wait("return document.querySelector('.pa-current-work-queue [data-entity=fixture-waiting]')")
        self.assertFalse(ui.js("return !!document.querySelector('.pa-current-work-queue [data-queue-action]')"))
        ui.route(entity['id'])
        ui.wait("return document.querySelector('[data-queue-id=fixture-waiting]')")
        self.assertEqual(ui.js("return document.querySelector('.pa-queue-control summary').textContent"),'순서 변경')
        ui.click('.pa-queue-control summary');ui.click('[data-queue-position=next]')
        ui.wait("return document.querySelector('.pa-queue-feedback')?.textContent==='큐 변경 완료'")
        self.assertEqual(self.api.actions[-1],{'group':'jobs','action':'reorder','arguments':{'id':'fixture-waiting','position':'next'}})
        self.api.errors['/api/actions']=403
        ui.click('[data-queue-position=tail]')
        ui.wait("return document.querySelector('.pa-queue-feedback')?.textContent.includes('권한이 없습니다')")
        self.assertFalse(ui.js("return document.querySelector('[data-queue-position=tail]').disabled"))
        del self.api.errors['/api/actions']
        waiting=next(r for r in self.api.fixture['catalog']['queue']['entries'] if r['id']==entity['id'])
        waiting.update(held=True,reason='held',can_hold=False,can_resume=True)
        ui.top();self.wd('/refresh',{});ui.connect()
        ui.nav('Dashboard')
        ui.wait("return !!document.querySelector('.pa-current-work-queue [data-queue-action=resume]')")
        self.assertFalse(ui.js("return !!document.querySelector('.pa-current-work-queue [data-queue-action=reorder]')"))
        ui.route(entity['id'])
        ui.wait("return !!document.querySelector('.pa-document-pane.is-active [data-queue-action=resume]')")
        self.assertFalse(ui.js("return !!document.querySelector('.pa-document-pane.is-active [data-queue-action=hold]')"))
        ui.click('.pa-document-pane.is-active .pa-queue-control summary')
        ui.click('.pa-document-pane.is-active [data-queue-action=resume]')
        ui.wait("return document.querySelector('.pa-document-pane.is-active .pa-queue-feedback')?.textContent==='큐 변경 완료'")
        self.assertEqual(self.api.actions[-1],{'group':'jobs','action':'resume','arguments':{'id':'fixture-waiting'}})

    def test_theme_cookie_defaults_to_system_and_survives_reload(self):
        self.ui.top();self.ui.js("document.cookie='loom_theme=; Path=/; Max-Age=0'")
        self.wd('/url',{'url':self.base});self.ui.frame()
        self.ui.wait("return document.querySelector('button[data-theme=system]')?.getAttribute('aria-pressed')==='true'")
        for mode in ['dark','light','system']:
            self.ui.click('button[data-theme='+mode+']');self.ui.top()
            self.ui.wait("return document.cookie.split('; ').includes(arguments[0])",'loom_theme='+mode)
            self.wd('/refresh',{});self.ui.frame()
            self.ui.wait("return document.querySelector('button[data-theme='+arguments[0]+']')?.getAttribute('aria-pressed')==='true'",mode)

    def test_narrow_sidebar_no_scroll_logo_only_and_tooltips(self):
        for width,height in [(720,900),(390,844),(740,390)]:
            self.ui.top();self.wd('/window/rect',{'width':max(500,width),'height':height})
            self.ui.js("document.querySelector('iframe').style.width=arguments[0]+'px'",width)
            self.ui.frame();self.ui.wait('return innerWidth===arguments[0]',width)
            self.assertTrue(self.ui.js("const s=document.querySelector('.pa-sidebar');return s.scrollWidth<=s.clientWidth+1 && s.scrollHeight<=s.clientHeight+1 && getComputedStyle(s).overflowY==='hidden'"),(width,height))
            self.assertTrue(self.ui.js("return getComputedStyle(document.querySelector('.pa-brand>span:last-child')).display==='none' && document.querySelector('.pa-mark svg').getBoundingClientRect().width===25"))
            self.ui.js("document.querySelector('#pa-nav .pa-nav-item').dispatchEvent(new PointerEvent('pointerover',{bubbles:true,pointerType:'mouse'}))")
            self.ui.wait("return document.querySelector('#loom-nav-tooltip').matches(':popover-open')")
            self.assertTrue(self.ui.js("const t=document.querySelector('#loom-nav-tooltip'),b=document.querySelector('#pa-nav .pa-nav-item'),r=t.getBoundingClientRect();return t.textContent===b.textContent.trim() && r.left>=0 && r.right<=innerWidth && r.bottom<=innerHeight"))
            self.ui.js("document.querySelector('#pa-nav .pa-nav-item').dispatchEvent(new PointerEvent('pointerout',{bubbles:true,pointerType:'mouse'}))")
            self.ui.wait("return !document.querySelector('#loom-nav-tooltip').matches(':popover-open')")
            self.ui.js("document.querySelectorAll('#pa-nav .pa-nav-item')[1].focus()")
            self.ui.wait("return document.querySelector('#loom-nav-tooltip').matches(':popover-open')")
            self.ui.js("document.activeElement.blur()")
        self.ui.top();self.wd('/window/rect',{'width':1440,'height':1000});self.ui.js("document.querySelector('iframe').style.width='100%'");self.ui.frame()
        self.ui.wait("return getComputedStyle(document.querySelector('.pa-brand>span:last-child')).display!=='none'")

    def test_content_surfaces_resize_and_preserve_navigation(self):
        ui=self.ui
        ui.wait("return document.querySelectorAll('.pa-pane-body .loom-surface').length>0")
        self.assertTrue(ui.js("return !document.querySelector('.pa-sidebar .loom-surface,.pa-document-tabs .loom-surface')"))
        for width,height in [(1440,1000),(390,844)]:
            ui.top();self.wd('/window/rect',{'width':max(width,500),'height':height})
            ui.js("document.querySelector('iframe').style.width=arguments[0]+'px'",width);ui.frame()
            ui.wait('return innerWidth===arguments[0]',width)
            for mode in ['light','dark']:
                ui.click('button[data-theme='+mode+']')
                ui.wait("return document.querySelector('button[data-theme='+arguments[0]+']').getAttribute('aria-pressed')==='true'",mode)
                ui.wait("return [...document.querySelectorAll('.loom-surface')].filter(c=>c.getBoundingClientRect().width).every(c=>{const svg=c.querySelector(':scope>.loom-surface-skin');return svg&&c.querySelectorAll(':scope>.loom-surface-skin').length===1&&Math.abs(svg.viewBox.baseVal.width-c.getBoundingClientRect().width)<1})")
                self.assertTrue(ui.js("return [...document.querySelectorAll('.loom-surface')].every(c=>getComputedStyle(c).clipPath==='none')"))
                self.assertTrue(ui.js("""const gradients=[...document.querySelectorAll('.pa-resource-card linearGradient')];
                return gradients.length>0 && new Set(gradients.map(g=>g.id)).size===gradients.length && gradients.every(g=>{
                    const dx=Number(g.getAttribute('x2'))-Number(g.getAttribute('x1')),dy=Number(g.getAttribute('y2'))-Number(g.getAttribute('y1'));
                    return dx>0 && Math.abs(Math.atan2(dy,dx)+Math.PI/6)<.001 && g.closest('svg').firstChild.getAttribute('fill')==='url(#'+g.id+')';
                });"""))
                self.assertTrue(ui.js("return [...document.querySelectorAll('.pa-pane-body')].every(c=>c.scrollWidth<=c.clientWidth+1)"))
                self.assertTrue(ui.js("return [...document.querySelectorAll('.pa-activity-graph')].every(g=>{const a=g.getBoundingClientRect(),b=g.querySelector('.pa-activity-track').getBoundingClientRect();return b.top>=a.top-1 && b.bottom<=a.bottom+1})"))
                if folder:=os.environ.get('LOOM_TEST_SCREENSHOTS'):
                    out=Path(folder);out.mkdir(parents=True,exist_ok=True)
                    ui.top();(out/f'surfaces-{mode}-{width}.png').write_bytes(base64.b64decode(self.wd('/screenshot')));ui.frame()
        ui.nav('Docker');ui.wait("return document.querySelectorAll('[data-container-row]').length===2")
        ui.click('[data-container-row]');ui.wait("return document.querySelector('[data-container-extra]')?.hidden===false")
        ui.nav('Loom Use');ui.wait("return document.querySelector('.pa-doc-detail.loom-surface svg.loom-surface-skin')!==null")

    def test_activity_visible_initialization_and_stable_scroll(self):
        ui=self.ui
        today_visible="""const el=document.querySelector('.pa-activity-graph');
        const date=new Intl.DateTimeFormat('en-CA',{timeZone:'Asia/Seoul',year:'numeric',month:'2-digit',day:'2-digit'}).format(new Date());
        const today=el?.querySelector('[data-activity-day="'+date+'"]');
        if(!today)return false;const a=today.getBoundingClientRect(),b=el.getBoundingClientRect();
        return b.width>0&&a.left>=b.left&&a.right<=b.right;"""
        ui.wait(today_visible)
        # Recreate the frame while hidden, then reveal it after layout has run.
        ui.top()
        ui.js("const frame=document.querySelector('iframe');frame.style.display='none';frame.srcdoc=frame.srcdoc")
        ui.frame();ui.wait("return !!document.querySelector('.pa-activity-graph')")
        self.assertTrue(ui.js("return document.querySelector('.pa-activity-graph').clientWidth===0"))
        ui.top();ui.js("document.querySelector('iframe').style.display=''");ui.frame()
        ui.wait(today_visible)
        ui.js("""window.calendar=document.querySelector('.pa-activity-graph');
        window.otherPanel=document.querySelector('[data-resource-panel]');
        window.oldStart=calendar.dataset.activityStart;
        for(let i=0;i<5;i++)window.dispatchEvent(new Event('resize'));
        calendar.scrollLeft=50;
        window.anchor=calendar.querySelectorAll('.pa-activity-week')[2].firstElementChild.dataset.activityDay;""")
        ui.wait("return calendar.dataset.activityStart!==oldStart")
        self.assertTrue(ui.js("return calendar===document.querySelector('.pa-activity-graph')&&otherPanel===document.querySelector('[data-resource-panel]')"))
        self.assertEqual(ui.js("return (Date.parse(calendar.dataset.activityStart)-Date.parse(oldStart))/86400000"),-364)
        self.assertTrue(ui.js("const event=new WheelEvent('wheel',{deltaX:20,cancelable:true,bubbles:true});calendar.dispatchEvent(event);return !event.defaultPrevented"))
        self.assertTrue(ui.js("""const a=calendar.querySelector('[data-activity-day="'+anchor+'"]').getBoundingClientRect(),b=calendar.getBoundingClientRect();
        return Math.abs(a.left-b.left+12)<3;"""))
        ui.click('[data-activity-period=today]');ui.wait(today_visible)

    def test_activity_years_follow_january_and_change_at_edges(self):
        ui=self.ui
        # A bounded calendar viewport leaves a January safely inside the two-year
        # track in every month, without testing a detached label after edge paging.
        ui.js("const s=document.createElement('style');s.textContent='#pai-studio .pa-activity-graph{width:320px!important}';document.head.append(s)")
        ui.wait("return document.querySelector('.pa-activity-graph').clientWidth===320")
        ui.wait("return document.querySelectorAll('.pa-activity-year').length>=2")
        ui.js("window.graph=document.querySelector('.pa-activity-graph');window.firstStart=graph.dataset.activityStart;graph.scrollLeft=graph.scrollWidth")
        ui.wait("return graph.dataset.activityStart!==firstStart")
        ui.js("""const weeks=graph.querySelectorAll('.pa-activity-week');
        window.pitch=weeks[1].offsetLeft-weeks[0].offsetLeft;
        window.yearLabel=[...graph.querySelectorAll('.pa-activity-year')].find(y=>Number(y.dataset.start)*pitch>graph.clientWidth+100 && Number(y.dataset.start)*pitch<graph.scrollWidth-graph.clientWidth-100);
        window.boundary=Number(yearLabel.dataset.start)*pitch;
        graph.scrollLeft=boundary-graph.clientWidth/2;""")
        ui.wait("return Math.abs(yearLabel.getBoundingClientRect().left-graph.getBoundingClientRect().left-graph.clientWidth/2)<2")
        self.assertTrue(ui.js("return graph.querySelector('.pa-activity-months').children[Number(yearLabel.dataset.start)].textContent==='1월'"))
        # Native scrolling moves the year with January before any scroll handler.
        self.assertTrue(ui.js("""const before=yearLabel.getBoundingClientRect().left;graph.scrollLeft+=17;
        return Math.abs(yearLabel.getBoundingClientRect().left-before+17)<1;"""))
        ui.js("graph.scrollLeft=boundary-yearLabel.offsetWidth-4;window.pinnedYear=graph.querySelector('.pa-activity-year-pin>span')")
        ui.wait("return yearLabel.hidden&&pinnedYear.textContent===yearLabel.textContent")
        for delta in [5,11,18]:
            ui.js("graph.scrollLeft+=arguments[0]",delta)
            ui.wait("return Math.abs(pinnedYear.getBoundingClientRect().left-graph.getBoundingClientRect().left)<2")
        ui.js("graph.scrollLeft=boundary+30")
        ui.wait("return yearLabel.hidden&&pinnedYear.textContent===yearLabel.textContent")
        # Reverse scrolling restores the previous year while January follows natively.
        ui.js("graph.scrollLeft=boundary-graph.clientWidth+10")
        # The upcoming January keeps its native offset, including a clipped
        # right edge; only the previous year's label is pinned to the left.
        ui.wait("return !yearLabel.hidden&&Math.abs(yearLabel.getBoundingClientRect().left-graph.getBoundingClientRect().left-(boundary-graph.scrollLeft))<2")
        self.assertTrue(ui.js("return Number(pinnedYear.textContent)<Number(yearLabel.dataset.year)"))

    def test_wide_activity_restores_without_paging_and_pans_at_both_edges(self):
        ui=self.ui
        ui.js("""const css=document.createElement('style');
        css.textContent='#pai-studio .pa-activity-graph{width:1450px!important}';
        document.head.append(css);""")
        ui.wait("return document.querySelector('.pa-activity-graph').clientWidth===1450")
        ui.click('[data-activity-period=today]')
        ui.wait("""window.graph=document.querySelector('.pa-activity-graph');
        return graph.clientWidth===1450 && /^[0-9]/.test(document.querySelector('[data-activity-range]').textContent)""")
        initial=ui.js("return graph.dataset.activityStart")
        time.sleep(.65)
        self.assertEqual(ui.js("return graph.dataset.activityStart"),initial)
        for direction in (-1,1):
            ui.js("""window.oldStart=graph.dataset.activityStart;
            graph.scrollLeft=arguments[0]<0?0:graph.scrollWidth;""",direction)
            ui.wait("return graph.dataset.activityStart!==oldStart")
            next_start=ui.js("return graph.dataset.activityStart")
            self.assertEqual(next_start>ui.js("return oldStart"),direction>0)
            time.sleep(.45)
            self.assertEqual(ui.js("return graph.dataset.activityStart"),next_start)
            self.assertTrue(ui.js("return graph.scrollLeft>0 && graph.scrollLeft<graph.scrollWidth-graph.clientWidth"))

    def test_card_surfaces_prepared_before_vertical_scroll(self):
        ui=self.ui
        ui.wait("return document.querySelectorAll('.pa-panel.loom-surface').length>2")
        ui.wait("""window.pane=document.querySelector('.pa-document-pane.is-active .pa-pane-body')||document.querySelector('.pa-pane-body');
        window.nextCard=[...pane.querySelectorAll('.pa-panel.loom-surface')].find(c=>{const y=c.getBoundingClientRect().top,b=pane.getBoundingClientRect().bottom;return y>b&&y<b+750&&c.querySelector(':scope>.loom-surface-skin')?.style.willChange==='transform'});
        return !!nextCard;""")
        self.assertTrue(ui.js("return !!nextCard.querySelector(':scope>.loom-surface-skin path').getAttribute('d')"))
        ui.js("window.originalSkin=nextCard.querySelector(':scope>.loom-surface-skin');pane.scrollTop+=400")
        ui.wait("return nextCard.getBoundingClientRect().top<pane.getBoundingClientRect().bottom")
        self.assertTrue(ui.js("return originalSkin===nextCard.querySelector(':scope>.loom-surface-skin')"))

    def test_resource_updates_preserve_surfaces_without_flicker(self):
        ui=self.ui
        ui.wait("return document.querySelector('[data-resource-panel]>.loom-surface-skin') && document.querySelectorAll('.pa-resource-card>.loom-surface-skin').length>=4")
        ui.js("""window.savedInspector=document.querySelector('[data-resource-panel]');
        window.savedSkins=[...savedInspector.querySelectorAll('.loom-surface-skin')];window.removedSkins=0;
        window.skinWatch=new MutationObserver(records=>{for(const r of records)for(const n of r.removedNodes)if(n.nodeType===1&&(n.matches('.loom-surface-skin')||n.querySelector('.loom-surface-skin')))removedSkins++;});
        skinWatch.observe(savedInspector,{childList:true,subtree:true});""")
        for value in [37,62,19]:
            self.api.fixture['resources']['sections']['cpu']['data']['utilization_percent']=value
            ui.wait("return document.querySelector('.pa-resource-card').textContent.includes(arguments[0])",str(value))
            self.assertTrue(ui.js("return savedInspector===document.querySelector('[data-resource-panel]') && savedSkins.every(n=>n.isConnected) && removedSkins===0"))
        ui.js('skinWatch.disconnect()')

    def test_refresh_keeps_catalog_icons_and_sidebar_nodes(self):
        ui=self.ui
        ui.wait("return document.querySelector('.pa-pane-body svg[data-lucide]')")
        ui.js("""window.savedIcons=[...document.querySelectorAll('.pa-pane-body svg[data-lucide]')];
        window.savedSidebar=document.querySelector('.pa-node-summary');
        window.savedSync=document.querySelector('[data-sync-control] summary');
        document.querySelector('[data-sync-control]').open=true;""")
        for revision in ['refresh-2','refresh-3']:
            self.api.fixture['catalog']['revision']=revision
            ui.js("parent.postMessage({type:'pai-catalog-refresh'},'*')")
            ui.wait("return document.querySelector('[data-sync-control]').textContent.includes(arguments[0])",revision)
            self.assertTrue(ui.js("return savedIcons.length>0 && savedIcons.every(n=>n.isConnected) && savedSidebar===document.querySelector('.pa-node-summary') && savedSync===document.querySelector('[data-sync-control] summary') && document.querySelector('[data-sync-control]').open"))

    def test_docker_and_mcp_refresh_keep_expansion_and_surfaces(self):
        ui=self.ui;ui.nav('Docker')
        ui.wait("return document.querySelectorAll('[data-container-row]').length===2 && document.querySelector('.pa-loom-docker .loom-surface-skin')")
        ui.click('[data-container-row]')
        ui.js("""window.savedRow=document.querySelector('[data-container-row]');savedRow.focus();
        window.savedExtra=document.querySelector('[data-container-extra]');
        window.savedDockerSkins=[...document.querySelectorAll('.pa-loom-docker .loom-surface-skin')];""")
        for value in [31,47]:
            self.api.fixture['docker']['containers'][0]['stats']['cpu_percent']=value
            ui.js("parent.postMessage({type:'loom-docker-request'},'*')")
            ui.wait("return document.querySelector('.pa-loom-docker').textContent.includes(arguments[0])",str(value)+'%')
            self.assertEqual(ui.js("return [savedRow===document.querySelector('[data-container-row]'),savedExtra.isConnected,!savedExtra.hidden,savedRow.getAttribute('aria-expanded')==='true',document.activeElement===savedRow,savedDockerSkins.every(n=>n.isConnected)]"),[True]*6)
        ui.nav('Loom Use');ui.wait("return document.querySelector('[data-doc-action=submit]')")
        ui.click('[data-doc-action=submit]')
        ui.wait("return document.querySelector('.pa-doc-detail>.loom-surface-skin')")
        ui.js("""window.savedDoc=document.querySelector('.pa-doc-detail');
        window.savedDocSkin=savedDoc.querySelector('.loom-surface-skin');
        window.docRefresh=false;window.addEventListener('message',e=>{if(e.data?.type==='loom-mcp')window.docRefresh=true});
        parent.postMessage({type:'loom-mcp-request'},'*');""")

        ui.wait('return window.docRefresh')
        self.assertTrue(ui.js("return savedDoc===document.querySelector('.pa-doc-detail') && savedDocSkin.isConnected && savedDoc.textContent.includes('jobs.submit')"))

    def test_explorer_storage_scope_fixed_columns_and_inline_preview(self):
        ui=self.ui
        entity=next(e for e in self.api.fixture['catalog']['entities'] if e['id']=='fixture-model')
        paths=['data/0/datasets/session/episode/metadata.json','references/loom/private.json','loom/ops/config.json','data/9/unmounted.json']
        entity['loom_files']=[{'id':str(i),'path':path,'source_ref':path,'target_ref':path,'status':'available','size':24} for i,path in enumerate(paths)]
        entity['loom_files'][0]['preview_id']='metadata-preview'
        entity['loom_media']=[{'id':'metadata-preview','label':'metadata.json','mime':'application/json','status':'available'}]
        self.api.fixture['catalog']['revision']='explorer-fixture'
        ui.js("parent.postMessage({type:'pai-catalog-refresh'},'*')")
        ui.wait("return document.querySelector('[data-sync-control]').textContent.includes('explorer-fixture')")
        ui.top();self.wd('/window/rect',{'width':1440,'height':1000});ui.frame()
        ui.nav('Explorer')
        self.assertEqual(ui.js("return [...document.querySelectorAll('.pa-finder-favorites button')].map(b=>b.textContent.trim())"),['data/0'])
        self.assertEqual(ui.js("return document.querySelectorAll('.pa-finder-column').length"),1)
        self.assertEqual(ui.js("return document.querySelector('.pa-finder-column').getBoundingClientRect().width"),300)
        self.assertGreater(ui.js("return document.querySelector('.pa-finder-preview').getBoundingClientRect().width"),500)
        self.assertFalse(ui.js("return /private.json|config.json|unmounted.json|references/.test(document.querySelector('.pa-finder').textContent)"))
        for path in ['data/0','data/0/datasets','data/0/datasets/session','data/0/datasets/session/episode','data/0/datasets/session/episode/metadata.json']:
            ui.click('[data-column-node="storage/'+path+'"]')
            self.assertLessEqual(ui.js("return document.querySelectorAll('.pa-finder-column').length"),2)
            self.assertTrue(ui.js("return [...document.querySelectorAll('.pa-finder-column')].every(c=>c.getBoundingClientRect().width===300)"))
        self.assertEqual(ui.js("return [...document.querySelectorAll('.pa-column-title')].map(n=>n.textContent)"),['session','episode'])
        self.assertTrue(ui.js("return document.querySelector('.pa-finder-path').textContent.includes('datasets')"))
        self.assertTrue(ui.js("return !!document.querySelector('.pa-finder-preview [data-loom-media=metadata-preview]') && !document.querySelector('.pa-finder + .pa-panel')"))
        if folder:=os.environ.get('LOOM_TEST_SCREENSHOTS'):
            out=Path(folder);out.mkdir(parents=True,exist_ok=True)
            ui.top();(out/'explorer-fixed-columns.png').write_bytes(base64.b64decode(self.wd('/screenshot')));ui.frame()
        ui.click('.pa-finder-path [data-column-node="storage/data/0/datasets"]')
        self.assertEqual(ui.js("return [...document.querySelectorAll('.pa-column-title')].map(n=>n.textContent)"),['data/0','datasets'])
        ui.top();ui.js("document.querySelector('iframe').style.width='390px'");ui.frame()
        self.assertTrue(ui.js("return [...document.querySelectorAll('.pa-pane-body')].every(p=>p.scrollWidth<=p.clientWidth+1)"))

    def test_gateway_request_and_verified_private_redirect(self):
        import test_admission as fixture_access
        from admission_http import PublicHandler,ReceiptAuth
        from http.server import ThreadingHTTPServer
        f=fixture_access.AdmissionTests();f.setUp();self.addCleanup(f.doCleanups)
        public=ThreadingHTTPServer(('127.0.0.1',0),PublicHandler)
        origin='http://127.0.0.1:'+str(public.server_port)
        f.a.config.update(origin=origin,dashboard_origin=self.base)
        public.admission=f.a;public.sso=ReceiptAuth(f.a);public.gateway=True
        public.sso.cookie='fixture-gateway-receipt'
        public.sso.set_cookie=lambda name,value,ttl:f'{name}={value}; Path=/; HttpOnly; SameSite=Lax; Max-Age={ttl}'
        t=Thread(target=public.serve_forever,kwargs={'poll_interval':.02},daemon=True);t.start()
        self.addCleanup(t.join,2);self.addCleanup(public.server_close);self.addCleanup(public.shutdown)
        self.web.admission=f.a;self.addCleanup(delattr,self.web,'admission')
        self.ui.top();self.wd('/url',{'url':origin})
        # A reachable private endpoint without trusted identity is a diagnostic
        # failure, not a new-user invitation flow.
        self.ui.wait("return document.querySelector('#login-error').textContent.includes('관리자에게 문의')")
        self.assertTrue(self.ui.js("return document.querySelector('#request').hidden"))
        del self.web.admission
        self.wd('/refresh',{})
        self.ui.wait("return !document.querySelector('#request').hidden")
        self.assertEqual(self.ui.js('return location.origin'),origin)
        self.ui.js("document.querySelector('#email').value='requester@example.test'")
        self.ui.click('#request-form button')
        self.ui.wait("return !document.querySelector('#sent').hidden && document.querySelector('.pending').textContent==='Tailscale 공유를 준비하고 있습니다.'")
        with f.a.db() as c:self.assertEqual(c.execute('SELECT count(*) FROM share_requests').fetchone()[0],1)
        self.assertEqual(f.api.calls,[])
        # A request marked ready is not authenticated and cannot itself redirect.
        with f.a.db() as c:c.execute("UPDATE share_requests SET state='ready'")
        self.wd('/refresh',{})
        self.ui.wait("return !document.querySelector('#retry-connection').disabled")
        self.assertEqual(self.ui.js('return location.origin'),origin)
        self.ui.js("window.dispatchEvent(new MessageEvent('message',{origin:arguments[0],source:window,data:{type:'loom-gateway-probe',authorized:true,identity:{login:'forged@test'},destination:'/'}}))",self.base)
        self.assertTrue(self.ui.js("return document.querySelector('#recognized').hidden"))
        class Auth:
            def session(auth,headers):return {'user':{'name':'Verified member','login':'member@example.test'},'csrf':'fixture'}
            def assertion(auth,identity):return 'fixture'
        self.web.sso=Auth();self.addCleanup(setattr,self.web,'sso',None)
        self.web.admission=f.a
        self.wd('/refresh',{})
        self.ui.wait("return document.querySelector('#recognized-name')?.textContent==='Verified member'")
        self.assertTrue(self.ui.js("return !document.querySelector('#continue') && document.querySelector('#request').hidden"))
        self.ui.wait("return location.origin===arguments[0] && !!document.querySelector('#codex-visualization')",self.base)

    def test_admin_agent_token_issue_private_modal_and_revoke(self):
        import json
        import test_admission as fixture_access
        f=fixture_access.AdmissionTests();f.setUp();self.addCleanup(f.doCleanups)
        class Auth:
            origin=self.base
            def session(auth,headers):return {'user':{**f.admin,'name':'Admin'},'csrf':'fixture-csrf'}
            def assertion(auth,identity):return 'fixture-relay'
        self.web.sso=Auth();self.web.admission=f.a
        self.addCleanup(setattr,self.web,'sso',None);self.addCleanup(delattr,self.web,'admission')
        handler=self.api.RequestHandlerClass;get=handler.do_GET;post=handler.do_POST;tokens=[]
        def response(h,data):
            h.send_response(200);h.send_header('Content-Type','application/json');h.end_headers();h.wfile.write(json.dumps(data).encode())
        def get_tokens(h):
            if h.path=='/api/admin/tokens':return response(h,{'tokens':tokens,'owners':[{'id':'test-user','login':'owner@example.test','display_name':'Owner'}],'owner_profiles':[{'id':'test-user','login':'owner@example.test','display_name':'Owner'},{'id':'removed-user','login':'removed@example.test','display_name':'Removed member'}]})
            return get(h)
        def post_tokens(h):
            if h.path.startswith('/api/admin/tokens'):
                body=json.loads(h.rfile.read(int(h.headers['Content-Length'])))
                if h.path.endswith('/revoke'):
                    tokens[0]['revoked']=1;return response(h,{'revoked':True})
                tokens.append({'id':'token-id','label':body['label'],'owner':body['owner'],'scopes':body['scopes'],'revoked':None})
                return response(h,{'token':'fixture-one-time-secret','credential_id':'token-id','expires':None})
            return post(h)
        for method,fn in [('do_GET',get_tokens),('do_POST',post_tokens)]:
            p=patch.object(handler,method,fn);p.start();self.addCleanup(p.stop)
        ui=self.ui;ui.top();self.wd('/url',{'url':self.base})
        ui.wait("return !document.querySelector('iframe').hidden");ui.frame()
        ui.wait("return !!document.querySelector('.pa-profile-trigger')");ui.click('.pa-profile-trigger')
        ui.wait("return !!document.querySelector('[data-token-form] option[value=test-user]')")
        self.assertEqual(ui.js("return [...document.querySelector('[name=owner]').options].map(o=>o.value)"),['test-user'])
        ui.js("document.querySelector('[name=label]').value='Resident agent'")
        ui.click('[data-access-refresh]')
        ui.wait("return !document.querySelector('[data-access-refresh]').disabled")
        self.assertEqual(ui.js("return document.querySelector('[name=label]').value"),'Resident agent')
        ui.click('[data-token-create]')
        try:ui.wait("return !!document.querySelector('[data-token-revoke]')")
        except AssertionError:
            raise AssertionError({'tokens':tokens,'feedback':ui.js("return document.querySelector('.pa-tailnet-feedback').textContent"),'form':ui.js("return [...document.querySelector('[data-token-form]').elements].map(e=>[e.name,e.value,e.disabled,e.validity.valid])")})
        self.assertFalse(ui.js("return document.documentElement.textContent.includes('fixture-one-time-secret')"))
        ui.top();ui.wait("return document.querySelector('.loom-token-dialog')?.open===true")
        self.assertEqual(ui.js("return document.querySelector('[aria-label=\"Issued token\"]').value"),'fixture-one-time-secret')
        self.assertFalse(ui.js("return !!document.querySelector('[aria-label=\"Client setup command\"]')"))
        self.assertFalse(ui.js("return [...Object.values(localStorage),...Object.values(sessionStorage)].some(v=>v.includes('fixture-one-time-secret'))"))
        self.assertFalse(ui.js("return document.querySelector('.loom-token-dialog').innerText.includes('Connect an agent')"))
        self.assertIn('sans-serif',ui.js("return getComputedStyle(document.querySelector('.loom-token-dialog')).fontFamily"))
        for theme,width in [('light',1440),('dark',390)]:
            ui.js("window.LoomTheme.set(arguments[0])",theme)
            self.wd('/window/rect',{'width':width,'height':900})
            self.assertTrue(ui.js("const r=document.querySelector('.loom-token-dialog').getBoundingClientRect();return r.left>=0&&r.right<=innerWidth"))
            if os.getenv('LOOM_TEST_SCREENSHOTS'):
                path=Path(os.environ['LOOM_TEST_SCREENSHOTS']);path.mkdir(parents=True,exist_ok=True)
                (path/('agent-token-'+theme+'.png')).write_bytes(base64.b64decode(self.wd('/screenshot')))
        ui.js("window.LoomTheme.set('system')")
        self.wd('/window/rect',{'width':1440,'height':1000})
        ui.js("document.querySelector('.loom-token-dialog').close()")
        ui.wait("return !document.querySelector('.loom-token-dialog')")
        ui.frame();ui.click('[data-token-revoke]')
        ui.top();ui.wait("return document.querySelector('.loom-token-confirm')?.open===true")
        self.assertIsNone(tokens[0]['revoked'])
        ui.click('.loom-token-confirm button:not([data-confirm-revoke])')
        ui.frame();ui.wait("return !document.querySelector('[data-token-create]').disabled")
        self.assertIsNone(tokens[0]['revoked'])
        ui.click('[data-token-revoke]')
        ui.top();ui.wait("return document.querySelector('.loom-token-confirm')?.open===true")
        ui.click('[data-confirm-revoke]')
        ui.wait("return !document.querySelector('.loom-token-confirm')")
        ui.frame()
        ui.wait("return document.querySelector('.pa-token-history')?.textContent.includes('Revoked')")
        self.assertFalse(ui.js("return document.querySelector('.pa-token-history').open"))
        self.assertFalse(ui.js("return !!document.querySelector('table[aria-label=\"Agent Tokens\"]')"))
        ui.click('.pa-token-history summary')
        self.assertTrue(ui.js("return document.querySelector('table[aria-label=\"Revoked tokens\"]').innerText.includes('Revoked')"))
        self.assertFalse(ui.js("return !!document.querySelector('[data-token-revoke]')"))

    def test_development_account_is_not_an_admin(self):
        ui=self.ui;ui.top()
        ui.js("document.querySelector('iframe').contentWindow.postMessage({type:'loom-session',user:{login:'developer@example.test',name:'Developer',access_admin:false},tailnet:{development:true,management_url:'https://loom.example.test:8443'}},'*')")
        ui.frame();ui.nav('Tailscale')
        ui.wait("return document.querySelector('.pa-tailnet-account')?.innerText.includes('developer@example.test')")
        self.assertTrue(ui.js("return document.querySelector('.pa-tailnet-badge').textContent==='Development'"))
        self.assertTrue(ui.js("return !!document.querySelector('[data-open-management]')"))
        self.assertFalse(ui.js("return !!document.querySelector('[data-token-form]')"))

    def test_admin_ssh_enable_disable_and_account_binding(self):
        import json
        import test_admission as fixture_access
        import ssh_access
        f=fixture_access.AdmissionTests();f.setUp();self.addCleanup(f.doCleanups)
        class Auth:
            origin=self.base
            def session(auth,headers):return {'user':{**f.admin,'name':'SSH Admin'},'csrf':'fixture-csrf'}
            def assertion(auth,identity):return 'fixture-relay'
        self.web.sso=Auth();self.web.admission=f.a
        self.addCleanup(setattr,self.web,'sso',None);self.addCleanup(delattr,self.web,'admission')
        socket=Path(f.tmp.name)/'socket';socket.touch();info=Path(f.tmp.name)/'ssh-info';info.mkdir()
        env=patch.dict(os.environ,{'LOOM_SSH_SOCKET':str(socket),'LOOM_SSH_EXPORT':str(info)});env.start();self.addCleanup(env.stop)
        calls=[]
        host=patch.object(ssh_access,'host',side_effect=lambda action,*args:calls.append(action) or {});host.start();self.addCleanup(host.stop)
        ui=self.ui;ui.top();self.wd('/url',{'url':self.base});ui.frame();ui.click('.pa-profile-trigger')
        ui.wait("return !!document.querySelector('[data-ssh-username]')")
        ui.js("document.querySelector('[data-ssh-username]').value='loomu_browser'")
        ui.click('[data-ssh-action=enable]');ui.wait("return !!document.querySelector('[data-ssh-action=disable]')")
        self.assertEqual(calls,['ensure','enable'])
        self.assertTrue(ui.js("return document.querySelector('[data-ssh-username]').readOnly"))
        for theme in ('light','dark'):
            ui.js("document.querySelector('#pai-studio').style.colorScheme=arguments[0]",theme)
            self.assertIn('sans-serif',ui.js("return getComputedStyle(document.querySelector('[data-ssh-username]')).fontFamily"))
            if os.environ.get('LOOM_TEST_SCREENSHOTS'):
                path=Path(os.environ['LOOM_TEST_SCREENSHOTS']);path.mkdir(parents=True,exist_ok=True)
                (path/('ssh-'+theme+'.png')).write_bytes(base64.b64decode(self.wd('/screenshot')))
        ui.click('[data-ssh-action=disable]');ui.wait("return document.querySelector('table[aria-label=\"SSH accounts\"]').innerText.includes('disabled')")
        self.assertEqual(calls[-1],'disable');self.assertEqual(ssh_access.SSHAccess(f.a).rows()[0]['state'],'disabled')

    def test_runtimes_hub_prepares_readonly_draft_and_preserves_context(self):
        tool_id,component_id=self.software_fixture();ui=self.ui
        kind='owner.evaluate.r1'
        p={'kind':kind,'family':'eval','label':'Evaluation','usage':{'categories':['evaluation'],'execution_modes':['full']},'origin':{'type':'standalone','owner':'owner','id':'eval','revision':1},
           'component':{'entity':component_id,'id':'hybrid','revision':2},'tools':[{'owner':'owner','id':'planner','revision':1,'alias':'planner','classification':{'tags':['motion-planning']}}],
           'stages':[{'stage':'runtime','lane':'cpu','environment':{'type':'builtin','id':'Worker','primary_dependencies':[]}}],'inputs':{'checkpoint':'inputs/checkpoint'},'outputs':{'metrics':'artifact'},'jobs':[],'curation':{},'defaults':{'episodes':2},'params_schema':{'type':'object','required':['episodes'],'properties':{'episodes':{'type':'integer'}}}}
        self.api.fixture['catalog']['entities'].append({'id':'profile:'+kind,'kind':'execution_profile','label':'Evaluation','loom_execution_profile':p,'properties':{}})
        self.api.fixture['catalog']['capabilities']={'curate':True}
        self.api.fixture['runtime_actions']={'inspect_profile':{'params':{'status':'valid'},'checks':[{'stage':'runtime','status':'pinned'}],'draft':{'kind':kind,'params':{'episodes':2}}},'curate':{'label':'Evaluation updated'}}
        self.api.fixture['catalog']['revision']='runtime-hub-workflow';ui.js("parent.postMessage({type:'pai-catalog-refresh'},'*')")
        ui.wait("return document.querySelector('[data-sync-control]').textContent.includes('runtime-hub-workflow')")
        ui.nav('Profiles')
        self.assertEqual(ui.js("return [...document.querySelectorAll('#pa-nav button')].filter(e=>e.textContent.trim()==='Runtimes').length"),1)
        self.assertTrue(ui.js("return new Set([...document.querySelectorAll('.pa-hub-tabs button')].map(e=>Math.round(e.getBoundingClientRect().top))).size===1"))
        self.assertFalse(ui.js("return [...document.querySelectorAll('#pa-nav button')].some(e=>['Profiles','Components','Tools'].includes(e.textContent.trim()))"))
        ui.click('[data-entity="profile:'+kind+'"]');ui.click('[data-profile-prepare]')
        ui.js("for(const name of ['key','owner','notify']){const e=document.querySelector('[data-profile-draft] [name='+name+']');e.value=name==='key'?'evaluation-test':'owner';e.dispatchEvent(new Event('input',{bubbles:true}));}")
        ui.js("const f=document.querySelector('[data-profile-draft]');f.elements.mode.value='pilot';f.elements.mode.dispatchEvent(new Event('change',{bubbles:true}));f.elements.preflight_for.value='full evaluation';f.elements.reduced_scope.value='two episodes'")
        ui.click('[data-profile-draft] button[type=submit]')
        try:ui.wait("return !document.querySelector('[data-draft-copy]').disabled")
        except AssertionError:
            self.fail(str({'status':ui.js("return document.querySelector('[data-hub-result]').textContent"),'actions':self.api.actions,'form':ui.js("return [...document.querySelector('form').elements].map(e=>[e.name,e.value,e.validity?.valid])")}))
        self.assertEqual(self.api.actions,[{'group':'components','action':'inspect_profile','arguments':{'kind':kind,'params':{'episodes':2}}}])
        ui.top();ui.js("window.hubCopied=null;Object.defineProperty(navigator,'clipboard',{value:{writeText:async()=>{}},configurable:true});window.addEventListener('message',e=>{if(e.data?.type==='loom-doc-copy')window.hubCopied=e.data.text})");ui.frame()
        ui.click('[data-draft-copy]');ui.top();ui.wait("return window.hubCopied!==null")
        copied=__import__('json').loads(ui.js("return window.hubCopied"));self.assertEqual(copied['jsonrpc'],'2.0');self.assertEqual(copied['method'],'tools/call')
        self.assertEqual(copied['params']['arguments']['arguments']['pilot'],{'preflight_for':'full evaluation','reduced_scope':'two episodes'});self.assertEqual(copied['params']['name'],'jobs');self.assertEqual(copied['params']['arguments']['arguments']['params'],{'episodes':2});ui.frame()

        ui.js("const e=document.querySelector('[name=params]');e.value='{}';e.dispatchEvent(new Event('input',{bubbles:true}))")
        self.assertTrue(ui.js("return document.querySelector('[data-draft-copy]').disabled"))
        ui.click('[data-hub-close]');ui.click('[data-extension-open="'+component_id+'"]')
        self.assertTrue(ui.js("return document.querySelector('.pa-hub-context').textContent.includes('Evaluation')"))
        ui.click('.pa-hub-context [data-entity="profile:'+kind+'"]');ui.click('[data-hub-edit]')
        ui.js("document.querySelector('[data-hub-editor] [name=label]').value='Evaluation updated'")
        ui.click('[data-hub-editor] button[type=submit]');ui.wait("return !document.querySelector('[data-hub-dialog]')")
        self.assertEqual(self.api.actions[-1]['action'],'curate')
        self.assertEqual(self.api.actions[-1]['arguments']['id'],kind)
        self.assertFalse(any(a['group']=='jobs' for a in self.api.actions))

    def test_runtime_representatives_hide_bulk_inventory_and_keep_origin_filters(self):
        ui=self.ui
        deps=[{'name':'IsaacSim','version':'5.1','scope':'image'},{'name':'own-lib','version':'2','scope':'/opt/lib','origin':{'type':'managed-directory'}},{'name':'old-extension','version':'1','scope':'isaac-extension','deprecated':True}]+[{'name':'os-package-'+str(i),'version':'1','scope':'image-os','kind':'system'} for i in range(995)]
        item={'id':'sim','revision':1,'aliases':['sim'],'primary_dependencies':[deps[0],deps[1]],'curation':{},'manifest':{'runtime':{'image':'sha256:'+'b'*64},'dependencies':deps,'reconciliation':{'runtime_id':'sim'}},'used_by_profiles':[],'executed_jobs':[]}
        self.api.fixture['catalog']['entities'].append({'id':'runtime:sim:1','kind':'runtime','label':'Simulation','loom_runtime':item,'properties':{}})
        self.api.fixture['catalog']['revision']='representative-dependencies';ui.js("parent.postMessage({type:'pai-catalog-refresh'},'*')")
        ui.wait("return document.querySelector('[data-sync-control]').textContent.includes('representative-dependencies')")
        ui.nav('Runtimes');text=ui.js("return document.querySelector('.pa-pane-body').innerText")
        self.assertIn('Isaac Sim',text);self.assertNotIn('995',text);self.assertNotIn('os-package',text)
        ui.click('[data-entity="runtime:sim:1"]');text=ui.js("return document.querySelector('.pa-pane-body').innerText")
        self.assertNotIn('os-package',text);self.assertNotIn('old-extension',text)
        ui.click('[data-runtime-inventory]>summary');self.assertIn('own-lib',ui.js("return document.querySelector('[data-runtime-inventory]').innerText"))
        ui.js("const e=document.querySelector('[data-inventory-origin]');e.value='deprecated';e.dispatchEvent(new Event('change',{bubbles:true}))")
        self.assertIn('old-extension',ui.js("return document.querySelector('[data-runtime-inventory]').innerText"))
        self.assertNotIn('own-lib',ui.js("return document.querySelector('[data-runtime-inventory]').innerText"))
        self.assertFalse(self.api.actions)

    def test_profile_preparation_does_not_guess_missing_job_category_or_mode(self):
        ui=self.ui;kind='owner.unclassified.r1'
        p={'kind':kind,'label':'Unclassified','origin':{'type':'installation','id':kind},'component':None,'tools':[],'stages':[{'stage':'runtime','lane':'cpu','environment':{'type':'builtin','id':'Worker'}}],'inputs':{},'outputs':{},'usage':None,'jobs':[],'defaults':{},'params_schema':{'type':'object'}}
        self.api.fixture['catalog']['entities'].append({'id':'profile:'+kind,'kind':'execution_profile','label':'Unclassified','loom_execution_profile':p,'properties':{}})
        self.api.fixture['catalog']['revision']='unknown-profile-purpose';ui.js("parent.postMessage({type:'pai-catalog-refresh'},'*')")
        ui.wait("return document.querySelector('[data-sync-control]').textContent.includes('unknown-profile-purpose')")
        ui.nav('Profiles');ui.click('[data-entity="profile:'+kind+'"]');ui.click('[data-profile-prepare]')
        self.assertTrue(ui.js("return ['category','mode'].every(n=>{const e=document.querySelector('[data-profile-draft] [name='+n+']');return e.required&&e.value===''})"))
        ui.js("for(const n of ['key','owner','notify'])document.querySelector('[data-profile-draft] [name='+n+']').value='owner'")
        ui.click('[data-profile-draft] button[type=submit]')
        self.assertTrue(ui.js("return document.querySelector('[data-draft-copy]').disabled"));self.assertFalse(self.api.actions)

    def test_policy_search_and_model_input_detail_wrap_in_a_narrow_pane(self):
        e=next(e for e in self.api.fixture['catalog']['entities'] if e['id']=='fixture-model')
        e['inputs']=[{'kind':'instruction','label':'Instruction','status':'present','value':'3 original source instructions; numeric phase excluded '+('source_reference_'*12)}]
        self.api.fixture['catalog']['revision']='long-model-instruction'
        self.ui.js("parent.postMessage({type:'pai-catalog-refresh'},'*')")
        self.ui.wait("return document.querySelector('[data-sync-control]').textContent.includes('long-model-instruction')")
        self.ui.nav('Models')
        self.assertEqual(self.ui.js("return [...document.querySelectorAll('[data-model-filter]')].map(n=>n.dataset.modelFilter)"),['query'])
        self.assertTrue(self.ui.js("""return !!document.querySelector('nav[aria-label="Family"] [data-policy-family=""][aria-pressed=true]')"""))
        self.assertFalse(self.ui.js("return !!document.querySelector('[data-model-reset]:not([hidden]),[data-model-role]')"))
        self.assertTrue(self.ui.js("""const filter=document.querySelector('[data-model-filter=query]');
            filter.focus();filter.value='Nonexistent policy';filter.dispatchEvent(new Event('input',{bubbles:true}));
            return document.activeElement===filter&&!!document.querySelector('[data-model-reset]:not([hidden])')&&!document.querySelector('[data-model-entry=fixture-model]');
        """))
        self.ui.click('[data-model-reset]')
        self.assertTrue(self.ui.js("return document.querySelector('[data-model-entry=fixture-model]')!==null"))
        self.ui.top();self.wd('/window/rect',{'width':500,'height':1000});self.ui.frame()
        self.ui.route(e['id'])
        for theme in ('light','dark'):
            self.ui.click('[data-theme='+theme+']')
            self.assertTrue(self.ui.js("return [...document.querySelectorAll('.pa-pane-body')].every(p=>p.scrollWidth<=p.clientWidth+1)"))
            self.assertIn('numeric phase excluded',self.ui.js("return document.querySelector('#pa-content').textContent"))


    def test_preserved_work_mirrors_have_one_history_row_and_exact_sources_remain(self):
        import copy
        e=copy.deepcopy(self.api.fixture['catalog']['entities'][0])
        e.update(id='history:111',loom_history={'source':'queue','kind':'job_view','id':'work:same-work','revision':'q1','snapshot':'q1'})
        mirror=copy.deepcopy(e);mirror.update(id='history:222',loom_history={'source':'catalog','kind':'job','id':'work:same-work','revision':'c1','snapshot':'c1'})
        self.api.fixture['catalog']['entities']=[e,mirror]
        self.api.fixture['catalog']['revision']='work-mirror'
        self.ui.js("parent.postMessage({type:'pai-catalog-refresh'},'*')")
        self.ui.wait("return document.querySelector('[data-sync-control]').textContent.includes('work-mirror')")
        self.ui.nav('Dashboard')
        self.ui.wait("return document.querySelector('#pa-content [data-entity=\\\"history:111\\\"]')")
        self.assertFalse(self.ui.js("return !!document.querySelector('#pa-content [data-entity=\\\"history:222\\\"]')"))

    def test_output_metadata_and_unambiguous_headlines_preserve_raw_values(self):
        ui=self.ui
        run={'id':'primary-fixture','kind':'run','label':'Primary fixture','properties':{'evaluation_scope':'closed-loop','common_observer':'measured-observer-r2','valid':20,'infra':2},'protocol':{'id':'hold-v2','distance_tolerance_mm':5,'continuous_s':5},'comparison':{'all':[{'id':'strict','role':'primary_outcome','label':'Strict','kind':'ratio','numerator':0,'denominator':20,'value':0},{'id':'functional','label':'Functional','kind':'ratio','numerator':9,'denominator':20,'value':.45}]},'metrics':[],'relations':[],'artifacts':[]}
        self.api.fixture['catalog']['entities'].append(run);self.api.fixture['catalog']['revision']='primary-ui-v1'
        ui.js("parent.postMessage({type:'pai-catalog-refresh'},'*')");ui.wait("return document.querySelector('[data-sync-control]').textContent.includes('primary-ui-v1')")
        ui.nav('Experiments');ui.wait("return !!document.querySelector('[data-output-id=primary-fixture]')")
        self.assertEqual(ui.js("return [...document.querySelectorAll('[data-output-id=primary-fixture] dl dt')].map(n=>n.textContent)"),['Dataset','Policy','Result','Checkpoint'])
        self.assertEqual(ui.js("return document.querySelector('[data-output-id=primary-fixture] [data-research-fact=result] dd').textContent"),'0 / 20 (0%)')
        self.assertFalse(ui.js("return !!document.querySelector('[data-output-id=primary-fixture] .pa-output-metrics')"))
        ui.route(run['id']);ui.wait("return document.querySelector('#pa-content').textContent.includes('measured-observer-r2')")
        self.assertIn('Position tolerance5 mm',ui.js("return document.querySelector('#pa-content').textContent"))
        self.assertIn('Infrastructure failures2',ui.js("return document.querySelector('#pa-content').textContent"))
        self.assertFalse(ui.js("return !!document.querySelector('[data-scenario-create]')"))
        self.assertNotIn('등록된 원본 산출물 기반',ui.js("return document.querySelector('.pa-footer').textContent"))
        run['comparison']['all'][1]['role']='primary_outcome';self.api.fixture['catalog']['revision']='primary-ui-v2'
        ui.js("parent.postMessage({type:'pai-catalog-refresh'},'*')");ui.wait("return document.querySelector('[data-sync-control]').textContent.includes('primary-ui-v2')");ui.nav('Experiments')
        self.assertEqual(ui.js("return document.querySelector('[data-output-id=primary-fixture] [data-research-fact=result] dd').textContent"),'Missing')
        self.assertEqual(run['comparison']['all'][0]['numerator'],0)

    def test_sidebar_keeps_newer_host_observation(self):
        import copy
        ui=self.ui
        fresh={'hostname':'fresh','status':'ok','observed_at':'2026-11-16T10:00:00Z','inventory':{'gpu_driver':'new-driver','docker_engine':'new-docker'}}
        old={'hostname':'old','status':'ok','observed_at':'2026-11-16T09:00:00Z','inventory':{'gpu_driver':'old-driver'}}
        ui.top();ui.js("document.querySelector('iframe').contentWindow.postMessage({type:'pai-resource-data',resources:{host:arguments[0],sections:{}}},'*')",fresh);ui.frame()
        ui.wait("return document.querySelector('.pa-sidebar-bottom').textContent.includes('new-driver')")
        self.assertTrue(ui.js("return document.querySelector('[data-resource-panel]').textContent.includes('20 / 100 GiB')"))
        ui.top();ui.js("document.querySelector('iframe').contentWindow.postMessage({type:'pai-resource-data',resources:{host:arguments[0],sections:{}}},'*')",old);ui.frame()
        self.assertIn('new-driver',ui.js("return document.querySelector('.pa-sidebar-bottom').textContent"))
        self.assertNotIn('old-driver',ui.js("return document.querySelector('.pa-sidebar-bottom').textContent"))

    def test_observers_stay_addressable_outside_policy_lists_and_keep_job_visibility(self):
        import copy
        ui=self.ui
        job=copy.deepcopy(next(e for e in self.api.fixture['catalog']['entities'] if e['id']=='fixture-live'))
        job.update(id='fixture-development',label='Observer engineering',loom_job={'id':'fixture-development'},state='running');job['properties'].update(category='development',state='running',process_exited_at=None);job['attempts']=[]
        model={'id':'observer-weight-fixture','kind':'model','label':'Geometry weights','properties':{'model_role':'observer'},'metrics':[],'relations':[],'artifacts':[]}
        self.api.fixture['catalog']['entities'] += [job,model];self.api.fixture['catalog']['revision']='development-ui'
        ui.js("parent.postMessage({type:'pai-catalog-refresh'},'*')");ui.wait("return document.querySelector('[data-sync-control]').textContent.includes('development-ui')")
        ui.wait("return !!document.querySelector('.pa-current-work-queue [data-entity=fixture-development]')")
        self.assertFalse(ui.js("return [...document.querySelectorAll('.pa-panel h2')].some(e=>e.textContent.includes('Development / Supporting'))"))
        self.assertTrue(ui.js("return !!document.querySelector('.pa-current-work-queue [data-entity=\"work:fixture-10\"]')"))
        ui.nav('Models');ui.wait("return !!document.querySelector('[data-model-filter=query]')")
        self.assertFalse(ui.js("return !!document.querySelector('[data-output-id=observer-weight-fixture],[data-model-role]')"))
        ui.click('[data-output-purpose=development]')
        self.assertFalse(ui.js("return !!document.querySelector('[data-output-id=observer-weight-fixture]')"))
        ui.route('observer-weight-fixture');ui.wait("return document.querySelector('h1').textContent==='Geometry weights'")
        self.assertIn('Model typeObserver',ui.js("return document.querySelector('#pa-content').textContent"))

    def test_dataset_derivation_groups_preserve_units_readiness_and_one_source_disclosure(self):
        ui=self.ui
        def fact(id,label,value,section='collection'):return {'id':id,'label':label,'value':value,'section':section,'status':'recorded','evidence':[]}
        def data(id,label,count,unit):return {'id':id,'kind':'dataset','label':label,'loom_registry':{'id':id,'revision':1},'properties':{},'metrics':[],'relations':[],'artifacts':[],'description':'Legacy overview remains only in raw evidence','research_summary':{'schema':'loom-research-summary/v1','kind':'dataset','facts':[fact('count','Count',count),fact('count_unit','Unit',unit)],'inputs':[],'sources':[]}}
        parent=data('derive-parent','Recorded trajectories · Calibrated RGB · Full-length source demonstrations · consolidated-v1',4,'episodes');child=data('derive-child','Selected conditions',2,'cases')
        child['research_summary']['facts'][0]['unit']='cases'
        parent['task_refs']=child['task_refs']=[{'id':'test-family','revision':1,'label':'Test family · Alignment'}]
        parent['dataset_organization']=child['dataset_organization']={'task_ref':{'id':'test-family','revision':1},'path':[{'id':'cohort','label':'Cohort'}]}
        child['dataset_organization']={**child['dataset_organization'],'description':'Catalog description for the selected conditions'}
        parent['dataset_overview']={'role':'training_observations'}
        child['dataset_overview']={'role':'evaluation_conditions'}
        parent['research_summary']['inputs']=[{'kind':'rgb','status':'present'}]
        child['research_summary']['inputs']=[{'kind':'depth','status':'present'}]
        parent['research_summary']['facts'] += [fact('bc_ready','BC eligibility',False,'quality'),fact('positive_coverage','Positive BC coverage',{'train':0},'quality'),fact('split','Split',{'train':4})]
        child['properties']['observer_identity']='a'*64
        child['research_summary']['facts'] += [fact('annotation_source','Annotation source','a'*64,'annotations'),fact('split','Split',[{'id':'validation','count':0},{'id':'test','status':'not_applicable'}])]
        child['dataset_lineage']={'schema':'loom-dataset-lineage/v1','parents':[{'parent':{'kind':'entity','identity':{'id':'derive-parent','revision':1}},'item_id':'18446744073709551618','revision_id':'18446744073709551619','label':parent['label'],'transformation':{'kind':'condition_selection','details':'Two held-out condition UIDs'}}]}
        self.api.fixture['catalog']['entities'] += [parent,child];self.api.fixture['catalog']['revision']='derive-ui'
        ui.js("parent.postMessage({type:'pai-catalog-refresh'},'*')");ui.wait("return document.querySelector('[data-sync-control]').textContent.includes('derive-ui')")
        ui.nav('Datasets');ui.wait("return !!document.querySelector('.pa-dataset-subgroup')")
        text=ui.js("return document.querySelector('.pa-dataset-subgroup').textContent")
        for value in ['Recorded trajectories','Selected conditions','Episodes','Split']:self.assertIn(value,text)
        for value in ['Cases','BC not ready']:self.assertNotIn(value,text)
        self.assertFalse(ui.js("return !!document.querySelector('.pa-dataset-subgroup > summary')"))
        self.api.fixture['catalog']['revision']='derive-ui-refresh';ui.js("parent.postMessage({type:'pai-catalog-refresh'},'*')");ui.wait("return document.querySelector('[data-sync-control]').textContent.includes('derive-ui-refresh')")
        self.assertTrue(ui.js("return !!document.querySelector('.pa-dataset-subgroup [data-output-id=derive-child]')"))
        self.assertFalse(ui.js("return !!document.querySelector('[data-dataset-role],[data-dataset-filter],[data-dataset-reset]')"))
        self.assertEqual(ui.js("return document.querySelector('[data-dataset-result-count]').textContent"),'2개 데이터셋')
        self.assertEqual(ui.js("return document.querySelector('[data-output-id=derive-child] [data-research-fact=split] dd').textContent"),'validation 0 / test N/A')
        self.assertEqual(ui.js("return document.querySelector('[data-output-id=derive-child]').dataset.datasetDepth"),'1')
        ui.route('derive-child');ui.wait("return !!document.querySelector('[data-output-sources]')")
        self.assertEqual(ui.js("return [...document.querySelectorAll('.pa-output-source>summary')].map(x=>x.textContent)"),['Sources'])
        visible=ui.js("return document.querySelector('#pa-content').innerText")
        self.assertNotIn('Legacy overview remains',visible);self.assertNotIn('Source metadata',visible);self.assertNotIn('개요',visible)
        self.assertIn('Catalog description for the selected conditions',visible)
        self.assertIn('Cases',visible);self.assertIn('Conditions selected from',visible)
        self.assertEqual(ui.js("return document.querySelector('.pa-research-overview [data-research-fact=count] dd').textContent"),'2')
        self.assertNotIn('a'*64,visible)
        self.assertFalse(ui.js("return !!document.querySelector('.pa-research-overview>.pa-panel,.pa-output-section>.loom-surface-skin')"))
        for width in (1440,500,390):
            ui.top();self.wd('/window/rect',{'width':width,'height':1000});ui.frame()
            for theme in ('light','dark'):
                ui.click('[data-theme='+theme+']');self.assertTrue(ui.js("return [...document.querySelectorAll('.pa-pane-body')].every(p=>p.scrollWidth<=p.clientWidth+1)"))
                self.assertTrue(ui.js("""const cards=document.querySelector('.pa-research-overview.pa-output-overview-cards');
                    const sections=[...cards.querySelectorAll(':scope > .pa-output-section')];
                    const next=cards.parentElement.querySelector(':scope > .pa-panel:not(.pa-research-overview)');
                    return (!next || Math.abs(next.clientWidth-cards.clientWidth)<2) && getComputedStyle(cards).display==='grid' && sections.length>=2 && cards.matches('.pa-panel') && sections.every(s=>getComputedStyle(s).borderLeftStyle==='none');
                """))

    def test_dataset_task_cards_and_deep_lineage_remain_visible(self):
        ui=self.ui
        rows=[]
        for family in ['alpha','beta','gamma']:
            for n in range(6 if family=='alpha' else 1):
                id=family+str(n)
                e={'id':id,'kind':'dataset','label':'Dataset '+id,'loom_registry':{'id':id,'revision':1},'properties':{},'relations':[],'metrics':[],'artifacts':[],
                   'task_refs':[{'id':family,'revision':1,'label':family.title()+' · Alignment'}],
                   'dataset_organization':{'task_ref':{'id':family,'revision':1},'path':[{'id':'cohort','label':'Cohort'},{'id':'subset','label':'Subset'}]}}
                if n:
                    e['dataset_lineage']={'parents':[{'parent':{'kind':'entity','identity':{'id':family+str(n-1),'revision':1}},'transformation':{'kind':'subset','details':'Declared fixture parent'}}]}
                rows.append(e)
        # A secondary parent is retained but does not select the wrong transform.
        rows[2]['dataset_lineage']['parents'].insert(0,{'parent':{'kind':'entity','identity':{'id':'beta0','revision':1}},'transformation':{'kind':'merge','details':'Secondary input'}})
        rows[2]['dataset_lineage']['parents'][1]['primary']=True
        self.api.fixture['catalog']['entities']+=rows;self.api.fixture['catalog']['revision']='family-tree'
        ui.js("parent.postMessage({type:'pai-catalog-refresh'},'*')");ui.wait("return document.querySelector('[data-sync-control]').textContent.includes('family-tree')");ui.nav('Datasets')
        self.assertEqual(ui.js("return [...document.querySelectorAll('[data-catalog-task-card]>h3')].map(x=>x.textContent)"),['Alpha · Alignment','Beta · Alignment','Gamma · Alignment'])
        self.assertEqual(ui.js("return [...document.querySelectorAll('[data-catalog-task-card=alpha] [data-dataset-depth]')].map(x=>Number(x.dataset.datasetDepth))"),list(range(6)))
        self.assertTrue(ui.js("return [...document.querySelectorAll('[data-catalog-task-card=alpha] [data-dataset-depth]')].every(x=>x.getClientRects().length)"))
        ui.route('alpha2');ui.wait("return document.querySelectorAll('.pa-dataset-parent').length===2")
        lineage=ui.js("return [...document.querySelectorAll('.pa-dataset-parent')].map(e=>e.textContent)")
        self.assertEqual(len(lineage),2)
        self.assertTrue(any('Subset of' in parent for parent in lineage))
        ui.nav('Datasets')
        self.api.fixture['catalog']['revision']='family-tree-refresh';ui.js("parent.postMessage({type:'pai-catalog-refresh'},'*')");ui.wait("return document.querySelector('[data-sync-control]').textContent.includes('family-tree-refresh')")
        self.assertTrue(ui.js("return document.querySelector('[data-output-id=alpha5]').getClientRects().length>0"))
        for width in [1440,500,390]:
            ui.top();self.wd('/window/rect',{'width':width,'height':1000});ui.frame()
            for theme in ['light','dark']:
                ui.click('[data-theme='+theme+']');self.assertTrue(ui.js("return [...document.querySelectorAll('.pa-pane-body')].every(p=>p.scrollWidth<=p.clientWidth+1)"))

    def test_runtime_empty_state_waits_for_page_and_distinguishes_indexing(self):
        ui = self.ui
        ui.nav('Runtimes')
        page = {'entities': [], 'partial': True, 'next_cursor': None}
        self.api.fixture['search_actions'] = {'dashboard_page': page}
        catalog = self.api.fixture['catalog']
        catalog.update(revision='cold-runtime-list', capabilities={'catalog_pages': True})
        release = Event()
        send = self.api.RequestHandlerClass.send_json
        def delay(handler, value, status=200):
            if value is page:
                release.wait(timeout=8)
            return send(handler, value, status)
        with patch.object(self.api.RequestHandlerClass, 'send_json', delay):
            ui.js("parent.postMessage({type:'pai-catalog-refresh'},'*')")
            try:
                ui.wait("return document.querySelector('.pa-registry-status')?.textContent==='Loading…'")
                self.assertFalse(ui.js("return !!document.querySelector('.pa-extension-empty')"))
            finally:
                release.set()
            ui.wait("return document.querySelector('.pa-registry-status')?.textContent==='Indexing…'")
            page['partial'] = False
            ui.wait("return !document.querySelector('.pa-registry-status')&&!!document.querySelector('.pa-extension-empty')")

    def test_indexing_is_only_a_footer_spinner_and_clears_at_idle(self):
        ui=self.ui
        self.api.fixture['catalog']['capabilities']={'catalog_pages':True}
        self.api.fixture['search_actions']={'dashboard_page':{'entities':[],'partial':True,'next_cursor':None},'dashboard_activity':{}}
        self.api.fixture['catalog']['revision']='indexing-partial';ui.js("parent.postMessage({type:'pai-catalog-refresh'},'*')")
        ui.wait("return document.querySelector('[data-sync-control]').textContent.includes('indexing-partial')");ui.nav('Datasets')
        ui.wait("return !!document.querySelector('.pa-footer [data-index-state]:not([hidden])')")
        self.assertEqual(ui.js("return document.querySelector('.pa-footer [data-index-state]').textContent"),'')
        self.assertNotIn('Indexing',ui.js("return document.querySelector('.pa-sidebar').textContent"))
        self.assertTrue(ui.js("const s=document.querySelector('.pa-footer [data-index-state]');return s.previousElementSibling.matches('[data-loom-updates]')&&getComputedStyle(s).display!=='none'&&s.getBoundingClientRect().width>0"))
        self.api.fixture['search_actions']['dashboard_page']['partial']=False
        self.api.fixture['catalog']['revision']='indexing-done';ui.js("parent.postMessage({type:'pai-catalog-refresh'},'*')")
        ui.wait("return !document.querySelector('.pa-footer [data-index-state]:not([hidden])')")

    def test_scientific_cards_and_detail_share_units_shapes_and_recovered_physics(self):
        ui=self.ui
        model=next(e for e in self.api.fixture['catalog']['entities'] if e['id']=='fixture-model')
        model['properties']={}
        def fact(id,label,value,section,unit=None):return {'id':id,'label':label,'value':value,'section':section,'unit':unit,'status':'recorded','evidence':[]}
        model['research_summary']={'schema':'loom-research-summary/v1','kind':'model','inputs':[{'kind':'rgb','status':'present','shape':[2,48,64,3]},{'kind':'depth','status':'present','shape':[2,48,64],'unit':'m'},{'kind':'instruction','status':'absent'}],'sources':[],'facts':[fact('model_role','Model type','policy','model'),fact('outputs','Prediction',['tip','center'],'model'),fact('validation_mean_error','Validation point error',.004,'validation','m'),fact('validation_p95_error','Validation P95 error',.009,'validation','m'),fact('test_frames_read','Test frames read',0,'training')]}
        dataset={'id':'scientific-dataset','kind':'dataset','label':'Scientific data','properties':{},'metrics':[],'relations':[],'artifacts':[],'research_summary':{'schema':'loom-research-summary/v1','kind':'dataset','inputs':[{'kind':'rgb','status':'present'}],'sources':[],'facts':[fact('count','Count',4,'collection'),fact('physics_hz','Physics',240,'physics','Hz'),fact('control_hz','Control',80,'physics','Hz'),fact('state_hz','State sampling',[20,40],'physics','Hz'),fact('payload_mass','Payload mass',.125,'physics','kg'),fact('robot_gravity_disabled','Robot gravity disabled',False,'physics')]}}
        self.api.fixture['catalog']['entities'].append(dataset);self.api.fixture['catalog']['revision']='scientific-summary-ui'
        ui.js("parent.postMessage({type:'pai-catalog-refresh'},'*')");ui.wait("return document.querySelector('[data-sync-control]').textContent.includes('scientific-summary-ui')")
        ui.nav('Datasets');ui.wait("return !!document.querySelector('[data-output-id=scientific-dataset]')")
        text=ui.js("return document.querySelector('[data-output-id=scientific-dataset]').textContent")
        self.assertEqual(ui.js("return [...document.querySelectorAll('[data-output-id=scientific-dataset] dt')].map(n=>n.textContent)"),['Episodes','Split','Tag'])
        for value in ['240 Hz','80 Hz','20 · 40 Hz','0.125 kg']:self.assertNotIn(value,text)
        ui.route(dataset['id']);ui.wait("return !!document.querySelector('[data-research-section=physics]')")
        text=ui.js("return document.querySelector('[data-research-section=physics]').textContent")
        for value in ['240 Hz','80 Hz','20 · 40 Hz','0.125 kg','Robot gravity disabledNo']:self.assertIn(value,text)
        ui.nav('Models');ui.wait("return !!document.querySelector('[data-output-id=fixture-model]')")
        text=ui.js("return document.querySelector('[data-output-id=fixture-model]').textContent")
        self.assertIn('Dataset',text);self.assertNotIn('4 mm',text)
        self.assertNotIn('사용',text)
        ui.route(model['id']);ui.wait("return !!document.querySelector('.pa-research-overview')")
        text=ui.js("return document.querySelector('.pa-research-overview').textContent")
        self.assertIn('4 mm',text);self.assertIn('9 mm',text);self.assertIn('Test frames read0',text);self.assertIn('None',text)
        self.assertNotIn('사용',text)
        titles=ui.js("return [...document.querySelectorAll('.pa-research-overview>.pa-output-section')].slice(0,2).map(e=>e.querySelector('h2').textContent)")
        self.assertEqual(titles,['Model','Validation'])
        for width in (1440,500):
            ui.top();self.wd('/window/rect',{'width':width,'height':1000});ui.frame()
            for theme in ('light','dark'):
                ui.click('[data-theme='+theme+']');self.assertTrue(ui.js("return [...document.querySelectorAll('.pa-pane-body')].every(p=>p.scrollWidth<=p.clientWidth+1)"))

    def test_scientific_input_groups_fit_small_panes_and_do_not_duplicate_model_inputs(self):
        ui=self.ui;model=next(e for e in self.api.fixture['catalog']['entities'] if e['id']=='fixture-model')
        model['properties']={};model['research_summary']={'schema':'loom-research-summary/v1','kind':'model','inputs':[{'kind':'rgb','label':'Head + wrist RGB','status':'present','shape':[2,48,64,3],'dtype':'uint8','preprocessing':'Calibrated resize preserving aspect ratio'},{'kind':'depth','label':'Depth','status':'present','shape':[2,48,64],'unit':'m'},{'kind':'state','label':'Recorded zero','status':'present','value':0},{'kind':'state','label':'Structured value','status':'present','value':{'dimensions':8}}],'facts':[{'id':'architecture','section':'model','label':'Architecture','value':'FixtureNet: temporal fusion','status':'recorded','evidence':[]}],'sources':[]}
        self.api.fixture['catalog']['revision']='input-groups';ui.js("parent.postMessage({type:'pai-catalog-refresh'},'*')");ui.wait("return document.querySelector('[data-sync-control]').textContent.includes('input-groups')")
        ui.route('fixture-model');ui.wait("return !!document.querySelector('.pa-research-input-panel')")
        self.assertIn('FixtureNet: temporal fusion',ui.js("return document.querySelector('[data-research-section=model]').textContent"))

        self.assertFalse(ui.js("return !!document.querySelector('.pa-research-input-panel table')"))
        self.assertIn('State\n0',ui.js("return document.querySelector('.pa-research-input-panel').innerText"))
        self.assertNotIn('[object Object]',ui.js("return document.querySelector('.pa-research-input-panel').innerText"))
        self.assertIn('dimensions',ui.js("return document.querySelector('.pa-research-input-panel').innerText"))
        self.assertIn('2 × 48 × 64 × 3',ui.js("return document.querySelector('.pa-research-input-panel').innerText"))
        self.assertFalse(ui.js("return !!document.querySelector('[data-research-section=model] [data-research-fact=inputs]')"))
        for width in (1440,500,390):
            ui.top();self.wd('/window/rect',{'width':width,'height':1000});ui.frame()
            for theme in ('light','dark'):
                ui.click('[data-theme='+theme+']');self.assertTrue(ui.js("return [...document.querySelectorAll('.pa-pane-body')].every(p=>p.scrollWidth<=p.clientWidth+1)"))
                self.assertTrue(ui.js("const input=document.querySelector('.pa-research-input-panel').getBoundingClientRect(),overview=document.querySelector('.pa-research-overview'),style=getComputedStyle(overview);return Math.abs(input.width-(overview.clientWidth-parseFloat(style.paddingLeft)-parseFloat(style.paddingRight)))<2"))

    def test_metadata_only_same_revision_refresh_preserves_verified_research_facts(self):
        ui=self.ui;model=next(e for e in self.api.fixture['catalog']['entities'] if e['id']=='fixture-model');model['properties']={}
        model['research_summary']={'schema':'loom-research-summary/v1','kind':'model','facts':[{'id':'validation_mean_error','section':'validation','label':'Validation point error','value':.004,'unit':'m','status':'recorded','evidence':[]}],'inputs':[],'sources':[{'kind':'file','ref':'validation.json','status':'verified','sha256':'a'*64}]}
        self.api.fixture['catalog']['revision']='retained-facts';ui.js("parent.postMessage({type:'pai-catalog-refresh'},'*')");ui.wait("return document.querySelector('[data-sync-control]').textContent.includes('retained-facts')")
        ui.route(model['id']);ui.wait("return document.querySelector('.pa-research-overview')?.textContent.includes('4 mm')")
        model['research_summary']={'schema':'loom-research-summary/v1','kind':'model','facts':[],'inputs':[],'sources':[]}
        ui.js("parent.postMessage({type:'pai-catalog-refresh'},'*')");time.sleep(.5)
        self.assertIn('4 mm',ui.js("return document.querySelector('.pa-research-overview').textContent"))
        model['research_summary']['sources']=[{'kind':'file','ref':'validation.json','status':'unavailable'}]
        ui.js("parent.postMessage({type:'pai-catalog-refresh'},'*')");ui.wait("return !document.querySelector('.pa-research-overview')?.textContent.includes('4 mm')")
        self.api.fixture['catalog']['revision']='new-source-without-facts';ui.js("parent.postMessage({type:'pai-catalog-refresh'},'*')")
        ui.wait("return document.querySelector('[data-sync-control]').textContent.includes('new-source-without-facts')")
        ui.wait("return !document.querySelector('.pa-research-overview')?.textContent.includes('4 mm')")

    def test_scientific_condition_comparison_keeps_separate_denominators(self):
        ui=self.ui
        row={'id':'condition-comparison-fixture','kind':'experiment','label':'Condition comparison','properties':{},'metrics':[],'relations':[],'artifacts':[],'research_summary':{'schema':'loom-research-summary/v1','kind':'experiment','inputs':[],'sources':[],'facts':[{'id':'condition_outcomes','label':'Condition outcomes','section':'evaluation','status':'recorded','evidence':[],'value':[{'condition':'RGB','strict_success':12,'functional_success':14,'valid':20,'planned':24},{'condition':'Depth','strict_success':8,'valid':10,'planned':10},{'condition':'Empty','strict_success':0,'valid':0,'planned':4}]}]}}
        self.api.fixture['catalog']['entities'].append(row);self.api.fixture['catalog']['revision']='condition-comparison'
        ui.js("parent.postMessage({type:'pai-catalog-refresh'},'*')");ui.wait("return document.querySelector('[data-sync-control]').textContent.includes('condition-comparison')")
        ui.nav('Experiments');ui.wait("return !!document.querySelector('[data-output-id=condition-comparison-fixture] [data-research-fact=result]')")
        self.assertEqual(ui.js("return document.querySelector('[data-output-id=condition-comparison-fixture] [data-research-fact=result] dd').textContent"),'Missing')
        self.assertFalse(ui.js("return !!document.querySelector('[data-output-id=condition-comparison-fixture] .pa-research-conditions')"))
        ui.route(row['id']);ui.wait("return !!document.querySelector('.pa-research-overview .pa-research-conditions')")
        text=ui.js("return document.querySelector('.pa-research-overview').innerText")
        for value in ['12 / 20 · 60%','14 / 20 · 70%','8 / 10 · 80%','0 / 0','20 / 24']:self.assertIn(value,text)
        self.assertNotIn('NaN',text);self.assertNotIn('Infinity',text)
        for width in (1440,500):
            ui.top();self.wd('/window/rect',{'width':width,'height':1000});ui.frame()
            for theme in ('light','dark'):
                ui.click('[data-theme='+theme+']');self.assertTrue(ui.js("return [...document.querySelectorAll('.pa-pane-body')].every(p=>p.scrollWidth<=p.clientWidth+1)"))

    def test_outputs_subtabs_and_standalone_comparison_keep_task_context_and_selection(self):
        ui=self.ui
        task={'id':'output-task','revision':1,'label':'Assembly'}
        self.api.fixture['catalog']['research_tasks']=[task]
        model=next(e for e in self.api.fixture['catalog']['entities'] if e['id']=='fixture-model')
        model['task_refs']=[task]
        dataset={'id':'output-dataset','kind':'dataset','label':'Output Dataset','properties':{'episodes':10},'metrics':[],'relations':[],'artifacts':[],'task_refs':[task]}
        run={'id':'output-run','kind':'run','label':'Output Evaluation','properties':{},'metrics':[{'id':'score','label':'Score','kind':'scalar','unit':'m','observations':[{'value':.5}]}],'relations':[{'kind':'evaluated_model','id':'fixture-model'}],'artifacts':[],'task_refs':[task]}
        self.api.fixture['catalog']['entities'] += [dataset,run]
        self.api.fixture['catalog']['revision']='outputs-context'
        ui.js("parent.postMessage({type:'pai-catalog-refresh'},'*')")
        ui.wait("return document.querySelector('[data-sync-control]').textContent.includes('outputs-context')")
        ui.nav('Catalog')
        self.assertEqual(ui.js("return [...document.querySelectorAll('#pa-nav button')].filter(e=>e.textContent.trim()==='Catalog').length"),1)
        self.assertFalse(ui.js("return [...document.querySelectorAll('#pa-nav button')].some(e=>['Datasets','Models','Experiments'].includes(e.textContent.trim()))"))
        self.assertEqual(ui.js("return [...document.querySelectorAll('.pa-output-tabs button')].map(e=>e.textContent)"),['Datasets','Policies','Experiments'])
        self.assertFalse(ui.js("return !!document.querySelector('.pa-output-header [data-metadata-templates],.pa-output-header [data-report-contracts],[data-output-page=comparison]')"))
        self.assertTrue(ui.js("return new Set([...document.querySelectorAll('.pa-output-tabs button')].map(e=>Math.round(e.getBoundingClientRect().top))).size===1"))
        info=ui.js("const row=document.querySelector('[data-output-id=output-dataset]'),family=row.closest('[data-catalog-task-card]'),title=family.querySelector(':scope>h3');return {title:title.textContent,bottom:title.getBoundingClientRect().bottom,top:row.getBoundingClientRect().top,taskTag:!!row.querySelector('.pa-output-task')}")
        self.assertEqual(info['title'],'Assembly',info)
        self.assertLessEqual(info['bottom'],info['top']+1,info)
        self.assertFalse(info['taskTag'],info)
        self.assertEqual(ui.js("""return document.querySelector('nav[aria-label="Tasks"] [data-research-task=""][aria-pressed=true]').textContent"""),'All')
        before=ui.js("return document.querySelectorAll('.pa-document-tabs [role=tab]').length")
        ui.js("document.querySelector('[data-research-task=output-task]').click()")
        for name in ['Models','Experiments','Datasets','Experiments']:
            ui.nav(name)
            self.assertEqual(ui.js("return document.querySelector('[data-research-task][aria-pressed=true]').dataset.researchTask"),'output-task')
            self.assertEqual(ui.js("return document.querySelectorAll('.pa-document-tabs [role=tab]').length"),before)
        ui.nav('Comparison');ui.wait("return !!document.querySelector('[data-compare-add]:not(:disabled)')")
        self.assertTrue(ui.js("return document.querySelector('#pa-nav [data-go=comparison]').getAttribute('aria-current')==='page'&&!document.querySelector('.pa-document-pane.is-active .pa-output-header')"))
        self.assertIn('작업실 / Comparison',ui.js("return document.querySelector('#pa-breadcrumb').textContent"))
        ui.click('[data-compare-add]')
        ui.wait("return !!document.querySelector('[data-compare-remove=output-run]')")
        ui.nav('Experiments')
        ui.nav('Comparison')
        ui.wait("return !!document.querySelector('[data-compare-remove=output-run]')")
        ui.js("parent.postMessage({type:'pai-catalog-refresh'},'*')")
        ui.wait("return !!document.querySelector('[data-compare-remove=output-run]')")
        for width in [1440,500]:
            ui.top();self.wd('/window/rect',{'width':width,'height':1000});ui.frame()
            for theme in ['light','dark']:
                ui.click('[data-theme='+theme+']')
                self.assertTrue(ui.js("return [...document.querySelectorAll('.pa-pane-body')].every(p=>p.scrollWidth<=p.clientWidth+1)"))
                self.assertTrue(ui.js("return !!document.querySelector('.cmp-controls')&&!document.querySelector('.pa-document-pane.is-active .pa-output-header')"))

    def test_policy_family_index_intersects_task_and_can_be_cleared_independently(self):
        ui=self.ui
        catalog=self.api.fixture['catalog']
        assembly={'id':'output-assembly','revision':1,'label':'Assembly'}
        alignment={'id':'output-alignment','revision':1,'label':'Alignment'}
        catalog['research_tasks']=[assembly,alignment]
        model=next(e for e in catalog['entities'] if e['id']=='fixture-model')
        catalog['entities'] += [
            {**model,'id':id,'label':id,'task_refs':[task],'properties':{'architecture':architecture,'model_role':role}}
            for id,task,architecture,role in (
                ('assembly-xvla',assembly,'X-VLA Pt','policy'),
                ('assembly-smolvla',assembly,'SmolVLA','policy'),
                ('alignment-xvla',alignment,'X-VLA LoRA','policy'),
                ('assembly-bc',assembly,'Official BC-RNN, two LSTM(400) layers','policy'),
                ('alignment-bc',alignment,'robomimic BC-RNN ShallowConv + LSTM','policy'),
                ('assembly-observer',assembly,'Keypoint estimator','observer'),
            )
        ]
        def dataset(id,label):
            return {'ref':{'kind':'entity','identity':{'id':id,'revision':1}},
                    'label':id,'task_refs':[assembly],'organization':{'path':[{'id':label,'label':label}]}}
        d0,d1=dataset('assembly-dataset-0','D0'),dataset('assembly-dataset-1','D1')
        records={row['id']:row for row in catalog['entities']}
        for id,record in [('assembly-xvla',d0),('assembly-smolvla',d0),('assembly-bc',d1)]:
            records[id]['catalog_inputs']={'datasets':[record]}
        bc=records['assembly-bc']
        bc.update(loom_registry={'id':'assembly-bc','revision':2},
                  research_summary={'facts':[{'id':'selected_step','label':'Selected step','section':'training','status':'recorded','value':15000}],'inputs':[],'sources':[]})
        catalog['entities'].append({**bc,'id':'assembly-bc-legacy-copy','label':'Legacy BC-RNN'})
        bc['catalog_mirror_key']=catalog['entities'][-1]['catalog_mirror_key']='verified-training-copy'
        for id,record in [('assembly-xvla',d0),('assembly-bc',d1)]:
            catalog['entities'].append({'id':'eval-'+id,'kind':'experiment','label':'Evaluation '+id,
                'task_refs':[assembly],'catalog_inputs':{'datasets':[record],'policies':[{'label':id,'family':records[id]['properties']['architecture'].split(' ')[0] if id.endswith('xvla') else 'BC-RNN','ref':{'kind':'entity','identity':{'id':id,'revision':1}}}]}})
        catalog.setdefault('capabilities',{})['reporting']=True
        catalog['revision']='policy-family-index'
        ui.js("parent.postMessage({type:'pai-catalog-refresh'},'*')")
        ui.wait("return document.querySelector('[data-sync-control]').textContent.includes('policy-family-index')")
        ui.nav('Models')
        def shown():
            return set(ui.js("return [...document.querySelectorAll('.pa-document-pane.is-active [data-model-entry]')].map(n=>n.dataset.modelEntry)"))
        self.assertEqual(ui.js("return [...document.querySelectorAll('.pa-document-pane.is-active .pa-catalog-index-stack nav')].map(n=>n.getAttribute('aria-label'))"),['Tasks','Family'])
        ui.click('[data-research-task=output-assembly]')
        self.assertEqual(shown(),{'assembly-xvla','assembly-smolvla','assembly-bc'})
        self.assertEqual(ui.js("return [...document.querySelectorAll('[data-model-entry=assembly-bc] dt')].map(n=>n.textContent)"),
                         ['Dataset','Tag','Model family','Checkpoint'])
        self.assertFalse(ui.js("""return !!document.querySelector('[data-policy-family="Keypoint estimator"]')"""))
        ui.click('.pa-catalog-task-index[aria-label=Datasets] button:nth-of-type(2)')
        self.assertEqual(shown(),{'assembly-xvla','assembly-smolvla'})
        self.assertEqual(ui.js("return document.querySelector('.pa-catalog-task-records').querySelectorAll('.pa-output-task,.pa-evaluation-group').length"),0)
        ui.click('[data-policy-family=X-VLA]')
        self.assertEqual(shown(),{'assembly-xvla'})
        ui.nav('Experiments')
        ui.wait("return !!document.querySelector('[data-experiment-family]')")
        ui.click('[data-research-task=output-assembly]')
        ui.click('.pa-catalog-task-index[aria-label=Datasets] button:nth-of-type(3)')
        ui.click('.pa-catalog-task-index[aria-label=Family] button:nth-of-type(2)')
        self.assertTrue(ui.js("return !!document.querySelector('[data-output-id=eval-assembly-bc]')"))
        self.assertFalse(ui.js("return !!document.querySelector('[data-output-id=eval-assembly-xvla]')"))
        ui.route('assembly-bc')
        ui.wait("return !!document.querySelector('[data-report-output=assembly-bc]')")
        self.assertFalse(ui.js("return !!document.querySelector('.pa-output-task,[data-policy-run]')"))
        self.assertNotIn('Training runs', ui.js("return document.querySelector('[data-report-content]').innerText"))
        ui.nav('Models')
        ui.click('[data-research-task=output-alignment]')
        ui.click('[data-policy-family=X-VLA]')
        self.assertEqual(shown(),{'alignment-xvla'})
        ui.click('[data-policy-family=""]')
        self.assertEqual(ui.js("return document.querySelector('[data-research-task][aria-pressed=true]').dataset.researchTask"),'output-alignment')
        ui.click('[data-research-task=""]')
        ui.click('[data-policy-family=X-VLA]')
        self.assertEqual(shown(),{'assembly-xvla','alignment-xvla'})
        ui.click('[data-policy-family=BC-RNN]')
        self.assertEqual(shown(),{'assembly-bc','alignment-bc'})
        for name in ('Datasets','Experiments'):
            ui.nav(name)
            self.assertFalse(ui.js("return !!document.querySelector('.pa-document-pane.is-active [data-policy-family]')"))

    def test_legacy_output_routes_and_confirmed_icons(self):
        ui=self.ui
        for route,selected in [('outputs','datasets'),('catalog','datasets'),('datasets','datasets'),('models','models'),('experiments','experiments')]:
            ui.top();ui.js("location.hash=arguments[0]",'#/views/'+route);ui.frame()
            ui.wait("return document.querySelector('[data-output-page='+arguments[0]+']')?.getAttribute('aria-current')==='page'",selected)
            self.assertTrue(ui.js("return document.querySelector('#pa-nav [data-go=datasets]').getAttribute('aria-current')==='page'"))
            self.assertIn('Catalog',ui.js("return document.querySelector('#pa-breadcrumb').textContent"))
        ui.top();ui.js("location.hash='#/views/comparison'");ui.frame()
        ui.wait("return document.querySelector('#pa-nav [data-go=comparison]')?.getAttribute('aria-current')==='page'")
        self.assertTrue(ui.js("return !!document.querySelector('#pa-nav [data-go=comparison] svg[data-lucide=columns-3]')&&!document.querySelector('.pa-document-pane.is-active .pa-output-tabs')"))
        self.assertIn('작업실 / Comparison',ui.js("return document.querySelector('#pa-breadcrumb').textContent"))
        ui.nav('Runtimes')
        ui.wait("return !!document.querySelector('#pa-nav [data-go=profiles] svg[data-lucide=server-cog]')")
        self.assertTrue(ui.js("return !!document.querySelector('[data-hub-page=runtimes] svg[data-lucide=server-cog]')"))
        ui.nav('Tools')
        self.assertTrue(ui.js("return !!document.querySelector('[data-hub-page=tools] svg[data-lucide=hammer]')"))
        self.assertTrue(ui.js("return !!document.querySelector('#pa-nav [data-go=issues] svg[data-lucide=wrench]')"))

    def test_dataset_splits_are_properties_on_the_same_variant_with_exact_links(self):
        ui=self.ui;catalog=self.api.fixture['catalog']
        task={'id':'split-task','revision':1,'label':'Square'}
        stable='Franka Panda · Square D0 · Official MimicGen core'
        variant={'id':'d0','label':'D0'}
        old_path=[variant,{'id':'split-700-150-150','label':'Split 700/150/150'}]
        def dataset(id,name,path,counts):
            return {'id':id,'kind':'dataset','label':name,'task_refs':[task],
                    'dataset_organization':{'task_ref':task,'path':path},
                    'properties':{'episodes':1000,'split':counts}}
        a=dataset('split-a',stable+' · Split 700/150/150',old_path,{'train':700,'validation':150,'test':150})
        b=dataset('split-b','Franka Panda · Square D0',[variant],{'train':800,'validation':100,'test':100})
        b['presentation']={'label':b['label']}
        c=dataset('split-c','Recorded subgroup · Split 700/150/150',old_path,{'train':600,'validation':200,'test':200})
        zero=dataset('split-zero','Recorded zero',[variant],{'train':12,'val':0})
        invalid=dataset('split-invalid','Custom split',[variant],{'train':12,'validation window':4})
        unrecorded=dataset('split-unrecorded','Unrecorded test',[variant],{'train':12,'validation':4,'test':'unrecorded'})
        plain=dataset('split-plain','Flat Dataset',[],{'train':12,'validation':0,'test':0})
        catalog['research_tasks']=[task]
        model=next(e for e in catalog['entities'] if e['id']=='fixture-model')
        for index,record in enumerate((a,b)):
            input={'ref':{'kind':'entity','identity':{'id':record['id'],'revision':1}},
                   'label':record['label'],'task_refs':[task],'organization':record['dataset_organization'],'split':record['properties']['split'],
                   'item_id':str(index+11),'revision_id':str(index+21)}
            catalog['entities'].append({**model,'id':f'split-policy-{index}','task_refs':[task],'catalog_inputs':{'datasets':[input]}})
        catalog.setdefault('capabilities',{})['reporting']=True
        catalog['entities'] += [a,b,c,zero,invalid,unrecorded,plain];catalog['revision']='split-properties'
        ui.js("parent.postMessage({type:'pai-catalog-refresh'},'*')")
        ui.wait("return document.querySelector('[data-sync-control]').textContent.includes('split-properties')")
        ui.nav('Datasets')
        ui.wait("return !!document.querySelector('[data-output-id=split-b] [data-research-fact=split] dd')")
        rows=ui.js("""return ['split-a','split-b','split-c'].map(id=>{const row=document.querySelector('[data-output-id='+id+']');
            return [row.querySelector('a').textContent,row.querySelector('[data-research-fact=split] dd').textContent,row.closest('.pa-dataset-subgroup').querySelector('h4').textContent]})""")
        self.assertEqual(rows,[[stable,'700/150/150','D0'],
                               [b['label'],'800/100/100','D0'],
                               [c['label'],'600/200/200','D0 / Split 700/150/150']])
        self.assertEqual(ui.js("return [...document.querySelectorAll('[data-output-id=split-a] dt')].map(n=>n.textContent)"),['Episodes','Split','Tag'])
        self.assertEqual(ui.js("return document.querySelector('[data-output-id=split-a] [data-research-fact=split] dd').title"),'train 700 / validation 150 / test 150')
        self.assertEqual(ui.js("return document.querySelector('[data-output-id=split-zero] [data-research-fact=split] dd').textContent"),'12/0')
        self.assertEqual(ui.js("return document.querySelector('[data-output-id=split-zero] [data-research-fact=tag] dd').textContent"),'-')
        self.assertEqual(ui.js("return getComputedStyle(document.querySelector('[data-output-id=split-plain]').parentNode).borderTopWidth"),'1px')
        self.assertFalse(ui.js("return !!document.querySelector(':is([data-output-id=split-invalid],[data-output-id=split-unrecorded]) .pa-split-tag')"))
        ui.click('[data-entity=split-a]')
        self.assertEqual(ui.js("return document.querySelector('.pa-heading h1').textContent"),stable)
        self.assertEqual(ui.js("return document.querySelector('.pa-research-overview [data-research-fact=split] dd').textContent"),'train 700 / validation 150 / test 150')
        ui.click('[data-output-sources]>summary');ui.click('details[data-output-record] summary')
        self.assertIn(a['label'],ui.js("return document.querySelector('details[data-output-record] pre').textContent"))
        ui.route('split-b')
        self.assertEqual(ui.js("return document.querySelector('.pa-heading h1').textContent"),b['label'])
        ui.nav('Models');ui.click('[data-research-task=split-task]')
        choices=ui.js("return [...document.querySelectorAll('[data-catalog-dataset]')].map(n=>n.textContent)")
        self.assertEqual(choices,['All','D0 · 700/150/150','D0 · 800/100/100'])
        self.assertEqual(ui.js("return document.querySelectorAll('[data-catalog-dataset] .pa-split-tag').length"),0)
        self.assertEqual(ui.js("""return [...document.querySelectorAll('[data-model-entry=split-policy-1] dd')]
            .slice(0,2).map(n=>n.textContent)"""),['D0','-'])
        ui.click('.pa-catalog-task-index[aria-label=Datasets] button:nth-of-type(3)')
        self.assertEqual(ui.js("return [...document.querySelectorAll('[data-model-entry]')].map(n=>n.dataset.modelEntry)"),['split-policy-1'])
        ui.click('[data-entity=split-policy-1]')
        self.assertEqual(ui.js("""const input=document.querySelector('.pa-catalog-inputs');const link=input.querySelector('a');
            return [link.textContent,link.dataset.entity,link.classList.contains('pa-button'),input.querySelector('span').textContent]"""),
            ['D0','revision:12:22',False,'Split 800/100/100'])

    def test_dataset_handle_and_authored_tags_are_rendered_per_record(self):
        ui=self.ui;catalog=self.api.fixture['catalog']
        task={'id':'condition-task','revision':1,'label':'Square'}
        split={'train':720,'validation':0,'test':0}
        model=next(e for e in catalog['entities'] if e['id']=='fixture-model')
        for arm in 'ABC':
            identity='condition-'+arm.lower()
            label='Franka Panda · Square D0 · S1-'+arm
            organization={'task_ref':task,'path':[],'handle':'D0 · S1-'+arm,'tags':[arm,'matched']}
            dataset={'id':identity,'kind':'dataset','label':label,'task_refs':[task],
                'dataset_organization':organization,'properties':{'episodes':720,'split':split},'origin':{'type':'import'},
                'reporting':{'activity':'dataset_import','reports':[]}}
            if arm in 'BC':
                dataset['dataset_lineage']={'parents':[{'label':'Source demonstration dataset',
                    'parent':{'kind':'entity','identity':{'id':'source','revision':1}},
                    'transformation':{'kind':'augment' if arm=='C' else 'condition_selection'}}]}
            catalog['entities'].append(dataset)
            inputs={'datasets':[{'ref':{'kind':'entity','identity':{'id':identity,'revision':1}},
                'label':label,'task_refs':[task],'organization':organization,'split':split}]}
            catalog['entities'].append({**model,'id':'policy-'+identity,'task_refs':[task],
                'catalog_inputs':inputs})
            catalog['entities'].append({'id':'experiment-'+identity,'kind':'experiment','label':'Evaluation '+arm,
                'task_refs':[task],'catalog_inputs':inputs,'properties':{},'metrics':[],'relations':[],'artifacts':[]})
        catalog['research_tasks']=[task];catalog['revision']='condition-tags'
        catalog.setdefault('capabilities',{})['reporting']=True
        ui.js("parent.postMessage({type:'pai-catalog-refresh'},'*')")
        ui.wait("return document.querySelector('[data-sync-control]').textContent.includes('condition-tags')")
        ui.nav('Datasets')
        ui.wait("return !!document.querySelector('[data-output-id=condition-a] .pa-split-tag')")
        rows=ui.js("""return ['a','b','c'].map(arm=>{const row=document.querySelector('[data-output-id=condition-'+arm+']');
            return [row.querySelector('.pa-dataset-handle').textContent,
                row.querySelector('a').textContent,[...row.querySelectorAll('.pa-split-tag')].map(n=>n.textContent)]})""")
        self.assertEqual(rows,[['D0 · S1-'+arm,'Franka Panda · Square D0 · S1-'+arm,[arm,'matched']] for arm in 'ABC'])
        self.assertEqual(ui.js("return document.querySelector('[data-output-id=condition-c] [data-research-fact=augmented] dd').textContent"),'Source demonstration dataset')
        self.assertFalse(ui.js("return !!document.querySelector('[data-output-id=condition-b] [data-research-fact=augmented]')"))
        self.assertEqual(ui.js("return ['a','b','c'].map(arm=>document.querySelector('[data-output-id=condition-'+arm+'] .pa-dataset-origin').textContent)"), ['Imported','Derived','Derived'])
        ui.click('[data-entity=condition-b]')
        self.assertEqual(ui.js("return document.querySelector('.pa-heading .pa-dataset-handle').textContent"),'D0 · S1-B')
        self.assertEqual(ui.js("return [...document.querySelectorAll('.pa-research-overview [data-research-fact=tag] .pa-split-tag')].map(n=>n.textContent)"),['B','matched'])
        ui.nav('Models');ui.click('[data-research-task=condition-task]')
        self.assertEqual(ui.js("return [...document.querySelectorAll('[data-catalog-dataset]')].map(n=>n.textContent)"),
                         ['All',*[f'D0 · S1-{arm} · {arm} · matched' for arm in 'ABC']])
        self.assertEqual(ui.js("return document.querySelector('[data-output-id=policy-condition-a] [data-research-fact=dataset] dd').textContent"),'D0 · S1-A')
        ui.click('[data-entity=policy-condition-a]')
        self.assertEqual(ui.js("return document.querySelector('.pa-catalog-inputs button').textContent"),'Franka Panda · Square D0 · S1-A')
        self.assertEqual(ui.js("return [...document.querySelectorAll('.pa-catalog-inputs .pa-split-tag')].map(n=>n.textContent)"),['A','matched'])
        ui.nav('Experiments')
        self.assertEqual(ui.js("return [...document.querySelectorAll('[data-output-id=experiment-condition-c] [data-research-fact=dataset] .pa-split-tag')].map(n=>n.textContent)"),['C','matched'])

    def test_catalog_marks_imports_and_only_headlines_one_checkpoint(self):
        ui=self.ui;catalog=self.api.fixture['catalog']
        catalog['capabilities']={'reporting':True}
        task={'id':'square-task','revision':1,'label':'Square'}
        catalog['research_tasks']=[task]
        shared={'properties':{},'metrics':[],'relations':[],'artifacts':[]}
        dataset={**shared,'id':'imported-dataset','kind':'dataset','label':'Public demonstrations','task_refs':[task],
                 'reporting':{'activity':'dataset_import','contract_ref':{'id':'loom.report.dataset','revision':1},'reports':[]}}
        dataset['research_summary']={'schema':'loom-research-summary/v1','facts':[{'id':'bc_ready','section':'quality','label':'BC ready','status':'recorded','value':True}], 'inputs':[], 'sources':[]}
        produced={**dataset,'id':'produced-dataset','label':'Franka Panda · Square D0 · S1-tcp6 · Post-H1',
                  'loom_job':{'id':'post-h1-producer'},
                  'dataset_organization':{'task_ref':task,'path':[],'handle':'D0 · S1-tcp6 · Post-H1'}}
        explicit={**dataset,'id':'explicit-dataset','label':'Dataset with recorded origin',
                  'origin':{'type':'produced'}}
        evaluation={**shared,'id':'checkpoint-evaluation','kind':'experiment','label':'Matched resets',
                    'reporting':{'state':'validated','primary_outcome':{'label':'Pooled','numerator':23,'denominator':40},'reports':[],
                                 'contract_ref':{'id':'loom.report.checkpoint_evaluation','revision':1},
                                 'checkpoint_sweep':{'selected_step':None,'rule':None,'comparable':True,'best_steps':[10000],
                                                     'checkpoints':[{'step':5000,'valid':20,'executed':20,'successes':7},{'step':10000,'valid':20,'executed':20,'successes':16}]}}}
        tied={**evaluation,'id':'tied-evaluation','reporting':{**evaluation['reporting'],
            'checkpoint_sweep':{'selected_step':None,'comparable':True,'best_steps':[0,1000,3000,6000],
                               'checkpoints':[{'step':step,'valid':20,'executed':20,'successes':0} for step in [0,1000,3000,6000]]}}}
        catalog['entities'] += [dataset,produced,explicit,evaluation,tied];catalog['revision']='checkpoint-catalog'
        ui.js("parent.postMessage({type:'pai-catalog-refresh'},'*')");ui.wait("return document.querySelector('[data-sync-control]').textContent.includes('checkpoint-catalog')")
        ui.nav('Catalog');ui.wait("return !!document.querySelector('[data-output-id=imported-dataset]')")
        self.assertEqual(ui.js("return [...document.querySelectorAll('[data-output-id=imported-dataset] dt')].map(n=>n.textContent)"),['Episodes','Split','Tag'])
        self.assertTrue(ui.js("return !!document.querySelector('[data-research-task=square-task]')"))
        self.assertEqual(ui.js("""const row=document.querySelector('[data-output-id=produced-dataset]');
            return [[...row.querySelectorAll('.pa-dataset-handle')].map(node=>node.textContent),
                !!row.closest('.pa-dataset-subgroup'),!!row.querySelector('.pa-dataset-origin')];"""),
            [[produced['dataset_organization']['handle']],False,False])
        self.assertFalse(ui.js("return !!document.querySelector('[data-output-id=explicit-dataset] .pa-dataset-origin')"))
        ui.route('produced-dataset')
        ui.wait("return !!document.querySelector('.pa-heading .pa-dataset-handle')")
        self.assertEqual(ui.js("return [...document.querySelectorAll('.pa-heading .pa-dataset-handle')].map(node=>node.textContent)"),
                         [produced['dataset_organization']['handle']])
        self.assertFalse(ui.js("return !!document.querySelector('.pa-heading .pa-dataset-origin')"))
        ui.route('imported-dataset')
        ui.wait("return !!document.querySelector('.pa-heading .pa-dataset-origin')")
        self.assertFalse(ui.js("return !!document.querySelector('.pa-document-pane.is-active .pa-output-task')"))
        self.assertTrue(ui.js("""const badge=document.querySelector('.pa-heading .pa-dataset-origin'),a=getComputedStyle(badge),b=getComputedStyle(badge.parentElement);
            return a.textTransform==='uppercase'&&['fontFamily','fontWeight','fontSize','letterSpacing','color'].every(k=>a[k]===b[k])"""))
        ui.nav('Experiments');ui.wait("return !!document.querySelector('[data-output-id=checkpoint-evaluation] [data-research-fact=result]')")
        facts=ui.js("return [...document.querySelectorAll('[data-output-id=checkpoint-evaluation] .pa-scientific-facts > div')].map(n=>[n.firstElementChild.textContent,n.lastElementChild.textContent])")
        self.assertEqual(facts,[['Dataset','Missing'],['Policy','Missing'],['Result','16 / 20 (80%)'],['Checkpoint','step 10,000']])
        self.assertTrue(ui.js("const fields=[...document.querySelectorAll('[data-output-id=checkpoint-evaluation] dt')].map(n=>n.getBoundingClientRect());return fields.every((field,i)=>field.top===fields[0].top&&(!i||field.left>fields[i-1].left))"))
        ui.top();self.wd('/window/rect',{'width':500,'height':1000});ui.frame()
        self.assertTrue(ui.js("const row=document.querySelector('[data-output-id=checkpoint-evaluation]');return row.scrollWidth<=row.clientWidth+1"))
        ui.top();self.wd('/window/rect',{'width':1440,'height':1000});ui.frame()

        tied_score=ui.js("return document.querySelector('[data-output-id=tied-evaluation] .pa-scientific-facts').innerText")
        self.assertIn('Tied',tied_score)
        self.assertIn('0 / 20',tied_score)

        ui.route('checkpoint-evaluation');ui.wait("return !!document.querySelector('.pa-report-experiment .pa-report-overview .pa-output-section')")
        ui.click('[data-report-tab=results]')
        text=ui.js("return document.querySelector('[data-report-content]').innerText")
        for value in ['Checkpoint results','7 / 20','16 / 20','Best observed']:self.assertIn(value,text)
        self.assertNotIn('23 / 40',text)

        retired={'state':'discarded','reason':'Fixture archive'}
        catalog['entities'] += [{**row,'id':'retired-'+row['id'],'disposition':retired} for row in [dataset,evaluation,
            {**shared,'id':'policy-fixture','kind':'model','label':'Fixture policy','properties':{'model_role':'policy','architecture':'BC-RNN'}}]]
        catalog['revision']='checkpoint-catalog-retired'
        ui.js("parent.postMessage({type:'pai-catalog-refresh'},'*')")
        ui.wait("return document.querySelector('[data-sync-control]').textContent.includes('checkpoint-catalog-retired')")
        for page,identity in [('Datasets','imported-dataset'),('Models','policy-fixture'),('Experiments','checkpoint-evaluation')]:
            ui.nav(page)
            ui.click('[data-result-disposition-filter=current]')
            selector=f'[data-output-id=retired-{identity}]'
            self.assertFalse(ui.js("return !!document.querySelector(arguments[0])",selector))
            ui.click('[data-result-disposition-filter=discarded]')
            ui.wait("return !!document.querySelector(arguments[0])",selector)

    def test_catalog_task_index_follows_status_and_class(self):
        ui=self.ui;catalog=self.api.fixture['catalog']
        tasks=[{'id':name,'label':name,'revision':1} for name in ('current','discarded','reference','empty')]
        catalog.update(research_tasks=tasks,capabilities={'job_units':True,'reporting':True},revision='catalog-task-filters')
        for kind in ('dataset','model','experiment'):
            for task in tasks[:3]:
                name=task['id']
                catalog['entities'].append({'id':kind+'-'+name,'kind':kind,'label':kind+' '+name,'task_refs':[task],
                    'catalog_class':'reference' if name=='reference' else 'regular',
                    'properties':{'model_family':name,'model_role':'policy'} if kind=='model' else {},
                    'disposition':{'state':'discarded' if name=='discarded' else 'current'}})
        ui.js("parent.postMessage({type:'pai-catalog-refresh'},'*')")
        ui.wait("return document.querySelector('[data-sync-control]').textContent.includes('catalog-task-filters')")
        def options():
            return ui.js("return [...document.querySelectorAll('.pa-document-pane.is-active [data-research-task]')].map(e=>e.dataset.researchTask)")
        for tab in ('Datasets','Models','Experiments'):
            ui.nav(tab)
            ui.click('[data-result-disposition-filter=current]')
            self.assertEqual(options(),['','current'])
            ui.click('[data-research-task=current]')
            if tab=='Models':ui.click('[data-policy-family=current]')
            ui.click('[data-result-disposition-filter=discarded]')
            self.assertEqual(options(),['','discarded'])
            self.assertEqual(ui.js("return document.querySelector('[data-research-task][aria-pressed=true]').dataset.researchTask"),'')
            if tab=='Models':
                self.assertFalse(ui.js("return !!document.querySelector('[data-policy-family=current]')"))
                self.assertTrue(ui.js("return !!document.querySelector('[data-model-entry=model-discarded]')"))
            ui.click('[data-result-disposition-filter=current]')
            ui.click('[data-output-class=reference]')
            self.assertEqual(options(),['','current','reference'])
            ui.click('[data-output-class=regular]')
            self.assertEqual(options(),['','reference'])
            ui.click('[data-output-class=reference]')
            self.assertEqual(options(),[''])
            ui.click('[data-output-class=regular]')

    def test_legacy_metrics_stay_in_their_tab_and_long_definitions_fit(self):
        ui=self.ui
        metric={'id':'contact','label':'contact_impulse_'*30,'kind':'scalar','unit':'N s',
                'definition':{'predicate':'contact <threshold>'},'aggregation':{'weight':'per case'},
                'observations':[{'value':0,'dimensions':{'condition':'measured_case_'*40}}]}
        row={'id':'legacy-tab-metrics','kind':'run','label':'Legacy metric tabs',
             'properties':{},'metrics':[metric],'relations':[],'artifacts':[]}
        self.api.fixture['catalog']['entities'].append(row)
        self.api.fixture['catalog'].setdefault('capabilities',{})['reporting']=True
        self.api.fixture['catalog']['revision']='legacy-tab-metrics'
        ui.js("parent.postMessage({type:'pai-catalog-refresh'},'*')")
        ui.wait("return document.querySelector('[data-sync-control]').textContent.includes('legacy-tab-metrics')")
        ui.route(row['id'])
        self.assertFalse(ui.js("return !!document.querySelector('.pa-document-pane.is-active [data-output-metrics]')"))
        ui.click('[data-report-tab=results]')
        self.assertTrue(ui.js("return !!document.querySelector('[data-report-content] [data-output-metrics]')"))
        ui.click('[data-metric-view=table]')
        self.assertIn('contact <threshold>',ui.js("return document.querySelector('[data-output-metrics]').textContent"))
        self.assertNotIn('[object Object]',ui.js("return document.querySelector('[data-output-metrics]').textContent"))
        self.assertFalse(ui.js("return !!document.querySelector('[data-output-metrics] threshold')"))
        for width in (1440,500):
            ui.top();self.wd('/window/rect',{'width':width,'height':1000});ui.frame()
            self.assertTrue(ui.js("return [...document.querySelectorAll('.pa-pane-body')].every(p=>p.scrollWidth<=p.clientWidth+1)"))
            self.assertEqual(ui.js("return getComputedStyle(document.querySelector('[data-output-metrics] td:nth-child(3)')).whiteSpace"),'nowrap')
            if width==500:
                ui.js("document.querySelector('[data-output-metrics] .pa-table-wrap').scrollIntoView({block:'center'})")
                ui.wait("const w=document.querySelector('[data-output-metrics] .pa-table-wrap');return w.clientWidth>0&&w.scrollWidth>w.clientWidth")
        ui.click('[data-report-tab=overview]')
        self.assertFalse(ui.js("return !!document.querySelector('.pa-document-pane.is-active [data-output-metrics]')"))
        ui.click('[data-report-tab=results]')
        self.assertIn('0',ui.js("return document.querySelector('[data-output-metrics]').textContent"))

    def test_comparison_starts_with_a_model_that_has_an_evaluation(self):
        ui=self.ui
        rows=self.api.fixture['catalog']['entities']
        base=next(e for e in rows if e['id']=='fixture-model')
        unused=copy.deepcopy(base);unused.update(id='unused-first-model',label='A model without evaluation')
        base['label']='Z model with evaluation'
        rows.insert(0,unused)
        rows.append({'id':'default-evaluation','kind':'run','label':'Available evaluation','properties':{},
                     'relations':[{'kind':'evaluated_model','id':'fixture-model'}],
                     'metrics':[{'id':'score','label':'Score','kind':'scalar','observations':[{'value':0}]}],'artifacts':[]})
        self.api.fixture['catalog']['revision']='comparison-default'
        ui.js("parent.postMessage({type:'pai-catalog-refresh'},'*')")
        ui.wait("return document.querySelector('[data-sync-control]').textContent.includes('comparison-default')")
        ui.nav('Comparison')
        self.assertEqual(ui.js("return document.querySelector('[data-compare-model]').value"),'fixture-model')
        self.assertFalse(ui.js("return document.querySelector('[data-compare-add]').disabled"))
        self.assertTrue(ui.js("return document.querySelector('.pa-heading').getBoundingClientRect().top<document.querySelector('.pa-task-filter').getBoundingClientRect().top"))

    def test_queue_task_badges_are_readable_in_both_themes(self):
        job,record=native('task-contrast-job')
        job['task_refs']=[{'id':'task-contrast','revision':1,'label':'Grasp & Alignment'}]
        job['owner_profile']={'display_name':'Fixture Owner'}
        self.api.fixture['catalog']['entities']=[job]
        self.api.fixture['jobs']={job['id']:record}
        self.ui.top();self.wd('/refresh',{});self.ui.connect();self.ui.nav('Dashboard')
        self.ui.wait("return !!document.querySelector('.pa-queue-tasks .pa-task-label')")
        contrast="""
const a=document.querySelector('.pa-queue-tasks .pa-task-label'),s=getComputedStyle(a),ctx=document.createElement('canvas').getContext('2d');
let surface=a;while(getComputedStyle(surface).backgroundColor==='rgba(0, 0, 0, 0)'&&surface.parentElement)surface=surface.parentElement;
const rgb=color=>{ctx.clearRect(0,0,1,1);ctx.fillStyle=color;ctx.fillRect(0,0,1,1);return [...ctx.getImageData(0,0,1,1).data].slice(0,3).map(c=>{c/=255;return c<=.04045?c/12.92:((c+.055)/1.055)**2.4})};
const lum=c=>{const v=rgb(c);return v[0]*.2126+v[1]*.7152+v[2]*.0722};
const ratio=(a,b)=>(Math.max(lum(a),lum(b))+.05)/(Math.min(lum(a),lum(b))+.05);
return {text:ratio(s.color,getComputedStyle(surface).backgroundColor),background:s.backgroundColor,border:s.borderTopWidth,weight:s.fontWeight,label:a.textContent,href:a.getAttribute('href')};
"""
        measurements=[]
        for width in (1440,500):
            self.ui.top();self.wd('/window/rect',{'width':width,'height':1000});self.ui.frame()
            for theme in ('light','dark'):
                self.ui.click('[data-theme='+theme+']')
                result=self.ui.js(contrast)
                measurements.append({'width':width,'theme':theme,**result})
                self.assertGreaterEqual(result['text'],4.5,(width,theme,result))
                self.assertEqual(result['background'],'rgba(0, 0, 0, 0)')
                self.assertEqual(result['border'],'0px');self.assertEqual(result['weight'],'400')
                self.assertEqual(result['label'],'Grasp & Alignment');self.assertEqual(result['href'],'#/entities/task-contrast')
                self.assertTrue(self.ui.js("""
const task=document.querySelector('.pa-queue-tasks'),owner=task.nextElementSibling,
 title=task.parentElement.querySelector('[data-entity="task-contrast-job"]');
return task.textContent==='Task ·Grasp & Alignment'&&owner?.textContent==='Owner · Fixture Owner'
 &&title.getBoundingClientRect().bottom<task.getBoundingClientRect().top
 &&task.getBoundingClientRect().bottom<=owner.getBoundingClientRect().top
 &&parseFloat(getComputedStyle(task).marginTop)>=8;
"""))
                self.assertTrue(self.ui.js("return [...document.querySelectorAll('.pa-pane-body')].every(p=>p.scrollWidth<=p.clientWidth+1)"))
                self.ui.js("const a=document.querySelector('.pa-queue-tasks .pa-task-label');a.scrollIntoView({block:'center'});a.focus()")
                self.wd('/actions',{'actions':[{'type':'key','id':'task-focus-key','actions':[{'type':'keyDown','value':'\ue014'},{'type':'keyUp','value':'\ue014'}]}]})
                self.assertTrue(self.ui.js("const s=getComputedStyle(document.querySelector('.pa-queue-tasks .pa-task-label'));return s.outlineStyle==='solid'&&parseFloat(s.outlineWidth)>=2"))
                if folder:=os.environ.get('LOOM_TEST_SCREENSHOTS'):
                    output=Path(folder);output.mkdir(parents=True,exist_ok=True);self.ui.top();(output/f'task-badges-{theme}-{width}.png').write_bytes(base64.b64decode(self.wd('/screenshot')));self.ui.frame()
        if folder:=os.environ.get('LOOM_TEST_SCREENSHOTS'):
            (Path(folder)/'task-badge-contrast.json').write_text(__import__('json').dumps(measurements,indent=2))
        self.assertFalse(self.api.actions)

    def test_output_titles_and_legacy_metric_counts_are_text_not_markup(self):
        ui=self.ui
        label='<img src=x onerror="window.outputInjected=true"> & recorded'
        model=next(e for e in self.api.fixture['catalog']['entities'] if e['id']=='fixture-model')
        model['label']=label
        model['metrics']=[{'id':'literal','label':label,'kind':'scalar','observations':[]}]
        run={'id':'literal-run','kind':'run','label':'Literal evaluation','properties':{},'metrics':[],
             'relations':[{'kind':'evaluated_model','id':model['id']}],'artifacts':[],
             'stage_sequence':[{'label':'Recorded','numerator':label,'denominator':2,'ratio':.5}],
             'comparison':{'all':[{'id':'ratio','label':'Ratio','kind':'ratio','value':.5,'numerator':label,'denominator':2},
                                  {'id':'scalar','label':'Scalar','kind':'scalar','value':1,'sample_n':label,'cohort_n':2}]}}
        self.api.fixture['catalog']['entities'].append(run)
        issue={'id':'literal-issue','kind':'issue','label':'Literal issue','properties':{},
               'metrics':[{'id':'count','label':'Count','kind':'scalar','unit':'cases',
                           'observations':[{'value':1,'numerator':label,'denominator':2}]}],
               'relations':[],'artifacts':[]}
        self.api.fixture['catalog']['entities'].append(issue)
        self.api.fixture['catalog']['revision']='literal-output-fields'
        ui.js("parent.postMessage({type:'pai-catalog-refresh'},'*')")
        ui.wait("return document.querySelector('[data-sync-control]').textContent.includes('literal-output-fields')")
        ui.route(model['id'])
        self.assertEqual(ui.js("return document.querySelector('.pa-heading h1').textContent"),label)
        self.assertIn(label,ui.js("return document.querySelector('.pa-analysis-grid h2').textContent"))
        self.assertFalse(ui.js("return !!document.querySelector('#pa-content img')||!!window.outputInjected"))
        # Old imported numeric fields may be malformed. They remain inert text in
        # result cards, charts and Comparison instead of becoming DOM elements.
        ui.route(run['id'])
        for mode in ('table','graph'):
            ui.click('[data-result-view='+mode+']')
            self.assertIn(label,ui.js("return document.querySelector('.pa-result-flow').textContent"))
            self.assertFalse(ui.js("return !!document.querySelector('#pa-content img')||!!window.outputInjected"))
        ui.nav('Experiments');ui.nav('Comparison');ui.click('[data-compare-add]')
        ui.wait("return !!document.querySelector('[data-compare-remove=literal-run]')")
        self.assertEqual(ui.js("return document.querySelector('.cmp-table tbody').textContent.split(arguments[0]).length-1",label),2)
        self.assertFalse(ui.js("return !!document.querySelector('#pa-content img')||!!window.outputInjected"))
        ui.route(issue['id'])
        self.assertIn(label,ui.js("return document.querySelector('.pa-metric-grid').textContent"))
        self.assertFalse(ui.js("return !!document.querySelector('#pa-content img')||!!window.outputInjected"))

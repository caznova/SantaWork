"""Interactions with the archive in isolation: real shell widgets, deferred network I/O."""
import shutil

import pytest

from test_dashboard_v2_phase2_ui import run_js

pytestmark = pytest.mark.skipif(not shutil.which('node'), reason='node unavailable')

ARCHIVE = r"""
const calls=[], dates=['2026-11-20','2026-10-31'];
const task={id:'dep',title:'Build',status:'running',model:'m1',cli:'pi',effort:'high',
 worktreeExists:true,hasUncommittedChanges:true,worktreePath:'/src/r & d/one#two'};
const pipe={pipelineId:'p1',name:'Nightly',status:'running',tasks:[task,{id:'b',title:'Review',
 status:'pending',depends_on:['dep'],logExists:false}],launch_harness:'pi',repoRoot:'/src/example',createdAt:dates[0]+'T12:00:00'};
const rows=Array.from({length:25},(_,i)=>({...pipe,pipelineId:'p'+(i+1),status:i===0?'running':'completed'}));
const archive=(query)=>{
 const date=query.date==='latest'?dates[0]:query.date;
 const total=date===dates[0]?25:date===dates[1]?1:26;
 return {date,total_all:26,days:[{date:dates[0],total:25,matching:25,running:1,completed:24},
 {date:dates[1],total:1,matching:1,failed:1}],status_counts:{all:total,running:1,completed:24,failed:0},
 pagination:{page:query.page,total},pipelines:[...rows,{...pipe,pipelineId:'other'}].slice((query.page-1)*query.limit,Math.min(total,query.page*query.limit))};
};
V2.api.get=async(path,q)=>{assert.equal(path,'/api/swarm/pipelines');calls.push({...q});return archive(q);};
const byKey=k=>root.querySelectorAll('[data-focus-key]').find(b=>b.dataset.focusKey===k);
const act=async b=>{assert.ok(b);assert.ok(!b.disabled);click(b);await tick();};
const day=d=>root.querySelectorAll('.pl-cal-day').find(b=>b.dataset.date===d);
const mount=async()=>{spec.mount(root,ctx);await tick();};
"""


def test_registration_and_nav_meta():
    run_js('pipelines', r"""
    assert.equal(spec.id,'pipelines');assert.equal(spec.title,'Pipelines');assert.equal(spec.group,'Work');assert.equal(spec.keys,'h');
    for(const [d,meta] of [[{running_count:2,total_all:5},{text:'2',state:'running'}],[{total_all:5},{text:'5'}],[{},{}]]) {
      V2.api.get=async(path,q)=>{assert.equal(path,'/api/swarm/pipelines');assert.equal(q.limit,1);assert.equal(q.tz_offset,-new Date().getTimezoneOffset());return d;};
      assert.deepEqual(await spec.navMeta(),meta);
    }
    V2.api.get=async()=>{throw Error('offline');};assert.deepEqual(await spec.navMeta(),{});
    """)


def test_calendar_waves_deep_link_and_poll_focus():
    run_js('pipelines', ARCHIVE + r"""
    ctx.params.pipe='p3';await mount();assert.equal(calls[0].date,'latest');assert.equal(calls[0].tz_offset,-new Date().getTimezoneOffset());
    const selected=day(dates[0]);assert.equal(selected.getAttribute('aria-current'),'date');assert.match(selected.textContent,/◐ 25/);
    assert.match(selected.getAttribute('aria-label'),/25 pipelines \(1 running, 24 completed\)/);
    assert.ok(day('2026-11-01').disabled);assert.ok(day('2026-11-01').hasAttribute('disabled'));
    const cards=()=>root.querySelectorAll('.pl-pipe-card');assert.ok(cards()[0].open);assert.ok(!cards()[1].open);assert.ok(cards()[2].open);
    assert.match(cards()[0].textContent,/Wave 1 · 1 task.*Wave 2 · 1 task.*← dep/);
    assert.ok(cards()[0].querySelectorAll('.pl-history-task button')[1].disabled);
    cards()[0].open=false;cards()[0].dispatchEvent({type:'toggle'});byKey('pipe:p1').focus();
    await polls[0]();assert.equal(cards()[0].open,false);assert.equal(document.activeElement,byKey('pipe:p1'));spec.unmount();
    """)


def test_day_navigation_and_mobile_disclosure():
    run_js('pipelines', ARCHIVE + r"""
    await mount();const jump=async(b,date)=>{await act(b);assert.equal(ctx.params.date,date);assert.equal(calls.at(-1).date,date);assert.equal(calls.at(-1).page,1);};
    await act(button(root,'Calendar'));assert.equal(button(root,'Calendar').getAttribute('aria-expanded'),'true');
    assert.ok(button(root,'Newer day →').disabled);await jump(button(root,'← Older day'),dates[1]);
    assert.match(root.querySelector('.pl-cal-panel').textContent,/October 2026/);assert.ok(button(root,'← Older day').disabled);
    await jump(button(root,'Newer day →'),dates[0]);await act(button(root,'←'));await jump(day(dates[1]),dates[1]);
    await jump(byKey('all-days'),'all');assert.equal(byKey('all-days').getAttribute('aria-pressed'),'true');spec.unmount();
    """)


def test_page_range_size_persistence_and_numbered_pages():
    run_js('pipelines', ARCHIVE + r"""
    await mount();const footer=()=>root.querySelector('.pl-pager');
    assert.match(footer().textContent,/Showing 1–15 of 25 pipelines/);assert.ok(button(footer(),'Previous').disabled);
    await act(button(footer(),'Next'));assert.equal(calls.at(-1).page,2);assert.match(footer().textContent,/Showing 16–25 of 25/);
    assert.ok(button(footer(),'Next').disabled);await act(button(footer(),'Previous'));assert.equal(calls.at(-1).page,1);
    const size=root.querySelector('select');size.value='10';size.dispatchEvent({type:'change'});await tick();
    assert.equal(calls.at(-1).limit,10);assert.equal(ctx.params.page,1);assert.equal(localStorage.getItem('santa.v2.pipelines.limit'),'10');
    await act(button(footer(),'3'));assert.equal(ctx.params.page,3);assert.match(footer().textContent,/Showing 21–25 of 25/);
    assert.equal(button(footer(),'3').getAttribute('aria-current'),'page');spec.unmount();root.textContent='';ctx.params={};await mount();assert.equal(calls.at(-1).limit,10);spec.unmount();
    """)


def test_legacy_filter_search_empty_other_days_and_cleanup():
    run_js('pipelines', ARCHIVE + r"""
    V2.api.get=async(path,q)=>{calls.push(q);return {pipelines:[...rows,{...pipe,name:'Weekend',status:'failed',createdAt:dates[1]+'T12:00:00'}]};};
    await mount();assert.equal(root.querySelectorAll('.pl-pipe-card').length,15);
    await act(byKey('status:failed'));assert.equal(calls.at(-1).status,'failed');assert.match(root.querySelector('.v2-empty').textContent,/Failed.*2026-11-20.*1 run on other days/);
    await act(button(root,'Show all days'));assert.match(root.querySelector('.pl-list').textContent,/Weekend/);
    await act(byKey('status:completed'));assert.equal(calls.at(-1).status,'completed');await act(byKey('status:all'));assert.equal(ctx.params.status,'all');
    const search=ids.get('page-search'),wait=()=>new Promise(done=>setTimeout(done,280));
    search.value='Week';search.dispatchEvent({type:'input'});search.value='Weekend';search.dispatchEvent({type:'input'});
    const before=calls.length;await wait();assert.equal(calls.length,before+1);assert.equal(calls.at(-1).q,'Weekend');assert.equal(ctx.params.page,1);
    assert.match(root.querySelector('.v2-chip').textContent,/Weekend/);await act(root.querySelector('.v2-chip-x'));assert.equal(search.value,'');
    spec.unmount();const after=calls.length;search.dispatchEvent({type:'input'});await wait();assert.equal(calls.length,after);
    """)


def test_task_log_route_filters_diff_and_late_poll_after_unmount():
    run_js('pipelines', ARCHIVE + r"""
    let logCalls=0;const late=deferred();
    V2.api.get=async(path,q)=>{if(path.endsWith('pipelines')) return archive(q);
      assert.equal(path,'/api/swarm/task_log');assert.deepEqual(q,{pipeline_id:'p1',task_id:'dep',limit:800});logCalls++;
      return logCalls===1?{available:true,meta:{attempts:[{cli:'pi',outcome:'relay'}],finalResult:'Done'},entries:[{kind:'thinking',text:'plan'},
        {kind:'tool_call',tool:'read',input:{path:'one'}},{kind:'stderr',text:'oops'},{kind:'text',text:'ready'}],raw_tail:['runner trace']}:late.promise;};
    // The Diff tab is gone. `task` qualifies for a diff link (uncommitted changes in an existing worktree),
    // yet neither the card nor the log drawer may render one: no diff:* focus key, no anchor at all.
    await mount();const diffLinks=host=>host.querySelectorAll('a').filter(a=>/diff/i.test(a.textContent+(a.getAttribute('href')||'')));
    assert.deepEqual(root.querySelector('.pl-history-task').children[1].children.map(b=>b.textContent),['Full log']);
    assert.equal(byKey('diff:p1:dep'),undefined);assert.deepEqual(diffLinks(root),[]);assert.doesNotMatch(root.textContent,/diff/i);
    await act(byKey('log:p1:dep'));assert.equal(logCalls,1);const drawer=overlays.querySelector('.pl-wide-drawer');
    assert.match(drawer.textContent,/Worker routing.*Pi.*CLI: pi.*m1.*high.*Attempt & relay history.*relay.*Final result.*Done/);
    assert.deepEqual(diffLinks(drawer),[]);assert.doesNotMatch(drawer.textContent,/diff/i);assert.ok(button(drawer,'Thinking (1)'));
    await act(button(drawer,'Tools (1)'));const lines=()=>drawer.querySelector('.pl-stream');assert.match(lines().textContent,/read/);assert.doesNotMatch(lines().textContent,/oops/);
    await act(button(drawer,'Expand all'));assert.ok(lines().querySelector('details').open);await act(button(drawer,'Raw .log (1)'));assert.match(lines().textContent,/1runner trace/);
    const filter=drawer.querySelector('input');filter.value='absent';filter.dispatchEvent({type:'input'});assert.match(lines().textContent,/No lines match/);
    const pending=polls[0]();await tick();assert.equal(logCalls,2);spec.unmount();late.resolve({meta:{finalResult:'late data'}});await pending;
    assert.equal(overlays.children.length,0);assert.doesNotMatch(drawer.textContent,/late data/);
    """)


def test_request_order_stale_retry_and_initial_empty():
    run_js('pipelines', ARCHIVE + r"""
    let fresh=[];ctx.setFreshness=(...args)=>fresh.push(args);V2.api.get=async()=>{throw Error('not connected');};await mount();
    assert.match(root.querySelector('.v2-error').textContent,/not connected/);V2.api.get=async()=>({pipelines:[]});await act(button(root,'Retry'));
    await act(button(root,'Open Swarm'));assert.equal(location.hash,'#/swarm');
    const first=deferred(),second=deferred();let n=0;V2.api.get=()=>++n===1?first.promise:second.promise;
    click(byKey('status:failed'));click(byKey('status:completed'));second.resolve({pipelines:[rows[1]]});await tick();
    first.reject(Error('superseded'));await tick();assert.match(root.querySelector('.pl-list').textContent,/Nightly/);assert.equal(fresh.at(-1).length,1);
    V2.api.get=async()=>{throw Error('offline');};const ts=fresh.at(-1)[0];await assert.rejects(polls[0](),/offline/);
    assert.deepEqual(fresh.at(-1),[ts,{stale:true}]);assert.match(root.querySelector('.pl-list').textContent,/Nightly/);
    const late=deferred();V2.api.get=()=>late.promise;const pending=polls[0]();spec.unmount();root.textContent='next route';late.resolve({pipelines:[]});await pending;assert.equal(root.textContent,'next route');
    """)


def test_calendar_displays_30_days_across_months():
    run_js('pipelines', ARCHIVE + r"""
    const start=new Date('2026-11-07T12:00:00Z');
    const allDates=Array.from({length:30},(_,i)=>{const d=new Date(start.getTime()+i*86400000);return d.toISOString().slice(0,10);}).reverse();
    const allDays=allDates.map(date=>({date,total:1,completed:1,matching:1}));
    V2.api.get=async(path,q)=>{
      const chosen=q.date==='latest'?allDates[0]:q.date;
      return {days:allDays,date:chosen,total_all:30,status_counts:{all:1,completed:1},pagination:{page:1,total:1},
        pipelines:[{...pipe,pipelineId:'pipe_'+chosen,name:'Run '+chosen,day:chosen,createdAt:chosen+'T12:00:00Z'}]};
    };
    await mount();
    assert.equal(root.querySelectorAll('.pl-recent-item').length,30);
    assert.equal(byKey('day:2026-12-06').disabled,false);
    assert.equal(byKey('day:2026-12-01').disabled,false);
    assert.equal(byKey('day:2026-11-07'),undefined);
    click(button(root,'←'));
    assert.equal(byKey('day:2026-11-30').disabled,false);
    assert.equal(byKey('day:2026-11-07').disabled,false);
    assert.equal(byKey('day:2026-11-06').disabled,true);
    await act(byKey('day:2026-11-07'));
    assert.equal(ctx.params.date,'2026-11-07');
    assert.match(root.querySelector('.pl-list').textContent,/Run 2026-11-07/);
    spec.unmount();
    """)

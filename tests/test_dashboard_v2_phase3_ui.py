"""Exercise Phase 3 tab interactions with the real dashboard shell and mocked APIs."""
from pathlib import Path

from test_dashboard_v2_phase2_ui import pytestmark, run_js


def test_swarm_shows_live_dependencies_and_links_to_pipeline_history():
    setup = Path(__file__).with_name('dashboard_v2_swarm_harness.js').read_text().split('async function run()', 1)[0]
    run_js('swarm', r'''
    boss.children[0].depends_on = ['old'];
    spec.mount(root, ctx); await new Promise(r => setTimeout(r, 30));
    await ctx.tick();
    assert.ok(root.querySelectorAll('.sw-meta-chip').some(c => c.textContent === 'deps: old'));
    assert.equal(root.querySelector('.sw-history-section'), null);
    assert.ok(!requests.some(u => u.pathname === '/api/swarm/pipelines'));
    assert.ok(ctx.actions.querySelectorAll('a').some(a =>
      a.getAttribute('href') === '#/pipelines' && a.textContent === 'Pipeline history'));
    spec.unmount();
    ''', setup)


def test_codeindex_purge_preview_confirmation_and_scope():
    run_js('codeindex', r'''
    const posts = [], reads = []; let stale = 0, confirmed = false, refused = false;
    const p = { project_id: 'proj', worktree_id: 'wt' };
    V2.api.get = async (path,q) => { reads.push(q); return { projects: [p] }; };
    V2.api.post = async (path, body) => { assert.equal(path, '/api/svc/codeindex/purge_stale'); posts.push(body);
      return { projects: [{collection: 'col', status: refused ? 'refused' : 'dry_run', stale: {old: stale}}], total_stale_points: stale, total_deleted_points: stale }; };
    ctx.confirm = async o => { assert.equal(o.danger, true); assert.match(o.body, /12.*col/); return confirmed; };
    spec.mount(root,ctx); await polls[0]();
    const purge = async parent => { click(button(parent,'Purge stale')); await tick(); };
    await purge(ctx.actions); assert.equal(toasts.pop(), 'No stale generations to purge');
    refused = true; await purge(ctx.actions); assert.match(toasts.pop(), /refused/i);
    refused = false; stale = 12; await purge(ctx.actions); assert.deepEqual(posts.pop(), {dry_run:true});
    click(button(root,'Details')); confirmed = true; await purge(overlays);
    assert.deepEqual(posts.slice(-2), [{dry_run:true,...p},{dry_run:false,...p}]);
    assert.match(toasts.pop(), /Deleted 12/); assert.ok(reads.some(q => q?.fresh === '1')); spec.unmount();
    ''')


def test_roots_strip_includes_missing_folders():
    run_js('skills', r'''
    V2.api.get = async () => ({ local: { roots_summary: ['claude','antigravity','codex','pi','zcode','own','learned'].map((root,i) =>
      ({root,exists:i>0,skills_count:i,path:'/skills/'+root})) } });
    spec.mount(root,ctx); await polls[0]();
    assert.match(root.querySelector('.sk-roots').textContent, /Claude: 0 \(missing\).*Antigravity: 1.*Codex: 2.*Pi: 3.*ZCode: 4.*Own: 5.*Learned: 6/);
    spec.unmount();
    ''')


def test_skill_detail_preview_and_late_response():
    run_js('skills', r'''
    ctx.params.view = 'inventory'; let response;
    V2.api.get = async (path,q) => { if (path.endsWith('/detail')) {assert.deepEqual(q,{id:'sample'}); return response.promise;}
      return {skills:[{id:'sample',local_status:'synced'}]}; };
    spec.mount(root,ctx); await polls[0](); response = deferred(); click(button(root,'Details'));
    response.resolve({local_found:true,path:'/s/SKILL.md', companions:['guide.md'], content:'<raw>',truncated:true}); await tick();
    assert.equal(overlays.querySelector('.sk-preview').textContent, '<raw>');
    assert.match(overlays.textContent,/Copy path/); assert.match(overlays.textContent,/guide.md.*truncated/s);
    response = deferred(); click(button(root,'Details')); spec.unmount(); response.resolve({local_found:true,content:'late'}); await tick();
    assert.doesNotMatch(overlays.textContent,/late/);
    ''')


def test_provenance_summary_and_raw_fallback():
    run_js('knowledge', r'''
    ctx.params.id = 'p'; V2.api.get = async () => ({queue:[{proposal_id:'p', text:'Review me', attestation_summary:{kind:'hook_attested',actor_effective:'model',actor_claimed:'human',run_id:'run-a'},checks:{verified:true}},
      {proposal_id:'q',attestation:'human_typed'},{proposal_id:'r'}]});
    spec.mount(root,ctx); await polls[0]();
    for (const label of ['hook-attested','human-typed','unattested']) assert.ok(root.textContent.includes(label));
    assert.match(overlays.textContent,/Provenance & Attestation.*claimed human → effective model.*run-a.*verified.*Approve proposal/s);
    spec.unmount();
    ''')


def test_overview_only_waits_on_unfinished_dependencies():
    run_js('overview', r'''
    const statuses = ['running','completed','running','waiting','skipped','cancelled','handed_off'];
    const tasks = statuses.map((status,i) => ({kind:'swarm',id:'id'+i,title:'task'+i,status,pipeline_id:'pipe'}));
    tasks[3].dependsOn = ['id0','id1'];
    V2.api.get = async path => path === '/api/hierarchy' ? { projects:[{name:'repo',orphans:tasks}] } : {};
    spec.mount(root,ctx); await polls[0]();
    assert.match(root.textContent,/Waiting on task0/); assert.doesNotMatch(root.textContent,/Waiting on task0,/);
    for (const label of ['skipped','cancelled','handed off']) assert.ok(root.textContent.includes(label));
    spec.unmount();
    ''')

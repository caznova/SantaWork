'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const {execFile, execFileSync} = require('node:child_process');
const http = require('node:http');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const {setTimeout: sleep} = require('node:timers/promises');
const plugin = path.resolve(__dirname, '..'), repo = path.resolve(plugin, '../..');
const cli = '/Applications/ZCode.app/Contents/Resources/glm/zcode.cjs';
const events = ['SessionStart', 'UserPromptSubmit', 'PreToolUse', 'PostToolUse', 'Stop', 'SessionEnd', 'SubagentStop'];
function put(file, text) { fs.mkdirSync(path.dirname(file), {recursive:true}); fs.writeFileSync(file, text); }
function sandbox(t) {
  const home = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'santa-zcode-')));
  t.after(() => fs.rmSync(home, {recursive:true, force:true}));
  return {HOME:home, TMPDIR:home, PATH:process.env.PATH, ZCODE_HOME:path.join(home,'.zcode')};
}
async function eventually(predicate, label) {
  const limit = Date.now()+5000;
  do { if (predicate()) return; await sleep(30); } while (Date.now()<limit);
  assert.fail(`Timed out waiting for ${label}`);
}
const lines = p => fs.existsSync(p) ? fs.readFileSync(p,'utf8').trim().split('\n').filter(Boolean) : [];
test('skill sources come from santa.profile.json, with a literal legacy fallback', t => {
  const profile = JSON.parse(fs.readFileSync(path.join(plugin, 'santa.profile.json'), 'utf8'));
  const registry = JSON.parse(fs.readFileSync(path.join(repo, 'templates/harnesses.json'), 'utf8'));
  assert.equal(profile.harness, 'zcode');
  assert.deepEqual(profile.skillRoots, registry.harnesses.zcode.runtime.skillRoots);
  const runtime = require(path.join(repo, 'mods/claude-mod/dist/harness/harnessRuntime.js'));
  const { buildSkillSources } = require('../hooks/adapter.cjs');
  const savedSources = process.env.SANTACLAUDE_SKILL_SOURCES;
  t.after(() => { if (savedSources === undefined) delete process.env.SANTACLAUDE_SKILL_SOURCES; else process.env.SANTACLAUDE_SKILL_SOURCES = savedSources; });
  const home = process.env.HOME || os.homedir();
  process.env.SANTACLAUDE_SKILL_SOURCES = '/extra/skills';
  // Registry roots (santa.profile.json, unexpanded) are expanded and passed first, env extras appended.
  assert.deepEqual(buildSkillSources(runtime).split(':'), [
    path.join(home, '.zcode', 'skills'), path.join(home, '.zcode', 'cli', 'skills'),
    path.join(home, '.agents', 'skills'), '/extra/skills']);
  // An older Core runtime without modSkillRoots keeps working via the literal list.
  assert.deepEqual(buildSkillSources({ buildSkillSources: extra => extra.join(':') }).split(':'),
    [path.join(home, '.zcode', 'skills'), path.join(home, '.zcode', 'cli', 'skills')]);
});
test('native manifests, hook commands, and zero SSOT drift', t => {
  const env = sandbox(t);
  const manifest = require('../.zcode-plugin/plugin.json');
  assert.equal(manifest.name,'santaclaude'); assert.equal(manifest.version,'1.3.51');
  assert.equal(manifest.description_i18n.en,manifest.description);
  const market = require('../.claude-plugin/marketplace.json');
  assert.equal(market.name,'santaclaude-zcode'); assert.equal(market.plugins[0].source,'./');
  assert.equal(market.plugins[0].version,manifest.version);
  const {hooks} = require('../hooks/hooks.json');
  assert.deepEqual(Object.keys(hooks).sort(),[...events].sort());
  for (const event of events) {
    const [entry] = hooks[event];
    if (event.endsWith('ToolUse')) assert.equal(entry.matcher,'');
    assert.equal(entry.hooks[0].type,'command');
    assert.equal(entry.hooks[0].command,`node "\${ZCODE_PLUGIN_ROOT}/hooks/adapter.cjs" ${event}`);
  }
  execFileSync(process.execPath,['scripts/render-harness.cjs','--harness','zcode','--out','mods/zcode-mod','--check'],{env,cwd:repo});
});
test('native CLI validates, installs twice, and reports which hooks it can dispatch', {skip:!fs.existsSync(cli)}, t => {
  const env = sandbox(t);
  env.ZCODE_STORAGE_DIR = env.ZCODE_HOME;
  const zcli = (...args) => execFileSync(process.execPath,[cli,'plugins',...args],{env,encoding:'utf8'});
  assert.match(zcli('validate',plugin),/Plugin manifest is valid/i);
  // Manifest validation alone accepts even malformed hooks.json; inspect the loaded cache.
  for (let n=0; n<2; n++) execFileSync(path.join(plugin,'scripts/install-plugin.sh'),[],{env});
  const entry = JSON.parse(zcli('list','--json')).find(p=>p.id==='santaclaude@santaclaude-zcode');
  assert.equal(entry.enabled,true); assert.equal(entry.skillCount,14);
  const runnable = entry.hookDetails.filter(h=>h.runnable).map(h=>h.event);
  for (const event of events) {
    if (runnable.includes(event)) continue;
    assert.ok(['SessionEnd','SubagentStop'].includes(event) && entry.diagnostics.some(d=>
      d.code==='plugin_hook_unsupported_event' && d.message.endsWith(': '+event)), `Missing hook: ${event}`);
  }
  assert.ok(!entry.diagnostics.some(d=>d.severity==='error'));
});
test('installer preserves surrounding instructions and installs all 14 skills idempotently', t => {
  const env = {...sandbox(t), SANTA_SKIP_CLI_INSTALL:'1'};
  const target = path.join(env.ZCODE_HOME,'AGENTS.md');
  const start = '<!-- SANTACLAUDE:START -->', end = '<!-- SANTACLAUDE:END -->';
  put(target,`my preface\n${start}\nobsolete rule\n${end}\nmy suffix\n`);
  const run = () => execFileSync('bash',[path.join(plugin,'scripts/install-plugin.sh')],{env});
  run(); const once = fs.readFileSync(target,'utf8'); run();
  assert.equal(fs.readFileSync(target,'utf8'),once); assert.match(once,/^my preface\n/); assert.match(once,/my suffix\n$/);
  assert.ok(!once.includes('obsolete rule')); assert.equal(once.split(start).length,2); assert.equal(once.split(end).length,2);
  assert.equal(fs.readFileSync(path.join(env.ZCODE_HOME,'santawork-root'),'utf8').trim(),fs.realpathSync(repo));
  const installed = fs.readdirSync(path.join(env.ZCODE_HOME,'skills')); assert.equal(installed.length,14);
  for (const id of installed) assert.equal(fs.realpathSync(path.join(env.ZCODE_HOME,'skills',id)),fs.realpathSync(path.join(plugin,'skills',id)));
});
test('real Core lifecycle with disposable homes, compiled output, and loopback services', async t => {
  const env = sandbox(t), home = env.HOME, fixture = path.join(home,'runtime'), mod = path.join(fixture,'mods/claude-mod');
  // Compile THIS worktree, not an unrelated checkout; never write into Core or its config.
  fs.mkdirSync(mod,{recursive:true});
  fs.symlinkSync(path.join(repo,'templates'),path.join(fixture,'templates'));
  execFileSync(process.execPath,[path.join(repo,'mods/claude-mod/node_modules/typescript/bin/tsc'),'-p',path.join(repo,'mods/claude-mod/tsconfig.json'),'--outDir',path.join(mod,'dist')],{env,cwd:repo});
  fs.symlinkSync(path.join(repo,'mods/claude-mod/hooks'),path.join(mod,'hooks'));
  fs.symlinkSync(path.join(repo,'mods/claude-mod/node_modules'),path.join(mod,'node_modules'));
  put(path.join(fixture,'config/santawork.json'),fs.readFileSync(path.join(repo,'config/santawork-example.json')));
  const project = path.join(home,'projects','AlphaApp'), sid = 'sess_zcode012345', santa = path.join(home,'.santawork');
  fs.mkdirSync(project,{recursive:true}); execFileSync('git',['init','-q',project],{env});
  const bus = path.join(santa,'agent-bus'), spool = () => lines(path.join(bus,'spool.jsonl')).map(x=>JSON.parse(x));
  put(path.join(bus,'client.json'),'{"enabled":true}'); put(path.join(santa,'worker-memory.token'),'isolated-token');
  const skill = (base,id) => put(path.join(env.ZCODE_HOME,base,id,'SKILL.md'),`---\nname: ${id}\ndescription: Isolated verification skill for lifecycle discovery.\n---\n# ${id}\n`);
  skill('skills','zcode-demo');
  const shim = path.join(home,'record'), log = path.join(home,'invocations');
  put(shim,`#!/bin/sh\nprintf '%s\\n' "$*" >> "$HOME/invocations"\n`); fs.chmodSync(shim,0o755);
  const dashboard = path.join(home,'dashboard.py'), watcher = path.join(home,'watcher.py'); put(watcher,''); put(dashboard,'');
  let cold = true, hold = false; const pending = [], calls = [], learned = [];
  const server = http.createServer(async (req,res) => {
    let raw=''; for await (const chunk of req) raw+=chunk;
    const body = raw ? JSON.parse(raw) : {}; calls.push({url:req.url,body});
    let result={ok:true};
    if(req.url==='/api/agent-end') { res.writeHead(404); res.end(); return; }
    if(req.url==='/api/status' && cold) res.statusCode=503;
    if(req.url==='/api/session/register') result={ok:true,n:3,session_id:body.session_id};
    if(req.url==='/api/central/skill-resolver/rpc') {
      if(body.action==='inventory_get') result={skills:learned.map(id=>({id}))};
      if(body.action==='learn_skill') { learned.push(body.payload.skill_id); result={status:'ok'}; }
      if(body.action==='resolve') result={shortlist:[]};
    }
    if(req.url==='/api/central/worker-memory/v1/knowledge/proposals') result={proposals:[{proposal_key:'test',decision:{action:'auto_approve'}}]};
    if(req.url==='/api/central/worker-memory/v1/santa/recall') result={results:[]};
    if(req.url==='/api/events' && hold) {pending.push(res); return;}
    res.setHeader('content-type','application/json'); res.end(JSON.stringify(result));
  });
  await new Promise((ok,no)=>server.once('error',no).listen(0,'127.0.0.1',ok));
  t.after(()=>{server.closeAllConnections(); server.close();});
  const port = String(server.address().port), plans = path.join(home,'my plans');
  Object.assign(env,{SANTACLAUDE_ROOT:fixture,ZCODE_PROJECT_DIR:project,ZCODE_SESSION_ID:sid,
    SANTAWORK_SCAN_HARNESS_SKILLS:'1',
    SANTAWORK_PORT:port,SANTA_DASHBOARD_SCRIPT:dashboard,
    SANTA_WATCHER_SCRIPT:watcher,SANTA_PYTHON_BIN:shim,SANTA_OSASCRIPT_BIN:shim});
  const hook = (event,input={},extra={})=>new Promise((ok,no)=>{
    const child=execFile(process.execPath,[path.join(plugin,'hooks/adapter.cjs'),event],{env:{...env,...extra},cwd:project,timeout:10000},(err,out,stderr)=>{
      if(err) return no(new Error(`${event}: ${err.message}: ${stderr}`));
      try {ok(JSON.parse(out));} catch(e) {no(new Error(`${event}: ${e.message}: ${out} ${stderr}`));}
    }); child.stdin.end(JSON.stringify(input));
  });
  const seen = (url,pred) => calls.some(c=>c.url===url && pred(c.body));
  const worker = {SANTA_SWARM:'1',SANTA_PARENT_SESSION:sid,SANTA_TASK_ID:'task42'};
  await t.test('cold SessionStart wakes Dashboard and watcher, syncs skill, registers boss only',async()=>{
    const output = (await hook('SessionStart')).hookSpecificOutput;
    assert.equal(output.hookEventName,'SessionStart'); assert.equal(typeof output.additionalContext,'string');
    await eventually(()=>lines(log).some(x=>x.includes(watcher)) && lines(log).some(x=>x.includes(dashboard)),'cold start helpers');
    await eventually(()=>learned.includes('zcode-demo'),'user skill learned'); cold=false;
    const idleOut = await hook('SessionStart');
    assert.deepEqual(idleOut, {});
    assert.ok(seen('/api/session/register',b=>b.session_id===sid));
    const watched = lines(log).filter(x=>x.includes(watcher)).length;
    await hook('SessionStart',{session_id:'sess_worker'},worker);
    assert.equal(lines(log).filter(x=>x.includes(watcher)).length,watched); assert.ok(!seen('/api/session/register',b=>b.session_id==='sess_worker'));
  });
  await t.test('prompt binds ZCode session, claims mail, spools, and injects first-turn paths exactly once',async()=>{
    const file = path.join(bus,'deliver',sid+'.json'); put(file,JSON.stringify({v:1,session_id:sid,items:[{id:'mail1',text:'Isolated test delivery'}]}));
    const prompt = () => hook('UserPromptSubmit',{prompt:'Inspect the deployment plan'}, {SANTACLAUDE_PLANS_DIR:plans});
    const {hookEventName,additionalContext}=(await prompt()).hookSpecificOutput;
    assert.equal(hookEventName,'UserPromptSubmit'); assert.match(additionalContext,/Isolated test delivery/); assert.ok(!fs.existsSync(file));
    assert.match(additionalContext,/apply only the JIT skill injected in this turn \(if any\) and bundled SantaClaude plugin skills \(santa-\*\)/);
    assert.match(additionalContext, /SantaClaude Smart Boss Mode.*in this bound project/);
    assert.ok(additionalContext.includes(plans) && additionalContext.includes(path.join(mod,'dist/index.js')));
    assert.doesNotMatch(additionalContext, /SantaClaude Project Paths:/);
    assert.ok(fs.statSync(plans).isDirectory()); assert.ok(fs.existsSync(path.join(santa,'sessions',`${require('../../claude-mod/dist/harness/harnessRuntime').sessionKey('first-turn', 'zcode', sid)}.seen`)));
    assert.doesNotMatch((await prompt()).hookSpecificOutput?.additionalContext||'',/Project Paths:/);
    assert.ok(spool().some(x=>x.session_id===sid && x.hook_event_name==='UserPromptSubmit'));
  });
  await t.test('human remember aliases attest without heavy enrichment',async()=>{
    for(const cmd of ['/santa-remember','/santaclaude:remember','/remember']) {
      const before=calls.length;
      await hook('UserPromptSubmit',{prompt:`${cmd} a fixture fact`});
      await eventually(()=>calls.slice(before).some(c=>c.url==='/api/central/worker-memory/v1/knowledge/attestations' && c.body.actor_kind==='boss_human' && c.body.session_id===sid),'human attestation');
      assert.ok(!calls.slice(before).some(c=>c.url==='/api/central/skill-resolver/rpc' && c.body.action==='resolve'));
    }
  });
  const pre=(tool,input={},extra={},data={})=>hook('PreToolUse',{tool_name:tool,tool_input:input,...data},extra);
  await t.test('PreToolUse publishes detached events, binds CLI command, and preserves other Bash args',async()=>{
    const command=`node "${mod}/dist/index.js" status`; hold=true;
    try {
      const out=(await pre('Bash',{command,description:'status'})).hookSpecificOutput;
      assert.match(out.updatedInput.command,new RegExp(`CLAUDE_CODE_SESSION_ID=['"]?${sid}`)); assert.ok(out.updatedInput.command.includes(command)); assert.equal(out.updatedInput.description,'status');
      await eventually(()=>pending.length && seen('/api/events',b=>b.event_type==='PreToolUse' && b.session_id===sid),'pending event response after hook exits');
    } finally { hold=false; for(const res of pending) res.end('{}'); }
  });
  await t.test('Smart Boss blocks only boss project fan-out',async()=>{
    for(const name of ['Agent','Task','Workflow','DynamicWorkflow']) {
      const out=(await pre(name)).hookSpecificOutput; assert.equal(out.permissionDecision,'deny'); assert.match(out.permissionDecisionReason,/^\[SantaClaude Smart Boss Mode\]/);
    }
    for(const name of ['Edit','Write','MultiEdit','Bash']) assert.notEqual((await pre(name)).hookSpecificOutput?.permissionDecision,'deny');
    assert.notEqual((await pre('Agent',{},worker)).hookSpecificOutput?.permissionDecision,'deny');
    assert.notEqual((await pre('Agent',{},{ZCODE_PROJECT_DIR:home},{cwd:home})).hookSpecificOutput?.permissionDecision,'deny');
    put(path.join(santa,'boss-mode-off'),'');
    try {assert.notEqual((await pre('Agent')).hookSpecificOutput?.permissionDecision,'deny');} finally {fs.unlinkSync(path.join(santa,'boss-mode-off'));}
  });
  await t.test('PostToolUse records event and hook_attested evidence',async()=>{
    const mem='mem_0123456789abcdef'; await hook('PostToolUse',{tool_name:'Bash',tool_input:{command:`node "${mod}/dist/index.js" remember fact`},tool_response:{stdout:`saved ${mem}`}});
    await eventually(()=>seen('/api/events',b=>b.event_type==='PostToolUse' && b.session_id===sid) && seen('/api/central/worker-memory/v1/knowledge/attestations',b=>b.mem_id===mem && b.kind==='hook_attested' && b.actor_kind==='boss_model' && b.session_id===sid),'post event and attestation');
  });
  await t.test('Stop syncs CLI skills, never notifies, spools v2; ends preserve actor identities',async()=>{
    skill('cli/skills','zcode-stop-demo'); await hook('Stop');
    await eventually(()=>learned.includes('zcode-stop-demo'),'Stop sync');
    assert.ok(spool().some(b=>b.hook_event_name==='Stop' && b.session_id===sid && b.santa?.v===2));
    const notifications=()=>lines(log).filter(x=>/notification|osascript/i.test(x)).length;
    assert.equal(notifications(),0); await hook('Stop',{},worker);
    await hook('SubagentStop',{agent_id:'child123456'}); await hook('SessionEnd',{},worker); await hook('SessionEnd');
    for(const agent of [sid.slice(0,8),`${sid.slice(0,8)}:child123`,`${sid.slice(0,8)}:w-task42`]) await eventually(()=>seen('/api/agent/end',b=>b.session_id===sid && b.agent_id===agent),`agent end ${agent}`);
    assert.ok(!calls.some(c=>c.url==='/api/agent-end'));
    assert.equal(notifications(),0); assert.ok(spool().some(b=>b.hook_event_name==='SessionEnd' && b.session_id===sid));
  });
});

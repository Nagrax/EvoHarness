"""Exercise the workbench's actual display logic with a small browser API stub."""
import shutil
import subprocess
from pathlib import Path

import pytest


def test_home_uses_scoped_api_fields_and_preserves_errors():
    node = shutil.which('node')
    if not node:
        pytest.skip('node is required for frontend JavaScript')
    frontend = Path(__file__).resolve().parents[1] / 'frontend' / 'index.html'
    script = r'''
const fs=require('fs'),vm=require('vm'),assert=require('assert');
const html=fs.readFileSync(process.argv[1],'utf8');
const source=html.slice(html.indexOf('function viewFromHash('),html.indexOf("$('#homeRefresh').onclick=loadHome;"));
const nodes={};
function $(id){return nodes[id]||(nodes[id]={value:id==='#homeFilter'?'active':'',textContent:'',innerHTML:'',className:'',querySelectorAll(){return []},append(){}})}
const records={
 '/api/work/view':{buckets:{pending:[{id:7,title:'待处理事项',assignee:'执行者',display:{label:'待处理',next_action:'确认'}}]}},
 '/api/work/org':{memberships:[{membership_id:'m',principal_id:'principal',principal_kind:'ai_service',status:'active'}],employees:[{employee_id:'employee',membership_id:'m',display_name:'助手'}],assignments:[{employee_id:'employee',position_id:'p',status:'active'}],positions:[{position_id:'p',title:'分析员'}]},
 '/api/work/approvals':{approvals:[]}
};
let fail=false;
let requested=[];
const context={$,workScope:'personal',document:{createElement(){return {}}},localStorage:{getItem(k){return k==='evo.orgId'?'org':''}},workIdentity(){return {tenant:'t',owner:'o'}},apiFetch:async url=>{requested.push(url);return {json:async()=>fail?{ok:false,reason_code:'denied',next_action:'check'}:{ok:true,data:records[url.split('?')[0]]}}},failText(j){return j.reason_code},esc2(s){return String(s??'')},openWorkDrawer(){},setView(){},openIdentity(){},skList(){},skCards(){}};
context.localStore=context.localStorage;vm.createContext(context);vm.runInContext(source,context);
assert.equal(context.viewFromHash(''),'home');assert.equal(context.viewFromHash('#/chat'),'chat');assert.equal(context.viewFromHash('#/work'),'work');
(async()=>{
 await context.loadHome();assert.match(requested[0],/org=$/);
 assert.match(nodes['#homeTasks'].innerHTML,/执行者/);assert.match(nodes['#homeTasks'].innerHTML,/确认/);
 assert.match(nodes['#homeOrg'].innerHTML,/助手/);assert.match(nodes['#homeOrg'].innerHTML,/分析员/);
 context.workScope='org';requested=[];await context.loadHome();assert.match(requested[0],/org=org$/);
 let release;const slow=new Promise(resolve=>{release=resolve});let calls=0;
 context.apiFetch=async url=>{if(url.startsWith('/api/work/view')&&++calls===1){await slow;return {json:async()=>({ok:true,data:{buckets:{pending:[{id:8,title:'旧结果',display:{label:'待处理'}}]}}})}}return {json:async()=>({ok:true,data:records[url.split('?')[0]]})}};
 const old=context.loadHome();const fresh=context.loadHome();await fresh;release();await old;
 assert.match(nodes['#homeTasks'].innerHTML,/待处理事项/);assert.doesNotMatch(nodes['#homeTasks'].innerHTML,/旧结果/);
 context.apiFetch=async()=>({json:async()=>({ok:false,reason_code:'denied'})});
 await context.loadHome();assert.match(nodes['#homeState'].textContent,/denied/);assert.match(nodes['#homeTasks'].innerHTML,/暂不可用/);
})().catch(e=>{console.error(e);process.exitCode=1});
'''
    result = subprocess.run([node, '-e', script, str(frontend)], capture_output=True, text=True, encoding='utf-8')
    assert result.returncode == 0, result.stderr


def test_approval_binds_grantee_and_refreshes_after_start_failure():
    node = shutil.which('node')
    if not node:
        pytest.skip('node is required for frontend JavaScript')
    frontend = Path(__file__).resolve().parents[1] / 'frontend' / 'index.html'
    script = r'''
const fs=require('fs'),vm=require('vm'),assert=require('assert');
const html=fs.readFileSync(process.argv[1],'utf8');
const source=html.slice(html.indexOf('async function approveAndStart('),html.indexOf('async function reviewRun('));
const calls=[],messages=[];let refresh=0,drawer=0;
const context={workIdentity:()=>({owner:'operator'}),workOrg:()=>'org',workDrawerTask:7,
 document:{body:{dataset:{view:'work'}}},toast:x=>messages.push(x),failText:x=>x.reason_code,
 closeWorkDrawer(){},loadWork(){refresh++},openWorkDrawer(){drawer++},loadHome(){},
 opCall:async(op,params)=>{calls.push({op,params});if(op==='run_request_payload')return {ok:true,data:{target_revision:2,payload:{goal:'x'}}};if(op==='submit_approval')return {ok:true};return {ok:false,reason_code:'blocked'}}};
context.localStore=context.localStorage;vm.createContext(context);vm.runInContext(source,context);
(async()=>{await context.approveAndStart(7);assert.deepEqual(calls.map(c=>c.op),['run_request_payload','submit_approval','start_run']);assert.equal(calls[1].params.grantee_id,'operator');assert.equal(calls[2].params.actor_id,'operator');assert.equal(refresh,1);assert.equal(drawer,1);assert.match(messages[0],/批准已记录/);})().catch(e=>{console.error(e);process.exitCode=1});
'''
    result = subprocess.run([node, '-e', script, str(frontend)], capture_output=True, text=True, encoding='utf-8')
    assert result.returncode == 0, result.stderr


def test_organization_switch_discards_old_knowledge_and_uses_current_work_identity():
    """组织切换后：知识空间列表丢弃旧响应，且工作查询带当前身份。

    2026-11-22 资料库改版（最近/我的页面/与我共享/会议）后，空间下拉仍由
    renderLibrary 拉取；这里验证「切组织后旧响应不会覆盖新组织」，以及
    「按当前身份发查询」，不绑定具体 DOM 细节。
    """
    node = shutil.which('node')
    if not node:
        pytest.skip('node is required for frontend JavaScript')
    frontend = Path(__file__).resolve().parents[1] / 'frontend' / 'index.html'
    script = r'''
const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const html = fs.readFileSync(process.argv[1], 'utf8');
// 资料库模块在文件末尾，切片取到 </script> 之前，覆盖组织/目标/资料库三节
const source = html.slice(html.indexOf('const OG_TENANT='),
                          html.lastIndexOf('</script>'));
const nodes = {
  '#knSpace': {
    value: '', options: [], dataset: {},
    replaceChildren(...opts) { this.options = opts; this.value = opts[0]?.value || ''; },
    add(o) { this.options.push(o); },
    addEventListener() {},
  },
  '#knBody': { innerHTML: '', textContent: '', querySelectorAll: () => [] },
};
const $ = id => nodes[id] ||= {
  value: '', innerHTML: '', textContent: '', options: [], dataset: {},
  replaceChildren(...o) { this.options = o; },
  add() {}, addEventListener() {}, querySelectorAll: () => [],
};
const requests = [];
let org = 'alpha';
let releaseAlpha;
const context = {
  $, URLSearchParams,
  Option: function (text, value) { this.text = text; this.value = value; },
  localStorage: { getItem: () => org },
  document: { body: { dataset: { view: 'knowledge' } }, querySelectorAll: () => [] },
  workIdentity: () => ({ tenant: 'different-tenant', owner: org + '-owner' }),
  invalidateSkills() {},
  loadHome() {}, loadWork() {}, setView() {}, skList() {}, skCards() {}, esc: v => String(v),
  async fetchJson(path) {
    requests.push(path);
    if (path.includes('/view?')) return { ok: true, data: { buckets: {} } };
    if (path.includes('/docs')) return { ok: true, data: { items: [] } };
    if (path.endsWith('alpha')) return new Promise(resolve => { releaseAlpha = resolve; });
    const id = path.endsWith('beta') ? 'beta' : 'gamma';
    return { ok: true, data: { spaces: [{ space_id: id, title: id + ' space' }] } };
  },
};
context.localStore=context.localStorage;context.workspacePrefix="";context.managedWorkspace=null;context.updateSrvModel=()=>{};context.newSession=()=>{};context.paintChatChipAvatar=()=>{};context.updateRailIdentity=()=>{};context.toast=()=>{};context.location={hash:""};context.viewFromHash=()=>"chat";context.apiFetch=async()=>({ok:true,json:async()=>({})});context.window={};
vm.createContext(context);
vm.runInContext(source, context);
(async () => {
  const old = context.enterLibrary();
  org = 'beta';
  context.organizationScopeChanged();
  await context.enterLibrary();
  // 旧组织的响应晚到，不得覆盖新组织的空间
  if (releaseAlpha) releaseAlpha({ ok: true, data: { spaces: [{ space_id: 'alpha', title: 'old scope' }] } });
  await old;
  assert.equal(nodes['#knSpace'].value, 'beta');
  // 目标查询必须带当前身份（tenant + owner 跟随切换后的组织）
  org = 'gamma';
  context.organizationScopeChanged();
  await context.loadGoals();
  assert.ok(
    requests.some(p => p.includes('org=gamma') && p.includes('tenant=different-tenant') && p.includes('owner=gamma-owner')),
    '查询必须带当前组织与身份：' + JSON.stringify(requests.slice(-4)),
  );
})().catch(error => { console.error(error); process.exitCode = 1; });
'''
    result = subprocess.run(
        [node, '-e', script, str(frontend)], capture_output=True, text=True, encoding='utf-8',
    )
    assert result.returncode == 0, result.stderr


def test_eval_view_is_retired_and_old_hash_redirects():
    """2026-11-22 用户要求去掉考核页：视图、页签、加载钩子都不得残留，
    旧 #/eval 必须重定向到连接器（不是 404、不是空白）。"""
    frontend = Path(__file__).resolve().parents[1] / 'frontend' / 'index.html'
    t = frontend.read_text(encoding='utf-8')
    assert 'id="evalView"' not in t, "考核视图容器应已移除"
    assert "loadEval(" not in t, "考核加载函数应已移除"
    assert 'data-view="eval"' not in t, "考核页签应已移除"
    assert "'#/eval':'apps'" in t, "旧 #/eval 必须重定向到连接器"
    # 其它视图不能被误删
    for view in ('home', 'apps', 'chat', 'approvals', 'work', 'org', 'goals',
                 'knowledge', 'skills', 'daily'):
        assert f"'{view}'" in t, f"视图 {view} 不应缺失"


def test_compact_navigation_restores_focus_and_shares_the_view_router():
    node = shutil.which('node')
    if not node:
        pytest.skip('node is required for frontend JavaScript')
    frontend = Path(__file__).resolve().parents[1] / 'frontend' / 'index.html'
    script = r'''
const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const html = fs.readFileSync(process.argv[1], 'utf8');
const nav = html.slice(html.indexOf('const compactNav='), html.indexOf('function saveSessions()'));
// setView 依赖 boardTabsFor（页签高亮按板块分组）；一并取进来测真实逻辑
const tabsFn = html.slice(html.indexOf('function boardTabsFor('), html.indexOf('function setView('));
const router = html.slice(html.indexOf('function setView('), html.indexOf('async function loadSkills('));
const nodes = {}, events = {}, routed = [];
let focused;
function $(selector) {
  if (nodes[selector]) return nodes[selector];
  const classes = new Set(), attrs = new Map();
  return nodes[selector] = {
    classList: {
      contains: key => classes.has(key),
      toggle: (key, enabled) => enabled ? classes.add(key) : classes.delete(key),
      add: key => classes.add(key),
      remove: key => classes.delete(key),
    },
    dataset: {},
    handlers: {},
    style: {},
    label: '',
    textContent: '',
    hidden: false,
    addEventListener(name, handler){this.handlers[name] = handler;},
    setAttribute: (key, value) => attrs.set(key, value),
    getAttribute: key => attrs.get(key),
    focus(){focused = selector;},
  };
}
const dockButton = Object.assign($('#dockOrg'), {
  dataset: {view: 'org'},
  closest: selector => selector === 'button[data-view]' ? nodes['#dockOrg']
    : selector === '#mobileDock' ? nodes['#mobileDock'] : null,
});
const panelButton = Object.assign($('#panelOrg'), {
  dataset: {view: 'org'},
  closest: selector => selector === 'button[data-view]' ? nodes['#panelOrg']
    : selector === '#boardPanel' ? nodes['#boardPanel'] : null,
});
const compact = {matches: true, addEventListener(name, handler){events[name] = handler;}};
const context = {
  $, matchMedia: () => compact,
  addEventListener: (event, handler) => {events[event] = handler;},
  document: {
    querySelector: $,
    querySelectorAll: () => [],
    getElementById: id => $(`#${id}`),
    activeElement: dockButton,
    body: {dataset: {view: 'home'}},
  },
  VIEWS: ['home', 'work', 'chat', 'org'], HASH: {home: '', chat: '#/chat', org: '#/org'},
  BOARD_OF: {chat: 'chat', home: 'work', work: 'work', approvals: 'work', knowledge: 'knowledge',
    skills: 'knowledge', eval: 'knowledge', daily: 'knowledge', org: 'org', goals: 'org'},
  BOARD_TITLE: {chat: '对话', work: '工作', knowledge: '知识', org: '组织'},
  BOARD_HOME: {chat: 'chat', work: 'home', knowledge: 'knowledge', org: 'org'},
  ensureBackButton(){}, paintChatChipAvatar(){}, renderSessions(){}, setChatHistory(){},  location: {hash: '', pathname: '/'},
  history: {replaceState(_state, _label, hash){routed.push(hash);}},
  loadOrg(){routed.push('org');},
  loadHome(){},
  loadSkills(){},
  loadWork(){}, loadDaily(){}, loadGoals(){}, enterLibrary(){},
  initApprovalView(){}, renderSessions(){}, setChatHistory(){},
};
vm.createContext(context);
vm.runInContext(nav + '\n' + tabsFn + '\n' + router, context);
assert.equal($('#panelMask').hidden, true);
assert.equal($('.main').inert, false);
// 移动端：点底栏只切板块，不强行弹列表面板
$('#mobileDock').handlers.click({target: dockButton});
assert.equal(context.document.body.dataset.view, 'org');
assert.equal($('#app').classList.contains('panel-open'), false);
assert.equal($('.main').inert, false);
assert.deepEqual(routed, ['#/org', 'org']);
// 移动端列表面板：打开后主区不可交互、遮罩可见
context.setPanel(true);
assert.equal($('#app').classList.contains('panel-open'), true);
assert.equal($('#panelMask').hidden, false);
assert.equal($('.main').inert, true);
// Escape 关闭面板
events.keydown({key: 'Escape'});
assert.equal($('#app').classList.contains('panel-open'), false);
assert.equal($('.main').inert, false);
// 面板里点条目：切视图、选中态、关闭面板
$('#boardPanel').handlers.click({target: panelButton});
assert.equal(context.document.body.dataset.view, 'org');
assert.equal($('#app').classList.contains('panel-open'), false);
// 断点变大：面板关闭且主区可交互
$('#mobileDock').handlers.click({target: dockButton});
compact.matches = false;
events.change();
assert.equal($('#app').classList.contains('panel-open'), false);
assert.equal($('.main').inert, false);
assert.equal($('#panelMask').hidden, true);
'''
    result = subprocess.run(
        [node, '-e', script, str(frontend)], capture_output=True, text=True, encoding='utf-8',
    )
    assert result.returncode == 0, result.stderr

"""Wiki failures and late requests must not become successful empty data."""
from pathlib import Path
import subprocess


FRONTEND = Path(__file__).resolve().parents[1] / "frontend/index.html"
BOOT = r'''
const fs=require('fs'),vm=require('vm'),assert=require('assert');
const html=fs.readFileSync(process.argv[1],'utf8');
function block(a,b){const i=html.indexOf(a),j=html.indexOf(b,i);assert(i>=0&&j>i);return html.slice(i,j)}
const tick=()=>new Promise(resolve=>setImmediate(resolve));
'''


def run_js(script):
    result = subprocess.run(["node", "-e", BOOT + script, str(FRONTEND)],
                            capture_output=True, encoding="utf-8", timeout=30)
    assert result.returncode == 0, result.stderr


def test_business_failures_are_retryable_and_preserve_successful_sections():
    run_js(r'''
const nodes={};let org={ok:false},view={ok:false},daily={ok:false};
const ctx={window:{__wikiDailyList:[]},wikiRenderGeneration:0,wikiHomeTab:'wiki',managedWorkspace:null,
wikiCollection:null,showWikiCollection(){},openWikiCollection(){},openWorkDrawer(){},
libraryScopeKey:()=> 'A',orgId:()=> 'A',scopedWorkQuery:()=>'',skCards:()=>'',
fetchJson:async url=>url.includes('/org?')?org:url.includes('/view?')?view:daily,
$:id=>nodes[id]||={hidden:false,innerHTML:'',setAttribute(){},textContent:'',querySelector(){return null}},
esc:String,wikiSectionHead:()=>'',bindWikiDailyCards(){},ICONS:{folder:''},nextActionLabel:()=>'',
wikiDailyCard:()=>'',entityHue:()=>'',initialsText:x=>x};
vm.createContext(ctx);vm.runInContext(block('async function renderWikiOverview(', 'function wikiSectionHead('),ctx);
const box={innerHTML:'',querySelectorAll:()=>[]};
(async()=>{
 await ctx.renderWikiOverview(box,true);assert.equal(nodes['#wikiNotice'].hidden,false);
 assert(nodes['#wikiNotice'].innerHTML.includes('wikiRetry'));
 assert(!box.innerHTML.includes('还没有项目。'),'a failed work response is not an empty project list');
 org={ok:true,data:{employees:[{display_name:'retained-person'}],positions:[],spaces:[]}};
 await ctx.renderWikiOverview(box,true);assert(box.innerHTML.includes('retained-person'));
 assert.equal(nodes['#wikiNotice'].hidden,false,'partial success must not conceal other failures');
 view={ok:true,data:{buckets:{}}};daily={available:false,reason:'no_reports'};
 await ctx.renderWikiOverview(box,true);assert.equal(nodes['#wikiNotice'].hidden,true);
 assert(box.innerHTML.includes('还没有项目。'),'a successful empty response remains empty');
})().catch(e=>{console.error(e);process.exitCode=1});
''')


def test_daily_preload_ignores_old_scope_and_older_same_scope_requests():
    run_js(r'''
let scope='A',pending=[];
const ctx={window:{},managedWorkspace:null,libraryScopeKey:()=>scope,
apiFetch:url=>new Promise(resolve=>pending.push({url,resolve}))};
vm.createContext(ctx);vm.runInContext(block('async function wikiDailyPreload(', '/* Wiki 里的日报卡点击'),ctx);
const respond=(i,data)=>pending[i].resolve({ok:true,json:async()=>data});
(async()=>{
 const a=ctx.wikiDailyPreload();scope='B';const b=ctx.wikiDailyPreload();
 respond(1,{ok:true,data:{items:[{date:'B'}]}});await tick();
 respond(2,{available:true,report:{logical_date:'B'}});await b;
 respond(0,{ok:true,data:{items:[{date:'A'}]}});await tick();
 // A stale list must not even launch another detail request.
 assert.equal(pending.length,3);await a;
 assert.equal(ctx.window.__wikiDailyList[0].logical_date,'B');
 scope='C';const old=ctx.wikiDailyPreload(true),latest=ctx.wikiDailyPreload(true);
 respond(4,{ok:true,data:{items:[]}});await latest;
 respond(3,{ok:true,data:{items:[{date:'old C'}]}});await old;
 assert.equal(ctx.window.__wikiDailyList.length,0);
})().catch(e=>{console.error(e);process.exitCode=1});
''')


def test_daily_preload_does_not_cache_failed_reads_and_force_refreshes():
    run_js(r'''
let calls=0,fail=true;
const ctx={window:{},managedWorkspace:null,libraryScopeKey:()=> 'A',apiFetch:async url=>{
 calls++;return {ok:true,json:async()=>fail?{ok:false}:url.includes('/days')
 ?{ok:true,data:{items:[{date:'new'}]}}:{available:true,report:{logical_date:'new'}}};}};
vm.createContext(ctx);vm.runInContext(block('async function wikiDailyPreload(', '/* Wiki 里的日报卡点击'),ctx);
(async()=>{
 await ctx.wikiDailyPreload();assert.equal(ctx.window.__wikiDailyReadFailed,true);
 fail=false;await ctx.wikiDailyPreload();assert.equal(ctx.window.__wikiDailyList[0].logical_date,'new');
 const before=calls;await ctx.wikiDailyPreload();assert.equal(calls,before);
 await ctx.wikiDailyPreload(true);assert(calls>before);
})().catch(e=>{console.error(e);process.exitCode=1});
''')


def test_directory_aba_and_failed_list_retry():
    run_js(r'''
let scope='A',pending=[];
const ctx={window:{},wikiSideData:[],knDocs:null,knDocsKey:'',knDocsRead:0,
libraryScopeKey:()=>scope,orgId:()=>scope,fetchJson:()=>new Promise(resolve=>pending.push(resolve)),wikiSidePaint(){}};
vm.createContext(ctx);vm.runInContext(block('async function wikiSideLoad(', 'function openAccountMenu(')
 +block('async function loadDocsData(', '</script>'),ctx);
(async()=>{
 const a=ctx.wikiSideLoad();scope='B';const b=ctx.wikiSideLoad();scope='A';const c=ctx.wikiSideLoad();
 pending[2]({ok:true,data:{items:[{title:'latest A'}]}});await c;
 pending[0]({ok:true,data:{items:[{title:'old A'}]}});await a;
 assert.equal(ctx.wikiSideData[0].title,'latest A');pending[1]({ok:true,data:{items:[]}});await b;
 scope='C';const failed=ctx.wikiSideLoad();pending[3]({ok:false});await failed;
 assert(ctx.wikiSideData.error,'unavailable directory must not be a successful empty list');
 const retry=ctx.wikiSideLoad();assert.equal(pending.length,5);
 pending[4]({ok:true,data:{items:[{title:'recovered'}]}});await retry;
 assert.equal(ctx.wikiSideData[0].title,'recovered');
})().catch(e=>{console.error(e);process.exitCode=1});
''')

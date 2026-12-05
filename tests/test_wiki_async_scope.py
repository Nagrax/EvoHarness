"""Regression checks for Wiki async navigation and library error states."""
from pathlib import Path
import subprocess


FRONTEND = Path(__file__).resolve().parents[1] / "frontend/index.html"


def test_wiki_navigation_and_scope_and_library_error_states():
    script = r'''
const fs=require('fs'),vm=require('vm'),assert=require('assert');
const html=fs.readFileSync(process.argv[1],'utf8');
function block(start,end){const a=html.indexOf(start), b=html.indexOf(end,a);assert(a>=0&&b>a,`${start} missing`);return html.slice(a,b)}
let scope='old', pending=[], calls=[];
const nodes={};
function $(id){return nodes[id] ||= {innerHTML:'',textContent:'',value:'',dataset:{org:'old'},options:[{}],hidden:false,
 setAttribute(){},querySelector(){return null},querySelectorAll(){return []},replaceChildren(){}}}
const ctx={$,window:{__wikiDailyList:[]},document:{body:{dataset:{view:'daily'}}},
 wikiRenderGeneration:0,wikiHomeTab:'profile',organizationScopeVersion:0,libraryRenderSequence:0,knMode:'docs',
 managedWorkspace:null,wikiCollection:null,showWikiCollection(){},wikiCollectionHead(){},
 accountDisplayName:()=>'me',orgDisplayName:x=>x,_avatarUploaded:()=>'',initialsText:s=>s,renderWikiProfile:async()=>{},setView(){},openWorkDrawer(){},openWikiCollection(){},entityHue:()=>'',wikiSourceRows:()=>'',
 skInitialized:false,scope:()=>scope,libraryScopeKey:()=>scope,orgId:()=>scope,workIdentity:()=>({owner:scope}),
 esc:String,initials:s=>s,scopedWorkQuery:x=>'org='+x,ICONS:{plug:'P'},skText:()=>'<loading>',skCards:()=>'<loading>',
 skList:()=>'<loading>',wikiDailyPreload:async()=>{},wikiSideLoad:async()=>{},wikiTabPaint(){},
 wikiSectionHead:(x)=>x,bindWikiDailyCards(){},wikiDailyCard:()=>'',nextActionLabel:()=>'',
 fetchJson(url){calls.push(url);if(url.includes('slow'))return Promise.resolve(null);
  return new Promise(resolve=>pending.push({url,scope,resolve}));},
 invalidateLibrary(){},invalidateSkills(){},loadHome(){},loadWork(){},loadOrg(){},loadGoals(){},enterLibrary(){},setView(){},
 loadDocsTree:async()=>({items:[],error:'failed'}),renderKnRecent(){throw Error('failure must not render recent')},
 renderSearchTab(){},};
vm.createContext(ctx);
vm.runInContext(block('async function loadWikiHome(', 'function wikiSectionHead(')
 + block('function organizationScopeChanged(', 'function scopedWorkQuery(')
 + block('async function renderLibrary(', 'function renderKnRecent('),ctx);
function finishScope(s, from=0){for(const p of pending.slice(from).filter(p=>p.scope===s&&!p.done)){p.done=true;
 let data={ok:true,data:{employees:[],positions:[],spaces:[],buckets:{}}};
 if(p.url.includes('/api/connectors'))data={ok:true,data:{channels:[{id:'feishu',connected:s==='old',state:'not_configured'}]}};
 p.resolve(data)}}
async function tick(){await new Promise(r=>setImmediate(r))}
function start(tab){ctx.wikiHomeTab=tab;return ctx.loadWikiHome(true)}
(async()=>{
 let a=start('profile');await tick();let b=start('wiki');await tick();finishScope('old');await Promise.all([a,b]);
 assert($('#dyBody').innerHTML.includes('landing-grid'),'profile → wiki must keep wiki');
 a=start('wiki');await tick();b=start('profile');await tick();finishScope('old');await Promise.all([a,b]);
 assert($('#dyBody').innerHTML.includes('wp-grid'),'wiki → profile must keep profile');
 a=start('profile');await tick();b=start('wiki');await tick();const newest=pending.length;let c=start('profile');await tick();finishScope('old',newest);await c;finishScope('old');await Promise.all([a,b]);
 assert($('#dyBody').innerHTML.includes('wp-grid'),'ABA must keep latest profile');
 // Scope change clears immediately, then loads current scope; old replies cannot overwrite it.
 a=start('profile');await tick();scope='new';ctx.organizationScopeChanged();
 assert(!$('#dyBody').innerHTML.includes('old'),'old scope must be cleared immediately');await tick();
 finishScope('new');await tick();finishScope('old');await a;await tick();
 assert($('#dyBody').innerHTML.includes('new'),'new scope must finish loading');
 assert(!$('#dyBody').innerHTML.includes('old'),'old scope must never overwrite new');
 // Shared and meetings keep their own content but hide the failed recent-document area.
 for(const mode of ['shared','meetings']){ctx.knMode=mode;$('#knSpace').dataset.org=scope;
  const run=ctx.renderLibrary();await tick();finishScope(scope);await run;
  assert.equal($('#knRecent').innerHTML,'',mode+' must not show false recent empty state');
  assert(!$('#knRecent').innerHTML.includes('最近没有更新过的文档'));
 }
})().then(()=>{console.log('scenarios completed')}).catch(e=>{console.error(e);process.exitCode=1});
'''
    result = subprocess.run(["node", "-e", script, str(FRONTEND)],
                            capture_output=True, encoding="utf-8", timeout=30)
    assert result.returncode == 0, result.stderr
    assert "scenarios completed" in result.stdout

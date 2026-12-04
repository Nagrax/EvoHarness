"""Navigation, refresh and history use one route registry with legacy aliases."""
from pathlib import Path
import subprocess


def test_route_registry_and_history_keep_the_same_views():
    frontend = Path(__file__).resolve().parents[1] / 'frontend/index.html'
    script = r'''
const fs=require('fs'),vm=require('vm'),assert=require('assert');
const html=fs.readFileSync(process.argv[1],'utf8');
const start=html.indexOf('function viewFromHash(');
const end=html.indexOf('const TINTS=',start);
let handler,last;
const ctx={location:{hash:''},addEventListener:(event,fn)=>handler=fn,setView:view=>last=view};
vm.createContext(ctx);vm.runInContext(html.slice(start,end),ctx);
vm.runInContext(html.match(/const HASH=[^;]*;/)[0],ctx);
const hookStart=html.indexOf("addEventListener('hashchange',");
vm.runInContext(html.slice(hookStart,html.indexOf('/* ═',hookStart)),ctx);
for(const view of ['apps','daily','home','work','org','goals','knowledge','skills','approvals']){
 const hash='#/'+view;
 assert.equal(ctx.viewFromHash(hash,'chat'),view,'refresh '+view);
 ctx.location.hash=hash;handler();assert.equal(last,view,'history '+view);
 assert.equal(vm.runInContext('HASH',ctx)[view],hash,'navigation '+view);
}
ctx.location.hash='';handler();assert.equal(last,'chat');
assert.equal(ctx.viewFromHash(''),'home','legacy programmatic default remains compatible');
assert.equal(ctx.viewFromHash('#/chat','chat'),'chat');
assert.equal(ctx.viewFromHash('#/eval','chat'),'apps');
assert.equal(ctx.viewFromHash('#/unknown','chat'),'chat');
const entrances=html.match(/viewFromHash\(location.hash,'chat'\)/g)||[];
assert.equal(entrances.length,2,'shared managed/local startup and history use the resolver');
assert.ok(html.includes("if(managedWorkspace&&!await loadManagedSessions())return;"),'managed initialization rejoins shared startup');
const navigation=html.slice(html.indexOf('if(!keepHash&&location.hash'),html.indexOf("if(v==='chat')",html.indexOf('if(!keepHash&&location.hash')));
let pushed=[],replaced=[];
const nav={keepHash:false,location:{hash:'',pathname:'/'},HASH:{apps:'#/apps'},v:'apps',
 history:{pushState:(_s,_t,url)=>pushed.push(url),replaceState:(_s,_t,url)=>replaced.push(url)}};
vm.createContext(nav);vm.runInContext(navigation,nav);assert.deepEqual(pushed,['#/apps']);assert.deepEqual(replaced,[]);
nav.keepHash=true;vm.runInContext(navigation,nav);assert.equal(pushed.length,1,'history replay must not create new history');
'''
    result = subprocess.run(['node', '-e', script, str(frontend)],
                            capture_output=True, encoding='utf-8', timeout=30)
    assert result.returncode == 0, result.stderr

"""Workspace login and account management navigation contracts."""
from pathlib import Path
import subprocess


FRONTEND = Path(__file__).resolve().parents[1] / "frontend/workspace-access.html"


def test_auth_navigation_and_explicit_management():
    js = r'''
const fs=require('fs'),vm=require('vm'),assert=require('assert');
const html=fs.readFileSync(process.argv[1],'utf8');
assert(!html.includes('返回演示'));
const script=html.match(/<script>([\s\S]*?)<\/script>/)[1];
const tick=()=>new Promise(r=>setImmediate(r));
async function fixture(account,already=false,loseSession=false){
 account={subject:'account-test',...account};
 const nodes={},visits=[],requests=[];let logged=already;
 function node(id){return nodes[id]||=( {hidden:false,textContent:'',value:'',href:'',disabled:false,
  replaceChildren(...items){this.options=items;this.value=items[0]?.value||''},setAttribute(k,v){this[k]=v},select(){},reset(){}} )}
 const credential=node('credentials');credential.elements={invitation:{required:false},password:{autocomplete:'',minLength:0,type:'password'}};
 const orgForm=node('createOrg');orgForm.elements={name:{value:'Test org'}};
 const ctx={document:{getElementById:node},Option:function(text,value){this.text=text;this.value=value},
  FormData:function(form){return Object.entries(form.payload||{})},location:{assign:x=>visits.push(x),replace:x=>visits.push('replace:'+x)},
  fetch:async(route,init)=>{requests.push(route);if(route==='./api/access/me')return {status:logged?200:401,json:async()=>logged?{ok:true,data:account}:{ok:false,reason_code:'workspace_login_required'}};
   if(route==='./api/access/login'||route==='./api/access/register'){logged=!loseSession;return {status:200,json:async()=>({ok:true,data:{}})}}
   if(route==='./api/access/organization'){account.organizations=[{id:'new org',name:'New',manage:true}];account.can_bootstrap=false;return {status:200,json:async()=>({ok:true,data:{org_id:'new org'}})}}
   throw Error('unexpected '+route)}};
 vm.createContext(ctx);vm.runInContext(script,ctx);await tick();await tick();
 return {nodes,visits,requests,node,submit:async signup=>{if(signup)node('toggleAuth').onclick();credential.payload={username:'test',password:'secret',invitation:'code'};credential.onsubmit({preventDefault(){},currentTarget:credential,submitter:{}});for(let i=0;i<5;i++)await tick()}};
}
(async()=>{
 for(const [label,orgs,signup,expected] of [
  ['one',[{id:'one',name:'One',manage:true}],false,'./?org=one'],
  ['multiple',[{id:'first org',name:'First',manage:false},{id:'second',name:'Second',manage:true}],false,'./?org=first%20org'],
  ['registered',[{id:'joined',name:'Joined',manage:false}],true,'./?org=joined'],
  ['no org',[],false,'./'],['registered no org',[],true,'./']]){
  const f=await fixture({username:'test',organizations:orgs,can_bootstrap:!orgs.length});await f.submit(signup);
  assert.deepEqual(f.visits,[expected],label);assert(f.requests.includes(signup?'./api/access/register':'./api/access/login'));
 }
 const lost=await fixture({username:'test',organizations:[],can_bootstrap:true},false,true);await lost.submit(false);assert.equal(lost.visits.length,0);assert(lost.node('status').textContent.includes('登录状态未建立'));
 const f=await fixture({username:'test',organizations:[],can_bootstrap:true},true);
 assert.equal(f.visits.length,0,'explicit account visit stays in management');assert.equal(f.node('bootstrap').hidden,false);
 const form=f.node('createOrg');form.onsubmit({preventDefault(){},currentTarget:form,submitter:{}});for(let i=0;i<5;i++)await tick();
 assert.deepEqual(f.visits,['./?org=new%20org'],'explicitly created organization opens directly');
 const g=await fixture({username:'test',organizations:[{id:'one',name:'One',manage:true}],can_bootstrap:false},true);
 g.node('togglePassword').onclick();assert.equal(g.node('credentials').elements.password.type,'text');assert.equal(g.node('togglePassword')['aria-pressed'],'true');g.node('togglePassword').onclick();assert.equal(g.node('credentials').elements.password.type,'password');assert.equal(g.visits.length,0);assert.equal(g.node('existing').hidden,false);assert.equal(g.node('invite').hidden,false);assert.equal(g.node('employee').hidden,false);
 console.log('navigation scenarios passed');
})().catch(e=>{console.error(e);process.exitCode=1});
'''
    result = subprocess.run(["node", "-e", js, str(FRONTEND)],
                            capture_output=True, encoding="utf-8", timeout=30)
    assert result.returncode == 0, result.stderr
    assert "navigation scenarios passed" in result.stdout


def test_account_management_rejects_stale_cross_tab_identity_before_mutation():
    js = r'''
const fs=require('fs'),vm=require('vm'),assert=require('node:assert/strict');
const html=fs.readFileSync(process.argv[1],'utf8');
const script=html.match(/<script>([\s\S]*?)<\/script>/)[1];
const tick=()=>new Promise(r=>setImmediate(r));
async function fixture(){
 const nodes={},requests=[],visits=[];let cookieSubject='account-A',reloads=0,mutations=0;
 function node(id){return nodes[id]||=({hidden:false,textContent:'',value:'',href:'',disabled:false,
  replaceChildren(...items){this.options=items;this.value=items[0]?.value||''},setAttribute(k,v){this[k]=v},select(){},reset(){this.resets=(this.resets||0)+1}})}
 const credentials=node('credentials');credentials.elements={invitation:{required:false},password:{autocomplete:'',minLength:0,type:'password'}};
 node('createOrg').elements={name:{value:'New'}};node('employee').elements={name:{value:'New employee'}};
 const response=(status,data)=>({status,headers:{get:key=>status===409&&key==='X-Workspace-Reload'?'1':null},json:async()=>data});
 const context={document:{getElementById:node},Option:function(text,value){this.text=text;this.value=value},
  FormData:function(form){return Object.entries(form.payload||{})},
  location:{reload:()=>reloads++,assign:path=>visits.push(path),replace:path=>visits.push(path)},
  fetch:async(route,init={})=>{
   requests.push({route,init});const expected=init.headers?.['X-Workspace-Subject'];
   if(route==='./api/access/login'||route==='./api/access/register'){
    assert.equal(expected,undefined,'explicit authentication must not carry the previous account');
    cookieSubject='account-C';return response(200,{ok:true});
   }
   if(expected&&expected!==cookieSubject)return response(409,{ok:false,reason_code:'workspace_identity_changed'});
   if(route==='./api/access/me')return response(200,{ok:true,data:{subject:cookieSubject,username:cookieSubject,
    organizations:[{id:'org',name:'Org',manage:true}],can_bootstrap:true}});
   mutations++;return response(200,{ok:true,data:{org_id:'org',invitation:'code'}});
  }};
 vm.createContext(context);vm.runInContext(script,context);for(let i=0;i<5;i++)await tick();
 assert.equal(requests[0].init.headers?.['X-Workspace-Subject'],undefined,'initial me has no cached subject');
 assert.equal(node('accountName').textContent,'account-A');
 return {node,requests,visits,switchAccount(){cookieSubject='account-B'},reloads:()=>reloads,mutations:()=>mutations,
  async settle(){for(let i=0;i<6;i++)await tick()}};
}
(async()=>{
 for(const operation of ['createOrg','invite','employee','logout']){
  const f=await fixture();f.switchAccount();const target=f.node(operation),button={};
  if(operation==='createOrg'||operation==='employee')target.onsubmit({preventDefault(){},currentTarget:target,submitter:button});
  else target.onclick({currentTarget:button});
  await f.settle();
  assert.equal(f.requests[1].init.headers['X-Workspace-Subject'],'account-A',operation);
  assert.equal(f.mutations(),0,operation+' must not mutate the newly logged-in account');
  assert.equal(f.reloads(),1);assert.deepEqual(f.visits,[],'failed operation must not navigate onward');
  assert(f.node('accountStatus').textContent.includes('账号已更换'));
  assert.equal(target.resets,undefined,'failed operation must not reset forms or continue');
  f.node('logout').onclick({currentTarget:{}});await f.settle();
  assert.equal(f.requests.length,2,'after mismatch no further action is sent before reload');
 }
 for(const signup of [false,true]){
  const f=await fixture();f.switchAccount();if(signup)f.node('toggleAuth').onclick();
  const form=f.node('credentials');form.payload={username:'new-account',password:'pass'+'word',invitation:'code'};
  form.onsubmit({preventDefault(){},currentTarget:form,submitter:{}});await f.settle();
  assert.equal(f.requests[1].init.headers['X-Workspace-Subject'],undefined);
  assert.equal(f.requests[2].init.headers['X-Workspace-Subject'],undefined,'me after explicit authentication has no old identity');
  assert.equal(f.node('accountName').textContent,'account-C');assert.equal(f.reloads(),0);
  assert.deepEqual(f.visits,['./?org=org']);
 }
 console.log('stale account actions rejected');
})().catch(error=>{console.error(error);process.exitCode=1});
'''
    result = subprocess.run(["node", "-e", js, str(FRONTEND)],
                            capture_output=True, encoding="utf-8", timeout=30)
    assert result.returncode == 0, result.stderr
    assert "stale account actions rejected" in result.stdout

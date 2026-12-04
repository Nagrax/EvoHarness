"""Missing identity opens the existing settings flow without a global fallback."""
import json
from pathlib import Path
import subprocess

import pytest


@pytest.mark.parametrize('mode', ['local', 'unauthenticated', 'revoked', 'stale'])
def test_skill_entry_respects_identity_and_capabilities(mode):
    frontend = Path(__file__).resolve().parents[1] / 'frontend/index.html'
    script = r'''
const fs=require('fs'),vm=require('vm'),assert=require('assert');
const html=fs.readFileSync(process.argv[1],'utf8'),mode=process.argv[2];
const state=html.slice(html.indexOf('let skData=null'),html.indexOf('function setView('));
const functions=html.slice(html.indexOf('async function loadSkills()'),html.indexOf('function gateBar('));
const nodes={},calls=[];let identity=0,settings=0,closed=0,view='',release;
function $(id){return nodes[id]||=( {value:'',hidden:false,innerHTML:'',textContent:'',style:{},classList:{add(){},remove(){},contains(){return false}},addEventListener(){}} )}
const response=(ok,status,body)=>({ok,status,json:async()=>body});
let fresh=false;
const ctx={$,URLSearchParams,addEventListener(){},closeDrawer(){},esc2:String,
 workIdentity:()=>({}),openIdentity(){identity++},openSettings(){settings++},closeSettings(){closed++},setView(v){view=v},
 apiFetch:async url=>{
  calls.push(url);
  if(url.startsWith('/api/work/capabilities')){
    if(mode==='stale')return new Promise(r=>release=()=>r(response(true,200,{ok:true,data:{local_skill_tools:true,identity:null}})));
    return mode==='unauthenticated'?response(false,401,{ok:false}):response(true,200,{ok:true,data:{local_skill_tools:mode==='local',identity:mode==='revoked'?{subject:'alice'}:null}});
  }
  if(fresh)return response(true,200,{ok:true,data:{mode:'scoped',capabilities:{legacy_tools:false},spaces:[],scope:null}});
  return response(false,mode==='unauthenticated'?401:200,{ok:false,reason_code:mode==='revoked'?'membership_not_active':mode==='unauthenticated'?'authentication_required':'principal_required'});
 }};
vm.createContext(ctx);vm.runInContext(state+functions,ctx);
(async()=>{
 const pending=ctx.loadSkills();
 if(mode==='stale'){
  await new Promise(setImmediate);assert(release);fresh=true;await ctx.loadSkills();release();await pending;
  assert.equal(identity,0);assert.equal(settings,0);assert($('#skScopedView').textContent.includes('暂无可用空间'));
 }else{
  await pending;
  assert.equal(identity,mode==='local'?1:0);assert.equal(settings,mode==='unauthenticated'?1:0);
  assert.equal($('#skLegacy').hidden,mode!=='local');
  if(mode==='local'){$('#idCancel').onclick();assert.equal(view,'knowledge');assert.equal(closed,1)}
  if(mode==='revoked')assert($('#skScopedView').textContent.includes('membership_not_active'));
 }
 assert(calls.every(url=>!url.startsWith('/api/skills')),'errors must never load global skills automatically');
})().catch(e=>{console.error(e);process.exitCode=1});
'''
    result = subprocess.run(['node', '-e', script, str(frontend), mode],
                            capture_output=True, encoding='utf-8', timeout=30)
    assert result.returncode == 0, result.stderr

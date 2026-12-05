"""Failed reads remain retryable; unavailable services never appear ready."""
from pathlib import Path
import subprocess


FRONTEND = Path(__file__).resolve().parents[1] / 'frontend/index.html'


def test_read_failures_and_runtime_status():
    script = r'''
const fs=require('fs'),vm=require('vm'),assert=require('assert');
const html=fs.readFileSync(process.argv[1],'utf8');
const block=(start,end)=>html.slice(html.indexOf(start),html.indexOf(end,html.indexOf(start)));
const nodes={};let scope='a',result=null,calls=0;
const $=id=>nodes[id]||=( {innerHTML:'',textContent:'',setAttribute(){},querySelector(){return null}} );
const ctx={$,window:{},state:{busy:false},libraryScopeKey:()=>scope,orgId:()=>scope,esc:String,
 initials:()=>'',ICONS:{plug:'plug'},knTree:null,knTreeKey:'',knTreeRead:0,
 managedWorkspace:null,
 async fetchJson(){calls++;return result},async apiFetch(){calls++;if(result instanceof Error)throw result;
 return {ok:result?.httpOk!==false,json:async()=>result}},STAGE_LABEL:{}};
vm.createContext(ctx);
vm.runInContext(block('async function loadDocsTree(', 'function flattenTree(')
 + block('let rpAgentSkillsData=', '/* 当前 Agent 名')
 + block('async function fetchSkillsList(', '/* ── 设置页')
 + block('function rpAgentName(', 'function rpAgentDetails(')
 + block('function wikiSourceRows(', 'function closeSettingsSafe('),ctx);
(async()=>{
 result=null;let tree=await ctx.loadDocsTree();assert(tree.error,'offline read must carry an error');
 result={ok:false,reason_code:'forbidden'};tree=await ctx.loadDocsTree();assert(tree.error);
 result={ok:true,data:{items:[{title:'restored'}],total:1}};
 assert.equal((await ctx.loadDocsTree()).items[0].title,'restored');const reads=calls;
 await ctx.loadDocsTree();assert.equal(calls,reads,'cache successful tree');
 scope='b';result={ok:true,data:{items:[],total:0}};assert.equal((await ctx.loadDocsTree()).items.length,0);
 result=new Error('offline');await ctx.rpFillAgentSkills();
 assert(!$('#rpAgentSkills').innerHTML.includes('还没有添加 Skill'));
 assert($('#rpAgentSkills').innerHTML.includes('重试'));assert.notEqual($('#rpAgentSkillCount').textContent,'0');
 result={ok:true,skills:[{name:'restored-skill'}]};await ctx.rpFillAgentSkills();
 assert($('#rpAgentSkills').innerHTML.includes('restored-skill'));
 scope='c';result={ok:true,skills:[]};await ctx.rpFillAgentSkills();
 assert.equal($('#rpAgentSkillCount').textContent,'0');assert($('#rpAgentSkills').innerHTML.includes('还没有添加 Skill'));
 ctx.window._online=false;assert(!ctx.rpAgentHero().includes('可用'));assert(ctx.rpAgentHero().includes('离线'));
 delete ctx.window._online;assert(!ctx.rpAgentHero().includes('可用'));
 ctx.window._online=true;assert(ctx.rpAgentHero().includes('空闲'));
 ctx.state.busy=true;assert(ctx.rpAgentHero().includes('执行中'));
 let sources=ctx.wikiSourceRows();assert(!sources.includes('已连接'));assert(!sources.includes('3 群'));
 sources=ctx.wikiSourceRows({connectors:{ok:true,data:{channels:[{id:'feishu',state:'configured_unverified',connected:false}]}},work:{ok:true},docs:{ok:false}});
 assert(sources.includes('未验证'));assert(sources.includes('可读取'));assert(!sources.includes('已连接'));
 sources=ctx.wikiSourceRows({connectors:{ok:true,data:{channels:[{id:'feishu',connected:true,state:'connected'}]}},work:{ok:true},docs:{ok:true}});
 assert(sources.includes('已连接'));
})().catch(e=>{console.error(e);process.exitCode=1});
'''
    result = subprocess.run(['node', '-e', script, str(FRONTEND)],
                            capture_output=True, encoding='utf-8', timeout=30)
    assert result.returncode == 0, result.stderr

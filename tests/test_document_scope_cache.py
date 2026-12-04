"""Scope changes invalidate caches, editor state and late asynchronous paints."""
from pathlib import Path
import subprocess


def _check_scope_frontend(frontend):
    script = r'''
const fs=require('fs'),vm=require('vm'),assert=require('assert');
const html=fs.readFileSync(process.argv[1],'utf8');
const state=html.slice(html.indexOf('let libraryRenderSequence=0'),html.indexOf('async function renderLibrary('));
const tree=html.slice(html.indexOf('async function loadDocsTree('),html.indexOf('function flattenTree('));
const data=html.slice(html.indexOf('async function loadDocsData('),html.lastIndexOf('</script>'));
const open=html.slice(html.indexOf('async function openDoc('),html.indexOf('/* 开关资料库文档模式'));
const panel=html.slice(html.indexOf('function rpPaintBody('),html.indexOf('/* ── 面板 1/2'));
let org='a',owner='alice',token='',defer=false,releases=[],calls=[];
const nodes={};
const $=id=>nodes[id]||={value:'',dataset:{org:'a'},innerHTML:'',hidden:false,
 classList:{add(){},remove(){}},setAttribute(){}};
const ctx={$,window:{__libDocs:[]},orgId:()=>org,workIdentity:()=>({tenant:'t',owner}),
 sessionStorage:{getItem:()=>token},setLibraryDocMode(){},pickerClose(){},docContexts:[{doc_id:'old'}],
 docContextsPaint(){},wikiSideData:[{doc_id:'old'}],pickerDocCache:[{doc_id:'old'}],
 skText:()=>'<loading>',esc:String,docEditor:()=>'<old editor>',wireDocEditor(){},
 rpTab:()=>null,rpActive:null,rpPaintLauncher(){},RC_RENDER:{},
 libMoveDoc:'old-move',libMoveIndex:{old:true},libMoveTarget:'old-parent',libMoveClose(){ctx.closedMove=true},
 async fetchJson(url){
  calls.push(url);const title=org+'-'+owner;
  if(defer){defer=false;return new Promise(resolve=>releases.push(()=>resolve({ok:true,data:{items:[{title:'STALE'}],title:'STALE'}})))}
  return {ok:true,data:{items:[{title}],title}};
 }};
ctx.sessionStore=ctx.sessionStorage;vm.createContext(ctx);vm.runInContext(state+tree+data+open+panel,ctx);
(async()=>{
 assert.equal((await ctx.loadDocsTree()).items[0].title,'a-alice');
 $('#libMoveModal').classList.contains=()=>true;
 $('#libMoveTree').innerHTML='private old folders';$('#libMoveTitle').textContent='old document';
 org='b';ctx.invalidateLibrary();assert.equal((await ctx.loadDocsTree()).items[0].title,'b-alice');
 assert.equal(ctx.closedMove,true);assert.equal(ctx.libMoveDoc,'');assert.equal(ctx.libMoveIndex,null);
 assert.equal($('#libMoveTree').innerHTML,'');assert.equal($('#libMoveTitle').textContent,'');
 assert.equal(ctx.docContexts.length,0);assert.equal(ctx.wikiSideData.length,0);
 org='a';ctx.invalidateLibrary();defer=true;const old=ctx.loadDocsTree(true);
 org='b';ctx.invalidateLibrary();await ctx.loadDocsTree();
 org='a';ctx.invalidateLibrary();await ctx.loadDocsTree();releases.shift()();await old;
 const before=calls.length;assert.equal((await ctx.loadDocsTree()).items[0].title,'a-alice');assert.equal(calls.length,before);
 owner='bob';assert.equal((await ctx.loadDocsTree()).items[0].title,'a-bob');
 const readCount=calls.length;token='synthetic-other-token';await ctx.loadDocsTree();assert(calls.length>readCount);
 assert(!ctx.libraryScopeKey().includes(token),'cache diagnostics must not contain the access token');
 assert.equal((await ctx.loadDocsData())[0].title,'a-bob');
 assert.equal(ctx.window.__libDocs[0].title,'a-bob');
 defer=true;const oldFlat=ctx.loadDocsData(true);org='b';ctx.invalidateLibrary();await ctx.loadDocsData();releases.shift()();await oldFlat;
 assert.equal(ctx.window.__libDocs[0].title,'b-bob');
 defer=true;const oldDoc=ctx.openDoc('known-old-id');org='c';ctx.invalidateLibrary();releases.shift()();await oldDoc;
 assert.equal(vm.runInContext('docEditing',ctx),null);assert.equal($('#knBody').innerHTML,'');
 let resolveOld;ctx.rpActive='file';ctx.rpTab=()=>({kind:'file'});
 ctx.RC_RENDER.file=()=>new Promise(resolve=>resolveOld=resolve);ctx.rpPaintBody();
 org='d';ctx.RC_RENDER.file=()=>'<current document>';ctx.invalidateLibrary();resolveOld('<stale document>');
 await new Promise(setImmediate);assert.equal($('#rpanelBody').innerHTML,'<current document>');
 assert(calls.filter(url=>url.startsWith('/api/docs?')).every(url=>url.includes('org=')));
})().catch(e=>{console.error(e);process.exitCode=1});
'''
    result = subprocess.run(['node', '-e', script, str(frontend)], capture_output=True,
                            encoding='utf-8', timeout=30)
    assert result.returncode == 0, result.stderr


def test_document_caches_and_async_readers_follow_scope():
    _check_scope_frontend(Path(__file__).resolve().parents[1] / 'frontend/index.html')

"""Regression checks for real document saving and locally filtered connectors."""
from pathlib import Path
import subprocess


FRONTEND = Path(__file__).resolve().parents[1] / 'frontend/index.html'

EDITOR = r'''
const fs=require('fs'),vm=require('vm'),assert=require('assert');
const html=fs.readFileSync(process.argv[1],'utf8');
const state=html.slice(html.indexOf('let docEditing=null;'),html.indexOf('let knDocs=null;'));
const editor=html.slice(html.indexOf('function docDraftKey('),html.indexOf('async function newDoc('));
let scope='org-a',calls=[],responses=[],renderCount=0;
const nodes={};
/* 弹出菜单的查询必须返回 null（否则真实代码以为菜单已存在而直接关闭）。 */
const NO_AUTO=new Set(['#docModeMenu','#docActionMenu','#libActionMenu']);
const $=key=>NO_AUTO.has(key)?(nodes[key]||null):(nodes[key]||={value:'',textContent:'',style:{},dataset:{},scrollHeight:420,readOnly:false,disabled:false,hidden:false,
 attrs:{},setAttribute(k,v){this.attrs[k]=String(v)},getAttribute(k){return this.attrs[k]??null},
 remove(){},focus(){},scrollIntoView(){},getBoundingClientRect(){return{left:0,top:0,right:0,bottom:0,width:0,height:0}}});
const ctx={console,setTimeout,clearTimeout,Blob,URL,addEventListener(){},
 document:{addEventListener(){},querySelector(){return null},
   /* 下拉菜单是动态 createElement 出来的：桩要能捕获最后一次建出来的菜单节点，
      供测试点里面的 menuitem。 */
   createElement(tag){const el={tagName:tag,style:{},dataset:{},children:[],_items:[],
     setAttribute(k,v){el[k]=v},getAttribute(k){return el[k]??null},remove(){},
     appendChild(c){el.children.push(c);return c},
     /* innerHTML 由真实代码写入菜单项：解析出 data-doc-mode / data-doc-act 节点，
        这样 querySelectorAll 交给真实代码绑 onclick 时能拿到可点的桩节点。 */
     set innerHTML(html){el._items=[];
       for(const re of [/data-doc-mode="([a-z]+)"/g,/data-doc-act="([a-z]+)"/g]){
         let m2;while((m2=re.exec(html)))el._items.push({dataset:{docMode:m2[1],docAct:m2[1]},remove(){}})}},
     get innerHTML(){return ''},
     querySelector(sel){const m3=sel.match(/\[data-doc-mode="([a-z]+)"\]/);
       return m3?el._items.find(x=>x.dataset.docMode===m3[1])||null:null},
     querySelectorAll(sel){
       if(sel==='[data-doc-mode]')return el._items.filter(x=>x.dataset.docMode);
       if(sel==='[data-doc-act]')return el._items.filter(x=>x.dataset.docAct);
       return []}};
     ctx.document.lastMenu=el;return el},
   body:{appendChild(){}}},$ ,libraryScopeKey:()=>scope,
 orgId:()=>scope,workIdentity:()=>({owner:'alice'}),esc:s=>String(s??'').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('"','&quot;'),
 confirm:()=>true,setLibraryDocMode(){},async renderLibrary(){renderCount++},loadDocsTree:async()=>({items:[]}),
 /* docEditor 的协作者头像（Linger unified-document-header presence）走 avatarHtml；
    这是 vm 桩缺全局，不是断言问题：按生产签名补一个最小实现。 */
 avatarHtml:(name,kind,size)=>'<span class="avo" data-avo="'+String(name||'')+'">'+(String(name||'').slice(0,1))+'</span>',
 async apiFetch(url,options){const payload=JSON.parse(options.body);calls.push({url,payload});
   const response=responses.shift()||{ok:true,data:{...payload,doc_id:payload.doc_id||'new-id',revision:(payload.expected_revision||0)+1}};
   return {json:async()=>response};
 }};
vm.createContext(ctx);vm.runInContext(state+editor,ctx);
const s=()=>vm.runInContext('docSession',ctx);
function begin(doc={doc_id:'a',title:'Title',content:'Body',revision:1,created_by:'real-author'}){
 ctx.fixture=doc;vm.runInContext('docEditing=fixture',ctx);
 const output=ctx.docEditor(doc.title,doc.content);$('#docTitle').value=doc.title;$('#docBody').value=doc.content;ctx.wireDocEditor();return output;
}
function input(content){$('#docBody').value=content;$('#docBody').oninput()}
'''


def run_node(body, fixture=EDITOR):
    result = subprocess.run(
        ['node', '-e', fixture + '\n(async()=>{\n' + body + '\n})().catch(e=>{console.error(e);process.exitCode=1});', str(FRONTEND)],
        capture_output=True, text=True, encoding='utf-8', timeout=30,
    )
    assert result.returncode == 0, result.stderr


def test_document_autosaves_in_sequence_with_revision_and_latest_input():
    run_node(r'''
begin();let release,postCount=0;
ctx.apiFetch=async(url,options)=>{const payload=JSON.parse(options.body);calls.push({url,payload});postCount++;
 if(postCount===1)return new Promise(resolve=>release=()=>resolve({json:async()=>({ok:true,data:{...payload,revision:2}})}));
 return {json:async()=>({ok:true,data:{...payload,revision:3}})};
};
input('first');const saving=ctx.docEditorFlush();input('latest');
assert.equal(postCount,1,'overlapping inputs must not start concurrent saves');release();assert.equal(await saving,true);
assert.equal(postCount,2);assert.equal(calls[0].payload.expected_revision,1);assert.equal(calls[1].payload.expected_revision,2);
assert.equal(calls[1].payload.content,'latest');assert.equal(s().dirty,false);assert.equal($('#docState').textContent,'已保存');
''')


def test_failed_save_keeps_draft_and_blocks_navigation_until_retry_succeeds():
    run_node(r'''
begin();input('unsaved private draft');responses.push({ok:false,reason_code:'unavailable'});
assert.equal(await ctx.docEditorLeave(),false);assert.equal(s().content,'unsaved private draft');
assert.equal(s().dirty,true);assert.equal(vm.runInContext('docDrafts.size',ctx),1);assert($('#docState').textContent.includes('保存失败'));
assert.equal(await ctx.docEditorLeave(),true);assert.equal(s(),null);assert.equal(calls.length,2);
''')


def test_revision_conflict_stops_retry_and_does_not_overwrite_remote():
    run_node(r'''
begin();input('local competing edit');responses.push({ok:false,reason_code:'doc_revision_mismatch'});
assert.equal(await ctx.docEditorFlush(),false);assert.equal(s().blocked,true);
input('keep editing local');assert.equal(await ctx.docEditorFlush(),false);assert.equal(calls.length,1);
assert.equal(s().content,'keep editing local');assert.equal(s().document.revision,1);
assert.equal(await ctx.docEditorLeave(),false);clearTimeout(s().timer);
''')


def test_delete_waits_for_save_then_removes_without_late_resurrection():
    run_node(r'''
begin();let release;
ctx.apiFetch=async(url,options)=>{const payload=JSON.parse(options.body);calls.push({url,payload});
 if(url==='/api/docs')return new Promise(resolve=>release=()=>resolve({json:async()=>({ok:true,data:{...payload,revision:2}})}));
 return {json:async()=>({ok:true,data:{deleted:true}})};
};
input('last edit');const saving=ctx.docEditorFlush();const deleting=ctx.docEditorDelete();
assert.equal(calls.length,1);release();await saving;await deleting;
assert.deepEqual(calls.map(c=>c.url),['/api/docs','/api/docs/delete']);assert.equal(s(),null);assert.equal(renderCount,1);
assert.equal(vm.runInContext('docDrafts.size',ctx),0);
''')


def test_scope_change_prevents_late_save_paint_and_keeps_draft_scoped():
    run_node(r'''
begin();let release;
ctx.apiFetch=async(url,options)=>{const payload=JSON.parse(options.body);calls.push({url,payload});return new Promise(resolve=>release=()=>resolve({json:async()=>({ok:true,data:{...payload,revision:2}})}))};
input('org-a-only');const pending=ctx.docEditorFlush();scope='org-b';ctx.docEditorDetach();
begin({doc_id:'b',title:'B',content:'org-b',revision:4});const current=s();release();assert.equal(await pending,false);
assert.equal(s(),current);assert.equal(s().content,'org-b');assert.equal(vm.runInContext('docEditing.doc_id',ctx),'b');
assert.equal(calls.length,1);assert.equal(calls[0].payload.org_id,'org-a');assert.equal(vm.runInContext('docDrafts.size',ctx),1);
''')


def test_document_metadata_is_truthful_and_read_mode_retains_content():
    run_node(r'''
const markup=begin();assert(markup.includes('<h1 class="lib-doc-title">'));assert(markup.includes('real-author'));
/* Linger room-document-actions.tsx：编辑/阅读是 ActionMenu 的两项，不是单按钮循环。
   所以点 #docMode 先开菜单，再点「阅读」/「编辑」项。 */
await $('#docMode').onclick();
assert.equal($('#docMode').getAttribute('aria-expanded'),'true');
const menu=ctx.document.lastMenu;assert(menu,'docMode must open a menu');
await menu.querySelector('[data-doc-mode="read"]').onclick();
assert.equal($('#docBody').readOnly,true);assert.equal($('#docTitle').readOnly,true);
assert.equal($('#docModeLabel').textContent,'阅读模式');
await $('#docMode').onclick();
await ctx.document.lastMenu.querySelector('[data-doc-mode="edit"]').onclick();
assert.equal($('#docBody').readOnly,false);assert.equal($('#docBody').value,'Body');
assert.equal($('#docModeLabel').textContent,'编辑模式');
ctx.docEditorDetach();const unknown=begin({doc_id:'a',title:'T',content:'B',revision:1});assert(!unknown.includes('作者：'));
''')


CONNECTORS = r'''
const fs=require('fs'),vm=require('vm'),assert=require('assert');
const html=fs.readFileSync(process.argv[1],'utf8');
const transport=html.slice(html.indexOf('async function loadApps(force){'),html.indexOf('/* 应用管理对话框',html.indexOf('async function loadApps(force){')));
const logoSource=html.slice(html.indexOf('const APP_LOGO_SLUG={'),html.indexOf('const APP_LOGO={'));
let scope='org-a',calls=0,skeletons=0,pending=null;
const category={dataset:{connFilter:'mail'}};
const box={innerHTML:'',querySelectorAll(selector){return selector==='[data-conn-filter]'?[category]:[]}};
const only={};
const data={catalog:[{id:'a',name:'Mail',group:'mail',connected:true},{id:'b',name:'Other',group:'other'}],channels:[]};
const ctx={console,window:{},$:sel=>sel==='#appsBody'?box:only,libraryScopeKey:()=>scope,orgId:()=>scope,
 APP_GROUPS:[['mail','Mail'],['other','Other']],APP_SUMMARY:{},APP_LOGO:{},esc:String,openConnManage(){},
 skCards(){skeletons++;return '<skeleton>'},
 async apiFetch(){calls++;if(pending)return pending;return {json:async()=>({ok:true,data})}}};
vm.createContext(ctx);vm.runInContext(logoSource,ctx);vm.runInContext("let appsLoaded=false,appsScope='',appsRead=0,appsFilter='all',appsConnectedOnly=false;"+transport,ctx);
'''


def test_connector_filters_use_cache_and_scope_changes_refetch():
    run_node(r'''
await ctx.loadApps();assert.equal(calls,1);assert.equal(skeletons,1);
category.onclick();only.onclick();assert.equal(calls,1);assert.equal(skeletons,1);assert(box.innerHTML.includes('Mail'));assert(!box.innerHTML.includes('>Other</span>'));
scope='org-b';await ctx.loadApps();assert.equal(calls,2);assert.equal(skeletons,2);
await ctx.loadApps(true);assert.equal(calls,3);
''', CONNECTORS)


def test_connector_response_from_old_scope_cannot_replace_current_catalog():
    run_node(r'''
let release;pending=new Promise(resolve=>release=resolve);const old=ctx.loadApps();
scope='org-b';pending=null;await ctx.loadApps();
release({json:async()=>({ok:true,data:{catalog:[{id:'stale',name:'PRIVATE OLD SCOPE',group:'mail'}],channels:[]}})});await old;
assert.equal(calls,2);assert(!JSON.stringify(ctx.window.__connCatalog).includes('PRIVATE OLD SCOPE'));
assert(!box.innerHTML.includes('PRIVATE OLD SCOPE'));
''', CONNECTORS)


def test_model_pill_preserves_separate_effort_and_hides_unknown_effort():
    run_node(r'''
let cfg={model:'GPT-5.6-Terra',effort:'medium'};
const nodes={'#chatModel':{},'#chatModelLabel':{},'#chatModelEffort':{}};
const ctx={$:key=>nodes[key],window:{},managedWorkspace:null,loadApiCfg:()=>cfg};vm.createContext(ctx);
vm.runInContext(html.slice(html.indexOf('const REASONING_EFFORT_TEXT='),html.indexOf('function openModelPicker(')),ctx);
ctx.composerModelPaint();assert.equal(nodes['#chatModelLabel'].textContent,'GPT-5.6-Terra');
assert.equal(nodes['#chatModelEffort'].textContent,'中');assert.equal(nodes['#chatModelEffort'].hidden,false);
cfg.effort='';ctx.composerModelPaint();assert.equal(nodes['#chatModelEffort'].hidden,true);
cfg.effort='credential-not-an-effort';ctx.composerModelPaint();assert.equal(nodes['#chatModelEffort'].hidden,true);
for(const [value,expected] of Object.entries({none:'无',low:'低',medium:'中',high:'高',xhigh:'超高',max:'最高',ultra:'极限'}))assert.equal(ctx.reasoningEffortText(value),expected);
''', r"const fs=require('fs'),vm=require('vm'),assert=require('assert');const html=fs.readFileSync(process.argv[1],'utf8');")

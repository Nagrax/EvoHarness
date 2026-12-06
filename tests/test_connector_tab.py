"""The connector header has one application tab; work views remain available."""
from html.parser import HTMLParser
from pathlib import Path
import subprocess


def test_connector_header_removes_only_workbench_tab():
    class Page(HTMLParser):
        def __init__(self):
            super().__init__()
            self.tabs = []
            self.ids = {}
            self.in_header = False

        def handle_starttag(self, tag, attrs):
            attrs = dict(attrs)
            if attrs.get('id') == 'appFrameBar':
                self.in_header = True
            if attrs.get('id') == 'mobileDock':
                self.in_header = False
            if 'id' in attrs:
                self.ids[attrs['id']] = attrs
            if self.in_header and tag == 'button' and attrs.get('role') == 'tab':
                self.tabs.append(attrs.get('data-view'))

    page = Page()
    page.feed((Path(__file__).resolve().parents[1] / 'frontend/index.html').read_text(encoding='utf-8'))
    assert page.tabs == ['apps']
    assert 'hidden' in page.ids['pnHome']
    assert {'homeView', 'workView', 'approvalView'} <= page.ids.keys()


def test_connector_details_show_only_verified_states_without_fake_actions():
    """连接器弹窗只说真话：状态如实、只给真实存在的授权入口。

    2026-12-05 按 Linger connected-apps-page.tsx / app-manage-dialog.tsx 重写
    （400px 居中、头部 logo +「连接 {应用}」+ ×、Esc 关闭并还焦点）。
    除飞书渠道外这台服务器没有真实 OAuth 接入，弹窗如实说明，不出现断开/伪装
    授权的入口；飞书凭据已配置且未连接时，给出真实走 /api/auth/feishu/start
    的「去飞书授权」按钮（这是 U-10 修的真实缺口）。
    """
    frontend = Path(__file__).resolve().parents[1] / 'frontend/index.html'
    script = r"""
const fs=require('fs'),vm=require('vm'),assert=require('assert');
const html=fs.readFileSync(process.argv[1],'utf8');
const logoSource=html.slice(html.indexOf('const APP_LOGO_SLUG={'),html.indexOf('const APP_LOGO={'));
const source=html.slice(html.indexOf('function openConnManage('),html.indexOf('/* ── 工作区账号的显示名'));
const appended=[], listeners=[], els={};
let currentDialog=null;
function el(id){const o={id:id,className:'',_html:'',disabled:false,textContent:'',onclick:null,
 addEventListener(){},remove(){this.removed=true},setAttribute(){},focus(){this.focused=true},querySelector(){return null}};
 Object.defineProperty(o,'innerHTML',{get(){return o._html+(o.parts?o.parts.map(p=>p._html).join(''):'')},set(v){o._html=v}});
 return o}
function $(sel){if(!sel||sel[0]!=='#')return null;const id=sel.slice(1);if(!els[id]){
  els[id]=el(id);
  if(currentDialog&&(id==='appManageBody'||id==='appManageFoot'||id==='appManageTitle'))currentDialog.parts.push(els[id]);
 }return els[id]}
const document={createElement:()=>{const d=el('dialog');d.parts=[];
 currentDialog=d;for(const k in els)delete els[k];return d},body:{appendChild(x){appended.push(x)}},
 addEventListener(t,f){listeners.push(f)},
 removeEventListener(t,f){const i=listeners.indexOf(f);if(i>=0)listeners.splice(i,1)},
 activeElement:{focus(){this.focused=true}}};
const ctx={window:{__connCatalog:[{id:'feishu',name:'飞书',state:'configured_unverified',connected:false}]},
 document,APP_LOGO:{},APP_SUMMARY:{feishu:'群消息与会议'},esc:String,$:$,
 fetchJson:async()=>({ok:false}),toast(){},loadApps(){},localStore:{getItem(){return null}},
 CONN_EYE:'<svg></svg>',CONN_EYE_OFF:'<svg></svg>',
 setInterval:()=>0,clearInterval:()=>{}};
vm.createContext(ctx);vm.runInContext(logoSource,ctx);vm.runInContext(source,ctx);
ctx.openConnManage('feishu');
const first=appended[0].innerHTML;
assert.equal(appended[0].className,'conn-dialog-mask');
assert.match(first,/role="dialog" aria-modal="true" aria-label="连接 飞书"/);
assert.match(first,/飞书凭据已配置，尚未验证授权。/);
assert.match(first,/id="connAuthorize"[^>]*>去飞书授权</,'feishu must offer the real authorize entry');
assert.doesNotMatch(first,/已接入|connDisconnect|Composio|一键授权/);
assert.equal(listeners.length,1,'Escape listener must be installed');
listeners[0]({key:'Escape',stopPropagation(){}});
assert.equal(listeners.length,0,'Escape must remove the listener');
assert(document.activeElement.focused,'focus must return to the opener');
assert(appended[0].removed,'Escape must close the dialog');
ctx.window.__connCatalog[0].state='not_configured';ctx.openConnManage('feishu');
assert.match(appended[1].innerHTML,/FEISHU_APP_ID/,'missing credentials must be named truthfully');
assert.match(appended[1].innerHTML,/id="connAuthorize"/);
ctx.window.__connCatalog[0].state='connected';ctx.window.__connCatalog[0].connected=true;ctx.openConnManage('feishu');
assert.doesNotMatch(appended[2].innerHTML,/connAuthorize/,'connected feishu has nothing left to authorize');
ctx.window.__connCatalog.push({id:'gmail',name:'Gmail',state:'not_configured',connected:false});
ctx.openConnManage('gmail');
assert.doesNotMatch(appended[3].innerHTML,/connAuthorize/,'only feishu has a non-Composio authorize entry');
assert.match(appended[3].innerHTML,/Composio API 密钥/,'non-feishu apps must offer the Composio key form');
assert.match(appended[3].innerHTML,/id="connKeyInput"/);
assert.doesNotMatch(appended[3].innerHTML,/还没有接入这台服务器/,'Composio apps are connectable, so that copy is a lie');
"""
    result = subprocess.run(['node', '-e', script, str(frontend)], capture_output=True,
                            encoding='utf-8', timeout=30)
    assert result.returncode == 0, result.stderr


def test_feishu_authorize_button_runs_the_real_oauth_flow():
    """「去飞书授权」必须真的走 /api/auth/feishu/start 的 OAuth，不是假按钮。

    授权窗口用 postMessage 把 {type:'evo.feishu.login',ok:true} 送回；成功后关窗、
    提示、并以 loadApps(true) 重拉目录，让卡片状态从「未验证」变成已连接。
    """
    frontend = Path(__file__).resolve().parents[1] / 'frontend/index.html'
    script = r"""
const fs=require('fs'),vm=require('vm'),assert=require('assert');
const html=fs.readFileSync(process.argv[1],'utf8');
const logoSource=html.slice(html.indexOf('const APP_LOGO_SLUG={'),html.indexOf('const APP_LOGO={'));
const source=html.slice(html.indexOf('function openConnManage('),html.indexOf('/* ── 工作区账号的显示名'));
const appended=[], els={}, calls=[], toasts=[], reloads=[], opened=[];
let messageListener=null;
function el(id){return {id:id,className:'',innerHTML:'',disabled:false,textContent:'',onclick:null,
 addEventListener(){},remove(){this.removed=true},setAttribute(){},focus(){this.focused=true},querySelector(){return null}}}
function $(sel){if(!sel||sel[0]!=='#')return null;const id=sel.slice(1);if(!els[id])els[id]=el(id);return els[id]}
const document={createElement:()=>el('dialog'),body:{appendChild(x){appended.push(x)}},
 addEventListener(){},removeEventListener(){},activeElement:{focus(){this.focused=true}}};
const ctx={window:{__connCatalog:[{id:'feishu',name:'飞书',state:'configured_unverified',connected:false}],
  open(url){opened.push(url);return {closed:false}},
  addEventListener(t,f){if(t==='message')messageListener=f},
  removeEventListener(t,f){if(t==='message'&&messageListener===f)messageListener=null}},
 document,APP_LOGO:{},APP_SUMMARY:{},esc:String,$:$,
 fetchJson:async(u)=>{calls.push(u);
   if(u.indexOf('/api/auth/feishu/status')>=0)return {ok:true,data:{ready:true,app_id:'cli_x'}};
   if(u.indexOf('/api/auth/feishu/start')>=0)return {ok:true,data:{authorize_url:'https://accounts.feishu.cn/open-apis/authen/v1/authorize?state=s1'}};
   throw new Error('unexpected '+u)},
 toast(m){toasts.push(m)},loadApps(force){reloads.push(force)},localStore:{getItem(){return null}},
 setInterval:()=>0,clearInterval:()=>{}};
vm.createContext(ctx);vm.runInContext(logoSource,ctx);vm.runInContext(source,ctx);
(async()=>{
  ctx.openConnManage('feishu');
  assert(els.connAuthorize,'authorize button element must be resolved');
  await els.connAuthorize.onclick();
  assert.deepEqual(calls,['/api/auth/feishu/status','/api/auth/feishu/start'],'must ask the server for the real authorize URL');
  assert.equal(opened.length,1,'must open the feishu OAuth page');
  assert(/accounts\.feishu\.cn/.test(opened[0]),'must open the server-provided authorize_url');
  assert(messageListener,'must listen for the callback postMessage');
  messageListener({data:{type:'evo.feishu.login',ok:true}});
  assert(appended[0].removed,'success must close the dialog');
  assert.deepEqual(toasts,['飞书已授权']);
  assert.deepEqual(reloads,[true],'must reload the catalog so the card flips to connected');
})().catch(e=>{console.error(e);process.exit(1)});
"""
    result = subprocess.run(['node', '-e', script, str(frontend)], capture_output=True,
                            encoding='utf-8', timeout=30)
    assert result.returncode == 0, result.stderr

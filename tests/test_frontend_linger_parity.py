"""前端对齐 Linger 0.2.0 的回归（2026-12-05 第 1 轮；用户在线上报的 U-01 ~ U-12）。

每一组断言对应一个线上实测的缺陷：按钮点了没反应、点了跳到别的页面、弹窗不在正中、
内部 ID 当名字显示。这里锁的是源码结构——入口存在、落到正确的处理函数、不再留有指向
别处的旧链接；弹窗居中另有一条真实 Chromium 的布局断言。
工作区账号的后端半边见 tests/test_workspace_library_access.py。
"""
from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
FRONTEND = REPO / "frontend" / "index.html"


def _t() -> str:
    return FRONTEND.read_text(encoding="utf-8")


def _once(text: str, selector: str) -> None:
    """同选择器只许定义一次：多套规则互相覆盖会让"改了没生效"难以排查。"""
    assert text.count(selector + "{") == 1, f"{selector} 定义了 {text.count(selector + '{')} 次"


def _block(text: str, start: str, end: str) -> str:
    at = text.index(start)
    return text[at:text.index(end, at)]


# ── 账号菜单与设置入口（U-09：点「账号管理」跳到别的页面） ──

def test_settings_entry_opens_the_settings_page_and_cannot_navigate_away():
    t = _t()
    # 顶栏入口是按钮，不是指向登录页的链接（旧写法中键 / 新标签页打开仍会跳走）
    assert '<button id="workspaceAccount" class="btn btn-sm" type="button" hidden>账号</button>' in t
    assert "<a id=\"workspaceAccount\"" not in t
    assert "$('#workspaceAccount').onclick=()=>openAccountSettings();" in t
    assert "$('#workspaceAccount').textContent='设置';" in t
    # 账号菜单的「设置」同样就地打开
    assert '<button class="am-item" data-am="settings">设置</button>' in t
    assert "if(key==='settings'){openAccountSettings()}" in t
    # 旧的身份弹窗入口不得再从「设置」触达
    menu = _block(t, "menu.id='accountMenu';", "function updateRailIdentity")
    assert "openIdentity(" not in menu and "/workspace/access" not in menu.split("if(key==='logout')")[0]


def test_settings_is_a_full_page_view_with_linger_layout():
    t = _t()
    assert "const VIEWS=['home','apps','chat','approvals','work','org','goals','knowledge','skills','daily','settings'];" in t
    assert "settings:'#/settings'" in t and "settings:'chat'};" in t
    assert "if(v==='settings')renderAccountSettings();" in t
    assert "if(v==='settings')document.querySelectorAll('.rail-item.on')" in t
    # Linger settings-page：左侧 228px 导航列 + 右侧内容列；窄屏改为上下排
    assert 'body[data-view="settings"] #settingsView{display:flex;flex-direction:row}' in t
    assert ".set-nav{flex:none;width:228px;" in t
    assert "@media (max-width:760px){" in t and 'body[data-view="settings"] #settingsView{flex-direction:column}' in t
    # 设置页是整页视图：右栏（Agent 侧栏）不参与布局，否则会把设置内容挤到右边
    assert 'body[data-view="settings"] #rpanel{display:none}' in t
    # Linger 0.2.1 实测导航 6 项：账号/电脑/模型/手机/语音/语言（33px 高、14px 图标、228px 栏宽）；
    # 工作区多一个「组织」。不能只有 profile/org 两项，那是自创布局。
    nav = _block(t, "const SET_NAV=[", "function setPageHead")
    for key, label in (
        ("account", "账号"),
        ("computer", "电脑"),
        ("model", "模型"),
        ("phone", "手机"),
        ("voice", "语音"),
        ("language", "语言"),
    ):
        assert f"['{key}','{label}'," in nav, key
    assert "data-set-sec=\"'+it[0]+'\"" in t
    # 账号页必须有 Linger 的三张 API 密钥卡，而不是一句说明
    for provider in ("Composio", "Soniox", "xAI"):
        assert provider in t, provider


def test_account_menu_is_anchored_to_the_avatar_like_linger():
    """Linger 0.2.0 实测：账号菜单固定定位、232px 宽、左缘对齐头像、底边贴在头像上方。"""
    t = _t()
    _once(t, ".account-menu")
    assert ".account-menu{position:fixed;z-index:100;width:232px;" in t
    menu = _block(t, "menu.id='accountMenu';", "function updateRailIdentity")
    assert "menu.style.left=Math.round(rect.left)+'px';" in menu
    assert "menu.style.bottom=Math.max(10,Math.round(window.innerHeight-rect.top+4))+'px';" in menu
    # 菜单里的副标题是组织名，不是主体 ID
    assert "managedWorkspace?esc(orgDisplayName(orgId()))" in menu


# ── Wiki 集合页（U-06：「查看全部」跳错、返回跳到连接器、人物与公司同一界面） ──

def test_wiki_view_all_leads_to_a_collection_page_for_each_section():
    t = _t()
    # 五个分区各自有「查看全部」，目标就是各自的集合页
    assert set(re.findall(r"wikiSectionHead\('[^']+',[^,]+,'([a-z]+)'\)", t)) == {
        "daily", "projects", "topics", "people", "companies"}
    for kind in ("daily", "projects", "topics", "people", "companies"):
        assert kind + ":{title:" in t, kind
    head = _block(t, "function wikiSectionHead(", "/* Wiki 里的日报卡")
    assert "data-wiki-go=\"'+esc(hash)+'\">查看全部" in head
    # 计数胶囊恒显示（0 也显示）
    assert "+'<span class=\"section-count\">'+(count||0)+'</span></h2>'" in head
    assert "box.querySelectorAll('[data-wiki-go]').forEach(b=>b.onclick=()=>openWikiCollection(b.dataset.wikiGo));" in t
    # 旧的跳转目标（已删除的工作项列表 / 组织页 / 连接器）不得回潮
    assert "data-wiki-go=\"'#/" not in t and "data-wiki-go=\"#/" not in t


def test_wiki_collection_renders_named_cards_and_returns_to_wiki():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for frontend JavaScript")
    script = r'''
const fs=require('fs'),vm=require('vm'),assert=require('assert');
const html=fs.readFileSync(process.argv[1],'utf8');
const block=(start,end)=>html.slice(html.indexOf(start),html.indexOf(end,html.indexOf(start)));
const nodes={},opened=[];const $=id=>nodes[id]||(nodes[id]={innerHTML:'',textContent:'',value:'',style:{},onclick:null,oninput:null,querySelectorAll(){return []}});
const ctx={$,window:{__wikiIndex:{members:[{name:'张三',position:'验收'},{name:'李四',position:'成员'}],companies:[{title:'质量验收组'}],projects:[{id:7,title:'巡检',display:{next_action:'继续'}}],topics:[{id:8,title:'阻塞项',display:{next_action:''}}]}},
 esc:s=>String(s).replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;').replaceAll('"','&quot;'),
 entityHue:()=>'',initialsText:s=>String(s).slice(0,1),ICONS:{folder:'<svg></svg>'},nextActionLabel:s=>s||'',
 openWorkDrawer:id=>opened.push(id),wikiDailyCard:()=>'',bindWikiDailyCards(){},toast(){}};
vm.createContext(ctx);
vm.runInContext(block('let wikiCollection=null;','/* ── 技能清单（工作区账号）')+block('function wikiSectionHead(','/* Wiki 里的日报卡'),ctx);
assert.equal(ctx.wikiSectionHead('人物',2,'people').includes('data-wiki-go="people"'),true);
assert.equal(ctx.wikiSectionHead('项目',0,'projects').includes('<span class="section-count">0</span>'),true);
ctx.wikiCollectionHead(true);assert.equal(nodes['#wikiHomeTabs'].style.display,'none');
ctx.wikiCollectionHead(false);assert.equal(nodes['#wikiHomeTabs'].style.display,'');
ctx.showWikiCollection('people');
const body=nodes['#dyBody'].innerHTML;
assert(body.includes('id="wikiColBack"'));assert(body.includes('2 位人物'));assert(body.includes('placeholder="搜索人物"'));
assert(nodes['#wikiColBack'].onclick===ctx.closeWikiCollection);
const cards=nodes['#wikiColList'].innerHTML;
assert(cards.includes('<div class="person-card static-card">')&&cards.includes('张三')&&cards.includes('验收'));
assert(!cards.includes('<button'),'人物卡不可点击');
nodes['#wikiColSearch'].value='张';nodes['#wikiColSearch'].oninput();
const filtered=nodes['#wikiColList'].innerHTML;assert(filtered.includes('张三')&&!filtered.includes('李四'));
nodes['#wikiColSearch'].value='不存在';nodes['#wikiColSearch'].oninput();
assert(nodes['#wikiColList'].innerHTML.includes('没有与“不存在”匹配的人物。'));
// 真实 DOM 里换页会重建搜索框；这里的桩节点复用，手动清空
nodes['#wikiColSearch'].value='';
ctx.showWikiCollection('companies');assert(nodes['#dyBody'].innerHTML.includes('1 家公司')&&nodes['#wikiColList'].innerHTML.includes('质量验收组'));
assert(nodes['#wikiColList'].innerHTML.includes('static-card')&&!nodes['#wikiColList'].innerHTML.includes('<button'),'公司卡不可点击');
ctx.showWikiCollection('projects');assert(nodes['#wikiColList'].innerHTML.includes('data-wiki-task="7"'));
const before=nodes['#dyBody'].innerHTML;ctx.openWikiCollection('nothing');
assert.equal(nodes['#dyBody'].innerHTML,before,'未知集合不进入集合页');
'''
    result = subprocess.run([node, "-e", script, str(FRONTEND)], capture_output=True,
                            text=True, encoding="utf-8", timeout=30)
    assert result.returncode == 0, result.stderr


def test_wiki_profile_tab_shows_the_empty_state_instead_of_raw_identity():
    t = _t()
    profile = _block(t, "async function renderWikiProfile(box){", "function wikiSourceRows(")
    assert "你的个人资料还没有生成。" in profile and 'id="wpAddSource">添加来源</button>' in profile
    assert 'class="wp-infobox"' in profile and "accountDisplayName()" in profile and "orgDisplayName(org)" in profile
    # 名字与组织名都来自账号资料，不再拼主体 / 租户 / 空间 ID
    assert "id.tenant" not in profile and "id.owner" not in profile and ".space" not in profile
    assert "未设置工作台身份" not in profile
    # Linger wiki-profile-sources.tsx：点「添加来源」打开 AccountMoreDialog（账号/文件/其他 AI），
    # 不跳路由。之前跳到连接器页是自创行为（m06158 第 4 条）。
    assert "const go=()=>openAddSourceDialog();" in profile, "「添加来源」应打开来源对话框"
    dialog = _block(t, "function openAddSourceDialog(tab){", "function addSourcePaint(){")
    for tab, label in (("accounts", "账号"), ("files", "文件"), ("ai", "其他 AI")):
        assert f'data-add-tab="{tab}">{label}</button>' in dialog, tab


# ── 连接器（U-10：点「应用」弹窗与 Linger 不一致、留着空的网页搜索分类） ──

def test_connector_cards_open_a_centered_dialog_and_empty_groups_are_not_shown():
    t = _t()
    assert "<button class=\"conn-connect\" data-conn-connect=\"'+esc(a.id)+'\">'+(a.connected?'管理':'连接')+'</button>" in t
    assert "box.querySelectorAll('[data-conn-app]').forEach(b=>b.onclick=()=>openConnManage(b.dataset.connApp));" in t
    assert "box.querySelectorAll('[data-conn-connect]').forEach(b=>b.onclick=e=>{\n    e.stopPropagation();\n    openConnManage(b.dataset.connConnect);\n  });" in t
    dialog = _block(t, "function openConnManage(appId){", "function orgDisplayName(")
    assert "dialog.className='conn-dialog-mask';" in dialog
    # 2026-12-06：对话框补上可访问名（Linger app-manage-dialog 的标题就是「连接 {app}」），
    # 原来只有 role/aria-modal，读屏念不出是哪个应用。
    assert ('<div class="conn-dialog app-manage-dialog" role="dialog" aria-modal="true" '
            'aria-label="连接 \'+esc(app.name)+\'">') in dialog
    assert 'id="connDialogClose" aria-label="关闭"' in dialog and 'id="connDialogCancel">取消' in dialog
    assert "尚未验证授权" in dialog
    # Linger connect-app-flow.tsx：没配 Composio 密钥时弹的就是「Composio API 密钥」表单，
    # 保存到 POST /api/connectors/composio/key 加密存储；不是一句「没接入」的死说明。
    assert 'id="connKeyInput" class="conn-key-input" type=' in dialog
    assert 'placeholder="粘贴 API 密钥"' in dialog
    assert "Composio API" in dialog and "Read All" in dialog and "Write All" in dialog
    assert "/api/connectors/composio/key" in dialog
    # 目录里没有 web-search 应用，就不画这个分类：页签、说明块、样式一起不出现
    # （2026-12-05 实测：后端 catalog 无该组，却留着「网页搜索」h2 + 一段说明）
    assert "网页搜索" not in t
    assert "conn-websearch" not in t
    assert "web-search" not in t
    for selector in (".conn-connect", ".conn-dialog", ".conn-dialog-mask"):
        _once(t, selector)
    assert ".conn-dialog-mask{position:fixed;inset:0;z-index:80;display:grid;place-items:center;" in t
    assert ".conn-dialog{width:min(400px,calc(100vw - 40px));" in t and ".conn-dialog-head .spacer{flex:1}" in t


# ── 语音（U-08：消息框被改、原本可以语音输入） ──

def test_voice_button_is_visible_and_explains_when_transcription_is_off():
    t = _t()
    assert '<button id="chatMic" aria-label="开启语音模式"' in t
    assert '<button class="send" id="send" aria-label="发送消息">' in t
    start = _block(t, "function voiceStart(", "function voiceStop(")
    assert "if(managedWorkspace&&!window._voiceEnabled){openVoiceDialog();return}" in start
    assert "window._voiceEnabled=!!j.voice_transcription;" in t
    request = _block(t, "async function voiceRequest(", "function grantLabel(")
    assert "url:'/api/access/voice/transcribe'" in request and "audioBlobToWav(blob)" in request
    assert "url:'/api/voice/transcribe'" in request, "本地身份模式仍走宿主接口"
    # 工作区模式下不再把麦克风藏起来（旧实现：进入工作区时 mic.hidden=true）
    assert "mic.hidden=true" not in t


# ── 随手记（U-01） ──

def test_pocket_note_uses_linger_copy_and_leaves_the_page_breathing_room():
    t = _t()
    assert "placeholder=\"想到什么就记下来。明天会换一页新的。\"" in t
    assert "<p class=\"note-title\">今天 · '+noteDateText()+'</p>" in t
    assert 'aria-label="全部笔记"' in t and 'aria-label="关闭笔记"' in t
    assert ".note-panel-head{display:flex;align-items:center;gap:10px;padding:12px 12px 4px 20px;flex:none}" in t
    assert ".note-panel-body{position:relative;flex:1;min-height:0;overflow-y:auto;padding:6px 20px 64px}" in t
    assert ".note-area{flex:1;width:100%;min-height:180px;resize:none;border:0;background:transparent;padding:10px 0 0;" in t


# ── 技能页（U-03 右栏技能加载失败、U-05 无法导入、U-12 右上角无意义控件） ──

def test_skills_page_lists_account_skills_and_offers_import():
    t = _t()
    assert '<button class="btn btn-pri btn-sm" id="skImport" type="button" hidden>导入技能</button>' in t
    assert "$('#skImport').onclick=()=>openSkillImport();" in t
    assert "$('#skOrg').hidden=true;$('#skRefresh').hidden=true;$('#skImport').hidden=false;" in t
    assert "if(managedWorkspace)return renderManagedSkills(data,box);" in t
    listing = _block(t, "async function fetchSkillsList(){", "/* ── 设置页")
    assert "apiFetch('/api/work/skills?'" in listing and "if(!org)return [];" in listing
    assert "apiFetch('/api/skills')" in listing, "本地身份模式仍读宿主清单"
    form = _block(t, "function openSkillImport(){", "function openVoiceDialog(){")
    assert "apiFetch('/api/access/skills/import'" in form
    # v 标志下未转义的连字符是非法正则，浏览器会整条忽略 pattern
    assert 'pattern="[a-z0-9][a-z0-9\\\\-]*"' in form
    assert 'maxlength="48"' in form
    # 宿主 /api/skills 只剩两处调用：技能页的 legacy 分支与 fetchSkillsList 的本地分支；
    # 右栏技能清单与技能选择器都改走 fetchSkillsList（工作区账号不再请求宿主接口）
    assert t.count("apiFetch('/api/skills')") == 2
    assert t.count("fetchSkillsList()") - t.count("function fetchSkillsList()") == 2


def test_skill_import_pattern_compiles_under_the_v_flag():
    """Chromium 用 /v 编译 pattern 属性。属性写在 JS 单引号字符串里，源文件少写一个
    反斜杠，求值后就是裸连字符 → 浏览器报 Invalid character class 并整条忽略 pattern，
    用户填什么都能提交（后端才拒）。这里按真实求值路径编译一次。"""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for frontend JavaScript")
    script = r'''
const fs=require('fs'),vm=require('vm'),assert=require('assert');
const html=fs.readFileSync(process.argv[1],'utf8');
const block=(start,end)=>html.slice(html.indexOf(start),html.indexOf(end,html.indexOf(start)));
const ctx={};vm.createContext(ctx);
const form=block('function openSkillImport(){','function openVoiceDialog(){');
// 真正执行 openSkillImport，用假 DOM 接住 mask.innerHTML
// （Escape 关闭 + 焦点归还用到 document.activeElement / addEventListener / removeEventListener）
const mask={innerHTML:'',className:'',id:'',addEventListener(){},querySelector(){return null},querySelectorAll(){return []},remove(){}};
ctx.document={createElement(){return mask},body:{appendChild(){}},
  activeElement:null,addEventListener(){},removeEventListener(){}};
ctx.$=(sel)=>{
  const el={value:'',focus(){},setSelectionRange(){},hidden:false,disabled:false,
    textContent:'',querySelectorAll:()=>[],dataset:{},addEventListener(){},remove(){}};
  el.elements={name:{value:'',focus(){}},description:{value:''},content:{value:''}};
  el.requestSubmit=()=>{};
  el.value=sel==='#skSpace'?'space-1':'';
  return el;
};
ctx.toast=()=>{};
vm.runInContext(form,ctx);
ctx.openSkillImport();
const m=/pattern="([^"]*)"/.exec(mask.innerHTML);
assert(m,'pattern attribute missing: '+mask.innerHTML.slice(0,200));
for(const flag of ['u','v']) new RegExp(m[1],flag);
// HTML 的 pattern 属性是整串匹配，RegExp.test 不是：按属性语义补上锚点再判行为
const anchored=new RegExp('^(?:'+m[1]+')$','v');
assert(anchored.test('weekly-report'),'kebab-case name must validate');
assert(!anchored.test('Bad Name'),'uppercase and spaces must be rejected');
assert(!anchored.test('-lead'),'leading hyphen must be rejected');
assert(!anchored.test(''),'empty must be rejected');
'''
    result = subprocess.run([node, "-e", script, str(FRONTEND)], capture_output=True,
                            text=True, encoding="utf-8", timeout=30)
    assert result.returncode == 0, result.stderr


# ── 会议（U-14：工作区账号点「会议」→ 右栏 404；行点击没有详情可展开） ──

def test_meeting_button_only_opens_the_recording_window():
    """Linger 的「会议」只有右上角浮动录音窗口（recording-window.tsx），没有右栏页签。

    2026-12-05 实测：点「会议」会同时开录音浮窗与右栏「会议」页签，页签在工作区模式下
    请求 /api/meetings 得到 404（宿主专属路由），列表行点击也没有详情可展开。
    """
    t = _t()
    assert "if(_quickMeeting)_quickMeeting.onclick=()=>{openMeetingWindow()};" in t
    assert "rpOpenTab('meeting')" not in t
    assert "meeting:'会议'" not in t
    assert "data-meeting=" not in t
    assert "renderRpMeetingPane" not in t
    # /api/meetings 现在在工作区白名单里：资料库「会议」页签与侧栏会议组都读真实数据。
    # 资料库页签按 Linger 的三档范围（今天 / 过去 7 天 / 全部会议）动态取 days，
    # 侧栏会议组固定取 7 天 —— 两处都必须真的打到 /api/meetings。
    assert t.count("fetchJson('/api/meetings?days=") == 2
    assert "fetchJson('/api/meetings?days=7')" in t, "侧栏会议组仍要固定查 7 天"
    assert "const mtDays=mtRange==='today'?1:(mtRange==='all'?365:7);" in t, (
        "资料库会议页签要按范围换算 days")
    assert "managedWorkspace?null:await fetchJson('/api/meetings" not in t, (
        "工作区已经放行 /api/meetings，不能再按模式返回 null 假装没有数据源")
    # 资料库侧栏与页签：工作区模式没有数据源就不给入口
    assert """<button class="lib-side-heading'+(knMode==='meetings'?' on':'')+'" type="button" data-side-section="meetings" aria-expanded="'+meetOpen+'">""" in t


# ── 名称（U-11：原始 ID 当名字） ──

def test_grants_and_members_are_shown_in_words():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for frontend JavaScript")
    script = r'''
const fs=require('fs'),vm=require('vm'),assert=require('assert');
const html=fs.readFileSync(process.argv[1],'utf8');
const block=(start,end)=>html.slice(html.indexOf(start),html.indexOf(end,html.indexOf(start)));
const ctx={};vm.createContext(ctx);
vm.runInContext(block('function grantLabel(code){','/* ═══════════ 组织视图'),ctx);
assert.equal(ctx.grantLabel('work.execute'),'执行任务');assert.equal(ctx.grantLabel('work.approve'),'验收任务');
assert.equal(ctx.grantLabel('knowledge.read'),'读取知识');assert.equal(ctx.grantLabel('organization.manage'),'管理组织');
assert.equal(ctx.grantLabel('something.new'),'something.new','未知权限码原样显示，不丢信息');
const t=html;
for(const expected of ["(m.display_name||(m.principal_kind==='human'?'成员':'Agent'))","m.display_name||'成员'","profile?.display_name||member.display_name||'成员'"]){
  assert(t.includes(expected),expected);
}
'''
    result = subprocess.run([node, "-e", script, str(FRONTEND)], capture_output=True,
                            text=True, encoding="utf-8", timeout=30)
    assert result.returncode == 0, result.stderr
    t = _t()
    assert "function orgDisplayName(id){" in t and "function accountDisplayName(){" in t
    assert "((m.grants||[]).map(grantLabel).map(esc).join('、')||'—')" in t, "成员表的授权列走文案映射"


# ── 资料库「新建」菜单（U-04 成因之一：点「新建」像没反应） ──

def test_library_new_menu_is_a_positioned_dropdown():
    """菜单容器必须带定位类。此前只有 id，样式却写在 .kn-menu 上，菜单以 static 排到文档最底部
    （桌面 1440×900 落在 y=900 首屏之外，手机上压在底栏下面），用户看到的就是点了没反应。"""
    t = _t()
    handler = _block(t, "$('#docNew').onclick=()=>{", "$('#libraryTabs').addEventListener('click'")
    assert "m.id='knNewMenu';m.className='kn-menu';" in handler
    assert ".kn-menu{position:fixed;z-index:60;" in t
    assert "m.style.left=Math.max(8,Math.round(r.right-m.offsetWidth))+'px';" in handler
    assert "m.style.top=Math.round(r.bottom+4)+'px';" in handler


# ── 弹窗居中（U-02）：真实 Chromium 里的布局断言 ──

def test_task_dialog_and_connector_dialog_are_centered_in_the_viewport():
    node = shutil.which("node")
    chromium = Path("C:/Users/lenovo/AppData/Local/ms-playwright/chromium-1243/chrome-win64/chrome.exe")
    puppeteer = Path("D:/claudecode/scratch/btest/node_modules/puppeteer-core")
    if not node or not chromium.is_file() or not puppeteer.is_dir():
        pytest.skip("local Chromium and puppeteer are required for the layout check")
    script = r"""
const fs=require('fs'),assert=require('assert'),puppeteer=require(process.argv[2]);
async function measure(p){
  return p.evaluate(()=>{
   const c=el=>{const r=el.getBoundingClientRect();return {dx:Math.round(r.left+r.width/2-innerWidth/2),dy:Math.round(r.top+r.height/2-innerHeight/2)}};
   document.body.dataset.view='home';
   const task=document.getElementById('taskDraft');task.setAttribute('open','');
   const mask=document.createElement('div');mask.className='conn-dialog-mask';
   mask.innerHTML='<div class="conn-dialog" style="height:120px">x</div>';document.body.appendChild(mask);
   const box=mask.firstChild.getBoundingClientRect();
   const out={task:c(task),conn:c(mask.firstChild),blur:getComputedStyle(mask).backdropFilter,
     fits:box.right<=innerWidth&&box.left>=0&&box.top>=0&&box.bottom<=innerHeight};
   mask.remove();return out;
  });
}
(async()=>{
  const b=await puppeteer.launch({headless:true,executablePath:process.argv[3],args:['--no-sandbox']});
  try{
    for(const [width,height] of [[1440,900],[1024,768],[390,844]]){
      const p=await b.newPage();
      await p.setJavaScriptEnabled(false);
      await p.setViewport({width,height});
      await p.setContent(fs.readFileSync(process.argv[1],'utf8'));
      const result=await measure(p);
      assert.deepEqual(result.task,{dx:0,dy:0},'task dialog '+width+'x'+height);
      assert.deepEqual(result.conn,{dx:0,dy:0},'connector dialog '+width+'x'+height);
      assert(result.blur.startsWith('blur(') && result.fits,JSON.stringify(result));
      await p.close();
    }
  } finally { await b.close(); }
})().catch(e=>{console.error(e);process.exitCode=1});
"""
    result = subprocess.run([node, "-e", script, str(FRONTEND), str(puppeteer), str(chromium)],
                            capture_output=True, text=True, encoding="utf-8", timeout=120)
    assert result.returncode == 0, result.stderr


# ── 手机右栏浮层（巡检新发现 U-15：右栏一开就盖住顶栏胶囊与输入框，面板外无处可收） ──

def test_phone_right_panel_is_a_dismissible_sheet_instead_of_a_blind_overlay():
    """≤860px 的右栏是盖在聊天区上的 320px 浮层；没有遮罩时面板外没有任何地方能把它收起来。

    实测（390x844）：打开右栏后 #chatChip 的命中元素是面板里的 span.x、#input 的命中元素是
    div.agent-pane，而 #panelMask 仍是 display:none —— 点不到背后的控件，也点不到面板外面。
    """
    t = _t()
    # 遮罩只在「手机 + 聊天板块 + 右栏可见」时出现；桌面与其它板块不受影响
    assert ".rp-mask{display:none;position:fixed;inset:0;z-index:19;" in t
    assert '@media (max-width:860px){\n.app[data-board="chat"]:has(#rpanel:not([hidden])) .rp-mask{display:block}\n}' in t
    assert '<button class="rp-mask" id="rpMask" type="button" aria-label="收起侧栏"></button>' in t
    # 点遮罩 = 收起面板（与 #panelMask 收起左侧抽屉同一语义）
    assert "if(_rpMask)_rpMask.onclick=()=>{rpPanelOpen=false;rpShow()};" in t
    # 遮罩层级必须低于面板本身，否则面板自己被盖住
    mask_z = int(re.search(r"\.rp-mask\{display:none;position:fixed;inset:0;z-index:(\d+);", t).group(1))
    panel_z = int(re.search(r"@media \(max-width:860px\)\{\n\.rpanel\{position:absolute;inset:0 0 0 auto;z-index:(\d+);", t).group(1))
    assert mask_z < panel_z, f"遮罩 z-index({mask_z}) 必须低于右栏({panel_z})"


def test_phone_right_panel_leaves_the_controls_behind_it_tappable_and_dismissible():
    """真实 Chromium：390x844 打开右栏 → 胶囊与输入框被遮罩盖住但可点遮罩收起 → 收起后恢复可点。"""
    node = shutil.which("node")
    chromium = Path("C:/Users/lenovo/AppData/Local/ms-playwright/chromium-1243/chrome-win64/chrome.exe")
    puppeteer = Path("D:/claudecode/scratch/btest/node_modules/puppeteer-core")
    if not node or not chromium.exists() or not puppeteer.exists():
        pytest.skip("需要本机 node + ms-playwright chromium + puppeteer-core")
    script = r"""
const fs=require('fs'),assert=require('assert'),puppeteer=require(process.argv[2]);
(async()=>{const b=await puppeteer.launch({headless:true,executablePath:process.argv[3],args:['--no-sandbox']});
 try{
  const p=await b.newPage();await p.setJavaScriptEnabled(false);await p.setViewport({width:390,height:844,isMobile:true,hasTouch:true});
  await p.setContent(fs.readFileSync(process.argv[1],'utf8'));
  const out=await p.evaluate(()=>{
   const style=document.createElement('style');style.textContent='*{transition:none!important;animation:none!important}';document.head.appendChild(style);
   const q=(s)=>document.querySelector(s);
   const vis=(e)=>{const c=getComputedStyle(e);const r=e.getBoundingClientRect();return c.display!=='none'&&c.visibility!=='hidden'&&r.width>=2&&r.height>=2;};
   const hitAt=(x,y)=>{const top=document.elementFromPoint(x,y);return top?(top.id?'#'+top.id:'.'+String(top.className).split(/\s+/)[0]):'none';};
   // 没有脚本时 data-board / data-view 不会被写上；这里按真实运行态补上
   q('#app').dataset.board='chat';document.body.dataset.view='chat';
   const closed={mask:vis(q('#rpMask')),outside:hitAt(20,400)};
   q('#rpanel').hidden=false;
   const pr=q('#rpanel').getBoundingClientRect();
   const open={mask:vis(q('#rpMask')),panel:vis(q('#rpanel')),panelLeft:Math.round(pr.left),
     outside:hitAt(20,400),panelInside:hitAt(pr.left+pr.width/2,pr.top+pr.height/2)};
   return {closed,open};
  });
  assert.equal(out.closed.mask,false,'no mask while the panel is closed');
  assert.notEqual(out.closed.outside,'#rpMask','closed panel must not intercept clicks');
  assert.equal(out.open.panel,true,'panel is visible');
  assert.equal(out.open.mask,true,'mask must show while the panel floats over the chat');
  assert(out.open.panelLeft>0,'sheet is right-aligned, leaving a tappable strip on the left');
  assert.equal(out.open.outside,'#rpMask','left strip must hit the mask: '+out.open.outside);
  assert.notEqual(out.open.panelInside,'#rpMask','mask must sit below the panel');
  console.log(JSON.stringify(out));
 } finally { await b.close(); }
})().catch(e=>{console.error(e);process.exitCode=1});
"""
    result = subprocess.run([node, "-e", script, str(FRONTEND), str(puppeteer), str(chromium)],
                            capture_output=True, text=True, encoding="utf-8", timeout=120)
    assert result.returncode == 0, result.stderr


# ── 窄屏导航抽屉（巡检新发现 U-13：页头 ☰「导航」没有处理函数，会话列表 / 账号菜单在手机上够不着） ──

def test_phone_nav_button_opens_the_drawer_and_the_rail_travels_with_it():
    """Linger 0.2.0 手机实测：☰「打开 Room 导航」= 320px 抽屉 = 图标轨 + 会话列表，账号菜单在图标轨底部。

    此前 #chatNavBtn 只有标记没有处理函数，全文件也没有任何 setPanel(true) 调用，
    而 ≤700px 又把 .rail 整条 display:none —— 抽屉永远打不开。
    """
    t = _t()
    assert "if(_chatNavBtn)_chatNavBtn.onclick=()=>setPanel(true);" in t
    assert "if(_hideListBtn)_hideListBtn.onclick=()=>{if(compactNav.matches){setPanel(false,true);return}setChatHistory(false)};" in t
    assert "else if(it&&compactNav.matches)setPanel(false);" in t
    menu = _block(t, "function navigateFromMenu(event){", "$('#nav').addEventListener('click',navigateFromMenu);")
    assert "if(compactNav.matches)setPanel(false);" in menu, "在抽屉里切板块后收起抽屉"
    # ☰ 只在单栏布局（≤700px，列表栏是抽屉）出现
    assert ".ch-nav{display:none}\n@media (max-width:900px){\n.ch-left{flex:0 0 auto}\n}\n" in t
    mobile = _block(t, "/* Linger 0.2.0 手机实测（☰「Room 导航」抽屉", "@media (max-width:560px){")
    assert ".app.panel-open .rail{transform:none}" in mobile and ".ch-nav{display:flex}" in mobile
    assert ".rail{position:fixed;top:0;bottom:56px;left:0;width:var(--app-rail-width);background:var(--app-surface);z-index:52;" in mobile
    assert "left:var(--app-rail-width);width:calc(320px - var(--app-rail-width));" in mobile
    assert ".rail{display:none}" not in mobile


def test_phone_drawer_is_linger_shaped_and_off_canvas_when_closed():
    node = shutil.which("node")
    chromium = Path("C:/Users/lenovo/AppData/Local/ms-playwright/chromium-1243/chrome-win64/chrome.exe")
    puppeteer = Path("D:/claudecode/scratch/btest/node_modules/puppeteer-core")
    if not node or not chromium.is_file() or not puppeteer.is_dir():
        pytest.skip("local Chromium and puppeteer are required for the layout check")
    script = r"""
const fs=require('fs'),assert=require('assert'),puppeteer=require(process.argv[2]);
(async()=>{const b=await puppeteer.launch({headless:true,executablePath:process.argv[3],args:['--no-sandbox']});
 try{
  const p=await b.newPage();await p.setJavaScriptEnabled(false);await p.setViewport({width:390,height:844});
  await p.setContent(fs.readFileSync(process.argv[1],'utf8'));
  const result=await p.evaluate(()=>{
   const style=document.createElement('style');style.textContent='*{transition:none!important;animation:none!important}';document.head.appendChild(style);
   const app=document.getElementById('app');
   // 没有脚本时 data-board / data-view 不会被写上，列表栏按默认板块隐藏；这里按真实运行态补上
   app.dataset.board='chat';document.body.dataset.view='chat';
   const box=sel=>{const r=document.querySelector(sel).getBoundingClientRect();return [r.left,r.top,r.width,r.height].map(Math.round)};
   const mask=()=>getComputedStyle(document.getElementById('panelMask')).display;
   const closed={rail:box('.rail'),panel:box('#boardPanel'),nav:getComputedStyle(document.getElementById('chatNavBtn')).display,mask:mask()};
   app.classList.add('panel-open');document.getElementById('panelMask').hidden=false; // 与 setPanel(true) 做的事一致
   const open={rail:box('.rail'),panel:box('#boardPanel'),mask:mask(),railBg:getComputedStyle(document.querySelector('.rail')).backgroundColor};
   app.classList.remove('panel-open');
   return {closed,open};
  });
  assert.deepEqual(result.closed.rail.slice(1),[0,62,788],'closed rail keeps its box (top / width / height)');
  assert(result.closed.rail[0]+result.closed.rail[2]<=0,'closed rail leaks into the viewport: '+JSON.stringify(result.closed.rail));
  assert.deepEqual(result.closed.panel.slice(1),[0,258,788],'closed list keeps its box (top / width / height)');
  assert(result.closed.panel[0]+result.closed.panel[2]<=0,'closed list leaks into the viewport: '+JSON.stringify(result.closed.panel));
  assert.equal(result.closed.nav,'flex');assert.equal(result.closed.mask,'none');
  assert.deepEqual(result.open.rail,[0,0,62,788],'open rail sits at the left edge, 62px wide');
  assert.deepEqual(result.open.panel.slice(0,2),[62,0]);
  assert.equal(result.open.panel[0]+result.open.panel[2],320,'drawer is 320px like Linger');
  assert.equal(result.open.mask,'block');
  assert.equal(result.open.railBg,'rgb(255, 255, 255)');
 } finally { await b.close(); }
})().catch(e=>{console.error(e);process.exitCode=1});
"""
    result = subprocess.run([node, "-e", script, str(FRONTEND), str(puppeteer), str(chromium)],
                            capture_output=True, text=True, encoding="utf-8", timeout=120)
    assert result.returncode == 0, result.stderr
# ── 对话框可按 Escape 关闭（2026-12-05 巡检：连接器 / 技能导入 / 语音说明都关不掉） ──

def _fn(text: str, name: str) -> str:
    """取出一个顶层函数的源码（到下一个顶层 function 之前）。"""
    at = text.index("function " + name + "(")
    m = re.compile(r"\n(?:async\s+)?function ").search(text, at + 1)
    return text[at:m.start()] if m else text[at:]


def test_connector_skill_and_voice_dialogs_close_on_escape_and_return_focus():
    """三张 conn-dialog-mask 对话框此前只有 × / 取消 / 点遮罩三条关闭路径，Escape 键按了没反应。

    真实执行三个函数：注册了 keydown 监听、Escape 能关、关闭后监听器被摘掉（否则重复打开会累积）、
    焦点回到触发按钮。
    """
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for frontend JavaScript")
    script = r"""
const fs=require('fs'),vm=require('vm'),assert=require('assert');
const html=fs.readFileSync(process.argv[1],'utf8');
const fnOf=(name)=>{
  const at=html.indexOf('function '+name+'(');
  assert(at>=0,'missing '+name);
  let i=html.indexOf('{',at),depth=0;
  for(;i<html.length;i++){
    if(html[i]==='{')depth++;
    else if(html[i]==='}'){depth--;if(depth===0)return html.slice(at,i+1);}
  }
  throw new Error('unbalanced braces in '+name);
};
function harness(){
  const listeners=new Set();
  const opener={focused:0,focus(){this.focused++}};
  const makeEl=()=>({className:'',id:'',innerHTML:'',handlers:{},dataset:{},hidden:false,
    disabled:false,textContent:'',value:'',
    addEventListener(t,f){this.handlers[t]=f},remove(){this.removed=true},
    querySelectorAll:()=>[],querySelector:()=>null,focus(){},click(){},removeChild(){}});
  const ctx={};vm.createContext(ctx);
  ctx.window={__connCatalog:[]};
  ctx.esc=(s)=>String(s);ctx.APP_LOGO={};ctx.APP_LOGO_SLUG={};ctx.toast=()=>{};
  ctx.CONN_EYE='<svg></svg>';ctx.CONN_EYE_OFF='<svg></svg>';
  ctx.VOICE_MODES=[['local','本机运行 (推荐)'],['xai','xAI'],['soniox','Soniox']];
  ctx.voiceMode='local';ctx.voiceModeAvailable=()=>true;ctx.localStore={getItem:()=>null,setItem:()=>{}};
  ctx.window._voiceEnabled=true;
  ctx.$=(sel)=>{
    const el=makeEl();
    el.value=sel==='#skSpace'?'space-1':'';
    el.focus=()=>{};el.setSelectionRange=()=>{};el.hidden=false;el.disabled=false;
    el.textContent='';el.querySelectorAll=()=>[];el.dataset={};
    el.elements={name:{value:'',focus(){}},description:{value:''},content:{value:''}};el.requestSubmit=()=>{};
    return el;
  };
  ctx.document={activeElement:opener,createElement(){return makeEl()},body:{appendChild(){}},
    addEventListener(t,f){listeners.add(f)},removeEventListener(t,f){listeners.delete(f)}};
  return {ctx,listeners,opener};
}
function closeByEscape(name,args){
  const h=harness();
  /* openConnManage 现在调用 appLogoHtml（连接器真 logo）；把真实实现一起装进沙箱，
     不替它写桩，避免测试与产品行为脱节。 */
  vm.runInContext(fnOf('appLogoUrl'),h.ctx);
  vm.runInContext(fnOf('appLogoHtml'),h.ctx);
  vm.runInContext(fnOf(name),h.ctx);
  h.ctx[name](...args);
  assert.equal(h.listeners.size,1,name+' must register exactly one keydown listener');
  const onKey=[...h.listeners][0];
  let stopped=0;
  onKey({key:'Escape',stopPropagation(){stopped++}});
  return {listeners:h.listeners.size,focused:h.opener.focused,stopped};
}
assert.deepEqual(closeByEscape('openConnManage',['gmail']),{listeners:0,focused:1,stopped:1},'connector dialog');
assert.deepEqual(closeByEscape('openSkillImport',[]),{listeners:0,focused:1,stopped:1},'skill import dialog');
assert.deepEqual(closeByEscape('openVoiceDialog',[]),{listeners:0,focused:1,stopped:1},'voice dialog');
"""
    result = subprocess.run([node, "-e", script, str(FRONTEND)], capture_output=True,
                            text=True, encoding="utf-8", timeout=30)
    assert result.returncode == 0, result.stderr


def test_wiki_collection_page_always_collapses_the_wiki_page_header():
    """集合页（日报/项目/主题/人物/公司）要收起 Wiki 页头。

    走 loadWikiHome 时它会顺手调 wikiCollectionHead(true)，走缓存直出（__wikiIndex 已就绪）时漏了，
    于是页签条/工具/标题随「索引是否已缓存」时有时无。
    """
    fn = _fn(_t(), "openWikiCollection")
    assert "wikiCollectionHead(true);" in fn
    assert fn.index("wikiCollectionHead(true);") < fn.index("return showWikiCollection(kind);")
# ── 右栏工具栏结构（EVAL-FE-R3-09：页签宽度 329→323；恢复改为 Ctrl/Cmd+Shift+T） ──

def test_right_panel_toolbar_matches_linger_toolbar_structure():
    """Linger panel-tab-strip.tsx 的三段：左组 pl-1 + 页签容器（padding-block 4px、无水平
    padding）+ 右侧按钮组（gap-0.5 px-1 = 2px / 4px）。Evo 把三颗按钮平铺在 .rpanel-bar 里
    并给 .rpanel-tabs 加了 `padding:0 1px`，页签容器实测 329px（Linger 323px）。"""
    t = _t()
    bar = _block(t, ".rpanel-bar{display:flex", ".rpanel-hide:hover")
    assert ".rpanel-bar{display:flex;align-items:center;flex:none;height:44px;padding:0;margin-right:6px;" in bar
    assert "justify-content:space-between;padding:0 4px" not in bar
    # 左组 pl-1 = 4px；页签容器对齐 Linger .panel-tab-scroll{padding-block:4px}
    assert ".rpanel-bar .rpanel-tabs{border-bottom:0;flex:1;min-width:0;margin-left:4px}" in bar
    assert "height:36px;padding:4px 0;" in t
    assert "height:36px;padding:0 1px;" not in t
    # 右侧按钮组：gap 2px + 左右 4px
    assert ".rpanel-bar-actions{display:flex;align-items:center;justify-content:center;gap:2px;padding:0 4px;flex:none}" in bar
    # 组内间距由 gap 提供，.rpanel-max 不再自带 margin-right
    assert ".rpanel-max{width:28px;height:28px;flex:none;border-radius:8px;display:grid;" in bar
    assert "margin-right:2px" not in bar
    # 标记：三颗按钮必须在 .rpanel-bar-actions 内，id 与 aria-label 不变
    actions = _block(t, '<div class="rpanel-bar-actions">', "</div>\n      </div>")
    for marker in ('class="rp-add-view" id="rpAddView" type="button" aria-label="添加面板视图"',
                   'class="rpanel-max" id="rpMaximize" aria-pressed="false"',
                   'class="rpanel-hide" id="rpHide" aria-label="隐藏侧边栏"'):
        assert marker in actions, marker
    assert 'id="rpRestore"' not in t, "Linger 页签条上没有「恢复」按钮"


def test_closed_tab_restore_is_a_keyboard_shortcut_like_linger():
    """Linger task-sidebar.tsx L486-490：恢复关闭的页签只有 meta+shift+T 快捷键，页签条上
    没有可见按钮。Evo 此前渲染了一颗 Linger 没有的 ↻ 按钮。"""
    t = _t()
    assert "rpanel-restore" not in t
    assert "恢复关闭的标签" not in t
    shortcut = _block(t, "document.addEventListener('keydown',e=>{if(e.key==='Escape'&&$('#rpAddMenu'))",
                     "function rpPaintTabs(){")
    assert "if((e.metaKey||e.ctrlKey)&&e.shiftKey&&e.key.toLowerCase()==='t'){" in shortcut
    assert "e.preventDefault();rpRestoreClosed();" in shortcut
    # 数据层保持不变：closedStack 仍记录被关闭/被淘汰的页签
    assert "function rpRestoreClosed(){" in t
    assert "const tab=rpClosedStack.pop();" in t


# ── Agent 信息页头（EVAL-FE-R3-10：身份头 + 子页签固定，内容列内滚） ──

def test_agent_info_page_keeps_header_and_tabs_fixed_while_only_the_column_scrolls():
    """Linger agent-info-content.tsx：根 flex-col（不滚）+ AgentInfoIdentity + 子页签
    （shrink-0 px-4 pb-4）+ 设置列（flex-1 overflow-y-auto scrollbar-gutter stable）。
    Evo 此前把三段放进同一个 .rpanel-body 滚动流，内容超高时子页签会被滚出视野。"""
    t = _t()
    assert '.rpanel-body[data-kind="agentInfo"]{display:flex;flex-direction:column;overflow:hidden;padding:0}' in t
    assert '.rpanel-body[data-kind="agentInfo"] .agent-fixed-head{flex:none}' in t
    assert ('.rpanel-body[data-kind="agentInfo"] .agent-pane{flex:1;min-height:0;overflow-y:auto;'
            'scrollbar-gutter:stable both-edges;padding:0 0 24px;display:flex;flex-direction:column}') in t
    # 子页签外层对齐 Linger 的 shrink-0 px-4 pb-4
    assert ".agent-tabs-wrap{padding:0 16px 16px}" in t
    assert ".agent-tabs{display:flex;align-items:normal;gap:6px;width:fit-content;margin:0 auto}" in t
    render = _block(t, "function rpRenderInfo(tab){", "/* Details：可用性 + 指令 + 运行时 + Skills */")
    assert "'<div class=\"agent-fixed-head\">'+rpAgentHero()+head+'</div><div class=\"agent-pane\">'+body+'</div>'" in render
    assert "'<div class=\"agent-tabs-wrap\"><div class=\"agent-tabs\" role=\"tablist\" aria-label=\"Agent 设置\">'" in render


def test_agent_identity_block_matches_linger_measurements():
    """Linger AgentInfoIdentity（agent-info-content.tsx L334-416）：根 px-5 pb-4 pt-5、无分隔线；
    名字 mt-2.5 / 15px / leading-5，状态 mt-1 text-xs。量取锁定：子页签 y=184、Skill 区块
    x=1020 w=404（Linger 1021/403，容差内）。"""
    t = _t()
    assert (".agent-hero{display:flex;flex-direction:column;align-items:center;gap:0;padding:20px 20px 16px;\n"
            "text-align:center}") in t
    assert "border-bottom:1px solid var(--app-border);text-align:center" not in t
    assert ".agent-hero-t{display:flex;flex-direction:column;align-items:center;gap:0;min-width:0}" in t
    assert ("display:block;margin-top:10px;padding:2px 8px;font-size:15px;font-weight:580;line-height:20px;"
            "color:var(--app-ink)") in t
    # 状态行只在本块内对齐 Linger AgentStatus，不动全局 .rp-badge（另有三处复用）
    assert ".agent-hero .rp-badge{margin-top:4px;gap:6px;font-size:12px;line-height:18px}" in t
    assert ".agent-hero .rp-badge i{width:8px;height:8px}" in t
    assert (".rp-badge{display:inline-flex;align-items:center;gap:5px;font-size:11.5px;color:var(--app-muted)}") in t
    # 6px 内缩落在 section（Linger Skill 区块：section px-1.5 + 标题行 px-1.5）
    assert ".agent-sec{display:flex;flex-direction:column;gap:0;margin:0;padding:0 6px}" in t
    assert '.agent-sec[aria-label="Skill"] h4{padding:0 6px}' in t


# ── 连接器纯前端过滤（R3-06：切分类整页重放骨架并重复 fetch） ──

def test_connector_tabs_filter_in_memory_without_refetching_or_flashing():
    """Linger connected-apps-page.tsx L55-61 用 useQuery 缓存 + useState 本地过滤，
    切页签/「只看已连接」不发请求、无加载态。Evo 曾每次置 appsLoaded=false 重放骨架。"""
    t = _t()
    load = _block(t, "async function loadApps(force){", "function renderApps(){")
    # 缓存命中直接重渲染：不 fetch、不画骨架
    assert "if(appsLoaded&&appsScope===scope&&!force){renderApps();return}" in load
    # 骨架只在真正的首载/换 scope 时出现
    assert "box.innerHTML=skCards(6);" in load
    # 页签与「只看已连接」只改本地状态后重渲染
    bind = _block(t, "box.querySelectorAll('[data-conn-filter]').forEach", "appsLoaded=true;")
    assert "appsFilter=b.dataset.connFilter;renderApps();" in bind
    assert "appsConnectedOnly=!appsConnectedOnly;renderApps();" in bind
    assert "loadApps(true)" not in bind, "切页签不应重新拉取目录"
    assert "appsLoaded=false" not in bind
    # renderApps 是纯渲染：不请求、不画骨架
    render = _block(t, "function renderApps(){", "/* 应用管理对话框")
    assert "apiFetch(" not in render
    assert "skCards(" not in render


# ── 连接器卡（R3-08：logo 图形 20px vs Linger 24px、卡主按钮缺 aria-label） ──

def test_connector_card_button_and_logo_match_linger_measurements():
    """Linger app-logo.tsx L12 md={icon:20, image:"size-6"=24px}：有 logo_url 的应用
    （Gmail/Outlook）渲染 24px img，其余仍是 20px 图标；连接钮是 Button
    size="compact" tone="secondary"（globals.css L1471-1474 高 1.75rem/圆角 999px，
    button.tsx compact "gap-1.5 px-2.5 text-xs"），实测 46.5×28、12px 字、透明底 1px 边框。"""
    t = _t()
    assert ".conn-logo svg{width:20px;height:20px;display:block}" in t
    assert '.conn-logo[data-brand="gmail"] svg,.conn-logo[data-brand="outlook"] svg{width:24px;height:24px}' in t
    assert '''<button class="conn-card-main" data-conn-app="'+esc(a.id)+'" aria-label="'+esc(a.name)+'">''' in t
    connect = _block(t, ".conn-connect{", ".conn-dialog-mask{")
    for decl in ("height:28px", "padding:0 10px", "border-radius:999px", "font-size:12px",
                 "line-height:18px", "letter-spacing:.02em", "background:transparent",
                 "border:1px solid var(--app-border)", "display:inline-flex",
                 "align-items:center", "justify-content:center"):
        assert decl in connect, f"连接钮缺少 Linger 口径：{decl}"
# ── 资料库行结构（R3-03：Linger workspace-file-row 平铺行 + 28px 菜单钮） ──

def _lib_css(t: str) -> str:
    """新的 Linger 行样式段：从注释标记到侧栏样式之前（旧块仍在文件里但已被覆盖）。"""
    return _block(t, "/* Linger file rows:", ".conn-logo[data-brand=\"gmail\"] svg")


def test_library_rows_match_linger_file_row_measurements():
    """Linger library-document-results.tsx:266-304 / library-folder-browser.tsx:127-165
    与 globals.css:5023-5068 的实测口径：行高 56、padding 8px 12px、圆角 8、gap 8；
    图标 32×32 圆角 6（内部 16px）；行末 28×28 圆角 6 菜单钮；owner 胶囊带 16px 头像。
    2026-12-05 在 8801 隔离实例实测：row0 976×56、padding 8px 12px、圆角 8px、
    图标 32×32 / bg rgba(161,124,185,.15)、菜单钮 28×28 / 14px。"""
    t = _t()
    css = _lib_css(t)
    node = _block(css, ".lib-node{", ".lib-node:hover,")
    for decl in ("grid-template-columns:minmax(0,1fr) auto 28px",
                 "min-height:56px", "padding:8px 12px", "border-radius:8px", "gap:8px"):
        assert decl in node, f"资料库行缺少 Linger 口径：{decl}"
    # 行内主按钮不再是带圆角的块，也没有 40px 的最小高度（Linger 行内链接 34px 高）
    row = _block(css, ".lib-node .lib-row{", ".lib-node .lib-row:hover{")
    assert "border-radius:0" in row
    assert "min-height" not in row, "行内主按钮不应再撑 40px 高"
    # 图标 32×32 圆角 6，内部图形 16px；文件夹图标 18px（Linger Folder01Icon size=18）
    icon = _block(css, ".lib-row .lib-card-icon,.lib-row .lib-folder-ic{", ".lib-row .lib-card-icon{")
    assert "width:32px" in icon and "height:32px" in icon and "border-radius:6px" in icon
    assert ".lib-row .lib-card-icon svg{width:16px;height:16px;display:block}" in css
    assert ".lib-row .lib-folder-ic svg{width:18px;height:18px;display:block}" in css
    # 行末菜单钮：28×28、圆角 6、14px 字（Linger .workspace-file-action）
    toggle = _block(css, ".lib-actions-toggle{", ".lib-actions-toggle:hover{")
    for decl in ("width:28px", "height:28px", "border-radius:6px", "font-size:14px",
                 "line-height:21px", "display:inline-flex", "justify-content:center"):
        assert decl in toggle, f"行末菜单钮缺少 Linger 口径：{decl}"
    # owner 胶囊：inline-flex + 4px 间距 + 16px 头像（ActorAvatar micro 是 size-4/text-[7px]）
    assert ".lib-row-owner{display:inline-flex;align-items:center;gap:4px;" in css
    assert ".lib-row-owner .avo{font-size:7px}" in css
    # 时间列 12px，宽屏按 180px/96px 两列（globals.css @container min-width 621px）
    assert ".lib-row-date{font-size:12px;" in css
    assert "@container(min-width:621px){.lib-row-metadata:has(.lib-row-owner){display:grid;grid-template-columns:180px 96px;" in css


def test_library_folder_rows_follow_linger_and_drop_revision_counters():
    """文件夹行按 Linger LibraryFolderRow：aria-label「打开文件夹 X」+「文件夹」副标题
    + 绝对日期，行末是空占位（没有菜单钮、没有 chevron、没有「N 项」）；
    文档行不再显示 rev/字数（R3-03 验收⑤），死代码 docRow 必须已经删掉。"""
    t = _t()
    assert "function docRow(" not in t, "docRow 死代码仍留在前端（会渲染 rev/字数）"
    assert "字</span>" not in t, "资料库行仍在渲染字数"
    assert "rev '+d.revision" not in t
    folder = _block(t, "if(isFolder){", "return '<div class=\"lib-node\"><button")
    assert 'aria-label="打开文件夹 ' in folder
    assert '<span class="lib-row-context">文件夹</span>' in folder
    assert 'class="lib-row-date"' in folder
    assert "项</span>" not in folder, "文件夹行不应再有「N 项」计数"
    assert "ICONS.chevron" not in folder, "文件夹行不应再有展开箭头"
    assert "libRowActions(n)" not in folder, "Linger 文件夹行行末是空占位，没有菜单钮"
    # 文档行 owner 胶囊里是头像 + 名字，不是纯文字
    doc = _block(t, "return '<div class=\"lib-node\"><button class=\"lib-row\" data-doc-id",
                 "}).join('')")
    assert "avatarHtml(n.created_by,'human',16)" in doc
    assert "libRowActions(n)" in doc


# ── 文档模式侧栏树（R3-05：返回头 + 可展开文档树 + Shared/Meetings） ──

def test_library_sidebar_is_a_tree_in_document_mode():
    """Linger library-sidebar.tsx:74-134 + workspace-sidebar-styles.ts：返回资料库头
    （h-8 = 32px）+ 可展开文档树；行高 33px、px-2、rounded-lg、14px/18px、箭头 14px。
    2026-12-05 在 8801 隔离实例打开文档后实测：树节点 226×33、padding 0 8px、
    圆角 8px、14px/18px、箭头 14px；点第二个节点后 #docTitle 变成该文档标题。"""
    t = _t()
    css = _lib_css(t)
    node = _block(css, ".lib-side-node{", ".lib-side-node:hover,")
    for decl in ("height:33px", "padding:0 8px", "border-radius:8px",
                 "font-size:14px", "line-height:18px"):
        assert decl in node, f"侧栏树行缺少 Linger 口径：{decl}"
    twist = _block(css, ".lib-side-twist{", ".lib-side-icon{")
    assert "width:14px" in twist and "font-size:14px" in twist
    # 返回头保留（library-sidebar.tsx:103-126，h-8）
    assert '<button class="lib-side-back" id="libSideBack" aria-label="返回资料库">' in t
    assert ".lib-side-back{display:inline-flex;align-items:center;gap:4px;height:32px;" in t
    # 树结构：role=tree / treeitem / aria-level / aria-expanded，节点可直达文档
    side = _block(t, "async function renderLibrarySidebar(){", "async function newDoc(){")
    assert 'role="treeitem" aria-level="' in side
    assert '<div role="tree" aria-label="我的页面">' in side
    assert "data-side-doc" in side and "data-side-folder" in side
    assert "void openDoc(b.dataset.sideDoc)" in side, "树节点必须能直达文档"
    assert "aria-current" in side, "当前文档要在树里高亮"
    # 未接入的数据源不硬塞入口（工作区模式没有 /api/meetings）
    assert "data-side-section=\"meetings\"" in side
    assert "knMode==='meetings'" in side, "会议组要有当前态"


def test_settings_entry_opens_the_settings_page_in_every_mode():
    """U-09：账号菜单的「设置」在本地身份下也曾落到模型 API 弹窗——两处入口都必须进设置页。

    本地身份（没有工作区）没有组织，设置页只留「个人资料」；模型 API 仍从顶栏的
    服务模型按钮进，不走账号菜单。
    """
    t = _t()
    # 账号菜单：不分支，任何模式都打开设置页
    menu = _block(t, "menu.querySelectorAll('[data-am]')", "if(key==='logout')")
    assert "if(key==='settings'){openAccountSettings()}" in menu
    assert "openWorkbenchSettings()" not in menu, "账号菜单不得再落到模型 API 弹窗"
    # setView：本地身份也渲染设置页，否则 #settingsView 是空白
    assert "if(v==='settings')renderAccountSettings();" in t
    assert "if(v==='settings'&&managedWorkspace)renderAccountSettings();" not in t
    # 设置页：本地身份只渲染「个人资料」，组织行显示个人空间
    page = _block(t, "async function renderAccountSettings(){", "/* ── Wiki 集合页")
    assert "const ws=Boolean(managedWorkspace);" in page
    assert "SET_NAV.filter(it=>it[0]!=='org'||ws)" in page, "组织导航只对工作区渲染"
    org = _block(t, "function orgDisplayName(id){", "function accountDisplayName(")
    assert "'个人空间'" in org, "非工作区显示个人空间"
    # 模型 API 入口保留在顶栏/右栏，不随账号菜单一起改掉
    assert "function openWorkbenchSettings(){" in t
    assert "$('#chatModel').addEventListener('click',()=>{openModelPicker()});" in t
    assert "if(t.id==='rpOpenModel'){openWorkbenchSettings();return}" in t

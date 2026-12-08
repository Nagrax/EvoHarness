# -*- coding: utf-8 -*-
"""2026-12-08 第 3 轮：用户逐条反馈的六件事，前端侧结构断言。

用户原话（2026-12-07）：
  1. 模型无法选择，没有给自己输入模型 api-key 的机会。
  2. 设置页面里封面遮挡住头像了。可以根据 EvoHarness 实际来删除设置页面的一些前端组件。
  3. 组织页面很杂乱。
  4. 语音功能为什么不能直接实现？
  5. 现在不支持会话重命名和删除会话。
  6. 连接器里的 LOGO 都是缩小版的。

这里锁的是「真的实现了」而不是「看起来有」：
- 模型页三档页签必须真切换内容（不是只切高亮）；
- BYOK 表单的每个控件都要接上真实端点（/api/agent/runtime 与 .../test）；
- 语音 TTS 用浏览器 speechSynthesis，且不再有「服务端没有 TTS」这类自设借口文案；
- 会话行菜单有重命名/删除，并调用 /api/access/chat/rename|delete；
- 连接器 logo 不再是「40px 白方块里裹 24px 图」。
后端契约见 eval/backend_contract.py 与 tests/test_personal_chat_session_menu.py。
"""
from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
FRONTEND = REPO / "frontend" / "index.html"


def _t() -> str:
    return FRONTEND.read_text(encoding="utf-8")


def _block(text: str, start: str, end: str) -> str:
    at = text.index(start)
    return text[at:text.index(end, at)]


# ── 第 1 条：模型可选 + BYOK ────────────────────────────────────────────────

def test_model_page_tabs_switch_real_content_not_just_highlight():
    t = _t()
    body = _block(t, "let modelTab='local';", "/* Linger settings/phones 实测")
    # 三个页签分别渲染三种正文（此前点 BYOK/语音只改高亮，内容不变）
    assert "if(modelTab==='byok'){body.innerHTML=byokHtml();bindByok(body,io);return}" in body
    assert "if(modelTab==='voice'){body.innerHTML=modelVoiceHtml();bindModelVoice(body);return}" in body
    assert "body.innerHTML=localModelHtml();bindLocalModel(body,io);" in body
    # 页签点击后重画正文，而不是只 toggle 类名
    assert "paintModelBody();" in body


def test_byok_form_wires_every_control_to_a_real_endpoint():
    t = _t()
    body = _block(t, "function byokHtml(){", "/* 语音页签：模型页里的语音分节")
    # 四个输入/动作：地址、密钥（可显示）、模型、获取列表、测试、保存、清除
    for control in ('id="byokBase"', 'id="byokKey"', 'id="byokEye"', 'id="byokModel"',
                    'id="byokList"', 'id="byokTest"', 'id="byokSave"', 'id="byokClear"'):
        assert control in body, control
    # 「获取列表」与「测试」都必须打真接口，而不是本地假成功
    assert body.count("'/api/agent/runtime/test'") >= 2
    # 保存走 POST /api/agent/runtime，并带上 base_url；只有填了新密钥才发 api_key
    assert "'/api/agent/runtime'" in body
    assert "payload={model:m,base_url:url};" in body
    assert "if(k)payload.api_key=k;" in body
    # 清除端点同时清密钥，避免留着孤儿凭据
    assert "clear_key:true" in body
    # 后端拒绝时显示具体原因，而不是笼统失败
    assert "runtime_base_url_private" in body


def test_runtime_dialog_uses_linger_app_dialog_and_keeps_model_editable():
    t = _t()
    body = _block(t, "function openRuntimeDialog(){", "function openModelPicker(){openRuntimeDialog();}")
    # Linger 的对话框语义类，而不是自造一套 .runtime-row 卡片
    assert 'class="app-dialog app-dialog-standard" data-size="md"' in body
    assert 'class="app-dialog-header"' in body and 'class="app-dialog-footer"' in body
    # 四行：电脑 / Runtime / 模型 / 思考强度；后两行可点可选
    for label in ("电脑", "Runtime", "模型", "思考强度"):
        assert f'<span class="rt-label">{label}</span>' in body, label
    assert "openRuntimePick(e.currentTarget,items,sel.model" in body
    assert "openRuntimePick(e.currentTarget,items,sel.effort" in body
    # 保存真的 POST 偏好；本地身份存本地、工作区存服务端
    assert "fetchJson('/api/agent/runtime',{method:'POST',body:JSON.stringify(payload)})" in body
    assert "localStore.setItem('evo.api',JSON.stringify(next))" in body
    # 读失败要说话，不能静默
    assert "模型清单暂时读不到" in body


def test_runtime_dialog_css_matches_linger_measured_geometry():
    t = _t()
    css = _block(t, "/* Runtime 设置：Linger edit-agent-runtime-dialog 的几何", "/* 语音对话框")
    # 实测量：标签列 112、控件 flex-1 h36、四行 padding 2px 0、footer 60(pad 12/20/16)
    assert "width:112px" in css and "padding-left:10px" in css
    assert ".rt-line{display:flex;align-items:center;gap:12px;padding:2px 0}" in css
    assert "height:32px" in css  # footer 按钮
    # 不再有旧实现的卡片式行
    assert ".runtime-row{" not in t


# ── 第 4 条：语音真做（浏览器 TTS） ─────────────────────────────────────────

def test_tts_uses_browser_speech_synthesis_and_is_not_disabled_any_more():
    t = _t()
    runtime = _block(t, "/* ── 文字转语音（浏览器 speechSynthesis）", "const VOICE_EYE=")
    assert "typeof window.speechSynthesis" in runtime
    assert "new SpeechSynthesisUtterance" in runtime
    assert "window._ttsVoices" in runtime and "onvoiceschanged" in runtime
    # 音色、语速、试听都真的接上
    assert "utter.voice=voice;" in runtime and "utter.rate=Number(voiceTtsRate)" in runtime
    assert "ttsSpeak(" in runtime and "ttsStop(" in runtime
    # 旧的「服务端没有 TTS 端点」借口必须消失
    assert "服务端没有 TTS 端点" not in t
    assert "文字转语音还没有接入" not in t
    # 语音页的 TTS 段不再整段置灰：开关与试听可用
    page = _block(t, "/* 段3：文字转语音", "/* 段4：高级与硬件 */")
    assert "vset-chip-static" in page
    assert 'id="vsetTtsTry"' in page and 'id="vsetTtsVoice"' in page and 'id="vsetTtsRate"' in page
    # 消息操作条有「朗读消息」（Linger 同款动作）
    assert "{key:'speak',label:'朗读消息'" in t
    assert "if(act==='speak'){" in t


# ── 第 5 条：会话重命名 + 删除 ─────────────────────────────────────────────

def test_session_row_menu_renames_and_deletes_through_the_backend():
    t = _t()
    menu = _block(t, "/* 会话行菜单（Linger room-nav-actions.tsx 的 AgentRowMenu）",
                  "$('#sessSearch').addEventListener('input'")
    # 菜单三项：置顶 / 重命名 / 删除
    for label in ("data-sess-act=\"pin\"", "data-sess-act=\"rename\"", "data-sess-act=\"delete\""):
        assert label in menu, label
    assert "sessionRenameStart(id)" in menu and "void sessionDelete(id)" in menu
    # 两个动作都必须真的调后端；工作区账号不能只剩一句「不支持」
    assert "'/api/access/chat/rename'" in menu
    assert "'/api/access/chat/delete'" in menu
    assert "当前工作区暂不支持重命名或删除会话" not in t
    # 改名是行内输入，不是 window.prompt
    assert "window.prompt(" not in menu and "const next=prompt(" not in menu
    assert "data-sess-rename=" in t and "bindSessionRenameInputs();" in t
    # 生成中的会话删除要给出「先停止」的说明
    assert "这个会话正在生成回复，先停止再删。" in menu
    # 删除后当前会话要退回空白态
    assert "if(state.sid===id)newSession();" in menu


# ── 第 6 条：连接器 logo 不再是缩小版 ───────────────────────────────────────

def test_connector_logo_has_no_white_tile_that_shrinks_the_mark():
    t = _t()
    rule = _block(t, "/* 40px logo 位：Linger 的 size-10 只是排版位", ".conn-logo-img{")
    # Linger 实测：size-10 是透明排版位，24px 裸图居中；不能有白底/描边/圆角
    assert "background:transparent" in rule and "box-shadow:none" in rule
    assert "border-radius:0" in rule
    assert "background:var(--app-surface)" not in rule
    # 图案仍是 24px object-contain（不是被压成更小）
    assert ".conn-logo-img{width:24px;height:24px;object-fit:contain" in t


# ── 第 2 条：设置页封面不再遮头像 ──────────────────────────────────────────

def test_account_hero_avatar_sits_below_the_cover_not_under_it():
    t = _t()
    css = _block(t, ".set-cover{position:relative;height:112px;", "/* Linger settings/phones")
    # 头像框用负外边距压到封面下沿之上，且 z 序在封面之上；封面自己不遮住身份行。
    assert ".set-av-frame{flex:none;margin-top:-32px;" in css
    assert "z-index" in css or "box-shadow" in css
    ident = _block(t, ".set-ident{", ".set-av-frame{")
    # 身份行要有自己的上内边距，不能和封面重叠成「头像被盖住」
    assert "padding:" in ident


# ── 第 3 条：组织页按分区卡片重排 ──────────────────────────────────────────

def test_org_page_is_built_from_section_cards():
    t = _t()
    body = _block(t, "async function renderSettingsOrg(sec){", "async function renderAccountSettings()")
    # 从「一堆 rowline 平铺 + 三个内联表单」改成有标题/说明的分区卡
    assert "set-org-card" in body
    assert body.count("group(") >= 2, body[:400]
    # 三个动作仍在（创建组织 / 邀请成员 / 添加员工），但收进各自分区
    for marker in ("setCreateOrg", "setInvite", "setEmpForm"):
        assert marker in body, marker
    # 分区卡样式在 <style> 里（曾误插到 <script> 导致整段 JS 语法失败）
    style_close = t.rindex("</style>")
    assert t.index(".set-org-card{") < style_close

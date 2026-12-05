"""Linger 设计复刻回归（2026-11-22 全盘复现，替代原 WebGL 波纹门禁）。

原 11 条断言验证的是 v2 暗色 + WebGL 波纹（`AmbientLightBg` / `#ambientBg`）。
用户 2026-11-22 决定全盘复刻 Linger 前端：浅色 Town token、56px 图标轨、260px 列表栏、
57px 顶栏、7 档字号、5 档圆角、无品牌主色、无 WebGL。原断言随被复刻对象一起下线，
本文件改为守护复刻目标本身（token 原值、骨架尺寸、字号/圆角档位、四板块路由、载荷）。
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

HTML = REPO / "frontend" / "index.html"


def _t() -> str:
    return HTML.read_text(encoding="utf-8")


def test_town_tokens_are_linger_originals():
    """配色必须是 Linger 的 Town token 原值，不得改成品牌青绿。"""
    t = _t()
    for token in (
        "--town-background:60 20% 99%",
        "--town-foreground:60 8% 9.4%",
        "--town-primary:60 8% 9.4%",
        "--town-muted:60 16% 95%",
        "--town-muted-foreground:55 6% 42.5%",
        "--town-border:72 9% 92%",
        "--town-sidebar:75 23% 96.5%",
    ):
        assert token in t, f"缺少 Linger token：{token}"
    assert "color-scheme:light" in t
    assert "--acc:#4EE0B5" not in t, "不得保留旧品牌青绿主色"
    assert "color-scheme:dark" not in t


def test_layout_uses_rail_list_content_columns():
    """62px 图标轨 + 260px 列表栏 + 内容区，三栏网格。"""
    t = _t()
    # 桌面壳真值：图标轨 62px、顶栏 44px（依据 Linger 0.1.7 桌面壳 globals.css
    # :root[data-desktop-shell] 段 + l08 实测量取，2026-11-27）。浏览器版旧值
    # 56px/57px 随桌面壳口径作废——这是把期望值更正为实测真值，不是弱化断言。
    assert "--app-rail-width:62px" in t
    assert "--app-sidebar-width:260px" in t
    assert "--app-header-height:44px" in t
    assert "--app-readable-width:" in t
    assert "grid-template-columns:var(--app-rail-width) var(--app-sidebar-width) minmax(0,1fr)" in t
    assert 'class="rail"' in t and 'class="panel"' in t and 'class="main"' in t


def test_type_scale_has_seven_steps():
    t = _t()
    for size in ("--text-2xs:10px", "--text-xs:12px", "--text-sm:14px",
                 "--text-base:16px", "--text-lg:18px", "--text-xl:20px", "--text-2xl:24px"):
        assert size in t, f"缺少字号档位：{size}"


def test_radius_scale_has_five_steps_and_a_pill():
    t = _t()
    for radius in ("--radius-sm:4px", "--radius-md:6px", "--radius-lg:8px",
                   "--radius-xl:12px", "--radius-2xl:16px", "--radius-pill:999px"):
        assert radius in t, f"缺少圆角档位：{radius}"


def test_four_board_navigation():
    """一级导航按 Linger 的四板块：消息 / 资料库 / Wiki / 连接器。"""
    t = _t()
    rail = re.search(r'<nav class="rail-nav" id="nav"(.*?)</nav>', t, re.S)
    assert rail, "图标轨导航缺失"
    boards = re.findall(r'class="rail-item" data-board="([a-z]+)"', rail.group(1))
    assert boards == ["chat", "library", "wiki", "app"], boards
    for label in ("消息", "资料库", "Wiki", "连接器"):
        assert label in rail.group(1), label
    assert 'data-board="chat"' in t and "BOARD_OF=" in t
    # Linger 只有消息板块带列表栏，其余三个是整幅内容区
    assert '.app:not([data-board="chat"]) .panel{display:none}' in t


def test_rail_matches_linger_icon_column():
    """图标轨照 Linger 桌面壳 globals.css 实测：62px 固定轨、38px 停靠点、22px 图标，
    悬停时停靠点本身展开成墨色胶囊；桌面壳没有展开态入口。"""
    t = _t()
    # 桌面壳 0.1.7 实测真值 2026-11-27：轨宽 62px 固定。浏览器版的 56px↔220px 折叠、
    # attr(title) tooltip、#railExpand/#railSpace/.rail-brand 展开入口在桌面壳都不存在，
    # 不再断言这些——这是更正期望，不是弱化（桌面壳真的没有展开入口）。
    assert "--app-rail-width:62px" in t
    # 停靠点 38×38、圆角 12、下间距 14px
    assert "width:38px;height:38px;gap:6px;margin:0 0 14px;border-radius:12px" in t
    # 图标 22px
    assert ".rail-item svg{width:22px;height:22px" in t
    # 悬停 / 键盘焦点：停靠点展开成墨色胶囊（图标左、12px 白字标签右），不是另弹 tooltip
    assert ".rail-item:is(:hover,:focus-visible){" in t
    assert "width:max-content;padding-right:10px;background:hsl(var(--town-primary))" in t
    # 无展开态入口：桌面壳品牌栏 DOM 整块不存在（FE-14 死代码清理，原先是
    # 断言 .rail-top{display:none} 规则存在——元素删除后强断言 not in t，
    # 比隐藏规则更强，不是弱化）。
    assert 'class="rail-top"' not in t
def test_no_single_character_logos():
    """禁止单字 logo；头像统一用 EvoHarness logo（用户 2026-11-22 明确要求）。"""
    t = _t()
    # 头像用真实 logo 图，不再是字母/单字
    assert "class=\"av-logo\"" in t, "头像应使用 EvoHarness logo"
    assert ".av-logo img{" in t or "av-logo" in t, "缺 logo 头像样式"
    # 旧的拟人动物脸与字母缩写都不得残留
    assert "avatarSvg(" not in t, "不应保留拟人动物脸生成器"
    assert "earKind" not in t, "不应保留耳朵造型"
    assert 'class="av-ini"' not in t, "不应再用字母缩写块"
    # 头像容器必须有确定尺寸，否则 logo 会渲染成 0×0
    assert ".av-logo{" in t
    assert "min-width:16px" in t, "logo 头像需最小尺寸兜底"
    # 不存在「单个汉字当头像/logo」的写法
    for single in ('>助<', '>新<', '>数<', '>受<', '>修<'):
        assert single not in t, single


def test_copy_follows_linger_agent_and_room_wording():
    """Linger 没有「助手」这个角色名，也没有「新对话」这个说法。"""
    t = _t()
    assert "助手" not in t, "不应出现「助手」"
    assert "新对话" not in t, "不应出现「新对话」"
    assert "EvoHarness</span>" in t
    # 会话无消息时的摘要与 Linger 的 noMessages 一致
    assert "暂无消息" in t
    # 权限模式用 Codex 的措辞，不用「直执」
    assert "直执" not in t
    for label in ("只读", "自动编辑", "完全放行"):
        assert label in t, label


def test_chat_board_is_flat_and_others_are_cards():
    """实测 Linger：聊天板块三栏平铺；资料库/Wiki/连接器才是浮起圆角卡片。"""
    t = _t()
    assert '.app:not([data-board="chat"]) .main{' in t
    assert 'border-radius:var(--app-panel-radius) 0 0 var(--app-panel-radius)' in t
    # 消息入场用 Linger 的阻尼弹簧
    assert "--chat-pop-spring:linear(" in t
    assert "room-message-pop var(--chat-pop-duration) var(--chat-pop-spring)" in t


def test_composer_keeps_card_gap_only_without_open_panel():
    """EVAL-FE-R4-01 回归：输入卡右侧 6px 卡距只在无右栏时生效。

    Linger globals.css L1841-1847：详情面板打开时 `.room-surface-card` 右卡距归零
    （`--card-clip-right:0; margin-right:0`）。R5 给 `.composer` 加了
    `margin-right:var(--app-card-gap)` 却没跟这条联动，面板打开后输入卡比会话卡
    窄 6px（只读探针 probe-R6-panel-axis.cjs：dock w 681 vs Linger 687、dockRight 1004 vs 1010）。
    这里锁住「无面板 6px、有面板归零、浮层态不参与」三条，防止再退化。
    """
    t = _t()
    # 无面板：6px 卡距在
    assert "margin-left:1px;margin-right:var(--app-card-gap)" in t
    # 面板占位（非 overlay）时才归零：只认 :not(.overlay)，浮层态不占位不能归零
    assert '.main:has(> #rpanel:not([hidden]):not(.overlay)) .composer{margin-right:0}' in t
    assert '.main:has(> #rpanel:not([hidden])) .composer{margin-right:0}' not in t
    # 会话卡右缘同语义（右栏打开时贴到面板缝线）
    assert '.main:has(> #rpanel:not([hidden]):not(.overlay)) #chatView::before{' in t


def test_message_actions_stay_inside_lane():
    """EVAL-FE-R4-02 回归：操作条挂气泡外侧时必须给条留车位，窄屏改挂气泡上方。

    Linger globals.css L2433 `--message-actions-room:84px`（3 键 24 + 2 gap + 4 padding + 4 气泡距）、
    L2473-2487 内容列 `max-width:calc(100% - 44px - var(--message-actions-room))`、
    L2006-2025 `@media (max-width:767px)` 把条移到气泡上方（`top:-28px;right:0;left:auto;margin:0`）。
    回归实测（probe-R6-mobile-acts.cjs，390×844）：满宽自家气泡的条 box x=-72，整条被推出视口。
    """
    t = _t()
    # 桌面：气泡/正文给条让出 84px 车位
    assert "max-width:min(calc(100% - 84px),620px)" in t
    assert "max-width:min(calc(100% - 84px),500px)" in t
    # 窄屏：只有宽卡消息才上移，且必须复位基线 transform（L2006-2026 只作用于 .has-wide-card）
    assert "@media (max-width:767px){" in t
    assert ".msg.has-wide-card{padding-top:28px}" in t
    assert ".msg.has-wide-card .msg-acts{top:0;right:0;left:auto;margin:0;transform:none}" in t
    assert ".msg.has-wide-card.user .msg-acts{top:0;right:0;left:auto;margin:0;transform:none}" in t
    # 气泡/正文交出定位上下文，条才锚得到行带（否则仍以气泡为参照，-28px 落进正文）
    assert ".msg.has-wide-card .bubble{position:static;max-width:min(100%,620px)}" in t
    # 未收窄的旧规则不得回流：普通短消息的条仍挂气泡外侧（否则 390 下被推离气泡）
    assert ".msg-acts{top:-28px;right:0;left:auto;margin:0}" not in t
    assert ".msg.user .msg-acts{top:-28px;right:0;left:auto;margin:0}" not in t
    # 宽卡标记必须由真实内容判定（welcome 卡 / pre,table,figure,代码块）
    assert "el.classList.add('has-wide-card')" in t
    assert "el.querySelector('.welcome-card,pre,table,figure,.codewrap')" in t


def test_single_file_payload_only_guards_embedded_assets():
    """单文件零构建：不内嵌大图/字体，也不带 Linger 品牌资产。

    这里**没有**体积上限，这是 2026-11-23 用户点破后的决定：
    硬上限把「文件不能变大」变成高于「功能是否正确」的目标，每次加功能都要靠
    删别处来平衡，删错就是事故（历史上多次发生）。体积只打印出来供观察。
    真正要防的是「内嵌大图 / 字体 / 别人的品牌资产」，由下面几条具体断言承担。
    """
    t = _t()
    # 体积只记录、不断言。
    # 历史教训（2026-11-23 用户指出）：硬上限是多次误删代码的真凶——
    # 它把「文件不能变大」变成高于「功能是否正确」的目标，于是每次加功能都要靠删别处来平衡。
    # 现在体积变化只作为信息输出；它真正要防的「内嵌大图/字体/外部品牌资产」
    # 由下面那几条具体断言承担。
    css = re.search(r"<style>(.*?)</style>", t, re.S)
    script = re.search(r"<script>(.*?)</script>", t, re.S)
    assert css, "必须有 <style> 段"
    assert script, "必须有 <script> 段"
    print(
        "[payload] total={:,} B  css={:,} B  script={:,} B".format(
            HTML.stat().st_size,
            len(css.group(1).encode("utf-8")),
            len(script.group(1).encode("utf-8")),
        )
    )
    # 只允许项目自己的 logo，单份 < 12 KB。
    # 1~2 份都合法：favicon 现在由 --logo-img 派生，只留一份真实载荷；
    # 断言意图是"别内嵌大图、别带别人的品牌资产"，不是"必须重复两次"。
    logos = re.findall(r'data:image/png;base64,([^\")]+)', t)
    assert 1 <= len(logos) <= 2, f"logo 份数异常：{len(logos)}"
    assert all(len(m) < 12_000 for m in logos), [len(m) for m in logos]
    assert "linger-wordmark" not in t.lower(), "不得携带 Linger 品牌资产"
    assert "© 2026 SIMPLEX" not in t
    assert "package.json" not in t and "node_modules" not in t


def test_account_menu_replaces_dual_buttons():
    """Linger 左下角是一个账号菜单（头像→设置/退出/版本），
    不是齿轮和身份两个并列按钮。"""
    t = _t()
    # 合并后的单一入口
    assert 'id="railAccount"' in t
    assert 'id="railAvatar"' in t
    # 旧的并列按钮不得残留
    assert 'id="srv"' not in t, "齿轮按钮应已合并进账号菜单"
    assert 'id="railIdentity"' not in t, "身份按钮应已合并进账号菜单"
    # 菜单项
    assert 'data-am="settings"' in t and 'data-am="logout"' in t


def test_wiki_header_has_no_edit_button_until_a_profile_exists():
    """EVAL-FE-R3-12 回归（2026-12-05 按 Linger 0.2.0 更正）：两个页签的页头都没有按钮。

    Linger 0.2.0 编译包 wiki-home-page：`if(!r.data?.current||i.get("edit")==="1")return null`，
    页头「编辑个人资料」（zh-CN wiki.editProfile）只在**已生成个人资料**时才渲染；
    没有资料时 wiki-profile-page 渲染 `wiki.profileEmpty`「你的个人资料还没有生成。」
    和 `wiki.addSource`「添加来源」。
    EvoHarness 没有生成式个人档案，恒处于「没有资料」状态：原先常驻的「编辑个人资料」
    点了只会跳到配置模型弹窗（U-07），已撤下。
    旧口径（0.1.7 `tab === "wiki" ? null : <WikiProfileEditButton/>`）随基准升级作废。
    另：页头没有「刷新」钮，刷新状态只在横幅位出现（成功常态不渲染）。
    """
    t = _t()
    # 页头常驻刷新与「两分支同值」的死三元都必须消失
    assert 'id="wikiRefresh"' not in t, "Wiki 页头常驻刷新钮应已撤下"
    assert "wikiHomeTab==='wiki'\n      ? '<button" not in t, "死三元应已删除"
    # 没有个人资料就没有编辑入口：按钮与其文案都不得出现
    assert 'id="wikiEditIdentity"' not in t, "无个人资料时不该有「编辑个人资料」入口"
    assert '编辑个人资料</button>' not in t
    # 两个页签的页头工具位一律为空
    start = t.index("function wikiTabPaint(){")
    end = t.index("async function loadWikiHome(", start)
    assert "tools.innerHTML='';" in t[start:end], t[start:end]
    # 页签上方是常显的「Wiki」页标题
    assert '<h1 class="wiki-page-title" id="wikiPageTitle">Wiki</h1>' in t
    # 无资料正文对齐 zh-CN wiki.profileEmpty / wiki.addSource
    pstart = t.index("async function renderWikiProfile(box){")
    pend = t.index("function wikiSourceRows(", pstart)
    profile = t[pstart:pend]
    assert "你的个人资料还没有生成。" in profile
    assert 'id="wpAddSource">添加来源</button>' in profile
    # 失败横幅位：默认隐藏，role=status（Linger wiki-refresh-status.tsx 的 role=\"alert\" 在失败时才设）
    assert 'id="wikiNotice"' in t
    assert '<div id="wikiNotice" class="landing-notice" role="status" hidden></div>' in t
    # 成功态不留任何按钮：横幅的重试按钮只由 wikiNoticePaint 在失败态注入
    assert 'id="wikiRetry"' in t and "wikiNoticePaint(orgR||viewR||dailyR?'':'Wiki 数据加载失败" in t


def test_wiki_landing_daily_card_meta_has_no_delivery_tag():
    """EVAL-FE-R3-13 回归：Wiki 落地页日报卡 meta 行只有日历图标 + 日期。

    Linger wiki-daily-card.tsx L148-151：`<div className="daily-card-meta"><Icon icon={Calendar03Icon} size={14}/><time>…</time></div>`,
    无任何投递状态标签；投递状态属于阅读面板（wiki-graph-daily-panel.tsx）的语义。
    """
    t = _t()
    start = t.index("function wikiDailyCard(rep){")
    end = t.index("/* Linger entityColors", start)
    card = t[start:end]
    assert "已投递" not in card and "未投递" not in card, "落地页日报卡不得带投递状态标签"
    assert 'class="daily-card-meta"' in card
    assert "<time datetime=" in card
    # meta 行结构锁：只有日历图标 <svg> + <time>，不得有任何状态标签 span（L148-151）
    meta_start = card.index('<div class="daily-card-meta">')
    meta_end = card.index("</div>", meta_start)
    meta = card[meta_start:meta_end]
    assert meta.count("<svg") == 1 and meta.count("<time") == 1, meta
    assert 'class="tag' not in meta, "meta 行不得出现 tag 标签"
    # 去掉标签后不得残留只服务该标签的投递状态计算（死变量）
    assert "const delivered=" not in card, "落地页日报卡不应再计算投递状态"
    # 投递状态保留在阅读面板头（dyPanelHtml）
    panel_start = t.index("function dyPanelHtml(item){")
    panel_end = t.index("/* 主渲染", panel_start)
    panel = t[panel_start:panel_end]
    assert "item.status==='sent'||item.status==='delivered'" in panel, "阅读面板头应保留投递状态"
    assert "已投递" in panel and "未投递" in panel

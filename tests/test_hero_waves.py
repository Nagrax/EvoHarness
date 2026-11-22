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
    """56px 图标轨 + 260px 列表栏 + 内容区，三栏网格。"""
    t = _t()
    assert "--app-rail-width:56px" in t
    assert "--app-sidebar-width:260px" in t
    assert "--app-header-height:57px" in t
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
    """图标轨照 Linger 实测：56px 列、32px 圆形目标、悬停出深色 tooltip、无"展开"按钮。"""
    t = _t()
    assert "--app-rail-width:56px" in t
    # tooltip：深底白字、贴图标右侧
    assert "position:absolute;left:calc(100% + 12px);top:50%" in t, "缺 tooltip 定位"
    assert "content:attr(title)" in t, "tooltip 文案应取自 title"
    assert "background:hsl(var(--town-foreground))" in t, "tooltip 应为深底"
    # 32px 圆形目标
    assert "width:32px;height:32px;border-radius:999px" in t
    # Linger 没有"展开导航"这个交互，不得出现
    assert "rail-open" not in t, "Linger 无展开态，不应保留 rail-open"
    assert 'id="sideToggle"' not in t, "不应有展开/折叠按钮"
    # 品牌位是真实 logo
    assert 'class="rail-brand"' in t


def test_all_views_remain_routable():
    """视图仍可路由；考核已于 2026-11-22 按用户要求下线。"""
    t = _t()
    m = re.search(r"const VIEWS=\[([^\]]+)\]", t)
    assert m, "VIEWS 路由表缺失"
    views = ("home", "apps", "work", "org", "goals", "knowledge",
             "skills", "daily", "chat", "approvals")
    for view in views:
        assert f"'{view}'" in m.group(1), f"视图 {view} 缺失"
    for view in views:
        assert f'body[data-view="{view}"]' in t, f"{view} 的显示规则缺失"
    view_ids = ("homeView", "appsView", "workView", "orgView", "goalsView",
                "knowledgeView", "skillsView", "dailyView", "chatView", "approvalView")
    for view_id in view_ids:
        assert f'id="{view_id}"' in t, f"{view_id} 容器丢失"
    assert 'id="evalView"' not in t, "考核视图应已移除"


def test_webgl_ambient_is_gone():
    """Linger 没有 WebGL 波纹；复刻后不得残留旧模块。"""
    t = _t()
    assert "AmbientLightBg" not in t
    assert "ambientBg" not in t
    assert "<canvas" not in t
    assert "hero-waves" not in t


def test_controls_still_addressable():
    t = _t()
    # #srv（模型/账号入口）已由左下角账号菜单取代，见 test_account_menu_replaces_dual_buttons
    for cid in ("nav", "newChat", "sessList", "skRefresh", "skTable", "input",
                "homeTasks", "homeOrg", "dyBody", "status", "modeRow",
                "railAccount", "chatChip", "drawer", "workDrawer",
                "boardPanel", "mobileDock"):
        assert f'id="{cid}"' in t, f"控件 {cid} 丢失"


def test_work_contracts_unchanged():
    t = _t()
    assert "/api/work/org?" in t and "/api/work/view?" in t and "/api/work/knowledge?" in t
    assert "database_not_configured" in t
    from evoharness.__main__ import SEED_OWNER, SEED_TENANT

    assert f"OG_TENANT='{SEED_TENANT}'" in t
    assert f"OG_OWNER='{SEED_OWNER}'" in t
    assert "encodeURIComponent(org)" in t


def test_mobile_layout_and_dock():
    t = _t()
    assert "@media (max-width:700px)" in t
    assert ".dock{display:none" in t.replace(" ", "")
    assert 'id="mobileDock"' in t
    assert "--app-sidebar-width:240px" in t, "窄屏列表栏应收窄"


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
    """单文件零构建：不内嵌大图/字体，也不带 Linger 品牌资产。"""
    t = _t()
    assert HTML.stat().st_size < 400_000, "载荷超出 400 KB"
    # 只允许项目自己的 logo：CSS 变量 + favicon 各一份，单份 < 12 KB
    logos = re.findall(r'data:image/png;base64,([^\")]+)', t)
    assert len(logos) == 2, f"logo 应只有 CSS 变量与 favicon 两份，实际 {len(logos)}"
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

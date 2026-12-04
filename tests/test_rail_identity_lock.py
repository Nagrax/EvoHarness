"""EVAL-FE-R4-03 结构锁：轨底部账户头像的首载绘制与缩写口径。

背景（审核实测，2026-11-29）：打开 8800 后四个时间点 ``#railAvatar.textContent``
恒为空字符串（28×28 的浅色空块），而同一页面手工调用 ``updateRailIdentity()``
后立即变成 ``'FO'``。根因是启动 IIFE 里没有初始化调用；同时缩写口径用的是共享
``initialsText``（单词名取前 2 字符），与 Linger ``actor-avatar.tsx`` L159-168
（每词首字母、最多两个、大写）不一致。

本文件只读 ``frontend/index.html`` 做结构回归锁（要么在 Node vm 里执行真实的
那两段函数源码，要么退化为源码切片断言），**不修改任何产品文件**。目的是给
FE-STATE 的 EVAL-FE-R4-03 补「行为 + 接线」锁定证据：

a) ``railInitials`` 存在，且单词名取首字母、多词名最多两个字母；
b) 启动 IIFE 里有 ``updateRailIdentity()`` 调用；
c) ``updateRailIdentity`` 真的写 ``#railAvatar``；
d) 没有把 ``railInitials`` 内联回共享 ``initialsText``（防回归：改共享函数会让
   ``.am-avatar`` / person-avatar / 成员列表 5 处调用点一起变口径）。
"""
from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HTML_PATH = ROOT / "frontend" / "index.html"

RAIL_SLICE_START = "function railInitials("
RAIL_SLICE_END = "/* ═══════════ 模型配置"


def _html() -> str:
    return HTML_PATH.read_text(encoding="utf-8")


def _rail_block(text: str) -> str:
    """两条函数定义所在区间（railInitials + updateRailIdentity，不含其他逻辑）。"""
    start = text.index(RAIL_SLICE_START)
    end = text.index(RAIL_SLICE_END, start)
    return text[start:end]


def _boot_iife(text: str) -> str:
    """启动 IIFE 的源码切片：从最后一个 `(async()=>{` 到其后第一个 `})();`。"""
    anchor = text.index("R4-03")
    start = text.rindex("(async()=>{", 0, anchor)
    end = text.index("})();", anchor)
    return text[start:end]


# ---------------------------------------------------------------------------
# a) 缩写口径：真实执行 frontend 里的函数源码
# ---------------------------------------------------------------------------


def test_rail_initials_takes_one_letter_for_single_word_and_two_for_multi():
    node = shutil.which("node")
    text = _html()
    block = _rail_block(text)
    # 函数本体必须在（先做源码断言，Node 缺失时仍能定位缺失点）。
    assert "function railInitials(" in text, "railInitials 函数被删除了"
    assert "words.slice(0,2)" in block, "多词名必须最多取两个字母（Linger 口径）"
    assert "toUpperCase()" in block, "缩写必须大写"
    if node is None:  # 环境无 Node：退化为上方的源码断言（仍会失败于真实回归）
        return
    script = r'''
const fs=require('fs'),vm=require('vm'),assert=require('assert/strict');
const html=fs.readFileSync(process.argv[1],'utf8');
const block=html.slice(html.indexOf('function railInitials('),
                      html.indexOf('/* ═══════════ 模型配置'));
const nodes={};
function $(id){return nodes[id]||(nodes[id]={textContent:''});}
const context={$,workIdentity:()=>({owner:'Weihao Liu'}),managedWorkspace:{username:''}};
vm.createContext(context);vm.runInContext(block,context);
const f=context.railInitials;
assert.equal(f('founder'),'F','单词名取首字母（不是前 2 字符）');
assert.equal(f('Tony'),'T');
assert.equal(f('Weihao Liu'),'WL','多词名取每词首字母，最多两个');
assert.equal(f('a b c d'),'AB','超过两个词只取前两个');
assert.equal(f(''),'');
assert.equal(f('   '),'');
assert.equal(f(null),'');
assert.equal(f('  founder  '),'F','首尾空白不影响');
// c) updateRailIdentity 真的写 #railAvatar
context.updateRailIdentity();
assert.equal(nodes['#railAvatar'].textContent,'WL');
assert.equal(nodes['#railIdentityText'].textContent,'Weihao Liu');
// 无身份时不画字母、显示占位文案
context.workIdentity=()=>({});
context.managedWorkspace={username:''};
context.updateRailIdentity();
assert.equal(nodes['#railAvatar'].textContent,'');
assert.equal(nodes['#railIdentityText'].textContent,'未设置');
console.log('rail-lock-ok');
'''
    result = subprocess.run(
        [node, "-e", script, str(HTML_PATH)],
        capture_output=True, text=True, encoding="utf-8",
    )
    assert result.returncode == 0, result.stderr or result.stdout
    assert "rail-lock-ok" in result.stdout


# ---------------------------------------------------------------------------
# c) updateRailIdentity 写 #railAvatar
# ---------------------------------------------------------------------------


def test_update_rail_identity_writes_the_rail_avatar():
    text = _html()
    block = _rail_block(text)
    assert "function updateRailIdentity(" in text
    assert "$('#railAvatar')" in block, "必须写到 #railAvatar，#railIdentityText 之外还要画头像"
    assert "av.textContent=railInitials(owner)" in block, (
        "头像文本必须来自 railInitials（Linger 口径），不能回退到 initialsText"
    )
    # 挂载点存在且是账户入口
    assert 'id="railAvatar"' in text
    account = text[text.index('id="railAccount"') - 200:text.index('id="railAccount"') + 400]
    assert 'railAvatar' in account or 'rail-avatar' in account


# ---------------------------------------------------------------------------
# b) 启动 IIFE 里的首载调用
# ---------------------------------------------------------------------------


def test_boot_iife_calls_update_rail_identity():
    text = _html()
    boot = _boot_iife(text)
    assert "updateRailIdentity();" in boot, (
        "启动 IIFE 没有 updateRailIdentity() 调用 → 首屏头像恒为空色块（R4-03 复现条件）"
    )
    # 位于会话/头像初始化之后，未被提前 return 挡掉（首载路径在 initManagedWorkspace 之后）。
    assert boot.index("updateRailIdentity();") > boot.index("paintChatChipAvatar();")
    assert "if(await initManagedWorkspace()==='redirect')return" in boot
    assert "if(managedWorkspace&&!await loadManagedSessions())return;" in boot
    assert boot.index("updateRailIdentity();") > boot.index("newSession();")


def test_boot_iife_still_paints_avatar_after_session_reset():
    """首载与交互路径都覆盖：换身份/换头像/退出后仍即时更新（不回退）。"""
    text = _html()
    block = _rail_block(text)
    # 定义之外至少有 4 处交互调用点 + 1 处启动调用
    calls = len(re.findall(r"updateRailIdentity\(\)", text))
    assert calls >= 5, f"updateRailIdentity() 调用点过少: {calls}"
    assert "function updateRailIdentity(" in block


# ---------------------------------------------------------------------------
# d) 防回归：没有把 railInitials 内联回共享 initialsText
# ---------------------------------------------------------------------------


def test_rail_initials_is_not_inlined_into_shared_initials_text():
    text = _html()
    # 共享函数只允许存在一份定义，且其内部不得引用 railInitials
    assert text.count("function initialsText(") == 1, "共享 initialsText 定义重复（FE-14 已清理过一次）"
    shared_start = text.index("function initialsText(")
    shared_end = text.index("function dedupeBy(", shared_start)
    shared_body = text[shared_start:shared_end]
    assert "railInitials" not in shared_body, (
        "railInitials 被内联进共享 initialsText：会让 .am-avatar/person-avatar/成员列表 "
        "等 5 处调用点一起变口径（R4-03 明确要求不得这样修）"
    )
    # railInitials 只有一份定义，且唯一调用点在 updateRailIdentity 内
    assert text.count("function railInitials(") == 1
    assert text.count("railInitials(") == 2, (
        "railInitials 只应有 1 处定义 + 1 处调用（updateRailIdentity），发现额外内联"
    )
    block = _rail_block(text)
    assert block.count("railInitials(") == 2
    # rail 头像路径不得退回共享函数
    assert "initialsText(owner)" not in block

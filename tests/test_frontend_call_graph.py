"""守卫：frontend/index.html 里不得存在"调用了一个从未定义的函数"。

背景（都是真实事故，不是假设）：
- `renderGlobalSkillsFallback()` 在某次重构中被删，调用点留下 → 点技能永远显示
  「技能加载失败，请检查权限」，连续多任接手都去查权限。
- `setBoard()` 在板块切换统一到 `setView()` 后仍被 3 处调用 → 点 wiki 文档行、
  右栏「查看全部」、wiki 返回全部抛 ReferenceError，页面看起来"乱码/混乱"。
- `openDocById()` 从未存在，靠 `typeof === 'function'` 静默吞掉 → 点文档没反应。

这类"悬空调用"不会被 `node --check` 发现（语法合法），也不会被现有断言覆盖。

实现说明（为什么不剥字符串）：脚本里有 `/['"]/` 这类正则字面量，
朴素的状态机会把它当字符串起点，吞掉后面上千行代码（实测）。
因此这里只剥注释，定义名从原始脚本收集、调用名从去注释脚本收集；
字符串里的伪调用由 ALLOW 兜底，宁可少量误报也不要漏报。

维护方式：若新增了合法的浏览器全局/第三方全局，把它加到 BUILTINS；
若命中的是解析误报，加到 ALLOW 并写明原因。
不要为了让测试变绿而删产品代码里的真实调用。
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HTML_PATH = ROOT / "frontend" / "index.html"

KEYWORDS = {
    "if", "for", "while", "switch", "catch", "return", "function", "typeof",
    "new", "await", "async", "else", "do", "try", "delete", "void", "in",
    "of", "instanceof", "throw", "case", "with", "yield",
}

BUILTINS = set("""
Array Object String Number Boolean Math JSON Date RegExp Promise Map Set WeakMap
WeakSet Symbol Error TypeError RangeError SyntaxError parseInt parseFloat isNaN
isFinite encodeURIComponent decodeURIComponent encodeURI decodeURI setTimeout
setInterval clearTimeout clearInterval requestAnimationFrame
cancelAnimationFrame queueMicrotask structuredClone fetch alert confirm prompt
Intl URL URLSearchParams Blob File FileReader FormData Headers Request Response
AbortController Audio Image Event CustomEvent MutationObserver IntersectionObserver
ResizeObserver matchMedia getComputedStyle scrollTo addEventListener
removeEventListener dispatchEvent btoa atob crypto localStorage sessionStorage
document window navigator console history location performance Notification
Worker WebSocket EventSource TextEncoder TextDecoder CSS MouseEvent KeyboardEvent
DragEvent ClipboardEvent Option MediaRecorder XMLHttpRequest Uint8Array Uint32Array
Float32Array Int16Array ArrayBuffer DataView ImageData OffscreenCanvas speechSynthesis
SpeechSynthesisUtterance webkitSpeechRecognition getSelection requestIdleCallback
cancelIdleCallback reportError
""".split())

# 解析误报白名单：每条都必须写原因，不允许空理由。
ALLOW = {
    "hsl": "CSS 颜色函数，出现在未加引号的内联样式片段里",
    "var": "CSS var()，同上",
    "rotate": "CSS transform 片段",
    "translate": "CSS transform 片段",
    "matrix": "CSS transform 片段",
    "resolve": "Promise executor 的形参（(resolve) => ...）被当成调用扫描",
    "reject": "Promise executor 的形参",
    "closest": "对象方法调用的扫描边界情况，实为 el.closest(...)",
    "field": "对象字面量的方法简写 field(...)",
    "graph": "对象字面量的方法简写 graph(...)",
    "employees": "对象字面量的方法简写 employees(...)",
    "panelTabKey": "对象字面量的方法简写 panelTabKey(...)",
    "bucketStart": "对象字面量的方法简写 bucketStart(...)",
    "u0000": "正则/转义片段",
    "Highlights": "Intl 相关构造的误报",
    "Next": "框架/全局构造的误报",
    "repeat": "内联样式字符串 grid-template-columns:repeat(...) 被当成函数调用扫描",
    "minmax": "内联样式字符串 minmax(...) 被当成函数调用扫描",
}


def _largest_script(html: str) -> str:
    scripts = re.findall(r"<script[^>]*>(.*?)</script>", html, re.S)
    assert scripts, "frontend/index.html 里没有 <script> 段"
    return max(scripts, key=len)


def _strip_comments(code: str) -> str:
    """只去注释，不动字符串（正则字面量会让朴素状态机误吞代码）。"""
    out: list[str] = []
    i, n = 0, len(code)
    while i < n:
        ch = code[i]
        nxt = code[i + 1] if i + 1 < n else ""
        if ch == "/" and nxt == "/":
            j = code.find("\n", i)
            if j < 0:
                break
            i = j
            continue
        if ch == "/" and nxt == "*":
            j = code.find("*/", i + 2)
            i = n if j < 0 else j + 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _defined_names(code: str) -> set[str]:
    names: set[str] = set()
    names.update(re.findall(r"\bfunction\s+([A-Za-z_$][\w$]*)", code))
    names.update(re.findall(r"\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)", code))
    names.update(re.findall(r"\bclass\s+([A-Za-z_$][\w$]*)", code))
    for params in re.findall(r"\bfunction\s*[A-Za-z_$\w]*\s*\(([^)]*)\)", code):
        for part in params.split(","):
            name = part.strip().split("=")[0].strip()
            if re.fullmatch(r"[A-Za-z_$][\w$]*", name):
                names.add(name)
    for params in re.findall(r"\(([^()]*)\)\s*=>", code):
        for part in params.split(","):
            name = part.strip().split("=")[0].strip()
            if re.fullmatch(r"[A-Za-z_$][\w$]*", name):
                names.add(name)
    names.update(re.findall(r"\bcatch\s*\(\s*([A-Za-z_$][\w$]*)", code))
    names.update(re.findall(r"\b(?:for|of)\s*\(\s*(?:const|let|var)\s+([A-Za-z_$][\w$]*)", code))
    return names


def _called_names(code: str) -> set[str]:
    return set(re.findall(r"(?<![.\w$])([A-Za-z_$][\w$]*)\s*\(", code))


def _dangling(code: str) -> list[str]:
    defined = _defined_names(code)
    return sorted(
        name
        for name in _called_names(_strip_comments(code))
        if name not in defined
        and name not in BUILTINS
        and name not in KEYWORDS
        and name not in ALLOW
    )


def test_no_dangling_function_calls() -> None:
    html = HTML_PATH.read_text(encoding="utf-8")
    dangling = _dangling(_largest_script(html))
    assert dangling == [], (
        "frontend/index.html 调用了未定义的函数（可能在某次重构中被删/改名）："
        f"{dangling}。请改调用点或恢复定义；若是解析误报，把理由写进 ALLOW。"
    )


def test_scanner_detects_dangling_calls() -> None:
    """自检：扫描器真的能抓到悬空调用，而不是永远返回空列表。"""
    sample = """
    function realHelper(){ return 1; }
    const alsoReal = () => 2;
    realHelper();
    alsoReal();
    ghostHelper();
    """
    assert _dangling(sample) == ["ghostHelper"]

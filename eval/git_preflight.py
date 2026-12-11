#!/usr/bin/env python3
"""提交前敏感文件审计：绝不把凭据/profile/大产物带进 git。

为什么必须做（2026-10-29 用户授权 git 后的第一件事）：
本仓库里有几类**绝不能进版本库**的东西：
1. `LIVE_BUDGET.json` —— 含 `credentials` / `endpoint` 字段
2. `.env` / `*.key` / `*.pem`
3. 浏览器 profile（cookie / localStorage / 登录态）
4. 大型产物（单文件 > 5MB 的抓取页 / 包）
5. 运行产物目录（eval/runs、.zale 的会话数据）

本脚本做三件事：
① 扫描 **未跟踪 + 已修改** 文件里的敏感模式
② 报告**会被提交**的高风险文件
③ 给出 .gitignore 建议（不自动改）
"""
from __future__ import annotations

import json
import ast
import io
import re
import subprocess
import sys
import tokenize
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]

# 敏感文件名/路径模式
SENSITIVE_PATH = [
    r"(^|/)\.env(?!(?:\.example|\.sample)$)($|\.)",
    r"(^|/)\.envrc$",
    r"\.key$", r"\.pem$", r"\.p12$", r"\.pfx$",
    r"LIVE_BUDGET\.json$",
    # 凭据「文件」仍是高危，但不能再按裸子串 `credentials` 判——那样会把源码目录
    # `zale/credentials/`（EH-12 的 SecretRef 存储模块）也算成敏感路径，
    # 使 legit 的源码文件永远无法通过 preflight（复核 B1）。这里只匹配
    # 文件名/后缀形态，不匹配目录段：`credentials/`、`credentials/store.py` 不命中，
    # `credentials.json`、`deploy.credentials`、`*credential*.json` 仍命中。
    r"(^|/)credentials($|\.(json|ya?ml|toml|ini|cfg|conf|txt|env)$)",
    r"\.credentials$",
    r"(?i)(^|/)[^/]*credential[^/]*\.(json|ya?ml|toml|ini|cfg|conf|txt|env)$",
    r"browser-profile",
    r"(^|/)\.ssh/",
    r"id_rsa",
    r"cookies?\.(json|txt)$",
    r"\.(?:zale|evoharness)/",
    r"^eval/runs/",
    r"^eval/data/",
    r"(^|/)node_modules/",
    r"__pycache__/",
    r"\.pyc$",
]

# 文件内容里的凭据模式
SECRET_PATTERNS = [
    (r"sk-[A-Za-z0-9]{16,}", "openai-style key"),
    (r"AKIA[0-9A-Z]{16}", "aws access key"),
    (r"ghp_[A-Za-z0-9]{20,}", "github token"),
    (r"-----BEGIN (RSA |EC )?PRIVATE KEY-----", "private key"),
    (r"""(?i)api[_-]?key\s*[:=]\s*["'][^"'\r\n]{12,}""", "api_key assignment"),
    (r"""(?i)password\s*[:=]\s*["'][^"'\r\n]{8,}""", "password assignment"),
    (r"(?i)bearer\s+[A-Za-z0-9._-]{20,}", "bearer token"),
]

SKIP_DIRS = {".git", "node_modules", "__pycache__", ".pytest_cache"}
BIG_FILE = 5 * 1024 * 1024


def secret_labels(text: str, *, python_source: bool = False) -> list[str]:
    """Keep real assignment detection, distinguishing Python parser literals.

    A setting-name literal is distinct from an assigned credential value.
    When a match starts inside a Python literal, inspect its decoded contents;
    embedded configuration secrets remain detectable, without joining source
    code after the literal onto a phantom credential value.
    """
    strings = []
    if python_source:
        offsets = [0]
        for line in text.splitlines(keepends=True):
            offsets.append(offsets[-1] + len(line))
        try:
            for token in tokenize.generate_tokens(io.StringIO(text).readline):
                if token.type == tokenize.STRING:
                    strings.append((offsets[token.start[0]-1] + token.start[1],
                                    offsets[token.end[0]-1] + token.end[1], token.string))
        except (tokenize.TokenError, IndentationError, SyntaxError):
            strings = []  # malformed source still receives the raw scan
    found = []
    for pattern, label in SECRET_PATTERNS:
        for match in re.finditer(pattern, text):
            literal = next((value for start, end, value in strings
                            if start <= match.start() < end), None)
            if literal is not None and label in {"api_key assignment", "password assignment"}:
                try:
                    value = ast.literal_eval(literal)
                    if isinstance(value, bytes):
                        value = value.decode("utf-8", errors="replace")
                    if isinstance(value, str) and not re.search(pattern, value):
                        continue
                except (ValueError, SyntaxError):
                    pass  # retain the original finding if decoding fails
            found.append(label)
            break
    return found


def git(*args: str) -> str:
    # core.quotepath=false + utf-8：porcelain 默认把非 ASCII 路径转义成 "\345\225…"
    # 且按本地代码页解码。未反转义的 "\345…" 在 Windows pathlib 里会被当作盘根
    # 相对路径，relative_to(REPO) 随即抛 ValueError（仓库含中文目录名时必现）。
    return subprocess.run(["git", "-c", "core.quotepath=false", *args], cwd=str(REPO),
                          capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=180).stdout


def candidate_files() -> list[Path]:
    """未跟踪 + 已修改 + 已暂存的文件。"""
    # Enumerate files, including children of new directories. NUL-delimited
    # names preserve whitespace, Chinese and literal arrows in real filenames.
    raw = git("status", "--porcelain", "-z", "--untracked-files=all")
    out: set[str] = set()
    if "\0" in raw:
        records = iter(raw.split("\0"))
        for record in records:
            if not record:
                continue
            out.add(record[3:])
            if "R" in record[:2] or "C" in record[:2]:
                next(records, None)  # porcelain -z puts the old path second
    else:
        # Compatibility with line-oriented status readers.
        for line in raw.splitlines():
            if line.strip():
                out.add(line[3:].strip().strip('"'))
    return [REPO / p for p in sorted(out)]


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    files = candidate_files()
    sensitive: list[dict] = []
    secrets: list[dict] = []
    big: list[dict] = []

    for path in files:
        rel = path.relative_to(REPO).as_posix()
        for pattern in SENSITIVE_PATH:
            if re.search(pattern, rel):
                sensitive.append({"path": rel, "rule": pattern})
                break
        if not path.is_file():
            continue
        try:
            size = path.stat().st_size
        except OSError:
            continue
        if size > BIG_FILE:
            big.append({"path": rel, "mb": round(size / 1024 / 1024, 1)})
        # 只扫文本，且跳过明显二进制
        if size > 1_000_000 or path.suffix.lower() in {".png", ".jpg", ".zip", ".exe", ".dll"}:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        labels = secret_labels(text, python_source=path.suffix.lower() in {".py", ".pyw"})
        if labels:
            secrets.append({"path": rel, "kind": labels[0]})

    report = {
        "ok": not (sensitive or secrets or big),
        "candidateFiles": len(files),
        "sensitivePaths": sensitive[:40],
        "possibleSecrets": secrets[:40],
        "oversize": big[:20],
    }
    out = REPO / "eval" / "runs" / "git-preflight.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(f"candidate files: {len(files)}")
    print(f"\n敏感路径（必须排除）: {len(sensitive)}")
    for item in sensitive[:12]:
        print(f"  {item['path'][:80]}  <- {item['rule']}")
    print(f"\n疑似凭据（必须检查）: {len(secrets)}")
    for item in secrets[:12]:
        print(f"  {item['path'][:70]}  [{item['kind']}]")
    print(f"\n超大文件: {len(big)}")
    for item in big[:8]:
        print(f"  {item['path'][:70]}  {item['mb']} MB")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

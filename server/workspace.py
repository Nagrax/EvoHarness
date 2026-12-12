
from zale.compat import env_get, state_root
import hashlib
import json
import os
import re
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError
from starlette.concurrency import run_in_threadpool

from zale.organization import access


PREFIX = "/workspace"
ORIGIN = env_get("ZALE_WORKSPACE_ORIGIN", "").rstrip("/")
PUBLIC_ASSETS = {"/logo.png"}
PUBLIC_API = {"/api/access/login", "/api/access/register"}
# 飞书授权回调是跨站顶层跳转（SameSite=Strict 的会话 cookie 不会随行），
# 它靠一次性 state 而不是 cookie 鉴权，所以放行到路由自己校验 state。
PUBLIC_REDIRECT_API = {"/api/auth/feishu/callback"}
# 资料库（本人文档，/api/docs* 自带 principal 归属校验）与连接器目录（只读）。
# Linger 的资料库与连接器对所有账号开放；工作区账号此前被整条边界拦成 404，
# 前端只能显示「读取资料库失败」。
LIBRARY_API = {"/api/docs", "/api/docs/tree", "/api/docs/item", "/api/docs/delete",
               "/api/docs/import", "/api/docs/comments",
               "/api/docs/comments/resolve", "/api/docs/comments/delete",
               "/api/docs/revisions", "/api/connectors",
               # 会议列表：资料库「会议」页签与侧栏会议组的数据源。Linger 里
               # 会议是资料库的一等公民；此前边界把它拦成 404，前端只能隐藏。
               "/api/meetings"}
# 消息附件：上传/下载/元数据都按主体隔离（owner 写在 .meta.json，读取时校验），
# 工作区账号也有自己的对话附件，所以边界放行；请求体是原始字节而非 JSON。
ATTACHMENT_API = {"/api/attachments", "/api/attachments/item", "/api/attachments/list"}
# 工作区里允许的写请求体类型：普通接口是 JSON，附件上传是原始字节。
_WRITE_CONTENT_TYPES = {"application/json", "application/octet-stream"}
# 账号自己的配置面：凭据（加密存储，按 subject 隔离）与飞书授权。
# 这三条此前被边界拦成 404，前端只能显示「服务端还没配置飞书凭据」——
# 而宿主的 /api/auth/feishu/status 实际上早已 ready。
ACCOUNT_SETTINGS_API = {"/api/auth/feishu/status", "/api/auth/feishu/start",
                        "/api/auth/feishu/callback",
                        "/api/credentials", "/api/credentials/revoke",
                        "/api/agent/instructions",
                        # Runtime 设置：模型清单与「模型 / 思考强度」偏好。
                        # Linger 的 Runtime 设置对每个账号开放，工作区不能只读。
                        "/api/agent/runtime", "/api/agent/runtime/models",
                        "/api/agent/runtime/test",
                        "/api/connectors/composio/key", "/api/connectors/composio/connect",
                        "/api/connectors/connect", "/api/connectors/status", "/api/connectors/revoke",
                        "/api/connectors/authorize", "/api/connectors/import"}
ACCOUNT_API = {"/api/access/me", "/api/access/logout", "/api/access/organization",
               "/api/access/invitation", "/api/access/employee", "/api/access/delegate",
               "/api/access/artifact", "/api/access/memory", "/api/access/feishu/task",
               "/api/access/chat", "/api/access/chat/history", "/api/access/chat/sessions",
               # 会话重命名/删除（Linger 会话行菜单）：不放进白名单就是 404，
               # 前端只能显示「工作区暂不支持」，而用户要的是能改能删。
               "/api/access/chat/rename", "/api/access/chat/delete",
               "/api/access/chat/stop", "/api/access/skills/import", "/api/access/voice/transcribe"}


def personal_chat_config(principal):
    """Only the operator profile can supply a hosted model or its credential.

    BYOK（自带密钥）优先：账号在 Runtime 设置里填了自己的 OpenAI 兼容端点 +
    密钥后，对话直接走那个端点，而不是宿主 .env 的网关。密钥从加密库取，
    只在这个函数里解密一次，明文不出 ``PersonalChatConfig``。
    """
    from server import app as web
    from server.personal_chat import PersonalChatConfig

    if env_get("ZALE_PERSONAL_CHAT_ENABLED") != "1":
        return None
    # 账号在 Runtime 设置里选过的模型 / 思考强度优先；没选就沿用宿主 .env。
    preference = web.read_runtime_preference(principal)
    model = (preference.get("model") or "").strip() or web.MODEL
    effort = (preference.get("effort") or "").strip()
    base_url = (preference.get("base_url") or "").strip()
    api_base = web.API_BASE
    api_key = web.API_KEY
    if base_url:
        # BYOK 端点：必须有这个账号自己的密钥，否则不把它当成可用端点。
        _secret_id, byok_key = web.read_byok_credential(principal)
        if byok_key:
            api_base = base_url
            api_key = byok_key
            use_openai = True
        else:
            use_openai = web.USE_OPENAI
    else:
        use_openai = web.USE_OPENAI
    if not use_openai:
        return None
    return PersonalChatConfig(
        api_base=api_base, api_key=api_key, model=model,
        timeout_seconds=float(env_get("ZALE_PERSONAL_CHAT_TIMEOUT", "600")),
        default_token_limit=int(env_get("ZALE_PERSONAL_CHAT_TOKEN_LIMIT", "0")),
        reasoning_effort=effort,
    )


class Credentials(BaseModel):
    username: str = Field(max_length=48)
    password: str = Field(max_length=128)
    invitation: str = Field(default="", max_length=128)


class Setup(BaseModel):
    name: str = Field(default="", max_length=80)
    org_id: str = Field(default="", max_length=52)


class Delegation(BaseModel):
    task_id: int = Field(gt=0)
    employee: str = Field(max_length=52)


class Memory(BaseModel):
    task_id: int = Field(gt=0)
    subject: str = Field(min_length=1, max_length=120)
    value: str = Field(min_length=1, max_length=4000)


class FeishuTask(BaseModel):
    org_id: str = Field(max_length=52)
    space_id: str = Field(max_length=52)
    message_id: str = Field(max_length=100)
    title: str = Field(min_length=1, max_length=120)
    criteria: str = Field(min_length=1, max_length=1000)
    reviewer: str = Field(default="", max_length=52)


class SkillImport(BaseModel):
    space_id: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=64)
    description: str = Field(default="", max_length=500)
    content: str = Field(min_length=1, max_length=60000)


SKILL_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,47}")
_VOICE_WINDOW: dict[str, list[float]] = {}


class VoiceAudio(BaseModel):
    audio_base64: str = Field(min_length=1)
    format: str = Field(default="wav", max_length=16)
    language: str = Field(default="", max_length=16)


def read_artifact(artifact, run):
    if artifact.generation != run.generation or artifact.task_revision != run.task_revision:
        raise ValueError("artifact_stale")
    file = Path(artifact.path).resolve()
    if not file.is_relative_to(Path(run.output_root).resolve()):
        raise ValueError("artifact_scope_invalid")
    with file.open("rb") as stream:
        data = stream.read(256 * 1024 + 1)
    if len(data) > 256 * 1024 or hashlib.sha256(data).hexdigest() != artifact.sha256:
        raise ValueError("artifact_size_or_integrity")
    return data.decode("utf-8", errors="replace")


def error(code, status):
    return JSONResponse({"ok": False, "reason_code": code}, status_code=status)


def install(app, get_api, frontend: Path):
    url = urlsplit(ORIGIN)
    if url.scheme != "https" or not url.hostname or url.path or url.query or url.fragment or url.username:
        raise ValueError("ZALE_WORKSPACE_ORIGIN must be an HTTPS origin")

    def identity(token):
        if not token:
            return None
        with get_api()._session() as db:
            return access.identify(db, token)

    @app.middleware("http")
    async def workspace_boundary(request: Request, call_next):
        path, method = request.url.path, request.method
        if (path not in {"/", "/access", "/api/health"} | PUBLIC_ASSETS | PUBLIC_API | PUBLIC_REDIRECT_API | ACCOUNT_SETTINGS_API | ACCOUNT_API | LIBRARY_API | ATTACHMENT_API
                and not path.startswith("/api/work/")
                and not path.startswith("/assets/")):
            return error("workspace_route_not_found", 404)
        if method != "GET" and method != "HEAD" and (
            request.headers.get("origin") != ORIGIN
            or request.headers.get("content-type", "").split(";", 1)[0] not in _WRITE_CONTENT_TYPES
            or (path in ATTACHMENT_API
                and request.headers.get("content-type", "").split(";", 1)[0] != "application/octet-stream")
        ):
            return error("workspace_same_origin_required", 403)
        if (path not in PUBLIC_API | PUBLIC_ASSETS | PUBLIC_REDIRECT_API and path != "/api/health"
                and not path.startswith("/assets/")):
            request.state.workspace_principal = await run_in_threadpool(identity, request.cookies.get(access.COOKIE))
            if request.state.workspace_principal is None:
                if path == "/":
                    return RedirectResponse(PREFIX + "/access", status_code=303)
                if path != "/access":
                    return error("workspace_login_required", 401)
            claimed_subject = request.headers.get("x-workspace-subject")
            principal = request.state.workspace_principal
            if principal and claimed_subject and claimed_subject != principal["subject"]:
                response = error("workspace_identity_changed", 409)
                response.headers["X-Workspace-Reload"] = "1"
                response.headers["Cache-Control"] = "no-store"
                return response
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        return response

    from server import personal_chat
    personal_chat.install(app, get_api, personal_chat_config)

    @app.get("/access", include_in_schema=False)
    def access_page():
        return FileResponse(frontend / "workspace-access.html")

    @app.get("/logo.png", include_in_schema=False)
    def workspace_logo():
        return FileResponse(frontend.parent / "logo.png", media_type="image/png")

    def authenticate(request, credentials, *, signup):
        try:
            with get_api()._session() as db:
                args = (db, credentials.username, credentials.password)
                previous = request.cookies.get(access.COOKIE, "")
                token = (access.register(*args, credentials.invitation, previous)
                         if signup else access.login(*args, previous))
        except IntegrityError:
            return error("registration_conflict", 409)
        except ValueError as exc:
            code = getattr(exc, "code", str(exc))
            return error(code, 429 if code == "try_again_later" else 400)
        if not token:
            return error("invalid_credentials", 401)
        response = JSONResponse({"ok": True})
        response.set_cookie(access.COOKIE, token, path=PREFIX + "/", httponly=True, secure=True,
                            samesite="strict", max_age=int(access.SESSION_DURATION.total_seconds()))
        return response

    @app.post("/api/access/login", include_in_schema=False)
    def login(request: Request, body: Credentials):
        return authenticate(request, body, signup=False)

    @app.post("/api/access/register", include_in_schema=False)
    def register(request: Request, body: Credentials):
        return authenticate(request, body, signup=True)

    @app.get("/api/access/me", include_in_schema=False)
    def me(request: Request):
        from server import workspace_feishu

        principal = request.state.workspace_principal
        with get_api()._session() as db:
            organizations = access.organizations(db, principal)
            for org in organizations:
                org["feishu_spaces"] = workspace_feishu.spaces(db, org["id"]) if org["manage"] else []
            return {"ok": True, "data": {**principal, "organizations": organizations}}

    @app.post("/api/access/logout", include_in_schema=False)
    def logout(request: Request):
        with get_api()._session() as db:
            access.logout(db, request.cookies.get(access.COOKIE))
        response = JSONResponse({"ok": True})
        response.delete_cookie(access.COOKIE, path=PREFIX + "/", secure=True, httponly=True, samesite="strict")
        return response

    def setup(request, body, op):
        subject = request.state.workspace_principal["subject"]
        try:
            with get_api()._session() as db:
                if op == "organization":
                    if not request.state.workspace_principal["can_bootstrap"]:
                        return error("organization_bootstrap_not_granted", 403)
                    data = {"org_id": access.create_org(db, subject, body.name)}
                elif op == "invitation":
                    if not body.org_id:
                        return error("organization_required", 400)
                    data = {"invitation": access.issue_invitation(db, body.org_id, actor=subject)}
                else:
                    data = {"employee": access.add_ai(db, subject, body.org_id, body.name)}
        except ValueError as exc:
            code = getattr(exc, "code", str(exc))
            return error(code, 403 if code.endswith(("not_granted", "not_active")) else 400)
        return {"ok": True, "data": data}

    @app.post("/api/access/organization", include_in_schema=False)
    def create_org(request: Request, body: Setup):
        return setup(request, body, "organization")

    @app.post("/api/access/invitation", include_in_schema=False)
    def invite(request: Request, body: Setup):
        return setup(request, body, "invitation")

    @app.post("/api/access/employee", include_in_schema=False)
    def add_ai(request: Request, body: Setup):
        return setup(request, body, "employee")

    @app.post("/api/access/delegate", include_in_schema=False)
    def delegate(request: Request, body: Delegation):
        return access.delegate(get_api(), request.state.workspace_principal, body.task_id, body.employee)

    @app.post("/api/access/feishu/task", include_in_schema=False)
    def feishu_task(request: Request, body: FeishuTask):
        from server import workspace_feishu

        try:
            return workspace_feishu.import_task(get_api(), request.state.workspace_principal, **body.model_dump())
        except ValueError as exc:
            return error(getattr(exc, "code", str(exc)), 403)

    @app.post("/api/access/skills/import", include_in_schema=False)
    def skills_import(request: Request, body: SkillImport):
        """导入一份自己的 Skill（对应 Linger 的添加 Skill）。

        文件头由服务端按本人范围（组织 / 空间 / 账号）生成，正文由用户提供；
        只有本人范围内的任务读得到，别人导入的同名 Skill 互不可见。
        """
        from agents.skill_evolution import _skill_io_path
        from zale.organization.models import BusinessSpace

        principal = request.state.workspace_principal
        subject = str((principal or {}).get("subject") or "")
        if not subject:
            return error("workspace_login_required", 401)
        name = body.name.strip().lower()
        if not SKILL_NAME.fullmatch(name):
            return error("skill_name_invalid", 400)
        with get_api()._session() as db:
            space = db.get(BusinessSpace, body.space_id.strip())
            if (space is None or not space.enabled
                    or space.org_id not in ((principal or {}).get("org_ids") or [])):
                return error("space_not_authorized", 403)
        content = body.content.replace("\r\n", "\n").lstrip("\ufeff")
        # 用户粘贴的是整份 SKILL.md 时只取正文：文件头必须由服务端生成
        if content.startswith("---"):
            head, sep, rest = content.partition("\n---")
            if sep:
                content = rest.lstrip("-").lstrip("\n")
        if not content.strip():
            return error("skill_content_required", 400)
        # 描述进 YAML 文件头：压成一行并去掉会破坏解析的符号
        description = re.sub(r"\s+", " ", re.sub(r"[:#\"'{}[\]&*!|>%@`]", " ", body.description)).strip()[:500]
        configured = env_get("ZALE_SKILLS_ROOT", "").strip()
        root = Path(configured) if configured else state_root(Path.home()) / "skills"
        owner_tag = hashlib.sha256(subject.encode()).hexdigest()[:10]
        directory = _skill_io_path(root / f"{name}-{owner_tag}")
        target = directory / "SKILL.md"
        if target.is_file():
            return error("skill_already_exists", 409)
        scope = json.dumps({"tenant": access.NAMESPACE, "space": space.space_id, "owner": subject,
                            "producer": "workspace-import", "source_revision": 1})
        directory.mkdir(parents=True, exist_ok=True)
        staged = directory / f".i-{uuid4().hex[:12]}"
        try:
            staged.write_text(
                f"---\nname: {name}\ndescription: {description}\nversion: 1.0.0\n"
                f"scope-json: {scope}\n---\n{content.strip()}\n", encoding="utf-8")
            os.replace(staged, target)
        finally:
            staged.unlink(missing_ok=True)
        return {"ok": True, "data": {"skill": name, "space_id": space.space_id}}

    @app.post("/api/access/voice/transcribe", include_in_schema=False)
    async def voice_transcribe(request: Request, body: VoiceAudio):
        """工作区账号的语音转写：与宿主共用同一个转写后端，按账号限流（每分钟 30 段）。

        这台服务器没有配置转写服务也没有本机 Whisper 时如实返回 voice_not_configured，
        前端据此弹出说明，不让语音按钮没反应。
        """
        import base64
        import time
        from server import app as web

        subject = str((request.state.workspace_principal or {}).get("subject") or "")
        if not web._ASR_BACKEND:
            return error("voice_not_configured", 503)
        now = time.monotonic()
        window = [moment for moment in _VOICE_WINDOW.get(subject, []) if now - moment < 60]
        if len(window) >= 30:
            return error("try_again_later", 429)
        window.append(now)
        _VOICE_WINDOW[subject] = window
        try:
            raw = base64.b64decode(body.audio_base64 or "", validate=False)
        except Exception:  # noqa: BLE001
            raw = b""
        if not raw:
            return error("empty_audio", 400)
        if len(raw) > 25 * 1024 * 1024:
            return error("audio_too_large", 413)
        return await web.transcribe_audio(raw, body.format, body.language)

    @app.get("/api/access/artifact", include_in_schema=False)
    def artifact(request: Request, artifact_id: str):
        from zale.models import Task
        from zale.work.models import Artifact, ExecutionRun

        api = get_api()
        with api._session() as db:
            row = db.get(Artifact, artifact_id)
            run = db.get(ExecutionRun, row.run_id) if row else None
            task = db.get(Task, run.task_id) if run else None
            if (not task or row.kind not in {"answer", "evidence"}
                    or api._principal_task_denial(db, request.state.workspace_principal, task)):
                return error("artifact_not_available", 404)
            try:
                return {"ok": True, "data": {"text": read_artifact(row, run), "sha256": row.sha256}}
            except (ValueError, OSError):
                return error("artifact_not_available", 409)

    @app.post("/api/access/memory", include_in_schema=False)
    def memory(request: Request, body: Memory):
        from sqlalchemy import select
        from zale.knowledge.models import KnowledgeClaim
        from zale.knowledge.service import record_claim
        from zale.models import Task, TaskEvent
        from zale.work.models import Artifact, ExecutionRun

        api = get_api()
        subject, value = body.subject.strip(), body.value.strip()
        principal = request.state.workspace_principal
        if not subject or not value:
            return error("memory_subject_and_value_required", 400)
        with api._session() as db:
            task = db.get(Task, body.task_id)
            if not task or api._principal_task_denial(db, principal, task, write=True):
                return error("principal_target_not_authorized", 403)
            if task.status != "done":
                return error("memory_requires_accepted_task", 409)
            event = db.scalar(select(TaskEvent).where(TaskEvent.task_id == task.id,
                              TaskEvent.event_type == "acceptance_passed").order_by(TaskEvent.id.desc()).limit(1))
            accepted = json.loads(event.evidence_message_ids) if event else []
            run = db.get(ExecutionRun, accepted[0][4:]) if len(accepted) == 1 and accepted[0].startswith("run:") else None
            if run is None or run.task_id != task.id or run.task_revision != task.revision:
                return error("memory_requires_accepted_run", 409)
            rows = list(db.scalars(select(Artifact).where(Artifact.run_id == run.id,
                                         Artifact.kind.in_(("answer", "evidence"))).order_by(Artifact.kind)))
            if {row.kind for row in rows} != {"answer", "evidence"}:
                return error("memory_requires_delivery_evidence", 409)
            try:
                for row in rows:
                    read_artifact(row, run)
            except (ValueError, OSError):
                return error("memory_requires_delivery_evidence", 409)
            refs = [f"artifact:{row.id}@{row.sha256}" for row in rows]
            current = db.scalar(select(KnowledgeClaim).where(KnowledgeClaim.org_id == task.org_id,
                                KnowledgeClaim.space_id == task.space_id, KnowledgeClaim.owner_scope == "public",
                                KnowledgeClaim.subject == subject, KnowledgeClaim.predicate == "交付复盘",
                                KnowledgeClaim.value == value, KnowledgeClaim.state == "active"))
            if current is None:
                current = record_claim(db, org_id=task.org_id, space_id=task.space_id, owner_scope="public",
                                       subject=subject, predicate="交付复盘", value=value, source_refs=refs,
                                       source_revision=task.revision, confidence_basis="human_reviewed_delivery")
            return {"ok": True, "data": {"claim_id": current.claim_id}}

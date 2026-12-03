"""Claude Code Web Bridge - FastAPI Application."""
import asyncio
import hmac
import logging
import mimetypes
import os
import shutil
import subprocess
import time
import uuid
from datetime import date, datetime
from contextlib import asynccontextmanager
from pathlib import Path

import pymssql
from dotenv import load_dotenv
from fastapi import Body, FastAPI, File, HTTPException, Request, Response, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app import workspace_registry as wsreg
from app import asr_service
from app import asr_learner
from pydantic import BaseModel
from app.claude_session import ClaudeSession
from app.session_store import SessionStore

# ─── Config ───────────────────────────────────────────────────────────────────

load_dotenv(Path(__file__).resolve().parent.parent / '.env')

WORKSPACE_DIR = os.getenv("WORKSPACE_DIR", os.path.expanduser("~/workspace"))
APP_TOKEN = os.getenv("APP_TOKEN", "")  # 访问口令，必填
AUTH_COOKIE = "zd_auth"
# 未登录也能访问的 API（其余 /api/* 与 /ws/* 都需要口令）
PUBLIC_API_PATHS = {"/api/auth/status", "/api/auth/login", "/api/auth/logout"}
ENV_PATH = Path(__file__).resolve().parent.parent / '.env'
PROJECT_DIR = Path(__file__).resolve().parent.parent.parent
STATIC_DIR = PROJECT_DIR / "frontend" / "static"
MOBILE_DIR = PROJECT_DIR / "frontend" / "mobile"
DATA_DIR = PROJECT_DIR / "data" / "sessions"
PREVIEW_CACHE_DIR = PROJECT_DIR / "data" / "preview_cache"
SLIDE_CACHE_DIR = PROJECT_DIR / "data" / "slide_cache"
MAX_STORED_SESSIONS = int(os.getenv("MAX_STORED_SESSIONS", "50"))
SESSION_TTL = int(os.getenv("SESSION_TTL", "3600"))

sessions: dict[str, ClaudeSession] = {}

# ─── Helpers ──────────────────────────────────────────────────────────────────

def _ensure_data_dir():
    DATA_DIR.mkdir(parents=True, exist_ok=True)


async def _cleanup_expired_sessions():
    """Periodically remove sessions past TTL with no active WebSocket."""
    while True:
        await asyncio.sleep(60)
        import time
        now = time.monotonic()
        expired = [
            sid for sid, s in sessions.items()
            if not s.clients and (now - s.last_active) > SESSION_TTL
        ]
        for sid in expired:
            await sessions[sid].stop()
            del sessions[sid]


@asynccontextmanager
async def lifespan(app: FastAPI):
    if not APP_TOKEN:
        raise RuntimeError("APP_TOKEN 未设置：请在 backend/.env 中配置访问口令后再启动")
    _ensure_data_dir()
    SessionStore._set_data_dir(DATA_DIR)
    # 工作目录注册表：首次启动把旧全局 WORKSPACE_DIR 收编为默认条目（无缝迁移）
    wsreg.ensure_registry(WORKSPACE_DIR)
    task = asyncio.create_task(_cleanup_expired_sessions())
    yield
    task.cancel()
    for session in sessions.values():
        await session.stop()


# ─── App ──────────────────────────────────────────────────────────────────────

app = FastAPI(title="Claude Code Web Bridge", version="0.3.0", lifespan=lifespan)

# 前后端同源，不需要 CORS。之前的 allow_origins=["*"] + credentials 已移除。

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
# 移动端 H5（独立前端代码，见 project/ai-chat-app/01-移动端适配需求.md §3.2 D2）
# html=True：访问 /m 自动重定向到 /m/ 并返回 index.html，静态资源走相对路径 /m/*
app.mount("/m", StaticFiles(directory=str(MOBILE_DIR), html=True), name="mobile")


def _is_authed(token_value) -> bool:
    if not APP_TOKEN or not token_value:
        return False
    return hmac.compare_digest(str(token_value).encode("utf-8"), APP_TOKEN.encode("utf-8"))


@app.middleware("http")
async def require_auth(request: Request, call_next):
    path = request.url.path
    if path.startswith("/api/") and path not in PUBLIC_API_PATHS:
        if not _is_authed(request.cookies.get(AUTH_COOKIE)):
            return JSONResponse({"detail": "unauthorized"}, status_code=401)
    return await call_next(request)


# ─── Routes: Auth ─────────────────────────────────────────────────────────────

@app.get("/api/auth/status")
def auth_status(request: Request):
    return {"authenticated": _is_authed(request.cookies.get(AUTH_COOKIE))}


@app.post("/api/auth/login")
def auth_login(body: dict, response: Response):
    token = str(body.get("token", "")).strip()
    if not _is_authed(token):
        raise HTTPException(401, "口令错误")
    # HttpOnly：页面脚本读不到 cookie，即使有 XSS 也偷不走口令
    # SameSite=Strict：跨站页面无法带上 cookie，防 CSRF
    # Secure 固定为 True：对外入口只有 nginx 终结 TLS 的 HTTPS 一条路，声明事实而非探测协议
    # 注意：本机 http://localhost:8000 直连调试时浏览器不会带此 cookie，需走 https 入口测登录
    response.set_cookie(AUTH_COOKIE, token, httponly=True, samesite="strict",
                        max_age=30 * 24 * 3600, path="/", secure=True)
    return {"ok": True}


@app.post("/api/auth/logout")
def auth_logout(response: Response):
    response.delete_cookie(AUTH_COOKIE, path="/")
    return {"ok": True}


# ─── Routes: Core ─────────────────────────────────────────────────────────────

@app.get("/")
async def index():
    # 首页必须每次回源校验：它承载的是带 ?v= 的资源清单，被浏览器缓存住就拿不到新版本。
    # 静态资源靠 ?v= 做缓存失效，首页本身不能缓存。
    return FileResponse(
        STATIC_DIR / "index.html",
        headers={"Cache-Control": "no-cache, must-revalidate"},
    )


@app.get("/api/health")
def health():
    return {"status": "ok", "active_sessions": len(sessions), "workspace": WORKSPACE_DIR}


@app.get("/api/modes")
def get_modes():
    return ClaudeSession.AVAILABLE_MODES


# ─── Routes: Workspace ────────────────────────────────────────────────────────

def _write_env_workspace_dir(new_dir: str):
    lines = []
    if ENV_PATH.exists():
        with open(ENV_PATH, "r", encoding="utf-8") as f:
            lines = f.readlines()
    found = False
    for i, line in enumerate(lines):
        if line.strip().startswith("WORKSPACE_DIR="):
            lines[i] = "WORKSPACE_DIR=" + new_dir + "\n"
            found = True
            break
    if not found:
        lines.append("WORKSPACE_DIR=" + new_dir + "\n")
    with open(ENV_PATH, "w", encoding="utf-8") as f:
        f.writelines(lines)


@app.post("/api/workspace")
def update_workspace(body: dict):
    """【语义变更】设置默认工作目录。
    旧版 PC 页面仍在调这个接口；现在只影响"以后新建的对话"用哪个目录，
    不改变任何已有对话（每条对话保存了自己创建时的路径快照）。
    .env 继续写入：保证服务重启后默认值不丢。"""
    global WORKSPACE_DIR
    new_dir = body.get("workspace", "").strip()
    if not new_dir:
        raise HTTPException(400, "workspace is required")
    new_dir = os.path.abspath(os.path.expanduser(new_dir))
    if not os.path.isdir(new_dir):
        raise HTTPException(400, f"目录不存在：{new_dir}")
    WORKSPACE_DIR = new_dir
    _write_env_workspace_dir(new_dir)
    try:
        wsreg.update(wsreg.default_item()["id"], path=new_dir)
    except (KeyError, ValueError):
        pass
    return {"workspace": WORKSPACE_DIR}


# ─── Routes: Workspace Registry ───────────────────────────────────────────────

def _workspace_usage() -> dict:
    counts = {}
    for entry in SessionStore.load_index():
        wid = entry.get("workspace_id")
        if wid:
            counts[wid] = counts.get(wid, 0) + 1
    return counts


@app.get("/api/workspaces")
def list_workspaces():
    items = wsreg.load()
    counts = _workspace_usage()
    return {
        "items": [{**item, "usage": counts.get(item["id"], 0)} for item in items],
        "default_id": (wsreg.default_item()["id"] if items else None),
    }


@app.post("/api/workspaces")
def create_workspace(body: dict):
    try:
        return wsreg.add(body.get("name", ""), body.get("path", ""), bool(body.get("is_default")))
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.put("/api/workspaces/{wid}")
def modify_workspace(wid: str, body: dict):
    try:
        return wsreg.update(wid, name=body.get("name"), path=body.get("path"),
                            is_default=body.get("is_default"))
    except KeyError:
        raise HTTPException(404, "工作目录不存在")
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.delete("/api/workspaces/{wid}")
def remove_workspace(wid: str):
    try:
        ok = wsreg.delete(wid, _workspace_usage().get(wid, 0))
    except ValueError as e:
        raise HTTPException(400, str(e))
    if not ok:
        raise HTTPException(404, "工作目录不存在")
    return {"ok": True}


def _session_workspace_path(session_id: str) -> str:
    """对话创建时保存的路径快照；老对话/查不到 → 回退全局默认（升级兼容）。"""
    if not session_id:
        return WORKSPACE_DIR
    for entry in SessionStore.load_index():
        if entry["id"] == session_id:
            return entry.get("workspace_path") or WORKSPACE_DIR
    return WORKSPACE_DIR



# ─── Routes: Upload ────────────────────────────────────────────────────────────

UPLOAD_DIR = PROJECT_DIR / "data" / "uploads"

@app.post("/api/upload")
async def upload_files(files: list[UploadFile] = File(...)):
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    result = []
    for file in files:
        ext = Path(file.filename).suffix
        saved_name = f"{uuid.uuid4()}{ext}"
        file_path = UPLOAD_DIR / saved_name
        file_bytes = await file.read()
        file_path.write_bytes(file_bytes)
        result.append({"name": file.filename, "path": str(file_path)})
    return {"files": result}


# ─── Routes: ASR（移动端语音输入）─────────────────────────────────────────────

@app.post("/api/asr")
async def asr_transcribe(file: UploadFile = File(...)):
    """接收录音（webm/m4a/wav 均可），返回识别文本。鉴权已由 /api/* 中间件统一覆盖。"""
    data = await file.read()
    if not data:
        raise HTTPException(400, "空文件")
    suffix = Path(file.filename or "audio").suffix.lower() or ".bin"
    try:
        return await asr_service.transcribe(data, suffix)
    except asr_service.AsrError as e:
        # 业务失败（未配置/解码失败/连不上/超时）：422 让前端把原因原样透传给用户
        raise HTTPException(422, str(e))


class AsrFeedback(BaseModel):
    """隐式纠错打点：识别文本 vs 用户实际发送文本。"""
    recognized: str
    final: str


@app.post("/api/asr/feedback")
async def asr_feedback(fb: AsrFeedback):
    """语音识别回填后用户改了字又发送 → 差值就是人工标注，交给学习模块判定。
    返回本次晋级的热词（通常为空——晋级要累计满 2 次），前端无需展示。"""
    rec = fb.recognized[:asr_learner.MAX_TEXT_LEN]
    fin = fb.final[:asr_learner.MAX_TEXT_LEN]
    if not rec.strip() or not fin.strip():
        raise HTTPException(400, "内容不能为空")
    try:
        promoted = await asyncio.to_thread(asr_learner.record, rec, fin)
    except asr_learner.LearnerError as e:
        raise HTTPException(500, f"学习状态存储异常：{e}")
    return {"accepted": True, "promoted": promoted}


@app.get("/api/asr/hotwords/learned")
async def asr_hotwords_learned():
    """已学热词列表（透明排气阀的前端数据源）。"""
    return {"hotwords": asr_learner.learned_words()}


@app.delete("/api/asr/hotwords/{word}")
async def asr_hotwords_delete(word: str):
    """删除已学词并永久拉黑：该词不会再被自动学起。"""
    word = word.strip()
    if not word:
        raise HTTPException(400, "热词不能为空")
    ok = await asyncio.to_thread(asr_learner.delete_learned, word)
    if not ok:
        raise HTTPException(404, "该词不在已学列表中")
    return {"ok": True}

# ─── Routes: Sessions ─────────────────────────────────────────────────────────

async def _make_new_session(ws: dict, title: str | None = None) -> dict:
    """创建会话（内存 + 索引），并绑定工作目录快照。
    缺省标题"新对话"由首条消息自动改名接管；显式标题（fork 副本）标记
    manually_set，防止后续自动标题覆盖。"""
    index = SessionStore.load_index()
    while len(index) >= MAX_STORED_SESSIONS:
        oldest = index[-1]
        old_id = oldest["id"]
        if old_id in sessions:
            await sessions[old_id].stop()
            del sessions[old_id]
        SessionStore.delete_session_files(old_id)
        index = SessionStore.load_index()

    session_id = str(uuid.uuid4())
    sessions[session_id] = ClaudeSession(session_id, ws["path"])
    title = title or "新对话"
    SessionStore.add_to_index(session_id, title, ws["id"], ws["path"])
    if title != "新对话":
        SessionStore.update_title(session_id, title, manually_set=True)
    return {"session_id": session_id, "title": title,
            "workspace_id": ws["id"], "workspace_path": ws["path"]}


def _resolve_workspace(body: dict | None) -> dict:
    """请求指定了 workspace_id 就按它来；没指定/找不到都落默认目录（不静默报错，
    新建流程不能因为注册表被并行改过而卡死）。"""
    if body:
        item = wsreg.get(str(body.get("workspace_id", "")))
        if item:
            return item
    return wsreg.default_item()


@app.post("/api/sessions")
async def create_session(body: dict = Body(default=None)):
    return await _make_new_session(_resolve_workspace(body))


@app.post("/api/sessions/{session_id}/fork")
async def fork_session(session_id: str, body: dict = Body(default=None)):
    """换目录 = 在新目录建一个新对话（副本标题，不带聊天历史，AI 上下文全新开始）。
    这不是偷懒，是 claude CLI 的物理事实：CLI 会话记录按项目目录存储，
    换目录后 --resume 必然找不到旧会话。
    目录没变则不复制：原样返回原会话并标记 forked=False（返回结构兼容老客户端）。"""
    src = next((e for e in SessionStore.load_index() if e["id"] == session_id), None)
    if src is None:
        raise HTTPException(404, "原对话不存在")
    ws = _resolve_workspace(body)
    if src.get("workspace_id"):
        unchanged = src["workspace_id"] == ws["id"]
    else:
        # 旧会话没记注册表 id，退而比较创建时的路径快照
        unchanged = src.get("workspace_path") == ws["path"]
    if unchanged:
        return {**src, "session_id": src["id"], "forked": False}
    src_title = src.get("title") or "新对话"
    new_sess = await _make_new_session(ws, title=f"{src_title}（副本）")
    return {**new_sess, "forked": True}


def _ordered_index() -> list[dict]:
    """列表顺序的单一排序键：sort_order 升序。
    首次（或有旧条目缺字段）按「created 降序 + 文件序」补号迁移——迁移结果与升级前
    的屏幕顺序完全一致，用户无感。之后顺序只由 reorder 决定。"""
    index = SessionStore.load_index()
    if any("sort_order" not in e for e in index):
        ordered = sorted(index, key=lambda e: e.get("created", 0), reverse=True)
        for rank, entry in enumerate(ordered):
            entry["sort_order"] = rank
        SessionStore.save_index(ordered)
        index = ordered
    return sorted(index, key=lambda e: e["sort_order"])


@app.get("/api/sessions")
def list_sessions():
    # 顺序契约：sort_order 升序；查看/切换/重连/发消息都不改顺序，只有 reorder 会。
    return _ordered_index()


@app.post("/api/sessions/reorder")
async def reorder_sessions(body: dict = Body(...)):
    """PC 拖拽排序提交：ids 为期望顺序的全量会话 id。
    与现有集合不一致直接拒绝——宁可让前端重拉列表，也不让陈旧页面的拖拽
    悄悄把新建/删除的对话挤掉（整表重编号，漏一个就丢一个）。"""
    ids = body.get("ids")
    if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
        raise HTTPException(400, "ids 必须是会话 id 数组")
    if len(ids) != len(set(ids)):
        raise HTTPException(400, "ids 含重复项")
    ordered = _ordered_index()
    current = {e["id"] for e in ordered}
    if set(ids) != current:
        raise HTTPException(400, "会话列表已变化，请刷新后重试")
    by_id = {e["id"]: e for e in ordered}
    reordered = [by_id[i] for i in ids]
    for rank, entry in enumerate(reordered):
        entry["sort_order"] = rank
    SessionStore.save_index(reordered)
    return {"ok": True, "count": len(reordered)}


@app.get("/api/sessions/{session_id}/history")
def session_history(session_id: str):
    return SessionStore.read_history(session_id)


@app.delete("/api/sessions/{session_id}")
async def delete_session(session_id: str):
    if session_id in sessions:
        try:
            await sessions[session_id].stop()
        except Exception as e:
            logging.getLogger("claude-bridge").warning("stop() failed during delete for %s: %s", session_id, e)
        finally:
            # 无论 stop 是否成功，都要删记录，否则对话永远删不掉
            del sessions[session_id]
    SessionStore.delete_session_files(session_id)
    return {"ok": True}


@app.post("/api/sessions/{session_id}/stop")
async def stop_session(session_id: str):
    if session_id not in sessions:
        raise HTTPException(404, "Session not found")
    session = sessions[session_id]
    await session.stop()
    await session.broadcast({"type": "stopped"})   # 所有观看该会话的页面都要看到「已中断」
    return {"ok": True}


@app.get("/api/models")
def get_models():
    return {"default": "default", "options": ClaudeSession.model_options()}


def _apply_session_setting(session_id: str, **values):
    """持久化到对话索引（不要求会话已加载进内存），并同步到内存中的活跃会话。"""
    if not SessionStore.update_settings(session_id, **values):
        raise HTTPException(404, "Session not found")
    live = sessions.get(session_id)
    if live:
        for k, v in values.items():
            setattr(live, k, v)


@app.post("/api/sessions/{session_id}/mode")
def set_session_mode(session_id: str, body: dict):
    mode = str(body.get("mode", "")).strip()
    if not ClaudeSession.valid_mode(mode):
        raise HTTPException(400, "Invalid permission mode")
    _apply_session_setting(session_id, permission_mode=mode)
    return {"mode": mode}


@app.post("/api/sessions/{session_id}/model")
def set_session_model(session_id: str, body: dict):
    model = str(body.get("model", "")).strip() or "default"
    if not ClaudeSession.valid_model(model):
        raise HTTPException(400, "Invalid model name")
    _apply_session_setting(session_id, model=model)
    return {"model": model}


@app.put("/api/sessions/{session_id}/title")
def rename_session(session_id: str, body: dict):
    new_title = body.get("title", "").strip()
    if not new_title:
        raise HTTPException(400, "title is required")
    index = SessionStore.load_index()
    found = any(entry["id"] == session_id for entry in index)
    if not found:
        raise HTTPException(404, "Session not found")
    SessionStore.update_title(session_id, new_title, manually_set=True)
    if session_id in sessions:
        sessions[session_id]._first_message = False
    return {"ok": True, "title": new_title}


# ─── Routes: WebSocket ────────────────────────────────────────────────────────

@app.websocket("/ws/{session_id}")
async def websocket_endpoint(websocket: WebSocket, session_id: str):
    if not _is_authed(websocket.cookies.get(AUTH_COOKIE)):
        await websocket.close(code=1008)  # policy violation
        return
    await websocket.accept()
    if session_id not in sessions:
        # 服务重启后重连：按会话索引里的目录快照恢复，老数据无快照则回退默认目录
        sessions[session_id] = ClaudeSession(session_id, _session_workspace_path(session_id))
    session = sessions[session_id]
    session.clients.add(websocket)
    session.touch()
    try:
        while True:
            data = await websocket.receive_json()
            if data.get("type") == "message":
                files = data.get("files", [])
                asyncio.create_task(session.send_and_stream(data["content"], files))
    except WebSocketDisconnect:
        session.clients.discard(websocket)
    except Exception as e:
        import logging
        logging.getLogger("claude-bridge").error("WebSocket error: %s", e)
        try:
            await websocket.send_json({"type": "error", "content": str(e)})
        except Exception:
            pass
        session.clients.discard(websocket)


# ─── Routes: Projects ─────────────────────────────────────────────────────────

ROOT_GROUP = "根目录"  # 工作目录根层散落文件的虚拟分组名

# 目录列表里屏蔽的噪音目录（点号开头的已统一跳过，这里补几个非点号但同样是产物的）
NOISE_DIRS = {"node_modules", "__pycache__", "venv", "dist", "build", "target"}

# 「只看文档」用的文档类扩展名
DOC_EXTS = {".md", ".docx", ".doc", ".pdf", ".xlsx", ".xls", ".pptx", ".ppt"}
# 文档探测时最多看这么多文件，防止在超大目录里扫盘
DOC_PROBE_BUDGET = 20000

# 文本预览上限：工作目录里有几十上百 MB 的二进制，整读进内存会拖垮后端
MAX_TEXT_PREVIEW_BYTES = 2 * 1024 * 1024

# 写权限白名单：project/ 下的内容、以及各项目 docs/ 下的内容。其余位置只读。
WRITABLE_ROOT_DIR = "project"
WRITABLE_SUB_DIR = "docs"


def _docs_root(session: str = "") -> Path:
    """文档 API 的根＝对话所属工作目录本身（不是它下面的 project/）。

    生成的文档大量散在项目内（xxx/docs/、CLAUDE.md 等），限定在 project/ 里看不到，
    所以根提到工作目录；写权限由白名单收窄，见 _is_writable。
    """
    return Path(_session_workspace_path(session))


def _resolve_path(path: str, session: str = "") -> Path:
    """Resolve a path relative to the workspace root. Validates no path traversal."""
    if '..' in path or '\\' in path:
        raise HTTPException(400, "Invalid path")
    docs_root = _docs_root(session)
    file_path = docs_root / path
    try:
        file_path.resolve().relative_to(docs_root.resolve())
    except ValueError:
        raise HTTPException(400, "Invalid path")
    return file_path


def _resolve_dir(dir: str, session: str = "") -> Path:
    """Resolve a parent directory (relative to the workspace root) and ensure it stays inside it.
    注意：Path 的 `/` 遇到绝对路径会直接替换前缀，必须 resolve 后再校验。"""
    if '..' in dir or '\\' in dir:
        raise HTTPException(400, "Invalid directory path")
    docs_root = _docs_root(session)
    target_dir = (docs_root / dir) if dir else docs_root
    try:
        target_dir.resolve().relative_to(docs_root.resolve())
    except ValueError:
        raise HTTPException(400, "Invalid directory path")
    return target_dir


def _relative_parts(target: Path, session: str = "") -> tuple:
    """把绝对路径拆成相对工作目录根的段；越界直接 400。"""
    docs_root = _docs_root(session).resolve()
    try:
        rel = target.resolve().relative_to(docs_root)
    except ValueError:
        raise HTTPException(400, "Invalid path")
    return rel.parts


def _is_writable(target: Path, session: str = "") -> bool:
    """写权限白名单：只有 project/ 下的内容、以及各项目 docs/ 下的内容可写（改/删/建）。

    面板的根放开到整个工作目录后，代码仓库和根文件都看得见了；写入口必须收窄，
    否则一次误删就能带走整个仓库或 CLAUDE.md。工作目录其余部分一律只读。

    注意「目录自身」不算：project/ 和 xxx/docs/ 这两个目录本身不放进白名单，
    免得把整个文档目录端掉。
    """
    parts = _relative_parts(target, session)
    if not parts:
        return False
    if parts[0] == WRITABLE_ROOT_DIR:
        return len(parts) >= 2
    return len(parts) >= 3 and parts[1] == WRITABLE_SUB_DIR


def _require_writable(target: Path, session: str = "") -> None:
    if not _is_writable(target, session):
        raise HTTPException(403, "该位置只读：仅允许修改 project/ 与各项目 docs/ 下的内容")


def _can_create_in(target_dir: Path, session: str = "") -> bool:
    """这个目录里能不能新建东西。

    比 _is_writable 宽一格：`project/` 和 `xxx/docs/` 这两个目录自身不算可写
    （不能整个端掉），但在它们里面新建是允许的。
    """
    parts = _relative_parts(target_dir, session)
    if not parts:
        return False
    if parts[0] == WRITABLE_ROOT_DIR:
        return True
    return len(parts) >= 2 and parts[1] == WRITABLE_SUB_DIR


def _require_can_create_in(target_dir: Path, session: str = "") -> None:
    if not _can_create_in(target_dir, session):
        raise HTTPException(403, "该位置只读：仅允许在 project/ 与各项目 docs/ 下新建内容")


def _has_doc_file(target: Path) -> bool:
    """目录里（含子目录）是否存在文档类文件。用于「只看文档」过滤。

    带文件数预算：超大目录（node_modules 之类）扫到上限就停，避免拖慢列表接口。
    """
    seen = 0
    for root, dirnames, filenames in os.walk(target):
        dirnames[:] = [d for d in dirnames if not d.startswith('.') and d not in NOISE_DIRS]
        for name in filenames:
            seen += 1
            if seen > DOC_PROBE_BUDGET:
                return False
            if not name.startswith('.') and Path(name).suffix.lower() in DOC_EXTS:
                return True
    return False


@app.get("/api/browse")
def browse_directory(rel_path: str = "", session: str = "", docs_only: bool = False):
    """Browse a directory under the workspace root. Returns files + subdirectories.

    rel_path 相对工作目录根，空串＝根。docs_only=True 时只留文档类文件、
    以及内部含文档的子目录（「只看文档」开关）。
    根层额外返回 shortcuts：「常用目录」快捷入口，避免一层层点进项目里找 docs/。
    """
    docs_root = _docs_root(session)
    if not docs_root.exists():
        return {"files": [], "dirs": []}

    target = docs_root / rel_path if rel_path else docs_root
    try:
        target.resolve().relative_to(docs_root.resolve())
    except ValueError:
        raise HTTPException(400, "Invalid path")
    if not target.exists() or not target.is_dir():
        raise HTTPException(404, "Directory not found")

    files = []
    dirs = []
    for item in sorted(target.iterdir()):
        if item.name.startswith('.') or item.name in NOISE_DIRS:
            continue
        if item.is_file():
            if docs_only and item.suffix.lower() not in DOC_EXTS:
                continue
            files.append(item.name)
        elif item.is_dir():
            if docs_only and not _has_doc_file(item):
                continue
            dirs.append(item.name)

    # 前端不用自己推导白名单规则，读接口把结论一起带出去（写接口仍会独立校验一次）
    writable_dirs = [n for n in dirs if _is_writable(target / n, session)]
    writable_files = [n for n in files if _is_writable(target / n, session)]
    creatable_dirs = [n for n in dirs if _can_create_in(target / n, session)]

    shortcuts = []
    if not rel_path:
        if "project" in dirs:
            shortcuts.append({"label": "项目文档", "path": "project"})
        for name in dirs:
            if name == "project":
                continue
            if (target / name / "docs").is_dir():
                shortcuts.append({"label": name + "/docs", "path": name + "/docs"})
    return {
        "files": files,
        "dirs": dirs,
        "shortcuts": shortcuts,
        "writable_dirs": writable_dirs,
        "writable_files": writable_files,
        # creatable_dirs：能进去新建东西的目录（project/ 和 xxx/docs/ 自身，虽然它们本身不可写）
        "creatable_dirs": creatable_dirs,
        "self_writable": _is_writable(target, session),
        "self_creatable": _can_create_in(target, session),
    }


@app.get("/api/projects")
def list_projects(session: str = ""):
    docs_root = _docs_root(session)
    if not docs_root.exists():
        return {}
    result = {}
    for proj_dir in sorted(docs_root.iterdir()):
        if proj_dir.is_dir() and not proj_dir.name.startswith('.') and proj_dir.name not in NOISE_DIRS:
            files = [f.name for f in sorted(proj_dir.iterdir()) if f.is_file() and not f.name.startswith('.')]
            result[proj_dir.name] = files
    # 工作目录根层散落文件（不在任何子目录里）
    root_files = [f.name for f in sorted(docs_root.iterdir()) if f.is_file() and not f.name.startswith('.')]
    if root_files:
        result[ROOT_GROUP] = root_files
    return result


@app.get("/api/projects/download")
def download_project_file(path: str, session: str = ""):
    """Download any project file as an attachment."""
    file_path = _resolve_path(path, session)
    if not file_path.exists() or not file_path.is_file():
        raise HTTPException(404, "File not found")
    media_type = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
    return FileResponse(file_path, media_type=media_type, filename=file_path.name)


@app.get("/api/projects/content")
def get_project_file_content(path: str, session: str = ""):
    file_path = _resolve_path(path, session)
    if not file_path.exists() or not file_path.is_file():
        raise HTTPException(404, "File not found")
    # 工作目录里有大二进制（jar/zip/db），整读进内存会拖垮后端，也给前端塞一坨乱码
    if file_path.stat().st_size > MAX_TEXT_PREVIEW_BYTES:
        raise HTTPException(413, f"文件超过 {MAX_TEXT_PREVIEW_BYTES // (1024 * 1024)}MB，请下载后查看")
    return {"filename": file_path.name, "content": file_path.read_text(encoding="utf-8", errors="replace")}


@app.get("/api/projects/image")
def get_project_image(path: str, session: str = ""):
    """Serve an image file from a project directory (binary-safe)."""
    file_path = _resolve_path(path, session)
    if not file_path.exists() or not file_path.is_file():
        raise HTTPException(404, "File not found")
    media_type = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
    return FileResponse(file_path, media_type=media_type)


def _raw_roots(session: str = "") -> list[Path]:
    """docs-raw 的候选根：会话/默认工作目录优先，找不到再试注册表里的其它工作目录。

    子资源请求带不了 ?session=（浏览器解析相对链接时会丢掉 query），所以这里用
    「先默认根、再逐个试」的方式兜住多工作目录，只读、不改变任何写权限边界。
    """
    roots: list[Path] = [Path(_docs_root(session))]
    for item in wsreg.load():
        p = Path(item.get("path") or "")
        if p.is_dir() and p not in roots:
            roots.append(p)
    return roots


@app.get("/api/docs-raw/{file_path:path}")
def get_doc_raw(file_path: str):
    """原样映射工作目录下的文件，供面板内 iframe 预览带相对链接的站点式文档。

    为什么不能用 iframe srcdoc：srcdoc 文档没有自己的 URL，base 继承父页面
    （http://host:8000/），里面的相对链接 `hello-agents/index.html` 会被解析成
    http://host:8000/hello-agents/index.html —— 8000 上只有 /static 和 /m 两个挂载点，
    这条路由不存在，浏览器拿到的就是 {"detail":"Not Found"}。图片同理，整棵树全 404。

    这里把「相对工作目录的路径」原样当作 URL 路径，浏览器自己解析 ../ 和同级引用，
    整棵目录树就能像静态站一样互相跳转（agent-learning 资料库有 500+ 相对引用）。
    """
    if ".." in file_path or "\\" in file_path:
        raise HTTPException(400, "Invalid path")
    # 点文件一律不给：.env / .git 里的密钥不该因为「预览能跳转」而被顺手取走
    if any(part.startswith(".") for part in file_path.split("/") if part):
        raise HTTPException(404, "File not found")

    target = None
    for root in _raw_roots():
        candidate = root / file_path
        try:
            candidate.resolve().relative_to(root.resolve())
        except ValueError:
            raise HTTPException(400, "Invalid path")
        if candidate.is_dir():
            candidate = candidate / "index.html"   # 目录式链接 href="chapter1/" 也能开
        if candidate.is_file():
            target = candidate
            break
    if target is None:
        raise HTTPException(404, "File not found")

    media_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
    # HTML 每次回源，改了文档不该被浏览器缓存住；图片等静态资源允许缓存
    headers = {"Cache-Control": "no-cache"} if media_type == "text/html" else {}
    return FileResponse(target, media_type=media_type, headers=headers)


@app.put("/api/projects/content")
def update_project_file(path: str, body: dict, session: str = ""):
    file_path = _resolve_path(path, session)
    if not file_path.exists():
        raise HTTPException(404, "File not found")
    _require_writable(file_path, session)
    file_path.write_text(body.get("content", ""), encoding="utf-8")
    return {"ok": True, "filename": file_path.name}


@app.delete("/api/projects/content")
def delete_project_file(path: str, session: str = ""):
    file_path = _resolve_path(path, session)
    docs_root = _docs_root(session)
    # 防止 path="" 或 "." 时 rmtree 整个工作目录
    if file_path.resolve() == docs_root.resolve():
        raise HTTPException(400, "Cannot delete workspace root")
    # 白名单外一律只读：代码仓库、根上的 CLAUDE.md 都不能从面板删
    _require_writable(file_path, session)
    if not file_path.exists():
        raise HTTPException(404, "File not found")
    if file_path.is_dir():
        shutil.rmtree(file_path)
        return {"ok": True}
    file_path.unlink()
    return {"ok": True}


@app.post("/api/projects/folder")
def create_project_folder(dir: str = "", body: dict = None, session: str = ""):
    """Create a new folder. dir = parent directory relative to the workspace root."""
    if '..' in dir or '\\' in dir:
        raise HTTPException(400, "Invalid directory path")
    name = (body or {}).get("name", "").strip()
    if not name:
        raise HTTPException(400, "name is required")
    if '..' in name or '/' in name or '\\' in name:
        raise HTTPException(400, "Invalid folder name")
    target_dir = _resolve_dir(dir, session)
    _require_can_create_in(target_dir, session)
    folder_path = target_dir / name
    if folder_path.exists():
        raise HTTPException(409, "Folder already exists")
    folder_path.mkdir(parents=True, exist_ok=True)
    return {"ok": True, "name": name}


@app.post("/api/projects/content")
def create_project_file(dir: str = "", body: dict = None, session: str = ""):
    """Create a new file. dir = relative directory path from the workspace root."""
    filename = (body or {}).get("filename", "").strip()
    content_text = (body or {}).get("content", "")
    if not filename:
        raise HTTPException(400, "filename is required")
    if '..' in filename or '/' in filename or '\\' in filename:
        raise HTTPException(400, "Invalid filename")
    if not filename.endswith('.md'):
        filename += '.md'
    target_dir = _resolve_dir(dir, session)
    _require_can_create_in(target_dir, session)
    target_dir.mkdir(parents=True, exist_ok=True)
    file_path = target_dir / filename
    if file_path.exists():
        raise HTTPException(409, "File already exists")
    file_path.write_text(content_text, encoding="utf-8")
    return {"ok": True, "filename": filename}



# ─── Routes: Features & Preview ───────────────────────────────────────────────

@app.get("/api/features")
def get_features():
    """Probe available system features (LibreOffice, etc.)."""
    lo_path = shutil.which("libreoffice") or shutil.which("soffice")
    return {
        "libreoffice": lo_path is not None,
        "libreoffice_path": lo_path,
    }


@app.get("/api/projects/preview")
def preview_office_file(path: str, session: str = ""):
    """Convert an Office file (pptx/docx/xlsx) to PDF via LibreOffice and serve it."""
    file_path = _resolve_path(path, session)
    if not file_path.exists() or not file_path.is_file():
        raise HTTPException(404, "File not found")

    # Check LibreOffice availability
    lo_bin = shutil.which("libreoffice") or shutil.which("soffice")
    if not lo_bin:
        raise HTTPException(503, "LibreOffice is not installed on the server")

    # Check cache: serve existing PDF if source hasn't changed
    cache_subdir = PREVIEW_CACHE_DIR / Path(path).parent
    cache_subdir.mkdir(parents=True, exist_ok=True)
    pdf_name = file_path.stem + ".pdf"
    cached_pdf = cache_subdir / pdf_name

    source_mtime = file_path.stat().st_mtime
    if cached_pdf.exists():
        cached_mtime = cached_pdf.stat().st_mtime
        if cached_mtime >= source_mtime:
            return FileResponse(cached_pdf, media_type="application/pdf")

    # Convert via LibreOffice headless
    try:
        subprocess.run(
            [lo_bin, "--headless", "--convert-to", "pdf", "--outdir", str(cache_subdir), str(file_path)],
            check=True,
            timeout=60,
            capture_output=True,
        )
    except subprocess.CalledProcessError as e:
        raise HTTPException(500, "LibreOffice conversion failed: " + e.stderr.decode(errors="replace")[:500])
    except subprocess.TimeoutExpired:
        raise HTTPException(504, "LibreOffice conversion timed out")
    except Exception as e:
        raise HTTPException(500, "Conversion error: " + str(e))

    if not cached_pdf.exists():
        raise HTTPException(500, "Conversion produced no output file")

    return FileResponse(cached_pdf, media_type="application/pdf")




@app.get("/api/projects/slides")
def list_slides(path: str, session: str = ""):
    """Return total slide count for a presentation, generating PNGs from PDF."""
    file_path = _resolve_path(path, session)
    if not file_path.exists() or not file_path.is_file():
        raise HTTPException(404, "File not found")

    suffix = file_path.suffix.lower()
    source_mtime = file_path.stat().st_mtime

    # PDF files use the source directly
    if suffix == ".pdf":
        pdf_path = file_path
    else:
        # Office files: convert to PDF first (reuse preview cache)
        lo_bin = shutil.which("libreoffice") or shutil.which("soffice")
        if not lo_bin:
            raise HTTPException(503, "LibreOffice is not installed")
        pdf_cache_dir = PREVIEW_CACHE_DIR / Path(path).parent
        pdf_cache_dir.mkdir(parents=True, exist_ok=True)
        pdf_path = pdf_cache_dir / (file_path.stem + ".pdf")
        if not pdf_path.exists() or pdf_path.stat().st_mtime < source_mtime:
            try:
                subprocess.run(
                    [lo_bin, "--headless", "--convert-to", "pdf", "--outdir", str(pdf_cache_dir), str(file_path)],
                    check=True, timeout=60, capture_output=True,
                )
            except subprocess.CalledProcessError as e:
                raise HTTPException(500, "PDF conversion failed: " + e.stderr.decode(errors="replace")[:500])
            except subprocess.TimeoutExpired:
                raise HTTPException(504, "Conversion timed out")
        if not pdf_path.exists():
            raise HTTPException(500, "PDF conversion produced no output")

    # Render PNG cache per page
    slide_dir = SLIDE_CACHE_DIR / Path(path).parent / file_path.stem
    marker = slide_dir / ".mtime"

    if slide_dir.exists() and marker.exists():
        try:
            cached_mtime = float(marker.read_text().strip())
            if cached_mtime >= source_mtime and any(slide_dir.glob("page_*.png")):
                pages = sorted(slide_dir.glob("page_*.png"))
                return {"total": len(pages)}
        except (ValueError, OSError):
            pass

    slide_dir.mkdir(parents=True, exist_ok=True)
    try:
        import fitz
        doc = fitz.open(str(pdf_path))
        for old in slide_dir.glob("page_*.png"):
            old.unlink()
        for i, page in enumerate(doc, start=1):
            pix = page.get_pixmap(dpi=150)
            pix.save(str(slide_dir / f"page_{i}.png"))
        total = len(doc)
        doc.close()
        marker.write_text(str(source_mtime))
    except Exception as e:
        raise HTTPException(500, f"Slide rendering failed: {e}")

    return {"total": total}


@app.get("/api/projects/slide_page")
def get_slide_page(path: str, page: int, session: str = ""):
    """Serve a single slide PNG (1-indexed)."""
    if page < 1:
        raise HTTPException(400, "page must be >= 1")
    file_path = _resolve_path(path, session)
    slide_dir = SLIDE_CACHE_DIR / Path(path).parent / file_path.stem
    png_path = slide_dir / f"page_{page}.png"
    if not png_path.exists():
        raise HTTPException(404, "Slide not found (call /slides first)")
    return FileResponse(png_path, media_type="image/png")

# ─── Entry point ──────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app.main:app", host="0.0.0.0", port=8000, reload=False)

# ─── Routes: 考勤打卡（管理员代打卡，见 app/attendance.py）───────────────────────

@app.get("/api/attendance/persons")
def attendance_persons(q: str = ""):
    from app import attendance
    try:
        return {"items": attendance.search_persons(q)}
    except Exception as e:
        raise HTTPException(502, f"考勤库连接失败: {e}")


@app.get("/api/attendance/detail")
def attendance_detail(userId: int, start: str, end: str):
    """按人按周期（周/月）查考勤日报。start/end 格式 YYYY-MM-DD。"""
    from app import attendance
    try:
        date.fromisoformat(start); date.fromisoformat(end)
    except ValueError:
        raise HTTPException(400, "日期格式应为 YYYY-MM-DD")
    try:
        rows = attendance.get_detail_range(userId, start, end)
    except Exception as e:
        raise HTTPException(502, f"考勤库连接失败: {e}")
    return {"items": rows, "summary": attendance.summarize(rows)}


@app.post("/api/attendance/punch")
def attendance_punch(body: dict):
    """代打卡：userId/kind(in|out)/kqdate/signTime/signFrom 必填。"""
    from app import attendance
    try:
        pid = int(body["userId"])
        kind = body["kind"]
        kqdate = str(body["kqdate"])
        sign_time = str(body["signTime"])
        if kind not in ("in", "out"):
            raise HTTPException(400, "kind 只能是 in/out")
        date.fromisoformat(kqdate)
        # HH:MM 或 HH:MM:SS 都收（前端随机默认值带秒）
        if not (len(sign_time) in (5, 8) and sign_time[2] == ':'):
            raise ValueError("bad time format")
        h, m = int(sign_time[:2]), int(sign_time[3:5])
        if not (0 <= h <= 23 and 0 <= m <= 59):
            raise ValueError("bad time range")
        if len(sign_time) == 8 and not (0 <= int(sign_time[6:8]) <= 59):
            raise ValueError("bad seconds")
    except (KeyError, ValueError) as e:
        logging.getLogger("claude-bridge").warning("attendance punch bad params: %s", e)
        raise HTTPException(400, "打卡参数不完整，请重选日期和时间")
    try:
        return attendance.punch(pid, kind, kqdate, sign_time,
                                sign_from=str(body.get("signFrom") or attendance.DEFAULT_SIGN_FROM))
    except ValueError as e:
        raise HTTPException(409, str(e))
    except pymssql.OperationalError as e:
        # 连接不上 / 超时：给管理员可读的说法，细节进日志
        logging.getLogger("claude-bridge").warning("attendance punch DB error: %s", e)
        raise HTTPException(502, "考勤数据库暂时连不上，请稍后再试")
    except Exception as e:
        logging.getLogger("claude-bridge").warning("attendance punch failed: %s", e)
        msg = str(e)
        if "208" in msg:      # Invalid object name
            raise HTTPException(502, "考勤表不存在或被改动，请联系管理员检查数据库")
        if "547" in msg or "2627" in msg or "2601" in msg:   # 外键/唯一键冲突
            raise HTTPException(409, "该人员这天已打过卡或数据冲突，刷新页面确认后再试")
        raise HTTPException(502, "打卡没有成功，数据已回滚，请稍后再试")


@app.post("/api/attendance/undo")
def attendance_undo(body: dict):
    """撤销该人该日代打卡（误打应急）。"""
    from app import attendance
    try:
        pid = int(body["userId"])
        kqdate = str(body["kqdate"])
        date.fromisoformat(kqdate)
    except (KeyError, ValueError) as e:
        raise HTTPException(400, f"参数错误: {e}")
    try:
        return attendance.delete_last_punch(pid, kqdate)
    except ValueError as e:
        raise HTTPException(409, str(e))
    except Exception as e:
        raise HTTPException(502, f"撤销失败: {e}")


@app.get("/api/sessions/{session_id}/generating")
async def session_generating(session_id: str):
    """前端刷新后用来恢复按钮状态：true=还在生成，false=空闲。"""
    session = sessions.get(session_id)
    return {"generating": session is not None and session.process is not None}

"""在线协作项目管理平台：FastAPI + SQLite + WebSocket。

功能：JWT 登录、工作区/项目/四级角色权限、看板四列状态流转、
任务指派/截止/优先级/标签/评论、甘特图、燃尽图、WebSocket 实时
广播与在线状态、通知中心、全文搜索、操作日志。
"""
import json
import os
from datetime import date, datetime, timedelta, timezone

from fastapi import FastAPI, Header, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .db import Database
from .realtime import RealtimeHub
from .security import TokenError, create_token, decode_token, hash_password, verify_password

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROLES = ("viewer", "member", "admin", "owner")  # 由低到高
STATUSES = ("todo", "in_progress", "review", "done")
# 合法状态迁移：不允许跳步（如 todo 直接 done），评审可打回，完成可重开
ALLOWED_TRANSITIONS = {
    "todo": {"in_progress"},
    "in_progress": {"todo", "review"},
    "review": {"in_progress", "done"},
    "done": {"in_progress"},
}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def role_at_least(role: str | None, minimum: str) -> bool:
    return role is not None and ROLES.index(role) >= ROLES.index(minimum)


# ---------- 请求模型 ----------
class RegisterIn(BaseModel):
    username: str = Field(min_length=3, max_length=32)
    password: str = Field(min_length=6, max_length=128)
    display_name: str = ""


class LoginIn(BaseModel):
    username: str
    password: str


class WorkspaceIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)


class ProjectIn(BaseModel):
    workspace_id: int
    name: str = Field(min_length=1, max_length=80)
    description: str = ""


class MemberIn(BaseModel):
    username: str
    role: str = "member"


class TaskIn(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    description: str = ""
    priority: str = "medium"
    assignee_id: int | None = None
    start_date: str | None = None
    due_date: str | None = None
    progress: int = Field(default=0, ge=0, le=100)
    tags: list[str] = []
    depends_on: list[int] = []


class TaskPatch(BaseModel):
    title: str | None = None
    description: str | None = None
    priority: str | None = None
    assignee_id: int | None = None
    start_date: str | None = None
    due_date: str | None = None
    progress: int | None = Field(default=None, ge=0, le=100)
    tags: list[str] | None = None
    depends_on: list[int] | None = None
    version: int | None = None  # 乐观锁：与库中不一致返回 409


class MoveIn(BaseModel):
    status: str
    position: float | None = None
    version: int | None = None


class CommentIn(BaseModel):
    body: str = Field(min_length=1, max_length=2000)


def create_app(db_path: str | None = None, seed: bool | None = None) -> FastAPI:
    db = Database(db_path or os.environ.get("CPM_DB_PATH", os.path.join(BASE_DIR, "data", "app.db")))
    hub = RealtimeHub()
    app = FastAPI(title="在线协作项目管理平台", version="1.0.0")
    app.state.db = db
    app.state.hub = hub

    # ---------- 通用辅助 ----------
    def current_user(authorization: str | None) -> dict:
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(401, "未登录")
        try:
            payload = decode_token(authorization[7:])
        except TokenError as exc:
            raise HTTPException(401, str(exc)) from exc
        with db.session() as conn:
            row = conn.execute("SELECT * FROM users WHERE id=?", (payload["sub"],)).fetchone()
        if row is None:
            raise HTTPException(401, "用户不存在")
        return dict(row)

    def public_user(u: dict) -> dict:
        return {"id": u["id"], "username": u["username"], "display_name": u["display_name"]}

    def workspace_role(conn, workspace_id: int, user_id: int) -> str | None:
        row = conn.execute(
            "SELECT role FROM workspace_members WHERE workspace_id=? AND user_id=?",
            (workspace_id, user_id),
        ).fetchone()
        return row["role"] if row else None

    def project_role(conn, project_id: int, user_id: int) -> str | None:
        row = conn.execute(
            "SELECT role FROM project_members WHERE project_id=? AND user_id=?",
            (project_id, user_id),
        ).fetchone()
        return row["role"] if row else None

    def require_project(conn, project_id: int, user_id: int, minimum: str = "viewer") -> tuple[dict, str]:
        proj = conn.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
        if proj is None:
            raise HTTPException(404, "项目不存在")
        role = project_role(conn, project_id, user_id)
        if role is None:
            raise HTTPException(403, "你不是该项目成员")
        if not role_at_least(role, minimum):
            raise HTTPException(403, f"权限不足：需要 {minimum} 及以上，当前为 {role}")
        return dict(proj), role

    def task_dict(conn, row) -> dict:
        t = dict(row)
        t["tags"] = json.loads(t["tags"] or "[]")
        t["depends_on"] = json.loads(t["depends_on"] or "[]")
        if t["assignee_id"]:
            u = conn.execute(
                "SELECT username, display_name FROM users WHERE id=?", (t["assignee_id"],)
            ).fetchone()
            t["assignee_name"] = u["display_name"] if u else None
        else:
            t["assignee_name"] = None
        return t

    def log_activity(conn, project_id, actor_id, action, detail="", task_id=None):
        conn.execute(
            "INSERT INTO activity_log(project_id, actor_id, action, detail, task_id, created_at)"
            " VALUES (?,?,?,?,?,?)",
            (project_id, actor_id, action, detail, task_id, now_iso()),
        )

    def notify(conn, user_id, ntype, title, body, project_id, task_id):
        conn.execute(
            "INSERT INTO notifications(user_id, type, title, body, project_id, task_id, created_at)"
            " VALUES (?,?,?,?,?,?,?)",
            (user_id, ntype, title, body, project_id, task_id, now_iso()),
        )

    async def broadcast_task(project_id, event, task, actor):
        await hub.broadcast(project_id, {
            "type": "task", "event": event, "task": task,
            "actor": {"id": actor["id"], "username": actor["username"]},
        })

    # ---------- 认证 ----------
    @app.post("/api/auth/register", status_code=201)
    async def register(body: RegisterIn):
        with db.session() as conn:
            if conn.execute("SELECT 1 FROM users WHERE username=?", (body.username,)).fetchone():
                raise HTTPException(409, "用户名已存在")
            cur = conn.execute(
                "INSERT INTO users(username, display_name, password_hash, created_at) VALUES (?,?,?,?)",
                (body.username, body.display_name or body.username,
                 hash_password(body.password), now_iso()),
            )
            uid = cur.lastrowid
        return {"token": create_token(uid, body.username),
                "user": {"id": uid, "username": body.username,
                         "display_name": body.display_name or body.username}}

    @app.post("/api/auth/login")
    async def login(body: LoginIn):
        with db.session() as conn:
            row = conn.execute("SELECT * FROM users WHERE username=?", (body.username,)).fetchone()
        if row is None or not verify_password(body.password, row["password_hash"]):
            raise HTTPException(401, "用户名或密码错误")
        return {"token": create_token(row["id"], row["username"]), "user": public_user(dict(row))}

    @app.get("/api/auth/me")
    async def me(authorization: str | None = Header(default=None)):
        return public_user(current_user(authorization))

    @app.get("/api/users")
    async def list_users(authorization: str | None = Header(default=None)):
        current_user(authorization)
        with db.session() as conn:
            rows = conn.execute("SELECT id, username, display_name FROM users ORDER BY id").fetchall()
        return [dict(r) for r in rows]

    # ---------- 工作区 ----------
    @app.post("/api/workspaces", status_code=201)
    async def create_workspace(body: WorkspaceIn, authorization: str | None = Header(default=None)):
        user = current_user(authorization)
        with db.session() as conn:
            cur = conn.execute(
                "INSERT INTO workspaces(name, owner_id, created_at) VALUES (?,?,?)",
                (body.name, user["id"], now_iso()),
            )
            wid = cur.lastrowid
            conn.execute(
                "INSERT INTO workspace_members VALUES (?,?, 'owner')", (wid, user["id"]))
        return {"id": wid, "name": body.name, "role": "owner"}

    @app.get("/api/workspaces")
    async def list_workspaces(authorization: str | None = Header(default=None)):
        user = current_user(authorization)
        with db.session() as conn:
            rows = conn.execute(
                "SELECT w.id, w.name, m.role FROM workspaces w"
                " JOIN workspace_members m ON m.workspace_id=w.id WHERE m.user_id=? ORDER BY w.id",
                (user["id"],),
            ).fetchall()
        return [dict(r) for r in rows]

    @app.post("/api/workspaces/{workspace_id}/members", status_code=201)
    async def add_workspace_member(workspace_id: int, body: MemberIn,
                                   authorization: str | None = Header(default=None)):
        user = current_user(authorization)
        if body.role not in ROLES:
            raise HTTPException(422, "角色不合法")
        with db.session() as conn:
            if not role_at_least(workspace_role(conn, workspace_id, user["id"]), "admin"):
                raise HTTPException(403, "只有工作区 owner/admin 可添加成员")
            target = conn.execute("SELECT * FROM users WHERE username=?", (body.username,)).fetchone()
            if target is None:
                raise HTTPException(404, "用户不存在")
            conn.execute(
                "INSERT INTO workspace_members VALUES (?,?,?)"
                " ON CONFLICT(workspace_id, user_id) DO UPDATE SET role=excluded.role",
                (workspace_id, target["id"], body.role),
            )
        return {"workspace_id": workspace_id, "user_id": target["id"], "role": body.role}

    # ---------- 项目 ----------
    @app.post("/api/projects", status_code=201)
    async def create_project(body: ProjectIn, authorization: str | None = Header(default=None)):
        user = current_user(authorization)
        with db.session() as conn:
            role = workspace_role(conn, body.workspace_id, user["id"])
            if role is None:
                raise HTTPException(403, "你不是该工作区成员")
            if not role_at_least(role, "member"):
                raise HTTPException(403, "viewer 不能创建项目")
            cur = conn.execute(
                "INSERT INTO projects(workspace_id, name, description, created_by, created_at)"
                " VALUES (?,?,?,?,?)",
                (body.workspace_id, body.name, body.description, user["id"], now_iso()),
            )
            pid = cur.lastrowid
            conn.execute("INSERT INTO project_members VALUES (?,?, 'owner')", (pid, user["id"]))
            log_activity(conn, pid, user["id"], "project_created", body.name)
        return {"id": pid, "workspace_id": body.workspace_id, "name": body.name,
                "description": body.description, "role": "owner"}

    @app.get("/api/projects")
    async def list_projects(authorization: str | None = Header(default=None)):
        user = current_user(authorization)
        with db.session() as conn:
            rows = conn.execute(
                "SELECT p.*, m.role FROM projects p JOIN project_members m ON m.project_id=p.id"
                " WHERE m.user_id=? ORDER BY p.id", (user["id"],),
            ).fetchall()
        return [dict(r) for r in rows]

    @app.get("/api/projects/{project_id}")
    async def get_project(project_id: int, authorization: str | None = Header(default=None)):
        user = current_user(authorization)
        with db.session() as conn:
            proj, role = require_project(conn, project_id, user["id"])
            members = conn.execute(
                "SELECT u.id, u.username, u.display_name, m.role FROM project_members m"
                " JOIN users u ON u.id=m.user_id WHERE m.project_id=? ORDER BY u.id",
                (project_id,),
            ).fetchall()
        proj["role"] = role
        proj["members"] = [dict(m) for m in members]
        proj["online"] = hub.online_users(project_id)
        return proj

    @app.delete("/api/projects/{project_id}")
    async def delete_project(project_id: int, authorization: str | None = Header(default=None)):
        user = current_user(authorization)
        with db.session() as conn:
            require_project(conn, project_id, user["id"], "owner")
            task_ids = [r["id"] for r in conn.execute(
                "SELECT id FROM tasks WHERE project_id=?", (project_id,)).fetchall()]
            for tid in task_ids:
                conn.execute("DELETE FROM comments WHERE task_id=?", (tid,))
            conn.execute("DELETE FROM tasks WHERE project_id=?", (project_id,))
            conn.execute("DELETE FROM project_members WHERE project_id=?", (project_id,))
            conn.execute("DELETE FROM activity_log WHERE project_id=?", (project_id,))
            conn.execute("DELETE FROM projects WHERE id=?", (project_id,))
        return {"deleted": project_id}

    @app.post("/api/projects/{project_id}/members", status_code=201)
    async def add_project_member(project_id: int, body: MemberIn,
                                 authorization: str | None = Header(default=None)):
        user = current_user(authorization)
        if body.role not in ROLES:
            raise HTTPException(422, "角色不合法")
        with db.session() as conn:
            _proj, my_role = require_project(conn, project_id, user["id"], "admin")
            if body.role == "owner" and my_role != "owner":
                raise HTTPException(403, "只有 owner 可授予 owner 角色")
            target = conn.execute("SELECT * FROM users WHERE username=?", (body.username,)).fetchone()
            if target is None:
                raise HTTPException(404, "用户不存在")
            conn.execute(
                "INSERT INTO project_members VALUES (?,?,?)"
                " ON CONFLICT(project_id, user_id) DO UPDATE SET role=excluded.role",
                (project_id, target["id"], body.role),
            )
            log_activity(conn, project_id, user["id"], "member_added",
                         f"{body.username} -> {body.role}")
        await hub.broadcast(project_id, {"type": "member", "event": "added",
                                         "username": body.username, "role": body.role})
        return {"project_id": project_id, "user_id": target["id"], "role": body.role}

    # ---------- 任务 ----------
    def validate_task_fields(conn, project_id, priority, assignee_id, depends_on):
        if priority not in ("low", "medium", "high", "urgent"):
            raise HTTPException(422, "优先级不合法")
        if assignee_id is not None and project_role(conn, project_id, assignee_id) is None:
            raise HTTPException(422, "被指派人不是项目成员")
        for dep in depends_on or []:
            row = conn.execute("SELECT project_id FROM tasks WHERE id=?", (dep,)).fetchone()
            if row is None or row["project_id"] != project_id:
                raise HTTPException(422, f"依赖任务 {dep} 不在本项目中")

    @app.get("/api/projects/{project_id}/tasks")
    async def list_tasks(project_id: int, authorization: str | None = Header(default=None)):
        user = current_user(authorization)
        with db.session() as conn:
            require_project(conn, project_id, user["id"])
            rows = conn.execute(
                "SELECT * FROM tasks WHERE project_id=? ORDER BY status, position, id",
                (project_id,),
            ).fetchall()
            return [task_dict(conn, r) for r in rows]

    @app.post("/api/projects/{project_id}/tasks", status_code=201)
    async def create_task(project_id: int, body: TaskIn,
                          authorization: str | None = Header(default=None)):
        user = current_user(authorization)
        with db.session() as conn:
            require_project(conn, project_id, user["id"], "member")
            validate_task_fields(conn, project_id, body.priority, body.assignee_id, body.depends_on)
            pos = conn.execute(
                "SELECT COALESCE(MAX(position),0)+1 AS p FROM tasks WHERE project_id=? AND status='todo'",
                (project_id,),
            ).fetchone()["p"]
            ts = now_iso()
            cur = conn.execute(
                "INSERT INTO tasks(project_id,title,description,priority,assignee_id,creator_id,"
                "start_date,due_date,progress,tags,depends_on,position,created_at,updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (project_id, body.title, body.description, body.priority, body.assignee_id,
                 user["id"], body.start_date, body.due_date, body.progress,
                 json.dumps(body.tags, ensure_ascii=False),
                 json.dumps(body.depends_on), pos, ts, ts),
            )
            tid = cur.lastrowid
            if body.assignee_id and body.assignee_id != user["id"]:
                notify(conn, body.assignee_id, "assigned", f"你被指派了任务：{body.title}",
                       f"{user['display_name']} 将任务指派给你", project_id, tid)
            log_activity(conn, project_id, user["id"], "task_created", body.title, tid)
            task = task_dict(conn, conn.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone())
        await broadcast_task(project_id, "created", task, user)
        return task

    def get_task_checked(conn, task_id, user_id, minimum="viewer"):
        row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "任务不存在")
        require_project(conn, row["project_id"], user_id, minimum)
        return row

    @app.patch("/api/tasks/{task_id}")
    async def patch_task(task_id: int, body: TaskPatch,
                         authorization: str | None = Header(default=None)):
        user = current_user(authorization)
        with db.session() as conn:
            row = get_task_checked(conn, task_id, user["id"], "member")
            if body.version is not None and body.version != row["version"]:
                raise HTTPException(409, f"任务已被他人修改（当前版本 {row['version']}），请刷新后重试")
            updates = body.model_dump(exclude_unset=True, exclude={"version"})
            if "priority" in updates or "assignee_id" in updates or "depends_on" in updates:
                validate_task_fields(
                    conn, row["project_id"],
                    updates.get("priority", row["priority"]),
                    updates.get("assignee_id", row["assignee_id"]),
                    updates.get("depends_on", json.loads(row["depends_on"])),
                )
            if task_id in (updates.get("depends_on") or []):
                raise HTTPException(422, "任务不能依赖自身")
            if not updates:
                return task_dict(conn, row)
            for key in ("tags", "depends_on"):
                if key in updates:
                    updates[key] = json.dumps(updates[key], ensure_ascii=False)
            assignments = ", ".join(f"{k}=?" for k in updates)
            conn.execute(
                f"UPDATE tasks SET {assignments}, version=version+1, updated_at=? WHERE id=? AND version=?",
                (*updates.values(), now_iso(), task_id, row["version"]),
            )
            if updates.get("assignee_id") and updates["assignee_id"] != user["id"] \
                    and updates["assignee_id"] != row["assignee_id"]:
                notify(conn, updates["assignee_id"], "assigned",
                       f"你被指派了任务：{row['title']}",
                       f"{user['display_name']} 将任务指派给你", row["project_id"], task_id)
            log_activity(conn, row["project_id"], user["id"], "task_updated",
                         f"{row['title']}：{','.join(updates)}", task_id)
            task = task_dict(conn, conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone())
        await broadcast_task(task["project_id"], "updated", task, user)
        return task

    @app.post("/api/tasks/{task_id}/move")
    async def move_task(task_id: int, body: MoveIn,
                        authorization: str | None = Header(default=None)):
        user = current_user(authorization)
        if body.status not in STATUSES:
            raise HTTPException(422, "状态不合法")
        with db.session() as conn:
            row = get_task_checked(conn, task_id, user["id"], "member")
            if body.version is not None and body.version != row["version"]:
                raise HTTPException(409, f"任务已被他人修改（当前版本 {row['version']}），请刷新后重试")
            old = row["status"]
            if body.status != old and body.status not in ALLOWED_TRANSITIONS[old]:
                raise HTTPException(
                    422, f"非法状态迁移：{old} -> {body.status}，"
                         f"允许迁移到 {sorted(ALLOWED_TRANSITIONS[old])}")
            position = body.position
            if position is None:
                position = conn.execute(
                    "SELECT COALESCE(MAX(position),0)+1 AS p FROM tasks"
                    " WHERE project_id=? AND status=?", (row["project_id"], body.status),
                ).fetchone()["p"]
            completed_at = now_iso() if body.status == "done" else (
                None if old == "done" else row["completed_at"])
            progress = 100 if body.status == "done" else row["progress"]
            conn.execute(
                "UPDATE tasks SET status=?, position=?, completed_at=?, progress=?,"
                " version=version+1, updated_at=? WHERE id=? AND version=?",
                (body.status, position, completed_at, progress, now_iso(), task_id, row["version"]),
            )
            log_activity(conn, row["project_id"], user["id"], "task_moved",
                         f"{row['title']}：{old} -> {body.status}", task_id)
            task = task_dict(conn, conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone())
        await broadcast_task(task["project_id"], "moved", task, user)
        return task

    @app.delete("/api/tasks/{task_id}")
    async def delete_task(task_id: int, authorization: str | None = Header(default=None)):
        user = current_user(authorization)
        with db.session() as conn:
            row = get_task_checked(conn, task_id, user["id"], "admin")
            conn.execute("DELETE FROM comments WHERE task_id=?", (task_id,))
            conn.execute("DELETE FROM tasks WHERE id=?", (task_id,))
            log_activity(conn, row["project_id"], user["id"], "task_deleted", row["title"], task_id)
            project_id, title = row["project_id"], row["title"]
        await hub.broadcast(project_id, {"type": "task", "event": "deleted",
                                         "task_id": task_id, "title": title,
                                         "actor": {"id": user["id"], "username": user["username"]}})
        return {"deleted": task_id}

    # ---------- 评论 ----------
    @app.get("/api/tasks/{task_id}/comments")
    async def list_comments(task_id: int, authorization: str | None = Header(default=None)):
        user = current_user(authorization)
        with db.session() as conn:
            get_task_checked(conn, task_id, user["id"])
            rows = conn.execute(
                "SELECT c.*, u.username, u.display_name AS author_name FROM comments c"
                " JOIN users u ON u.id=c.author_id WHERE c.task_id=? ORDER BY c.id", (task_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    @app.post("/api/tasks/{task_id}/comments", status_code=201)
    async def add_comment(task_id: int, body: CommentIn,
                          authorization: str | None = Header(default=None)):
        user = current_user(authorization)
        with db.session() as conn:
            row = get_task_checked(conn, task_id, user["id"], "member")
            cur = conn.execute(
                "INSERT INTO comments(task_id, author_id, body, created_at) VALUES (?,?,?,?)",
                (task_id, user["id"], body.body, now_iso()),
            )
            comment = {"id": cur.lastrowid, "task_id": task_id, "author_id": user["id"],
                       "author_name": user["display_name"], "body": body.body,
                       "created_at": now_iso()}
            # 通知任务负责人与创建人（排除评论者本人、去重）
            for uid in {row["assignee_id"], row["creator_id"]} - {None, user["id"]}:
                notify(conn, uid, "comment", f"任务「{row['title']}」有新评论",
                       f"{user['display_name']}：{body.body[:80]}", row["project_id"], task_id)
            log_activity(conn, row["project_id"], user["id"], "comment_added",
                         row["title"], task_id)
            project_id = row["project_id"]
        await hub.broadcast(project_id, {"type": "comment", "event": "created",
                                         "comment": comment,
                                         "actor": {"id": user["id"], "username": user["username"]}})
        return comment

    # ---------- 甘特图 / 燃尽图 / 活动日志 ----------
    @app.get("/api/projects/{project_id}/gantt")
    async def gantt(project_id: int, authorization: str | None = Header(default=None)):
        user = current_user(authorization)
        with db.session() as conn:
            require_project(conn, project_id, user["id"])
            rows = conn.execute(
                "SELECT * FROM tasks WHERE project_id=? ORDER BY COALESCE(start_date, created_at), id",
                (project_id,),
            ).fetchall()
            items = []
            for r in rows:
                t = task_dict(conn, r)
                items.append({
                    "id": t["id"], "title": t["title"], "status": t["status"],
                    "start": t["start_date"] or t["created_at"][:10],
                    "end": t["due_date"] or t["start_date"] or t["created_at"][:10],
                    "progress": t["progress"], "depends_on": t["depends_on"],
                    "assignee_name": t["assignee_name"],
                })
        return {"project_id": project_id, "tasks": items}

    @app.get("/api/projects/{project_id}/burndown")
    async def burndown(project_id: int, days: int = Query(default=14, ge=1, le=90),
                       authorization: str | None = Header(default=None)):
        """按日真实计算剩余任务：某日剩余 = 当日及之前创建、且当日结束时未完成的任务数。"""
        user = current_user(authorization)
        with db.session() as conn:
            require_project(conn, project_id, user["id"])
            rows = conn.execute(
                "SELECT created_at, completed_at FROM tasks WHERE project_id=?", (project_id,),
            ).fetchall()
        today = date.today()
        start_day = today - timedelta(days=days - 1)
        series = []
        for offset in range(days):
            day = start_day + timedelta(days=offset)
            remaining = sum(
                1 for r in rows
                if r["created_at"][:10] <= day.isoformat()
                and (r["completed_at"] is None or r["completed_at"][:10] > day.isoformat())
            )
            created = sum(1 for r in rows if r["created_at"][:10] == day.isoformat())
            completed = sum(1 for r in rows
                            if r["completed_at"] and r["completed_at"][:10] == day.isoformat())
            series.append({"date": day.isoformat(), "remaining": remaining,
                           "created": created, "completed": completed})
        total = len(rows)
        for i, point in enumerate(series):
            point["ideal"] = round(total * (1 - i / max(days - 1, 1)), 2) if total else 0
        return {"project_id": project_id, "total": total, "series": series}

    @app.get("/api/projects/{project_id}/activity")
    async def activity(project_id: int, limit: int = Query(default=50, ge=1, le=200),
                       authorization: str | None = Header(default=None)):
        user = current_user(authorization)
        with db.session() as conn:
            require_project(conn, project_id, user["id"])
            rows = conn.execute(
                "SELECT a.*, u.display_name AS actor_name FROM activity_log a"
                " JOIN users u ON u.id=a.actor_id WHERE a.project_id=? ORDER BY a.id DESC LIMIT ?",
                (project_id, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    # ---------- 全文搜索 ----------
    @app.get("/api/search")
    async def search(q: str = Query(min_length=1), project_id: int | None = None,
                     authorization: str | None = Header(default=None)):
        user = current_user(authorization)
        like = f"%{q}%"
        with db.session() as conn:
            sql = ("SELECT t.* FROM tasks t JOIN project_members m ON m.project_id=t.project_id"
                   " WHERE m.user_id=? AND (t.title LIKE ? OR t.description LIKE ? OR t.tags LIKE ?)")
            params: list = [user["id"], like, like, like]
            if project_id is not None:
                require_project(conn, project_id, user["id"])
                sql += " AND t.project_id=?"
                params.append(project_id)
            sql += " ORDER BY t.updated_at DESC LIMIT 100"
            rows = conn.execute(sql, params).fetchall()
            return [task_dict(conn, r) for r in rows]

    # ---------- 通知中心 ----------
    @app.get("/api/notifications")
    async def list_notifications(authorization: str | None = Header(default=None)):
        user = current_user(authorization)
        with db.session() as conn:
            rows = conn.execute(
                "SELECT * FROM notifications WHERE user_id=? ORDER BY id DESC LIMIT 100",
                (user["id"],),
            ).fetchall()
            unread = conn.execute(
                "SELECT COUNT(*) AS c FROM notifications WHERE user_id=? AND is_read=0",
                (user["id"],),
            ).fetchone()["c"]
        return {"unread": unread, "items": [dict(r) for r in rows]}

    @app.post("/api/notifications/read-all")
    async def read_all_notifications(authorization: str | None = Header(default=None)):
        user = current_user(authorization)
        with db.session() as conn:
            cur = conn.execute(
                "UPDATE notifications SET is_read=1 WHERE user_id=? AND is_read=0", (user["id"],))
        return {"marked": cur.rowcount}

    @app.post("/api/notifications/{notification_id}/read")
    async def read_notification(notification_id: int,
                                authorization: str | None = Header(default=None)):
        user = current_user(authorization)
        with db.session() as conn:
            cur = conn.execute(
                "UPDATE notifications SET is_read=1 WHERE id=? AND user_id=?",
                (notification_id, user["id"]),
            )
            if cur.rowcount == 0:
                raise HTTPException(404, "通知不存在")
        return {"read": notification_id}


    # ---------- WebSocket 实时协作 ----------
    @app.websocket("/ws/projects/{project_id}")
    async def ws_project(websocket: WebSocket, project_id: int, token: str = ""):
        try:
            payload = decode_token(token)
        except TokenError:
            await websocket.close(code=4401)
            return
        with db.session() as conn:
            user_row = conn.execute("SELECT * FROM users WHERE id=?", (payload["sub"],)).fetchone()
            role = project_role(conn, project_id, payload["sub"]) if user_row else None
        if user_row is None or role is None:
            await websocket.close(code=4403)
            return
        user = dict(user_row)
        await websocket.accept()
        online = await hub.join(project_id, user["id"], user["display_name"], websocket)
        await websocket.send_text(json.dumps(
            {"type": "presence", "event": "snapshot", "online": online}, ensure_ascii=False))
        try:
            while True:
                msg = await websocket.receive_text()
                if msg == "ping":
                    await websocket.send_text(json.dumps({"type": "pong"}))
        except WebSocketDisconnect:
            pass
        finally:
            await hub.leave(project_id, user["id"], websocket)

    # ---------- 前端 ----------
    static_dir = os.path.join(BASE_DIR, "static")
    if os.path.isdir(static_dir):
        app.mount("/static", StaticFiles(directory=static_dir), name="static")

        @app.get("/")
        async def index():
            return FileResponse(os.path.join(static_dir, "index.html"))

    if seed is None:
        seed = os.environ.get("SEED_DEMO", "1") == "1"
    if seed:
        seed_demo(db)
    return app


def seed_demo(db: Database) -> None:
    """演示种子数据：4 个账号（密码均为 demo1234）+ 示例项目，开箱可演示。"""
    with db.session() as conn:
        if conn.execute("SELECT 1 FROM users LIMIT 1").fetchone():
            return
        people = [("alice", "爱丽丝（负责人）"), ("bob", "鲍勃（开发）"),
                  ("carol", "卡罗尔（开发）"), ("dave", "戴夫（只读访客）")]
        ids = {}
        for username, display in people:
            cur = conn.execute(
                "INSERT INTO users(username, display_name, password_hash, created_at) VALUES (?,?,?,?)",
                (username, display, hash_password("demo1234"), now_iso()),
            )
            ids[username] = cur.lastrowid
        cur = conn.execute(
            "INSERT INTO workspaces(name, owner_id, created_at) VALUES (?,?,?)",
            ("产品研发工作区", ids["alice"], now_iso()),
        )
        wid = cur.lastrowid
        for username, role in [("alice", "owner"), ("bob", "admin"),
                               ("carol", "member"), ("dave", "viewer")]:
            conn.execute("INSERT INTO workspace_members VALUES (?,?,?)", (wid, ids[username], role))
        cur = conn.execute(
            "INSERT INTO projects(workspace_id, name, description, created_by, created_at)"
            " VALUES (?,?,?,?,?)",
            (wid, "示例项目：官网改版上线", "演示看板拖拽、甘特图、燃尽图与实时协作", ids["alice"], now_iso()),
        )
        pid = cur.lastrowid
        for username, role in [("alice", "owner"), ("bob", "admin"),
                               ("carol", "member"), ("dave", "viewer")]:
            conn.execute("INSERT INTO project_members VALUES (?,?,?)", (pid, ids[username], role))

        today = date.today()

        def d(offset):
            return (today + timedelta(days=offset)).isoformat()

        def ts(offset):
            return (datetime.now(timezone.utc) + timedelta(days=offset)).isoformat(timespec="seconds")

        # (标题, 状态, 优先级, 负责人, 开始, 截止, 进度, 标签, 创建偏移, 完成偏移)
        seed_tasks = [
            ("需求评审与排期", "done", "high", "alice", d(-9), d(-7), 100, ["需求"], -10, -7),
            ("首页视觉稿设计", "done", "high", "carol", d(-8), d(-5), 100, ["设计", "前端"], -9, -5),
            ("搭建前端脚手架", "done", "medium", "bob", d(-7), d(-4), 100, ["前端"], -8, -4),
            ("登录注册接口联调", "review", "urgent", "bob", d(-4), d(1), 90, ["后端", "接口"], -6, None),
            ("看板拖拽交互实现", "in_progress", "high", "carol", d(-3), d(2), 60, ["前端", "交互"], -5, None),
            ("WebSocket 实时广播", "in_progress", "high", "bob", d(-2), d(3), 45, ["后端", "实时"], -4, None),
            ("甘特图与燃尽图", "todo", "medium", "carol", d(1), d(5), 0, ["前端", "图表"], -2, None),
            ("性能压测与优化", "todo", "medium", None, d(3), d(7), 0, ["性能"], -1, None),
            ("上线检查清单", "todo", "low", "alice", d(5), d(8), 0, ["发布"], 0, None),
        ]
        task_ids = []
        for i, (title, status, prio, assignee, start, due, progress, tags, created_off, done_off) \
                in enumerate(seed_tasks):
            cur = conn.execute(
                "INSERT INTO tasks(project_id,title,description,status,priority,assignee_id,"
                "creator_id,start_date,due_date,progress,tags,depends_on,position,created_at,"
                "updated_at,completed_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (pid, title, f"{title}的详细说明（演示数据）", status, prio,
                 ids[assignee] if assignee else None, ids["alice"], start, due, progress,
                 json.dumps(tags, ensure_ascii=False), "[]", float(i + 1),
                 ts(created_off), ts(created_off),
                 ts(done_off) if done_off is not None else None),
            )
            task_ids.append(cur.lastrowid)
        # 依赖关系：甘特图依赖拖拽、压测依赖实时广播、上线清单依赖压测
        for tid, dep in [(task_ids[6], task_ids[4]), (task_ids[7], task_ids[5]),
                         (task_ids[8], task_ids[7])]:
            conn.execute("UPDATE tasks SET depends_on=? WHERE id=?", (json.dumps([dep]), tid))
        conn.execute(
            "INSERT INTO comments(task_id, author_id, body, created_at) VALUES (?,?,?,?)",
            (task_ids[3], ids["alice"], "接口文档已更新，麻烦今天过一遍评审。", ts(-1)),
        )
        conn.execute(
            "INSERT INTO notifications(user_id,type,title,body,project_id,task_id,created_at)"
            " VALUES (?,?,?,?,?,?,?)",
            (ids["bob"], "assigned", "你被指派了任务：登录注册接口联调",
             "爱丽丝（负责人） 将任务指派给你", pid, task_ids[3], ts(-1)),
        )
        conn.execute(
            "INSERT INTO activity_log(project_id, actor_id, action, detail, task_id, created_at)"
            " VALUES (?,?,?,?,?,?)",
            (pid, ids["alice"], "project_created", "示例项目：官网改版上线", None, ts(-10)),
        )


app = create_app()

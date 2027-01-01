"""核心行为测试：权限、状态流转、乐观锁、统计、搜索、通知、WebSocket。"""
import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.security import create_token


@pytest.fixture()
def client(tmp_path):
    app = create_app(str(tmp_path / "test.db"), seed=True)
    with TestClient(app) as c:
        yield c


def login(client, username, password="demo1234"):
    r = client.post("/api/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


@pytest.fixture()
def alice(client):
    return login(client, "alice")  # owner


@pytest.fixture()
def project_id(client, alice):
    return client.get("/api/projects", headers=alice).json()[0]["id"]


def test_login_wrong_password_and_expired_token(client):
    assert client.post("/api/auth/login",
                       json={"username": "alice", "password": "wrong"}).status_code == 401
    expired = create_token(1, "alice", ttl=-10)
    r = client.get("/api/auth/me", headers={"Authorization": f"Bearer {expired}"})
    assert r.status_code == 401 and "过期" in r.json()["detail"]
    assert client.get("/api/projects").status_code == 401


def test_register_duplicate_username(client):
    body = {"username": "newuser", "password": "secret123", "display_name": "新人"}
    assert client.post("/api/auth/register", json=body).status_code == 201
    assert client.post("/api/auth/register", json=body).status_code == 409


def test_viewer_cannot_write_and_outsider_cannot_read(client, project_id):
    dave = login(client, "dave")  # viewer
    assert client.get(f"/api/projects/{project_id}/tasks", headers=dave).status_code == 200
    assert client.post(f"/api/projects/{project_id}/tasks",
                       json={"title": "越权建任务"}, headers=dave).status_code == 403
    tasks = client.get(f"/api/projects/{project_id}/tasks", headers=dave).json()
    r = client.post(f"/api/tasks/{tasks[0]['id']}/move",
                    json={"status": "in_progress"}, headers=dave)
    assert r.status_code == 403

    client.post("/api/auth/register", json={"username": "outsider", "password": "secret123"})
    outsider = login(client, "outsider", "secret123")
    assert client.get(f"/api/projects/{project_id}/tasks", headers=outsider).status_code == 403
    assert client.get("/api/projects", headers=outsider).json() == []


def test_member_cannot_manage_members_or_delete(client, project_id):
    carol = login(client, "carol")  # member
    r = client.post(f"/api/projects/{project_id}/members",
                    json={"username": "dave", "role": "admin"}, headers=carol)
    assert r.status_code == 403
    assert client.delete(f"/api/projects/{project_id}", headers=carol).status_code == 403
    bob = login(client, "bob")  # admin 也不能删项目、不能授 owner
    assert client.delete(f"/api/projects/{project_id}", headers=bob).status_code == 403
    r = client.post(f"/api/projects/{project_id}/members",
                    json={"username": "carol", "role": "owner"}, headers=bob)
    assert r.status_code == 403


def test_status_transition_rules(client, alice, project_id):
    task = client.post(f"/api/projects/{project_id}/tasks",
                       json={"title": "流转测试"}, headers=alice).json()
    tid = task["id"]
    # todo -> done 跳步非法
    r = client.post(f"/api/tasks/{tid}/move", json={"status": "done"}, headers=alice)
    assert r.status_code == 422 and "非法状态迁移" in r.json()["detail"]
    # 合法链路 todo -> in_progress -> review -> done
    for status in ("in_progress", "review", "done"):
        r = client.post(f"/api/tasks/{tid}/move", json={"status": status}, headers=alice)
        assert r.status_code == 200 and r.json()["status"] == status
    done = r.json()
    assert done["progress"] == 100 and done["completed_at"]
    # done 可重开，completed_at 清空
    r = client.post(f"/api/tasks/{tid}/move", json={"status": "in_progress"}, headers=alice)
    assert r.json()["completed_at"] is None


def test_optimistic_lock_conflict(client, alice, project_id):
    task = client.post(f"/api/projects/{project_id}/tasks",
                       json={"title": "并发编辑"}, headers=alice).json()
    ok = client.patch(f"/api/tasks/{task['id']}",
                      json={"title": "改名", "version": task["version"]}, headers=alice)
    assert ok.status_code == 200 and ok.json()["version"] == task["version"] + 1
    stale = client.patch(f"/api/tasks/{task['id']}",
                         json={"title": "旧版本覆盖", "version": task["version"]}, headers=alice)
    assert stale.status_code == 409


def test_assign_and_comment_notifications(client, alice, project_id):
    users = {u["username"]: u["id"] for u in client.get("/api/users", headers=alice).json()}
    task = client.post(f"/api/projects/{project_id}/tasks",
                       json={"title": "指派通知测试", "assignee_id": users["carol"]},
                       headers=alice).json()
    carol = login(client, "carol")
    notifs = client.get("/api/notifications", headers=carol).json()
    assert any(n["type"] == "assigned" and n["task_id"] == task["id"] for n in notifs["items"])
    # alice 评论 -> 通知负责人 carol；carol 自己评论不通知自己
    client.post(f"/api/tasks/{task['id']}/comments", json={"body": "进展如何？"}, headers=alice)
    client.post(f"/api/tasks/{task['id']}/comments", json={"body": "在做了"}, headers=carol)
    notifs = client.get("/api/notifications", headers=carol).json()
    comment_notifs = [n for n in notifs["items"] if n["type"] == "comment"]
    assert len(comment_notifs) == 1 and notifs["unread"] >= 2
    # 标记已读
    nid = comment_notifs[0]["id"]
    assert client.post(f"/api/notifications/{nid}/read", headers=carol).status_code == 200
    assert client.post("/api/notifications/read-all", headers=carol).status_code == 200
    assert client.get("/api/notifications", headers=carol).json()["unread"] == 0


def test_search_by_title_description_tag_and_scope(client, alice, project_id):
    by_title = client.get("/api/search", params={"q": "WebSocket"}, headers=alice).json()
    assert any("WebSocket" in t["title"] for t in by_title)
    by_tag = client.get("/api/search", params={"q": "图表"}, headers=alice).json()
    assert any("图表" in t["tags"] for t in by_tag)
    # 非成员搜不到
    client.post("/api/auth/register", json={"username": "outsider2", "password": "secret123"})
    outsider = login(client, "outsider2", "secret123")
    assert client.get("/api/search", params={"q": "WebSocket"}, headers=outsider).json() == []


def test_gantt_and_burndown_real_numbers(client, alice, project_id):
    gantt = client.get(f"/api/projects/{project_id}/gantt", headers=alice).json()
    assert len(gantt["tasks"]) == 9
    assert all(t["start"] <= t["end"] for t in gantt["tasks"])
    assert any(t["depends_on"] for t in gantt["tasks"])

    burn = client.get(f"/api/projects/{project_id}/burndown",
                      params={"days": 14}, headers=alice).json()
    assert burn["total"] == 9 and len(burn["series"]) == 14
    # 种子数据：3 个已完成，今天剩余应为 6
    assert burn["series"][-1]["remaining"] == 6
    assert sum(p["completed"] for p in burn["series"]) == 3
    assert sum(p["created"] for p in burn["series"]) == 9


def test_activity_log_recorded(client, alice, project_id):
    task = client.post(f"/api/projects/{project_id}/tasks",
                       json={"title": "日志测试"}, headers=alice).json()
    client.post(f"/api/tasks/{task['id']}/move", json={"status": "in_progress"}, headers=alice)
    logs = client.get(f"/api/projects/{project_id}/activity", headers=alice).json()
    actions = [log["action"] for log in logs]
    assert "task_created" in actions and "task_moved" in actions


def test_websocket_presence_and_broadcast(client, alice, project_id):
    alice_token = alice["Authorization"][7:]
    bob_token = login(client, "bob")["Authorization"][7:]
    with client.websocket_connect(f"/ws/projects/{project_id}?token={alice_token}") as ws_a:
        snap = ws_a.receive_json()
        assert snap["type"] == "presence" and len(snap["online"]) == 1
        with client.websocket_connect(f"/ws/projects/{project_id}?token={bob_token}") as ws_b:
            ws_b.receive_json()  # bob 的 snapshot
            join = ws_a.receive_json()
            assert join["event"] == "join" and len(join["online"]) == 2
            # bob 经 REST 改任务，alice 应收到广播
            bob = {"Authorization": f"Bearer {bob_token}"}
            task = client.post(f"/api/projects/{project_id}/tasks",
                               json={"title": "实时广播测试"}, headers=bob).json()
            msg = ws_a.receive_json()
            assert msg["type"] == "task" and msg["event"] == "created"
            assert msg["task"]["id"] == task["id"]


def test_websocket_rejects_outsider(client, project_id):
    client.post("/api/auth/register", json={"username": "outsider3", "password": "secret123"})
    token = login(client, "outsider3", "secret123")["Authorization"][7:]
    with pytest.raises(Exception):
        with client.websocket_connect(f"/ws/projects/{project_id}?token={token}") as ws:
            ws.receive_json()

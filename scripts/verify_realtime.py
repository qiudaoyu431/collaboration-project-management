"""实机验证：连 WebSocket 后用另一账号经 REST 改任务，确认收到广播。

用法：先启动服务（uvicorn app.main:app --port 8010），再运行
  python scripts/verify_realtime.py [base_url]
"""
import asyncio
import json
import sys
import urllib.request

import websockets

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8010"


def call(method, path, token=None, body=None):
    req = urllib.request.Request(
        BASE + path, method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json",
                 **({"Authorization": f"Bearer {token}"} if token else {})},
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read())


async def main():
    alice = call("POST", "/api/auth/login", body={"username": "alice", "password": "demo1234"})
    bob = call("POST", "/api/auth/login", body={"username": "bob", "password": "demo1234"})
    project_id = call("GET", "/api/projects", alice["token"])[0]["id"]
    ws_url = BASE.replace("http", "ws") + f"/ws/projects/{project_id}?token={alice['token']}"
    async with websockets.connect(ws_url) as ws:
        snapshot = json.loads(await asyncio.wait_for(ws.recv(), 5))
        print("presence snapshot:", snapshot)
        assert snapshot["type"] == "presence" and snapshot["online"]

        task = call("POST", f"/api/projects/{project_id}/tasks", bob["token"],
                    {"title": "实机验证任务（可删除）"})
        print("bob 创建任务:", task["id"], task["title"])
        msg = json.loads(await asyncio.wait_for(ws.recv(), 5))
        print("alice 收到广播:", msg["type"], msg["event"], msg["task"]["title"],
              "actor =", msg["actor"]["username"])
        assert msg["type"] == "task" and msg["event"] == "created" and msg["task"]["id"] == task["id"]

        call("POST", f"/api/tasks/{task['id']}/move", bob["token"],
             {"status": "in_progress", "version": task["version"]})
        msg = json.loads(await asyncio.wait_for(ws.recv(), 5))
        print("alice 收到移动广播:", msg["event"], "->", msg["task"]["status"])
        assert msg["event"] == "moved" and msg["task"]["status"] == "in_progress"
    print("✅ WebSocket 实时广播实机验证通过")


if __name__ == "__main__":
    asyncio.run(main())

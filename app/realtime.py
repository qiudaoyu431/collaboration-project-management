"""WebSocket 实时协作：按项目分房间广播 + 在线状态（presence）。

单进程内存实现：房间表是 {project_id: {user_id: {连接...}}}。
多实例部署时需要把广播换成 Redis Pub/Sub（见 docs/面试讲解.md）。
"""
import asyncio
import json
from collections import defaultdict


class RealtimeHub:
    def __init__(self):
        # project_id -> user_id -> {"username": str, "sockets": set}
        self.rooms: dict[int, dict[int, dict]] = defaultdict(dict)
        self._lock = asyncio.Lock()

    async def join(self, project_id: int, user_id: int, username: str, ws) -> list[dict]:
        async with self._lock:
            entry = self.rooms[project_id].setdefault(
                user_id, {"username": username, "sockets": set()}
            )
            entry["sockets"].add(ws)
            online = self.online_users(project_id)
        await self.broadcast(
            project_id,
            {"type": "presence", "event": "join", "user_id": user_id,
             "username": username, "online": online},
            exclude=ws,
        )
        return online

    async def leave(self, project_id: int, user_id: int, ws) -> None:
        async with self._lock:
            entry = self.rooms.get(project_id, {}).get(user_id)
            username = entry["username"] if entry else ""
            if entry:
                entry["sockets"].discard(ws)
                if not entry["sockets"]:
                    del self.rooms[project_id][user_id]
            online = self.online_users(project_id)
        await self.broadcast(
            project_id,
            {"type": "presence", "event": "leave", "user_id": user_id,
             "username": username, "online": online},
        )

    def online_users(self, project_id: int) -> list[dict]:
        return [
            {"user_id": uid, "username": e["username"]}
            for uid, e in sorted(self.rooms.get(project_id, {}).items())
        ]

    async def broadcast(self, project_id: int, message: dict, exclude=None) -> int:
        """向房间内所有连接广播，返回成功投递数；死连接顺手清理。"""
        text = json.dumps(message, ensure_ascii=False)
        targets = [
            ws
            for entry in list(self.rooms.get(project_id, {}).values())
            for ws in list(entry["sockets"])
            if ws is not exclude
        ]
        delivered = 0
        dead = []
        for ws in targets:
            try:
                await ws.send_text(text)
                delivered += 1
            except Exception:  # noqa: BLE001 - 连接已断开
                dead.append(ws)
        if dead:
            async with self._lock:
                for entry in self.rooms.get(project_id, {}).values():
                    entry["sockets"] -= set(dead)
        return delivered

"""讨论区 WebSocket（Channels）。

一个房间一个组（``chat_<room_id>``）。消息**先落库再广播** —— 顺序反了就会出现
「别人看到了、刷新后消失」的幽灵消息。
"""

from __future__ import annotations

import json

from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncWebsocketConsumer
from django.utils import timezone


class ChatConsumer(AsyncWebsocketConsumer):
    async def connect(self) -> None:
        user = self.scope.get("user")
        if user is None or not user.is_authenticated:
            # 未登录直接拒绝，不给"连上再说"的机会
            await self.close(code=4401)
            return

        self.room_id = int(self.scope["url_route"]["kwargs"]["room_id"])
        self.group_name = f"chat_{self.room_id}"
        if not await self._room_exists():
            await self.close(code=4404)
            return

        await self.channel_layer.group_add(self.group_name, self.channel_name)
        await self.accept()

    async def disconnect(self, code: int) -> None:
        group = getattr(self, "group_name", None)
        if group:
            await self.channel_layer.group_discard(group, self.channel_name)

    async def receive(self, text_data: str | None = None, bytes_data: bytes | None = None) -> None:
        try:
            payload = json.loads(text_data or "{}")
        except json.JSONDecodeError:
            return

        content = str(payload.get("content") or "").strip()[:2000]
        if not content:
            return

        message = await self._save_message(content)
        await self.channel_layer.group_send(
            self.group_name,
            {"type": "chat.message", "message": message},
        )

    async def chat_message(self, event: dict) -> None:
        await self.send(text_data=json.dumps(event["message"], ensure_ascii=False))

    # ── 数据库（同步 ORM 必须包一层）──

    @database_sync_to_async
    def _room_exists(self) -> bool:
        from schedule_app.models import SyhChatRoom

        return SyhChatRoom.objects.filter(room_id=self.room_id).exists()

    @database_sync_to_async
    def _save_message(self, content: str) -> dict:
        from schedule_app.models import SyhChatMessage, SyhChatRoom

        room = SyhChatRoom.objects.get(room_id=self.room_id)
        msg = SyhChatMessage.objects.create(room=room, user=self.scope["user"], content=content)
        return {
            "message_id": msg.message_id,
            "username": msg.user.username,
            "nickname": getattr(getattr(msg.user, "syh_profile", None), "nickname", "")
            or msg.user.username,
            "content": msg.content,
            "created_at": timezone.localtime(msg.created_at).strftime("%H:%M"),
        }

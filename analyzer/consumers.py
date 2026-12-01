import json
from urllib.parse import parse_qs
import uuid

from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncWebsocketConsumer

from .realtime import build_project_snapshot, user_group_name


class AnalyzerConsumer(AsyncWebsocketConsumer):
    # WebSocket consumer isolated per authenticated user (user_<id>)

    async def connect(self) -> None:
        user = self.scope.get("user")
        if not user or not user.is_authenticated:
            await self.close(code=4001)
            return

        self.user = user
        self.group_name = user_group_name(user.id)

        await self.channel_layer.group_add(self.group_name, self.channel_name)
        await self.accept()

        initial_project_id = None
        raw_qs = (self.scope.get("query_string") or b"").decode("utf-8", errors="ignore")
        parsed_qs = parse_qs(raw_qs)
        if "project" in parsed_qs and parsed_qs["project"]:
            try:
                initial_project_id = str(uuid.UUID(str(parsed_qs["project"][0])))
            except (ValueError, TypeError):
                initial_project_id = None

        snapshot = await database_sync_to_async(build_project_snapshot)(
            self.user.id,
            initial_project_id,
        )
        await self.send(text_data=json.dumps(snapshot))

    async def disconnect(self, close_code: int) -> None:
        group_name = getattr(self, "group_name", None)
        if group_name:
            await self.channel_layer.group_discard(group_name, self.channel_name)

    async def receive(self, text_data: str | None = None, bytes_data: bytes | None = None) -> None:
        if not text_data:
            return
        try:
            data = json.loads(text_data)
        except json.JSONDecodeError:
            return

        if not isinstance(data, dict):
            return

        action = data.get("action")
        if action == "sync":
            raw_project_id = data.get("project_id")
            project_id = None
            if raw_project_id:
                try:
                    project_id = str(uuid.UUID(str(raw_project_id)))
                except (ValueError, TypeError):
                    project_id = None
            snapshot = await database_sync_to_async(build_project_snapshot)(
                self.user.id,
                project_id,
            )
            await self.send(text_data=json.dumps(snapshot))

    async def analyzer_event(self, event: dict) -> None:
        payload = event.get("payload")
        if payload is not None:
            await self.send(text_data=json.dumps(payload))

import logging
import time
from typing import Any

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.urls import NoReverseMatch, reverse

from .models import Analysis, ViewFile
from .services.sync_bridge import run_in_clean_sync_thread

logger = logging.getLogger(__name__)


def user_group_name(user_id: int) -> str:
    return f"user_{user_id}"


def _safe_reverse(view_name: str, **kwargs: Any) -> str | None:
    # Resolve URL by route name or return None if not registered
    try:
        return reverse(view_name, kwargs=kwargs)
    except NoReverseMatch:
        return None


def serialize_view_file(view_file: ViewFile) -> dict[str, Any]:
    return {
        "id": view_file.id,
        "project_id": str(view_file.view_id),
        "name": view_file.name,
        "file_type": view_file.file_type,
        "relative_path": view_file.relative_path,
        "file_size": view_file.file_size,
        "created_at": view_file.created_at.isoformat() if view_file.created_at else None,
        "download_url": reverse(
            "download_file",
            kwargs={"project_id": view_file.view_id, "file_id": view_file.id},
        ),
        "action_urls": {
            "beautify": _safe_reverse(
                "beautify_js",
                project_id=view_file.view_id,
                file_id=view_file.id,
            ),
            "deobfuscate": _safe_reverse(
                "deobfuscate_js",
                project_id=view_file.view_id,
                file_id=view_file.id,
            ),
            "ai_analyze": _safe_reverse(
                "ai_analyze_file",
                project_id=view_file.view_id,
                file_id=view_file.id,
            ),
        },
        "version": int(time.time() * 1000),
    }


def serialize_analysis(project: Analysis) -> dict[str, Any]:
    return {
        "project_id": str(project.id),
        "target_url": project.target_url,
        "status": project.status,
        "status_display": project.get_status_display(),
        "error_message": project.error_message or "",
        "created_at": project.created_at.isoformat() if project.created_at else None,
        "zip_urls": {
            file_type: reverse(
                "download_zip",
                kwargs={"project_id": project.id, "file_type": file_type},
            )
            for file_type in ("all", "html", "js", "media", "json")
        },
        "action_urls": {
            "extract_links": _safe_reverse("extract_links", project_id=project.id),
            "extract_media": _safe_reverse("extract_media", project_id=project.id),
            "capture_flow": _safe_reverse("capture_flow", project_id=project.id),
            "analyze_js": _safe_reverse("analyze_js", project_id=project.id),
            "delete_project": _safe_reverse("delete_project", project_id=project.id),
        },
    }


def build_project_snapshot(user_id: int, project_id: str | None = None) -> dict[str, Any]:
    projects_qs = Analysis.objects.filter(user_id=user_id).order_by("-created_at")
    recent_projects = list(projects_qs[:30])
    project = None
    if project_id:
        project = projects_qs.filter(id=project_id).first()
    if project is None and recent_projects:
        project = recent_projects[0]

    projects_list = [serialize_analysis(p) for p in recent_projects]

    if project is None:
        return {
            "event": "files_snapshot",
            "project": None,
            "projects": [],
            "files": [],
        }

    files = list(project.files.all().order_by("created_at", "id"))
    return {
        "event": "files_snapshot",
        "project": serialize_analysis(project),
        "projects": projects_list,
        "files": [serialize_view_file(f) for f in files],
    }


def send_user_event(user_id: int, payload: dict[str, Any]) -> None:
    # Push JSON event to the user's isolated channel group
    channel_layer = get_channel_layer()
    if channel_layer is None:
        return

    def _send() -> None:
        async_to_sync(channel_layer.group_send)(
            user_group_name(user_id),
            {
                "type": "analyzer.event",
                "payload": payload,
            },
        )

    try:
        run_in_clean_sync_thread(_send)
    except Exception:
        logger.warning(
            "Не удалось отправить real-time событие '%s' пользователю %s (проверьте Redis/Channel Layer).",
            payload.get("event"),
            user_id,
            exc_info=True,
        )


def send_task_notice(
    user_id: int,
    message: str,
    level: str = "info",
    project_id: str | None = None,
    task: str | None = None,
) -> None:
    # Send background task progress or result notice to user
    send_user_event(
        user_id,
        {
            "event": "task_notice",
            "level": level,
            "message": message,
            "project_id": str(project_id) if project_id else None,
            "task": task,
        },
    )

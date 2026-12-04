from pathlib import Path
import shutil

from django.conf import settings
from django.db import transaction
from django.db.models.signals import post_delete, post_save, pre_delete
from django.dispatch import receiver

from .models import Analysis, ViewFile
from .realtime import send_user_event, serialize_analysis, serialize_view_file
from .services.security import safe_file_path


@receiver(post_save, sender=ViewFile)
def on_view_file_saved(sender, instance: ViewFile, created: bool, **kwargs) -> None:
    user_id = (
        Analysis.objects.filter(pk=instance.view_id)
        .values_list("user_id", flat=True)
        .first()
    )
    if user_id is None:
        return

    payload = {
        "event": "file_created" if created else "file_updated",
        "file": serialize_view_file(instance),
    }
    transaction.on_commit(lambda: send_user_event(user_id, payload))


@receiver(pre_delete, sender=ViewFile)
def cache_view_file_owner(sender, instance: ViewFile, **kwargs) -> None:
    instance._realtime_user_id = (
        Analysis.objects.filter(pk=instance.view_id)
        .values_list("user_id", flat=True)
        .first()
    )


@receiver(post_delete, sender=ViewFile)
def on_view_file_deleted(sender, instance: ViewFile, **kwargs) -> None:
    try:
        base_dir = Path(settings.MEDIA_ROOT) / "projects"
        project_dir = safe_file_path(base_dir, str(instance.view_id))
        if project_dir.is_dir() and instance.relative_path:
            target_file = safe_file_path(project_dir, instance.relative_path)
            if target_file.is_file():
                target_file.unlink(missing_ok=True)
    except Exception:
        pass

    user_id = getattr(instance, "_realtime_user_id", None)
    if user_id is None:
        return

    payload = {
        "event": "file_deleted",
        "file": {
            "id": instance.id,
            "project_id": str(instance.view_id),
            "name": instance.name,
            "relative_path": instance.relative_path,
        },
    }
    transaction.on_commit(lambda: send_user_event(user_id, payload))


@receiver(post_save, sender=Analysis)
def on_analysis_saved(sender, instance: Analysis, created: bool, **kwargs) -> None:
    user_id = instance.user_id
    if user_id is None:
        return

    payload = {
        "event": "analysis_created" if created else "analysis_updated",
        "project": serialize_analysis(instance),
    }
    transaction.on_commit(lambda: send_user_event(user_id, payload))


@receiver(post_delete, sender=Analysis)
def on_analysis_deleted(sender, instance: Analysis, **kwargs) -> None:
    project_id_str = str(instance.id)

    def _cleanup_project_dir() -> None:
        try:
            base_dir = Path(settings.MEDIA_ROOT) / "projects"
            project_dir = safe_file_path(base_dir, project_id_str)
            if project_dir.is_dir():
                shutil.rmtree(project_dir, ignore_errors=True)
        except Exception:
            pass

    transaction.on_commit(_cleanup_project_dir)

    user_id = instance.user_id
    if user_id is None:
        return

    payload = {
        "event": "analysis_deleted",
        "project_id": project_id_str,
    }
    transaction.on_commit(lambda: send_user_event(user_id, payload))

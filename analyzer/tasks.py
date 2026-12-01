import logging

from celery import shared_task
from django.core.exceptions import ValidationError

from .models import Analysis, ViewFile
from .realtime import send_task_notice, send_user_event
from .services.ai_service import run_ai_file_analysis
from .services.code_formatter import beautify_js_file, deobfuscate_js_file
from .services.js_analyzer import analyze_project_js_files
from .services.media_processor import capture_media_flow, extract_page_media
from .services.scraper import SiteScraper

logger = logging.getLogger(__name__)


def _format_exception(exc: BaseException) -> str:
    # Return non empty exception text (handles empty errors like NotImplementedError)
    detail = str(exc).strip()
    exc_name = type(exc).__name__
    return f"{exc_name}: {detail}" if detail else exc_name


def _get_analysis_or_none(project_id: str) -> Analysis | None:
    try:
        return Analysis.objects.select_related("user").get(id=project_id)
    except Analysis.DoesNotExist:
        logger.warning("Проект анализа %s не найден — задача пропущена.", project_id)
        return None


@shared_task(bind=True, max_retries=2, soft_time_limit=300, time_limit=360)
def run_site_analysis_task(self, project_id: str) -> dict:
    # Main site analysis task: HTML, JS, JSON, API map, and HLS
    project = _get_analysis_or_none(project_id)
    if project is None:
        return {"project_id": str(project_id), "status": "not_found"}

    project.status = "in_progress"
    project.error_message = ""
    project.save(update_fields=["status", "error_message"])

    def notify_progress(message: str) -> None:
        send_task_notice(
            project.user_id,
            message,
            level="info",
            project_id=str(project.id),
            task="site_analysis",
        )

    notify_progress(f"Анализ запущен: {project.target_url}")

    try:
        logger.info("Запущена задача анализа %s для %s", project.id, project.target_url)
        files_count = SiteScraper(project, on_progress=notify_progress).run()
        project.status = "completed"
        project.save(update_fields=["status"])
        send_task_notice(
            project.user_id,
            f"Анализ завершён: сохранено файлов {files_count}.",
            level="success",
            project_id=str(project.id),
            task="site_analysis",
        )
        return {
            "project_id": str(project.id),
            "status": project.status,
            "files_count": files_count,
        }
    except ValidationError as exc:
        # Do not retry validation or SSRF errors
        error_text = "; ".join(exc.messages) if hasattr(exc, "messages") else _format_exception(exc)
        project.status = "failed"
        project.error_message = error_text
        project.save(update_fields=["status", "error_message"])
        logger.warning("Анализ %s отклонён валидацией: %s", project.id, error_text)
        send_task_notice(
            project.user_id,
            f"Анализ отклонён: {error_text}",
            level="error",
            project_id=str(project.id),
            task="site_analysis",
        )
        return {"project_id": str(project.id), "status": project.status, "error": error_text}
    except Exception as exc:
        error_text = _format_exception(exc)
        project.status = "failed"
        project.error_message = error_text
        project.save(update_fields=["status", "error_message"])
        logger.exception("Ошибка выполнения анализа %s", project.id)
        send_task_notice(
            project.user_id,
            f"Ошибка анализа: {error_text}",
            level="error",
            project_id=str(project.id),
            task="site_analysis",
        )
        raise


@shared_task(bind=True, soft_time_limit=240, time_limit=300)
def extract_links_task(self, project_id: str) -> dict:
    # Collect all site links into links.txt
    project = _get_analysis_or_none(project_id)
    if project is None:
        return {"project_id": str(project_id), "status": "not_found"}

    send_task_notice(
        project.user_id,
        "Сбор ссылок запущен...",
        level="info",
        project_id=str(project.id),
        task="extract_links",
    )
    try:
        view_file = SiteScraper(project).collect_all_links()
        send_task_notice(
            project.user_id,
            f"Ссылки собраны и сохранены в {view_file.name}.",
            level="success",
            project_id=str(project.id),
            task="extract_links",
        )
        return {"project_id": str(project.id), "status": "completed", "file_id": view_file.id}
    except Exception as exc:
        error_text = _format_exception(exc)
        logger.exception("Ошибка сбора ссылок для проекта %s", project.id)
        send_task_notice(
            project.user_id,
            f"Ошибка сбора ссылок: {error_text}",
            level="error",
            project_id=str(project.id),
            task="extract_links",
        )
        return {"project_id": str(project.id), "status": "failed", "error": error_text}


@shared_task(bind=True, soft_time_limit=240, time_limit=300)
def extract_media_task(self, project_id: str) -> dict:
    # Extract video, audio, images, and media links from page
    project = _get_analysis_or_none(project_id)
    if project is None:
        return {"project_id": str(project_id), "status": "not_found"}

    send_task_notice(
        project.user_id,
        "Извлечение медиафайлов запущено...",
        level="info",
        project_id=str(project.id),
        task="extract_media",
    )
    try:
        saved_count = extract_page_media(project)
        if saved_count:
            msg = f"Извлечено медиафайлов: {saved_count}."
            level = "success"
        else:
            msg = "Медиафайлы на странице не найдены."
            level = "info"
        send_task_notice(
            project.user_id,
            msg,
            level=level,
            project_id=str(project.id),
            task="extract_media",
        )
        return {"project_id": str(project.id), "status": "completed", "saved_count": saved_count}
    except Exception as exc:
        error_text = _format_exception(exc)
        logger.exception("Ошибка извлечения медиа для проекта %s", project.id)
        send_task_notice(
            project.user_id,
            f"Ошибка извлечения медиа: {error_text}",
            level="error",
            project_id=str(project.id),
            task="extract_media",
        )
        return {"project_id": str(project.id), "status": "failed", "error": error_text}


@shared_task(bind=True, soft_time_limit=300, time_limit=360)
def capture_flow_task(self, project_id: str) -> dict:
    # Capture network JSON, media, and HLS responses into project
    project = _get_analysis_or_none(project_id)
    if project is None:
        return {"project_id": str(project_id), "status": "not_found"}

    send_task_notice(
        project.user_id,
        "Перехват сетевого потока запущен...",
        level="info",
        project_id=str(project.id),
        task="capture_flow",
    )
    try:
        captured_count = capture_media_flow(project)
        if captured_count:
            msg = f"Перехват потока завершён: сохранено файлов {captured_count}."
            level = "success"
        else:
            msg = "Сетевые потоки (JSON/медиа/HLS) не обнаружены."
            level = "info"
        send_task_notice(
            project.user_id,
            msg,
            level=level,
            project_id=str(project.id),
            task="capture_flow",
        )
        return {"project_id": str(project.id), "status": "completed", "captured_count": captured_count}
    except Exception as exc:
        error_text = _format_exception(exc)
        logger.exception("Ошибка перехвата потока для проекта %s", project.id)
        send_task_notice(
            project.user_id,
            f"Ошибка перехвата потока: {error_text}",
            level="error",
            project_id=str(project.id),
            task="capture_flow",
        )
        return {"project_id": str(project.id), "status": "failed", "error": error_text}


@shared_task(bind=True, soft_time_limit=120, time_limit=150)
def beautify_js_task(self, project_id: str, file_id: int) -> dict:
    # Format minified JS file with jsbeautifier
    project = _get_analysis_or_none(project_id)
    if project is None:
        return {"project_id": str(project_id), "status": "not_found"}

    view_file = ViewFile.objects.filter(id=file_id, view=project).first()
    if view_file is None:
        send_task_notice(
            project.user_id,
            "Выбранный файл не найден в проекте.",
            level="error",
            project_id=str(project.id),
            task="beautify_js",
        )
        return {"project_id": str(project.id), "file_id": file_id, "status": "file_not_found"}

    try:
        updated_file = beautify_js_file(project, view_file)
        send_task_notice(
            project.user_id,
            f"Файл '{updated_file.name}' отформатирован.",
            level="success",
            project_id=str(project.id),
            task="beautify_js",
        )
        return {"project_id": str(project.id), "file_id": updated_file.id, "status": "completed"}
    except Exception as exc:
        error_text = _format_exception(exc)
        logger.warning("Ошибка форматирования файла %s (проект %s): %s", file_id, project.id, error_text)
        send_task_notice(
            project.user_id,
            f"Ошибка форматирования: {error_text}",
            level="error",
            project_id=str(project.id),
            task="beautify_js",
        )
        return {"project_id": str(project.id), "file_id": file_id, "status": "failed", "error": error_text}


@shared_task(bind=True, soft_time_limit=180, time_limit=240)
def deobfuscate_js_task(self, project_id: str, file_id: int) -> dict:
    # Deobfuscate JS file with webcrack and save outputs to project
    project = _get_analysis_or_none(project_id)
    if project is None:
        return {"project_id": str(project_id), "status": "not_found"}

    view_file = ViewFile.objects.filter(id=file_id, view=project).first()
    if view_file is None:
        send_task_notice(
            project.user_id,
            "Выбранный файл не найден в проекте.",
            level="error",
            project_id=str(project.id),
            task="deobfuscate_js",
        )
        return {"project_id": str(project.id), "file_id": file_id, "status": "file_not_found"}

    send_task_notice(
        project.user_id,
        f"Деобфускация '{view_file.name}' запущена...",
        level="info",
        project_id=str(project.id),
        task="deobfuscate_js",
    )
    try:
        created_files = deobfuscate_js_file(project, view_file)
        send_task_notice(
            project.user_id,
            f"Деобфускация '{view_file.name}' завершена: добавлено файлов {len(created_files)}.",
            level="success",
            project_id=str(project.id),
            task="deobfuscate_js",
        )
        return {
            "project_id": str(project.id),
            "file_id": file_id,
            "status": "completed",
            "created_ids": [vf.id for vf in created_files],
        }
    except Exception as exc:
        error_text = _format_exception(exc)
        logger.warning("Ошибка деобфускации файла %s (проект %s): %s", file_id, project.id, error_text)
        send_task_notice(
            project.user_id,
            f"Ошибка деобфускации: {error_text}",
            level="error",
            project_id=str(project.id),
            task="deobfuscate_js",
        )
        return {"project_id": str(project.id), "file_id": file_id, "status": "failed", "error": error_text}


@shared_task(bind=True, soft_time_limit=180, time_limit=240)
def analyze_js_endpoints_task(self, project_id: str) -> dict:
    # Statically scan project JS files and save js_endpoints_report.json
    project = _get_analysis_or_none(project_id)
    if project is None:
        return {"project_id": str(project_id), "status": "not_found"}

    send_task_notice(
        project.user_id,
        "Статический анализ JS-файлов на API-эндпоинты запущен...",
        level="info",
        project_id=str(project.id),
        task="analyze_js",
    )
    try:
        report_vf = analyze_project_js_files(project)
        send_task_notice(
            project.user_id,
            f"Анализ JS завершён: отчёт сохранён в {report_vf.name}.",
            level="success",
            project_id=str(project.id),
            task="analyze_js",
        )
        return {"project_id": str(project.id), "status": "completed", "file_id": report_vf.id}
    except Exception as exc:
        error_text = _format_exception(exc)
        logger.exception("Ошибка статического анализа JS для проекта %s", project.id)
        send_task_notice(
            project.user_id,
            f"Ошибка анализа JS: {error_text}",
            level="error",
            project_id=str(project.id),
            task="analyze_js",
        )
        return {"project_id": str(project.id), "status": "failed", "error": error_text}


@shared_task(bind=True, soft_time_limit=180, time_limit=240)
def run_ai_analysis_task(self, project_id: str, file_id: int, prompt_addition: str = "") -> dict:
    # Send file to Gemini API and save result and Markdown report
    project = _get_analysis_or_none(project_id)
    if project is None:
        return {"project_id": str(project_id), "status": "not_found"}

    view_file = ViewFile.objects.filter(id=file_id, view=project).first()
    if view_file is None:
        send_task_notice(
            project.user_id,
            "Выбранный файл не найден в проекте.",
            level="error",
            project_id=str(project.id),
            task="ai_analyze",
        )
        return {"project_id": str(project.id), "file_id": file_id, "status": "file_not_found"}

    send_task_notice(
        project.user_id,
        f"AI-анализ файла '{view_file.name}' запущен...",
        level="info",
        project_id=str(project.id),
        task="ai_analyze",
    )
    try:
        ai_record, report_vf = run_ai_file_analysis(
            project,
            view_file,
            prompt_addition=prompt_addition,
        )
        send_user_event(
            project.user_id,
            {
                "event": "ai_analysis_completed",
                "project_id": str(project.id),
                "source_file_id": view_file.id,
                "source_file_name": view_file.name,
                "report_file_id": report_vf.id,
                "report_file_name": report_vf.name,
                "model_name": ai_record.model_name,
                "response_text": ai_record.response_text,
            },
        )
        send_task_notice(
            project.user_id,
            f"AI-анализ завершён: создан отчёт {report_vf.name}.",
            level="success",
            project_id=str(project.id),
            task="ai_analyze",
        )
        return {
            "project_id": str(project.id),
            "file_id": view_file.id,
            "report_file_id": report_vf.id,
            "ai_result_id": ai_record.id,
            "status": "completed",
        }
    except Exception as exc:
        error_text = _format_exception(exc)
        logger.warning("Ошибка AI-анализа файла %s (проект %s): %s", file_id, project.id, error_text)
        send_task_notice(
            project.user_id,
            f"Ошибка AI-анализа: {error_text}",
            level="error",
            project_id=str(project.id),
            task="ai_analyze",
        )
        return {"project_id": str(project.id), "file_id": file_id, "status": "failed", "error": error_text}

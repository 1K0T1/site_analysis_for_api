from django.conf import settings
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth import login, logout, authenticate
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.db import transaction
from django.views.decorators.http import require_POST
from .forms import UserRegisterForm
from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from .models import Analysis, ViewFile
from .services.security import validate_target_url
from .services.storage_service import build_zip_archive, resolve_project_file
from .tasks import (
    analyze_js_endpoints_task,
    beautify_js_task,
    capture_flow_task,
    deobfuscate_js_task,
    extract_links_task,
    extract_media_task,
    run_ai_analysis_task,
    run_site_analysis_task,
)

import logging
import mimetypes
import os
import re
from django.http import FileResponse, Http404, JsonResponse, StreamingHttpResponse

logger = logging.getLogger(__name__)
RANGE_RE = re.compile(r"bytes=(\d+)-(\d*)")
SESSION_REMEMBER_SECONDS = 60 * 60 * 24 * 14  # 14 days
BROKER_ERROR_MESSAGE = "Не удалось отправить задачу в очередь (проверьте, запущены ли Redis и Celery)."


def _enqueue_after_commit(task, *args, on_error=None) -> bool:
    # Queue Celery task after DB commit and catch broker errors safely
    queued_ok = True

    def _dispatch() -> None:
        nonlocal queued_ok
        try:
            task.delay(*args)
        except Exception:
            queued_ok = False
            logger.exception(
                "Не удалось отправить задачу %s в Celery/Redis.",
                getattr(task, "name", task),
            )
            if on_error is not None:
                on_error()

    transaction.on_commit(_dispatch)
    return queued_ok


def index_view(request):
    if request.user.is_authenticated:
        return redirect("analyze")
    return render(request, 'index.html')


def register_view(request):
    if request.user.is_authenticated:
        return redirect("analyze")

    if request.method == 'POST':
        form = UserRegisterForm(request.POST)
        if form.is_valid():
            form.save()
            messages.success(request, "Регистрация прошла успешно! Войдите в аккаунт.")
            return redirect("login")
    else:
        form = UserRegisterForm()

    return render(request, 'register.html', {"form": form})


def login_view(request):
    if request.user.is_authenticated:
        return redirect("analyze")

    message = ""

    if request.method == "POST":
        username = request.POST.get("username", "").strip()
        password = request.POST.get("password", "")

        user = authenticate(request, username=username, password=password)

        if user is not None:
            if user.is_active:
                login(request, user)
                request.session.set_expiry(SESSION_REMEMBER_SECONDS)
                return redirect("analyze")
            else:
                message = "Ваша учетная запись не активна."
        else:
            message = "Неверное имя пользователя или пароль."

    return render(request, 'login.html', {"message": message})


@require_POST
def logout_view(request):
    logout(request)
    return redirect("login")


@login_required(login_url='login')
def analyze_view(request):
    if request.method == 'POST':
        target_url = request.POST.get('buttonurl', '').strip()
        # Validate URL syntax and block SSRF (public http/https only)
        validator = URLValidator(schemes=['http', 'https'])
        try:
            validator(target_url)
            target_url = validate_target_url(target_url)
        except ValidationError as exc:
            error_msg = exc.messages[0] if getattr(exc, 'messages', None) else 'Введите корректную ссылку (http:// или https://).'
            messages.error(request, error_msg)
            return redirect('analyze')

        # Create analysis record and enqueue Celery task on DB commit
        project = Analysis.objects.create(
            user=request.user,
            target_url=target_url,
            status='pending',
        )

        def _mark_broker_failed() -> None:
            project.status = 'failed'
            project.error_message = BROKER_ERROR_MESSAGE
            project.save(update_fields=['status', 'error_message'])

        queued = _enqueue_after_commit(
            run_site_analysis_task,
            str(project.id),
            on_error=_mark_broker_failed,
        )
        if queued:
            messages.success(request, f'Анализ запущен: {project.target_url}')
        else:
            messages.error(request, BROKER_ERROR_MESSAGE)
        return redirect('analyze')  # PRG redirect to prevent duplicate form submission
    # GET request: load active project and files (supports ?project=<uuid>)
    projects = Analysis.objects.filter(user=request.user)
    requested_project_id = request.GET.get('project')
    latest_project = None
    if requested_project_id:
        latest_project = projects.filter(id=requested_project_id).first()
    if latest_project is None:
        latest_project = projects.first()
    files = latest_project.files.all().order_by('created_at', 'id') if latest_project else []
    context = {
        'projects': projects,
        'latest_project': latest_project,
        'files': files,
        'loading_message': latest_project.get_status_display() if latest_project else '',
    }
    return render(request, 'view_analyze_api.html', context)

def _file_chunk_iterator(path, offset: int, length: int, chunk_size: int = 65_536):
    with open(path, "rb") as f:
        f.seek(offset)
        remaining = length
        while remaining > 0:
            data = f.read(min(chunk_size, remaining))
            if not data:
                break
            remaining -= len(data)
            yield data

@login_required(login_url="login")
def download_file_view(request, project_id, file_id):
    # Verify project ownership (IDOR protection)
    project = get_object_or_404(Analysis, id=project_id, user=request.user)
    view_file = get_object_or_404(ViewFile, id=file_id, view=project)
    abs_path = resolve_project_file(project, view_file)
    if not abs_path.is_file():
        raise Http404("Файл не найден на диске.")
    file_size = abs_path.stat().st_size
    content_type, _ = mimetypes.guess_type(str(abs_path))
    content_type = content_type or "application/octet-stream"
    # Support HTTP Range requests for media seeking
    range_header = request.META.get("HTTP_RANGE", "").strip()
    range_match = RANGE_RE.match(range_header)
    if range_match:
        start = int(range_match.group(1))
        end = int(range_match.group(2)) if range_match.group(2) else file_size - 1
        end = min(end, file_size - 1)
        if start > end or start >= file_size:
            return StreamingHttpResponse(status=416, headers={"Content-Range": f"bytes */{file_size}"})
        length = end - start + 1
        response = StreamingHttpResponse(
            _file_chunk_iterator(abs_path, start, length),
            status=206,
            content_type=content_type,
        )
        response["Content-Length"] = str(length)
        response["Content-Range"] = f"bytes {start}-{end}/{file_size}"
        response["Accept-Ranges"] = "bytes"
        return response
    # Stream file directly without loading into RAM
    as_attachment = request.GET.get("download") == "1"
    response = FileResponse(
        abs_path.open("rb"),
        as_attachment=as_attachment,
        filename=view_file.name,
        content_type=content_type,
    )
    response["Accept-Ranges"] = "bytes"
    return response

@login_required(login_url="login")
def download_zip_view(request, project_id, file_type="all"):
    project = get_object_or_404(Analysis, id=project_id, user=request.user)
    allowed_types = {"html", "js", "media", "json", "all"}
    if file_type not in allowed_types:
        raise Http404("Неизвестный тип архива.")
    zip_path = build_zip_archive(project, None if file_type == "all" else file_type)
    # Delete temporary ZIP archive once response stream closes
    class AutoDeleteFile:
        def __init__(self, path):
            self._path = path
            self._file = open(path, "rb")
        def read(self, size=-1):
            return self._file.read(size)
        def close(self):
            try:
                self._file.close()
            finally:
                if os.path.exists(self._path):
                    os.remove(self._path)
    return FileResponse(
        AutoDeleteFile(zip_path),
        as_attachment=True,
        filename=f"analysis_{project.id}_{file_type}.zip",
        content_type="application/zip",
    )


def _is_js_view_file(view_file: ViewFile) -> bool:
    if view_file.file_type == "js":
        return True
    name_lower = (view_file.name or "").lower()
    return name_lower.endswith((".js", ".mjs", ".cjs"))


@login_required(login_url="login")
@require_POST
def extract_links_view(request, project_id):
    project = get_object_or_404(Analysis, id=project_id, user=request.user)
    if not _enqueue_after_commit(extract_links_task, str(project.id)):
        return JsonResponse({"status": "error", "message": BROKER_ERROR_MESSAGE}, status=503)
    return JsonResponse(
        {
            "status": "queued",
            "task": "extract_links",
            "message": "Сбор ссылок поставлен в очередь.",
        },
        status=202,
    )


@login_required(login_url="login")
@require_POST
def extract_media_view(request, project_id):
    project = get_object_or_404(Analysis, id=project_id, user=request.user)
    if not _enqueue_after_commit(extract_media_task, str(project.id)):
        return JsonResponse({"status": "error", "message": BROKER_ERROR_MESSAGE}, status=503)
    return JsonResponse(
        {
            "status": "queued",
            "task": "extract_media",
            "message": "Извлечение медиа поставлено в очередь.",
        },
        status=202,
    )


@login_required(login_url="login")
@require_POST
def capture_flow_view(request, project_id):
    project = get_object_or_404(Analysis, id=project_id, user=request.user)
    if not _enqueue_after_commit(capture_flow_task, str(project.id)):
        return JsonResponse({"status": "error", "message": BROKER_ERROR_MESSAGE}, status=503)
    return JsonResponse(
        {
            "status": "queued",
            "task": "capture_flow",
            "message": "Перехват сетевого потока поставлен в очередь.",
        },
        status=202,
    )


@login_required(login_url="login")
@require_POST
def beautify_js_view(request, project_id, file_id):
    project = get_object_or_404(Analysis, id=project_id, user=request.user)
    view_file = get_object_or_404(ViewFile, id=file_id, view=project)
    if not _is_js_view_file(view_file):
        return JsonResponse(
            {
                "status": "error",
                "message": "Форматирование доступно только для JavaScript-файлов (.js).",
            },
            status=400,
        )
    if not _enqueue_after_commit(beautify_js_task, str(project.id), view_file.id):
        return JsonResponse({"status": "error", "message": BROKER_ERROR_MESSAGE}, status=503)
    return JsonResponse(
        {
            "status": "queued",
            "task": "beautify_js",
            "message": f"Форматирование '{view_file.name}' поставлено в очередь.",
        },
        status=202,
    )


@login_required(login_url="login")
@require_POST
def deobfuscate_js_view(request, project_id, file_id):
    project = get_object_or_404(Analysis, id=project_id, user=request.user)
    view_file = get_object_or_404(ViewFile, id=file_id, view=project)
    if not _is_js_view_file(view_file):
        return JsonResponse(
            {
                "status": "error",
                "message": "Деобфускация доступна только для JavaScript-файлов (.js).",
            },
            status=400,
        )
    if not _enqueue_after_commit(deobfuscate_js_task, str(project.id), view_file.id):
        return JsonResponse({"status": "error", "message": BROKER_ERROR_MESSAGE}, status=503)
    return JsonResponse(
        {
            "status": "queued",
            "task": "deobfuscate_js",
            "message": f"Деобфускация '{view_file.name}' поставлена в очередь.",
        },
        status=202,
    )


@login_required(login_url="login")
@require_POST
def analyze_js_view(request, project_id):
    project = get_object_or_404(Analysis, id=project_id, user=request.user)
    if not _enqueue_after_commit(analyze_js_endpoints_task, str(project.id)):
        return JsonResponse({"status": "error", "message": BROKER_ERROR_MESSAGE}, status=503)
    return JsonResponse(
        {
            "status": "queued",
            "task": "analyze_js",
            "message": "Статический поиск API в JS поставлен в очередь.",
        },
        status=202,
    )


@login_required(login_url="login")
@require_POST
def delete_project_view(request, project_id):
    project = get_object_or_404(Analysis, id=project_id, user=request.user)
    deleted_id = str(project.id)
    project.delete()
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return JsonResponse(
            {
                "status": "deleted",
                "project_id": deleted_id,
                "message": "Проект и его файлы удалены.",
            }
        )
    messages.success(request, "Проект удалён.")
    return redirect("analyze")


@login_required(login_url="login")
@require_POST
def ai_analyze_file_view(request, project_id, file_id):
    project = get_object_or_404(Analysis, id=project_id, user=request.user)
    view_file = get_object_or_404(ViewFile, id=file_id, view=project)
    if view_file.file_type == "media":
        return JsonResponse(
            {
                "status": "error",
                "message": "AI-анализ кода доступен только для текстовых файлов (HTML, JS, JSON, TXT).",
            },
            status=400,
        )
    api_key = (getattr(settings, "GENAI_API_KEY", "") or "").strip()
    if not api_key:
        return JsonResponse(
            {
                "status": "error",
                "message": "Укажите GENAI_API_KEY в файле .env и перезапустите сервер и Celery.",
            },
            status=400,
        )
    prompt_addition = (request.POST.get("additionally") or "").strip()[:4000]
    if not _enqueue_after_commit(run_ai_analysis_task, str(project.id), view_file.id, prompt_addition):
        return JsonResponse({"status": "error", "message": BROKER_ERROR_MESSAGE}, status=503)
    return JsonResponse(
        {
            "status": "queued",
            "task": "ai_analyze",
            "message": f"AI-анализ '{view_file.name}' поставлен в очередь.",
        },
        status=202,
    )
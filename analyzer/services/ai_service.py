import logging
from pathlib import Path

from django.conf import settings
from google import genai

from analyzer.models import AiAnalysisResult, Analysis, ViewFile
from .storage_service import build_unique_filename, resolve_project_file, save_project_text

logger = logging.getLogger(__name__)

DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"
DEPRECATED_SUBSTITUTE_MODEL = "gemini-4-hydrogen"
FALLBACK_GEMINI_MODELS = (
    "gemini-3.5-flash-lite",
    "gemini-4-argon",
    "gemini-4-neon",
    "gemini-3.1-flash-lite",
    "gemini-4-hydrogen",
)
DEPRECATED_MODEL_PREFIXES = ("gemini-1.5", "gemini-2.0", "gemini-2.5")
DEFAULT_AI_MAX_CHARS = 200_000
DEFAULT_PER_MODEL_TIMEOUT_SEC = 60.0

BINARY_FILE_EXTENSIONS = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".ico",
        ".bmp",
        ".avif",
        ".mp3",
        ".wav",
        ".ogg",
        ".aac",
        ".flac",
        ".m4a",
        ".mp4",
        ".webm",
        ".mkv",
        ".mov",
        ".avi",
        ".ts",
        ".zip",
        ".rar",
        ".7z",
        ".tar",
        ".gz",
        ".pdf",
        ".exe",
        ".woff",
        ".woff2",
        ".ttf",
    }
)

SYSTEM_INSTRUCTION = (
    "Ты — ведущий инженер по реверс-инжинирингу веб-приложений и анализу API. "
    "Проанализируй предоставленный файл сайта и выдай структурированный технический отчёт на русском языке в Markdown:\n"
    "1. **Назначение файла** (кратко, 1–3 предложения).\n"
    "2. **Найденные API-эндпоинты и маршруты** (методы, URL/пути, query-параметры, GraphQL/WebSocket при наличии).\n"
    "3. **Авторизация и заголовки** (токены, cookies, CSRF, client_id, подписи запросов).\n"
    "4. **Структура данных** (ключевые поля запросов и ответов).\n"
    "5. **Готовые примеры запросов** (`curl` или Python `httpx`) для воспроизведения полезных вызовов.\n"
    "Не выдумывай эндпоинты, которых нет в файле. Если в файле нет сетевой логики, кратко опиши его структуру и полезные данные."
)


def resolve_gemini_model() -> str:
    configured = (getattr(settings, "GENAI_MODEL", "") or "").strip()
    if not configured:
        return DEFAULT_GEMINI_MODEL
    if configured.lower().startswith(DEPRECATED_MODEL_PREFIXES):
        logger.warning(
            "Модель %s устарела — выполняется замена на %s.",
            configured,
            DEPRECATED_SUBSTITUTE_MODEL,
        )
        return DEPRECATED_SUBSTITUTE_MODEL
    return configured


def build_gemini_model_chain() -> list[str]:
    # Return prioritized Gemini model fallback chain for overload errors (503/429)
    primary = resolve_gemini_model()
    chain = [primary]
    for candidate in FALLBACK_GEMINI_MODELS:
        if candidate not in chain:
            chain.append(candidate)
    return chain


def _is_retryable_capacity_error(exc: BaseException) -> bool:
    text = f"{type(exc).__name__}: {exc}".lower()
    if any(auth_err in text for auth_err in ("api_key_invalid", "invalid api key", "permission_denied", "401", "403")):
        return False
    retryable_tokens = (
        "503",
        "429",
        "500",
        "502",
        "504",
        "service_unavailable",
        "high demand",
        "overloaded",
        "resource_exhausted",
        "unavailable",
        "timeout",
        "timed out",
    )
    return any(tok in text for tok in retryable_tokens)


def run_ai_file_analysis(
    project: Analysis,
    view_file: ViewFile,
    prompt_addition: str = "",
) -> tuple[AiAnalysisResult, ViewFile]:
    # Analyze text file via Gemini API and save DB record and Markdown report
    if view_file.view_id != project.id:
        raise ValueError("Файл не принадлежит указанному проекту анализа.")

    api_key = (getattr(settings, "GENAI_API_KEY", "") or "").strip()
    if not api_key:
        raise RuntimeError(
            "Не задан GENAI_API_KEY в файле .env. Укажите API-ключ Google AI Studio и перезапустите воркер Celery."
        )

    file_path = resolve_project_file(project, view_file)
    if not file_path.is_file():
        raise FileNotFoundError(f"Файл '{view_file.name}' не найден на диске.")

    suffix = file_path.suffix.lower()
    if suffix in BINARY_FILE_EXTENSIONS or view_file.file_type == "media":
        raise ValueError(
            f"AI-анализ кода предназначен для текстовых файлов (HTML, JS, JSON, TXT), а не '{view_file.name}'."
        )

    raw_bytes = file_path.read_bytes()
    if b"\x00" in raw_bytes[:4096]:
        raise ValueError(f"Файл '{view_file.name}' является бинарным и не может быть проанализирован как текст.")

    max_chars = getattr(settings, "AI_ANALYSIS_MAX_CHARS", DEFAULT_AI_MAX_CHARS)
    text_content = raw_bytes.decode("utf-8", errors="replace")
    truncated_note = ""
    if len(text_content) > max_chars:
        text_content = text_content[:max_chars]
        truncated_note = f"\n\n[Примечание: файл обрезан до первых {max_chars} символов из-за лимита размера.]"

    clean_addition = (prompt_addition or "").strip()
    user_parts = [
        f"Целевой сайт проекта: {project.target_url}",
        f"Имя файла: {view_file.name} (тип: {view_file.file_type}, путь: {view_file.relative_path})",
    ]
    if clean_addition:
        user_parts.append(f"Дополнительное задание пользователя:\n{clean_addition}")
    user_parts.append(f"Содержимое файла:\n```\n{text_content}\n```{truncated_note}")
    prompt_input = "\n\n".join(user_parts)

    model_chain = build_gemini_model_chain()
    per_model_timeout = float(getattr(settings, "GENAI_TIMEOUT_SEC", DEFAULT_PER_MODEL_TIMEOUT_SEC))
    client = genai.Client(
        api_key=api_key,
        http_options={"retry_options": {"attempts": 1}},
    )

    interaction = None
    model_name = model_chain[0]
    last_exc: BaseException | None = None

    for candidate_model in model_chain:
        try:
            interaction = client.interactions.create(
                model=candidate_model,
                system_instruction=SYSTEM_INSTRUCTION,
                input=prompt_input,
                store=False,
                timeout=per_model_timeout,
            )
            model_name = candidate_model
            last_exc = None
            break
        except Exception as exc:
            last_exc = exc
            if _is_retryable_capacity_error(exc):
                logger.warning(
                    "Модель %s временно недоступна/перегружена (%s) — переключаюсь на следующую модель.",
                    candidate_model,
                    exc,
                )
                continue
            raise

    if interaction is None:
        assert last_exc is not None
        raise last_exc

    response_text = (interaction.output_text or "").strip()
    if not response_text:
        raise RuntimeError("Модель Gemini вернула пустой ответ.")

    ai_record = AiAnalysisResult.objects.create(
        view_file=view_file,
        prompt_addition=clean_addition or None,
        response_text=response_text,
        model_name=model_name,
    )

    stem = Path(view_file.name).stem or "file"
    existing_ai_names = {
        vf.name.lower(): vf.relative_path
        for vf in project.files.filter(relative_path__startswith="ai/")
    }
    report_filename = build_unique_filename(
        f"ai_{stem}.md",
        source_key=f"ai:{view_file.id}:{ai_record.id}",
        used_names=existing_ai_names,
        default="ai_report.md",
        expected_ext="md",
    )
    header_md = (
        f"# AI-анализ файла `{view_file.name}`\n\n"
        f"- **Проект:** {project.target_url}\n"
        f"- **Модель:** `{model_name}`\n"
    )
    if clean_addition:
        header_md += f"- **Доп. запрос:** {clean_addition}\n"
    header_md += "\n---\n\n"

    report_view_file = save_project_text(
        project,
        report_filename,
        header_md + response_text + "\n",
        file_type="other",
        subdir="ai",
    )
    return ai_record, report_view_file

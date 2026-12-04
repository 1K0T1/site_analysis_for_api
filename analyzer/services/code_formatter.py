import logging
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import jsbeautifier
from django.conf import settings

from analyzer.models import Analysis, ViewFile
from .storage_service import build_unique_filename, resolve_project_file, save_project_bytes

logger = logging.getLogger(__name__)

JS_EXTENSIONS = {".js", ".mjs", ".cjs"}
DEFAULT_CODE_FORMAT_MAX_BYTES = 5 * 1024 * 1024  # 5 MB
DEFAULT_WEBCRACK_TIMEOUT_SEC = 120


def _validate_js_file(project: Analysis, view_file: ViewFile) -> Path:
    # Validate project ownership, JS file type, disk presence, and size limit
    if view_file.view_id != project.id:
        raise ValueError("Файл не принадлежит указанному проекту анализа.")

    file_path = resolve_project_file(project, view_file)
    if file_path.suffix.lower() not in JS_EXTENSIONS and view_file.file_type != "js":
        raise ValueError("Обработка кода доступна только для JavaScript-файлов (.js).")

    if not file_path.is_file():
        raise FileNotFoundError(f"Файл '{view_file.name}' не найден на диске.")

    max_bytes = getattr(settings, "CODE_FORMAT_MAX_BYTES", DEFAULT_CODE_FORMAT_MAX_BYTES)
    file_size = file_path.stat().st_size
    if file_size > max_bytes:
        max_mb = max_bytes / (1024 * 1024)
        raise ValueError(f"Файл слишком большой для обработки (лимит {max_mb:.1f} МБ).")

    return file_path


def _resolve_webcrack_command() -> list[str]:
    # Locate webcrack executable or npx fallback across platforms
    webcrack_bin = shutil.which("webcrack")
    if webcrack_bin:
        return [webcrack_bin]

    npx_bin = shutil.which("npx")
    if npx_bin:
        return [npx_bin, "--yes", "webcrack"]

    raise RuntimeError(
        "Утилита webcrack или Node.js (npx) не найдена в PATH. "
        "Установите Node.js и webcrack (npm i -g webcrack)."
    )


def beautify_js_file(project: Analysis, view_file: ViewFile) -> ViewFile:
    # Format minified JS file in place and update DB metadata
    file_path = _validate_js_file(project, view_file)
    source_code = file_path.read_text(encoding="utf-8", errors="replace")
    formatted_code = jsbeautifier.beautify(source_code)
    formatted_bytes = formatted_code.encode("utf-8")

    # Atomic file overwrite for safe concurrent reads
    tmp_fd, tmp_name = tempfile.mkstemp(prefix="beautify_", dir=str(file_path.parent))
    os.close(tmp_fd)
    tmp_path = Path(tmp_name)
    try:
        tmp_path.write_bytes(formatted_bytes)
        os.replace(tmp_path, file_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise

    # Saving triggers post_save, WebSocket file_updated, and preview refresh
    view_file.file_size = len(formatted_bytes)
    view_file.save(update_fields=["file_size"])
    logger.info("Отформатирован JS-файл %s (проект %s)", view_file.name, project.id)
    return view_file


def deobfuscate_js_file(project: Analysis, view_file: ViewFile) -> list[ViewFile]:
    # Deobfuscate JS file with webcrack in temp dir and save outputs
    source_path = _validate_js_file(project, view_file)
    base_cmd = _resolve_webcrack_command()
    timeout_sec = getattr(settings, "WEBCRACK_TIMEOUT_SEC", DEFAULT_WEBCRACK_TIMEOUT_SEC)
    max_file_bytes = getattr(settings, "SCRAPER_MAX_FILE_BYTES", 50 * 1024 * 1024)

    with tempfile.TemporaryDirectory(prefix="webcrack_") as tmp_dir_str:
        out_dir = Path(tmp_dir_str)
        cmd = [*base_cmd, str(source_path), "-o", str(out_dir)]

        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout_sec,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(
                f"Превышен таймаут деобфускации ({timeout_sec} сек) для '{view_file.name}'."
            ) from exc
        except OSError as exc:
            raise RuntimeError(f"Не удалось запустить webcrack: {exc}") from exc

        if result.returncode != 0:
            err_tail = (result.stderr or result.stdout or "").strip()[-400:]
            raise RuntimeError(
                f"webcrack завершился с ошибкой (код {result.returncode}): {err_tail or 'нет деталей'}"
            )

        source_stem = Path(view_file.name).stem or "script"
        used_names: dict[str, str] = {}
        created_files: list[ViewFile] = []

        for item in sorted(out_dir.rglob("*")):
            if not item.is_file():
                continue
            item_size = item.stat().st_size
            if item_size == 0 or item_size > max_file_bytes:
                continue

            rel_parts = item.relative_to(out_dir).parts
            flat_rel = "_".join(rel_parts)
            raw_name = f"deobf_{source_stem}_{flat_rel}"
            ext = item.suffix.lstrip(".").lower() or "js"

            clean_name = build_unique_filename(
                raw_name,
                source_key="/".join(rel_parts),
                used_names=used_names,
                default=f"deobf_{source_stem}.js",
                expected_ext=ext,
            )
            file_type = "js" if f".{ext}" in JS_EXTENSIONS else ("json" if ext == "json" else "other")
            subdir = "js" if file_type == "js" else ("json" if file_type == "json" else "deobf")
            saved_vf = save_project_bytes(
                project,
                clean_name,
                item.read_bytes(),
                file_type=file_type,
                subdir=subdir,
            )
            created_files.append(saved_vf)

    if not created_files:
        raise RuntimeError(f"webcrack не создал выходных файлов для '{view_file.name}'.")

    logger.info(
        "Деобфускация %s завершена (проект %s): создано файлов %s",
        view_file.name,
        project.id,
        len(created_files),
    )
    return created_files

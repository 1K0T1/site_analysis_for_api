<div align="center">

# Secret Inspector

### Платформа для анализа сайтов, поиска скрытых API, перехвата медиапотоков и AI-разбора кода

[![Python](https://img.shields.io/badge/Python-3.14+-3776AB?style=for-the-badge&logo=python&logoColor=white)](https://www.python.org/)
[![Django](https://img.shields.io/badge/Django-6.1-092E20?style=for-the-badge&logo=django&logoColor=white)](https://www.djangoproject.com/)
[![Celery](https://img.shields.io/badge/Celery-5.7-37814A?style=for-the-badge&logo=celery&logoColor=white)](https://docs.celeryq.dev/)
[![Redis](https://img.shields.io/badge/Redis-Broker%20%26%20Channels-DC382D?style=for-the-badge&logo=redis&logoColor=white)](https://redis.io/)
[![PostgreSQL](https://img.shields.io/badge/PostgreSQL-Database-4169E1?style=for-the-badge&logo=postgresql&logoColor=white)](https://www.postgresql.org/)
[![Playwright](https://img.shields.io/badge/Playwright-Chromium-2EAD33?style=for-the-badge&logo=playwright&logoColor=white)](https://playwright.dev/)
[![Gemini API](https://img.shields.io/badge/Google%20Gemini-AI%20Analysis-8E75B2?style=for-the-badge&logo=googlegemini&logoColor=white)](https://ai.google.dev/)

</div>

---

**Secret Inspector** - веб-приложение на базе Django, Celery и Django Channels для автоматического реверс-инжиниринга веб-приложений. Инструмент собирает HTML, JavaScript-бандлы, перехваченные JSON-ответы и медиапотоки, строит карту API-эндпоинтов с примерами `curl` и позволяет анализировать код с помощью Google Gemini API в реальном времени.

---

## Возможности

| Модуль | Описание |
| --- | --- |
| **Скрапинг и обход сайта** | Загрузка страниц в headless Chromium (Playwright), автоскролл для SPA, сбор HTML, внешних JS-скриптов и внутренних разделов. |
| **Карта API (`api_report.json`)** | Перехват JSON-ответов, нормализация REST-путей (`{id}`, `{uuid}`, `{hash}`), маскирование секретных заголовков и генерация примеров `curl`. |
| **Статический анализ JS (`js_endpoints_report.json`)** | Поиск API URL, относительных маршрутов, вызовов `fetch`/`axios`/`XHR`, WebSocket-адресов, GraphQL-операций и конфигурационных ключей. |
| **Форматирование и деобфускация JS** | Форматирование минифицированных скриптов через `jsbeautifier` и деобфускация бандлов через `webcrack` с сохранением результатов в проект. |
| **Сбор медиа и потоков** | Извлечение изображений, аудио и видео из DOM, перехват сетевого потока, скачивание HLS (`.m3u8`) через `ffmpeg` и fallback через `yt-dlp`. |
| **AI-анализ кода (Gemini)** | Структурированный разбор текстовых файлов проекта в Markdown с поддержкой пользовательских подсказок и автоматическим переключением моделей при 503/429. |
| **Real-time интерфейс** | Мгновенное обновление списка файлов, статусов задач, предпросмотра с подсветкой синтаксиса (`highlight.js`) и уведомлений через WebSocket. |
| **Экспорт и история проектов** | Переключение между проектами, скачивание отдельных файлов (с поддержкой HTTP `Range` для аудио/видео) и выгрузка ZIP-архивов по типам (`all`, `html`, `js`, `json`, `media`). |

---

## Архитектура

```mermaid
flowchart LR
    Browser["Browser UI (WebSocket + HTTP)"] <-->|ASGI / Daphne| Django["Django + Channels"]
    Django <--> DB[(PostgreSQL)]
    Django <-->|Channel Layer & Broker| Redis[(Redis)]
    Redis <--> Celery["Celery Worker"]
    Celery --> Playwright["Playwright Chromium"]
    Celery --> Media["ffmpeg / yt-dlp / httpx"]
    Celery --> JS["jsbeautifier / webcrack"]
    Celery --> Gemini["Google Gemini API"]
    Celery --> Storage[("media/projects/uuid")]
```

---

## Безопасность

- **Защита от SSRF** - строгая валидация URL (только публичные `http`/`https` хосты; блокировка loopback, private, link-local, multicast и IPv6-mapped IPv4 адресов на уровне представлений, `httpx`-редиректов, маршрутизатора Chromium, `ffmpeg` и `yt-dlp`).
- **Безопасный `ffmpeg`** - явный `-protocol_whitelist http,https,tcp,tls,crypto` без протокола `file`.
- **Изоляция пользователей (защита от IDOR)** - проверка владельца проекта на всех HTTP-эндпоинтах и изолированные WebSocket-группы `user_<id>`.
- **Защита от Path Traversal** - безопасная нормализация имён файлов и проверка выхода за пределы директории проекта `media/projects/<uuid>/`.
- **Хеширование паролей и cookies** - `Argon2` как основной хешер, `HttpOnly` и `SameSite=Lax` для session/CSRF cookies.

---

## Требования

- **Python** `3.14+`
- **PostgreSQL** `14+`
- **Redis** `6+` (брокер Celery и Channel Layer; для локального запуска без Redis для Channels можно задать `CHANNEL_LAYERS_BACKEND=inmemory`)
- **Опционально для расширенных функций:**
  - `ffmpeg` в `PATH` - для скачивания и перекодирования HLS-потоков (`.m3u8`)
  - `Node.js` + `webcrack` (`npm i -g webcrack`) - для деобфускации JS

---

## Установка и запуск

### 1. Клонирование и виртуальное окружение

```bash
git clone https://github.com/1K0T1/site_analysis_for_api.git
cd site_analysis_for_api

python -m venv .venv
```

Активация окружения:

- **Windows (PowerShell):**
  ```powershell
  .\.venv\Scripts\Activate.ps1
  ```
- **Linux / macOS:**
  ```bash
  source .venv/bin/activate
  ```

### 2. Установка зависимостей и браузера Chromium

```bash
pip install django daphne channels channels-redis celery redis psycopg[binary] \
    django-environ argon2-cffi playwright httpx jsbeautifier google-genai yt-dlp

playwright install chromium
```

### 3. Настройка переменных окружения

Скопируйте `.env.example` в `.env` и заполните значения:

```env
# Django
SECRET_KEY=replace-with-strong-random-secret-key
DEBUG=True
ALLOWED_HOSTS=127.0.0.1,localhost

# PostgreSQL
DATABASES_NAME=site_analysis_db
DATABASES_USER=postgres
DATABASES_PASSWORD=replace-with-db-password
DATABASES_HOST=127.0.0.1
DATABASES_PORT=5432

# Email (если не заданы логин/пароль, письма выводятся в консоль)
EMAIL_HOST_USER=
EMAIL_HOST_PASSWORD=

# Celery + Redis
CELERY_BROKER_URL=redis://127.0.0.1:6379/0
CELERY_RESULT_BACKEND=redis://127.0.0.1:6379/0

# Django Channels
CHANNEL_LAYERS_BACKEND=redis
CHANNEL_REDIS_URL=redis://127.0.0.1:6379/1

# Google Gemini API
GENAI_API_KEY=
GENAI_MODEL=gemini-3.5-flash-lite

# Таймауты скрапера и медиа
SCRAPER_NAV_TIMEOUT_MS=60000
SCRAPER_FLOW_WAIT_MS=10000
FFMPEG_TIMEOUT_SEC=120
```

### 4. Миграции базы данных

```bash
python manage.py migrate
```

### 5. Запуск сервисов

Запустите **Redis**, затем в двух отдельных терминалах поднимите ASGI-сервер и Celery-воркер:
```bash
docker run -d --name redis -p 6379:6379 redis:7-alpine
```

**Терминал 1 - веб-сервер (Django + Daphne + WebSockets):**
```bash
python manage.py runserver
```

**Терминал 2 - фоновый воркер Celery:**
- **Windows:**
  ```powershell
  celery -A core worker -l info -P solo
  ```
- **Linux / macOS:**
  ```bash
  celery -A core worker -l info
  ```

После запуска приложение будет доступно по адресу `http://127.0.0.1:8000/`.

---

## Структура проекта

```text
site_analysis_for_api/
├── core/                         # Конфигурация Django, ASGI, WSGI, Celery и маршрутов
│   ├── asgi.py
│   ├── celery.py
│   ├── settings.py
│   ├── urls.py
│   └── wsgi.py
├── analyzer/                     # Основное приложение анализатора
│   ├── consumers.py              # WebSocket consumer (Django Channels)
│   ├── forms.py                  # Форма регистрации пользователей
│   ├── models.py                 # Модели Analysis, ViewFile, AiAnalysisResult
│   ├── realtime.py               # Сериализация и отправка real-time событий
│   ├── routing.py                # WebSocket маршруты (/ws/analyzer/)
│   ├── signals.py                # Сигналы синхронизации БД, диска и WebSocket
│   ├── tasks.py                  # Фоновые задачи Celery
│   ├── urls.py                   # HTTP маршруты приложения
│   ├── views.py                  # Представления, скачивание файлов и API действий
│   └── services/                 # Бизнес-логика
│       ├── ai_service.py         # Интеграция с Google Gemini API
│       ├── browser.py            # Сессии Playwright Chromium с SSRF-защитой
│       ├── code_formatter.py     # Форматирование (jsbeautifier) и деобфускация (webcrack)
│       ├── js_analyzer.py        # Статический поиск API-эндпоинтов в JS
│       ├── media_processor.py    # Извлечение медиа, HLS (ffmpeg) и yt-dlp
│       ├── scraper.py            # Скрапинг страниц, скриптов и генерация api_report.json
│       ├── security.py           # SSRF-валидация и безопасные файловые пути
│       ├── storage_service.py    # Хранение артефактов, дедупликация имён и ZIP-архивы
│       └── sync_bridge.py        # Мост для sync ORM/Channels внутри event loop Playwright
├── static/                       # Фронтенд-модули и стили
│   ├── dashboard_ui.js           # Логика панели анализа и предпросмотра
│   ├── websocket_client.js       # Клиент WebSocket с автопереподключением
│   ├── validation_reg.js         # Валидация формы регистрации
│   └── style.css                 # Оформление интерфейса
├── templates/                    # HTML-шаблоны страниц авторизации и панели анализа
└── manage.py
```

---

## Основные маршруты

| Метод | Маршрут | Назначение |
| --- | --- | --- |
| `GET / POST` | `/analyze/` | Панель анализа и запуск новой задачи скрапинга |
| `WS` | `/ws/analyzer/` | Real-time канал обновлений файлов, статусов и уведомлений |
| `GET` | `/analyze/projects/<uuid>/files/<id>/` | Просмотр / потоковое скачивание файла (`Range` и `?download=1`) |
| `GET` | `/analyze/projects/<uuid>/zip/<type>/` | Скачивание ZIP-архива (`all`, `html`, `js`, `json`, `media`) |
| `POST` | `/analyze/projects/<uuid>/extract-links/` | Сбор всех ссылок сайта в `links.txt` |
| `POST` | `/analyze/projects/<uuid>/extract-media/` | Извлечение медиафайлов со страницы |
| `POST` | `/analyze/projects/<uuid>/capture-flow/` | Перехват сетевого потока (JSON / медиа / HLS) |
| `POST` | `/analyze/projects/<uuid>/analyze-js/` | Статический анализ JS-файлов проекта |
| `POST` | `/analyze/projects/<uuid>/files/<id>/beautify/` | Форматирование выбранного JS-файла |
| `POST` | `/analyze/projects/<uuid>/files/<id>/deobfuscate/` | Деобфускация выбранного JS-файла |
| `POST` | `/analyze/projects/<uuid>/files/<id>/ai-analyze/` | AI-анализ выбранного текстового файла через Gemini |
| `POST` | `/analyze/projects/<uuid>/delete/` | Удаление проекта и всех связанных файлов |

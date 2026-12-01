(function (global) {
    'use strict';

    const IMAGE_EXTS = new Set(['png', 'jpg', 'jpeg', 'gif', 'webp', 'svg', 'ico', 'bmp', 'avif']);
    const AUDIO_EXTS = new Set(['mp3', 'wav', 'ogg', 'aac', 'flac', 'm4a']);
    const VIDEO_EXTS = new Set(['mp4', 'webm', 'mov', 'mkv', 'ogv']);
    const JS_EXTS = new Set(['js', 'mjs', 'cjs']);
    const MAX_INLINE_TEXT_BYTES = 2 * 1024 * 1024; // 2 MB

    let noticeTimer = null;

    function showNotice(message, duration = 4500) {
        const notice = document.getElementById('globalNotice');
        if (!notice) return;
        notice.textContent = message;
        notice.classList.add('show');
        if (noticeTimer) {
            clearTimeout(noticeTimer);
        }
        noticeTimer = setTimeout(() => {
            notice.classList.remove('show');
            noticeTimer = null;
        }, duration);
    }

    global.showNotice = showNotice;

    function getExtension(filename) {
        if (!filename) return '';
        const idx = filename.lastIndexOf('.');
        return idx >= 0 ? filename.slice(idx + 1).toLowerCase() : '';
    }

    function isJsFile(fileMeta) {
        if (!fileMeta) return false;
        const ext = getExtension(fileMeta.name);
        return JS_EXTS.has(ext) || fileMeta.file_type === 'js';
    }

    function detectPreviewKind(fileMeta) {
        const ext = getExtension(fileMeta.name);
        if (IMAGE_EXTS.has(ext)) return 'image';
        if (AUDIO_EXTS.has(ext)) return 'audio';
        if (VIDEO_EXTS.has(ext)) return 'video';
        return 'text';
    }

    function detectHighlightLang(fileMeta) {
        const ext = getExtension(fileMeta.name);
        if (JS_EXTS.has(ext)) return 'javascript';
        if (ext === 'html' || ext === 'htm' || ext === 'xml' || ext === 'svg') return 'xml';
        if (ext === 'json') return 'json';
        if (ext === 'css') return 'css';
        if (ext === 'md' || ext === 'markdown') return 'markdown';
        if (ext === 'py') return 'python';
        if (fileMeta.file_type === 'js') return 'javascript';
        if (fileMeta.file_type === 'html') return 'xml';
        if (fileMeta.file_type === 'json') return 'json';
        return '';
    }

    function withVersion(url, version) {
        if (!version) return url;
        const sep = url.includes('?') ? '&' : '?';
        return `${url}${sep}_v=${encodeURIComponent(version)}`;
    }

    function truncateText(value, maxLen = 75) {
        if (!value || value.length <= maxLen) return value || '';
        return `${value.slice(0, maxLen - 1)}…`;
    }

    // Read CSRF token from DOM when CSRF_COOKIE_HTTPONLY is enabled
    function getCsrfToken(form) {
        const localInput = form ? form.querySelector('input[name="csrfmiddlewaretoken"]') : null;
        if (localInput && localInput.value) {
            return localInput.value;
        }
        const anyInput = document.querySelector('input[name="csrfmiddlewaretoken"]');
        return anyInput ? anyInput.value : '';
    }

    document.addEventListener('DOMContentLoaded', () => {
        const appEl = document.getElementById('analyzerApp');
        const fileListEl = document.getElementById('fileList');
        const projectSwitcherEl = document.getElementById('projectSwitcher');
        const deleteProjectFormEl = document.getElementById('deleteProjectForm');
        const additionalPromptEl = document.querySelector('textarea.additionally');
        const statusEl = document.getElementById('status');
        const codeEl = document.getElementById('fileMessage');
        const imgEl = document.getElementById('img');
        const audioEl = document.getElementById('audio');
        const videoEl = document.getElementById('video');

        if (!appEl || !fileListEl) {
            return;
        }

        let currentProjectId = appEl.dataset.projectId || '';
        let selectedFileId = null;
        let activeFetchController = null;
        const filesById = new Map();

        // Hydrate initial files rendered by Django (SSR)
        Array.from(fileListEl.options).forEach((opt) => {
            if (!opt.value || opt.dataset.placeholder === 'true') return;
            filesById.set(String(opt.value), {
                id: String(opt.value),
                project_id: currentProjectId,
                name: opt.dataset.name || opt.textContent.trim(),
                file_type: opt.dataset.fileType || 'other',
                relative_path: opt.dataset.relativePath || '',
                file_size: Number(opt.dataset.size || 0),
                download_url: opt.dataset.downloadUrl || '',
                action_urls: {
                    beautify: opt.dataset.beautifyUrl || null,
                    deobfuscate: opt.dataset.deobfuscateUrl || null,
                    ai_analyze: opt.dataset.aiUrl || null,
                },
                version: null,
            });
        });

        function ensurePlaceholder() {
            const hasRealOptions = Array.from(fileListEl.options).some(
                (opt) => opt.dataset.placeholder !== 'true'
            );
            const existingPlaceholder = fileListEl.querySelector('option[data-placeholder="true"]');

            if (!hasRealOptions && !existingPlaceholder) {
                const placeholder = document.createElement('option');
                placeholder.value = '';
                placeholder.disabled = true;
                placeholder.dataset.placeholder = 'true';
                placeholder.textContent = 'Файлов пока нет';
                fileListEl.appendChild(placeholder);
            } else if (hasRealOptions && existingPlaceholder) {
                existingPlaceholder.remove();
            }
        }

        function formatProjectOptionLabel(project) {
            const statusText = project.status_display || project.status || '';
            const urlLabel = truncateText(project.target_url || '', 75);
            return statusText ? `${urlLabel} (${statusText})` : urlLabel;
        }

        function upsertProjectOption(project, { prepend = false } = {}) {
            if (!projectSwitcherEl || !project || !project.project_id) return;
            const pid = String(project.project_id);
            const placeholder = projectSwitcherEl.querySelector('option[data-placeholder="true"]');
            if (placeholder) {
                placeholder.remove();
            }

            let opt = Array.from(projectSwitcherEl.options).find(
                (o) => o.dataset.placeholder !== 'true' && o.value === pid
            );
            if (!opt) {
                opt = document.createElement('option');
                opt.value = pid;
                if (prepend && projectSwitcherEl.firstChild) {
                    projectSwitcherEl.insertBefore(opt, projectSwitcherEl.firstChild);
                } else {
                    projectSwitcherEl.appendChild(opt);
                }
            }
            opt.textContent = formatProjectOptionLabel(project);
            opt.dataset.targetUrl = project.target_url || '';
            opt.dataset.status = project.status || '';
            if (project.action_urls && project.action_urls.delete_project) {
                opt.dataset.deleteUrl = project.action_urls.delete_project;
            }
        }

        function removeProjectOption(projectId) {
            if (!projectSwitcherEl) return;
            const pid = String(projectId);
            const opt = Array.from(projectSwitcherEl.options).find(
                (o) => o.dataset.placeholder !== 'true' && o.value === pid
            );
            if (opt) {
                opt.remove();
            }
            const hasReal = Array.from(projectSwitcherEl.options).some(
                (o) => o.dataset.placeholder !== 'true'
            );
            if (!hasReal && !projectSwitcherEl.querySelector('option[data-placeholder="true"]')) {
                const ph = document.createElement('option');
                ph.value = '';
                ph.disabled = true;
                ph.selected = true;
                ph.dataset.placeholder = 'true';
                ph.textContent = 'Проектов пока нет';
                projectSwitcherEl.appendChild(ph);
            }
        }

        function syncProjectsList(projects, activeProjectId) {
            if (!projectSwitcherEl || !Array.isArray(projects)) return;
            Array.from(projectSwitcherEl.options).forEach((o) => o.remove());
            if (projects.length === 0) {
                removeProjectOption('');
                return;
            }
            projects.forEach((p) => upsertProjectOption(p));
            if (activeProjectId) {
                projectSwitcherEl.value = String(activeProjectId);
            }
        }

        function setOptionMetadata(option, file) {
            option.value = String(file.id);
            option.textContent = file.name;
            option.dataset.name = file.name;
            option.dataset.fileType = file.file_type || 'other';
            option.dataset.relativePath = file.relative_path || '';
            option.dataset.size = String(file.file_size || 0);
            option.dataset.downloadUrl = file.download_url || '';
            if (file.action_urls) {
                if (file.action_urls.beautify) {
                    option.dataset.beautifyUrl = file.action_urls.beautify;
                }
                if (file.action_urls.deobfuscate) {
                    option.dataset.deobfuscateUrl = file.action_urls.deobfuscate;
                }
                if (file.action_urls.ai_analyze) {
                    option.dataset.aiUrl = file.action_urls.ai_analyze;
                }
            }
        }

        function upsertFileOption(file) {
            const idStr = String(file.id);
            const normalized = {
                ...file,
                id: idStr,
                action_urls: file.action_urls || {},
            };
            filesById.set(idStr, normalized);

            const placeholder = fileListEl.querySelector('option[data-placeholder="true"]');
            if (placeholder) {
                placeholder.remove();
            }

            let option = Array.from(fileListEl.options).find(
                (opt) => opt.dataset.placeholder !== 'true' && opt.value === idStr
            );
            if (!option) {
                option = document.createElement('option');
                setOptionMetadata(option, normalized);
                fileListEl.appendChild(option);
            } else {
                setOptionMetadata(option, normalized);
            }
        }

        function removeFileOption(fileId) {
            const idStr = String(fileId);
            filesById.delete(idStr);
            const option = Array.from(fileListEl.options).find(
                (opt) => opt.dataset.placeholder !== 'true' && opt.value === idStr
            );
            if (option) {
                option.remove();
            }
            ensurePlaceholder();
        }

        function updateZipForms(zipUrls) {
            const forms = document.querySelectorAll('form[data-zip-type]');
            forms.forEach((form) => {
                const zipType = form.dataset.zipType;
                if (zipUrls && zipUrls[zipType]) {
                    form.setAttribute('action', zipUrls[zipType]);
                } else {
                    form.setAttribute('action', '#');
                }
            });
        }

        function updateProjectActionForms(actionUrls) {
            const forms = document.querySelectorAll('form[data-project-action]');
            forms.forEach((form) => {
                const actionKey = form.dataset.projectAction;
                if (actionUrls && actionUrls[actionKey]) {
                    form.setAttribute('action', actionUrls[actionKey]);
                } else if (!currentProjectId) {
                    form.setAttribute('action', '#');
                }
            });
            if (deleteProjectFormEl) {
                const delUrl = actionUrls && actionUrls.delete_project ? actionUrls.delete_project : '#';
                deleteProjectFormEl.setAttribute('action', delUrl);
            }
        }

        function hideAllViewers() {
            [codeEl, imgEl, audioEl, videoEl].forEach((el) => {
                if (!el) return;
                el.style.display = 'none';
                if (el !== codeEl) {
                    el.removeAttribute('src');
                    if (typeof el.load === 'function') {
                        el.load();
                    }
                }
            });
        }

        function showTextInViewer(text, lang = '') {
            hideAllViewers();
            if (!codeEl) return;
            codeEl.removeAttribute('data-highlighted');
            codeEl.className = lang ? `language-${lang}` : '';
            codeEl.textContent = text;
            codeEl.style.display = 'block';
            if (lang && global.hljs && typeof global.hljs.highlightElement === 'function') {
                try {
                    global.hljs.highlightElement(codeEl);
                } catch (err) {
                    console.warn('[UI] highlight.js error:', err);
                }
            }
        }

        async function postAction(url, form, fallbackSuccessMsg, bodyParams = null) {
            const csrfToken = getCsrfToken(form);
            if (!csrfToken) {
                showNotice('Не найден CSRF-токен. Обновите страницу.', 4000);
                return null;
            }

            const submitBtn = form ? form.querySelector('button[type="submit"], input[type="submit"]') : null;
            if (submitBtn) {
                submitBtn.disabled = true;
            }

            const headers = {
                'X-CSRFToken': csrfToken,
                'X-Requested-With': 'XMLHttpRequest',
            };
            let fetchBody = undefined;
            if (bodyParams) {
                headers['Content-Type'] = 'application/x-www-form-urlencoded; charset=UTF-8';
                fetchBody = new URLSearchParams(bodyParams).toString();
            }

            try {
                const resp = await fetch(url, {
                    method: 'POST',
                    credentials: 'same-origin',
                    headers,
                    body: fetchBody,
                });
                let data = null;
                try {
                    data = await resp.json();
                } catch (_) {
                    data = null;
                }

                if (!resp.ok) {
                    const errMsg = (data && (data.error || data.message)) || `Ошибка запроса (HTTP ${resp.status}).`;
                    showNotice(errMsg, 5000);
                    return null;
                }

                const okMsg = (data && data.message) || fallbackSuccessMsg || 'Задача поставлена в очередь.';
                showNotice(okMsg, 3500);
                return data || { status: 'ok' };
            } catch (err) {
                console.error('[UI] Action request failed:', err);
                showNotice('Ошибка соединения с сервером.', 4000);
                return null;
            } finally {
                if (submitBtn) {
                    submitBtn.disabled = false;
                }
            }
        }

        async function loadFilePreview(fileMeta, { bustCache = false } = {}) {
            if (!fileMeta || !fileMeta.download_url) {
                showTextInViewer('Файл недоступен для просмотра.');
                return;
            }

            if (activeFetchController) {
                activeFetchController.abort();
                activeFetchController = null;
            }

            const targetUrl = bustCache
                ? withVersion(fileMeta.download_url, fileMeta.version || Date.now())
                : fileMeta.download_url;

            const kind = detectPreviewKind(fileMeta);
            if (kind === 'image' && imgEl) {
                hideAllViewers();
                imgEl.src = targetUrl;
                imgEl.style.display = 'block';
                return;
            }
            if (kind === 'audio' && audioEl) {
                hideAllViewers();
                audioEl.src = targetUrl;
                audioEl.style.display = 'block';
                return;
            }
            if (kind === 'video' && videoEl) {
                hideAllViewers();
                videoEl.src = targetUrl;
                videoEl.style.display = 'block';
                return;
            }

            if (fileMeta.file_size && fileMeta.file_size > MAX_INLINE_TEXT_BYTES) {
                showTextInViewer(
                    `Файл "${fileMeta.name}" слишком большой для предпросмотра (${(fileMeta.file_size / (1024 * 1024)).toFixed(2)} МБ).\n` +
                    `Скачайте его напрямую: ${fileMeta.download_url}?download=1`
                );
                return;
            }

            showTextInViewer('Загрузка содержимого...');
            activeFetchController = new AbortController();
            try {
                const resp = await fetch(targetUrl, {
                    credentials: 'same-origin',
                    signal: activeFetchController.signal,
                    cache: bustCache ? 'no-store' : 'default',
                });
                if (!resp.ok) {
                    if (resp.status === 404) {
                        showTextInViewer(`Файл "${fileMeta.name}" не найден на диске (404).`);
                    } else {
                        showTextInViewer(`Ошибка загрузки файла (HTTP ${resp.status}).`);
                    }
                    return;
                }
                const contentType = (resp.headers.get('content-type') || '').toLowerCase();
                if (contentType.startsWith('image/') && imgEl) {
                    hideAllViewers();
                    imgEl.src = targetUrl;
                    imgEl.style.display = 'block';
                    return;
                }
                if (contentType.startsWith('audio/') && audioEl) {
                    hideAllViewers();
                    audioEl.src = targetUrl;
                    audioEl.style.display = 'block';
                    return;
                }
                if (contentType.startsWith('video/') && videoEl) {
                    hideAllViewers();
                    videoEl.src = targetUrl;
                    videoEl.style.display = 'block';
                    return;
                }
                const text = await resp.text();
                showTextInViewer(text, detectHighlightLang(fileMeta));
            } catch (err) {
                if (err.name === 'AbortError') return;
                console.error('[UI] Failed to fetch file preview:', err);
                showTextInViewer('Ошибка соединения при загрузке файла.');
            } finally {
                activeFetchController = null;
            }
        }

        function updateUrlQueryProject(projectId) {
            if (!global.history || typeof global.history.replaceState !== 'function') return;
            const url = new URL(global.location.href);
            if (projectId) {
                url.searchParams.set('project', projectId);
            } else {
                url.searchParams.delete('project');
            }
            global.history.replaceState({}, '', url.toString());
        }

        function setActiveProject(project) {
            if (!project) {
                currentProjectId = '';
                appEl.dataset.projectId = '';
                if (statusEl) statusEl.textContent = '';
                updateZipForms(null);
                updateProjectActionForms(null);
                updateUrlQueryProject('');
                return;
            }
            currentProjectId = String(project.project_id);
            appEl.dataset.projectId = currentProjectId;
            if (statusEl) {
                statusEl.textContent = project.status_display || project.status || '';
            }
            if (project.zip_urls) {
                updateZipForms(project.zip_urls);
            }
            if (project.action_urls) {
                updateProjectActionForms(project.action_urls);
            }
            upsertProjectOption(project);
            if (projectSwitcherEl) {
                projectSwitcherEl.value = currentProjectId;
            }
            updateUrlQueryProject(currentProjectId);
        }

        function applySnapshot(data) {
            const prevSelectedId = selectedFileId;
            const prevProjectId = currentProjectId;

            if (Array.isArray(data.projects)) {
                const activePid = data.project ? data.project.project_id : null;
                syncProjectsList(data.projects, activePid);
            }

            setActiveProject(data.project);

            const incomingFiles = Array.isArray(data.files) ? data.files : [];
            const incomingIds = new Set(incomingFiles.map((f) => String(f.id)));

            // Remove options no longer present
            Array.from(fileListEl.options).forEach((opt) => {
                if (opt.dataset.placeholder === 'true') return;
                if (!incomingIds.has(opt.value)) {
                    filesById.delete(opt.value);
                    opt.remove();
                }
            });

            // Upsert incoming files in server order while preserving selection
            incomingFiles.forEach((file) => upsertFileOption(file));
            ensurePlaceholder();

            if (prevSelectedId && prevProjectId === currentProjectId && incomingIds.has(prevSelectedId)) {
                fileListEl.value = prevSelectedId;
            } else if (!data.project || prevProjectId !== currentProjectId || (prevSelectedId && !incomingIds.has(prevSelectedId))) {
                selectedFileId = null;
                global.selectedFile = null;
                showTextInViewer('Выберите файл из списка...');
            }
        }

        // File selection handler
        fileListEl.addEventListener('change', (event) => {
            const value = event.target.value;
            if (!value) {
                selectedFileId = null;
                global.selectedFile = null;
                return;
            }
            selectedFileId = String(value);
            const fileMeta = filesById.get(selectedFileId);
            global.selectedFile = fileMeta ? fileMeta.name : null;
            if (fileMeta) {
                loadFilePreview(fileMeta);
            }
        });

        // Carousel controls
        const carousel = document.getElementById('Carousel');
        const prevBtn = document.getElementById('leftBtn');
        const nextBtn = document.getElementById('rightBtn');
        if (carousel && prevBtn && nextBtn) {
            let currentIndex = 0;
            const maxItemsToShow = 6;
            const forms = carousel.querySelectorAll('form');

            function getItemsToShow() {
                const style = global.getComputedStyle(carousel);
                const padLeft = parseFloat(style.paddingLeft) || 0;
                const padRight = parseFloat(style.paddingRight) || 0;
                const gap = parseFloat(style.columnGap || style.gap) || 10;
                const available = carousel.clientWidth - padLeft - padRight;
                if (available <= 0) return maxItemsToShow;
                const itemWidth = 48;
                const fitting = Math.floor((available + gap) / (itemWidth + gap));
                return Math.max(1, Math.min(maxItemsToShow, fitting));
            }

            function updateCarousel() {
                const itemsToShow = getItemsToShow();
                if (currentIndex < 0) currentIndex = 0;
                const maxIndex = Math.max(0, forms.length - itemsToShow);
                if (currentIndex > maxIndex) currentIndex = maxIndex;

                forms.forEach((form, idx) => {
                    form.style.display = idx >= currentIndex && idx < currentIndex + itemsToShow ? 'flex' : 'none';
                });
            }

            function adjustTooltipPosition(btn) {
                const tipWidth = parseFloat(global.getComputedStyle(btn, '::before').width);
                if (!tipWidth || Number.isNaN(tipWidth)) {
                    btn.style.setProperty('--tooltip-shift', '0px');
                    return;
                }
                const rect = btn.getBoundingClientRect();
                const centerX = rect.left + rect.width / 2;
                const margin = 8;
                let shift = 0;
                if (centerX - tipWidth / 2 < margin) {
                    shift = margin - (centerX - tipWidth / 2);
                } else if (centerX + tipWidth / 2 > global.innerWidth - margin) {
                    shift = (global.innerWidth - margin) - (centerX + tipWidth / 2);
                }
                const maxShift = Math.max(0, tipWidth / 2 - 14);
                shift = Math.max(-maxShift, Math.min(maxShift, shift));
                btn.style.setProperty('--tooltip-shift', `${Math.round(shift)}px`);
            }

            carousel.querySelectorAll('button[data-tooltip]').forEach((btn) => {
                btn.addEventListener('mouseenter', () => adjustTooltipPosition(btn));
                btn.addEventListener('focus', () => adjustTooltipPosition(btn));
            });

            prevBtn.addEventListener('click', () => {
                currentIndex -= 1;
                updateCarousel();
            });
            nextBtn.addEventListener('click', () => {
                currentIndex += 1;
                updateCarousel();
            });
            global.addEventListener('resize', updateCarousel);
            updateCarousel();
        }

        // Copy code button
        const copyBtn = document.getElementById('copyCode');
        if (copyBtn && codeEl) {
            copyBtn.addEventListener('click', () => {
                const code = codeEl.textContent || '';
                if (!code.trim()) {
                    showNotice('Нечего копировать.', 2500);
                    return;
                }
                if (navigator.clipboard && navigator.clipboard.writeText) {
                    navigator.clipboard
                        .writeText(code)
                        .then(() => showNotice('Код скопирован в буфер обмена.', 2500))
                        .catch(() => showNotice('Не удалось скопировать код.', 3000));
                }
            });
        }

        // Archive download forms guard (prevent navigating to "#" if no project yet)
        document.querySelectorAll('form[data-zip-type]').forEach((form) => {
            form.addEventListener('submit', (event) => {
                const action = form.getAttribute('action');
                if (!currentProjectId || !action || action === '#') {
                    event.preventDefault();
                    showNotice('Сначала создайте проект анализа, чтобы скачать архив.', 3500);
                }
            });
        });

        // Background project actions: extract_links, extract_media, capture_flow, analyze_js
        const PROJECT_ACTION_MESSAGES = {
            extract_links: 'Задача сбора ссылок отправлена в очередь.',
            extract_media: 'Задача извлечения медиа отправлена в очередь.',
            capture_flow: 'Задача перехвата потока отправлена в очередь.',
            analyze_js: 'Статический поиск API в JS отправлен в очередь.',
        };

        document.querySelectorAll('form[data-project-action]').forEach((form) => {
            form.addEventListener('submit', (event) => {
                event.preventDefault();
                if (!currentProjectId) {
                    showNotice('Сначала создайте проект анализа.', 3500);
                    return;
                }
                const actionUrl = form.getAttribute('action');
                if (!actionUrl || actionUrl === '#') {
                    showNotice('Маршрут для этого действия ещё не подключён в urls.py.', 4000);
                    return;
                }
                const actionKey = form.dataset.projectAction;
                postAction(actionUrl, form, PROJECT_ACTION_MESSAGES[actionKey]);
            });
        });

        // JS code actions: beautify & deobfuscate (webcrack)
        function bindFileCodeAction(formId, actionKey, queuedMessage) {
            const form = document.getElementById(formId);
            if (!form) return;

            form.addEventListener('submit', (event) => {
                event.preventDefault();
                if (!currentProjectId) {
                    showNotice('Сначала создайте проект анализа.', 3500);
                    return;
                }
                if (!selectedFileId) {
                    showNotice('Выберите JS-файл из списка.', 3000);
                    return;
                }
                const fileMeta = filesById.get(selectedFileId);
                if (!isJsFile(fileMeta)) {
                    showNotice('Эта операция доступна только для JavaScript-файлов (.js).', 3500);
                    return;
                }

                let actionUrl = fileMeta && fileMeta.action_urls ? fileMeta.action_urls[actionKey] : null;
                if (!actionUrl && form.dataset.urlTemplate) {
                    actionUrl = form.dataset.urlTemplate
                        .replace('__PROJECT_ID__', encodeURIComponent(currentProjectId))
                        .replace('__FILE_ID__', encodeURIComponent(selectedFileId));
                }
                if (!actionUrl) {
                    const fallbackAction = form.getAttribute('action');
                    if (fallbackAction && fallbackAction !== '#') {
                        actionUrl = fallbackAction;
                    }
                }
                if (!actionUrl) {
                    showNotice('Маршрут обработки JS ещё не подключён в urls.py.', 4000);
                    return;
                }

                postAction(actionUrl, form, queuedMessage(fileMeta.name));
            });
        }

        bindFileCodeAction(
            'reverse_minification',
            'beautify',
            (name) => `Файл "${name}" отправлен на форматирование.`
        );
        bindFileCodeAction(
            'reverse_obfuscated',
            'deobfuscate',
            (name) => `Файл "${name}" отправлен на деобфускацию (webcrack).`
        );

        // Gemini AI file analysis action
        const aiForm = document.getElementById('AIgenerate');
        if (aiForm) {
            aiForm.addEventListener('submit', (event) => {
                event.preventDefault();
                if (!currentProjectId) {
                    showNotice('Сначала создайте проект анализа.', 3500);
                    return;
                }
                if (!selectedFileId) {
                    showNotice('Выберите текстовый файл из списка для AI-анализа.', 3000);
                    return;
                }
                const fileMeta = filesById.get(selectedFileId);
                if (!fileMeta) {
                    showNotice('Выбранный файл не найден.', 3000);
                    return;
                }
                if (fileMeta.file_type === 'media' || detectPreviewKind(fileMeta) !== 'text') {
                    showNotice('AI-анализ кода доступен только для текстовых файлов (HTML, JS, JSON, TXT).', 4000);
                    return;
                }
                const aiUrl = fileMeta.action_urls && fileMeta.action_urls.ai_analyze;
                if (!aiUrl) {
                    showNotice('Маршрут AI-анализа недоступен. Обновите страницу.', 4000);
                    return;
                }
                const promptAddition = additionalPromptEl ? additionalPromptEl.value.trim() : '';
                postAction(
                    aiUrl,
                    aiForm,
                    `AI-анализ файла "${fileMeta.name}" поставлен в очередь.`,
                    { additionally: promptAddition }
                );
            });
        }

        // WebSocket client replacing Socket.IO and polling
        const baseWsPath = appEl.dataset.wsPath || '/ws/analyzer/';
        const initialWsPath = currentProjectId
            ? `${baseWsPath}${baseWsPath.includes('?') ? '&' : '?'}project=${encodeURIComponent(currentProjectId)}`
            : baseWsPath;
        const wsClient = new global.AnalyzerWebSocketClient(initialWsPath);
        global.analyzerWsClient = wsClient;

        // Project history switcher
        if (projectSwitcherEl) {
            projectSwitcherEl.addEventListener('change', (event) => {
                const targetProjectId = event.target.value;
                if (!targetProjectId || targetProjectId === currentProjectId) return;
                if (wsClient.requestSync(targetProjectId)) {
                    showNotice('Переключение проекта...', 2000);
                } else {
                    global.location.href = `?project=${encodeURIComponent(targetProjectId)}`;
                }
            });
        }

        // Delete active project
        if (deleteProjectFormEl) {
            deleteProjectFormEl.addEventListener('submit', async (event) => {
                event.preventDefault();
                if (!currentProjectId) {
                    showNotice('Нет выбранного проекта для удаления.', 3000);
                    return;
                }
                let deleteUrl = deleteProjectFormEl.getAttribute('action');
                if ((!deleteUrl || deleteUrl === '#') && projectSwitcherEl) {
                    const selectedOpt = projectSwitcherEl.selectedOptions[0];
                    if (selectedOpt && selectedOpt.dataset.deleteUrl) {
                        deleteUrl = selectedOpt.dataset.deleteUrl;
                    }
                }
                if (!deleteUrl || deleteUrl === '#') {
                    showNotice('Маршрут удаления проекта недоступен.', 3500);
                    return;
                }
                if (!global.confirm('Удалить текущий проект анализа и все скачанные файлы?')) {
                    return;
                }
                const deletedId = currentProjectId;
                const result = await postAction(deleteUrl, deleteProjectFormEl, 'Проект удалён.');
                if (result) {
                    removeProjectOption(deletedId);
                    if (!wsClient.requestSync(null)) {
                        global.location.href = '/analyze/';
                    }
                }
            });
        }

        // Manual WebSocket sync buttons
        const syncTargets = Array.from(document.querySelectorAll('form[data-ws-sync]'));
        const flowForm = document.getElementById('flow_view');
        if (flowForm && !flowForm.dataset.projectAction && !syncTargets.includes(flowForm)) {
            syncTargets.push(flowForm);
        }
        syncTargets.forEach((form) => {
            form.addEventListener('submit', (event) => {
                event.preventDefault();
                if (wsClient.requestSync(currentProjectId || null)) {
                    showNotice('Синхронизация списка файлов...', 2000);
                } else {
                    showNotice('Нет активного WebSocket-соединения.', 3000);
                }
            });
        });

        wsClient.on('files_snapshot', (data) => {
            applySnapshot(data);
        });

        wsClient.on('file_created', (data) => {
            const file = data.file;
            if (!file) return;
            if (!currentProjectId) {
                currentProjectId = String(file.project_id);
                appEl.dataset.projectId = currentProjectId;
            }
            if (String(file.project_id) !== currentProjectId) return;

            upsertFileOption(file);
            showNotice(`Добавлен файл: ${file.name}`, 3000);
        });

        wsClient.on('file_updated', (data) => {
            const file = data.file;
            if (!file) return;
            if (!currentProjectId) {
                currentProjectId = String(file.project_id);
                appEl.dataset.projectId = currentProjectId;
            }
            if (String(file.project_id) !== currentProjectId) return;

            upsertFileOption(file);
            if (selectedFileId && String(file.id) === selectedFileId) {
                loadFilePreview(filesById.get(selectedFileId), { bustCache: true });
                showNotice(`Файл обновлён: ${file.name}`, 3000);
            }
        });

        wsClient.on('file_deleted', (data) => {
            const file = data.file;
            if (!file) return;
            if (String(file.project_id) !== currentProjectId) return;

            const deletedId = String(file.id);
            removeFileOption(deletedId);

            if (selectedFileId === deletedId) {
                selectedFileId = null;
                global.selectedFile = null;
                showTextInViewer(`Файл "${file.name}" был удалён.`);
            }
            showNotice(`Удалён файл: ${file.name}`, 3000);
        });

        wsClient.on('analysis_created', (data) => {
            const project = data.project;
            if (!project) return;
            upsertProjectOption(project, { prepend: true });
            setActiveProject(project);
            // Reset file list for the newly created project
            Array.from(fileListEl.options).forEach((opt) => opt.remove());
            filesById.clear();
            selectedFileId = null;
            global.selectedFile = null;
            ensurePlaceholder();
            showTextInViewer('Выберите файл из списка...');
            showNotice(`Новый проект: ${project.target_url}`, 3500);
        });

        wsClient.on('analysis_updated', (data) => {
            const project = data.project;
            if (!project) return;
            upsertProjectOption(project);
            if (!currentProjectId || String(project.project_id) === currentProjectId) {
                setActiveProject(project);
                if (project.status === 'failed' && project.error_message) {
                    showNotice(`Ошибка анализа: ${project.error_message}`, 6000);
                } else if (project.status === 'completed') {
                    showNotice('Анализ завершён.', 3500);
                }
            }
        });

        wsClient.on('analysis_deleted', (data) => {
            if (data && data.project_id) {
                removeProjectOption(data.project_id);
            }
            if (String(data.project_id) === currentProjectId) {
                wsClient.requestSync(null);
                showNotice('Текущий проект удалён.', 3500);
            }
        });

        wsClient.on('ai_analysis_completed', (data) => {
            if (!data || String(data.project_id) !== currentProjectId) return;
            if (data.report_file_id) {
                const repId = String(data.report_file_id);
                if (filesById.has(repId)) {
                    selectedFileId = repId;
                    fileListEl.value = repId;
                    const meta = filesById.get(repId);
                    global.selectedFile = meta ? meta.name : null;
                }
            }
            if (data.response_text) {
                showTextInViewer(data.response_text, 'markdown');
            }
        });

        wsClient.on('task_notice', (data) => {
            if (!data || !data.message) return;
            if (data.project_id && currentProjectId && String(data.project_id) !== currentProjectId) {
                return;
            }
            const duration = data.level === 'error' ? 6000 : 4000;
            showNotice(data.message, duration);
        });

        wsClient.connect();
    });
})(window);

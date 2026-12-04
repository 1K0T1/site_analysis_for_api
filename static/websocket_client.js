(function (global) {
    'use strict';

    class AnalyzerWebSocketClient {
        constructor(wsPath = '/ws/analyzer/') {
            this.wsPath = wsPath;
            this.socket = null;
            this.listeners = new Map();
            this.reconnectAttempts = 0;
            this.maxReconnectDelayMs = 15000;
            this.reconnectTimer = null;
            this.shouldReconnect = true;
        }

        buildUrl() {
            const protocol = global.location.protocol === 'https:' ? 'wss:' : 'ws:';
            const normalizedPath = this.wsPath.startsWith('/') ? this.wsPath : `/${this.wsPath}`;
            return `${protocol}//${global.location.host}${normalizedPath}`;
        }

        on(eventName, handler) {
            if (!this.listeners.has(eventName)) {
                this.listeners.set(eventName, new Set());
            }
            this.listeners.get(eventName).add(handler);
            return () => this.off(eventName, handler);
        }

        off(eventName, handler) {
            const set = this.listeners.get(eventName);
            if (set) {
                set.delete(handler);
            }
        }

        emit(eventName, payload) {
            const handlers = this.listeners.get(eventName);
            if (handlers) {
                handlers.forEach((fn) => {
                    try {
                        fn(payload);
                    } catch (err) {
                        console.error(`[WS] Handler error for "${eventName}":`, err);
                    }
                });
            }
            if (eventName !== '*') {
                const wildcard = this.listeners.get('*');
                if (wildcard) {
                    wildcard.forEach((fn) => {
                        try {
                            fn(eventName, payload);
                        } catch (err) {
                            console.error('[WS] Wildcard handler error:', err);
                        }
                    });
                }
            }
        }

        connect() {
            if (this.socket && (this.socket.readyState === WebSocket.OPEN || this.socket.readyState === WebSocket.CONNECTING)) {
                return;
            }
            this.shouldReconnect = true;
            if (this.reconnectTimer) {
                clearTimeout(this.reconnectTimer);
                this.reconnectTimer = null;
            }

            const url = this.buildUrl();
            const ws = new WebSocket(url);
            this.socket = ws;

            ws.addEventListener('open', () => {
                this.reconnectAttempts = 0;
                this.emit('open', { url });
            });

            ws.addEventListener('message', (event) => {
                let data;
                try {
                    data = JSON.parse(event.data);
                } catch (err) {
                    console.warn('[WS] Invalid JSON payload:', err);
                    return;
                }
                if (data && typeof data.event === 'string') {
                    this.emit(data.event, data);
                }
            });

            ws.addEventListener('error', (err) => {
                this.emit('error', err);
            });

            ws.addEventListener('close', (event) => {
                this.emit('close', event);
                // Do not reconnect if explicitly rejected for auth
                if (event.code === 4001 || event.code === 4003 || !this.shouldReconnect) {
                    return;
                }
                const delay = Math.min(1000 * Math.pow(2, this.reconnectAttempts), this.maxReconnectDelayMs);
                this.reconnectAttempts += 1;
                this.reconnectTimer = setTimeout(() => this.connect(), delay);
            });
        }

        disconnect() {
            this.shouldReconnect = false;
            if (this.reconnectTimer) {
                clearTimeout(this.reconnectTimer);
                this.reconnectTimer = null;
            }
            if (this.socket) {
                this.socket.close();
                this.socket = null;
            }
        }

        send(payload) {
            if (!this.socket || this.socket.readyState !== WebSocket.OPEN) {
                return false;
            }
            this.socket.send(JSON.stringify(payload));
            return true;
        }

        requestSync(projectId = null) {
            const payload = { action: 'sync' };
            if (projectId) {
                payload.project_id = projectId;
            }
            return this.send(payload);
        }
    }

    global.AnalyzerWebSocketClient = AnalyzerWebSocketClient;
})(window);

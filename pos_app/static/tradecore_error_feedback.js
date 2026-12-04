(function () {
    'use strict';

    if (window.__tradeCoreErrorFeedbackInstalled) return;
    window.__tradeCoreErrorFeedbackInstalled = true;

    const cooldownMs = 1500;
    let lastPlayedAt = 0;
    let lastActionToneAt = 0;
    let audioContext = null;
    let audioUnlocked = false;
    const recentKeys = new Map();

    function syncSoundToggle() {
        const toggle = document.getElementById('tradecoreSoundEnabled');
        if (!toggle) return;
        try { toggle.checked = localStorage.getItem('tradecore_sound_enabled') !== 'false'; }
        catch (_) { toggle.checked = true; }
        toggle.addEventListener('change', () => {
            try { localStorage.setItem('tradecore_sound_enabled', String(toggle.checked)); } catch (_) {}
        });
    }

    function soundEnabled() {
        try { return localStorage.getItem('tradecore_sound_enabled') !== 'false'; }
        catch (_) { return true; }
    }

    function unlockAudio() {
        try {
            const AudioContextClass = window.AudioContext || window.webkitAudioContext;
            if (!AudioContextClass) return;
            if (!audioContext) audioContext = new AudioContextClass();
            if (audioContext.state === 'suspended') audioContext.resume().catch(() => {});
            audioUnlocked = true;
        } catch (_) { /* Audio is optional when the browser blocks it. */ }
    }

    function playTone() {
        if (!soundEnabled()) return;
        try {
            const AudioContextClass = window.AudioContext || window.webkitAudioContext;
            if (!AudioContextClass) return;
            if (!audioContext) audioContext = new AudioContextClass();
            const play = () => {
                const now = audioContext.currentTime;
                [520, 390].forEach((frequency, index) => {
                    const start = now + index * 0.12;
                    const oscillator = audioContext.createOscillator();
                    const gain = audioContext.createGain();
                    oscillator.type = 'triangle';
                    oscillator.frequency.setValueAtTime(frequency, start);
                    gain.gain.setValueAtTime(0.0001, start);
                    gain.gain.exponentialRampToValueAtTime(0.09, start + 0.012);
                    gain.gain.exponentialRampToValueAtTime(0.0001, start + 0.11);
                    oscillator.connect(gain);
                    gain.connect(audioContext.destination);
                    oscillator.start(start);
                    oscillator.stop(start + 0.13);
                });
            };
            if (audioContext.state === 'suspended') {
                if (audioUnlocked) audioContext.resume().then(play).catch(() => {});
                return;
            }
            play();
        } catch (_) { /* Never interrupt the failed action because audio failed. */ }
    }

    function playActionTone() {
        if (!soundEnabled()) return;
        const nowMs = Date.now();
        if (nowMs - lastActionToneAt < 90) return;
        lastActionToneAt = nowMs;
        try {
            const AudioContextClass = window.AudioContext || window.webkitAudioContext;
            if (!AudioContextClass) return;
            if (!audioContext) audioContext = new AudioContextClass();
            const play = () => {
                const now = audioContext.currentTime;
                const oscillator = audioContext.createOscillator();
                const gain = audioContext.createGain();
                oscillator.type = 'sine';
                oscillator.frequency.setValueAtTime(740, now);
                gain.gain.setValueAtTime(0.0001, now);
                gain.gain.exponentialRampToValueAtTime(0.035, now + 0.008);
                gain.gain.exponentialRampToValueAtTime(0.0001, now + 0.065);
                oscillator.connect(gain);
                gain.connect(audioContext.destination);
                oscillator.start(now);
                oscillator.stop(now + 0.07);
            };
            if (audioContext.state === 'suspended') {
                if (audioUnlocked) audioContext.resume().then(play).catch(() => {});
                return;
            }
            play();
        } catch (_) { /* Interface feedback must never interrupt an action. */ }
    }

    function play(reason) {
        const now = Date.now();
        const key = String(reason || 'error');
        const previous = recentKeys.get(key) || 0;
        if (now - previous < 7000 || now - lastPlayedAt < cooldownMs) return;
        recentKeys.set(key, now);
        lastPlayedAt = now;
        playTone();
    }

    window.TradeCoreErrorFeedback = { play };
    ['pointerdown', 'touchstart', 'keydown'].forEach((eventName) => {
        window.addEventListener(eventName, unlockAudio, { once: true, passive: true });
    });

    document.addEventListener('invalid', (event) => {
        if (event.target && event.target.form) play('form-validation');
    }, true);

    document.addEventListener('click', (event) => {
        if (!event.isTrusted || !(event.target instanceof Element)) return;
        const control = event.target.closest('button, a, [role="button"], [onclick], input[type="button"], input[type="submit"], summary');
        if (!control || control.disabled || control.getAttribute('aria-disabled') === 'true' || control.closest('[data-tradecore-no-action-sound]')) return;
        playActionTone();
    }, true);

    document.addEventListener('change', (event) => {
        if (!event.isTrusted || !(event.target instanceof Element)) return;
        if (event.target.matches('select, input[type="checkbox"], input[type="radio"], input[type="range"]')) playActionTone();
    }, true);

    document.addEventListener('submit', (event) => {
        if (event.isTrusted) playActionTone();
    }, true);

    const originalXhrOpen = window.XMLHttpRequest?.prototype?.open;
    const originalXhrSend = window.XMLHttpRequest?.prototype?.send;
    if (originalXhrOpen && originalXhrSend) {
        window.XMLHttpRequest.prototype.open = function (method, url, ...rest) {
            this.__tradeCoreRequestUrl = String(url || 'request');
            return originalXhrOpen.call(this, method, url, ...rest);
        };
        window.XMLHttpRequest.prototype.send = function (...args) {
            if (!this.__tradeCoreErrorListenerInstalled) {
                this.__tradeCoreErrorListenerInstalled = true;
                this.addEventListener('loadend', () => {
                    if (this.status >= 400) play(`xhr:${this.status}:${this.__tradeCoreRequestUrl || 'request'}`);
                });
                this.addEventListener('error', () => play(`xhr-network:${this.__tradeCoreRequestUrl || 'request'}`));
                this.addEventListener('timeout', () => play(`xhr-timeout:${this.__tradeCoreRequestUrl || 'request'}`));
            }
            return originalXhrSend.apply(this, args);
        };
    }

    const originalFetch = window.fetch;
    if (typeof originalFetch === 'function') {
        window.fetch = function (...args) {
            const requestUrl = typeof args[0] === 'string' ? args[0] : (args[0]?.url || 'request');
            return originalFetch.apply(this, args).then((response) => {
                if (!response.ok) play(`http:${response.status}:${requestUrl}`);
                return response;
            }).catch((error) => {
                if (error?.name !== 'AbortError') play(`network:${requestUrl}`);
                throw error;
            });
        };
    }

    window.addEventListener('error', (event) => {
        if (event.error) play('javascript-error');
    });
    window.addEventListener('unhandledrejection', (event) => {
        play(`unhandled:${event.reason?.name || 'promise'}`);
    });

    function looksLikeFailureToast(message) {
        return /\b(error|failed|failure|invalid|required|must|cannot|try again|haikukamilika|imeshindikana|haijapatikana|haipo|si sahihi|lazima|huna ruhusa|imezidi|imekataliwa|hakuna bidhaa)\b/i.test(String(message || ''));
    }

    if (typeof window.showToast === 'function' && !window.showToast.__tradeCoreWrapped) {
        const originalShowToast = window.showToast;
        const wrappedShowToast = function (...args) {
            const kind = String(args[1] || '').toLowerCase();
            if (kind === 'error' || (kind !== 'success' && looksLikeFailureToast(args[0]))) play(`toast:${String(args[0] || '').slice(0, 100)}`);
            return originalShowToast.apply(this, args);
        };
        wrappedShowToast.__tradeCoreWrapped = true;
        window.showToast = wrappedShowToast;
    }

    function isErrorAlert(element) {
        if (!(element instanceof Element)) return false;
        const classes = [...element.classList].join(' ').toLowerCase();
        const level = (element.getAttribute('data-message-level') || element.dataset?.level || '').toLowerCase();
        return level === 'error' || level === 'danger'
            || element.dataset?.toastType === 'error'
            || /(^|\s)(error|danger|alert-danger|message-error)(\s|$)/.test(classes)
            || (element.getAttribute('role') === 'alert' && /error|failed|invalid|imeshindikana|kosa|si sahihi/i.test(element.textContent || ''));
    }

    function scanErrorAlerts(node) {
        if (!(node instanceof Element)) return;
        if (isErrorAlert(node)) play('django-message');
        node.querySelectorAll?.('[role="alert"], [data-message-level], [data-toast-type="error"], .error, .danger, .alert-danger, .message-error')
            .forEach((element) => { if (isErrorAlert(element)) play('django-message'); });
    }

    function observeMessages() {
        document.querySelectorAll('[role="alert"], [data-message-level], [data-toast-type="error"], .error, .danger, .alert-danger, .message-error')
            .forEach((element) => { if (isErrorAlert(element)) play('django-message'); });
        if (!document.body || typeof MutationObserver !== 'function') return;
        const observer = new MutationObserver((records) => {
            records.forEach((record) => record.addedNodes.forEach(scanErrorAlerts));
        });
        observer.observe(document.body, { childList: true, subtree: true });
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', () => { syncSoundToggle(); observeMessages(); }, { once: true });
    } else {
        syncSoundToggle();
        observeMessages();
    }
})();

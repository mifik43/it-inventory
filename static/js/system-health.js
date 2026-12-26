(() => {
    'use strict';
    const root = document.getElementById('system-health');
    if (!root) return;
    const refresh = document.getElementById('health-refresh');
    const summary = document.getElementById('health-summary');
    const auto = document.getElementById('health-auto');
    const checkedAt = document.getElementById('health-time');
    const levels = new Set(['success', 'secondary', 'warning', 'danger']);
    const card = (index, item) => {
        const node = root.querySelector(`[data-health-card="${index}"]`);
        if (!node) return;
        const title = node.querySelector('[data-health-title]');
        const level = levels.has(item.level) ? item.level : 'secondary';
        title.className = `badge bg-${level} ${level === 'warning' ? 'text-dark' : ''} mb-2`;
        title.textContent = item.title;
        node.querySelector('[data-health-detail]').textContent = item.detail;
    };
    const showSummary = (warnings) => {
        summary.className = `alert alert-${warnings ? 'warning' : 'secondary'}`;
        summary.textContent = `${warnings ? 'Предупреждений: ' + warnings : 'Нет зарегистрированных предупреждений'}. Непроверенные сервисы не считаются исправными.`;
    };
    async function probeGateway() {
        if (location.protocol !== 'https:') return null;
        const ctl = new AbortController();
        const timer = setTimeout(() => ctl.abort(), 5000);
        try {
            // Fixed same-origin endpoint; no browser cookies, credentials,
            // forwarded query string, redirect or configurable destination.
            const response = await fetch('/guacamole/', {
                method: 'GET', mode: 'same-origin', credentials: 'omit',
                redirect: 'error', cache: 'no-store', signal: ctl.signal,
                referrerPolicy: 'no-referrer',
            });
            if (response.body) response.body.cancel().catch(() => {});
            if (!response.ok) return {level: 'danger', title: `HTTP ${response.status}`,
                detail: 'Страница шлюза вернула ошибку. Удалённые сеансы не проверялись.'};
            if (!(response.headers.get('content-type') || '').toLowerCase().includes('text/html')) {
                return {level: 'warning', title: 'Неожиданный HTTP-ответ', detail: 'По адресу шлюза не получена HTML-страница.'};
            }
            return {level: 'success', title: `HTTP ${response.status} · отвечает`,
                detail: 'Страница отвечает браузеру. Это не подтверждает работу guacd, ключа или удалённого сеанса.'};
        } catch {
            return {level: 'danger', title: 'Нет доступного HTTP-ответа', detail: 'Ошибка сети, перенаправление или превышение 5 секунд. Проверьте шлюз.'};
        } finally {
            clearTimeout(timer);
        }
    }
    let busy = false;
    let stopped = false;
    async function update() {
        if (busy || stopped) return;
        busy = true;
        refresh.disabled = true;
        const ctl = new AbortController();
        const timer = setTimeout(() => ctl.abort(), 15000);
        try {
            const response = await fetch(root.dataset.api, {
                mode: 'same-origin', credentials: 'same-origin', redirect: 'error', cache: 'no-store', signal: ctl.signal,
            });
            if (response.status === 401 || response.status === 403 || response.status === 404) {
                stopped = true;
                auto.checked = false;
                auto.disabled = true;
                root.querySelectorAll('[data-health-card]').forEach((node, i) => card(i, {level: 'secondary', title: 'Нет доступа', detail: 'Проверка остановлена.'}));
                throw new Error('denied');
            }
            if (!response.ok) throw new Error('unavailable');
            const data = await response.json();
            if (!Array.isArray(data.services) || data.services.length !== root.querySelectorAll('[data-health-card]').length) throw new Error('invalid');
            data.services.forEach((item, index) => card(index, item));
            checkedAt.textContent = data.checked_at;
            let warnings = data.warning_count;
            if (data.gateway_check === true) {
                const result = await probeGateway();
                if (result) {
                    card(4, result);
                    if (result.level === 'warning' || result.level === 'danger') warnings++;
                }
            }
            showSummary(warnings);
        } catch {
            summary.className = 'alert alert-danger';
            summary.textContent = stopped ? 'Доступ к мониторингу прекращён.' : 'Не удалось обновить состояние. Показаны предыдущие сведения, они могли устареть.';
        } finally {
            clearTimeout(timer);
            busy = false;
            refresh.disabled = stopped;
        }
    }
    refresh.addEventListener('click', update);
    // While the health screen is open, update at most once per minute.
    setInterval(() => { if (auto.checked && !document.hidden) update(); }, 60000);
    if (root.dataset.gatewayCheck === 'yes') update();
})();

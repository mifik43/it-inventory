'use strict';
(() => {
    const protocolInfo = {
        SSH: ['Проверенный ключ узла OpenSSH', 'Вставьте одну строку known_hosts, полученную у администратора. Без ключа Guacamole не проверяет подлинность узла, если проверка не настроена отдельно на шлюзе.'],
        RDP: ['SHA-256 отпечаток сертификата', 'Укажите проверенный отпечаток для самоподписанного сертификата. Проверка сертификатов не отключается.'],
        VNC: ['', ''],
    };
    for (const form of document.querySelectorAll('[data-remote-profile]')) {
        const selector = form.querySelector('[data-remote-kind]');
        const port = form.querySelector('[data-remote-port]');
        const hint = form.querySelector('[data-remote-port-hint]');
        const identity = form.querySelector('[data-remote-identity]');
        const identityValue = form.querySelector('[data-identity-value]');
        function update() {
            const kind = selector.value.toUpperCase();
            const defaultPort = selector.selectedOptions[0].dataset.defaultPort;
            port.placeholder = defaultPort;
            hint.textContent = kind === 'VNC'
                ? 'Порт VNC: 5900 + номер экрана (например, :1 → 5901).'
                : 'Стандартный порт ' + defaultPort + '. Укажите его только один раз.';
            for (const section of form.querySelectorAll('[data-remote-protocols]')) {
                const shown = section.dataset.remoteProtocols.split(' ').includes(kind.toLowerCase());
                section.hidden = !shown;
                section.disabled = !shown;
            }
            identity.hidden = kind === 'VNC';
            identityValue.disabled = kind === 'VNC';
            form.querySelector('[data-identity-label]').textContent = protocolInfo[kind][0];
            form.querySelector('[data-identity-help]').textContent = protocolInfo[kind][1];
        }
        selector.addEventListener('change', update);
        update();
    }
})();

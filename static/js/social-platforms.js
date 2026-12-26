(() => {
    'use strict';
    const search = document.getElementById('platform-search');
    const filter = document.getElementById('platform-filter');
    if (search && filter) {
        const cards = [...document.querySelectorAll('[data-platform-card]')];
        function applyFilter() {
            const query = search.value.toLocaleLowerCase().trim();
            let count = 0;
            cards.forEach(card => {
                card.hidden = !card.textContent.toLocaleLowerCase().includes(query)
                    || (!!filter.value && card.dataset.auto !== filter.value);
                if (!card.hidden) count++;
            });
            document.getElementById('platform-empty').hidden = count !== 0;
        }
        search.addEventListener('input', applyFilter);
        filter.addEventListener('change', applyFilter);
    }
    const form = document.getElementById('platform-form');
    if (!form) return;
    const channel = form.elements.channel;
    const mode = form.elements.mode;
    const token = form.elements.token;
    const target = form.elements.target;
    const edit = form.dataset.edit === '1';
    const sections = [...form.querySelectorAll('[data-platform-info]')];
    function refresh(changed) {
        const item = sections.find(section => section.dataset.platformInfo === channel.value);
        if (!item) return;
        const supports = item.dataset.isAuto === '1';
        if (!edit) {
            mode.querySelector('[value=auto]').disabled = !supports;
            if (!supports) mode.value = 'manual';
            if (changed) token.value = '';
        }
        sections.forEach(section => { section.hidden = section !== item; });
        const auto = supports && mode.value === 'auto';
        document.getElementById('platform-secret').hidden = !auto;
        token.disabled = !auto;
        token.required = auto && !edit;
        document.getElementById('platform-token-label').textContent = item.dataset.tokenLabel || 'Секрет подключения';
        if (!edit) {
            token.placeholder = item.dataset.tokenPlaceholder || '';
            document.getElementById('platform-target-label').textContent = auto ? item.dataset.targetLabel : 'ID / название профиля';
            target.placeholder = auto ? item.dataset.targetPlaceholder : 'ID или @имя профиля';
        }
    }
    channel.addEventListener('change', () => refresh(true));
    mode.addEventListener('change', () => refresh(true));
    refresh(false);
})();

/* Enhance the existing scoped GET search without replacing the unsaved plan. */
(() => {
    'use strict';
    const search = document.getElementById('change-asset-search');
    const plan = document.getElementById('change-plan');
    const assets = document.getElementById('assets');
    const status = document.getElementById('change-asset-search-status');
    const empty = document.getElementById('change-assets-empty');
    if (!search || !plan || !assets || !status || !empty) return;
    let active = null;
    search.addEventListener('submit', async (event) => {
        event.preventDefault();
        if (active) active.abort();
        const controller = new AbortController();
        active = controller;
        const timer = setTimeout(() => controller.abort(), 15000);
        const url = new URL(search.action, location.href);
        url.searchParams.set('q', search.elements.q.value);
        url.hash = '';
        status.textContent = 'Поиск активов…';
        assets.setAttribute('aria-busy', 'true');
        try {
            const response = await fetch(url, {
                signal: controller.signal, credentials: 'same-origin', redirect: 'error', cache: 'no-store',
            });
            if (!response.ok) throw new Error('search failed');
            const html = await response.text();
            if (active !== controller) return;
            const source = new DOMParser().parseFromString(html, 'text/html');
            const nextPlan = source.getElementById('change-plan');
            const next = source.getElementById('assets');
            // Another tab can change session organization or edit the same draft.
            // Never mix results from a different scope or revision into this plan.
            if (!nextPlan || !next || !next.multiple ||
                nextPlan.dataset.organization !== plan.dataset.organization ||
                nextPlan.dataset.revision !== plan.dataset.revision) {
                status.textContent = 'Область доступа или редакция плана изменилась. Выбранные активы и поля сохранены; проверьте организацию. Перед обновлением страницы скопируйте нужные данные.';
                return;
            }
            const selected = new Map(Array.from(assets.selectedOptions, option => [option.value, option.text]));
            const matches = new Map(Array.from(next.options, option => [option.value, option.text]));
            const fragment = document.createDocumentFragment();
            for (const [value, label] of selected) {
                fragment.append(new Option(matches.get(value) ?? label, value, false, true));
                matches.delete(value);
            }
            for (const [value, label] of matches) fragment.append(new Option(label, value));
            assets.replaceChildren(fragment);
            empty.hidden = assets.options.length !== 0;
            status.textContent = 'Дополнительных результатов: ' + matches.size + '. Ранее выбранные активы сохранены: ' + selected.size +
                '. При сохранении сервер проверит доступность всех выбранных активов.';
        } catch (_error) {
            if (active === controller) {
                status.textContent = 'Не удалось найти активы. Поля и прежний выбор сохранены. Повторите поиск.';
            }
        } finally {
            clearTimeout(timer);
            if (active === controller) {
                active = null;
                assets.removeAttribute('aria-busy');
            }
        }
    });
})();

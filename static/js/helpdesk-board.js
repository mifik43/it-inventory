(() => {
    'use strict';
    const board = document.getElementById('helpdesk-kanban');
    const dialog = document.getElementById('kanban-dialog');
    if (!board || !dialog || typeof dialog.showModal !== 'function') return;
    const $ = id => document.getElementById(id);
    const form = $('kanban-move-form'), target = $('kanban-target');
    const comment = $('kanban-comment'), resolution = $('kanban-resolution');
    const columns = [...board.querySelectorAll('[data-kanban-column]')];
    const cards = [...board.querySelectorAll('[data-kanban-moves]')];
    let active = null, dragged = null, pending = false, focusBack = null;
    const moves = card => card.dataset.kanbanMoves.split(' ').filter(Boolean);
    const allowed = (card, value) => Boolean(card && moves(card).includes(value));

    function setError(text) {
        $('kanban-error').textContent = text;
        $('kanban-error').hidden = !text;
    }
    function updateRequirements() {
        const source = active?.dataset.kanbanSource;
        const value = target.value;
        comment.required = value === 'waiting' || (value === 'in_progress' && ['resolved','closed'].includes(source));
        $('kanban-comment-label').textContent = value === 'waiting' ? 'Что нужно уточнить у заявителя? *' :
            comment.required ? 'Причина возврата в работу *' : 'Комментарий';
        const solving = value === 'resolved';
        $('kanban-resolution-group').hidden = !solving;
        resolution.disabled = !solving;
        resolution.required = solving;
    }
    function openMove(card, value = null) {
        if (pending || dialog.open || !card || !moves(card).length || (value && !allowed(card, value))) return;
        active = card;
        focusBack = card.querySelector('[data-kanban-move]');
        form.reset();
        form.action = card.dataset.kanbanAction;
        $('kanban-version').value = card.dataset.kanbanVersion;
        $('kanban-dialog-ticket').textContent = `№${card.dataset.kanbanTicket} · ${card.querySelector('.kanban-title').textContent.trim()}`;
        for (const option of target.options) {
            option.disabled = !allowed(card, option.value);
            option.hidden = option.disabled;
        }
        target.value = value || moves(card)[0];
        updateRequirements(); setError('');
        dialog.showModal(); target.focus();
    }
    function clearDrag() {
        if (dragged) dragged.classList.remove('dragging');
        dragged = null;
        for (const column of columns) column.classList.remove('drop-available', 'drop-target');
    }
    for (const card of cards) {
        const button = card.querySelector('[data-kanban-move]');
        button.hidden = false;
        button.addEventListener('click', () => openMove(card));
        card.draggable = true;
        card.addEventListener('dragstart', event => {
            if (pending || dialog.open || event.target.closest('button')) { event.preventDefault(); return; }
            clearDrag(); dragged = card; card.classList.add('dragging');
            if (event.dataTransfer) {
                event.dataTransfer.effectAllowed = 'move';
                event.dataTransfer.setData('text/plain', card.dataset.kanbanTicket);
            }
            for (const column of columns) {
                if (allowed(card, column.dataset.kanbanColumn)) column.classList.add('drop-available');
            }
        });
        card.addEventListener('dragend', clearDrag);
    }
    for (const column of columns) {
        column.addEventListener('dragover', event => {
            if (!allowed(dragged, column.dataset.kanbanColumn)) return;
            event.preventDefault();
            if (event.dataTransfer) event.dataTransfer.dropEffect = 'move';
            for (const col of columns) col.classList.toggle('drop-target', col === column);
        });
        column.addEventListener('dragleave', event => {
            if (!column.contains(event.relatedTarget)) column.classList.remove('drop-target');
        });
        column.addEventListener('drop', event => {
            const value = column.dataset.kanbanColumn;
            if (!allowed(dragged, value)) { clearDrag(); return; }
            event.preventDefault();
            const card = dragged;
            clearDrag();
            // Dragging only proposes a transition; the dialog confirmation performs it.
            openMove(card, value);
        });
    }
    $('kanban-hint').hidden = !cards.length;
    target.addEventListener('change', updateRequirements);
    $('kanban-cancel').addEventListener('click', () => { if (!pending) dialog.close(); });
    dialog.addEventListener('cancel', event => { if (pending) event.preventDefault(); });
    dialog.addEventListener('close', () => { active = null; focusBack?.focus(); focusBack = null; });
    form.addEventListener('submit', async event => {
        event.preventDefault();
        if (pending || !active || !allowed(active, target.value)) return;
        if (!form.reportValidity()) return;
        pending = true;
        $('kanban-confirm').disabled = true; $('kanban-cancel').disabled = true;
        setError('');
        const payload = new FormData(form);
        try {
            const reply = await fetch(form.action, {method: 'POST', credentials: 'same-origin', headers: {'Accept': 'application/json'}, body: payload});
            const data = await reply.json().catch(() => ({}));
            if (!reply.ok) {
                setError(data.error || `Переход не сохранён (${reply.status}). Проверьте права или обновите доску.`);
                return;
            }
            if (!data.success || !data.redirect) throw new Error('Сервер не подтвердил изменение. Обновите доску.');
            const destination = new URL(data.redirect, window.location.origin);
            if (destination.origin !== window.location.origin || !destination.pathname.endsWith('/helpdesk/board')) throw new Error('Не удалось открыть доску. Обновите страницу.');
            window.location.assign(destination);
        } catch (error) {
            setError(error.message || 'Не удалось получить подтверждение. Обновите доску перед повтором.');
        } finally {
            pending = false; $('kanban-confirm').disabled = false; $('kanban-cancel').disabled = false;
        }
    });
})();

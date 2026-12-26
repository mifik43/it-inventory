(() => {
    'use strict';
    const $ = id => document.getElementById(id);
    const root = $('topology');
    if (!root) return;
    const initial = $('map-initial-data');
    let data = JSON.parse(initial.textContent);
    const viewport = $('map-viewport'), spacer = $('map-spacer'), stage = $('map-stage');
    const nodesLayer = $('map-nodes'), svg = $('map-edges');
    const search = $('map-search'), status = $('map-status'), role = $('map-role'), legacy = $('map-legacy');
    const editor = $('map-editor'), editorForm = $('map-edit-form');
    let selected = null, dirty = false, drawingWidth = 0, drawingHeight = 0, zoom = 1;
    let searchRequest = 0;
    let lastFilter = {search: '', status: 'all', role: 'all'};
    const WIDTH = 184, HEIGHT = 96, GAP_X = 42, GAP_Y = 60, PAD = 25;
    const ns = 'http://www.w3.org/2000/svg';
    const statuses = ['up', 'down', 'waiting', 'unmonitored', 'unlinked', 'restricted'];
    const label = node => node.hostname && node.hostname !== 'Unknown' ? node.hostname : (node.ip_address || node.label);
    const byId = id => data.nodes.find(node => node.id === id);
    const stateClass = state => 'status-' + (statuses.includes(state) ? state : 'restricted');
    function make(tag, text, classes = '') {
        const el = document.createElement(tag);
        if (classes) el.className = classes;
        if (text !== undefined) el.textContent = text;
        return el;
    }
    function badge(node) { return make('span', node.status_label, 'map-badge ' + stateClass(node.status)); }
    function message(text, error = false) {
        const el = $('map-message');
        el.textContent = text;
        el.className = 'small mt-3 mb-0 ' + (error ? 'text-danger' : 'text-muted');
    }
    const term = () => search.value.trim().toLocaleLowerCase();
    function visibleNodes() {
        const query = term();
        return data.nodes.filter(node => (
            (status.value === 'all' || node.status === status.value)
            && (role.value === 'all' || node.role === role.value)
            && (!query || [node.hostname, node.ip_address, node.mac_address, node.vendor, node.os_info, node.comment,
                node.role_label, node.inventory?.name, node.inventory?.ip_address, node.inventory?.mac_address,
            ].filter(Boolean).join(' ').toLocaleLowerCase().includes(query))
        ));
    }
    function visibleEdges(nodes) {
        const ids = new Set(nodes.map(n => n.id));
        return data.edges.filter(edge => (edge.confirmed || legacy.checked) && ids.has(edge.from) && ids.has(edge.to));
    }
    function updateSummary(nodes, edges) {
        $('map-count-all').textContent = data.nodes.length;
        for (const state of statuses) {
            const el = $('map-count-' + state);
            if (el) el.textContent = data.nodes.filter(node => node.status === state).length;
        }
        $('map-legacy-count').textContent = data.edges.filter(edge => !edge.confirmed).length;
        $('map-result-count').textContent = `Показано ${nodes.length} из ${data.nodes.length} узлов · ${edges.length} связей`;
        for (const button of $('map-stats').querySelectorAll('button[data-state]')) {
            button.setAttribute('aria-pressed', String(button.dataset.state === status.value));
        }
    }
    function layout(nodes, edges) {
        const rows = new Map(), levels = new Map();
        const sorted = [...nodes].sort((a, b) => label(a).localeCompare(label(b), 'ru') || a.id - b.id);
        if ($('map-layout').value === 'levels') {
            // Iterative breadth-first traversal. Old malformed cycles don't recurse:
            // every unresolved node stays in the root band, with only saved edges.
            const children = new Map(), hasParent = new Set();
            for (const edge of edges) {
                if (!children.has(edge.from)) children.set(edge.from, []);
                children.get(edge.from).push(edge.to);
                hasParent.add(edge.to);
            }
            const queue = sorted.filter(n => !hasParent.has(n.id)).map(n => [n.id, 0]);
            for (let i = 0; i < queue.length; i++) {
                const [id, depth] = queue[i];
                if (levels.has(id)) continue;
                levels.set(id, depth);
                for (const child of children.get(id) || []) {
                    if (!levels.has(child)) queue.push([child, depth + 1]);
                }
            }
        }
        for (const node of sorted) {
            const depth = levels.get(node.id) || 0;
            if (!rows.has(depth)) rows.set(depth, []);
            rows.get(depth).push(node.id);
        }
        const cols = Math.max(1, Math.min(7, ...[...rows.values()].map(ids => ids.length)));
        const positions = new Map();
        drawingWidth = PAD * 2 + cols * WIDTH + Math.max(0, cols - 1) * GAP_X;
        let y = PAD;
        const bands = [...rows.entries()].sort((a, b) => a[0] - b[0]);
        for (const [, ids] of bands) {
            for (let offset = 0; offset < ids.length; offset += cols) {
                const chunk = ids.slice(offset, offset + cols);
                const rowWidth = chunk.length * WIDTH + (chunk.length - 1) * GAP_X;
                let x = (drawingWidth - rowWidth) / 2;
                for (const id of chunk) {
                    positions.set(id, {x, y});
                    x += WIDTH + GAP_X;
                }
                y += HEIGHT + GAP_Y;
            }
        }
        drawingHeight = Math.max(HEIGHT + PAD * 2, y - GAP_Y + PAD);
        return positions;
    }
    function svgEl(tag, attrs = {}) {
        const el = document.createElementNS(ns, tag);
        for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, v);
        return el;
    }
    function renderEdges(edges, positions) {
        svg.replaceChildren();
        svg.setAttribute('viewBox', `0 0 ${drawingWidth} ${drawingHeight}`);
        const defs = svgEl('defs');
        for (const [id, color] of [['map-arrow', '#64748b'], ['map-arrow-legacy', '#d39a11']]) {
            const marker = svgEl('marker', {id, markerWidth: 7, markerHeight: 7, refX: 6, refY: 3.5, orient: 'auto'});
            marker.append(svgEl('path', {d: 'M 0 0 L 7 3.5 L 0 7 z', fill: color}));
            defs.append(marker);
        }
        svg.append(defs);
        for (const edge of edges) {
            const a = positions.get(edge.from), b = positions.get(edge.to);
            if (!a || !b) continue;
            let x1, y1, x2, y2, path;
            if (Math.abs(a.y - b.y) < 1) {
                x1 = a.x + WIDTH / 2; y1 = a.y + HEIGHT;
                x2 = b.x + WIDTH / 2; y2 = b.y + HEIGHT + 3;
                path = `M ${x1} ${y1} C ${x1} ${y1 + 31}, ${x2} ${y2 + 31}, ${x2} ${y2}`;
            } else {
                x1 = a.x + WIDTH / 2; y1 = a.y + HEIGHT;
                x2 = b.x + WIDTH / 2; y2 = b.y - 3;
                const mid = (y1 + y2) / 2;
                path = `M ${x1} ${y1} C ${x1} ${mid}, ${x2} ${mid}, ${x2} ${y2}`;
            }
            const pathEl = svgEl('path', {d: path, class: 'map-edge' + (edge.confirmed ? '' : ' is-legacy'),
                'marker-end': `url(#${edge.confirmed ? 'map-arrow' : 'map-arrow-legacy'})`,
                'data-from': edge.from, 'data-to': edge.to});
            const title = svgEl('title'); title.textContent = edge.title; pathEl.append(title); svg.append(pathEl);
        }
    }
    function setZoom(value, preserveCenter = true) {
        const cx = (viewport.scrollLeft + viewport.clientWidth / 2) / zoom;
        const cy = (viewport.scrollTop + viewport.clientHeight / 2) / zoom;
        zoom = Math.max(.3, Math.min(2, value));
        stage.style.transform = `scale(${zoom})`;
        spacer.style.width = `${Math.ceil(drawingWidth * zoom)}px`;
        spacer.style.height = `${Math.ceil(drawingHeight * zoom)}px`;
        $('map-zoom-value').textContent = `${Math.round(zoom * 100)}%`;
        if (preserveCenter) {
            viewport.scrollLeft = cx * zoom - viewport.clientWidth / 2;
            viewport.scrollTop = cy * zoom - viewport.clientHeight / 2;
        }
    }
    function fit() {
        setZoom(Math.min(1, viewport.clientWidth / drawingWidth, viewport.clientHeight / drawingHeight), false);
        viewport.scrollLeft = 0; viewport.scrollTop = 0;
    }
    function updatePressed() {
        for (const button of nodesLayer.querySelectorAll('button')) button.setAttribute('aria-pressed', String(Number(button.dataset.nodeId) === selected));
    }
    function render() {
        const nodes = visibleNodes(), edges = visibleEdges(nodes);
        updateSummary(nodes, edges);
        $('map-empty').hidden = nodes.length > 0;
        const positions = layout(nodes, edges);
        stage.style.width = `${drawingWidth}px`;
        stage.style.height = `${drawingHeight}px`;
        renderEdges(edges, positions);
        nodesLayer.replaceChildren();
        for (const node of nodes) {
            const p = positions.get(node.id), button = make('button', undefined, 'map-node ' + stateClass(node.status));
            button.type = 'button'; button.dataset.nodeId = node.id; button.style.left = `${p.x}px`; button.style.top = `${p.y}px`;
            button.title = `${label(node)} · ${node.ip_address} · ${node.status_label}`;
            button.setAttribute('aria-label', button.title);
            button.append(make('strong', label(node)), make('small', `${node.role_label} · ${node.ip_address}`), badge(node));
            button.addEventListener('click', () => selectNode(node.id, true)); nodesLayer.append(button);
        }
        setZoom(zoom, false);
        if (selected !== null && !nodes.some(n => n.id === selected)) {
            selected = null; dirty = false; $('map-detail').hidden = true; $('map-inspector-empty').hidden = false;
        }
        updatePressed();
        const body = $('map-table'); body.replaceChildren();
        for (const node of nodes) {
            const tr = make('tr'), name = make('td'), button = make('button', label(node), 'btn btn-link p-0 text-start');
            button.type = 'button'; button.addEventListener('click', () => selectNode(node.id, true)); name.append(button);
            const statusCell = make('td'); statusCell.append(badge(node));
            const inv = make('td');
            if (node.inventory) { const a = make('a', node.inventory.name); a.href = node.inventory.url; inv.append(a); }
            else inv.textContent = '—';
            tr.append(name, make('td', node.ip_address, 'font-monospace'), make('td', node.role_label), statusCell, inv);
            body.append(tr);
        }
        if (!nodes.length) { const tr = make('tr'), td = make('td', 'Узлов по выбранным условиям нет.', 'text-center text-muted'); td.colSpan = 5; tr.append(td); body.append(tr); }
    }
    function field(id, value) { $(id).textContent = value === null || value === undefined || value === '' ? '—' : value; }
    function setLink(id, url, title) {
        const link = $(id); link.hidden = !url;
        if (url) { link.href = url; link.textContent = title; }
        else link.removeAttribute('href');
    }
    function option(id, title) { const el = make('option', title); el.value = id === null ? '' : String(id); return el; }
    function inventoryOption(asset) {
        return option(asset.id, [asset.name, asset.ip_address, asset.mac_address, asset.serial_number].filter(Boolean).join(' · ') + ` · №${asset.id}`);
    }
    function setInventoryOptions(items, preserve) {
        const select = $('edit-inventory'); if (!select) return;
        const retained = preserve ? select.selectedOptions[0] : null;
        const oldValue = retained?.value || '';
        select.replaceChildren(option(null, 'Не привязано'));
        if (retained && oldValue && !items.some(asset => String(asset.id) === oldValue)) select.append(retained);
        for (const asset of items) select.append(inventoryOption(asset));
        if (preserve) select.value = oldValue;
    }
    function selectNode(id, userAction = false, force = false) {
        const node = byId(id); if (!node) return;
        if (!force && dirty && selected !== id && !window.confirm('Несохранённые изменения будут потеряны. Продолжить?')) return;
        if (!force && selected === id && dirty) return;
        selected = id; dirty = false; searchRequest++;
        const parent = byId(node.parent_device_id);
        $('map-detail').hidden = false; $('map-inspector-empty').hidden = true;
        field('node-name', label(node));
        $('node-status').className = 'map-badge ' + stateClass(node.status); field('node-status', node.status_label);
        field('node-ip', node.ip_address); field('node-mac', node.mac_address); field('node-role', node.role_label);
        field('node-vendor', node.vendor); field('node-os', node.os_info); field('node-seen', node.last_seen ? node.last_seen + ' МСК' : null);
        field('node-signal', node.last_signal ? node.last_signal + ' МСК' : null);
        field('node-parent', parent ? `${label(parent)} · ${node.parent_confirmed ? 'Подтверждена' : 'Не подтверждена'}` : 'Не задана');
        field('node-ports', node.ports.join(', ')); field('node-comment', node.comment);
        setLink('node-inventory-link', node.inventory?.url, node.inventory ? `${node.inventory.name} → карточка` : '');
        setLink('node-vault-link', node.password_entry_url, node.password_entry_name ? `Хранилище · ${node.password_entry_name}` : '');
        if (editorForm) {
            $('edit-role').value = node.role;
            const parentSelect = $('edit-parent'); parentSelect.replaceChildren(option(null, 'Без родителя'));
            for (const other of data.nodes) if (other.id !== id) parentSelect.append(option(other.id, `${label(other)} · ${other.ip_address}`));
            parentSelect.value = node.parent_device_id || '';
            $('edit-confirm').checked = node.parent_confirmed; $('edit-confirm').disabled = !node.parent_device_id;
            $('edit-comment').value = node.comment;
            if ($('edit-vault')) $('edit-vault').value = node.password_entry_id || '';
            if ($('edit-inventory')) {
                setInventoryOptions(node.inventory ? [node.inventory] : [], false);
                $('edit-inventory').value = node.inventory?.id || '';
                $('inventory-search').value = node.ip_address || '';
                field('inventory-search-info', 'Нажмите «Найти» и явно выберите подходящее устройство.');
            }
            $('map-remove-form').action = root.dataset.removeUrl.replace('/remove_device/0', `/remove_device/${id}`);
        }
        message(''); updatePressed();
        if (userAction && window.matchMedia('(max-width: 1050px)').matches) $('map-inspector').scrollIntoView({block: 'start', behavior: 'smooth'});
    }
    async function requestJson(url, options = {}) {
        const response = await fetch(url, {credentials: 'same-origin', ...options});
        if (!response.ok) throw new Error(`Запрос не выполнен (${response.status}). Проверьте права, данные или связь с сервером.`);
        return response.json();
    }
    async function refresh(force = false) {
        if (!force && dirty && !window.confirm('Обновить карту и сбросить несохранённые изменения?')) return;
        const btn = $('map-refresh'); btn.disabled = true;
        try {
            data = await requestJson(root.dataset.refreshUrl, {cache: 'no-store'});
            $('map-update-time').textContent = 'Обновлено: ' + new Date().toLocaleTimeString('ru-RU');
            dirty = false; render();
            if (selected !== null && byId(selected)) selectNode(selected, false, true);
        } catch (error) { message(error.message, true); }
        finally { btn.disabled = false; }
    }
    $('map-refresh').addEventListener('click', () => refresh());
    const filterChange = () => {
        // Never silently abandon an edited node when applying a filter.
        if (dirty && !window.confirm('Изменения узла не сохранены. Сбросить их и применить фильтр?')) {
            search.value = lastFilter.search; status.value = lastFilter.status; role.value = lastFilter.role; return;
        }
        lastFilter = {search: search.value, status: status.value, role: role.value};
        dirty = false; render(); fit();
        if (selected !== null && byId(selected)) selectNode(selected, false, true);
    };
    search.addEventListener('input', filterChange);
    status.addEventListener('change', filterChange); role.addEventListener('change', filterChange);
    legacy.addEventListener('change', () => { render(); fit(); });
    $('map-layout').addEventListener('change', () => { render(); fit(); });
    $('map-clear').addEventListener('click', () => { search.value = ''; status.value = 'all'; role.value = 'all'; filterChange(); });
    $('map-stats').addEventListener('click', event => { const button = event.target.closest('button[data-state]'); if (button) { status.value = button.dataset.state; filterChange(); } });
    $('map-zoom-in').addEventListener('click', () => setZoom(zoom * 1.2));
    $('map-zoom-out').addEventListener('click', () => setZoom(zoom / 1.2));
    $('map-fit').addEventListener('click', fit);
    let drag = null;
    viewport.addEventListener('pointerdown', event => {
        if (event.pointerType === 'touch' || event.button !== 0 || event.target.closest('button,a')) return;
        drag = {id:event.pointerId, x:event.clientX, y:event.clientY, left:viewport.scrollLeft, top:viewport.scrollTop};
        viewport.setPointerCapture(event.pointerId); viewport.classList.add('is-panning');
    });
    viewport.addEventListener('pointermove', event => { if (drag?.id === event.pointerId) { viewport.scrollLeft = drag.left - event.clientX + drag.x; viewport.scrollTop = drag.top - event.clientY + drag.y; } });
    const stopDrag = () => { drag = null; viewport.classList.remove('is-panning'); };
    viewport.addEventListener('pointerup', stopDrag); viewport.addEventListener('pointercancel', stopDrag); viewport.addEventListener('lostpointercapture', stopDrag);
    if (editorForm) {
        editorForm.addEventListener('input', event => { if (event.target.id !== 'inventory-search') dirty = true; });
        $('edit-parent').addEventListener('change', () => {
            $('edit-confirm').checked = false; $('edit-confirm').disabled = !$('edit-parent').value; dirty = true;
        });
        if ($('inventory-search-button')) $('inventory-search-button').addEventListener('click', async () => {
            const serial = ++searchRequest, button = $('inventory-search-button'); button.disabled = true;
            try {
                const url = new URL(root.dataset.inventoryUrl, window.location.origin); url.searchParams.set('q', $('inventory-search').value.trim());
                const result = await requestJson(url);
                if (serial !== searchRequest) return;
                setInventoryOptions(result.items, true);
                field('inventory-search-info', `${result.items.length} результатов${result.more ? ' · уточните запрос для остальных' : ''}. Выберите нужное устройство.`);
            } catch (error) { if (serial === searchRequest) field('inventory-search-info', error.message); }
            finally { button.disabled = false; }
        });
        editorForm.addEventListener('submit', async event => {
            event.preventDefault();
            const node = byId(selected); if (!node) return;
            const values = {}, parent = Number($('edit-parent').value) || null, confirmed = $('edit-confirm').checked;
            if (parent !== node.parent_device_id || confirmed !== node.parent_confirmed) {
                if (parent && parent !== node.parent_device_id && !confirmed) { message('Отметьте, что новая родительская связь подтверждена вручную.', true); return; }
                values.parent_device_id = parent; values.parent_confirmed = confirmed;
            }
            if ($('edit-role').value !== node.role) values.device_role = $('edit-role').value;
            if ($('edit-comment').value !== node.comment) values.comment = $('edit-comment').value;
            if ($('edit-inventory')) { const id = Number($('edit-inventory').value) || null; if (id !== (node.inventory?.id || null)) values.inventory_device_id = id; }
            if ($('edit-vault')) { const id = Number($('edit-vault').value) || null; if (id !== node.password_entry_id) values.password_entry_id = id; }
            if (!Object.keys(values).length) { message('Изменений нет.'); dirty = false; return; }
            const submit = editorForm.querySelector('button[type=submit]'); submit.disabled = true;
            try {
                const url = root.dataset.editUrl.replace('/device/0/edit', `/device/${node.id}/edit`);
                await requestJson(url, {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(values)});
                dirty = false; await refresh(true); message('Изменения сохранены.');
            } catch (error) { message(error.message, true); }
            finally { submit.disabled = false; }
        });
    }
    render(); fit();
})();

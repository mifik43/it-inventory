// static/kkm/js/dashboard.js
function dashboard() {
    return {
        myBuildId: null,
        objects: [],
        searchQuery: '',
        search: '',
        loading: false,
        batchPolling: false,
        livePollOnLoad: false,

        settings: {
            poll_interval: 300,
            auto_repair: false,
            repair_target_sber: true,
            repair_target_atol: false,
            repair_target_printer: false,
            repair_method: 'reboot_server',
            repair_max_attempts: 2,
            repair_retry_interval_min: 5,
            repair_cooldown_hours: 4
        },
        pollInterval: 300,
        globalPollInterval: 300,

        showManageModal: false,
        showObjectsModal: false,
        showFnModal: false,
        showShiftsModal: false,
        showSystemLogsModal: false,

        modalDevice: { show: false, obj: null, dev: null },
        modalLogs: { show: false, loading: false, obj: null, rows: [], dateFrom: '', dateTo: '' },
        modalHistory: { show: false, loading: false, obj: null, rows: [], dateFrom: '', dateTo: '' },
        modalManage: { show: false },
        modalFn: { show: false },
        modalShifts: { show: false },
        modalCorrection: { show: false, obj: null, dev: null, previewJson: '' },

        manageList: [],
        fnList: [],
        shiftsList: [],

        systemLogs: [],
        logCategories: ['ACTION', 'WARN', 'REPAIR'],
        logSearch: '',
        loadingLogs: false,
        logViewerId: 'viewer_' + Math.random().toString(36).substr(2, 9),
        logAutoRefreshTimer: null,

        editForm: { id: null, city: '', name: '', host: '', port: 50578, user: 'Admin', password: '' },
        correctionForm: {
            TypeCheck: '2', CorrectionType: '0',
            CorrectionBaseName: 'Акт об излишках', CorrectionBaseNumber: '42',
            CorrectionBaseDate: new Date().toISOString().split('T')[0],
            TaxVariant: '1', CashierName: 'Администратор', CashierVATIN: '770000000000',
            ClientAddress: '', PlaceMarket: '', AddressSettle: '', SenderEmail: '',
            ClientInfo: '', ClientINN: '',
            ItemName: 'Корректировка выручки', ItemQuantity: 1, ItemPrice: 1000.00,
            ItemTax: '-1', SignMethodCalculation: '4', SignCalculationObject: '4',
            MeasureOfQuantity: '0', BarCode: '', AcceptOnBad: false,
            Cash: 1000.00, ElectronicPayment: 0, AdvancePayment: 0, Credit: 0, CashProvision: 0
        },

        async init() {
            window._dashInstance = this;
            this.livePollOnLoad = localStorage.getItem('livePollOnLoad') === 'true';
            await this.fetchSettings();
            await this.loadInitialObjectsAndPoll();
            this.initSseListener();
        },

        async fetchSettings() {
            try {
                const res = await fetch('/kkm/api/settings');
                const data = await res.json();
                if (data) {
                    this.settings = Object.assign({}, this.settings, data);
                    this.pollInterval = data.poll_interval || 300;
                    this.globalPollInterval = data.poll_interval || 300;
                }
            } catch (e) { console.error("Ошибка загрузки настроек:", e); }
        },

        async saveSettings() {
            try {
                await fetch('/kkm/api/settings', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(this.settings)
                });
            } catch (e) { console.error("Ошибка сохранения настроек:", e); }
        },

        async saveServerSettingKey(key, value) {
            if (!this.settings) this.settings = {};
            this.settings[key] = value;
            if (key === 'poll_interval') {
                this.pollInterval = value;
                this.globalPollInterval = value;
            }
            await this.saveSettings();
        },

        async toggleAutoRepair() { await this.saveSettings(); },

        async updatePollInterval() {
            if (this.settings) this.settings.poll_interval = parseInt(this.pollInterval);
            await this.saveSettings();
        },

        saveUserPreferences() {
            localStorage.setItem('livePollOnLoad', this.livePollOnLoad);
        },

        initSseListener() {
            try {
                const evtSource = new EventSource('/kkm/api/events');
                evtSource.onmessage = (event) => {
                    const msg = JSON.parse(event.data);
                    if (msg.type === "connected" && msg.build_id) {
                        if (!this.myBuildId) this.myBuildId = msg.build_id;
                        else if (this.myBuildId !== msg.build_id) window.location.reload();
                    }
                    if (msg.type === "repair_started" && msg.data?.obj_id) {
                        const t = this.objects.find(o => o.id === msg.data.obj_id);
                        if (t) t.in_repair = true;
                    }
                    if (msg.type === "repair_finished" && msg.data?.obj_id) {
                        const t = this.objects.find(o => o.id === msg.data.obj_id);
                        if (t) t.in_repair = false;
                    }
                    if (msg.type === "poll_started" && msg.data?.obj_id) {
                        const t = this.objects.find(o => o.id === msg.data.obj_id);
                        if (t && !t.in_repair) t.loading = true;
                    }
                    if (msg.type === "batch_poll_started") {
                        this.objects.forEach(o => { if (!o.in_repair) o.loading = true; });
                        this.batchPolling = true;
                    }
                    if (msg.type === "batch_poll_finished") {
                        this.objects.forEach(o => { o.loading = false; });
                        this.batchPolling = false;
                    }
                    if (msg.type === "status_update" && msg.data) {
                        const u = msg.data;
                        const ex = this.objects.find(o => o.id === u.id);
                        if (ex) { Object.assign(ex, u); ex.loading = false; }
                    }
                    if (msg.type === "settings_updated" && msg.data) {
                        this.settings = Object.assign({}, this.settings || {}, msg.data);
                        if (msg.data.poll_interval !== undefined) {
                            this.pollInterval = msg.data.poll_interval;
                            this.globalPollInterval = msg.data.poll_interval;
                        }
                    }
                };
            } catch (e) { console.error("SSE Ошибка:", e); }
        },

        async loadInitialObjectsAndPoll() {
            try {
                const res = await fetch('/kkm/api/objects');
                const rawObjs = await res.json();
                this.objects = rawObjs.map(o => ({
                    ...o, loading: true, online: false, in_repair: false,
                    version: 'N/A', uptime: 'N/A', devices: []
                }));
                this.pollAllObjectsProgressive(this.livePollOnLoad);
            } catch (e) { console.error("Ошибка загрузки объектов", e); }
        },

        pollAllObjectsProgressive(force = false) {
            this.batchPolling = true;
            const total = this.objects.length;
            if (total === 0) { this.batchPolling = false; return; }
            const safetyTimer = setTimeout(() => {
                this.batchPolling = false;
                this.objects.forEach(o => o.loading = false);
            }, 20000);
            const promises = this.objects.map(obj => {
                obj.loading = true;
                const url = `/kkm/api/object/${obj.id}/status` + (force ? '?force=true' : '');
                return fetch(url).then(r => r.json()).then(data => {
                    Object.assign(obj, data); obj.loading = false;
                }).catch(() => {
                    obj.online = false; obj.error = "Ошибка связи"; obj.loading = false;
                });
            });
            Promise.allSettled(promises).finally(() => {
                clearTimeout(safetyTimer);
                this.batchPolling = false;
            });
        },

        async pollSingleObject(obj, force = false) {
            obj.loading = true;
            try {
                const url = `/kkm/api/object/${obj.id}/status` + (force ? '?force=true' : '');
                const res = await fetch(url);
                const data = await res.json();
                Object.assign(obj, data);
            } catch (e) { obj.online = false; obj.error = "Ошибка связи"; }
            finally { obj.loading = false; }
        },

        forcePollAll() { this.pollAllObjectsProgressive(true); },

        getHealthyCount() {
            if (!this.objects || !Array.isArray(this.objects)) return 0;
            return this.objects.filter(o => {
                if (!o.online) return false;
                if (!o.devices || o.devices.length === 0) return true;
                return !o.devices.some(d => d.Status === 2 || (d.Error && d.Error.trim() !== '') || String(d.SessionState) === '3');
            }).length;
        },

        getErrorCount() {
            if (!this.objects || !Array.isArray(this.objects)) return 0;
            return this.objects.filter(o => {
                if (!o.online) return true;
                if (!o.devices) return false;
                return o.devices.some(d => d.Status === 2 || (d.Error && d.Error.trim() !== '') || String(d.SessionState) === '3');
            }).length;
        },

        isObjectProblematic(obj) {
            if (!obj.online) return true;
            if (obj.devices && obj.devices.some(dev => this.hasError(dev))) return true;
            return false;
        },

        isObjectClosedShift(obj) {
            if (this.isObjectProblematic(obj)) return false;
            const kkt = (obj.devices || []).find(d => d.TypeDevice === "Фискальный регистратор" || (d.NameDevice && d.NameDevice.includes("АТОЛ")));
            if (!kkt) return false;
            const state = parseInt(kkt.SessionState);
            return state === 0 || state === 1;
        },

        hasError(dev) {
            if (!dev) return false;
            if (!dev.OnOff) return true;
            if (dev.PaperOver) return true;
            if (dev.Status && dev.Status !== 0) return true;
            if (dev.Error && dev.Error.trim() !== '') return true;
            if (dev.OFD_Error && dev.OFD_Error.trim() !== '') return true;
            if (String(dev.SessionState) === '3') return true;
            return false;
        },

        getObjectDotClass(obj) {
            if (obj.in_repair) return 'bg-purple-500 shadow-md shadow-purple-500 animate-pulse';
            if (this.isObjectProblematic(obj)) return 'bg-red-500 shadow-md shadow-red-500 animate-pulse';
            if (this.isObjectClosedShift(obj)) return 'bg-white shadow-md shadow-white/60';
            return 'bg-emerald-400 shadow-md shadow-emerald-400/80';
        },

        getSegmentClass(obj) {
            if (obj.loading || obj.in_repair) return 'bg-purple-500 shadow-sm shadow-purple-500 animate-pulse';
            if (this.isObjectProblematic(obj)) return 'bg-red-500 shadow-sm shadow-red-500';
            if (this.isObjectClosedShift(obj)) return 'bg-gray-200 shadow-sm shadow-white/40';
            return 'bg-emerald-400 shadow-sm shadow-emerald-400/60';
        },

        getSegmentTooltip(obj, idx) {
            if (!obj) return '';
            let s = '🟢 В норме (Смена открыта)';
            if (obj.loading) s = '🟣 Опрашивается...';
            else if (obj.in_repair) s = '🟣 Авторемонт';
            else if (this.isObjectProblematic(obj)) s = '🔴 ' + this.getObjectProblemSummary(obj);
            else if (this.isObjectClosedShift(obj)) s = '⚪ Смена закрыта';
            return `[#${idx + 1}] ${obj.city} — ${obj.name}\n${s}\n(Кликните для фильтрации)`;
        },

        get filteredObjects() {
            const q = (this.searchQuery || this.search || '').toLowerCase().trim();
            if (!q) return this.objects;
            return this.objects.filter(o =>
                (o.city && o.city.toLowerCase().includes(q)) ||
                (o.name && o.name.toLowerCase().includes(q)) ||
                (o.host && o.host.includes(q))
            );
        },

        get problematicObjects() {
            return this.objects.filter(o => this.isObjectProblematic(o));
        },

        getObjectProblemSummary(obj) {
            if (!obj.online) return "🚨 Сервер выключен / Все упало (Нет связи)";
            const faultyDevs = (obj.devices || []).filter(dev => this.hasError(dev));
            if (faultyDevs.length === 0) return "🚨 Неизвестный сбой";
            return faultyDevs.map(dev => {
                const devName = this.getDeviceShortName(dev);
                const errText = this.getDeviceErrorText(dev);
                return `${devName}: ${errText}`;
            }).join(" | ");
        },

        getDeviceShortName(dev) {
            if (dev.TypeDevice === "Фискальный регистратор") return "АТОЛ";
            if (dev.TypeDevice === "Принтер чеков") return "ПЧ";
            if (dev.TypeDevice === "Эквайринговый терминал") return "Сбербанк";
            return dev.NameDevice;
        },

        getDeviceErrorText(dev) {
            if (!dev) return '';
            if (dev.Error && dev.Error.trim()) return dev.Error;
            if (dev.OFD_Error && dev.OFD_Error.trim()) return dev.OFD_Error;
            if (dev.PaperOver) return "Закончилась чековая бумага!";
            if (!dev.OnOff) return "Устройство выключено в настройках";
            if (String(dev.SessionState) === '3') return "Смена открыта > 24 часов!";
            return "Ошибка связи";
        },

        getDeviceTooltip(dev) {
            if (!dev) return '';
            const name = dev.NameDevice || 'Устройство';
            const num = dev.NumDevice !== undefined ? ` (#${dev.NumDevice})` : '';
            if (this.hasError(dev)) return `⚠️ ${name}${num}\nОшибка: ${this.getDeviceErrorText(dev)}\nКликните для подробной информации`;
            let extra = [];
            if (dev.TypeDevice === 'Фискальный регистратор') {
                if (dev.SessionNumber) extra.push(`Смена №${dev.SessionNumber}`);
                if (dev.BalanceCash !== undefined && dev.BalanceCash !== null) extra.push(`Касса: ${dev.BalanceCash} ₽`);
                if (dev.FN_DateEnd) extra.push(`ФН до: ${this.formatDate(dev.FN_DateEnd)}`);
            }
            const extraStr = extra.length > 0 ? `\n${extra.join(' • ')}` : '';
            return `✅ ${name}${num} — В работе${extraStr}\nКликните для просмотра параметров`;
        },

        getSortedDevices(devices) {
            if (!devices) return [];
            const order = { "Фискальный регистратор": 1, "Принтер чеков": 2, "Эквайринговый терминал": 3 };
            return [...devices].sort((a, b) => (order[a.TypeDevice] || 99) - (order[b.TypeDevice] || 99));
        },

        getKkmWebUrl(obj) {
            if (!obj || !obj.host) return '#';
            const user = obj.user ? encodeURIComponent(obj.user) : '';
            const pass = obj.password ? encodeURIComponent(obj.password) : '';
            const auth = user ? `${user}:${pass}@` : '';
            return `http://${auth}${obj.host}:${obj.port || 50578}/`;
        },

        openSystemLogs() {
            this.showSystemLogsModal = true;
            this.fetchSystemLogs();
            if (this.logAutoRefreshTimer) clearInterval(this.logAutoRefreshTimer);
            this.logAutoRefreshTimer = setInterval(() => {
                if (this.showSystemLogsModal) this.fetchSystemLogs();
            }, 3000);
        },

        closeSystemLogs() {
            this.showSystemLogsModal = false;
            if (this.logAutoRefreshTimer) {
                clearInterval(this.logAutoRefreshTimer);
                this.logAutoRefreshTimer = null;
            }
            fetch('/kkm/api/system/logs/viewer/close', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ viewer_id: this.logViewerId })
            }).catch(() => {});
        },

        async fetchSystemLogs() {
            this.loadingLogs = true;
            try {
                const query = new URLSearchParams({
                    viewer_id: this.logViewerId,
                    categories: this.logCategories.join(','),
                    search: this.logSearch,
                    limit: 300
                });
                const res = await fetch(`/kkm/api/system/logs?${query.toString()}`);
                const data = await res.json();
                if (data.success) this.systemLogs = data.logs;
            } catch (e) { console.error('Ошибка загрузки логов:', e); }
            finally { this.loadingLogs = false; }
        },

        async clearLogs() {
            if (!confirm('Очистить весь журнал событий?')) return;
            try {
                await fetch('/kkm/api/system/logs', { method: 'DELETE' });
                this.systemLogs = [];
            } catch (e) { alert('Ошибка очистки логов'); }
        },

        openFnModal() {
            const list = [];
            const now = new Date();
            this.objects.forEach(obj => {
                if (obj.devices) {
                    obj.devices.forEach(dev => {
                        if (dev.TypeDevice === "Фискальный регистратор" && dev.FN_DateEnd && !dev.FN_DateEnd.startsWith("0001")) {
                            const endDate = new Date(dev.FN_DateEnd);
                            const diffTime = endDate - now;
                            const daysLeft = Math.ceil(diffTime / (1000 * 60 * 60 * 24));
                            list.push({
                                id: obj.id + '_' + dev.NumDevice,
                                city: obj.city, name: obj.name,
                                devName: dev.NameDevice,
                                kktNumber: dev.KktNumber || dev.kkt_number || '—',
                                fnNumber: dev.FnNumber || dev.fn_number || '—',
                                fnDateEnd: endDate,
                                formattedEnd: endDate.toLocaleDateString("ru-RU"),
                                daysLeft: daysLeft
                            });
                        }
                    });
                }
            });
            list.sort((a, b) => a.daysLeft - b.daysLeft);
            this.fnList = list;
            this.showFnModal = true;
            this.modalFn.show = true;
        },

        openShiftsModal() {
            const list = [];
            this.objects.forEach(obj => {
                const kktDev = (obj.devices || []).find(d => d.TypeDevice === "Фискальный регистратор");
                let statusText = "🔌 Офлайн";
                let sessionState = null, sessionNumber = null, sessionStart = null, sessionEnd = null, balanceCash = null;
                if (obj.online && kktDev) {
                    sessionState = kktDev.SessionState;
                    sessionNumber = kktDev.SessionNumber;
                    sessionStart = kktDev.SessionStart;
                    sessionEnd = kktDev.SessionEnd;
                    balanceCash = kktDev.BalanceCash !== undefined ? kktDev.BalanceCash : null;
                    const stateInt = parseInt(sessionState);
                    if (stateInt === 0 || stateInt === 1) statusText = "⚪ Закрыта";
                    else if (stateInt === 2) statusText = "🟢 Открыта";
                    else if (stateInt === 3) statusText = "🔴 Истекла >24ч";
                    else statusText = "Не определен";
                } else if (obj.online && !kktDev) statusText = "Нет ККТ";
                list.push({
                    id: obj.id, city: obj.city, name: obj.name, host: obj.host,
                    online: obj.online, sessionState, sessionNumber,
                    sessionStart, sessionEnd, balanceCash, statusText
                });
            });
            this.shiftsList = list;
            this.showShiftsModal = true;
            this.modalShifts.show = true;
        },

        async openManageModal() {
            this.showManageModal = true;
            this.showObjectsModal = true;
            this.modalManage.show = true;
            this.resetForm();
            await this.loadManageList();
        },
        async openObjectsModal() { await this.openManageModal(); },
        async openManageObjectsModal() { await this.openManageModal(); },

        async loadManageList() {
            try {
                const res = await fetch('/kkm/api/objects');
                this.manageList = await res.json();
            } catch (e) { console.error("Ошибка загрузки списка объектов", e); }
        },

        resetForm() {
            this.editForm = { id: null, city: '', name: '', host: '', port: 50578, user: 'Admin', password: '' };
        },

        editObject(item) { this.editForm = { ...item }; },

        async saveObjectForm() {
            if (!this.editForm.city || !this.editForm.name || !this.editForm.host) {
                alert("Заполните Город, Название и IP хоста!");
                return;
            }
            const isUpdate = !!this.editForm.id;
            const url = isUpdate ? `/kkm/api/objects/${this.editForm.id}` : '/kkm/api/objects';
            const method = isUpdate ? 'PUT' : 'POST';
            try {
                const res = await fetch(url, {
                    method, headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(this.editForm)
                });
                if (res.ok) {
                    this.resetForm();
                    await this.loadManageList();
                    await this.loadInitialObjectsAndPoll();
                } else alert("Ошибка при сохранении объекта");
            } catch (e) { alert("Ошибка сети: " + e.message); }
        },

        async deleteObject(item) {
            if (!confirm(`Удалить объект "${item.city} - ${item.name}"?`)) return;
            try {
                const res = await fetch(`/kkm/api/objects/${item.id}`, { method: 'DELETE' });
                if (res.ok) {
                    await this.loadManageList();
                    await this.loadInitialObjectsAndPoll();
                } else alert("Ошибка удаления");
            } catch (e) { alert("Ошибка сети: " + e.message); }
        },

        exportBackupJson() {
            const dataStr = "data:text/json;charset=utf-8," + encodeURIComponent(JSON.stringify(this.manageList, null, 2));
            const a = document.createElement('a');
            a.setAttribute("href", dataStr);
            a.setAttribute("download", "objects_backup.json");
            document.body.appendChild(a); a.click(); a.remove();
        },

        async importBackupJson(event) {
            const file = event.target.files[0];
            if (!file) return;
            const reader = new FileReader();
            reader.onload = async (e) => {
                try {
                    const data = JSON.parse(e.target.result);
                    if (!Array.isArray(data)) { alert("Файл должен содержать массив!"); return; }
                    if (!confirm(`Импортировать ${data.length} объектов? Текущий список будет заменен.`)) return;
                    const res = await fetch('/kkm/api/objects/import', {
                        method: 'POST', headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify(data)
                    });
                    if (res.ok) { alert("Импорт успешен!"); await this.loadManageList(); await this.loadInitialObjectsAndPoll(); }
                    else alert("Ошибка импорта");
                } catch (err) { alert("Ошибка JSON: " + err.message); }
            };
            reader.readAsText(file);
        },

        openDeviceModal(obj, dev) {
            this.modalDevice.obj = obj;
            this.modalDevice.dev = dev;
            this.modalDevice.show = true;
        },

        async openLogs(obj) {
            this.modalLogs.obj = obj;
            this.modalLogs.rows = [];
            this.modalLogs.dateFrom = '';
            this.modalLogs.dateTo = '';
            this.modalLogs.loading = true;
            this.modalLogs.show = true;
            try {
                const res = await fetch(`/kkm/api/object/${obj.id}/logs`);
                const data = await res.json();
                this.modalLogs.rows = data.rows || [];
            } catch (e) { console.error("Ошибка логов", e); }
            finally { this.modalLogs.loading = false; }
        },

        async openHistory(obj) {
            this.modalHistory.obj = obj;
            this.modalHistory.rows = [];
            const today = new Date().toISOString().split('T')[0];
            this.modalHistory.dateFrom = today;
            this.modalHistory.dateTo = today;
            this.modalHistory.loading = true;
            this.modalHistory.show = true;
            try {
                const res = await fetch(`/kkm/api/object/${obj.id}/history`);
                const data = await res.json();
                this.modalHistory.rows = data.rows || [];
            } catch (e) { console.error("Ошибка журнала", e); }
            finally { this.modalHistory.loading = false; }
        },

        parseCellAmount(cellValue) {
            if (!cellValue) return 0;
            const clean = String(cellValue).replace(/\s+/g, '').replace(',', '.');
            const match = clean.match(/(\d+(?:\.\d{1,2})?)/);
            return match ? parseFloat(match[1]) : 0;
        },

        parseRowTimestamp(row) {
            if (!row || !row[0]) return 0;
            const match = String(row[0]).match(/(\d{2})\.(\d{2})\.(\d{4})\s+(\d{2}):(\d{2}):(\d{2})/);
            if (!match) return 0;
            const d = new Date(`${match[3]}-${match[2]}-${match[1]}T${match[4]}:${match[5]}:${match[6]}`);
            return isNaN(d.getTime()) ? 0 : d.getTime() / 1000;
        },

        buildHistoryPairsMap(rows) {
            if (!rows || rows.length <= 1) return {};
            const items = [];
            rows.slice(1).forEach((row, idx) => {
                const rowIndex = idx + 1;
                const opName = (row[3] || '').toLowerCase();
                const fullText = row.join(' ').toLowerCase();
                const isCard = opName.includes('эквайринг') || opName.includes('paymentcard') || opName.includes('оплата по');
                const isCheck = opName.includes('чек') || opName.includes('registercheck');
                const isFailed = fullText.match(/(ошибка|отказ|crach|error|не подключен)/);
                const time = this.parseRowTimestamp(row);
                const checkAmt = this.parseCellAmount(row[4]);
                const cardAmt = this.parseCellAmount(row[5]);
                items.push({ rowIndex, row, time, isCard: isCard && !isFailed, isCheck, isFailed, checkAmt, cardAmt, matchedWith: null, status: 'neutral' });
            });
            const checks = items.filter(i => i.isCheck && i.checkAmt > 0);
            const cards = items.filter(i => i.isCard && i.cardAmt > 0);
            checks.forEach(check => {
                let bestCard = null, minDiff = 999999;
                cards.forEach(card => {
                    if (!card.matchedWith && Math.abs(card.cardAmt - check.checkAmt) < 0.01) {
                        const diff = Math.abs(card.time - check.time);
                        if (diff <= 120 && diff < minDiff) { minDiff = diff; bestCard = card; }
                    }
                });
                if (bestCard) {
                    check.matchedWith = bestCard.rowIndex;
                    check.status = 'check_card';
                    bestCard.matchedWith = check.rowIndex;
                    bestCard.status = 'card_ok';
                } else check.status = 'check_cash';
            });
            cards.forEach(card => { if (!card.matchedWith) card.status = 'card_anomaly'; });
            const resultMap = {};
            items.forEach(item => { resultMap[item.rowIndex] = item; });
            return resultMap;
        },

        getHistoryRowStyle(row, rowIndex, allRows) {
            if (!row || rowIndex === 0) return '';
            if (!this._historyPairsCache || this._historyPairsCacheRows !== allRows) {
                this._historyPairsCache = this.buildHistoryPairsMap(allRows);
                this._historyPairsCacheRows = allRows;
            }
            const item = this._historyPairsCache[rowIndex];
            if (!item) return 'hover:bg-gray-800/40 text-gray-300';
            if (item.status === 'card_ok' || item.status === 'check_card')
                return 'bg-emerald-500/10 hover:bg-emerald-500/20 border-l-4 border-emerald-400 text-gray-100';
            if (item.status === 'card_anomaly')
                return 'bg-red-500/20 hover:bg-red-500/30 border-l-4 border-red-500 text-red-200 font-semibold';
            if (item.status === 'check_cash')
                return 'bg-amber-500/10 hover:bg-amber-500/20 border-l-4 border-amber-400 text-amber-100';
            return 'hover:bg-gray-800/40 text-gray-300';
        },

        getHistoryTotals() {
            const rows = this.filteredHistoryRows();
            if (!rows || rows.length <= 1) return { checksSum: '0,00', cardSum: '0,00', cashSum: '0,00', count: 0 };
            let checksSum = 0, cardSum = 0, checkCount = 0;
            rows.slice(1).forEach(row => {
                const opName = (row[3] || '').toLowerCase();
                const checkAmt = this.parseCellAmount(row[4]);
                const cardAmt = this.parseCellAmount(row[5]);
                if (opName.includes('чек') || opName.includes('registercheck') || checkAmt > 0) {
                    checksSum += checkAmt; checkCount++;
                }
                if ((opName.includes('эквайринг') || cardAmt > 0) && !row.join(' ').toLowerCase().match(/(ошибка|отказ)/)) {
                    cardSum += cardAmt;
                }
            });
            const cashSum = Math.max(0, checksSum - cardSum);
            const fmt = (num) => num.toLocaleString('ru-RU', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
            return { checksSum: fmt(checksSum), cardSum: fmt(cardSum), cashSum: fmt(cashSum), count: checkCount };
        },

        async toggleAll(obj, state) {
            const actionName = state ? "ВКЛЮЧИТЬ" : "ОТКЛЮЧИТЬ";
            if (!confirm(`Вы уверены, что хотите ${actionName} все устройства на объекте ${obj.name}?`)) return;
            obj.loading = true;
            try {
                const res = await fetch(`/kkm/api/object/${obj.id}/toggle-all?state=${state}`, { method: 'POST' });
                const data = await res.json();
                if (data.success) await this.pollSingleObject(obj, true);
                else alert("Ошибка: " + (data.error || "Сервер отклонил команду"));
            } catch (e) { alert("Ошибка сети: " + e.message); }
            finally { obj.loading = false; }
        },

        async rebootKkm(obj) {
            if (!confirm(`Перезапустить KKM Server на объекте ${obj.name}?`)) return;
            obj.loading = true;
            try {
                const res = await fetch(`/kkm/api/object/${obj.id}/reboot`, { method: 'POST' });
                const data = await res.json();
                if (data.success) {
                    alert(`Команда перезапуска отправлена на ${obj.name}`);
                    setTimeout(async () => {
                        await this.pollSingleObject(obj, true);
                        obj.loading = false;
                    }, 4000);
                } else { alert("Ошибка: " + (data.error || "Сервер не ответил")); obj.loading = false; }
            } catch (e) { alert("Ошибка сети: " + e.message); obj.loading = false; }
        },

        openCorrectionModal(obj, dev) {
            if (!dev) { alert("На этом объекте нет подключенного АТОЛ!"); return; }
            this.modalCorrection.obj = obj;
            this.modalCorrection.dev = dev;
            this.modalCorrection.previewJson = '';
            this.modalCorrection.show = true;
        },

        generateCorrectionJson() {
            const f = this.correctionForm;
            const price = parseFloat(f.ItemPrice) || 0;
            const qty = parseFloat(f.ItemQuantity) || 1;
            const amount = parseFloat((price * qty).toFixed(2));
            const payload = {
                Command: "RegisterCheck",
                NumDevice: this.modalCorrection.dev?.NumDevice || 1,
                User: this.modalCorrection.obj?.user || "Admin",
                Password: this.modalCorrection.obj?.password || "",
                IsFiscalCheck: true,
                TypeCheck: parseInt(f.TypeCheck),
                TaxVariant: parseInt(f.TaxVariant),
                CashierName: f.CashierName,
                CashierVATIN: f.CashierVATIN
            };
            const isCorrection = parseInt(f.TypeCheck) === 2 || parseInt(f.TypeCheck) === 12;
            if (isCorrection) {
                payload.IsCorrection = true;
                payload.CorrectionType = parseInt(f.CorrectionType);
                payload.CorrectionBaseDate = f.CorrectionBaseDate + "T00:00:00";
                payload.CorrectionBaseName = f.CorrectionBaseName;
                payload.CorrectionBaseNumber = f.CorrectionBaseNumber;
            }
            if (f.ClientAddress) payload.ClientAddress = f.ClientAddress;
            if (f.PlaceMarket) payload.PlaceMarket = f.PlaceMarket;
            if (f.AddressSettle) payload.AddressSettle = f.AddressSettle;
            if (f.SenderEmail) payload.SenderEmail = f.SenderEmail;
            if (f.ClientInfo) payload.ClientInfo = f.ClientInfo;
            if (f.ClientINN) payload.ClientINN = f.ClientINN;
            const registerItem = {
                Name: f.ItemName, Price: price, Quantity: qty, Amount: amount,
                Tax: parseInt(f.ItemTax),
                SignMethodCalculation: parseInt(f.SignMethodCalculation),
                SignCalculationObject: parseInt(f.SignCalculationObject),
                MeasureOfQuantity: parseInt(f.MeasureOfQuantity)
            };
            if (f.BarCode) { registerItem.BarCode = f.BarCode; registerItem.AcceptOnBad = f.AcceptOnBad; }
            payload.CheckStrings = [{ Register: registerItem }];
            if (parseFloat(f.Cash) > 0) payload.Cash = parseFloat(f.Cash);
            if (parseFloat(f.ElectronicPayment) > 0) payload.ElectronicPayment = parseFloat(f.ElectronicPayment);
            if (parseFloat(f.AdvancePayment) > 0) payload.AdvancePayment = parseFloat(f.AdvancePayment);
            if (parseFloat(f.Credit) > 0) payload.Credit = parseFloat(f.Credit);
            if (parseFloat(f.CashProvision) > 0) payload.CashProvision = parseFloat(f.CashProvision);
            this.modalCorrection.previewJson = JSON.stringify(payload, null, 2);
        },

        copyJsonToClipboard() {
            if (!this.modalCorrection.previewJson) return;
            navigator.clipboard.writeText(this.modalCorrection.previewJson);
            alert("JSON скопирован в буфер обмена!");
        },

        formatDateTime(dtStr) {
            if (!dtStr || dtStr.startsWith("0001")) return "-";
            const dt = new Date(dtStr);
            if (isNaN(dt.getTime())) return dtStr;
            return dt.toLocaleTimeString("ru-RU", { hour: '2-digit', minute: '2-digit' }) + " (" + dt.toLocaleDateString("ru-RU") + ")";
        },

        formatDate(dtStr) {
            if (!dtStr || dtStr.startsWith("0001")) return "-";
            return new Date(dtStr).toLocaleDateString("ru-RU");
        },

        filterRowsByDate(rows, dateFrom, dateTo) {
            if (!rows || rows.length <= 1) return rows;
            const header = rows[0];
            const dataRows = rows.slice(1);
            let lastSeenDateStr = null;
            const resultRows = [];
            for (const row of dataRows) {
                let rowDateStr = null;
                for (const cell of row) {
                    if (typeof cell === 'string') {
                        const match = cell.match(/(\d{2})\.(\d{2})\.(\d{4})/);
                        if (match) {
                            rowDateStr = `${match[3]}-${match[2]}-${match[1]}`;
                            lastSeenDateStr = rowDateStr;
                            break;
                        }
                    }
                }
                const currentDateStr = rowDateStr || lastSeenDateStr;
                if (!currentDateStr) {
                    if (!dateFrom && !dateTo) resultRows.push(row);
                    continue;
                }
                if (dateFrom && currentDateStr < dateFrom) continue;
                if (dateTo && currentDateStr > dateTo) continue;
                resultRows.push(row);
            }
            return [header, ...resultRows];
        },

        filteredLogRows() {
            return this.filterRowsByDate(this.modalLogs.rows, this.modalLogs.dateFrom, this.modalLogs.dateTo);
        },

        filteredHistoryRows() {
            return this.filterRowsByDate(this.modalHistory.rows, this.modalHistory.dateFrom, this.modalHistory.dateTo);
        }
    };
}

window.addEventListener('beforeunload', () => {
    const viewerId = window._dashInstance?.logViewerId;
    if (viewerId) {
        const blob = new Blob(
            [JSON.stringify({ viewer_id: viewerId })],
            { type: 'application/json' }
        );
        navigator.sendBeacon('/kkm/api/system/logs/viewer/close', blob);
    }
});
function dashboard() {
    return {
        // ==========================================
        // 1. СОСТОЯНИЕ И ДАННЫЕ
        // ==========================================
        myBuildId: null,
        objects: [],
        registryLoaded: false,
        registryWarning: '',
        registryImporting: false,
        searchQuery: '',
        search: '',
        loading: false,
        batchPolling: false,
        livePollOnLoad: false,

        // ==========================================
        // 2. ГЛОБАЛЬНЫЕ НАСТРОЙКИ СЕРВЕРА
        // ==========================================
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

        // ==========================================
        // 3. СОСТОЯНИЕ МОДАЛЬНЫХ ОКОН
        // ==========================================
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

        // ==========================================
        // 4. СИСТЕМНЫЙ ЖУРНАЛ СОБЫТИЙ
        // ==========================================
        systemLogs: [],
        logCategories: ['ACTION', 'WARN', 'REPAIR'],
        logSearch: '',
        loadingLogs: false,
        logsWindow: 0,
        logsCount: 0,
        logPage: 1,
        logPageSize: 100,
        logTotal: 0,
        logViewerId: 'viewer_' + Math.random().toString(36).substr(2, 9),
        logAutoRefreshTimer: null,

        // ==========================================
        // 5. ФОРМЫ (ОБЪЕКТЫ И ЧЕКИ КОРРЕКЦИИ)
        // ==========================================
        editForm: { id: null, city: '', name: '', host: '', port: 50578, scheme: 'https', user: 'Admin', password: '', legal_entity: '', address: '', atol_subscription: '', kkt_sn_manual: '' },
        correctionForm: {
            TypeCheck: '2',
            CorrectionType: '0',
            CorrectionBaseName: 'Акт об излишках',
            CorrectionBaseNumber: '42',
            CorrectionBaseDate: new Date().toISOString().split('T')[0],
            TaxVariant: '1',
            CashierName: 'Администратор',
            CashierVATIN: '770000000000',
            ClientAddress: '',
            PlaceMarket: '',
            AddressSettle: '',
            SenderEmail: '',
            ClientInfo: '',
            ClientINN: '',
            ItemName: 'Корректировка выручки',
            ItemQuantity: 1,
            ItemPrice: 1000.00,
            ItemTax: '-1',
            SignMethodCalculation: '4',
            SignCalculationObject: '4',
            MeasureOfQuantity: '0',
            BarCode: '',
            AcceptOnBad: false,
            Cash: 1000.00,
            ElectronicPayment: 0,
            AdvancePayment: 0,
            Credit: 0,
            CashProvision: 0
        },

        // ==========================================
        // 6. ИНИЦИАЛИЗАЦИЯ
        // ==========================================
        async init() {
            window._dashInstance = this;
            this.livePollOnLoad = localStorage.getItem('livePollOnLoad') === 'true';

            // 1. Загружаем сохраненные настройки с сервера
            await this.fetchSettings();

            // 2. Загружаем список объектов и опрашиваем
            await this.loadInitialObjectsAndPoll();

            // 3. Подключаем SSE-слушатель
            this.initSseListener();
        },

        // ==========================================
        // 7. СИНХРОНИЗАЦИЯ НАСТРОЕК
        // ==========================================
        async fetchSettings() {
            try {
                const res = await fetch('/kkm/api/settings');
                const data = await res.json();
                if (data) {
                    this.settings = Object.assign({}, this.settings, data);
                    this.pollInterval = data.poll_interval ?? 300;
                    this.globalPollInterval = data.poll_interval ?? 300;
                }
            } catch (e) {
                console.error("Ошибка загрузки настроек:", e);
            }
        },

        async saveSettings() {
            try {
                const response = await fetch('/kkm/api/settings', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json', 'X-KKM-CSRF': this.csrf() },
                    body: JSON.stringify({...this.settings, confirm_auto_repair: this.confirmAutoRepair === true})
                });
                this.confirmAutoRepair = false;
                if (!response.ok) throw new Error();
            } catch (e) {
                await this.fetchSettings();
                alert('Не удалось сохранить настройки ККМ');
            }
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

        csrf() {
            return document.querySelector('meta[name="kkm-csrf"]')?.content || '';
        },

        async toggleAutoRepair() {
            if (this.settings.auto_repair && !confirm('Разрешить автоматический перезапуск только для явно утверждённых адресов ККМ?')) {
                this.settings.auto_repair = false;
                return;
            }
            this.confirmAutoRepair = this.settings.auto_repair;
            await this.saveSettings();
        },

        async updatePollInterval() {
            if (this.settings) {
                this.settings.poll_interval = parseInt(this.pollInterval);
            }
            await this.saveSettings();
        },

        saveUserPreferences() {
            localStorage.setItem('livePollOnLoad', this.livePollOnLoad);
        },

        // ==========================================
        // 8. SSE ПОТОК (PUSH-СОБЫТИЯ)
        // ==========================================
        initSseListener() {
            try {
                const evtSource = new EventSource('/kkm/api/events');

                evtSource.onmessage = (event) => {
                    const msg = JSON.parse(event.data);

                    // Автообновление вкладки при рестарте сервера
                    if (msg.type === "connected" && msg.build_id) {
                        if (!this.myBuildId) {
                            this.myBuildId = msg.build_id;
                        } else if (this.myBuildId !== msg.build_id) {
                            console.log("Сервер перезапущен, перезагрузка страницы...");
                            window.location.reload();
                        }
                    }

                    // Начало авторемонта 🟣
                    if (msg.type === "repair_started" && msg.data?.obj_id) {
                        const targetObj = this.objects.find(o => o.id === msg.data.obj_id);
                        if (targetObj) targetObj.in_repair = true;
                    }

                    // Завершение авторемонта ⚪
                    if (msg.type === "repair_finished" && msg.data?.obj_id) {
                        const targetObj = this.objects.find(o => o.id === msg.data.obj_id);
                        if (targetObj) targetObj.in_repair = false;
                    }

                    // Старт опроса одной кассы
                    if (msg.type === "poll_started" && msg.data?.obj_id) {
                        const targetObj = this.objects.find(o => o.id === msg.data.obj_id);
                        if (targetObj && !targetObj.in_repair) targetObj.loading = true;
                    }

                    // Старт общего опроса всей сети
                    if (msg.type === "batch_poll_started") {
                        this.objects.forEach(o => { if (!o.in_repair) o.loading = true; });
                        this.batchPolling = true;
                    }

                    // Финиш общего опроса всей сети (Снимаем блокировку кнопки!)
                    if (msg.type === "batch_poll_finished") {
                        this.objects.forEach(o => { o.loading = false; });
                        this.batchPolling = false;
                    }

                    // Обновление статуса объекта
                    if (msg.type === "status_update" && msg.data) {
                        const updatedObj = msg.data;
                        const existing = this.objects.find(o => o.id === updatedObj.id);
                        if (existing) {
                            Object.assign(existing, updatedObj);
                            existing.loading = false;
                        }
                    }

                    // Синхронизация настроек между браузерами
                    if (msg.type === "settings_updated" && msg.data) {
                        this.settings = Object.assign({}, this.settings || {}, msg.data);
                        if (msg.data.poll_interval !== undefined) {
                            this.pollInterval = msg.data.poll_interval;
                            this.globalPollInterval = msg.data.poll_interval;
                        }
                    }
                };
            } catch (e) {
                console.error("SSE Ошибка подключения:", e);
            }
        },

        // ==========================================
        // 9. ОПРОС ОБЪЕКТОВ (ПРОГРЕССИВНЫЙ)
        // ==========================================
        async loadInitialObjectsAndPoll() {
            try {
                const res = await fetch('/kkm/api/objects');
                if (!res.ok) throw new Error('registry unavailable');
                const rawObjs = await res.json();
                if (!Array.isArray(rawObjs)) throw new Error('registry unavailable');
                this.registryWarning = '';
                this.registryLoaded = true;
                this.objects = rawObjs.map(o => ({
                    ...o,
                    loading: false,
                    online: false,
                    in_repair: false,
                    version: 'N/A',
                    uptime: 'N/A',
                    devices: []
                }));
                this.pollAllObjectsProgressive(this.livePollOnLoad);
            } catch (e) {
                this.registryWarning = 'Не удалось загрузить список объектов. Повторите попытку.';
                console.error("Ошибка загрузки объектов", e);
            }
        },

        async pollAllObjectsProgressive(force = false) {
            if (this.batchPolling) return;
            this.batchPolling = true;
            const objects = [...this.objects];
            try {
                for (let i = 0; i < objects.length; i += 10) {
                    const batch = objects.slice(i, i + 10);
                    const params = new URLSearchParams();
                    batch.forEach(obj => {
                        params.append('id', obj.id);
                        obj.loading = true;
                    });
                    if (force) params.set('force', 'true');
                    try {
                        const res = await fetch('/kkm/api/status?' + params.toString());
                        if (!res.ok) throw new Error();
                        const data = await res.json();
                        const byId = new Map(data.map(item => [item.id, item]));
                        batch.forEach(obj => {
                            const result = byId.get(obj.id);
                            if (result) Object.assign(obj, result);
                            else { obj.online = null; obj.error = 'Объект не найден'; }
                        });
                    } catch (e) {
                        batch.forEach(obj => { obj.online = null; obj.error = 'Опрос не завершён'; });
                    } finally {
                        batch.forEach(obj => { obj.loading = false; });
                    }
                }
            } finally {
                this.batchPolling = false;
            }
        },

        async pollSingleObject(obj, force = false) {
            obj.loading = true;
            try {
                const url = `/kkm/api/object/${obj.id}/status` + (force ? '?force=true' : '');
                const res = await fetch(url);
                if (!res.ok) throw new Error();
                const data = await res.json();
                Object.assign(obj, data);
            } catch (e) {
                obj.online = null;
                obj.error = "Ошибка связи";
            } finally {
                obj.loading = false;
            }
        },

        forcePollAll() {
            this.pollAllObjectsProgressive(true);
        },

        // ==========================================
        // 10. СТАТУСЫ, СВЕТОФОР И СЕГМЕНТНЫЙ ПРОГРЕССБАР
        // ==========================================
        getHealthyCount() {
            if (!this.objects || !Array.isArray(this.objects)) return 0;
            return this.objects.filter(o => {
                if (!o.online) return false;
                if (!o.devices || o.devices.length === 0) return true;
                const hasDevError = o.devices.some(d => d.Status === 2 || (d.Error && d.Error.trim() !== '') || String(d.SessionState) === '3');
                return !hasDevError;
            }).length;
        },

        getErrorCount() {
            if (!this.objects || !Array.isArray(this.objects)) return 0;
            return this.objects.filter(o => {
                if (!o.online) return true;
                if (!o.devices) return false;
                const hasDevError = o.devices.some(d => d.Status === 2 || (d.Error && d.Error.trim() !== '') || String(d.SessionState) === '3');
                return hasDevError;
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

        // Цвет круглого светофора в таблице
        getObjectDotClass(obj) {
            if (obj.in_repair) {
                return 'bg-purple-500 shadow-md shadow-purple-500 animate-pulse'; // 🟣 Авторемонт
            }
            if (this.isObjectProblematic(obj)) {
                return 'bg-red-500 shadow-md shadow-red-500 animate-pulse';       // 🔴 Ошибка / Офлайн
            }
            if (this.isObjectClosedShift(obj)) {
                return 'bg-white shadow-md shadow-white/60';                      // ⚪ Смена закрыта
            }
            return 'bg-emerald-400 shadow-md shadow-emerald-400/80';               // 🟢 Смена открыта
        },

        // ЦВЕТА СЕГМЕНТОВ ЛЕНТЫ ТЕЛЕМЕТРИИ (ПРОГРЕССБАРА)
        getSegmentClass(obj) {
            if (obj.loading || obj.in_repair) {
                return 'bg-purple-500 shadow-sm shadow-purple-500 animate-pulse'; // 🟣 Опрашивается прямо сейчас
            }
            if (this.isObjectProblematic(obj)) {
                return 'bg-red-500 shadow-sm shadow-red-500';                      // 🔴 Сбой / Офлайн
            }
            if (this.isObjectClosedShift(obj)) {
                return 'bg-gray-200 shadow-sm shadow-white/40';                    // ⚪ Смена закрыта
            }
            return 'bg-emerald-400 shadow-sm shadow-emerald-400/60';               // 🟢 Смена открыта
        },

        // ПОДСКАЗКА ПРИ НАВЕДЕНИИ НА СЕГМЕНТ ЛЕНТЫ
        getSegmentTooltip(obj, idx) {
            if (!obj) return '';
            let statusText = '🟢 В норме (Смена открыта)';
            if (obj.loading) statusText = '🟣 Опрашивается в данный момент...';
            else if (obj.in_repair) statusText = '🟣 Выполняется авторемонт';
            else if (this.isObjectProblematic(obj)) statusText = '🔴 ' + this.getObjectProblemSummary(obj);
            else if (this.isObjectClosedShift(obj)) statusText = '⚪ Смена закрыта (Норма)';

            return `[#${idx + 1}] ${obj.city} — ${obj.name}\n${statusText}\n(Кликните для фильтрации)`;
        },

        get filteredObjects() {
            const q = (this.searchQuery || this.search || '').toLowerCase().trim();
            if (!q) return this.objects;
            return this.objects.filter(o =>
                (o.city && o.city.toLowerCase().includes(q)) ||
                (o.name && o.name.toLowerCase().includes(q)) ||
                (o.host && o.host.toLowerCase().includes(q)) ||
                (o.error && o.error.toLowerCase().includes(q)) ||
                (this.isObjectProblematic(o) && this.getObjectProblemSummary(o).toLowerCase().includes(q))
            );
        },

        get problematicObjects() {
            return this.objects.filter(o => this.isObjectProblematic(o));
        },

        getObjectProblemSummary(obj) {
            if (!obj.online) {
                return "🚨 Сервер выключен / Все упало (Нет связи)";
            }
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

            if (this.hasError(dev)) {
                return `⚠️ ${name}${num}\nОшибка: ${this.getDeviceErrorText(dev)}\nКликните для подробной информации`;
            }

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
            const order = {
                "Фискальный регистратор": 1,
                "Принтер чеков": 2,
                "Эквайринговый терминал": 3
            };
            return [...devices].sort((a, b) => {
                const rankA = order[a.TypeDevice] || 99;
                const rankB = order[b.TypeDevice] || 99;
                return rankA - rankB;
            });
        },

        // Ссылка с авто-авторизацией
        getKkmWebUrl(obj) {
            if (!obj || !obj.host || obj.connection_error || obj.blocked || !/^[0-9.]+$/.test(obj.host)) return '#';
            return `${obj.scheme === 'https' ? 'https' : 'http'}://${obj.host}:${obj.port || 50578}/`;
        },

        // ==========================================
        // 11. СИСТЕМНЫЙ ЖУРНАЛ
        // ==========================================
        openSystemLogs() {
            this.showSystemLogsModal = true;
            this.logPage = 1;
            this.fetchSystemLogs();

            if (this.logAutoRefreshTimer) clearInterval(this.logAutoRefreshTimer);
            this.logAutoRefreshTimer = setInterval(() => {
                if (this.showSystemLogsModal) {
                    this.fetchSystemLogs();
                }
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
                const offset = (this.logPage - 1) * this.logPageSize;
                const query = new URLSearchParams({
                    viewer_id: this.logViewerId,
                    categories: this.logCategories.join(','),
                    search: this.logSearch,
                    limit: this.logPageSize,
                    offset: offset
                });
                const res = await fetch(`/kkm/api/system/logs?${query.toString()}`);
                const data = await res.json();
                if (data.success) {
                    this.systemLogs = data.logs;
                    this.logsWindow = data.window || 0;
                    this.logsCount = data.count || 0;
                    this.logTotal = data.total || 0;
                    // Если текущая страница оказалась за пределами — подтягиваем к последней
                    const maxPage = Math.max(1, Math.ceil(this.logTotal / this.logPageSize));
                    if (this.logPage > maxPage) {
                        this.logPage = maxPage;
                        this.fetchSystemLogs();
                    }
                }
            } catch (e) {
                console.error('Ошибка загрузки логов:', e);
            } finally {
                this.loadingLogs = false;
            }
        },

        get logTotalPages() {
            return Math.max(1, Math.ceil(this.logTotal / this.logPageSize));
        },

        changeLogPageSize(size) {
            this.logPageSize = parseInt(size) || 100;
            this.logPage = 1;
            this.fetchSystemLogs();
        },

        logNextPage() {
            if (this.logPage < this.logTotalPages) {
                this.logPage++;
                this.fetchSystemLogs();
            }
        },

        logPrevPage() {
            if (this.logPage > 1) {
                this.logPage--;
                this.fetchSystemLogs();
            }
        },

        // При смене поиска/фильтров — сбрасываем на первую страницу
        resetLogPageAndFetch() {
            this.logPage = 1;
            this.fetchSystemLogs();
        },

        async clearLogs() {
            if (!confirm('Очистить весь журнал событий?')) return;
            try {
                await fetch('/kkm/api/system/logs', { method: 'DELETE' });
                this.systemLogs = [];
            } catch (e) {
                alert('Ошибка очистки логов');
            }
        },

        // ==========================================
        // 12. МОДАЛКИ (ФН, СМЕНЫ, ОБЪЕКТЫ)
        // ==========================================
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
                                city: obj.city,
                                name: obj.name,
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

        getShiftStatusText(dev) {
            const state = parseInt(dev?.SessionState, 10);
            return ['⚪ Закрыта', '⚪ Закрыта', '🟢 Открыта', '🔴 Истекла >24ч'][state] || 'Не определён';
        },

        openShiftsModal() {
            const list = [];

            this.objects.forEach(obj => {
                const kktDev = (obj.devices || []).find(d => d.TypeDevice === "Фискальный регистратор");

                let statusText = "🔌 Офлайн";
                let sessionState = null;
                let sessionNumber = null;
                let sessionStart = null;
                let sessionEnd = null;
                let balanceCash = null;

                if (obj.online && kktDev) {
                    sessionState = kktDev.SessionState;
                    sessionNumber = kktDev.SessionNumber;
                    sessionStart = kktDev.SessionStart;
                    sessionEnd = kktDev.SessionEnd;
                    balanceCash = kktDev.BalanceCash !== undefined ? kktDev.BalanceCash : null;

                    statusText = this.getShiftStatusText(kktDev);
                } else if (obj.online && !kktDev) {
                    statusText = "Нет ККТ";
                }

                list.push({
                    id: obj.id,
                    city: obj.city,
                    name: obj.name,
                    host: obj.host,
                    online: obj.online,
                    sessionState: sessionState,
                    sessionNumber: sessionNumber,
                    sessionStart: sessionStart,
                    sessionEnd: sessionEnd,
                    balanceCash: balanceCash,
                    statusText: statusText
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

        async openObjectsModal() {
            await this.openManageModal();
        },

        async openManageObjectsModal() {
            await this.openManageModal();
        },

        async loadManageList() {
            try {
                const res = await fetch('/kkm/api/objects');
                if (!res.ok) throw new Error('registry unavailable');
                this.manageList = await res.json();
            } catch (e) {
                console.error("Ошибка загрузки списка объектов", e);
            }
        },

        resetForm() {
            this.editForm = { id: null, city: '', name: '', host: '', port: 50578, scheme: 'https', user: 'Admin', password: '', legal_entity: '', address: '', atol_subscription: '', kkt_sn_manual: '' };
        },

        editObject(item) {
            this.resetForm();
            Object.assign(this.editForm, item);
        },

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
                    method: method,
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ ...this.editForm, password: this.editForm.password || undefined })
                });
                if (res.ok) {
                    this.resetForm();
                    await this.loadManageList();
                    await this.loadInitialObjectsAndPoll();
                } else {
                    alert("Ошибка при сохранении объекта");
                }
            } catch (e) {
                alert("Ошибка сети: " + e.message);
            }
        },

        async deleteObject(item) {
            if (!confirm(`Удалить объект "${item.city} - ${item.name}" из реестра ККМ?`)) return;
            try {
                const res = await fetch(`/kkm/api/objects/${item.id}`, { method: 'DELETE' });
                if (res.ok) {
                    await this.loadManageList();
                    await this.loadInitialObjectsAndPoll();
                } else {
                    alert("Ошибка удаления");
                }
            } catch (e) {
                alert("Ошибка сети: " + e.message);
            }
        },

        exportBackupJson() {
            const dataStr = "data:text/json;charset=utf-8," + encodeURIComponent(JSON.stringify(this.manageList, null, 2));
            const downloadAnchor = document.createElement('a');
            downloadAnchor.setAttribute("href", dataStr);
            downloadAnchor.setAttribute("download", "objects_without_passwords.json");
            document.body.appendChild(downloadAnchor);
            downloadAnchor.click();
            downloadAnchor.remove();
        },

        async importBackupJson(event, restoreOnly = false) {
            const file = event.target.files[0];
            event.target.value = '';
            if (!file || this.registryImporting) return;
            if (file.size > 64 * 1024 * 1024) {
                alert('Файл слишком большой.');
                return;
            }
            this.registryImporting = true;
            try {
                let importedData;
                try {
                    importedData = JSON.parse(await file.text());
                } catch {
                    alert('Не удалось прочитать JSON. Проверьте формат исходного файла.');
                    return;
                }
                if (!Array.isArray(importedData) || !importedData.length || importedData.length > 10000) {
                    alert('Выберите непустой JSON-файл со списком объектов (до 10 000).');
                    return;
                }
                const explanation = restoreOnly
                    ? 'Восстановление возможно только в пустой реестр.'
                    : 'Текущий список будет заменён. Для новых подключений без пароля потребуется ввести его заново.';
                if (!confirm(`Импортировать ${importedData.length} объектов? ${explanation}`)) return;

                const res = await fetch('/kkm/api/objects/import' + (restoreOnly ? '?restore=1' : ''), {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(importedData)
                });
                if (res.status === 409) {
                    alert('В реестре уже есть объекты. Ничего не перезаписано.');
                    await this.loadInitialObjectsAndPoll();
                    return;
                }
                if (!res.ok) {
                    alert('Не удалось импортировать реестр. Проверьте формат, права доступа и подключение к сайту.');
                    return;
                }
                const result = await res.json();
                await this.loadManageList();
                await this.loadInitialObjectsAndPoll();
                alert(`Импорт завершён. Сохранено объектов: ${result.count}.`);
            } catch {
                alert('Не удалось завершить восстановление. Обновите список перед повторным импортом.');
            } finally {
                this.registryImporting = false;
            }
        },

        // ==========================================
        // 13. УПРАВЛЕНИЕ И ДИАГНОСТИКА ККМ
        // ==========================================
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
            } catch (e) {
                console.error("Ошибка загрузки логов", e);
            } finally {
                this.modalLogs.loading = false;
            }
        },

        async openHistory(obj) {
            this.modalHistory.obj = obj;
            this.modalHistory.rows = [];
            // Автоматически ставим текущую дату (YYYY-MM-DD)
            const today = new Date().toISOString().split('T')[0];
            this.modalHistory.dateFrom = today;
            this.modalHistory.dateTo = today;
            this.modalHistory.loading = true;
            this.modalHistory.show = true;

            try {
                const res = await fetch(`/kkm/api/object/${obj.id}/history`);
                const data = await res.json();
                this.modalHistory.rows = data.rows || [];
            } catch (e) {
                console.error("Ошибка журнала", e);
            } finally {
                this.modalHistory.loading = false;
            }
        },

        // 1. Точное извлечение суммы из ячейки (поддержка формата "2 000,00" и "2000.00")
        parseCellAmount(cellValue) {
            if (!cellValue) return 0;
            // Убираем пробелы, меняем запятую на точку
            const clean = String(cellValue).replace(/\s+/g, '').replace(',', '.');
            const match = clean.match(/(\d+(?:\.\d{1,2})?)/);
            return match ? parseFloat(match[1]) : 0;
        },

        // 2. Определение времени в секундах
        parseRowTimestamp(row) {
            if (!row || !row[0]) return 0;
            const match = String(row[0]).match(/(\d{2})\.(\d{2})\.(\d{4})\s+(\d{2}):(\d{2}):(\d{2})/);
            if (!match) return 0;
            const d = new Date(`${match[3]}-${match[2]}-${match[1]}T${match[4]}:${match[5]}:${match[6]}`);
            return isNaN(d.getTime()) ? 0 : d.getTime() / 1000;
        },

       // 1. АЛГОРИТМ СТРОГОГО СОПОСТАВЛЕНИЯ 1-К-1 (ПОИСК ДУБЛЕЙ И ПОТЕРЯННЫХ ЧЕКОВ)
        buildHistoryPairsMap(rows) {
            if (!rows || rows.length <= 1) return {};

            // Парсим все операции
            const items = [];
            rows.slice(1).forEach((row, idx) => {
                const rowIndex = idx + 1;
                const opName = (row[3] || '').toLowerCase();
                const fullText = row.join(' ').toLowerCase();

                const isCard = opName.includes('эквайринг') || opName.includes('paymentcard') || opName.includes('оплата по');
                const isCheck = opName.includes('чек') || opName.includes('registercheck');
                const isFailed = fullText.match(/(ошибка|отказ|crach|error|не подключен)/);

                const time = this.parseRowTimestamp(row);
                const checkAmt = this.parseCellAmount(row[4]); // Колонка 4: ЧЕКИ
                const cardAmt = this.parseCellAmount(row[5]);  // Колонка 5: ОПЛАТЫ

                items.push({
                    rowIndex,
                    row,
                    time,
                    isCard: isCard && !isFailed,
                    isCheck,
                    isFailed,
                    checkAmt,
                    cardAmt,
                    matchedWith: null,
                    status: 'neutral'
                });
            });

            const checks = items.filter(i => i.isCheck && i.checkAmt > 0);
            const cards = items.filter(i => i.isCard && i.cardAmt > 0);

            // Связываем каждый чек СТРОГО С ОДНОЙ ближайшей оплатой картой
            checks.forEach(check => {
                let bestCard = null;
                let minDiff = 999999;

                cards.forEach(card => {
                    // Ищем еще НЕ занятую оплату с ТАКОЙ ЖЕ суммой в пределах 120 сек
                    if (!card.matchedWith && Math.abs(card.cardAmt - check.checkAmt) < 0.01) {
                        const diff = Math.abs(card.time - check.time);
                        if (diff <= 120 && diff < minDiff) {
                            minDiff = diff;
                            bestCard = card;
                        }
                    }
                });

                if (bestCard) {
                    check.matchedWith = bestCard.rowIndex;
                    check.status = 'check_card'; // 🟢 Чек по безналу (связан)
                    bestCard.matchedWith = check.rowIndex;
                    bestCard.status = 'card_ok'; // 🟢 Оплата по карте (закрыта чеком)
                } else {
                    check.status = 'check_cash'; // 🟡 Наличный / Одиночный чек
                }
            });

            // Все оставшиеся оплаты по карте БЕЗ пары — это 100% АНОМАЛИИ (Дубли или списания без чека!)
            cards.forEach(card => {
                if (!card.matchedWith) {
                    card.status = 'card_anomaly'; // 🔴 КРАСНЫЙ ДУБЛЬ!
                }
            });

            const resultMap = {};
            items.forEach(item => {
                resultMap[item.rowIndex] = item;
            });
            return resultMap;
        },

        // 2. Цветовое тонирование на основе карты связок 1-к-1
        getHistoryRowStyle(row, rowIndex, allRows) {
            if (!row || rowIndex === 0) return '';

            // Кэшируем связки для текущего набора строк
            if (!this._historyPairsCache || this._historyPairsCacheRows !== allRows) {
                this._historyPairsCache = this.buildHistoryPairsMap(allRows);
                this._historyPairsCacheRows = allRows;
            }

            const item = this._historyPairsCache[rowIndex];
            if (!item) return 'hover:bg-gray-800/40 text-gray-300';

            // 🟢 Успешная пара 1-к-1
            if (item.status === 'card_ok' || item.status === 'check_card') {
                return 'bg-emerald-500/10 hover:bg-emerald-500/20 border-l-4 border-emerald-400 text-gray-100';
            }

            // 🔴 АНОМАЛИЯ (Дубль списания или списание без чека!)
            if (item.status === 'card_anomaly') {
                return 'bg-red-500/20 hover:bg-red-500/30 border-l-4 border-red-500 text-red-200 font-semibold';
            }

            // 🟡 ЧИСТЫЙ НАЛ / Одиночный чек
            if (item.status === 'check_cash') {
                return 'bg-amber-500/10 hover:bg-amber-500/20 border-l-4 border-amber-400 text-amber-100';
            }

            return 'hover:bg-gray-800/40 text-gray-300';
        },

        // 4. Корректный финансовый подсчет по точным колонкам
        getHistoryTotals() {
            const rows = this.filteredHistoryRows();
            if (!rows || rows.length <= 1) return { checksSum: '0,00', cardSum: '0,00', cashSum: '0,00', count: 0 };

            let checksSum = 0;
            let cardSum = 0;
            let checkCount = 0;

            rows.slice(1).forEach(row => {
                const opName = (row[3] || '').toLowerCase();
                const checkAmt = this.parseCellAmount(row[4]); // Колонка 4: ЧЕКИ
                const cardAmt = this.parseCellAmount(row[5]);  // Колонка 5: ОПЛАТЫ

                // Если это чек продажи
                if (opName.includes('чек') || opName.includes('registercheck') || checkAmt > 0) {
                    checksSum += checkAmt;
                    checkCount++;
                }

                // Если это успешная оплата по карте
                if ((opName.includes('эквайринг') || cardAmt > 0) && !row.join(' ').toLowerCase().match(/(ошибка|отказ)/)) {
                    cardSum += cardAmt;
                }
            });

            const cashSum = Math.max(0, checksSum - cardSum);

            // Форматируем с пробелами тысяч (например: 148 500,00 ₽)
            const fmt = (num) => num.toLocaleString('ru-RU', { minimumFractionDigits: 2, maximumFractionDigits: 2 });

            return {
                checksSum: fmt(checksSum),
                cardSum: fmt(cardSum),
                cashSum: fmt(cashSum),
                count: checkCount
            };
        },

        async toggleAll(obj, state) {
            const actionName = state ? "ВКЛЮЧИТЬ" : "ОТКЛЮЧИТЬ";
            if (!confirm(`Вы уверены, что хотите ${actionName} все устройства на объекте ${obj.name}?`)) return;

            obj.loading = true;
            try {
                const res = await fetch(`/kkm/api/object/${obj.id}/toggle-all?state=${state}`, { method: 'POST', headers: {'X-KKM-CSRF': this.csrf()} });
                const data = await res.json();
                if (data.success) {
                    await this.pollSingleObject(obj, true);
                } else {
                    alert("Ошибка выполнения: " + (data.error || "Сервер отклонил команду"));
                }
            } catch (e) {
                alert("Ошибка сети: " + e.message);
            } finally {
                obj.loading = false;
            }
        },

        async rebootKkm(obj) {
            if (!confirm(`Вы действительно хотите ПЕРЕЗАПУСТИТЬ KKM Server на объекте ${obj.name}?`)) return;
            obj.loading = true;
            try {
                const res = await fetch(`/kkm/api/object/${obj.id}/reboot`, { method: 'POST', headers: {'X-KKM-CSRF': this.csrf()} });
                const data = await res.json();
                if (data.success) {
                    alert(`Команда перезапуска отправлена на ${obj.name}`);
                    setTimeout(async () => {
                        await this.pollSingleObject(obj, true);
                        obj.loading = false;
                    }, 4000);
                } else {
                    alert("Ошибка перезапуска: " + (data.error || "Сервер не ответил"));
                    obj.loading = false;
                }
            } catch (e) {
                alert("Ошибка сети: " + e.message);
                obj.loading = false;
            }
        },

        // ==========================================
        // 14. ЧЕКИ КОРРЕКЦИИ 54-ФЗ
        // ==========================================
        openCorrectionModal(obj, dev) {
            if (!dev) {
                alert("На этом объекте нет подключенного АТОЛ!");
                return;
            }
            this.modalCorrection.obj = obj;
            this.modalCorrection.dev = dev;
            this.modalCorrection.previewJson = '';
            this.modalCorrection.show = true;
        },

        isCorrectionType() {
            return [2, 3, 12, 13].includes(Number(this.correctionForm.TypeCheck));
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
                Password: "",
                IsFiscalCheck: true,
                TypeCheck: parseInt(f.TypeCheck),
                TaxVariant: parseInt(f.TaxVariant),
                CashierName: f.CashierName,
                CashierVATIN: f.CashierVATIN
            };

            if (this.isCorrectionType()) {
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
                Name: f.ItemName,
                Price: price,
                Quantity: qty,
                Amount: amount,
                Tax: parseInt(f.ItemTax),
                SignMethodCalculation: parseInt(f.SignMethodCalculation),
                SignCalculationObject: parseInt(f.SignCalculationObject),
                MeasureOfQuantity: parseInt(f.MeasureOfQuantity)
            };

            if (f.BarCode) {
                registerItem.BarCode = f.BarCode;
                registerItem.AcceptOnBad = f.AcceptOnBad;
            }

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

        // ==========================================
        // 15. ФОРМАТТЕРЫ ДАТ И ТАБЛИЦ
        // ==========================================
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

// Освобождение ОЗУ на бэкенде при закрытии вкладки браузера
window.addEventListener('beforeunload', () => {
    const viewerId = window._dashInstance?.logViewerId;
    if (viewerId && window._dashInstance.showSystemLogsModal) {
        const body = new Blob([JSON.stringify({ viewer_id: viewerId })], {type: 'application/json'});
        navigator.sendBeacon('/kkm/api/system/logs/viewer/close', body);
    }
});

# IT Inventory + Apache Guacamole в Docker на Arch Linux

Это инструкция для локальной сети (LAN). На Arch остаются Docker Engine, Compose, браузер и при необходимости инструменты обслуживания. Python, Gunicorn, PostgreSQL, Apache Guacamole, guacd и Nginx запускаются в контейнерах. Рабочий адрес единственный:

- IT Inventory: `https://<LAN_HOST>:8443/`
- Guacamole: `https://<LAN_HOST>:8443/guacamole/`

Например, для адреса **своего** сервера 192.0.2.20 обе ссылки будут с этим IP. Подставьте реальный IP или локальное DNS-имя; пример не является готовым адресом вашего сервера.

Порт 8443 привязан только к указанному IPv4-интерфейсу сервера. Сервисные порты 8000 и 8081 остаются на loopback (127.0.0.1) для локальной диагностики; 5432, 4822 и контейнерный 8080 не публикуются наружу. Guacamole соединяется с guacd и БД по выделенным контейнерным сетям, приложение — с собственной PostgreSQL. Внешний HTTPS-шлюз видит только приложение и веб-часть Guacamole.

**Не пробрасывайте этот порт из Интернета.** Разрешайте доступ лишь нужным сотрудникам и доверенной сети; для доступа извне используйте организационный VPN и отдельную политику доступа. Для guacd ограничьте исходящий доступ только управляемыми узлами и разрешёнными SSH/RDP/VNC-портами на уровне корпоративного межсетевого экрана. Контейнер приложения использует отдельную сеть app_egress_network для разрешённого исходящего доступа к LAN; ARP-обнаружение внутри bridge видит контейнерную сеть, а не физический сегмент хоста. Не включайте privileged или host network ради обнаружения. Не считайте сам факт Docker-изоляции защитой от любого сетевого адреса. Docker управляет собственными правилами публикации портов, поэтому одного обычного правила host INPUT может быть недостаточно. Проверяйте доступность из разрешённой и запрещённой сети; не открывайте Docker API.

Если у вас уже есть данные в PostgreSQL, **прочитайте раздел о переносе до первого запуска приложения**. Создание новой базы и перенос существующей — разные сценарии. Не запускайте приложение на пустой БД перед восстановлением.

## 1. Установить Docker на Arch

В терминале Bash:

```bash
sudo pacman -Syu docker docker-compose docker-buildx openssl curl git
sudo systemctl enable --now docker.service
sudo docker version
sudo docker compose version
sudo docker compose up --help | grep -- --wait
sudo docker run --rm hello-world
```

Используйте актуальный Docker Engine **28.0 или выше** (в более старых версиях публикация на localhost имела особенность доступности из той же L2-сети) и актуальный Compose plugin с поддержкой `--wait` и `service_completed_successfully`. На Arch не выполняйте частичное обновление пакетов вместо `pacman -Syu`.

В командах ниже используется `sudo docker`, чтобы не выдавать группе `docker` постоянный root-эквивалентный доступ. Если у вас уже настроен доверенный доступ к Docker без sudo, можно его не писать. Не открывайте Docker socket по сети.

Перейдите в каталог проекта на нужной ветке с этими Compose-файлами. Для уже существующей установки не переключайте рабочую копию на новую версию до сохранения резервных копий. Для новой установки, например:

```bash
git clone --branch chat https://github.com/mifik43/it-inventory.git
cd it-inventory
```

Если GitHub запрашивает доступ, используйте свой обычный способ аутентификации. Не вставляйте токены в URL репозитория.

## 2. Выбрать адрес и создать сертификат LAN HTTPS

Нужны сертификат с SAN выбранного IP/имени и сертификат доверенного центра (CA). Для корпоративной сети лучше взять сертификат у администратора вашей PKI. Если такого центра нет, можно создать собственный локальный CA для этого сервера и доверенных устройств.

Сначала узнайте адрес:

```bash
ip -br -4 addr show
```

Укажите реальный адрес интерфейса Arch. Если используете DNS-имя, оно должно разрешаться в этот IP у всех клиентов. Один адрес в браузере означает один origin для сессий, чата и Guacamole. Не используйте `0.0.0.0` или имя с портом/протоколом.

```bash
LAN_BIND_IP='192.0.2.20'   # ЗАМЕНИТЬ на IPv4 вашего Arch
LAN_HOST="$LAN_BIND_IP"     # либо, например, inventory.company.lan
CA_DIR="$HOME/.local/share/it-inventory-ca"
TLS_DIR="$HOME/.local/share/it-inventory-tls"
umask 077
mkdir -p "$CA_DIR" "$TLS_DIR"
chmod 700 "$CA_DIR" "$TLS_DIR"
```

Следующий блок создаёт новый CA. Выполните его **один раз**; если CA уже существует, не перезаписывайте его. Придумайте пароль для ключа CA и храните его отдельно. Этот ключ нужен только для подписи сертификатов; не передавайте его в Docker, браузеры или Git.

```bash
[ ! -e "$CA_DIR/ca.key" ] && [ ! -e "$CA_DIR/ca.crt" ] && \
openssl req -x509 -newkey rsa:3072 -sha256 -days 3650 \
  -keyout "$CA_DIR/ca.key" -out "$CA_DIR/ca.crt" \
  -subj '/CN=IT Inventory LAN CA' \
  -addext 'basicConstraints=critical,CA:TRUE,pathlen:0' \
  -addext 'keyUsage=critical,keyCertSign,cRLSign'
```

Теперь сгенерируйте серверный ключ и запрос на сертификат. Если серверный ключ/сертификат уже есть, сначала сохраните их и не перезаписывайте при обычном перезапуске.

```bash
case "$LAN_HOST" in
  *[!0-9.]*) SAN="DNS:$LAN_HOST" ;;
  *) SAN="IP:$LAN_HOST" ;;
esac
openssl req -new -newkey rsa:2048 -nodes \
  -keyout "$TLS_DIR/server.key" -out "$TLS_DIR/server.csr" \
  -subj "/CN=$LAN_HOST" -sha256
cat > "$TLS_DIR/server.ext" <<EXT
basicConstraints=critical,CA:FALSE
keyUsage=critical,digitalSignature,keyEncipherment
extendedKeyUsage=serverAuth
subjectAltName=$SAN
EXT
openssl x509 -req -in "$TLS_DIR/server.csr" \
  -CA "$CA_DIR/ca.crt" -CAkey "$CA_DIR/ca.key" -CAcreateserial \
  -out "$TLS_DIR/server.crt" -days 365 -sha256 -extfile "$TLS_DIR/server.ext"
chmod 600 "$TLS_DIR/server.key"
openssl verify -CAfile "$CA_DIR/ca.crt" "$TLS_DIR/server.crt"
openssl x509 -in "$TLS_DIR/server.crt" -noout -dates -ext subjectAltName
```

Передайте на доверенные клиентские устройства только **публичный** `ca.crt`; проверяйте его отпечаток по независимому доверенному каналу:

```bash
openssl x509 -in "$CA_DIR/ca.crt" -noout -sha256 -fingerprint
```

На Arch-клиенте импортируйте CA в системное хранилище:

```bash
sudo trust anchor --store /путь/к/ca.crt
```

Если конкретный браузер использует собственное хранилище (например, отдельный профиль Firefox), импортируйте публичный CA в настройках доверенных центров сертификации этого браузера. Перезапустите браузер. На других клиентских ОС используйте управляемый импорт доверенного корневого CA вашей организации. Не обходите предупреждение сертификата: WebRTC/чат и другие браузерные возможности требуют доверенного HTTPS. После окончания срока действия серверного сертификата подпишите новый с тем же SAN и пересоздайте `lan-gateway`; CA менять не нужно.

## 3. Секреты и настройки

Для **чистой новой установки** создайте `.env` в корне проекта. Запустите этот блок только если файла ещё нет; если он существует, отредактируйте его локально и сохраните текущие ключи. Команды записывают случайные секреты в защищённый файл, не выводя их на экран.

```bash
umask 077
if [ -e .env ]; then
  echo 'Файл .env уже существует — не перезаписываем. Отредактируйте его локально.'
else
  {
    printf 'POSTGRES_USER=postgres\n'
    printf 'POSTGRES_DB=it_inventory\n'
    printf 'POSTGRES_PASSWORD=%s\n' "$(openssl rand -hex 24)"
    printf 'APP_POSTGRES_USER=inventory_app\n'
    printf 'APP_POSTGRES_PASSWORD=%s\n' "$(openssl rand -hex 32)"
    printf 'BACKUP_POSTGRES_USER=inventory_backup\n'
    printf 'SECRET_KEY=%s\n' "$(openssl rand -hex 32)"
    printf 'INITIAL_ADMIN_PASSWORD=%s\n' "$(openssl rand -hex 16)"
    printf 'PASSWORD_VAULT_KEY=%s\n' "$(openssl rand -base64 32 | tr '+/' '-_')"
    printf 'CHAT_KEY_ENCRYPTION_KEY=%s\n' "$(openssl rand -base64 32 | tr '+/' '-_')"
    printf 'GUACAMOLE_POSTGRES_PASSWORD=%s\n' "$(openssl rand -hex 24)"
    printf 'GUACAMOLE_JSON_SECRET_KEY=%s\n' "$(openssl rand -hex 16)"
    printf 'LAN_BIND_IP=%s\nLAN_HOST=%s\n' "$LAN_BIND_IP" "$LAN_HOST"
    printf 'LAN_TLS_CERT=%s/server.crt\nLAN_TLS_KEY=%s/server.key\n' "$TLS_DIR" "$TLS_DIR"
    printf 'PUBLIC_ORIGIN=https://%s:8443\n' "$LAN_HOST"
    printf 'GUACAMOLE_PUBLIC_URL=https://%s:8443/guacamole/\n' "$LAN_HOST"
    printf 'SESSION_COOKIE_SECURE=true\nKKM_POLLER_ENABLED=false\nBACKUP_STATUS_DIR=./backup-status\nMONITOR_WATCHDOG=true\n'
  } > .env
fi
chmod 600 .env
mkdir -p backup-status
chmod 755 backup-status
```

Сверьте с `.env.example`. `LAN_TLS_CERT` и `LAN_TLS_KEY` — абсолютные пути к **двум конкретным файлам**, не к каталогу; CA private key никогда не монтируется. Overlay принудительно устанавливает оба публичных URL из `LAN_HOST` и безопасную cookie-сессию. При смене IP/DNS нужно одновременно изменить `LAN_HOST`, SAN, настройки URL и при необходимости `LAN_BIND_IP`.

Пароль Guacamole PostgreSQL отличается от пароля Inventory PostgreSQL. JSON-ключ Guacamole — ровно 32 шестнадцатеричных символа, один и тот же у приложения и сервера; Fernet-ключи хранилища и чата независимы. Не используйте значения из примеров в работе.

Для **переноса** используйте защищённую копию существующих `SECRET_KEY`, `PASSWORD_VAULT_KEY`, `CHAT_KEY_ENCRYPTION_KEY`, `POSTGRES_USER` и остальных действующих параметров. Если настроен Web Push, сохраните также `CHAT_VAPID_PRIVATE_KEY` / `CHAT_VAPID_SUBJECT`. Если уже работает Guacamole, сохраните её JSON-ключ и её БД отдельно. Замена ключа не расшифрует старые пароли, чат или резервные данные. `INITIAL_ADMIN_PASSWORD` используется только для совершенно пустой базы; настройка не меняет пароль установленных пользователей.

Не коммитьте `.env`, закрытые ключи, дампы, архивы вложений или логи; не пересылайте их в чат. Храните зашифрованные резервные копии секретов отдельно от PostgreSQL. Не публикуйте вывод `docker compose config` или `docker inspect` с переменными среды; для проверки используйте тихий режим:

```bash
sudo docker compose -f docker-compose.yml -f docker-compose.guacamole.yml -f docker-compose.lan.yml config --quiet
```

## 4. Первый запуск Guacamole (до открытия LAN)

Для новой Guacamole сначала запустите только её компоненты на 127.0.0.1, **не шлюз LAN**:

```bash
sudo docker compose -f docker-compose.yml -f docker-compose.guacamole.yml up -d --wait --wait-timeout 240 guacamole
sudo docker compose -f docker-compose.yml -f docker-compose.guacamole.yml ps -a
```

`guac-init` создаёт SQL и завершается с кодом 0 — это нормально. PostgreSQL Guacamole инициализирует новую БД из SQL только один раз. Не удаляйте её данные при последующих запусках.

На самом Arch откройте `http://127.0.0.1:8081/guacamole/`. Если Arch без графической оболочки и у вас уже есть разрешённый SSH-доступ к нему, на своём компьютере поднимите туннель:

```bash
ssh -N -L 127.0.0.1:8081:127.0.0.1:8081 ваш_пользователь@ваш_сервер
```

Затем откройте тот же localhost-адрес в своём браузере. Это временный локальный административный доступ или SSH-туннель, не привычный адрес приложения. Для новой БД Guacamole штатный вход `guacadmin` / `guacadmin`. Сразу после входа откройте верхнее меню пользователя → Settings → Preferences → Change Password (или Settings → Users → ваш пользователь) и задайте собственный уникальный пароль. Выйдите и проверьте новый пароль. Не выставляйте LAN-шлюз до смены этого пароля; если БД существующая, используйте уже настроенный аккаунт. Не создавайте обычным сотрудникам права администратора Guacamole.

## 5. Запустить весь стек

Если вы переносите старую БД, сначала выполните **раздел 7** и только потом эту команду.

```bash
sudo docker compose -f docker-compose.yml -f docker-compose.guacamole.yml -f docker-compose.lan.yml up -d --build --wait --wait-timeout 240
sudo docker compose -f docker-compose.yml -f docker-compose.guacamole.yml -f docker-compose.lan.yml ps -a
sudo docker compose -f docker-compose.yml -f docker-compose.guacamole.yml -f docker-compose.lan.yml exec -T lan-gateway nginx -t -q
```

При первом старте ожидайте создание и настройку томов, инициализацию PostgreSQL, миграции и открытие HTTPS. Одноразовые `guac-init` и `app-data-init` должны завершиться успешно. Долгоживущие приложения должны быть running/healthy.

Проверьте HTTPS с доверенным CA с сервера или клиента (не используйте `curl -k`):

```bash
curl --cacert "$CA_DIR/ca.crt" -fsS "https://$LAN_HOST:8443/healthz"
curl --cacert "$CA_DIR/ca.crt" -fsS -o /dev/null -w '%{http_code}\n' "https://$LAN_HOST:8443/guacamole/"
```

Вторая команда должна вернуть 200. Если проверяете с другого устройства, укажите путь к **копии публичного** CA и выбранное LAN-имя. Проверьте порты:

```bash
sudo docker compose -f docker-compose.yml -f docker-compose.guacamole.yml -f docker-compose.lan.yml ps
sudo ss -ltn | grep -E ':(8443|8000|8081|5432|4822|8080)\b'
```

Compose-публикация должна показывать только заданный IP:8443, 127.0.0.1:8000 и 127.0.0.1:8081. У Docker может быть собственная маршрутизация/NAT, поэтому дополнительно проверяйте доступ с другой машины. Системные службы Arch, если они уже установлены, могут иметь собственные порты, независимо от Compose.

### Проверка через интерфейс

1. Откройте `https://<LAN_HOST>:8443/` в браузере с доверенным CA. Для пустой БД пользователь Inventory — `admin`; пароль берётся из локального `.env` (`INITIAL_ADMIN_PASSWORD`). Войдите и смените пароль на уникальный. Для восстановленной БД используйте существующие данные входа.
2. Убедитесь, что QR, чат, документы, вложения и хранилище открываются и перезагрузка сохраняет сессию. Восстановив БД, проверьте несколько знакомых документов и расшифровку доступных вам паролей/чатов, не пересылая секреты.
3. Откройте Оборудование → Подключения · RDP, SSH, VNC. Настройте разрешённое подключение к вашему тестовому управляемому устройству, используя существующие роли/права, подтверждённый адрес, порт и при необходимости пароль или ключ. Для SSH/RDP проверьте ключ узла/отпечаток из доверенного источника.
4. Нажмите «Подключиться». Сеанс должен открываться отдельной вкладкой того же HTTPS origin, через `/guacamole/`; отдельные пароли администраторов Guacamole и Inventory не должны использоваться вместо разрешённых данных целевого устройства. Убедитесь, что соединение с тестовым узлом реально работает и закрывается.
5. Если браузер показывает ошибку Guacamole, проверьте отдельный JSON-ключ (он должен совпадать у Inventory и Guacamole), адрес, доверие CA и доступность **целевого устройства из сети guacd**, а не только с Arch. Не отключайте проверку идентичности хоста ради подключения. Готовность конфигурации не означает, что удалённый узел доступен.

Nginx передаёт WebSocket Upgrade и обеспечивает HTTPS, отключает access log с URI/query на шлюзе, выставляет no-referrer и no-store для Guacamole. Не копируйте URL удалённого запуска, cookie, заголовок Authorization, данные формы или содержимое логов с токенами. Не включайте debug/access logs для этих маршрутов без отдельного защищённого процесса диагностики.

## 6. Остановить и обновить

```bash
sudo docker compose -f docker-compose.yml -f docker-compose.guacamole.yml -f docker-compose.lan.yml stop
# Повторный запуск:
sudo docker compose -f docker-compose.yml -f docker-compose.guacamole.yml -f docker-compose.lan.yml up -d --build --wait --wait-timeout 240
```

Используйте тот же каталог, Compose project name и `.env`. Именованные тома сохраняются при обычной остановке/пересоздании контейнера. При обновлении существующего Docker-проекта сохраните его имя (postgres_data и inventory_instance останутся прежними). До первого пересоздания старого app сохраните содержимое writable layer, особенно /app/static/uploads, /app/templates/kkm/kkm_data и /app/templates/kkm/logs, если они ещё не были в томах (см. 7.1). Новый inventory_uploads заслонит старые файлы в слое контейнера. Переносите архив только в новый пустой том; если он уже содержит данные, сначала сверяйте и не перезаписывайте автоматически. Никогда не используйте `down -v`, `volume rm`, `system prune --volumes` или очистку каталога данных как обычный способ обновления. Перед git pull/обновлением образов сделайте проверенный дамп БД, вложений и резервную копию секретов. Если меняете major PostgreSQL/Guacamole, следуйте соответствующей инструкции обновления; простой запуск новой major-версии на старом каталоге данных не является миграцией.

## 7. Перенос существующей PostgreSQL без потери данных

Это отдельный сценарий для существующего IT Inventory (PostgreSQL, не SQLite). Целевой образ использует PostgreSQL 15. Уточните major исходного сервера и `pg_dump --version`; для 15 используйте совместимый клиент, не переносите автоматически базу с более новой major-версии на старую. Если исходная БД новее 15 или содержит нестандартные расширения/внешние tablespace, остановитесь на этом шаге и сначала подготовьте совместимый целевой сервер. Не копируйте сырой каталог PGDATA между разными версиями.

### 7.1 Сохранить исходные данные

Остановите запись в старый Inventory (само приложение, фоновые задачи и все другие писатели), но не удаляйте его, БД или файлы. PostgreSQL оставьте доступной для дампа. Создайте защищённый каталог вне репозитория:

```bash
umask 077
BACKUP_DIR="$HOME/it-inventory-migration-$(date +%Y%m%d-%H%M%S)"
mkdir -p "$BACKUP_DIR"
chmod 700 "$BACKUP_DIR"
```

Если старая PostgreSQL стоит непосредственно на Arch и обслуживается системным пользователем postgres, следующий пример использует локальный peer-доступ. Если она настроена иначе, используйте уже существующую авторизацию пользователя, имеющего право сделать полный дамп; не меняйте `pg_hba.conf` на trust:

```bash
sudo -u postgres psql -d it_inventory -Atc 'SHOW server_version;'
sudo -u postgres pg_dump -Fc -d it_inventory > "$BACKUP_DIR/it_inventory.dump"
test -s "$BACKUP_DIR/it_inventory.dump"
pg_restore --list "$BACKUP_DIR/it_inventory.dump" >/dev/null
```

Если исходная БД уже в Compose, выполняйте эти команды в **старом** каталоге с исходным набором Compose-файлов (пример для имени сервиса postgres):

```bash
sudo docker compose stop app
sudo docker compose exec -T postgres sh -ec 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Atc "SHOW server_version;"'
sudo docker compose exec -T postgres sh -ec 'exec pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' > "$BACKUP_DIR/it_inventory.dump"
test -s "$BACKUP_DIR/it_inventory.dump"
sudo docker compose exec -T postgres pg_restore --list < "$BACKUP_DIR/it_inventory.dump" >/dev/null
```

Убедитесь, что все команды завершились с кодом 0. Дамп содержит конфиденциальную информацию, включая зашифрованные данные. Храните его защищённо. Проверка оглавления не заменяет тестового восстановления.

Сохраните исходные файлы отдельно: `instance/` (включая документы, аватары, файлы хранилища и Helpdesk), `static/uploads/` (в том числе вложения, старые загрузки базы знаний и фото учёта времени), а также настройки и журналы KKM, если они нужны. SQL-дамп сам по себе их не содержит. Для старого нативного запуска, если каталоги существуют:

```bash
OLD_PROJECT='/абсолютный/путь/к/старому/it-inventory'
if [ -d "$OLD_PROJECT/instance" ]; then
  tar -C "$OLD_PROJECT/instance" -cf "$BACKUP_DIR/instance.tar" .
fi
if [ -d "$OLD_PROJECT/static/uploads" ]; then
  tar -C "$OLD_PROJECT/static/uploads" -cf "$BACKUP_DIR/uploads.tar" .
fi
if [ -d "$OLD_PROJECT/templates/kkm/kkm_data" ]; then
  tar -C "$OLD_PROJECT/templates/kkm/kkm_data" -cf "$BACKUP_DIR/kkm-data.tar" .
fi
if [ -d "$OLD_PROJECT/templates/kkm/logs" ]; then
  tar -C "$OLD_PROJECT/templates/kkm/logs" -cf "$BACKUP_DIR/kkm-logs.tar" .
fi
```

Если приложение уже было в Docker, скопируйте файлы **до** пересоздания/удаления контейнера — старые uploads могли храниться в его writable layer. Из старого Compose-каталога после остановки приложения:

```bash
OLD_CONTAINER="$(sudo docker compose ps -a -q app)"
test -n "$OLD_CONTAINER"
mkdir -p "$BACKUP_DIR/instance-files" "$BACKUP_DIR/upload-files"
sudo docker cp "$OLD_CONTAINER:/app/instance/." "$BACKUP_DIR/instance-files/"
sudo docker cp "$OLD_CONTAINER:/app/static/uploads/." "$BACKUP_DIR/upload-files/"
sudo tar -C "$BACKUP_DIR/instance-files" -cf - . > "$BACKUP_DIR/instance.tar"
sudo tar -C "$BACKUP_DIR/upload-files" -cf - . > "$BACKUP_DIR/uploads.tar"
```

Если каталог в старой версии отсутствует, подтвердите это отдельно, а не игнорируйте ошибки копирования существующего каталога. Аналогично сохраните старые `/app/templates/kkm/kkm_data` и `/app/templates/kkm/logs`, если они ещё не перенесены в instance. Если копирование тома из контейнера недоступно, архивируйте именно исходный том через разрешённый контейнер обслуживания, не удаляя оригинал.

Сохраните существующие секреты из раздела 3 в защищённую резервную копию. Сохраняйте также отдельную БД Guacamole, если она уже используется: PostgreSQL Inventory и Guacamole — разные базы. При миграции существующей Guacamole нужно сохранить её исходный том, пользователей, подключения и JSON-ключ; не заменяйте существующую БД свежей инициализацией. Для переноса Guacamole на другой сервер необходим отдельный согласованный dump/restore с учётом её версии схемы.

### 7.2 Восстановить в новую пустую БД контейнера

В **новом** checkout с новой конфигурацией `.env` сохраните ключи старой установки и задайте LAN-параметры, новые отдельные учётные данные Guacamole для чистой Guacamole. Имя PostgreSQL Inventory оставьте `it_inventory`. Укажите отдельное уникальное `COMPOSE_PROJECT_NAME` в новом `.env` (например, `it-inventory-migrated-20261225`), чтобы старые тома не были затронуты. Убедитесь, что переменная с таким именем не переопределена извне.

Проверьте, что целевые тома действительно ещё не существуют. Подставьте ровно новое имя проекта, указанное в `.env`:

```bash
NEW_PROJECT='it-inventory-migrated-20261225'
for volume in postgres_data inventory_instance inventory_uploads; do
  if sudo docker volume inspect "${NEW_PROJECT}_${volume}" >/dev/null 2>&1; then
    echo "Том уже существует: ${NEW_PROJECT}_${volume}. Остановитесь и выберите новый проект."
  fi
done
```

При любых найденных томах не продолжайте восстановление автоматически. Если старая Docker-установка заняла сервисные порты 8000/8081, остановите соответствующие старые сервисы после проверки резервных копий или используйте отдельный Docker-хост. Не удаляйте старые контейнеры и тома ради разрешения конфликта; новые Compose-сервисы используют отдельные project-имена. Нативный старый PostgreSQL может оставаться запущенным для отката, если он защищён локальным доступом: новый не публикует порт 5432 на хост. После проверки переноса остановите ненужную старую службу штатно, сохранив её файлы данных.

Запускайте **только** новую PostgreSQL, не приложение. Все последующие команды выполняйте из нового checkout, с неизменным project name. Например:

```bash
sudo docker compose -f docker-compose.yml -f docker-compose.guacamole.yml -f docker-compose.lan.yml config --quiet
sudo docker compose -f docker-compose.yml -f docker-compose.guacamole.yml -f docker-compose.lan.yml up -d --wait postgres
TARGET_OBJECTS="$(sudo docker compose -f docker-compose.yml -f docker-compose.guacamole.yml -f docker-compose.lan.yml exec -T postgres \
  sh -ec 'exec psql -v ON_ERROR_STOP=1 -At -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<'SQL'
SELECT count(*) FROM pg_catalog.pg_class c
JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
WHERE n.nspname NOT IN ('pg_catalog','information_schema')
  AND n.nspname NOT LIKE 'pg_toast%'
  AND c.relkind IN ('r','p','v','m','S','f');
SQL
)"
printf 'Объектов в целевой БД: %s\n' "$TARGET_OBJECTS"
```

Последний запрос — дополнительная проверка отсутствия пользовательских таблиц, представлений, последовательностей и т.п.; ожидается **0**. При любом другом числе или ошибке остановитесь. Не очищайте БД.

Проверьте дамп новым контейнером и восстановите одной транзакцией, без `--clean`, `--create` или отключения ограничений:

```bash
if [ "${TARGET_OBJECTS:-}" = 0 ]; then
  sudo docker compose -f docker-compose.yml -f docker-compose.guacamole.yml -f docker-compose.lan.yml exec -T postgres \
    pg_restore --list < "$BACKUP_DIR/it_inventory.dump" >/dev/null &&
  sudo docker compose -f docker-compose.yml -f docker-compose.guacamole.yml -f docker-compose.lan.yml exec -T postgres \
    sh -ec 'exec pg_restore --exit-on-error --single-transaction --no-owner --no-acl -U "$POSTGRES_USER" -d "$POSTGRES_DB"' \
    < "$BACKUP_DIR/it_inventory.dump"
  unset TARGET_OBJECTS
else
  echo 'Проверка пустой БД не пройдена. Восстановление не запущено.' >&2
fi
```

Это создаёт объекты в новой пустой БД под новым владельцем. Если старый Inventory использовал дополнительные специфические роли или привилегии, проверьте их отдельно. Ошибка восстановления означает остановку процедуры; не пытайтесь «долить» дамп в неизвестное состояние. Старая БД остаётся нетронутой. При повторной попытке выбирайте ещё одну новую пустую целевую БД.

### 7.3 Восстановить файлы и разрешения

Соберите образ без запуска приложения и подготовьте новые тома:

```bash
sudo docker compose -f docker-compose.yml -f docker-compose.guacamole.yml -f docker-compose.lan.yml build app
# В целевую БД только что восстановлен официальный dump под администратором. Переносим
# только известные таблицы и последовательности новой копии, до старта приложения.
sudo docker compose -f docker-compose.yml -f docker-compose.guacamole.yml -f docker-compose.lan.yml run --rm --no-deps -T postgres-role-init --check
sudo docker compose -f docker-compose.yml -f docker-compose.guacamole.yml -f docker-compose.lan.yml run --rm --no-deps -T postgres-role-init --apply-existing
sudo docker compose -f docker-compose.yml -f docker-compose.guacamole.yml -f docker-compose.lan.yml run --rm --no-deps app-data-init
```

Если соответствующие архивы существуют, восстановите их в **новые пустые** именованные тома. Команда `run --entrypoint sh` специально не запускает Gunicorn, PostgreSQL-миграции или обычное приложение; она извлекает только ваш архив в заданный контейнерный каталог от штатного UID 10001, которому app-data-init уже подготовил том. Не применяйте архив из неизвестного источника.

```bash
if [ -f "$BACKUP_DIR/instance.tar" ]; then
  sudo docker compose -f docker-compose.yml -f docker-compose.guacamole.yml -f docker-compose.lan.yml run --rm --no-deps -T --entrypoint sh app \
    -ec 'test -z "$(ls -A /app/instance)"; umask 077; tar --no-same-owner --no-same-permissions -xf - -C /app/instance' < "$BACKUP_DIR/instance.tar"
fi
if [ -f "$BACKUP_DIR/uploads.tar" ]; then
  sudo docker compose -f docker-compose.yml -f docker-compose.guacamole.yml -f docker-compose.lan.yml run --rm --no-deps -T --entrypoint sh app \
    -ec 'test -z "$(ls -A /app/static/uploads)"; umask 077; tar --no-same-owner --no-same-permissions -xf - -C /app/static/uploads' < "$BACKUP_DIR/uploads.tar"
fi
```

Если одно из условий сообщает ошибку, не перезаписывайте непустой том. Для старого KKM, который ещё хранил файлы в директории исходников, предусмотрены новые каталоги `/app/instance/kkm/data` и `/app/instance/kkm/logs`. Если архивы были созданы и эти каталоги пусты:

```bash
if [ -f "$BACKUP_DIR/kkm-data.tar" ]; then
  sudo docker compose -f docker-compose.yml -f docker-compose.guacamole.yml -f docker-compose.lan.yml run --rm --no-deps -T --entrypoint sh app \
    -ec 'mkdir -p /app/instance/kkm/data; test -z "$(ls -A /app/instance/kkm/data)"; umask 077; tar --no-same-owner --no-same-permissions -xf - -C /app/instance/kkm/data' < "$BACKUP_DIR/kkm-data.tar"
fi
if [ -f "$BACKUP_DIR/kkm-logs.tar" ]; then
  sudo docker compose -f docker-compose.yml -f docker-compose.guacamole.yml -f docker-compose.lan.yml run --rm --no-deps -T --entrypoint sh app \
    -ec 'mkdir -p /app/instance/kkm/logs; test -z "$(ls -A /app/instance/kkm/logs)"; umask 077; tar --no-same-owner --no-same-permissions -xf - -C /app/instance/kkm/logs' < "$BACKUP_DIR/kkm-logs.tar"
fi
sudo docker compose -f docker-compose.yml -f docker-compose.guacamole.yml -f docker-compose.lan.yml run --rm --no-deps app-data-init
```

Последний запуск одноразового сервиса приводит владельца **именованных томов приложения** к UID/GID 10001. Не запускайте рекурсивный chown по старому каталогу на Arch. Следите за правами: приложение работает непривилегированным пользователем; `backup-status` содержит только метаданные состояния резервного копирования и монтируется read-only. Конфигурацию KKM сначала проверьте без фонового опроса (`KKM_POLLER_ENABLED=false`), включайте опрос только после подтверждения нужных адресов и настроек.

Подробности проверки и отдельной процедуры смены роли уже работающего сервера см. в [раздельных ролях PostgreSQL](docs/POSTGRES_ROLES.md). При любой ошибке на этапе подготовки ролей не запускайте приложение.

Теперь выполните безопасный первый запуск Guacamole из раздела 4 и полный запуск раздела 5. Inventory применит штатные SQL-миграции при старте к **восстановленной копии**. Проверьте учётные записи, доступные организации, знакомые записи и вложения, расшифровку доступных вам данных и удалённое соединение с тестовым узлом. Не переводите пользователей на новый адрес до проверки. Старая установка и её данные остаются доступными для согласованного отката; не запускайте старые и новые писатели одновременно на одной БД.

## 8. Резервное копирование после запуска

Проект содержит `scripts/backup_postgres.sh`, который создаёт проверяемый custom-format дамп Inventory PostgreSQL и отдельные ограниченные метаданные состояния. Выполняйте его в правильном Compose-проекте, с настроенным `.env` и доступом к Docker:

```bash
sudo bash scripts/backup_postgres.sh
```

Скрипт не копирует `inventory_instance`, `inventory_uploads`, Guacamole PostgreSQL, TLS-ключи или `.env`. Настройте отдельные защищённые копии этих данных и регулярный тест восстановления. Не смешивайте реальные дампы и секреты с исходным кодом.

## Официальные источники

- Arch Linux: [docker](https://archlinux.org/packages/extra/x86_64/docker/), [Docker Compose](https://archlinux.org/packages/extra/x86_64/docker-compose/), [Buildx](https://archlinux.org/packages/extra/x86_64/docker-buildx/), [ArchWiki Docker](https://wiki.archlinux.org/title/Docker), [TLS и доверенные CA](https://wiki.archlinux.org/title/Transport_Layer_Security).
- Docker: [Compose up / --wait](https://docs.docker.com/reference/cli/docker/compose/up/), [объединение Compose-файлов](https://docs.docker.com/compose/how-tos/multiple-compose-files/merge/), [зависимости и healthcheck](https://docs.docker.com/compose/how-tos/startup-order/), [сети](https://docs.docker.com/compose/how-tos/networking/), [публикация портов и ограничение loopback](https://docs.docker.com/engine/network/port-publishing/), [docker cp](https://docs.docker.com/reference/cli/docker/container/cp/).
- Nginx: [официальный образ Docker](https://hub.docker.com/_/nginx), [proxy_pass](https://nginx.org/en/docs/http/ngx_http_proxy_module.html).
- Guacamole 1.6: [Docker](https://guacamole.apache.org/doc/gug/guacamole-docker.html), [PostgreSQL](https://guacamole.apache.org/doc/1.6.0/gug/postgresql-auth.html), [TLS proxy / WebSocket](https://guacamole.apache.org/doc/gug/reverse-proxy.html), [JSON auth](https://guacamole.apache.org/doc/gug/json-auth.html), [смена пароля в UI](https://guacamole.apache.org/doc/gug/using-guacamole.html), [безопасность](https://guacamole.apache.org/doc/1.6.0/gug/security.html).
- OpenSSL: [req](https://docs.openssl.org/3.1/man1/openssl-req/), [x509](https://docs.openssl.org/master/man1/openssl-x509/).
- PostgreSQL 15: [pg_dump](https://www.postgresql.org/docs/15/app-pgdump.html), [pg_restore](https://www.postgresql.org/docs/15/app-pgrestore.html).

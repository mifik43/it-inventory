# Развертывание IT Inventory

Инструкция описывает запуск приложения с PostgreSQL на Windows 10 и Linux. Для публичного production-доступа нужен HTTPS reverse proxy перед Gunicorn; открывать Flask development server в интернет нельзя.

## 1. Требования

- актуальный исходный код проекта целиком (включая `templates/`, `static/`, `migrations/` и `requirements.txt`);
- Python, совместимый с зависимостями проекта (Dockerfile использует Python 3.13);
- PostgreSQL 15 или совместимая поддерживаемая версия, доступная приложению;
- постоянные `SECRET_KEY` и, если используется хранилище паролей, `PASSWORD_VAULT_KEY`;
- для внешнего доступа — доменное имя/сертификат TLS и reverse proxy.

Все команды ниже выполняются из корня репозитория. Секреты в примерах — обозначения: замените их собственными случайными значениями, не вставляйте буквальные значения из документации.

## 2. Настройка окружения

Создайте `.env` в корне репозитория (файл исключен из Git) или задайте те же переменные средствами службы:

```dotenv
SECRET_KEY=ЗАМЕНИТЕ_СЛУЧАЙНЫМ_ДЛИННЫМ_СЕКРЕТОМ
PUBLIC_ORIGIN=https://АДРЕС-СЕРВЕРА:8000
SESSION_COOKIE_SECURE=true
TLS_CERT_FILE=/абсолютный/путь/к/cert.pem
TLS_KEY_FILE=/абсолютный/путь/к/key.pem
PORT=8000

POSTGRES_HOST=127.0.0.1
POSTGRES_PORT=5432
POSTGRES_DB=it_inventory
POSTGRES_USER=inventory_app
POSTGRES_PASSWORD=ЗАМЕНИТЕ_ПАРОЛЕМ_POSTGRESQL

INITIAL_ADMIN_PASSWORD=ЗАДАЙТЕ_ДЛИННЫЙ_УНИКАЛЬНЫЙ_ПАРОЛЬ
PASSWORD_VAULT_KEY=ЗАДАЙТЕ_ОТДЕЛЬНЫЙ_FERNET_KEY
LOG_LEVEL=INFO
LOG_DIR=logs
```

Сгенерировать криптографические значения можно Python-командами:

```bash
python -c "import secrets; print(secrets.token_urlsafe(48))"
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Первая команда подходит для `SECRET_KEY`; вторая — для `PASSWORD_VAULT_KEY`. Сгенерированный пароль PostgreSQL и пароль начального администратора задаются отдельно. Никогда не отправляйте `.env` в Git/почту/логи.

Для запуска приложения непосредственно по HTTPS задайте оба пути `TLS_CERT_FILE` и `TLS_KEY_FILE`; запуск `python app.py` будет обслуживать HTTPS на `PORT` (по умолчанию 8000). Если задан только один TLS-путь, приложение завершится с ошибкой. `PUBLIC_ORIGIN` должен в точности совпадать с адресом, который вводят пользователи, включая схему и порт, например `https://192.168.1.50:8000`; установите `SESSION_COOKIE_SECURE=true`. В `.env` задавайте пути к сертификату/ключу, не помещайте приватный ключ в репозиторий.

### HTTPS в локальной сети

1. Узнайте адрес сервера: Linux — `hostname -I`; Windows — `ipconfig`. Закрепите IP за сервером в DHCP или настройте DHCP reservation. Для удобства можно использовать внутреннее DNS-имя, если оно разрешается на всех клиентских устройствах.
2. Выпустите сертификат с SAN, содержащим выбранный IP или DNS-имя. Например, установите `mkcert` на доверенном администраторском компьютере и создайте сертификат (замените IP на фактический):

   ```bash
   mkcert -install
   mkcert -cert-file cert.pem -key-file key.pem 192.168.1.50
   ```

   `mkcert -install` добавляет корневой CA в доверие только на компьютере, где выполнена команда. На рабочих ПК/телефонах нужно безопасно установить и доверить файл корневого CA mkcert отдельно; самоподписанный leaf-сертификат без доверенного CA не подходит. Не передавайте `key.pem` клиентам.
3. Поместите `cert.pem` и `key.pem` на сервер, ограничьте чтение приватного ключа учетной записью приложения, заполните TLS-переменные и `PUBLIC_ORIGIN` в `.env`, затем перезапустите приложение.
4. Разрешите входящий TCP-порт 8000 только в корпоративной сети (или используйте внутренний reverse proxy на 443) и откройте с клиентского устройства `https://<IP-или-DNS>:8000`. Убедитесь, что браузер показывает доверенный сертификат; после этого Web Crypto и создание ключа чата будут доступны.

Для публичного production-доступа не используйте встроенный HTTPS-сервер приложения: поставьте перед Gunicorn reverse proxy с сертификатом от публично доверенного CA (например, Caddy/Nginx с ACME). Привязка сертификата к правильному домену и открытые порты 80/443 должны быть настроены отдельно.

`INITIAL_ADMIN_PASSWORD` нужен для инициализации пустой базы. После первого запуска проверьте вход, задайте персональные учетные записи и сохраните секрет отдельно; не используйте начальную учетную запись как общую повседневную.

## 3. Linux: установка из исходников

Команды приведены для Debian/Ubuntu-подобной системы. Для другой дистрибуции используйте ее пакетный менеджер и имя системного пользователя.

### 3.1. Установка PostgreSQL и Python

```bash
sudo apt update
sudo apt install -y python3 python3-venv python3-pip postgresql postgresql-contrib git
sudo systemctl enable --now postgresql
```

Создайте роль приложения и базу. Откройте psql от администратора PostgreSQL:

```bash
sudo -u postgres psql
```

```sql
CREATE ROLE inventory_app LOGIN PASSWORD 'ЗАМЕНИТЕ_СИЛЬНЫМ_ПАРОЛЕМ';
CREATE DATABASE it_inventory OWNER inventory_app;
\q
```

Задайте в `.env` соответствующие `POSTGRES_USER`, `POSTGRES_PASSWORD` и `POSTGRES_DB`. Для уже существующей БД проверьте права/владельца таблиц согласно `migrations/README_ADMIN.md`.

### 3.2. Установка приложения

```bash
git clone <URL_РЕПОЗИТОРИЯ> /opt/it-inventory
cd /opt/it-inventory
python3 -m venv .venv
. .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

Создайте `/opt/it-inventory/.env` с параметрами из раздела 2. Ограничьте чтение файла:

```bash
chmod 600 .env
```

Первый запуск для проверки:

```bash
PYTHONPATH=. .venv/bin/python app.py
```

Проверьте сайт локально на `http://127.0.0.1:8000`, затем остановите процесс `Ctrl+C`. Приложение при старте подключается к PostgreSQL, применяет SQL-миграции и инициализирует таблицы. Первую инициализацию выполняйте под ролью, которой разрешено создавать/изменять требуемые объекты БД.

### 3.3. Запуск как служба systemd

Создайте отдельного пользователя и передайте ему владение каталогом кода/загрузок по политике вашей организации. Не запускайте веб-процесс от `root`. Пример `/etc/systemd/system/it-inventory.service` (проверьте пути и пользователя):

```ini
[Unit]
Description=IT Inventory Flask application
After=network-online.target postgresql.service
Wants=network-online.target

[Service]
Type=simple
User=inventory
Group=inventory
WorkingDirectory=/opt/it-inventory
EnvironmentFile=/opt/it-inventory/.env
Environment=PYTHONPATH=/opt/it-inventory
ExecStart=/opt/it-inventory/.venv/bin/gunicorn --bind 127.0.0.1:8000 --workers 1 --threads 32 --timeout 120 app:app
Restart=on-failure
RestartSec=5
UMask=0077

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now it-inventory
sudo systemctl status it-inventory
sudo journalctl -u it-inventory -n 100 --no-pager
```

Один worker выбран потому, что код запускает фоновой опрос ККМ и сетевые задачи внутри процесса; несколько workers могут запустить дублирующиеся фоновые задачи и не разделяют их состояние. Socket.IO также требует корректной поддержки WebSocket в прокси. Перед масштабированием фоновые задачи следует вынести в отдельную очередь/службу.

### 3.4. HTTPS reverse proxy

Настройте Nginx/Caddy/другой поддерживаемый прокси с TLS, проксированием к `127.0.0.1:8000` и передачей заголовков `Host`, `X-Forwarded-For`, `X-Forwarded-Proto`. Для Socket.IO прокси должен передавать WebSocket Upgrade для `/socket.io/`. Не публикуйте порт PostgreSQL (5432) в интернет. После настройки задайте `PUBLIC_ORIGIN=https://ваш-домен`, `SESSION_COOKIE_SECURE=true` и перезапустите службу.

## 4. Windows 10: установка из исходников

Для серверного размещения Windows 10 настройте систему как выделенный компьютер/VM с постоянным адресом, обновлениями, ограниченным доступом и резервным копированием. Встроенный Flask-сервер подходит для локальной проверки; для постоянно работающего сервиса используйте Windows Service wrapper (например, NSSM, установленный и сопровождаемый администратором) для запуска Gunicorn в совместимом окружении либо размещайте production Linux/Docker в поддерживаемом серверном окружении. Не публикуйте development server напрямую.

### 4.1. Установка PostgreSQL

1. Установите PostgreSQL для Windows из официального дистрибутива.
2. Во время установки задайте надежный пароль суперпользователя и сохраните его отдельно.
3. Через pgAdmin или `psql` создайте отдельную роль и базу:

```sql
CREATE ROLE inventory_app LOGIN PASSWORD 'ЗАМЕНИТЕ_СИЛЬНЫМ_ПАРОЛЕМ';
CREATE DATABASE it_inventory OWNER inventory_app;
```

Не используйте суперпользователя PostgreSQL в приложении. Ограничьте сетевой доступ к порту 5432 локальным компьютером/подсетью приложения.

### 4.2. Python и установка зависимостей

Установите Python подходящей версии и Git, затем откройте PowerShell:

```powershell
git clone <URL_РЕПОЗИТОРИЯ> C:\Apps\it-inventory
Set-Location C:\Apps\it-inventory
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

Если PowerShell блокирует активацию виртуального окружения, можно использовать `\.venv\Scripts\python.exe` напрямую; не меняйте системную ExecutionPolicy без необходимости.

Создайте файл `C:\Apps\it-inventory\.env` и задайте переменные из раздела 2. Для PostgreSQL на том же компьютере укажите `POSTGRES_HOST=127.0.0.1`; пароль должен совпадать с учетной записью `inventory_app`. Ограничьте ACL файла `.env` пользователем службы и администраторами. Не храните реальный `.env` в каталоге, доступном обычным пользователям.

### 4.3. Проверочный запуск

```powershell
Set-Location C:\Apps\it-inventory
$env:PYTHONPATH = (Get-Location).Path
.\.venv\Scripts\python.exe app.py
```

Откройте `http://127.0.0.1:8000`. Для остановки нажмите `Ctrl+C`. Для тестового доступа из LAN можно временно разрешить входящий TCP 8000 только для нужной частной сети и обратиться к `http://<IP-сервера>:8000`; HTTP не следует использовать для реальных учетных данных. Для нормальной эксплуатации разместите TLS reverse proxy и оставьте приложение привязанным к localhost.

### 4.4. Постоянная служба

Для непрерывной работы настройте NSSM или эквивалентный Windows Service wrapper:

- executable: `C:\Apps\it-inventory\.venv\Scripts\gunicorn.exe` (если создан установкой зависимостей);
- рабочий каталог: `C:\Apps\it-inventory`;
- аргументы: `--bind 127.0.0.1:8000 --workers 1 --threads 32 --timeout 120 app:app`;
- переменные: параметры из `.env` (служба не всегда автоматически загружает `.env`; задайте их через service wrapper либо используйте запускной PowerShell-скрипт с корректной загрузкой окружения);
- учетная запись службы: отдельный непривилегированный пользователь с доступом к каталогу приложения, `instance/`, логам и PostgreSQL.

Проверьте совместимость Gunicorn и его зависимостей с выбранной Windows-средой до принятия такого варианта: Gunicorn преимущественно предназначен для Unix. Если он не поддерживается в используемой среде, предпочтительный вариант — Docker Desktop/WSL2 с Linux-контейнерами либо отдельный Linux-сервер для production. Не заменяйте его на Flask debug server.

### 4.5. Обновления Windows

Перед обновлением остановите службу, создайте резервную копию PostgreSQL и файлов `instance/`/загрузок. Разверните согласованную версию кода, установите зависимости, проверьте миграции/логи и только затем запустите службу. Не удаляйте старые ключи шифрования и не заменяйте секреты при обновлении.

## 5. Docker Compose (Linux или Windows с Docker Desktop)

В репозитории уже есть Compose-конфигурация с PostgreSQL 15 и контейнером приложения. Docker Desktop должен работать с Linux containers; на Linux установите Docker Engine и Compose plugin.

Создайте `.env` рядом с `docker-compose.yml`, задав как минимум:

```dotenv
POSTGRES_PASSWORD=ЗАМЕНИТЕ_СИЛЬНЫМ_ПАРОЛЕМ
SECRET_KEY=ЗАДАЙТЕ_ПОСТОЯННЫЙ_СЛУЧАЙНЫЙ_СЕКРЕТ
INITIAL_ADMIN_PASSWORD=ЗАДАЙТЕ_ПАРОЛЬ_НАЧАЛЬНОГО_АДМИНИСТРАТОРА
PASSWORD_VAULT_KEY=ЗАДАЙТЕ_ПОСТОЯННЫЙ_FERNET_KEY
PUBLIC_ORIGIN=https://inventory.example.com
SESSION_COOKIE_SECURE=true
```

Первый запуск:

```bash
docker compose up -d --build
docker compose ps
docker compose logs -f app
```

В текущем Compose порт приложения привязан только к `127.0.0.1:8000`, а данные PostgreSQL и `instance/` хранятся в именованных volumes `postgres_data` и `inventory_instance`. Это удобно для reverse proxy на том же хосте; внешний прокси должен обращаться к localhost:8000. Не открывайте порт БД наружу. Если прокси находится на другом хосте, нужно осознанно изменить bind/сетевую конфигурацию и ограничить firewall, а не публиковать порт всем интерфейсам.

Для остановки без удаления данных:

```bash
docker compose down
```

Не используйте `docker compose down -v`, если не хотите удалить именованные volumes вместе с базой и файлами приложения. Резервируйте их отдельно: Docker volume не заменяет резервную копию.

## 6. Резервное копирование и обновление

Минимально резервируйте:

1. PostgreSQL (`pg_dump`/проверенный backup-инструмент);
2. `instance/` и пользовательские вложения, расположение которых определяется модулем;
3. секреты `SECRET_KEY`, `PASSWORD_VAULT_KEY` и другие необходимые ключи — в отдельном защищенном хранилище;
4. конфигурацию прокси и службы.

Проверьте восстановление на отдельной тестовой системе. Перед обновлением остановите запись в приложение и сделайте резервную копию. Просмотрите все новые файлы `migrations/*.sql`; приложение запускает их автоматически от имени текущего пользователя БД. При отказе прав не обходите ошибку вручную — администратор БД должен применить необходимую миграцию и выдать минимально необходимые права.

Изменения модели, добавленные только в Python, не всегда автоматически обновляют существующую таблицу. `db.create_all()` не является заменой миграциям.

## 7. Проверки после запуска

- главная страница открывается по ожидаемому адресу;
- вход начальным администратором работает, затем созданы персональные аккаунты;
- в логах нет ошибок PostgreSQL, SQL-миграций и импорта модулей;
- Secure cookie включен для HTTPS и браузер не получает mixed-content/Origin ошибок;
- при использовании чата прокси поддерживает WebSocket для `/socket.io/`;
- файлы/вложения и зашифрованные секреты переживают перезапуск контейнера/службы;
- тесты запускаются только с тестовой БД:

```bash
PYTHONPATH=. python -m pytest -q
```

Интеграционные тесты могут очищать таблицы в БД `test_db`. Никогда не запускайте их с production-параметрами.

## 8. Устранение типовых проблем

| Симптом | Что проверить |
|---|---|
| Ошибка подключения к БД | PostgreSQL запущен; доступны host/port; имя БД, пользователь и пароль совпадают с `.env` |
| `SECRET_KEY` отсутствует | Задать постоянный непустой `SECRET_KEY` в окружении процесса |
| ошибка применения миграции | Логи сервиса, владелец таблиц и DDL-права; см. `migrations/README_ADMIN.md` |
| приложение просит войти/сессия сбрасывается | Постоянство `SECRET_KEY`, корректные дата/время, один HTTPS-origin и cookie Secure-настройка |
| чат не подключается к Socket.IO | WebSocket Upgrade и заголовки прокси для `/socket.io/`; режим/лимиты прокси |
| зашифрованные пароли не читаются после переезда | Убедиться, что восстановлен прежний `PASSWORD_VAULT_KEY`; не генерировать новый вместо утраченного |
| контейнер теряет файлы | Проверить наличие и сохранность volumes; не выполнять `down -v` |

Подробные инструкции по модулям находятся в `CHAT.md`, `VAULT.md` и `SCAN_ADMIN.md`.
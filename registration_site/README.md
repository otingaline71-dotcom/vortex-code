# VortexCode — форма регистрации

Отдельный минимальный сайт, который сохраняет только один выбранный контакт
(Telegram username **или** WhatsApp-номер) и время отправки. Данные не отправляются
в сторонние сервисы и не должны коммититься в Git.

## Запуск

```bash
python3 registration_site/server.py --host 0.0.0.0 --port 8766
```

Для доступа только с этого компьютера используй `--host 127.0.0.1`.
При запуске на домашнем сервере адрес в локальной сети будет
`http://<IP-сервера>:8766/`. Он доступен только там, где сеть/фаервол разрешают
входящие подключения. Для публичного доступа из интернета понадобятся домен,
HTTPS и отдельная настройка reverse proxy; этот проект сам firewall не меняет.

Запуск в фоне без установки системной службы:

```bash
mkdir -p -m 700 ~/.local/share/vortex-registration
umask 077
nohup python3 ~/vortex-registration-site/server.py \
  --host 0.0.0.0 --port 8766 \
  > ~/.local/share/vortex-registration/server.log 2>&1 </dev/null &
echo $! > ~/.local/share/vortex-registration/server.pid
```

Остановить процесс:

```bash
kill "$(cat ~/.local/share/vortex-registration/server.pid)"
```

## Где данные и как ими управлять

SQLite-файл по умолчанию хранится вне проекта:
`~/.local/share/vortex-registration/registrations.sqlite3`.
Каталог создаётся с правами `700`, файл базы и экспорт — `600`.
Папка задаётся переменной `VORTEX_REGISTRATION_DATA_DIR`.

По SSH от имени владельца сервера:

```bash
python3 ~/vortex-registration-site/server.py --export
python3 ~/vortex-registration-site/server.py --delete ID
```

Экспорт CSV также сохраняется в закрытую папку данных. Команда удаления удаляет
одну запись по числовому ID; ID можно увидеть в CSV. В БД не сохраняются имя,
IP-адрес, пароль или API-ключ.

Форма принимает Telegram username либо номер WhatsApp в международном формате,
требует явного согласия на хранение и имеет простой honeypot и ограничение частоты.
Это минимальная LAN-форма, не production-система для публичного интернета.

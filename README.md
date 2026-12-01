# ⚡ VortexCode — Терминальный Харнес-Агент (OpenCode SWE + EnIGMA CyberSec + Free LLM Pool + Colab Bridge)

**VortexCode** — автономный терминальный харнес-агент для программной инженерии (**OpenCode / SWE**) и наступательной/оборонительной кибербезопасности (**EnIGMA / CTF / SAST Vuln Audit**), построенный по архитектуре Agent-Computer Interface (ACI).

---

## Структура проекта

```text
main.py                         # тонкий entrypoint: только sys.path + запуск
src/vortexcode/launcher/        # запускатель: cli, bootstrap, services, options, commands
src/vortexcode/                 # приложение: agent, bridge, environment, harness, memory, run, plugins
config/                         # YAML-профили режимов
plugins/                        # пользовательские плагины (ev3_cpp и др.)
tests/                          # pytest/unittest
ui_menu.py                      # отдельное декоративное меню (опционально)
```

`main.py` не содержит бизнес-логики: он подключает `src/` и передаёт управление
`vortexcode.launcher.cli`. Полный сервис поднимается из `ServiceLauncher`:
Client Port-сервер + runtime (плагины, память, harness) + интерактивная оболочка.

---

## ✨ Основные возможности

1. **Пул бесплатных LLM API из коробки (`src/vortexcode/bridge/free_llm_router.py`)**
   - Построен по мотивам каталогов [`awesome-free-llm-apis`](https://github.com/mnfst/awesome-free-llm-apis) и [`public-apis`](https://github.com/public-apis/public-apis).
   - Работает сразу **без API-ключей и без Google Colab** через Zero-Auth провайдеров (**Kilo Code Gateway**, **OVHcloud AI Endpoints**, **LLM7.io**, **Pollinations AI**), а также поддерживает бесплатные ключи (**Groq**, **Google Gemini**, **OpenRouter**, **Z.AI**, **Cohere**, **NVIDIA NIM**) через `/apikey`.
   - Автоматически переводит проблемный/ограниченный (`429`, `5xx`, таймаут) узел в кулдаун и бесшовно переключается на следующую рабочую модель прямо во время шага.
2. **Опциональный мост к Google Colab GPU (`colab/`)**
   - Готовый ноутбук [`colab/VortexCode_Colab_GPU_Node.ipynb`](colab/VortexCode_Colab_GPU_Node.ipynb) и скрипт `colab_worker_server.py` (Ollama / vLLM + Cloudflare Quick Tunnel / Ngrok).
3. **Песочница и автопроверка кода (`src/vortexcode/environment/sandbox.py`)**
   - Автоматический статический анализ (AST) + безопасный изолированный прогон после `write_file`/`edit`.
   - Встроенные headless-заглушки для `curses`, `tkinter` и `turtle`, изоляция `stdin` (`DEVNULL`) и перехват опасных системных команд (`clear`, `cls`, `tput`, `rm -rf /` и др.).
   - Агент не завершит задачу, пока код не пройдёт проверку в песочнице.
4. **Полная Харнес-Структура (ACI Harness)**
   - Оконный просмотрщик файлов (`open`, `goto`, `scroll_up`, `scroll_down`, `create`, `write_file`).
   - Редактор кода со встроенным синтаксическим линтером (`edit`, `insert`, `str_replace_editor`) и AST-картой символов (`filemap`).
   - Поиск (`find_file`, `search_dir`, `search_file`) и изолированное выполнение команд.
   - Авто-исправление раскладки клавиатуры (`ghbdtn` → `привет`), сворачивание длинных вставок и просмотр полного кода по `Alt+E` / `/expand`, прерывание генерации по `Esc`.
   - Постоянная память ИИ с изолированными чатами (`.vortex_memory/CONTEXT.md`) и автоподбором чата по теме.
5. **Локальный Клиент-Порт и Веб-Панель (`src/vortexcode/bridge/client_port_server.py`, порт `8765`)**
   - Принимает HTTP/JSON запросы на запуск агента, прямые ACI-команды, прикрепления файлов, регистрацию туннеля Google Colab и раздаёт веб-дашборд.
6. **Прикрепления и мультимодальность (`src/vortexcode/attachments/`)**
   - Файлы исходного кода, папки, архивы (`zip`/`tar`), изображения (`png`/`jpg`/`webp` в `base64`) и бинарные артефакты (`ELF`/`PE`/`PCAP` — сигнатуры, SHA-256, энтропия Шеннона, строки).
7. **Режим кибербезопасности (EnIGMA Mode, `config/cybersec_enigma.yaml`)**
   - `vuln_scan`, `flag_scan`, `binary_inspect`, `hex_view`, `crypto_codec`, `http_probe`, `port_scan` и фоновые TCP/REPL сессии (`session_open`, `session_send`, `session_read`, `session_close`).
8. **Модульные плагины и Execution Harness (DeepSeek Harness + 7 референсов)**
   - **Execution Harness (`src/vortexcode/harness/`)**: изолированное применение патчей (`snapshot` / `git_worktree`), авто-линт и авто-тесты, цикл самоисправления по логам, автоматический откат и детерминированная трассировка в `.vortex_verify/<run_id>/timeline.jsonl`.
   - **Unified LLM Proxy & Router (`src/vortexcode/bridge/proxy_gateway.py`, `free_llm_router.py`)**: `/v1/models` и SSE `/v1/chat/completions`, ротация нескольких ключей, Circuit Breaker, стратегии (`priority`, `latency_weighted`, `least_used`, `round_robin`), обновление каталога.
   - **Persistent SQLite FTS5 Memory (`src/vortexcode/memory/persistent_store.py`)**: авто-компрессия сессий, поиск наблюдений и решений, граф изменений и зависимостей файлов, фильтрация `<private>` и секретов.
   - **Agent-Reach (`src/vortexcode/plugins/web_reach.py`)**: веб-поиск, чтение документации в чистый Markdown (`Jina Reader` + HTML-to-Markdown), чтение и поиск GitHub Issues.
   - **Subagent Orchestrator & Project Auto-Setup (`src/vortexcode/agent/orchestrator.py`, `src/vortexcode/plugins/project_setup.py`)**: роли субагентов (`architect`, `reviewer`, `debugger`, `tester`, `security`), общий Blackboard, пайплайны (`feature`, `bugfix`, `security_audit`, `review`) и автоконфигурация `.vortex_project.yaml` / `PROJECT_RULES.md`.

---

## 🚀 Установка и быстрый старт

### Одна команда — любая ОС (рекомендуется)

`VortexCode.py` — универсальный однофайловый launcher. При первом запуске он
сам находит проект, создаёт/чинит `.venv`, устанавливает все зависимости из
`requirements.txt` и запускает агент. Повторные запуски мгновенные.

```bash
python VortexCode.py              # полный запуск (TUI + Client Port)
python VortexCode.py doctor       # диагностика
python VortexCode.py --reinstall  # принудительно переустановить зависимости
```

Windows: двойной клик по `START_VORTEX.cmd` (или `vortex.cmd`).

Поддерживаются **Windows 10+, Linux и macOS**: каталог `Desktop`/`Рабочий стол`,
путь к `.venv`, clipboard, пейджер и песочница определяются автоматически,
без жёстко прописанных путей. Кросс-платформенная матрица тестов —
в [`.github/workflows/ci.yml`](.github/workflows/ci.yml).

### Linux / macOS
```bash
git clone https://github.com/otingaline71-dotcom/vortex-code.git
cd vortex-code
chmod +x START_VORTEX.sh vortex
./START_VORTEX.sh
```
Скрипт `START_VORTEX.sh` автоматически создаст `.venv`, установит зависимости из `requirements.txt` и пакет в режиме `-e .`, затем запустит интерактивную оболочку VortexCode.

Альтернативная ручная установка:
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
pip install --no-build-isolation --no-deps -e .
vortex
```

### Windows
```bat
git clone https://github.com/otingaline71-dotcom/vortex-code.git
cd vortex-code
pip install -r requirements.txt
pip install -e .
START_VORTEX.cmd
```

### Полезные CLI-режимы
- **Интерактивная оболочка TUI + Client Port (`http://127.0.0.1:8765`)**:
  ```bash
  vortex
  # или: python -m vortexcode shell
  ```
- **Только сервер Клиент-Порта и веб-панель**:
  ```bash
  python -m vortexcode server --port 8765
  ```
- **Одиночный запуск задачи (SWE / CyberSec)**:
  ```bash
  python -m vortexcode run -m cybersec -a examples/vuln_target.py -p "Проведи аудит уязвимостей и найди спрятанный флаг"
  ```
- **Верификация проекта, автоконфигурация и диагностика**:
  ```bash
  python main.py verify -w .
  python main.py setup -w . --dry-run
  python main.py doctor -w .
  ```

---

## ⌨️ Основные команды в чате `vortex`

| Команда | Описание |
| --- | --- |
| `/models` (`/apis`) | Таблица всех бесплатных LLM API и текущих лимитов/статусов |
| `/model <№\|id\|auto>` | Выбрать основную модель из пула или вернуть `auto` |
| `/apikey <provider> <key>` | Добавить бесплатный ключ (`groq`, `gemini`, `openrouter`, `zai`, `cohere`, `nvidia`) |
| `/sandbox [путь]` | Проверить файл в песочнице (AST + безопасный прогон) |
| `/expand` (`Alt+E`, `F2`) | Развернуть последний свёрнутый код полностью с подсветкой |
| `/paste [запрос]` | Вставить код из буфера обмена напрямую в файл (`/clip`) |
| `/multi` / `Shift+Enter` | Многострочный ввод (длинная вставка сворачивается автоматически) |
| `/chats`, `/new`, `/chat` | Управление изолированными чатами памяти ИИ |
| `/autochat <on\|switch\|off>` | Автопереключение чата под тему задачи |
| `/context <путь> [запрос]` | Закрепить файл в постоянном контексте |
| `/remember <текст>` | Сохранить правило/факт в `.vortex_memory/CONTEXT.md` |
| `/attach <путь> [запрос]` | Прикрепить файл, архив или скриншот |
| `/mode <coder\|swe\|hybrid\|cybersec>` | Переключить профиль агента |
| `/colab <url\|off>` | Подключить или отключить опциональный Google Colab GPU туннель |
| `!<команда>` | Выполнить ACI-команду напрямую (`!open app.py`, `!vuln_scan .`) |
| `Esc` | Мгновенно остановить генерацию ответа |

---

## 📄 Лицензия

Проект распространяется под лицензией [MIT](LICENSE).

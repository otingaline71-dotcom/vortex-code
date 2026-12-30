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
   - Документы: **PDF**, **Microsoft Office** (`docx`/`xlsx`/`pptx`), **LibreOffice** (`odt`/`ods`/`odp`), `rtf`, `txt`, `md`, `csv`, `json`, `yaml` — с извлечением текста в preview без выполнения макросов. Adobe (`psd`/`ai`/`indd`) принимаются как бинарные с метаданными/строками.
   - ACI: `attach_file`, `read_document`, `make_docx`, `verify_output`; старые Office-форматы (`doc`/`xls`/`ppt`) конвертируются через LibreOffice, если он установлен.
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

Самый короткий запуск из корня проекта — единый `main.py`
(boot-анимация + fastfetch-карточка + Client Port + интерактивная оболочка).
На чистой машине он сам создаст `.venv`, установит `requirements.txt` и
перезапустится уже внутри окружения.

```bash
python3 main.py                   # полный запуск + полноэкранный выбор ОС
python3 main.py --auto-os         # без выбора, автоопределение ОС
python3 main.py --quick           # без 20–30-секундной анимации
python3 main.py --fast            # то же (алиас --quick)
python3 main.py --no-boot         # сразу оболочка, без boot/карточки
```

Windows: двойной клик по `START_VORTEX.cmd` (или `vortex.cmd`).

### Команда `vortexcode` в системе (кроссплатформенно)

Чтобы в любом терминале набрать `vortexcode` и сразу получить интерактивный
CLI с полноэкранным Textual-TUI (запускается по умолчанию; классическая
оболочка — `--legacy-ui` или F12):

```bash
# Linux / macOS (из корня проекта):
bash install_vortexcode.sh
```

```bat
rem Windows (из корня проекта, один раз):
install_vortexcode.cmd
```

Скрипты ставят пользовательский ярлык команды: `~/.local/bin/vortexcode`
(Linux/macOS; проверь, что каталог в PATH) и
`%LOCALAPPDATA%\Microsoft\WindowsApps\vortexcode.cmd` (Windows, уже в PATH —
открой НОВОЕ окно терминала). Ссылка указывает на `VortexCode.py` в папке
проекта, поэтому перенесёшь проект — просто запусти установщик заново.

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

### 🧮 Уравнения из `.txt` (MATH-LEAN)
- **Файл `equations.txt`** — по одному уравнению в строке, системы через `;`,
  комментарии `#` или `//`. Готовый шаблон уже лежит в корне проекта.
  ```bash
  python main.py solve equations.txt          # шаги, ОДЗ, проверка корней
  python main.py solve equations.txt --lean   # + Lean 4 сниппет (norm_num/sorry)
  python main.py solve -                      # читать уравнения из stdin
  ```
- В интерактивной оболочке: `/solve equations.txt [--lean]`.
- Ответы нормализуются: `\leftrightarrow` → `⇔`, `\ln` → `ln`, `\boxed{x^2}` → `x²`,
  `\mathbb{R}` → `ℝ`, `y''` → `y″` и т.п. Код-блоки Lean/Python не изменяются.
  Модуль: `src/vortexcode/formatting/math_text.py`.
- `--lean` добавляет fenced-блок Lean 4 и **реальную проверку** через `lean`/`lake`
  (или честное сообщение, что они не установлены). В оболочке также доступен
  `!lean_check <файл.lean>`.
- Поддержка: линейные/квадратные уравнения, рациональные с ОДЗ, кубические и выше
  через теорему о рациональных корнях, системы линейных уравнений.
  `sqrt/sin/...` не поддерживаются — выводится явная ошибка (без ложных ответов).
  Модуль: `src/vortexcode/equations/solver.py`.

### 🖥️ Boot и системная карточка (fastfetch)
- **Полная 20–30-секундная анимация запуска + fastfetch-карточка**:
  ```bash
  python -m vortexcode boot
  ```
- **Только карточка системы (без анимации)**:
  ```bash
  python -m vortexcode sysinfo      # или: fastfetch
  ```
- **Окно выбора ОС/логотипа (Linux distro, Windows, macOS)**:
  ```bash
  python -m vortexcode sysinfo --pick-os
  python -m vortexcode sysinfo --os windows
  python -m vortexcode boot --pick-os
  ```
  В оболочке: `/os` (меню с логотипами) или `/os fedora`.
- **Интерактивный запуск `python3 main.py` сразу открывает полноэкранный
  TUI-выбор ОС** (стрелки/j/k, Enter, q/Esc). `--auto-os` отключает выбор и
  оставляет автоопределение; `--os windows` задаёт ОС без меню.
- **Чистый старт**: fastfetch-карточка + подсказка + один компактный статус-бар.
  Большая таблица команд больше не печатается автоматически: `/help` — краткая
  справка, `/help all` — полный список. Блоки адаптируются под ширину терминала
  (80–120+ колонок) без ломаных колонок.
- **Быстрый boot для CI/скриптов**: `python -m vortexcode boot quick`,
  `VORTEX_BOOT_QUICK=1`, `VORTEX_BOOT_SECONDS=2`, `VORTEX_BOOT_DISABLE=1`.
- Анимация и карточка реализованы в `src/vortexcode/launcher/boot.py` и
  `src/vortexcode/launcher/sysinfo.py`; политика — `config/harness.yaml`.
  Карточка показывает логотип конкретной ОС (Fedora/Ubuntu/Debian/Arch/Mint/
  Raspberry Pi OS/Kali/Manjaro/openSUSE, Windows, macOS) и security-футер:
  `SEC / SANDBOX / SECRETS / OPT`. Если установлен `fastfetch`, используются его
  настоящие ASCII-логотипы; иначе — встроенный fallback. Стартовый экран —
  центрированная OpenCode-подобная композиция: заголовок, логотип, компактные
  системные specs, статус-блок и подсказки по реальным биндам. Боковой панели
  `SYSTEM/SESSION` больше нет, поэтому колонки не рассинхронизируются.
  Правила TUI, режимов `DOCS`/`MATH-LEAN`, `SECURITY` и `OPTIMIZATION`
  зафиксированы в [`AGENTS.md`](AGENTS.md).

### 🎮 3D-игры и визуализация (WebGL Studio)
- Встроенный офлайн WebGL-движок без CDN и внешних библиотек. **Готовых шаблонов
  нет**: ИИ сам собирает игру с нуля под запрос. Для классических 3D-сцен он
  проектирует JSON-сцену (уровень, объекты, цвета, укрытия, противников и
  правила) и запускает её на движке; для сложных или нестандартных игр (гонки,
  аркады, платформеры, кастомная механика) — пишет полноценный самодостаточный
  HTML/CSS/JS (Canvas/WebGL) без внешних зависимостей, который сохраняется как
  `index.html` и открывается в браузере. Движок поддерживает механику сбора,
  финиша, витрины и FPS-шутера (оружие, здоровье, боты, патроны, перезарядка).
- **CLI**:
  ```bash
  vortex 3d create "Космический сбор" "уровень с платформами и светящимися звёздами"
  vortex 3d list
  vortex 3d run kosmicheskiy-sbor
  vortex 3d editor      # http://127.0.0.1:8765/3d
  vortex 3d delete kosmicheskiy-sbor
  ```
- **TUI**: страница `🧊 3D-Игры` (`Ctrl+5`) открывает **3D-Чат** и вкладку
  `🎮 Игры`. В 3D-Чате опиши любую игру словами — ИИ придумает и соберёт сцену
  с нуля (без выбора шаблонов), сохранит её и сразу откроет в браузере; кнопка
  `▶ В браузер` повторно показывает последнюю игру. Если модель недоступна,
  сцену соберёт локальный процедурный генератор. Вкладка `🎮 Игры` — список,
  запуск, 3D Studio и удаление. Результат создания 3D-игры из обычного чата
  также автоматически открывается в браузере.
- **Веб-слой**: `GET /3d` — редактор сцены (JSON + предпросмотр),
  `GET /3d/games/{slug}/play` — запуск игры (сценовой или полной HTML),
  API `/api/3d/games`, `/api/3d/games/{slug}` (`GET/PUT/DELETE`);
  `POST /api/3d/games` без сцены просит ИИ собрать её по описанию
  (поддерживается и готовый `html`).
- **Инструменты агента**: `make_3d_game` (сцена JSON в теле команды или
  `--scene-file`), `list_3d_games`, `run_3d_game`, `open_3d_editor`,
  `delete_3d_game`.
- Игры сохраняются в `~/Desktop/Vortex3DGames` при работе из корня harness
  (или `VORTEX_3D_GAMES_DIR` / `<workspace>/3d_games`); каждая игра — папка с
  `game.json`, `index.html` и `engine3d.js`. Управление: `WASD`/стрелки, мышь
  (зажать), `Space` — прыжок, `R` — рестарт; в shooter-сцене: клик по сцене —
  захват мыши и выстрел, `ЛКМ` — огонь, `R` — перезарядка, `T` — рестарт
  раунда, `Esc` — освободить курсор; победа по уничтожению цели.

### 🐳 Чистый Docker/Podman-гейт
- Перед сдачей изменений проект собирается в чистом контейнере и тестируется
  внутри него; контейнер, временные логи и образ автоматически удаляются.
  ```bash
  vortex docker-test
  vortex verify --docker
  ./scripts/docker_test.sh --engine podman
  ```
- Поддерживаются `docker` и rootless `podman` (автоопределение, override
  `VORTEX_CONTAINER_ENGINE`); внутри контейнера используется `tmpfs /tmp`,
  `PYTHONDONTWRITEBYTECODE=1` и отключён `.pytest_cache`. Если контейнерный
  движок недоступен, гейт честно завершается ошибкой с понятным сообщением.
- Для агента доступен инструмент `docker_gate [--workspace <dir>] [--engine ...]`.

---

## ⌨️ Основные команды в чате `vortex`

| Команда | Описание |
| --- | --- |
| `/help [all]` | Компактная справка (all — полный список); при старте не печатается |
| `/models` (`/apis`) | Таблица всех бесплатных LLM API и текущих лимитов/статусов |
| `/model <№\|id\|auto>` | Выбрать основную модель из пула или вернуть `auto` |
| `/apikey <provider> <key>` | Добавить бесплатный ключ (`groq`, `gemini`, `openrouter`, `zai`, `cohere`, `nvidia`) |
| `/sandbox [путь]` | Проверить файл в песочнице (AST + безопасный прогон) |
| `/confirm <token>` | Подтвердить destructive-действие, запрошенное guardrail'ом |
| `/expand` (`Alt+E`, `F2`) | Развернуть последний свёрнутый код полностью с подсветкой |
| `/paste [запрос]` | Вставить код из буфера обмена напрямую в файл (`/clip`) |
| `/multi` / `Shift+Enter` | Многострочный ввод (длинная вставка сворачивается автоматически) |
| `/chats`, `/new`, `/chat` | Управление изолированными чатами памяти ИИ |
| `/autochat <on\|switch\|off>` | Автопереключение чата под тему задачи |
| `/context <путь> [запрос]` | Закрепить файл в постоянном контексте |
| `/remember <текст>` | Сохранить правило/факт в `.vortex_memory/CONTEXT.md` |
| `/attach <путь> [запрос]` | Прикрепить файл, архив или скриншот |
| `/mode <coder\|swe\|hybrid\|cybersec\|docs\|math-lean>` | Переключить профиль агента |
| `/solve <файл.txt> [--lean]` | Решить уравнения из txt + Lean 4 сниппет (MATH-LEAN) |
| `!verify_output <путь>` | Проверить отчёт/выгрузку: путь, байты, строки, превью (DOCS) |
| `!make_docx <путь>` | Создать Word `.docx` напрямую из Markdown (без Python-скрипта) |
| `!make_xlsx <путь>` | Создать Excel `.xlsx` с листами и таблицами из Markdown |
| `/os [имя\|pick]` | Окно выбора ОС/логотипа и перерисовка fastfetch-карточки |
| `/colab <url\|off>` | Подключить или отключить опциональный Google Colab GPU туннель |
| `!<команда>` | Выполнить ACI-команду напрямую (`!open app.py`, `!vuln_scan .`) |
| `Esc` | Мгновенно остановить генерацию ответа |

---

## 🎛 Выбор модели: CLI, API и сайт

CLI:

```bash
vortex model list
vortex model select 2
vortex model select custom:f8c9e060
vortex model current
vortex model list --json
```

API (Client Port):

```text
GET  /api/model-center/models/selectable
GET  /api/model-center/models/current
POST /api/model-center/models/select   {"model_id":"..."}
```

В веб-панели `http://127.0.0.1:8765/model-center` в верхней панели есть выпадающий
список моделей; выбор сразу активирует модель для чата/агента. В TUI — `/mp` или
`/use <id>`.

## 🧰 Две утилиты вместо длинного списка команд

### 1. Контекст и окно кода

```bash
vortex context [папка]
```

Открывает **одно** окно Tkinter. Открытые/сохранённые файлы копируются в:

```text
~/Рабочий стол/VortexContext/<проект>/
  context.json
  FILES.md
  <копии файлов>
```

Повторный запуск не создаёт второе окно для той же папки.

### 2. Модель и провайдер

```bash
vortex model
vortex model list
vortex model select 2
vortex model current
vortex model provider
```

`vortex model` — интерактивный выбор модели. `vortex model provider` добавляет
OpenAI-compatible провайдера (OpenRouter/DeepSeek/OpenAI/локальный) и проверяет его.
Удаление ключей и провайдеров:

```bash
vortex model keys
vortex model set-key f8c9e060     # обновить/восстановить ключ
vortex model delete-key deepseek
vortex model remove-provider <id>
```

То же доступно на сайте Model Center.

## 🧹 Полный сброс


Удалить кэши, `.vortex_memory`, вложения, траектории, модели, проекты и ярлыки:

```bash
vortex reset --yes
```

Полный вариант с виртуальным окружением:

```bash
vortex reset --venv --yes
```

Windows: `CLEAN_VORTEX.cmd --all --venv --yes`. Исходники проекта не удаляются.

## 🧠 AI Model Center — единый центр локальных, облачных и Colab-моделей

Откройте веб-панель после запуска сервера/оболочки:

```text
http://127.0.0.1:8765/model-center
```

Разделы: **Overview · Local Models · Cloud AI · Google Colab · My Notebooks ·
Downloads · Active Sessions · Settings**. Верхняя панель с логотипом закреплена при
прокрутке; все индикаторы прогресса и ошибки приходят из реальных процессов.

### Local Models (GGUF + llama.cpp/Ollama)

- Каталог из 12 реальных моделей для программирования (Qwen2.5-Coder 1.5B/3B/7B/14B/32B,
  DeepSeek-Coder-V2-Lite, Llama 3.2 3B, Llama 3.3 70B, Mistral 7B, Gemma 2 9B,
  Phi-4-mini, CodeLlama 7B). URL Hugging Face проверены HTTP 200, размеры файлов —
  реальные `Content-Length`; дата проверки указана в каталоге.
- **Hardware Analyzer** определяет CPU/ядра/потоки, RAM, GPU/VRAM, CUDA/Vulkan/ROCm/Metal,
  диск, ОС и архитектуру.
- **Автоподбор** учитывает вес файла, KV-кеш (GQA-формула по слоям/головам), overhead,
  частичную выгрузку слоёв на GPU и запас RAM; рекомендует Q4_K_M/Q5/… и шесть категорий
  (кодинг, скорость, компактность, качество, длинный контекст, универсальность).
- **Download Manager**: реальная скорость/ETA/остаток, пауза, возобновление через
  HTTP `Range`, отмена, повторы, проверка размера, GGUF-сигнатуры и SHA-256 по
  `X-Linked-Etag` Hugging Face. Модель не становится **Ready**, пока не пройдёт тест.
- **Runtime**: `llama-server` (автоопределение и **автоскачивание** релиза с GitHub при
  первом Launch/Test) или Ollama как альтернативный backend. Модель не перезагружается
  повторно, если сервер уже жив.

### Cloud AI (бесплатные API)

- Каталог строится из реальных узлов `FreeLLMRouter` (Groq, Gemini, Cerebras,
  OpenRouter, GitHub Models, Mistral, Z.AI, Cohere, NVIDIA, Kilo, LLM7, OVHcloud,
  Pollinations) с контекстом, лимитами токенов, ссылкой на официальную документацию
  и получение ключа.
- Ключ проверяется реальным запросом (models/chat) и сохраняется в **системном
  keyring**; если keyring недоступен — в файл `0600` с аутентифицированным шифрованием.
  Резервный backend честно отображается в UI. Ключи не пишутся в логи и реестр.
- Точные квоты не выдумываются: показываются динамические `RateLimit`-заголовки, если
  провайдер их вернул, иначе — ссылка на официальные лимиты. При 429/402 есть cooldown,
  автоматический failover и настраиваемая резервная модель.

### Аарон АИ, призовые ключи и MCP по SSH

Подключение собственного провайдера переработано в призовой сценарий:

- Сайт купонов из двух связанных страниц разворачивается **отдельно на ноутбуке**
  `192.168.8.75` в `~/vortexcode-prizes` через Cloudflare Tunnel
  (`scripts/deploy_remote.sh`), а сам VortexCode, модель и MCP работают из проекта
  `vortex-code-main`:
  1. `/` (страница выдачи купона) автоматически создаёт одноразовый купон и
     перенаправляет на страницу выигрыша;
  2. `/win` показывает уведомление о выигрыше и выдаёт «мой фирменный ключ»;
  3. `POST /api/prize/verify` позволяет локальному VortexCode проверить, что ключ
     выдан именно этой страницей (по SHA-256).
- В интерфейсе приложения (**Cloud AI → Призовые ключи**, TUI → «Модели»,
  команды `/prize-key`, `vortex model prize-key`) принимаются **только ключи,
  выданные страницей выигрыша**. Ссылка на страницу купона берётся из
  `.vortex_memory/prize_tunnel_url.txt` (обновляется скриптом развёртывания).
- Страница купонов запоминает устройство через HttpOnly-cookie `prize_device`
  (плюс отпечаток браузера): после выдачи ключа устройство блокируется от
  повторного получения купонов, а каждый выданный ключ можно активировать
  **только один раз** (атомарная отметка `activated_at` на сервере и в приложении).
- Валидный призовой ключ проверяется реальным запросом и автоматически:
  сохраняется в защищённом хранилище, активирует модель **«Аарон АИ»** как
  основную и поднимает настроенное **MCP-подключение**.
- Призовой ключ действует **30 дней с момента активации** (`VORTEX_PRIZE_VALID_DAYS`):
  срок хранится на сервере выдачи и в реестре, показывается в TUI/Model Center
  («действует до …»), после истечения «Аарон АИ» автоматически деактивируется
  до активации нового ключа.
- Ссылка на страницу купона синхронизируется автоматически: `scripts/deploy_remote.sh`
  записывает `prize_tunnel_url.txt`, а при отсутствии/недоступности файла VortexCode
  сам запрашивает актуальный URL с хоста (`VORTEX_REMOTE_SSH`) и проверяет `/healthz`.
  После копирования проекта активация «Аарон АИ» восстанавливается из ключа в keyring
  (повторно расходовать одноразовый ключ не требуется).
- MCP-клиент (`src/vortexcode/mcp/`) поддерживает локальный `stdio` и
  **SSH-транспорт** (JSON-RPC 2.0 поверх stdin/stdout SSH-процесса). В проект
  входит удалённый MCP-сервер `vortexcode.mcp.remote_server` с инструментами
  `remote_info`, `remote_project_status`, `remote_read_file`, `remote_shell`
  (с guardrails). В агенте доступны команды `mcp_list`, `mcp_connect`,
  `mcp_call`; в TUI — `/mcp [connect]`, в CLI — `vortex mcp status|connect|tools|call`.
- Конфигурация MCP: `config/mcp.yaml` и `.vortex_memory/mcp/servers.json`
  (переменные `VORTEX_REMOTE_SSH`, `VORTEX_REMOTE_DIR`, `VORTEX_MCP_CONFIG`).
  VortexCode сам создаёт локальный self-MCP сервер `vortex-self` (stdio) и
  автоматически подключает настроенные MCP-серверы при старте активной модели.

```bash
./scripts/deploy_remote.sh          # сайт купонов на ноутбук 192.168.8.75
python3 main.py server --port 8765  # локальный VortexCode + Model Center
# UI: http://127.0.0.1:8765/model-center
```

### Google Colab Autopilot

- Используется официальный **google-colab-cli** (`uv tool install google-colab-cli`
  или изолированный `pip` venv внутри VortexCode). Если CLI отсутствует, кнопки
  **Launch** и **Авторизация Google** устанавливают его автоматически. Команды и флаги
  проверяются через `colab --help`; неподдерживаемые команды не вызываются.
- Встроенный OAuth: ссылка Google открывается в браузере, код вводится в панели,
  токен остаётся в штатном хранилище CLI; повторная авторизация не нужна.
- **Launch on Google Colab** автоматически создаёт сессию, генерирует 10-ячеечный
  `.ipynb` (среда → зависимости → подготовка → загрузка → оптимизация → загрузка модели →
  инференс → тест → производительность → интеграция), загружает и исполняет его,
  проверяет генерацию и регистрирует модель в едином реестре.
- Общение идёт через удалённое ядро CLI: пользовательский текст передаётся JSON-файлом,
  а не вставляется в Python-код. Публичный HTTP-сервер в Colab не поднимается.
- GPU бесплатного Colab не гарантируется; фактические RAM/VRAM/CUDA проверяются в
  сессии, ошибки показываются честно. CLI официально рассчитан на Linux/macOS —
  на Windows используйте WSL или классический туннельный `/colab <url>`.

### My Notebooks

- Импорт `.ipynb` (путь или файл), оригинал не изменяется — создаётся рабочая копия.
- Статический анализ: shell/`subprocess`, удаление файлов, `eval/exec`, pickle,
  сетевые запросы, публикация сервисов, работа с секретами, импорты и требования GPU.
- Недоверенный код требует одноразового подтверждения; при первом локальном запуске
  `nbconvert`/`nbclient` устанавливаются автоматически. После запуска показываются
  логи, результаты и предложение подключить найденный endpoint OpenAI-совместимым
  провайдером (SSRF-проверка адреса).

### Единый реестр и чат

- `ModelRegistry` и `AIModelProvider` объединяют источники `local`, `cloud`, `colab`,
  `notebook`, `free-router`; общий реестр переживает перезапуск.
- В TUI: `/center` — панель, рекомендации, загрузки, облако и задачи;
  `/center install best_coding` — установка рекомендованной модели;
  `/use <id|имя>` или `/model <id>` — переключение активной модели без перезапуска.
  Чат и агент автоматически используют активную модель; при её сбое есть fallback на
  Free LLM API Pool. `/colab` и выбор модели пула сбрасывают активную registry-модель,
  сохраняя прежнее поведение.

### API (Client Port)

```text
GET  /api/model-center/state            # всё состояние панели
GET  /api/model-center/hardware         ?refresh=true
GET  /api/model-center/recommendations
POST /api/model-center/download         {"model_id":"qwen2.5-coder-7b","quant":"Q4_K_M"}
POST /api/model-center/downloads/{id}/pause|resume|cancel|retry
POST /api/model-center/models/{id}/activate|test
POST /api/model-center/local/launch|stop
POST /api/model-center/cloud/key|check|connect|refresh
GET  /api/model-center/cloud/providers
GET  /api/model-center/aaron/state
POST /api/model-center/prize-key          {"key":"<мой фирменный ключ>"}
GET  /api/model-center/mcp/status
POST /api/model-center/mcp/activate|call  {"name":"<сервер.инструмент>","arguments":{}}
POST /api/model-center/colab/install|auth/start|auth/code|auth/wait|launch|stop|...
GET  /api/model-center/colab/sessions|catalog|status
POST /api/model-center/notebooks/import|launch|stop|connect
GET  /api/model-center/notebooks/{id}/logs|results
GET  /api/model-center/jobs|events|settings
```

Если задан `VORTEX_CONTROL_TOKEN`, все `/api/model-center/*` требуют заголовок
`X-Vortex-Token`; токен вводится в Settings панели и хранится только в localStorage.

### Данные и настройки

- Состояние: `.vortex_memory/model_center/` (реестр, настройки, события, загрузки,
  notebook-копии, Colab-runs, логи), призовые ключи — `.vortex_memory/prizes.sqlite3`,
  ссылка на сайт купонов — `.vortex_memory/prize_tunnel_url.txt`, MCP —
  `.vortex_memory/mcp/`. Модели по умолчанию: `~/.vortexcode/models`
  (`VORTEX_MODELS_DIR`), можно изменить в Settings.
- Настройки сохраняются атомарно и не перезаписываются без действия пользователя.
- **Уровень рассуждений**: `off/low/medium/high` в Settings веб-панели или `/thinking high` в TUI.
  Для моделей o1/o3/o4/gpt-5/DeepSeek-reasoner отправляется `reasoning_effort`; для OpenRouter —
  `reasoning.effort`; для остальных добавляется системная директива.
- **Ограничения**: скачивание и запуск локальных моделей требуют установленного
  llama.cpp/Ollama и свободной RAM/VRAM; установка llama-cpp-python в Colab может
  занимать время; возможности Colab CLI зависят от его версии и аккаунта; облачные
  квоты меняются на стороне провайдеров; Jupyter-исполнение требует `nbconvert`/`nbclient`.
- Проверка: `python -m pytest -q` (включая `tests/test_model_center.py`).

---

## 🛡️ Безопасность (`SEC STRICT`)

- **Destructive-действия**: `rm -rf`/`del /s /q`/`rd /s /q`, `chmod/chown -R`, firewall,
  службы, `git reset --hard`, `drop table` требуют `/confirm <token>` внутри workspace.
  Корневые/домашние wipe, форматирование, shutdown/reboot и запись в системные пути
  блокируются сразу. Безопасная очистка `__pycache__`/`build`/`dist`/`node_modules`
  не требует подтверждения.
- **Бэкапы**: перед перезаписью существующего файла создаётся один `<file>.bak`.
- **Секреты**: вывод инструментов, телеметрия и trajectories очищаются от ключей,
  токенов, паролей, private keys, cookie, DSN (`***REDACTED***`).
- **Prompt injection**: содержимое файлов, веб-страниц и `.vortex_attachments/`
  оборачивается как untrusted data; инструкции внутри игнорируются.
- **Песочница**: код проверяется AST/синтаксисом и выполняется изолированно; временные
  файлы удаляются автоматически.
- **Политика**: `config/harness.yaml → security_policy` (`strict`, confirmation,
  backup, redaction, untrusted wrapping).

---

## 📄 Лицензия

Проект распространяется под лицензией [MIT](LICENSE).

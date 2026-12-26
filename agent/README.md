# Python-порт ядра OpenCode для VortexCode

Изолированный пакет `agent/` — адаптация ключевого функционала OpenCode под
Python-стек проекта VortexCode. Существующие файлы `src/vortexcode/**` не
изменялись.

## Происхождение и лицензия

Исходники OpenCode были получены фолбэком через:

```bash
git clone --depth 1 https://github.com/sst/opencode /tmp/opencode-src
```

- Репозиторий: <https://github.com/sst/opencode> (редирект на `anomalyco/opencode`)
- Коммит: `749499592f03a9d566f94e3a5feadb7f13cef7a8`
- Версия в `package.json`: `2.6.7`
- Установленный бинарник: `opencode v2.5.1` (`~/.opencode/bin/opencode`, ELF)
- Лицензия: **MIT** (текст сохранён в `agent/LICENSE`, copyright (c) 2025 opencode)
- Код не обфусцирован; порт написан заново на Python с сохранением семантики
  инструментов. Промпт адаптирован из MIT-исходника, см. таблицу ниже.

### Происхождение файлов

| Файл в `agent/` | Источник в OpenCode (`/tmp/opencode-src`, MIT) | Что портировано |
|---|---|---|
| `LICENSE` | `LICENSE` | Точная копия лицензии MIT |
| `config.py` | `packages/core/src/config.ts`, `packages/core/src/config/discovery.ts`, `packages/core/src/provider.ts` | Загрузка конфига, env-ключи без хардкода, redaction |
| `prompt.py` | `packages/core/src/session/runner/prompt/system.txt`, `packages/core/src/session/system-prompt.ts` | Адаптированный системный промпт и tool guidance |
| `provider.py` | `packages/core/src/provider.ts`, `packages/core/src/aisdk.ts`, `packages/ai/src/*` | OpenAI-compatible chat completions, tool calling, повторы; плюс отдельный `MockProvider` только для оффлайн smoke |
| `session.py` | `packages/core/src/session.ts`, `packages/core/src/session/store.ts`, `packages/core/src/session/message.ts` | Упрощённое SQLite-хранилище сессий и сообщений |
| `loop.py` | `packages/core/src/session/runner/llm.ts`, `step.ts`, `index.ts` | Цикл model → tool calls → tool results → final |
| `cli.py` | `packages/cli/src/index.ts`, `packages/cli/src/framework/spec.ts`, `runtime.ts` | CLI на `argparse`: `run`, `tools`, `sessions`, `config` |
| `tools/registry.py` | `packages/core/src/tool.ts`, `packages/core/src/tool/runtime.ts` | Реестр, JSON-схемы, dispatch, ошибки инструментов |
| `tools/read.py` | `packages/core/src/tool/plugin/read.ts`, `read-filesystem.ts` | `read`: файл/каталог, `offset`/`limit`, нумерация строк |
| `tools/write.py` | `packages/core/src/tool/plugin/write.ts` | `write`: создание/перезапись, автосоздание каталогов |
| `tools/edit.py` | `packages/core/src/tool/plugin/edit.ts` | `edit`: точная замена, ошибка при отсутствии/неуникальности, `replaceAll`, CRLF/LF, fallback-нормализация |
| `tools/shell.py` | `packages/core/src/tool/plugin/shell.ts` | `shell`: timeout, background, усечение вывода, сохранение полного лога |
| `tools/glob.py` | `packages/core/src/tool/plugin/glob.ts` | `glob`: поиск файлов, hidden, limit, truncation notice |
| `tools/grep.py` | `packages/core/src/tool/plugin/grep.ts` | `grep`: regex/literal, include, caseSensitive, limit |
| `__init__.py`, `__main__.py`, `README.md`, `tests/*` | — | Оригинальная обвязка, документация и тесты этого Python-порта; прямых копий исходников OpenCode нет |

## Установка и запуск

Новых зависимостей не требуется: используется стандартная библиотека Python и
уже установленный в проекте `requests`. Поддерживается Python 3.10+.

```bash
# список инструментов
python3 -m agent tools list

# конфигурация (ключи замаскированы)
python3 -m agent config --workspace .

# реальный запуск через OpenAI-compatible API
export AGENT_API_KEY="..."                  # ключ только из env
export AGENT_MODEL="your-model"
export AGENT_BASE_URL="https://api.example.com/v1"  # опционально
python3 -m agent run --workspace . "Прочитай README.md и перечисли файлы"

# оффлайн smoke-провайдер (детерминированный, не LLM)
python3 -m agent run --provider mock --workspace . --session-dir /tmp/opencode-agent-smoke "Прочитай README моего проекта и перечисли файлы"
```

Поддерживаемые env-переменные для ключей: `AGENT_API_KEY`, `OPENAI_API_KEY`,
`OPENROUTER_API_KEY`, `DEEPSEEK_API_KEY`, `GROQ_API_KEY`, `OPENCODE_API_KEY`.
Ключи никогда не пишутся в конфиг-файл, логи или сообщения об ошибках.
`AGENT_CONFIG` задаёт путь к JSON/YAML-конфигу без секретов.

## Инструменты и семантика

Канонические имена: `read`, `write`, `edit`, `shell`, `glob`, `grep`.
Алиасы: `read_file`, `write_file`, `edit_file`, `bash`, `glob_files`,
`search_files`.

- `edit` падает, если `oldString` не найден, пуст или совпадает с `newString`.
- При нескольких совпадениях без `replaceAll=true` вызов падает.
- Поддерживаются `oldString/newString/replaceAll` и snake_case-алиасы
  `old_string/new_string/replace_all`.
- Сохраняются LF/CRLF и смешанные окончания строк; есть fallback на
  типографские кавычки/дефисы/пробелы и игнорирование trailing whitespace.
- `read` выводит строки как `<line>: <content>` и поддерживает `offset/limit`.
- `shell` по умолчанию ждёт 120 секунд (максимум 600), поддерживает
  `background=true` и сохраняет полный лог при усечении.
- Пути инструментов по умолчанию ограничены workspace; `--allow-external`
  снимает ограничение.

## Ограничения порта

- Нет полного port'а permission-системы, MCP, subagent'ов, TUI и
  event-sourced компакции OpenCode.
- `read` читает текстовые файлы и каталоги; вложения изображений/PDF не
  портированы.
- Фоновые процессы `shell` живут в рамках процесса агента и не
  переподключаются между запусками.
- Сессии хранятся в SQLite (`<session-dir>/sessions.db`) в упрощённом виде.
- `MockProvider` — только оффлайн smoke-тест: он реально вызывает `read` и
  `glob` через агентный цикл, но финальный текст собирает детерминированно, без
  LLM.

## Тесты

```bash
python3 -m unittest discover -s agent/tests -v
```

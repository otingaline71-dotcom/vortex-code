# Плагины VortexCode — директория `plugins/`

В корне проекта лежит пользовательская система плагинов. Ядро VortexCode при старте
сканирует `plugins/*.py`, импортирует каждый модуль, ищет переменную `plugin`
(экземпляр `VortexPlugin`) и регистрирует его команды и хуки.

## Плагин `ev3_cpp` (сборка C++ под LEGO EV3)

Назначение: генерирует C++ код для EV3, кросс-компилирует под ARM, создаёт
`.rbf`-лаунчер для официальной прошивки и заливает на робота через `ev3duder`.

### Тулчейн: ARM GCC + EV3-API (c4ev3) + ev3duder

1. **ARM cross-compiler** (soft-float `arm-linux-gnueabi`):
   ```
   Debian/Ubuntu: sudo apt install g++-arm-linux-gnueabi
   ```
   На Fedora/других дистрибутивах надёжнее готовый toolchain c4ev3
   (GCC под стоковую прошивку EV3):
   ```
   https://github.com/c4ev3/C4EV3.Toolchain/releases
   # распакуйте архив и добавьте .../bin в PATH
   ```
   Либо укажите компилятор вручную: `export EV3_CXX=/путь/arm-linux-gnueabi-g++`.

2. **EV3-API (c4ev3)** — заголовки `ev3.h` и статическая библиотека `libev3api.a`:
   ```
   git clone https://github.com/c4ev3/EV3-API.git
   cd EV3-API
   make CROSS_COMPILE=arm-linux-gnueabi-
   export EV3_API_ROOT=$PWD
   ```
   Плагин ищет `EV3_API_ROOT/include/ev3.h` и `EV3_API_ROOT/lib/libev3api.a`
   (также поддерживаются `installed/`, `C4EV3_ROOT` и `pkg-config ev3-api`).

3. **ev3duder** — заливка и запуск на кирпиче:
   ```
   git clone --recursive https://github.com/c4ev3/ev3duder.git
   cd ev3duder
   make && sudo make install
   ```

4. Проверить всё сразу:
   ```
   vortex ev3 setup
   ```

### Первая сборка

```bash
vortex ev3 setup                     # диагностика тулчейна и API
vortex ev3 new demo                  # main.cpp + Makefile + CMakeLists.txt
vortex ev3 build demo                # build/demo.elf + build/demo.rbf
vortex ev3 deploy demo --run         # USB по умолчанию
# или по Wi-Fi:
export EV3_IP=192.168.1.100
vortex ev3 deploy demo --run
```

В интерактивной оболочке VortexCode те же команды выполняются через `!`:

```
!ev3 setup
!ev3 new demo
!ev3 build demo
!ev3 deploy demo --run
```

### Команды плагина

| Команда | Описание |
|---------|----------|
| `vortex ev3 new <имя>` | Создать скелет C++-проекта (`main.cpp`, `Makefile`, `CMakeLists.txt`) |
| `vortex ev3 build <имя> [--clean]` | Собрать `build/<имя>.elf` и `.rbf` (ELF-компилятор + EV3-API) |
| `vortex ev3 deploy <имя> [--run] [--usb\|--tcp[=IP]\|--serial[=DEV]] [--remote-dir=ПУТЬ]` | Залить ELF+RBF и опционально запустить |
| `vortex ev3 run <имя> [...]` | Запустить уже залитый RBF на роботе |
| `vortex ev3 list` | Показать проекты и размеры ELF/RBF |
| `vortex ev3 clean <имя>` | Удалить каталог `build/` |
| `vortex ev3 setup` | Диагностика: компилятор, EV3-API, ev3duder, транспорт, проекты |

### Переменные окружения

| Переменная | Назначение |
|------------|-----------|
| `EV3_CXX` | Явный путь к ARM cross-compiler |
| `EV3_API_ROOT` / `C4EV3_ROOT` | Корень EV3-API (`include/ev3.h`, `lib/libev3api.a`) |
| `EV3_IP` | IP робота (включает `--tcp=IP`) |
| `EV3_CONN` | `usb` \| `tcp` \| `serial` |
| `EV3_SERIAL` | Последовательный порт (например `/dev/rfcomm0`) |
| `EV3_REMOTE_DIR` | Каталог на EV3 (по умолчанию `/home/root/lms2012/prjs/BrkProg_SAVE`) |

### Пример проекта

См. `examples/hello_ev3/` — программа «мотор вперёд 3 оборота, пауза, назад»
(`main.cpp` + `CMakeLists.txt`).

### Хуки

Плагин регистрирует хук `on_prompt`: если в промпте пользователя есть слова
`ev3`, `mindstorms`, `lego`, `робот` — в контекст LLM добавляется системная
инструкция с правильным API (`<ev3.h>`, `RotateMotor`, `Wait`, `int main()`).

### Управление плагинами

```bash
vortex plugins list      # список загруженных плагинов
vortex plugins reload    # перезагрузить без рестарта ядра
vortex plugins enable ev3_cpp
vortex plugins disable ev3_cpp
```

В оболочке: `/plugins`, `/plugin ev3_cpp on|off`.

### Обработка ошибок

Ошибки в плагинах не роняют ядро VortexCode: они ловятся, логируются в `stderr`,
работа продолжается.

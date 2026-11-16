# ☁️ Google Colab — Модель `Huihui-Qwen3.8-27B-Coder390-EfficientThink-abliterated`

Все файлы и блокноты для запуска модели **Huihui-Qwen3.8-27B-Coder390** ([HuggingFace](https://huggingface.co/huihui-ai/Huihui-Qwen3.8-27B-Coder390-EfficientThink-abliterated)) собраны в этой папке (`/home/ronimakaroni/Документы/гугл колаб` и `colab/`).

---

## 📂 Содержимое папки:
1. **[`Huihui_Qwen_27B_Colab_Server.ipynb`](Huihui_Qwen_27B_Colab_Server.ipynb)** — Готовый ноутбук Jupyter для Google Colab (`Файл -> Загрузить блокнот`).
2. **[`run_huihui_qwen_colab.py`](run_huihui_qwen_colab.py)** — Тот же код в виде чистого Python-скрипта для запуска в терминале или ячейке Colab.
3. **[`local_client_port_connector.py`](local_client_port_connector.py)** — Локальный коннектор ПК к туннелю Colab.
4. **[`START_COLAB_CONNECTOR.sh`](START_COLAB_CONNECTOR.sh)** — Быстрый запуск коннектора на Linux (использует `.venv` проекта VortexCode; также можно нажать `F5` в VS Code).
5. **[`colab_worker_server.py`](colab_worker_server.py)** & **[`VortexCode_Colab_GPU_Node.ipynb`](VortexCode_Colab_GPU_Node.ipynb)** — Дополнительные утилиты для связи через REST API.

---

## 🚀 Как запустить модель в Google Colab:
1. Откройте **Google Colab** (с ускорителем GPU: `Среда выполнения -> Сменить среду -> T4 GPU`).
2. Загрузите файл **[`Huihui_Qwen_27B_Colab_Server.ipynb`](Huihui_Qwen_27B_Colab_Server.ipynb)**.
3. Запустите **Ячейку 1** (установка Ollama, Cloudflared и загрузка `Huihui-Qwen3.8-27B-Coder390` в квантизации `Q3_K_M` / `IQ4_XS`).
4. Запустите **Ячейку 2** — она выведет ссылку вида `https://xxxx.trycloudflare.com` и автоматически передаст её в буфер обмена (на Linux поддерживаются `wl-paste`, `xclip`, `xsel` или ввод/вставка прямо в терминал).

---

## ⚡ Подключение к VortexCode на Linux / в VS Code:
В терминале введите:
```bash
vortex
# или ./START_VORTEX.sh
```
Для запуска коннектора отдельно:
```bash
./START_COLAB_CONNECTOR.sh
```
Либо откройте любую из папок в **VS Code** и нажмите `F5` (конфигурация запуска уже настроена).
И внутри агента укажите новый туннель:
```text
/colab https://xxxx.trycloudflare.com huihui-coder
```
*(Также поддерживается прежнее имя `huihui-qwen`, так как скрипт автоматически регистрирует оба алиаса).*

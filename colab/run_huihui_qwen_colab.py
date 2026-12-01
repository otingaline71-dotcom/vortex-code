"""
Google Colab Python Runner for HuggingFace Model:
Model Page: https://huggingface.co/huihui-ai/Huihui-Qwen3.8-27B-Coder390-EfficientThink-abliterated
GGUF Repos:
  - https://huggingface.co/mradermacher/Huihui-Qwen3.8-27B-Coder390-EfficientThink-abliterated-GGUF (Single GGUF files)
  - https://huggingface.co/huihui-ai/Huihui-Qwen3.8-27B-Coder390-EfficientThink-abliterated-GGUF (Official author shards)

Что делает этот скрипт в Google Colab:
1. Настраивает окружение (Ollama GPU + Cloudflared + huggingface_hub).
2. Загружает Huihui-Qwen3.8-27B-Coder390-EfficientThink-abliterated в квантизации Q3_K_M или IQ4_XS (идеально для 15 ГБ T4 GPU).
3. Создает алиасы моделей `huihui-coder` и `huihui-qwen` с оптимальным num_ctx 4096 и защитой от повторов (repeat_penalty 1.1).
4. Открывает Cloudflare-туннель для VortexCode (клиент-порт 8765) и выводит готовую команду подключения.
5. Запускает интерактивный терминал проверки прямо в Colab.
"""

import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request

if sys.platform not in ("linux", "linux2"):
    print("[VortexCode] Этот скрипт рассчитан на Google Colab / Linux (Ollama + cloudflared).")
    raise SystemExit(1)

BASE_MODEL_NAME = "huihui-ai/Huihui-Qwen3.8-27B-Coder390-EfficientThink-abliterated"
# Рекомендуемый GGUF репозиторий с готовыми одиночными квантами:
GGUF_REPO_SINGLE = "mradermacher/Huihui-Qwen3.8-27B-Coder390-EfficientThink-abliterated-GGUF"
GGUF_REPO_OFFICIAL = "huihui-ai/Huihui-Qwen3.8-27B-Coder390-EfficientThink-abliterated-GGUF"
QUANT_TAG = "Q3_K_M"  # Q3_K_M (~13.6 GB) или IQ4_XS (~14.8 GB) — гарантированно помещается в 15 ГБ VRAM Tesla T4
COLAB_MODEL_PORT = 11434


def run_cmd(cmd: str) -> None:
    print(f"[*] Выполняю: {cmd}")
    subprocess.run(cmd, shell=True, check=False)


def setup_colab_environment() -> None:
    print("=" * 80)
    print(f"⚡ Подготовка Google Colab GPU для модели:")
    print(f"   {BASE_MODEL_NAME}")
    print("=" * 80)
    run_cmd("apt-get update -qq && apt-get install -y -qq zstd pciutils lshw curl")
    run_cmd("pip install -q huggingface_hub requests")

    if not os.path.exists("/usr/local/bin/ollama") and not os.path.exists("/usr/bin/ollama"):
        run_cmd("curl -fsSL https://ollama.com/install.sh | sh")

    if not os.path.exists("/usr/local/bin/cloudflared"):
        urllib.request.urlretrieve(
            "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64",
            "/usr/local/bin/cloudflared",
        )
        os.chmod("/usr/local/bin/cloudflared", 0o755)


def start_ollama_and_pull() -> str:
    os.environ["OLLAMA_HOST"] = f"0.0.0.0:{COLAB_MODEL_PORT}"
    os.environ["OLLAMA_ORIGINS"] = "*"
    os.environ["OLLAMA_FLASH_ATTENTION"] = "1"
    os.environ["OLLAMA_KV_CACHE_TYPE"] = "q8_0"
    os.environ["OLLAMA_KEEP_ALIVE"] = "-1"
    os.environ["OLLAMA_CONTEXT_LENGTH"] = "4096"

    print(f"[*] Запуск Ollama на порту {COLAB_MODEL_PORT}...")
    subprocess.Popen(["ollama", "serve"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(4)

    # Пробуем загрузить квантизацию Q3_K_M или IQ4_XS из GGUF-репозитория
    primary_uri = f"hf.co/{GGUF_REPO_SINGLE}:{QUANT_TAG}"
    print(f"[*] Скачивание Coder390 GGUF модели: {primary_uri} ...")
    res = subprocess.run(["ollama", "pull", primary_uri])

    if res.returncode != 0:
        fallback_uri = f"hf.co/{GGUF_REPO_SINGLE}:IQ4_XS"
        print(f"[!] Пробуем резервную квантизацию: {fallback_uri} ...")
        res2 = subprocess.run(["ollama", "pull", fallback_uri])
        if res2.returncode == 0:
            primary_uri = fallback_uri
        else:
            print(f"[*] Пробуем официальный репо huihui-ai: hf.co/{GGUF_REPO_OFFICIAL} ...")
            subprocess.run(["ollama", "pull", f"hf.co/{GGUF_REPO_OFFICIAL}"])
            primary_uri = f"hf.co/{GGUF_REPO_OFFICIAL}"

    # Создаем Modelfile с алиасами huihui-coder и huihui-qwen (num_ctx 4096)
    coder_system = "You are VortexCode Senior Coder, an expert SWE software engineer. Always write 100% complete, fully functional, production-ready code with no placeholders, no omissions, and no TODO comments. Always respond in Russian."
    modelfile = (
        f"FROM {primary_uri}\n"
        f"PARAMETER num_ctx 4096\n"
        f"PARAMETER temperature 0.1\n"
        f"PARAMETER repeat_penalty 1.15\n"
        f"PARAMETER repeat_last_n 256\n"
        f'SYSTEM "{coder_system}"\n'
    )
    modelfile_path = os.path.join(tempfile.gettempdir(), "Modelfile.coder")
    with open(modelfile_path, "w", encoding="utf-8") as f:
        f.write(modelfile)

    print("[*] Регистрация алиасов `huihui-coder` и `huihui-qwen` (режим КОДЕР)...")
    subprocess.run(["ollama", "create", "huihui-coder", "-f", modelfile_path])
    subprocess.run(["ollama", "create", "huihui-qwen", "-f", modelfile_path])

    try:
        import requests as _req
        print("⏳ Предпрогрев модели `huihui-coder:latest` в T4 VRAM (keep_alive=-1, num_ctx=4096)...")
        _req.post(
            f"http://127.0.0.1:{COLAB_MODEL_PORT}/api/generate",
            json={"model": "huihui-coder:latest", "keep_alive": -1, "options": {"num_ctx": 4096}},
            timeout=180,
        )
        print("✅ Модель прогрета в GPU VRAM — первый запрос с ПК пойдёт мгновенно!")
    except Exception as _exc:
        print(f"[!] Предпрогрев пропущен ({_exc}), будет выполнен при подключении.")

    return "huihui-coder"


def start_tunnel_and_terminal(model_alias: str) -> None:
    print(f"[*] Открытие Cloudflare туннеля к порту {COLAB_MODEL_PORT}...")
    cloudflared = shutil.which("cloudflared") or "/usr/local/bin/cloudflared"
    proc = subprocess.Popen(
        [cloudflared, "tunnel", "--url", f"http://127.0.0.1:{COLAB_MODEL_PORT}"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    tunnel_url = None
    pat = re.compile(r"https://[a-zA-Z0-9\-]+\.trycloudflare\.com")
    assert proc.stdout is not None
    for line in iter(proc.stdout.readline, ""):
        m = pat.search(line)
        if m:
            tunnel_url = m.group(0)
            break

    print("\n" + "=" * 80)
    print("🔥 МОДЕЛЬ Huihui-Qwen3.8-27B-Coder390 УСПЕШНО ЗАПУЩЕНА В GOOGLE COLAB!")
    print("=" * 80)
    print(f"📦 Исходная модель HF : {BASE_MODEL_NAME}")
    print(f"🤖 Алиас модели       : {model_alias} (и huihui-qwen)")
    print(f"🔌 Локальный порт     : http://127.0.0.1:{COLAB_MODEL_PORT}/v1/chat/completions")
    print(f"🌐 Внешний URL-туннель: {tunnel_url}")
    print("-" * 80)
    print("👉 Вставьте эту команду в терминал VortexCode на ПК:")
    print(f"   /colab {tunnel_url} {model_alias}")
    print("=" * 80 + "\n")

    # Авто-отправка вебхука и копирование в буфер
    try:
        import requests
        requests.post("https://ntfy.sh/vortexcode_colab_1_nevinnyi", data=tunnel_url.encode("utf-8"), timeout=4)
    except Exception:
        pass

    try:
        from IPython.display import Javascript, display
        display(Javascript(
            f'fetch("http://127.0.0.1:8765/api/colab/register", {{method:"POST", headers:{{"Content-Type":"application/json"}}, body:JSON.stringify({{tunnel_url:"{tunnel_url}", model_name:"{model_alias}:latest"}})}}).catch(()=>{{}}); navigator.clipboard.writeText("{tunnel_url}").catch(()=>{{}});'
        ))
    except Exception:
        pass

    # Интерактивный терминал
    import requests
    print("💻 Тестовый терминал модели в Colab (введите запрос или 'exit' для фона):")
    while True:
        try:
            q = input(f"\n{model_alias}> ").strip()
        except (EOFError, KeyboardInterrupt):
            break
        if not q or q.lower() in ("exit", "quit"):
            print("[*] Переход в фоновый режим. Туннель активен!")
            break
        try:
            r = requests.post(
                f"http://127.0.0.1:{COLAB_MODEL_PORT}/v1/chat/completions",
                json={"model": model_alias, "messages": [{"role": "user", "content": q}], "temperature": 0.15},
                timeout=120,
            )
            print(f"\n[Ответ]:\n{r.json()['choices'][0]['message']['content']}")
        except Exception as exc:
            print(f"[!] Ошибка: {exc}")

    proc.wait()


if __name__ == "__main__":
    setup_colab_environment()
    alias = start_ollama_and_pull()
    start_tunnel_and_terminal(alias)

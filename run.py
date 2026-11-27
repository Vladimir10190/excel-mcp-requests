import os
import socket
import subprocess
import time
from pathlib import Path

import httpx
import uvicorn
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
RUNTIME = ROOT / ".runtime"
LOCAL_PORT = 8766


def start_model():
    executable = RUNTIME / "llama" / "llama-server.exe"
    weights = RUNTIME / "Qwen3-1.7B-Q8_0.gguf"
    if not executable.is_file() or not weights.is_file():
        raise SystemExit("Локальная модель не установлена. Выполните setup.ps1.")
    try:
        with socket.create_connection(("127.0.0.1", LOCAL_PORT), timeout=1):
            pass
    except OSError:
        pass
    else:
        raise SystemExit(f"Порт модели {LOCAL_PORT} занят. Остановите старый процесс модели.")
    log_path = RUNTIME / "llama-server.log"
    with log_path.open("wb") as log:
        process = subprocess.Popen(
            [str(executable), "--model", weights.name, "--alias", "qwen3-1.7b",
             "--host", "127.0.0.1", "--port", str(LOCAL_PORT), "--ctx-size", "4096",
             "--parallel", "1", "--threads", str(min(8, os.cpu_count() or 4)),
             "--n-gpu-layers", "0", "--reasoning", "off", "--cors-origins", "localhost"],
            cwd=RUNTIME, stdout=log, stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    return process


def wait_for_model(process):
    deadline = time.monotonic() + 100
    with httpx.Client(timeout=2, trust_env=False) as http:
        while time.monotonic() < deadline and process.poll() is None:
            try:
                if http.get(f"http://127.0.0.1:{LOCAL_PORT}/health").is_success:
                    return
            except httpx.HTTPError:
                pass
            time.sleep(0.5)
    raise SystemExit(f"Модель не запустилась. Подробности в {RUNTIME / 'llama-server.log'}")


def main():
    load_dotenv(ROOT / ".env")
    model = None
    try:
        if not os.getenv("LLM_BASE_URL"):
            print("Загрузка локальной модели Qwen…", flush=True)
            model = start_model()
            wait_for_model(model)
        uvicorn.run("app:app", host="127.0.0.1", port=8765)
    finally:
        if model and model.poll() is None:
            model.terminate()
            try:
                model.wait(timeout=5)
            except subprocess.TimeoutExpired:
                model.kill()
                model.wait()


if __name__ == "__main__":
    main()

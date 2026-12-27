"""
Прямой прогон файла через Gladia API в обход десктоп-приложения — на случай если
tauri dev даёт gladia_transient (429/5xx) на upload/create_job, где нет ретраев.
Этот скрипт ретраит upload и create_job тоже, не только polling.

Usage: python gladia_direct.py <путь_к_файлу.mp3> [--out транскрипт.md]
"""
import argparse
import os
import sys
import time
import json
from pathlib import Path

import requests

GLADIA_API_BASE = "https://api.gladia.io"
POLL_INTERVAL_S = 5
MAX_POLL_MINUTES = 60
UPLOAD_MAX_RETRIES = 5
JOB_MAX_RETRIES = 5


def load_api_key() -> str:
    env_path = Path(__file__).resolve().parents[1] / ".env"
    for line in env_path.read_text(encoding="utf-8").splitlines():
        if line.startswith("GLADIA_API_KEY="):
            return line.split("=", 1)[1].strip()
    raise SystemExit("GLADIA_API_KEY не найден в .env")


def is_transient(status_code: int) -> bool:
    return status_code in (408, 425, 429) or 500 <= status_code < 600


def upload_file(api_key: str, file_path: Path) -> str:
    for attempt in range(1, UPLOAD_MAX_RETRIES + 1):
        print(f"[upload] попытка {attempt}/{UPLOAD_MAX_RETRIES}...", flush=True)
        try:
            with file_path.open("rb") as f:
                response = requests.post(
                    f"{GLADIA_API_BASE}/v2/upload",
                    headers={"x-gladia-key": api_key},
                    files={"audio": (file_path.name, f, "audio/mpeg")},
                    timeout=30 * 60,
                )
        except requests.RequestException as exc:
            if attempt < UPLOAD_MAX_RETRIES:
                wait_s = min(30 * attempt, 120)
                print(f"[upload] сетевой обрыв ({exc.__class__.__name__}), жду {wait_s}с", flush=True)
                time.sleep(wait_s)
                continue
            raise SystemExit(f"[upload] исчерпаны попытки после сетевого обрыва: {exc}")

        if response.ok:
            audio_url = response.json()["audio_url"]
            print(f"[upload] ок: {audio_url}", flush=True)
            return audio_url
        if is_transient(response.status_code) and attempt < UPLOAD_MAX_RETRIES:
            wait_s = min(30 * attempt, 120)
            print(f"[upload] transient {response.status_code}, жду {wait_s}с", flush=True)
            time.sleep(wait_s)
            continue
        raise SystemExit(f"[upload] упал: {response.status_code} {response.text}")
    raise SystemExit("[upload] исчерпаны попытки")


def create_job(api_key: str, audio_url: str) -> dict:
    for attempt in range(1, JOB_MAX_RETRIES + 1):
        print(f"[job] попытка {attempt}/{JOB_MAX_RETRIES}...", flush=True)
        try:
            response = requests.post(
                f"{GLADIA_API_BASE}/v2/pre-recorded",
                headers={"Content-Type": "application/json", "x-gladia-key": api_key},
                json={
                    "audio_url": audio_url,
                    "language_config": {"languages": ["ru", "en"], "code_switching": True},
                    "sentences": True,
                    "subtitles": False,
                    "diarization": False,
                },
                timeout=60,
            )
        except requests.RequestException as exc:
            if attempt < JOB_MAX_RETRIES:
                wait_s = min(30 * attempt, 120)
                print(f"[job] сетевой обрыв ({exc.__class__.__name__}), жду {wait_s}с", flush=True)
                time.sleep(wait_s)
                continue
            raise SystemExit(f"[job] исчерпаны попытки после сетевого обрыва: {exc}")

        if response.ok:
            payload = response.json()
            print(f"[job] создана: {payload['id']}", flush=True)
            return payload
        if is_transient(response.status_code) and attempt < JOB_MAX_RETRIES:
            wait_s = min(30 * attempt, 120)
            print(f"[job] transient {response.status_code}, жду {wait_s}с", flush=True)
            time.sleep(wait_s)
            continue
        raise SystemExit(f"[job] упал: {response.status_code} {response.text}")
    raise SystemExit("[job] исчерпаны попытки")


def poll(api_key: str, result_url: str) -> dict:
    deadline = time.time() + MAX_POLL_MINUTES * 60
    consecutive_failures = 0
    while time.time() < deadline:
        try:
            response = requests.get(
                result_url, headers={"x-gladia-key": api_key}, timeout=60
            )
        except requests.RequestException as exc:
            consecutive_failures += 1
            print(f"[poll] сетевая ошибка: {exc}", flush=True)
            if consecutive_failures >= 10:
                raise SystemExit("[poll] слишком много сетевых ошибок подряд")
            time.sleep(POLL_INTERVAL_S)
            continue

        if response.ok:
            payload = response.json()
            status = payload.get("status")
            print(f"[poll] status={status}", flush=True)
            if status == "done":
                return payload
            if status == "error":
                raise SystemExit(f"[poll] Gladia вернула error: {json.dumps(payload)[:500]}")
            consecutive_failures = 0
        elif is_transient(response.status_code):
            consecutive_failures += 1
            print(f"[poll] transient {response.status_code} ({consecutive_failures}/10)", flush=True)
            if consecutive_failures >= 10:
                raise SystemExit("[poll] слишком много transient-ошибок подряд")
        else:
            raise SystemExit(f"[poll] упал: {response.status_code} {response.text}")

        time.sleep(POLL_INTERVAL_S)

    raise SystemExit("[poll] таймаут — не done за 60 минут")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("file", type=Path)
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args()

    if not args.file.exists():
        raise SystemExit(f"файл не найден: {args.file}")

    api_key = load_api_key()
    audio_url = upload_file(api_key, args.file)
    job = create_job(api_key, audio_url)
    result_url = job.get("result_url") or f"{GLADIA_API_BASE}/v2/pre-recorded/{job['id']}"
    payload = poll(api_key, result_url)

    text = payload.get("result", {}).get("transcription", {}).get("full_transcript", "").strip()
    out_path = args.out or args.file.with_suffix(".transcript.md")
    out_path.write_text(text, encoding="utf-8")
    print(f"\nГотово. Транскрипт: {out_path}", flush=True)


if __name__ == "__main__":
    main()

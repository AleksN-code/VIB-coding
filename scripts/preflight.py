"""Preflight — перевірки перед тим, як код покине комп'ютер. Ті самі — у GitHub Actions (CI).

Відповідає на питання: «Чи готовий цей код до commit, push і Pull Request?»

Запуск:
    на ПК (Python, Node і Docker CLI — у контейнері):  docker compose run --rm preflight
    швидко, без збирання образу Render:              docker compose run --rm preflight --skip-docker
    у GitHub Actions (.github/workflows/preflight.yml): python scripts/preflight.py

Перевірки:
    1. файли для production на місці (Dockerfile.render, .env.example, ...)
    2. .env не потрапив у Git
    3. значення з .env не скопійовані в жоден файл Git (лише на ПК — у CI .env немає)
    4. сканер секретів detect-secrets
    5. Python-код компілюється (синтаксис)
    6. автотести (tests/)
    7. production-збірка React (npm ci + npm run build)
    8. збирається образ Dockerfile.render — той самий, що на Render

Усі перевірки виконуються до кінця, навіть якщо якась упала, — видно всі проблеми одразу.
Наприкінці — PREFLIGHT PASSED або PREFLIGHT FAILED (код виходу 1: CI стає червоним).
Значення секретів скрипт ніколи не друкує — лише назви змінних і файлів.
"""

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

REQUIRED_FILES = [
    "Dockerfile.render",
    ".dockerignore",
    ".env.example",
    ".gitignore",
    ".secrets.baseline",
    "requirements.txt",
    "alembic.ini",
    "frontend/package.json",
    "frontend/package-lock.json",
    "frontend/index.html",
]
# Що має бути в Dockerfile.render, щоб Render запустив сайт (див. docs/deploy.md)
RENDER_DOCKERFILE_MUST_HAVE = {
    "--host 0.0.0.0": "сервер має слухати 0.0.0.0, інакше Render його не побачить",
    "${PORT": "порт — зі змінної PORT, яку задає Render",
    "alembic upgrade head": "міграції бази перед стартом",
    "api.render_app:app": "сайт = API + зібраний React",
    "npm run build": "React — production-збірка",
}
ENV_EXAMPLE_KEYS = ["BOT_TOKEN", "DATABASE_URL", "ADMIN_PASSWORD", "GEMINI_API_KEY"]
PYTHON_DIRS = ["api", "app", "migrations", "scripts", "tests", "tools"]
DOCKER_TAG = "car-finance-preflight"
MIN_SECRET_LENGTH = 8  # коротші значення (true, 0, ...) збігаються випадково — не перевіряємо


class CheckFailed(Exception):
    """Перевірка не пройшла — текст пояснює, що виправити."""


class Skipped(Exception):
    """Перевірку пропущено (наприклад, --skip-docker або немає .env у CI)."""


def say(text: str = "") -> None:
    print(text, flush=True)


def run(command: list[str], cwd: Path = ROOT, env: dict | None = None) -> None:
    say("  $ " + " ".join(command))
    result = subprocess.run(command, cwd=cwd, env={**os.environ, **(env or {})})
    if result.returncode != 0:
        raise CheckFailed(f"команда завершилась з кодом {result.returncode}")


def need_tool(name: str, hint: str) -> str:
    path = shutil.which(name)
    if not path:
        raise CheckFailed(f"не знайдено {name}. {hint}")
    return path


def tracked_files() -> list[str]:
    """Файли, які є в Git (з урахуванням ще не закомічених доданих — git add)."""
    output = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, check=True).stdout
    return [name for name in output.decode("utf-8").split("\0") if name]


# ---------- Перевірки ----------


def check_files() -> None:
    missing = [name for name in REQUIRED_FILES if not (ROOT / name).is_file()]
    if missing:
        raise CheckFailed("немає файлів: " + ", ".join(missing))

    dockerfile = (ROOT / "Dockerfile.render").read_text(encoding="utf-8")
    problems = [f"«{text}» — {why}" for text, why in RENDER_DOCKERFILE_MUST_HAVE.items() if text not in dockerfile]
    example = (ROOT / ".env.example").read_text(encoding="utf-8")
    problems += [f".env.example: немає змінної {key}" for key in ENV_EXAMPLE_KEYS if f"{key}=" not in example]
    if problems:
        raise CheckFailed("Dockerfile.render / .env.example:\n    " + "\n    ".join(problems))
    say(f"  {len(REQUIRED_FILES)} файлів на місці; Dockerfile.render: 0.0.0.0, $PORT, міграції, React build")


def check_env_not_in_git() -> None:
    env_files = [
        name for name in tracked_files()
        if Path(name).name == ".env" or (Path(name).name.startswith(".env.") and Path(name).name != ".env.example")
    ]
    if env_files:
        raise CheckFailed("файли з секретами в Git: " + ", ".join(env_files) + " — git rm --cached <файл>")
    ignored = subprocess.run(["git", "check-ignore", "-q", ".env"], cwd=ROOT).returncode == 0
    if not ignored:
        raise CheckFailed(".env не записаний у .gitignore")
    say("  git ls-files: .env у Git немає; .env — у .gitignore")


def read_env_values(path: Path) -> dict[str, str]:
    values = {}
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        if len(value) >= MIN_SECRET_LENGTH:
            values[key.strip()] = value
    return values


def check_env_values_not_copied() -> None:
    env_path = ROOT / ".env"
    if not env_path.is_file():
        raise Skipped("файлу .env немає (у GitHub Actions так і має бути)")
    secrets = {key: value.encode("utf-8") for key, value in read_env_values(env_path).items()}
    found = []
    files = tracked_files()
    for name in files:
        path = ROOT / name
        if not path.is_file():
            continue  # видалений у робочій папці
        data = path.read_bytes()
        found += [f"{key} → {name}" for key, value in secrets.items() if value in data]
    if found:
        # Лише назва змінної й файл — саме значення не друкуємо
        raise CheckFailed("значення з .env знайдено у файлах Git:\n    " + "\n    ".join(found))
    say(f"  {len(secrets)} значень з .env, {len(files)} файлів Git — збігів 0")


def check_detect_secrets() -> None:
    hook = need_tool("detect-secrets-hook", "Встановіть: pip install detect-secrets==1.5.0")
    run([hook, "--baseline", ".secrets.baseline", *tracked_files()])
    say("  detect-secrets: нових секретів не знайдено")


def check_python_compiles() -> None:
    # __pycache__ — у тимчасову папку, щоб не смітити в проєкті
    with tempfile.TemporaryDirectory(prefix="pycache-") as cache:
        run([sys.executable, "-m", "compileall", "-q", *PYTHON_DIRS], env={"PYTHONPYCACHEPREFIX": cache})


def check_tests() -> None:
    run(
        [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-t", "."],
        env={"PYTHONDONTWRITEBYTECODE": "1"},
    )


def check_frontend_build() -> None:
    npm = need_tool("npm", "Потрібен Node.js 22 (на ПК — запускайте через docker compose run --rm preflight).")
    # Збираємо в тимчасовій копії: робочі frontend/node_modules і frontend/dist не чіпаємо
    with tempfile.TemporaryDirectory(prefix="frontend-") as temp:
        frontend = Path(temp) / "frontend"
        shutil.copytree(ROOT / "frontend", frontend, ignore=shutil.ignore_patterns("node_modules", "dist"))
        quiet = {"NPM_CONFIG_UPDATE_NOTIFIER": "false"}  # без «New major version of npm available»
        run([npm, "ci", "--no-audit", "--no-fund", "--loglevel=error"], cwd=frontend, env=quiet)
        run([npm, "run", "build"], cwd=frontend, env=quiet)
        dist = frontend / "dist"
        missing = [name for name in ("index.html", "assets", "favicon.svg") if not (dist / name).exists()]
        if missing:
            raise CheckFailed("у зібраному React (dist) немає: " + ", ".join(missing))


def check_docker_build(skip: bool) -> None:
    if skip:
        raise Skipped("--skip-docker: образ Render не перевірено")
    docker = need_tool("docker", "Потрібен Docker (на ПК — Docker Desktop має бути запущений).")
    run([docker, "build", "--quiet", "-f", "Dockerfile.render", "-t", DOCKER_TAG, "."])
    say(f"  образ {DOCKER_TAG} зібрано з Dockerfile.render")


# ---------- Запуск ----------


def main() -> int:
    parser = argparse.ArgumentParser(description="Перевірки перед commit/push (ті самі — у GitHub Actions)")
    parser.add_argument("--skip-docker", action="store_true", help="не збирати образ Dockerfile.render (швидше)")
    args = parser.parse_args()
    os.chdir(ROOT)

    checks = [
        ("Файли для production", check_files),
        (".env не в Git", check_env_not_in_git),
        ("Значення з .env не в файлах Git", check_env_values_not_copied),
        ("Сканер секретів (detect-secrets)", check_detect_secrets),
        ("Python компілюється", check_python_compiles),
        ("Автотести (tests/)", check_tests),
        ("Production-збірка React", check_frontend_build),
        ("Образ Dockerfile.render", lambda: check_docker_build(args.skip_docker)),
    ]

    results = []
    started = time.monotonic()
    for number, (title, check) in enumerate(checks, 1):
        say(f"\n[{number}/{len(checks)}] {title}")
        step_started = time.monotonic()
        try:
            check()
            status, note = "OK", ""
        except Skipped as reason:
            status, note = "ПРОПУЩЕНО", str(reason)
        except CheckFailed as error:
            status, note = "ПОМИЛКА", str(error)
        except Exception as error:  # непередбачене — теж провал, а не падіння всього скрипта
            status, note = "ПОМИЛКА", f"{type(error).__name__}: {error}"
        seconds = time.monotonic() - step_started
        say(f"  → {status} ({seconds:.0f} с){': ' + note if note else ''}")
        results.append((title, status, note))

    say("\n" + "=" * 60)
    for title, status, _ in results:
        say(f"  {status:<10} {title}")
    say(f"  час: {time.monotonic() - started:.0f} с")
    failed = [title for title, status, _ in results if status == "ПОМИЛКА"]
    if failed:
        say("\nPREFLIGHT FAILED — код поки не пушимо. Виправте: " + "; ".join(failed))
        return 1
    skipped = [title for title, status, _ in results if status == "ПРОПУЩЕНО"]
    say("\nPREFLIGHT PASSED" + (f" (пропущено: {'; '.join(skipped)})" if skipped else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())

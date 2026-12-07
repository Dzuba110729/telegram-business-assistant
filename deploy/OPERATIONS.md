# Сборка для macOS

Сборка рассчитана на macOS arm64 и закреплённый Python 3.12.14. Подготовьте зависимости через `uv sync --locked`. Сборка использует локальный кеш `.uv-cache`, поэтому заполните его установкой и предварительной сборкой пакета.

```sh
UV_CACHE_DIR="$PWD/.uv-cache" uv sync --locked
UV_CACHE_DIR="$PWD/.uv-cache" uv build
uv run --frozen python deploy/build_bundle.py --output /private/tmp/tg-assistant-bundle
/private/tmp/tg-assistant-bundle/python/bin/python3.12 -I -B /private/tmp/tg-assistant-bundle/validate_bundle.py
```

Каталог результата должен быть новым и находиться вне репозитория. Проверка комплекта выполняется без сети, использует тестовую базу и проверяет восстановление копии. Команды управления релизом, установки и отката описаны в справке `manage.py --help`. Команды с `--apply` могут менять системные службы и файлы. Рабочую конфигурацию, базы и резервные копии храните вне репозитория.

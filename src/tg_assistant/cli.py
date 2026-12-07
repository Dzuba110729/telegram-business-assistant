"""Офлайн по умолчанию; сеть включается только явной тестовой командой."""

import argparse
import json
from pathlib import Path
import sys
from datetime import datetime

from tg_assistant.config import ConfigError, load_settings, validate_network_settings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Офлайн-проверка, клиентский и операторский runtime (шаг 5) и ограниченный стенд Telegram."
    )
    parser.add_argument("--config", type=Path, help="явный путь к TOML-конфигурации")
    network = parser.add_mutually_exclusive_group()
    network.add_argument("--telegram-discover", action="store_true", help="разово получить только тестовые ID без подтверждения обновлений")
    network.add_argument("--telegram-preflight", action="store_true", help="проверить Telegram без получения обновлений")
    network.add_argument("--telegram-test-poll", action="store_true", help="включить ограниченный тестовый polling")
    network.add_argument("--storage-init", action="store_true", help="явно создать/мигрировать внешнюю SQLite без сети")
    network.add_argument("--storage-check", action="store_true", help="проверить существующую SQLite только для чтения без сети")
    network.add_argument("--pilot-service", action="store_true", help="долговечное приложение до Ctrl+C, аудитория из явной конфигурации (по умолчанию пилот)")
    network.add_argument("--absence-on", action="store_true", help="включить отсутствие в существующей БД без сети")
    network.add_argument("--absence-off", action="store_true", help="выключить отсутствие в существующей БД без сети")
    network.add_argument("--absence-schedule", action="store_true", help="задать явное расписание в существующей БД без сети")
    network.add_argument("--health", "--status", action="store_true", help="фактическое состояние SQLite и очередей без сети")
    network.add_argument("--backup", action="store_true", help="согласованный и проверенный снимок SQLite без сети")
    network.add_argument("--restore", type=Path, help="проверенная копия для восстановления в --database")
    network.add_argument("--verify-backup", type=Path, help="проверить конкретную копию и manifest без сети")
    network.add_argument("--service-stop", action="store_true", help="запросить штатную остановку локального сервиса")
    parser.add_argument("--backup-dir", type=Path, help="каталог 700 вне Git для резервных копий")
    parser.add_argument("--replace-existing", action="store_true", help="явно заменить существующее назначение после проверок")
    parser.add_argument("--prevent-sleep", action="store_true", help="защита от сна macOS только на время сервиса")
    parser.add_argument("--schedule-start", help="ISO дата с UTC offset")
    parser.add_argument("--schedule-end", help="ISO дата с UTC offset")
    parser.add_argument("--schedule-timezone", help="явная зона IANA")
    parser.add_argument("--database", type=Path, help="явный абсолютный путь SQLite вне репозитория")
    parser.add_argument("--sole-receiver-confirmed", action="store_true", help="подтверждение остановки других получателей этого тестового токена")
    parser.add_argument("--seconds", type=int, default=600, help="длительность polling, 1–3600 секунд")
    args = parser.parse_args(argv)
    try:
        settings = load_settings(args.config)
        if args.database is not None and not (args.storage_init or args.storage_check or args.absence_on or args.absence_off or args.absence_schedule or args.health or args.backup or args.restore or args.service_stop):
            raise ConfigError("--database используется только с командой хранилища.")
        if args.replace_existing and not args.restore:
            raise ConfigError("--replace-existing требует --restore.")
        if args.backup_dir and not args.backup:
            raise ConfigError("--backup-dir требует --backup.")
        if args.prevent_sleep and not args.pilot_service:
            raise ConfigError("--prevent-sleep требует --pilot-service.")
        if not 1 <= args.seconds <= 3600:
            raise ConfigError("--seconds: допустимы 1–3600 секунд.")
        if any((args.schedule_start, args.schedule_end, args.schedule_timezone)) and not args.absence_schedule:
            raise ConfigError("Параметры расписания требуют --absence-schedule.")
        if args.absence_schedule and not all((args.schedule_start, args.schedule_end, args.schedule_timezone)):
            raise ConfigError("Расписание требует начала, конца и явного часового пояса.")
        if args.telegram_preflight or args.telegram_test_poll or args.telegram_discover or args.pilot_service:
            validate_network_settings(settings, args.config, discovery=args.telegram_discover, pilot=args.pilot_service)
            if (args.telegram_test_poll or args.telegram_discover or args.pilot_service) and not args.sole_receiver_confirmed:
                raise ConfigError("Сначала проверьте получателя токена; чтение обновлений требует --sole-receiver-confirmed.")
    except ConfigError as error:
        print(f"Ошибка конфигурации: {error}", file=sys.stderr)
        return 2

    if args.health or args.backup or args.restore or args.verify_backup or args.service_stop:
        from tg_assistant.operations import health, backup, restore, verify_backup
        from tg_assistant.service import request_stop
        from tg_assistant.storage import StorageError
        from tg_assistant.telegram_test import TestModeError
        try:
            path = args.database or settings.database_path
            if path is None and not args.verify_backup:
                raise StorageError("Укажите --database или DATABASE_PATH.")
            if args.health:
                result = health(path)
            elif args.service_stop:
                result = request_stop(path)
            elif args.verify_backup:
                manifest = verify_backup(args.verify_backup)
                result = {'status': 'backup_verified', 'schema_version': manifest['schema_version']}
            elif args.backup:
                directory = args.backup_dir or settings.backup_path
                if directory is None:
                    raise StorageError("Укажите --backup-dir или BACKUP_PATH.")
                result = backup(path, directory)
            else:
                result = restore(args.restore, path, replace=args.replace_existing, settings=settings)
            print(json.dumps(result, ensure_ascii=False, sort_keys=True))
            return 0 if result.get("status") != "needs_maintenance" else 4
        except (StorageError, TestModeError, OSError, ValueError):
            print("Обслуживание не выполнено: проверьте версию, целостность, права и блокировки. Данные не сброшены.", file=sys.stderr)
            return 4

    if args.pilot_service:
        return _pilot(settings, args)

    if args.telegram_preflight or args.telegram_test_poll or args.telegram_discover:
        return _network(settings, args)

    if args.storage_init or args.storage_check or args.absence_on or args.absence_off or args.absence_schedule:
        from contextlib import ExitStack
        from tg_assistant.telegram_test import receiver_lock, TestModeError
        from tg_assistant.storage import Storage, StorageError
        try:
            path = args.database or settings.database_path
            if path is None:
                raise StorageError("Укажите --database или DATABASE_PATH; автоматического пути нет.")
            with ExitStack() as stack:
                # Legacy code has no maintenance lease. Config-based migration must
                # also exclude its existing token receiver before touching schema.
                if args.storage_init and settings.telegram_bot_token:
                    if settings.test_runtime_dir is None:
                        raise StorageError("Для миграции с токеном нужен TEST_RUNTIME_DIR.")
                    stack.enter_context(receiver_lock(settings.test_runtime_dir, settings.telegram_bot_token))
                storage = stack.enter_context(Storage(path, initialize=args.storage_init, readonly=args.storage_check))
                if args.absence_on or args.absence_off or args.absence_schedule:
                    from tg_assistant.runtime_store import ClientRepository
                    with storage.transaction() as repo:
                        r = ClientRepository(repo)
                        if args.absence_schedule:
                            try:
                                start, end = datetime.fromisoformat(args.schedule_start), datetime.fromisoformat(args.schedule_end)
                                r.schedule_absence(start, end, args.schedule_timezone)
                            except (ValueError, TypeError):
                                raise StorageError("Нужны корректные даты с offset, конец после начала и зона IANA.") from None
                        else:
                            r.set_absence(args.absence_on)
                print(json.dumps(storage.check(), ensure_ascii=False, sort_keys=True))
            return 0
        except (StorageError, TestModeError) as error:
            print(f"Ошибка хранилища: {error}", file=sys.stderr)
            return 4

    print(json.dumps({
        "status": "ok",
        "implemented_step": 9,
        "mode": settings.app_mode,
        "network": "disabled",
        "telegram_polling": False,
        "ai_enabled": settings.ai_enabled,
        "absence_enabled": settings.absence_enabled,
    }, ensure_ascii=False, sort_keys=True))
    return 0


def _network(settings, args):
    from tg_assistant.telegram_api import TelegramAPI, TelegramError
    from tg_assistant.telegram_test import (
        TestModeError, TelegramTestHarness, discover, poll, preflight, receiver_lock,
    )

    def output(value):
        print(json.dumps(value, ensure_ascii=False, sort_keys=True), flush=True)

    api = TelegramAPI(settings.telegram_bot_token)
    harness = None
    try:
        # Блокировка общая и для preflight: не запускать параллельно нашему poll.
        with receiver_lock(settings.test_runtime_dir, settings.telegram_bot_token):
            if args.telegram_discover:
                output(discover(api, settings))
                return 0
            me, connection = preflight(api, settings)
            output({"status": "preflight_ok", "bot_id": me["id"], "bot_username": me["username"],
                    "webhook": False, "bot_admin_in_group": True,
                    "business_connection_checked": connection is not None,
                    "other_receiver_checked": False, "telegram_acceptance": "pending"})
            if args.telegram_test_poll:
                harness = TelegramTestHarness(api, settings, me, connection, emit=output)
                output({"status": "test_polling_started", "business_replies_paused": True})
                poll(api, harness, seconds=args.seconds)
    except (TelegramError, TestModeError) as error:
        print(f"Тест Telegram остановлен: {error}", file=sys.stderr)
        return 3
    except KeyboardInterrupt:
        output({"status": "interrupted"})
        return 130
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        # Некорректный внешний ответ не должен породить traceback с токеном/данными.
        print("Тест Telegram остановлен: некорректный ответ или ошибка окружения.", file=sys.stderr)
        return 3
    finally:
        api.close()
        if harness:
            output({"status": "test_summary", "events": dict(harness.events),
                    "telegram_acceptance": "pending_manual_review"})
    return 0


def _pilot(settings, args):
    from tg_assistant.runtime import Application, pilot_preflight, serve
    from tg_assistant.storage import Storage, StorageError
    from tg_assistant.telegram_api import TelegramAPI, TelegramError
    from tg_assistant.telegram_test import receiver_lock, TestModeError

    from tg_assistant.service import lifecycle, prevent_sleep
    api = None
    try:
        # Schema/path/permissions checked before any network. No implicit DB creation/migration.
        with Storage(settings.database_path) as storage:
            storage.check()
            with receiver_lock(settings.test_runtime_dir, settings.telegram_bot_token), lifecycle(settings.database_path) as (stop, wait), prevent_sleep(args.prevent_sleep):
                api = TelegramAPI(settings.telegram_bot_token)
                me = pilot_preflight(api, settings)
                storage.bind_bot(me["id"])
                print(json.dumps({"status": "pilot_service_started", "telegram_acceptance": "pending",
                                  "direct_audience": settings.direct_audience, "business_audience": settings.business_audience,
                                  "direct_list_count": len(settings.direct_client_ids),
                                  "business_list_count": len(settings.business_client_ids)}), flush=True)
                serve(Application(storage, api, settings, me), stop=stop, sleep=wait,
                      emit=lambda event: print(json.dumps(event), flush=True))
                print(json.dumps({"status": "pilot_service_stopped"}), flush=True)
        return 0
    except KeyboardInterrupt:
        print(json.dumps({"status": "pilot_service_stopped"}), flush=True)
        return 130
    except (StorageError, TelegramError, TestModeError):
        print("Пилот остановлен: проверьте БД, блокировку, сеть и доступ Telegram. Данные не сброшены.", file=sys.stderr)
        return 4
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        print("Пилот остановлен: ошибка окружения или некорректный ответ. Данные не сброшены.", file=sys.stderr)
        return 3
    finally:
        if api:
            api.close()

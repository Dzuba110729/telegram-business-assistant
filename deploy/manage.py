#!/usr/bin/env python3
"""План, установка и обслуживание выделенного LaunchDaemon. По умолчанию dry-run."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import plistlib
import pwd
import grp
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time

CODE = Path('/Library/TelegramBusinessAssistant')
DATA = Path('/Library/Application Support/TelegramBusinessAssistant')
PLISTS = Path('/Library/LaunchDaemons')
USER = '_tgassistant'
LABEL = 'org.example.tgassistant.pilot'
BACKUP_LABEL = 'org.example.tgassistant.backup'
CONFIG = DATA / 'config/service.toml'
DATABASE = DATA / 'state/state.sqlite3'
ENV = {'PATH': '/usr/bin:/bin:/usr/sbin:/sbin', 'LANG': 'en_US.UTF-8'}


class Refusal(RuntimeError):
    pass


def digest(path):
    h = hashlib.sha256()
    with path.open('rb') as source:
        for block in iter(lambda: source.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def verify(bundle):
    if not bundle.is_absolute() or bundle.is_symlink():
        raise Refusal('Артефакт: нужен абсолютный путь без symlink.')
    manifest = json.loads((bundle / 'bundle.json').read_text())
    if manifest['format'] != 1 or manifest['python'] != '3.12.14' or manifest['platform'] != 'darwin-arm64':
        raise Refusal('Несовместимый артефакт.')
    expected = manifest['files']
    actual = {str(f.relative_to(bundle)) for f in bundle.rglob('*') if f.is_file() and f != bundle / 'bundle.json'}
    if actual != set(expected):
        raise Refusal('Состав артефакта изменился.')
    for name, sha in expected.items():
        path = bundle / name
        if Path(name).is_absolute() or '..' in Path(name).parts:
            raise Refusal('Небезопасный путь в manifest.')
        if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1 or digest(path) != sha:
            raise Refusal('Контрольная сумма/тип файла артефакта не совпали.')
    if any(p.is_symlink() for p in bundle.rglob('*')):
        raise Refusal('Ссылки в артефакте запрещены.')
    return hashlib.sha256((bundle / 'bundle.json').read_bytes()).hexdigest()[:20]


def render(release):
    python = str(release / 'python/bin/python3.12')
    common = {'UserName': USER, 'GroupName': USER, 'WorkingDirectory': str(DATA / 'state'),
              'Umask': 0o077, 'ProcessType': 'Background', 'ExitTimeOut': 420,
              'EnvironmentVariables': {'PYTHONDONTWRITEBYTECODE': '1', 'PYTHONNOUSERSITE': '1'},
              'StandardOutPath': str(DATA / 'logs/service.log'),
              'StandardErrorPath': str(DATA / 'logs/service-error.log')}
    base = [python, '-I', '-B', '-m', 'tg_assistant', '--config', str(CONFIG)]
    return {LABEL: {**common, 'Label': LABEL,
                    'ProgramArguments': [*base, '--pilot-service', '--sole-receiver-confirmed', '--prevent-sleep'],
                    'RunAtLoad': True, 'KeepAlive': True, 'ThrottleInterval': 60},
            BACKUP_LABEL: {**common, 'Label': BACKUP_LABEL,
                           'ProgramArguments': [*base, '--backup'], 'StartInterval': 86400,
                           'StandardOutPath': str(DATA / 'logs/backup.log'),
                           'StandardErrorPath': str(DATA / 'logs/backup-error.log')}}


def plan(bundle, tag, uid, gid):
    return {'mode': 'dry-run', 'bundle': str(bundle), 'release': str(CODE / 'releases' / tag),
            'account': {'name': USER, 'uid': uid, 'gid': gid, 'shell': '/usr/bin/false', 'home': '/var/empty'},
            'directories': {'code': 'root:wheel 755', 'data_children': f'{USER}:{USER} 700'},
            'config': {'path': str(CONFIG), 'mode': '600', 'copied_by_install': False},
            'database': str(DATABASE), 'network': 'disabled until explicit activate',
            'operations': ['check conflicts and ownership', 'create private non-login account if new install',
                           'copy allowlisted verified runtime; root owns code', 'create empty private data directories',
                           'write root:wheel 644 plists; do not bootstrap', 'record managed installation'],
            'plists': render(CODE / 'releases' / tag),
            'automatic_deletion': False, 'changes_to_power_settings': False}


def command(args, *, check=True):
    # Never print argv/output: config validation and child errors may contain values.
    return subprocess.run(args, check=check, env=ENV, capture_output=True, text=True)


def safe_system_path(path):
    for item in (path, *path.parents):
        if item.exists() or item.is_symlink():
            info = item.lstat()
            if item.is_symlink() or info.st_uid != 0 or info.st_mode & 0o022:
                raise Refusal('Системный путь содержит чужой/изменяемый каталог или symlink.')


def marker():
    safe_system_path(CODE)
    path = CODE / 'installation.json'
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o600:
        raise Refusal('Небезопасный installation.json.')
    return json.loads(path.read_text())


def loaded(label):
    return command(['/bin/launchctl', 'print', 'system/' + label], check=False).returncode == 0


def inherited_public_group(name):
    # Some Macs nest localaccounts in _lpoperator and everyone in a sharing
    # group. This applies even to Apple's _www; it is not an explicit grant to
    # our account. Never allow arbitrary/admin groups through this exception.
    if name != '_lpoperator' and not re.fullmatch(r'com\.apple\.sharepoint\.group\.[0-9]+', name):
        return False

    def read(kind, name):
        result = command(['/usr/bin/dscl', '-plist', '.', '-read', '/' + kind + '/' + name])
        return plistlib.loads(result.stdout.encode())

    prefix = 'dsAttrTypeStandard:'
    group = read('Groups', name)
    user = read('Users', USER)
    guids = user.get(prefix + 'GeneratedUID', [])
    if len(guids) != 1:
        return False
    if (USER in group.get(prefix + 'GroupMembership', []) or
            guids[0] in group.get(prefix + 'GroupMembers', [])):
        return False
    public = set()
    for base in ('everyone', 'localaccounts'):
        public.update(read('Groups', base).get(prefix + 'GeneratedUID', []))
    return bool(public.intersection(group.get(prefix + 'NestedGroups', [])))


def account_check(record):
    account = pwd.getpwnam(USER)
    group = grp.getgrnam(USER)
    if (account.pw_uid != record['uid'] or account.pw_gid != record['gid'] or group.gr_gid != record['gid']
            or account.pw_shell != '/usr/bin/false' or account.pw_dir != '/var/empty'
            or account.pw_uid == 0 or account.pw_gid == 0):
        raise Refusal('Учётная запись не совпадает с управляемой установкой.')
    # Reject explicit or privileged grants; inherited public sharing/printing
    # membership cannot be removed from this account without global changes.
    group_names = {grp.getgrgid(gid).gr_name for gid in os.getgrouplist(USER, account.pw_gid)}
    extra = group_names - {USER, 'everyone', 'localaccounts'}
    if any(not inherited_public_group(name) for name in extra):
        raise Refusal('У сервисной записи обнаружены дополнительные группы.')
    return account


def private_dir(path, uid, gid, *, create=True):
    if path.exists() or path.is_symlink():
        info = path.lstat()
        if path.is_symlink() or not path.is_dir() or info.st_uid != uid or info.st_gid != gid or stat.S_IMODE(info.st_mode) != 0o700:
            raise Refusal('Существующий каталог данных имеет неподходящие права/владельца.')
    elif create:
        path.mkdir(mode=0o700)
        os.chown(path, uid, gid)
    else:
        raise Refusal("Отсутствует обязательный приватный каталог.")


def write_atomic(path, content, mode):
    safe_system_path(path.parent)
    if path.exists() or path.is_symlink():
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != 0:
            raise Refusal('Небезопасное назначение системного файла.')
    fd, name = tempfile.mkstemp(prefix='.tg-assistant-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as out:
            os.fchmod(out.fileno(), mode)
            out.write(content)
            out.flush()
            os.fsync(out.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def save(record):
    write_atomic(CODE / 'installation.json', (json.dumps(record, sort_keys=True) + '\n').encode(), 0o600)


def write_plists(tag):
    for label, value in render(CODE / 'releases' / tag).items():
        write_atomic(PLISTS / (label + '.plist'), plistlib.dumps(value), 0o644)
        command(['/usr/bin/plutil', '-lint', str(PLISTS / (label + '.plist'))])


def install(bundle, tag, uid, gid):
    for p in (CODE, DATA, PLISTS):
        safe_system_path(p)
    existing = (CODE / 'installation.json').exists()
    if existing:
        record = marker()
        if record['uid'] != uid or record['gid'] != gid:
            raise Refusal('UID/GID отличаются от установленного экземпляра.')
        account_check(record)
        if record['release'] != tag:
            raise Refusal('Другая версия: сначала stop, затем stage; выбор версии выполняется rollback.')
    else:
        if CODE.exists() or DATA.exists():
            raise Refusal('Каталоги уже существуют без нашего marker; не изменены.')
        for label in (LABEL, BACKUP_LABEL):
            if (PLISTS / (label + '.plist')).exists() or loaded(label):
                raise Refusal('Конфликт существующего launchd job; он не изменён.')
        for check in (lambda: pwd.getpwnam(USER), lambda: pwd.getpwuid(uid),
                      lambda: grp.getgrnam(USER), lambda: grp.getgrgid(gid)):
            try:
                check()
            except KeyError:
                continue
            raise Refusal('Имя/UID/GID уже заняты; существующие записи не изменены.')
        # No interactive password: * is a disabled password marker, not a secret.
        command(['/usr/bin/dscl', '.', '-create', '/Groups/' + USER])
        command(['/usr/bin/dscl', '.', '-create', '/Groups/' + USER, 'PrimaryGroupID', str(gid)])
        for key, value in {'UserShell': '/usr/bin/false', 'Password': '*',
                           'IsHidden': '1', 'NFSHomeDirectory': '/var/empty',
                           'UniqueID': str(uid), 'PrimaryGroupID': str(gid)}.items():
            command(['/usr/bin/dscl', '.', '-create', '/Users/' + USER, key, value])
        CODE.mkdir(mode=0o755)
        (CODE / 'releases').mkdir(mode=0o755)
        DATA.mkdir(mode=0o755)
        record = {'format': 1, 'uid': uid, 'gid': gid, 'release': tag, 'installed_releases': []}
        # A failed partial installation leaves its marker/data for diagnosis; no blind cleanup.
        save(record)
    for name in ('config', 'state', 'backups', 'logs', 'receiver'):
        private_dir(DATA / name, uid, gid)
    stage(bundle, tag, record)
    if any(loaded(label) for label in (LABEL, BACKUP_LABEL)):
        # Idempotent install doesn't modify a running job.
        return
    write_plists(tag)
    save(record)


def stage(bundle, tag, record):
    account_check(record)
    release = CODE / 'releases' / tag
    safe_system_path(release)
    if release.exists():
        if verify(release) != tag:
            raise Refusal('Установленный runtime изменился.')
    else:
        temp = CODE / 'releases' / ('.staging-' + tag)
        if temp.exists():
            raise Refusal('Осталась незавершённая staging-папка: проверьте её вручную.')
        shutil.copytree(bundle, temp, symlinks=False)
        for path in (temp, *temp.rglob('*')):
            os.chown(path, 0, 0)
            path.chmod(0o755 if path.is_dir() or path.stat().st_mode & 0o111 else 0o644)
        if verify(temp) != tag:
            raise Refusal('Копия runtime не прошла проверку.')
        temp.rename(release)
    if tag not in record['installed_releases']:
        record['installed_releases'].append(tag)
    save(record)


def as_python(record, args):
    account = account_check(record)
    python = CODE / 'releases' / record['release'] / 'python/bin/python3.12'
    # Do not inherit root's supplementary groups. On macOS the account still
    # has directory-derived access (everyone/localaccounts and their nesting).
    return subprocess.run([str(python), '-I', '-B', *args], check=True, env=ENV,
                          capture_output=True, text=True, user=account.pw_uid,
                          group=account.pw_gid, extra_groups=[], cwd=DATA / 'state')


def as_user(record, args):
    return as_python(record, ['-m', 'tg_assistant', *args])


def validate_config(record):
    account = account_check(record)
    info = CONFIG.lstat()
    if CONFIG.is_symlink() or not CONFIG.is_file() or info.st_nlink != 1 or info.st_uid != account.pw_uid or stat.S_IMODE(info.st_mode) != 0o600:
        raise Refusal('Config должен принадлежать сервисной записи с правами 600.')
    import tomllib
    values = tomllib.loads(CONFIG.read_text())
    paths = {'DATABASE_PATH': DATABASE, 'BACKUP_PATH': DATA / 'backups', 'TEST_RUNTIME_DIR': DATA / 'receiver'}
    if any(values.get(k) != str(v) for k, v in paths.items()):
        raise Refusal('Пути config должны совпадать с планом установки.')
    # Use installed validator without contacting Telegram, with no config values in output.
    script = ('from pathlib import Path; from tg_assistant.config import load_settings,validate_network_settings; '
              f'p=Path({str(CONFIG)!r}); validate_network_settings(load_settings(p,environ={{}}),p,pilot=True)')
    as_python(record, ['-c', script])


def stop():
    # Remove backup scheduling first, then the service. bootout prevents KeepAlive restart.
    for label in (BACKUP_LABEL, LABEL):
        if loaded(label):
            command(['/bin/launchctl', 'bootout', 'system/' + label])
        # bootout can return while launchd is still waiting for graceful exit.
        # ExitTimeOut is 420 s; allow a small margin for job removal. Never
        # proceed with maintenance or signal an unrelated/reused PID.
        deadline = time.monotonic() + 450
        while loaded(label):
            if time.monotonic() >= deadline:
                raise Refusal('launchd job ещё загружен; продолжать обслуживание нельзя.')
            time.sleep(0.25)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('action', choices=['plan', 'install', 'stage', 'check', 'stop', 'activate', 'rollback', 'init', 'health', 'backup'])
    p.add_argument('--bundle', type=Path, default=Path(__file__).resolve().parent)
    p.add_argument('--uid', type=int)
    p.add_argument('--gid', type=int)
    p.add_argument('--release', help='идентификатор ранее установленного проверенного артефакта')
    p.add_argument('--write-plists', type=Path, help='новый внешний каталог шаблонов для plutil -lint')
    p.add_argument('--apply', action='store_true', help='применить системные изменения; без флага только план')
    p.add_argument('--sole-receiver-confirmed', action='store_true')
    a = p.parse_args(argv)
    try:
        tag = verify(a.bundle)
        if a.action in ('plan', 'install') and (a.uid is None or a.gid is None or not 200 <= a.uid <= 499 or not 200 <= a.gid <= 499):
            raise Refusal('Явно выберите свободные UID и GID 200–499 после проверки администратором.')
        proposed = plan(a.bundle, tag, a.uid, a.gid)
        if a.write_plists:
            if a.apply or not a.write_plists.is_absolute() or a.write_plists.exists():
                raise Refusal('--write-plists: новый абсолютный каталог, только dry-run.')
            a.write_plists.mkdir(mode=0o700)
            for label, value in proposed['plists'].items():
                (a.write_plists / (label + '.plist')).write_bytes(plistlib.dumps(value))
        if not a.apply or a.action == 'plan':
            print(json.dumps({**proposed, 'requested_action': a.action, 'selected_release': a.release}, ensure_ascii=False, indent=2))
            return 0
        if sys.platform != 'darwin' or os.geteuid() != 0:
            raise Refusal('--apply требует macOS и root; используйте dry-run для проверки.')
        if a.action == 'install':
            install(a.bundle, tag, a.uid, a.gid)
        else:
            record = marker()
            account_check(record)
            if a.action == 'stage':
                stage(a.bundle, tag, record)
            elif a.action == 'stop':
                stop()
            elif a.action == 'rollback':
                if any(loaded(l) for l in (LABEL, BACKUP_LABEL)):
                    raise Refusal('Сначала stop; rollback не останавливает чужой/активный процесс.')
                if a.release not in record['installed_releases'] or verify(CODE / 'releases' / a.release) != a.release:
                    raise Refusal('Релиз не установлен или не прошёл проверку.')
                write_plists(a.release)
                record['release'] = a.release
                save(record)
            elif a.action in ('check', 'activate', 'init', 'health', 'backup'):
                if verify(CODE / 'releases' / record['release']) != record['release']:
                    raise Refusal('Runtime не прошёл проверку.')
                for name in ('config', 'state', 'backups', 'logs', 'receiver'):
                    private_dir(DATA / name, record['uid'], record['gid'], create=False)
                validate_config(record)
                if a.action == 'init':
                    if any(loaded(l) for l in (LABEL, BACKUP_LABEL)):
                        raise Refusal('Перед init/migrate выполните stop.')
                    result = as_user(record, ['--config', str(CONFIG), '--storage-init'])
                    print(result.stdout, end='')
                elif a.action in ('health', 'backup'):
                    result = as_user(record, ['--config', str(CONFIG), '--' + a.action])
                    print(result.stdout, end='')
                else:
                    for label, value in render(CODE / 'releases' / record['release']).items():
                        path = PLISTS / (label + '.plist')
                        safe_system_path(path)
                        if path.stat().st_nlink != 1 or stat.S_IMODE(path.stat().st_mode) != 0o644 or plistlib.loads(path.read_bytes()) != value:
                            raise Refusal('Plist отличается от проверенного шаблона.')
                        command(['/usr/bin/plutil', '-lint', str(path)])
                    as_user(record, ['--config', str(CONFIG), '--storage-check'])
                    if a.action == 'activate':
                        if not a.sole_receiver_confirmed:
                            raise Refusal('activate требует --sole-receiver-confirmed после остановки прежнего получателя.')
                        # Bootstrap backup first; if service fails, neither job remains loaded.
                        started = []
                        try:
                            for label in (BACKUP_LABEL, LABEL):
                                if not loaded(label):
                                    command(['/bin/launchctl', 'bootstrap', 'system', str(PLISTS / (label + '.plist'))])
                                    started.append(label)
                        except BaseException:
                            for label in reversed(started):
                                command(['/bin/launchctl', 'bootout', 'system/' + label], check=False)
                            raise
                    else:
                        print(json.dumps({'configuration': 'ok', 'network': 'not_checked',
                                          'loaded': {l: loaded(l) for l in (LABEL, BACKUP_LABEL)}}))
        print(json.dumps({'status': 'completed', 'action': a.action, 'telegram_acceptance': 'pending'}))
        return 0
    except Refusal as error:
        print(str(error), file=sys.stderr)
        return 4
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError):
        # Safe, intentionally no traceback/child stdout/TOML/argv with possible secrets.
        print('Действие остановлено: проверьте конфликты, права, manifest, config и состояние launchd. Данные не удалялись.', file=sys.stderr)
        return 4


if __name__ == '__main__':
    raise SystemExit(main())

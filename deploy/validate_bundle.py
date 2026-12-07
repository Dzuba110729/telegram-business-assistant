#!/usr/bin/env python3
"""Проверка готового комплекта без установки, сети и рабочих данных."""
import argparse
import importlib.util
import json
import os
from pathlib import Path
import plistlib
import subprocess
import tarfile
import tempfile
import zipfile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bundle', type=Path, default=Path(__file__).resolve().parent)
    args = parser.parse_args()
    bundle = args.bundle.resolve(strict=True)
    spec = importlib.util.spec_from_file_location('deployment_verifier', bundle / 'manage.py')
    manager = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(manager)
    tag = manager.verify(bundle)
    python = bundle / 'python/bin/python3.12'
    env = {'PATH': '/usr/bin:/bin:/usr/sbin:/sbin', 'LANG': 'en_US.UTF-8'}
    def run(*arguments):
        result = subprocess.run([str(python), '-I', '-B', *arguments], cwd='/', env=env,
                                check=True, capture_output=True, text=True, timeout=30)
        return result.stdout
    def cli(*arguments):
        return json.loads(run('-m', 'tg_assistant', *arguments))
    assert cli()['implemented_step'] == 9
    assert 'resources_ok' in run('-c', '''import httpx,ssl,sqlite3
from importlib.resources import files
from tg_assistant.faq import Catalog
from tg_assistant.storage import _migrations
from dataclasses import replace
from tg_assistant.config import load_settings
from tg_assistant.audience import Audience
assert len(_migrations()) == 8
assert len(Catalog.bundled().cards) == 10
s = replace(load_settings(environ={}), anna_telegram_id=20, test_bot_id=10,
            test_client_id=30, test_business_connection_id='synthetic')
assert Audience(s).client(30) and not Audience(s).client(31)
assert Audience(replace(s, direct_audience='open')).client(31)
assert not Audience(replace(s, direct_audience='open')).business('synthetic',31)
assert Audience(replace(s, direct_audience='open',business_audience='selected')).business('new_owner_validated_scope',31)
print('resources_ok')''')
    # Verify distribution members, including the newest migration and FAQ.
    for archive in (bundle / 'packages').iterdir():
        if archive.suffix == '.whl':
            with zipfile.ZipFile(archive) as wheel:
                names = wheel.namelist()
        else:
            with tarfile.open(archive) as source:
                names = source.getnames()
        assert any(name.endswith('/migrations/007_faq_admin.sql') for name in names)
        assert any(name.endswith('/migrations/008_business_dialogs.sql') for name in names)
        assert any(name.endswith('/faq/public.json') for name in names)
        assert any(name.endswith('/audience.py') for name in names)
        assert not any(part in {'.git', '.venv', '.uv-cache', '.aws', '.codex'} for name in names for part in Path(name).parts)
        assert not any(name.endswith(('.sqlite3', '.db', '.docx', '.session', '.log')) for name in names)
    with tempfile.TemporaryDirectory(prefix='tg-assistant-bundle-check-') as directory:
        root = Path(directory).resolve()
        copies = root / 'copies'
        copies.mkdir(mode=0o700)
        source = root / 'synthetic.sqlite3'
        target = root / 'restored.sqlite3'
        assert not source.exists()
        cli()  # Default must leave source absent.
        assert not source.exists()
        assert cli('--storage-init', '--database', str(source))['schema_version'] == 8
        run('-c', '''from pathlib import Path
import sys
from tg_assistant.storage import Storage
with Storage(Path(sys.argv[1])) as s:
    def seed(r):
        r.ensure_user(30,direct_started=True)
        draft=r.create_draft(30,'technical')
        r.edit_draft(draft,30,description='Synthetic restore drill')
        r.add_attachment(draft,30,'photo','SYNTHETIC_FILE_ID')
        r.confirm_draft(draft,30,notifications={30:'client_receipt'})
    s.process_update(77,seed)
''', str(source))
        copied = cli('--backup', '--database', str(source), '--backup-dir', str(copies))['backup']
        cli('--verify-backup', copied)
        result = cli('--restore', copied, '--database', str(target))
        assert result['open_tickets'] == 1
        assert cli('--health', '--database', str(target))['integrity'] == 'ok'
        run('-c', '''from pathlib import Path
import sys
from tg_assistant.storage import Storage
from tg_assistant.operations import summary
with Storage(Path(sys.argv[1]),readonly=True) as a, Storage(Path(sys.argv[2]),readonly=True) as b:
    assert summary(a)==summary(b)
    assert b.next_offset==78
''', copied, str(target))
        for label, value in manager.render(manager.CODE / 'releases' / tag).items():
            path = root / (label + '.plist')
            path.write_bytes(plistlib.dumps(value))
            subprocess.run(['/usr/bin/plutil', '-lint', str(path)], check=True, capture_output=True)
        for path in root.rglob('*'):
            if path.suffix == '.sqlite3' or path.name.endswith('.manifest.json'):
                assert path.stat().st_mode & 0o777 == 0o600
    print(json.dumps({'status': 'bundle_verified', 'release': tag, 'schema': 8,
                      'open_tickets_restored': 1, 'plists': 2, 'network': 'disabled',
                      'privileged_installation': 'not_tested'}))


if __name__ == '__main__':
    main()

#!/usr/bin/env python3
"""Build an allowlisted, relocatable offline macOS runtime. No live configuration."""
import argparse
import csv
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]


def run(args):
    subprocess.run(args, cwd=ROOT, check=True, env={**os.environ, 'UV_CACHE_DIR': str(ROOT / '.uv-cache')})


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--output', type=Path, required=True, help='new absolute directory outside all repositories')
    a = p.parse_args()
    if sys.version_info[:3] != (3, 12, 14) or sys.platform != 'darwin' or platform.machine() != 'arm64':
        p.error('Требуется закреплённый Python 3.12.14 macOS arm64.')
    out = a.output
    if not out.is_absolute() or out.exists() or out.is_symlink():
        p.error('Нужен новый абсолютный каталог.')
    parent = out.parent.resolve(strict=True)
    if any((v / '.git').exists() for v in (parent, *parent.parents)):
        p.error('Артефакт должен находиться вне репозитория.')
    out.mkdir(mode=0o700)
    try:
        with tempfile.TemporaryDirectory(prefix='tg-assistant-build-') as temporary:
            dist = Path(temporary) / 'dist'
            run(['uv', 'build', '--offline', '--out-dir', str(dist)])
            shutil.copytree(Path(sys.base_prefix), out / 'python', symlinks=False,
                            ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
            target = out / 'python/lib/python3.12/site-packages'
            # The managed Python must be clean; don't bundle arbitrary global modules.
            if target.exists():
                shutil.rmtree(target)
            target.mkdir()
            requirements = out / 'pylock.toml'
            run(['uv', 'export', '--frozen', '--offline', '--no-emit-project', '--no-header',
                 '--format', 'pylock.toml', '--quiet', '--output-file', str(requirements)])
            run(['uv', 'pip', 'sync', '--offline', '--no-compile-bytecode', '--link-mode', 'copy',
                 '--python', sys.executable, '--target', str(target), str(requirements)])
            wheel = next(dist.glob('*.whl'))
            run(['uv', 'pip', 'install', '--offline', '--no-compile-bytecode', '--no-deps', '--link-mode', 'copy',
                 '--python', sys.executable, '--target', str(target), str(wheel)])
            # Services always invoke the bundled python -m. Console scripts from
            # --target contain build-machine shebangs; don't ship those entrypoints.
            shutil.rmtree(target / 'bin', ignore_errors=True)
            for record in target.glob('*.dist-info/RECORD'):
                with record.open(newline='') as source:
                    rows = [r for r in csv.reader(source) if not r[0].startswith('bin/')]
                with record.open('w', newline='') as output:
                    csv.writer(output).writerows(rows)
            (out / 'packages').mkdir()
            for archive in (wheel, next(dist.glob('*.tar.gz'))):
                shutil.copy2(archive, out / 'packages' / archive.name)
        for name in ('manage.py', 'validate_bundle.py', 'OPERATIONS.md'):
            shutil.copy2(ROOT / 'deploy' / name, out / name)
        shutil.copy2(ROOT / 'config.example.toml', out / 'config.example.toml')
        shutil.copy2(ROOT / 'uv.lock', out / 'uv.lock')
        # Keep only source/runtime files, never bytecode or symlinks.
        for path in sorted(out.rglob('*')):
            if path.is_symlink() or path.name in {'.git', '.venv', '.codex', '.aws'}:
                raise RuntimeError('Unexpected artifact content')
            if path.is_dir():
                path.chmod(0o755)
            else:
                path.chmod(0o755 if path.stat().st_mode & 0o111 else 0o644)
        manifest = {'format': 1, 'python': '3.12.14', 'platform': 'darwin-arm64',
                    'source_commit': subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip(),
                    'source_dirty': bool(subprocess.check_output(['git', 'status', '--porcelain'], cwd=ROOT)),
                    'files': {str(f.relative_to(out)): hashlib.sha256(f.read_bytes()).hexdigest()
                              for f in sorted(out.rglob('*')) if f.is_file()}}
        (out / 'bundle.json').write_text(json.dumps(manifest, sort_keys=True, indent=2) + '\n')
        print(json.dumps({'bundle': str(out), 'files': len(manifest['files']), 'network': 'disabled'}))
    except BaseException:
        shutil.rmtree(out)
        raise


if __name__ == '__main__':
    main()

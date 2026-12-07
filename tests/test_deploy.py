"""Installer dry-run, validation and rollback plans only; no privileged actions."""
from contextlib import redirect_stderr, redirect_stdout
import ctypes
import hashlib
import importlib.util
from io import StringIO
import json
import os
from pathlib import Path
import plistlib
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from tg_assistant.service import prevent_sleep

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('tg_assistant_deploy', ROOT / 'deploy/manage.py')
deploy = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(deploy)


class DeployTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='tg-assistant-deploy-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.bundle = self.root / 'bundle'
        self.bundle.mkdir()
        (self.bundle / 'manage.py').write_text('synthetic deployment fixture\n')
        self.manifest = {'format': 1, 'python': '3.12.14', 'platform': 'darwin-arm64',
                         'files': {'manage.py': deploy.digest(self.bundle / 'manage.py')}}
        (self.bundle / 'bundle.json').write_text(json.dumps(self.manifest))
        self.tag = deploy.verify(self.bundle)

    def cli(self, *args):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = deploy.main([*args, '--bundle', str(self.bundle)])
        return code, out.getvalue(), err.getvalue()

    def test_dry_run_concrete_paths_permissions_plists_and_no_system_calls(self):
        destination = self.root / 'plists'
        with patch.object(deploy, 'command', side_effect=AssertionError('No system mutation')), patch('os.chown', side_effect=AssertionError('No chown')):
            code, out, err = self.cli('install', '--uid', '499', '--gid', '499', '--write-plists', str(destination))
        self.assertEqual(code, 0, err)
        plan = json.loads(out)
        self.assertEqual(plan['mode'], 'dry-run')
        self.assertEqual(plan['config']['mode'], '600')
        self.assertFalse(plan['config']['copied_by_install'])
        self.assertNotIn('/Users/', json.dumps(plan['plists']))
        self.assertNotIn('TELEGRAM_BOT_TOKEN', json.dumps(plan['plists']))
        for plist in destination.glob('*.plist'):
            value = plistlib.loads(plist.read_bytes())
            self.assertEqual(value['UserName'], '_tgassistant')
            self.assertEqual(value['ExitTimeOut'], 420)
            self.assertEqual(value['Umask'], 0o077)
            args = value['ProgramArguments']
            self.assertTrue(Path(args[0]).is_absolute())
            self.assertIn('-I', args)
            result = subprocess.run(['/usr/bin/plutil', '-lint', str(plist)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            if value['Label'] == deploy.BACKUP_LABEL:
                self.assertEqual(value['StartInterval'], 86400)
                self.assertNotIn('StartCalendarInterval', value)
            else:
                self.assertIn('--pilot-service', args)
                self.assertIn('--prevent-sleep', args)
        self.assertFalse((self.root / 'code').exists())

    def test_manifest_tamper_and_extra_files_symlink_hardlink_rejected(self):
        path = self.bundle / 'manage.py'
        path.write_text('changed')
        with self.assertRaises(deploy.Refusal):
            deploy.verify(self.bundle)
        path.write_text('synthetic deployment fixture\n')
        extra = self.bundle / 'secret.toml'
        extra.write_text('SYNTHETIC_SECRET')
        code, out, err = self.cli('plan', '--uid', '499', '--gid', '499')
        self.assertEqual(code, 4)
        self.assertNotIn('SYNTHETIC_SECRET', out + err)
        extra.unlink()
        extra.symlink_to(path)
        with self.assertRaises(deploy.Refusal):
            deploy.verify(self.bundle)
        extra.unlink()
        link = self.root / 'hardlink'
        os.link(path, link)
        with self.assertRaises(deploy.Refusal):
            deploy.verify(self.bundle)

    def test_no_apply_on_other_platform_and_explicit_uid_required(self):
        self.assertEqual(self.cli('install')[0], 4)
        with patch.object(deploy.sys, 'platform', 'linux'), patch.object(deploy, 'command') as commands:
            code, _, err = self.cli('install', '--uid', '499', '--gid', '499', '--apply')
        self.assertEqual(code, 4)
        commands.assert_not_called()
        self.assertIn('macOS', err)

    def test_install_refuses_foreign_directory_before_account_creation(self):
        code = self.root / 'code'
        code.mkdir()
        data = self.root / 'data'
        plists = self.root / 'plists'
        plists.mkdir()
        with patch.object(deploy, 'CODE', code), patch.object(deploy, 'DATA', data), patch.object(deploy, 'PLISTS', plists), patch.object(deploy, 'safe_system_path'), patch.object(deploy, 'command') as commands:
            with self.assertRaises(deploy.Refusal):
                deploy.install(self.bundle, self.tag, 499, 499)
        commands.assert_not_called()
        self.assertFalse(data.exists())

    def test_install_account_conflict_is_not_reused_or_modified(self):
        with patch.object(deploy, 'CODE', self.root / 'code'), patch.object(deploy, 'DATA', self.root / 'data'), patch.object(deploy, 'PLISTS', self.root / 'plists'), patch.object(deploy, 'safe_system_path'), patch.object(deploy, 'loaded', return_value=False), patch.object(deploy.pwd, 'getpwnam', return_value=object()), patch.object(deploy, 'command') as commands:
            with self.assertRaises(deploy.Refusal):
                deploy.install(self.bundle, self.tag, 499, 499)
        commands.assert_not_called()

    def test_account_checks_allow_macos_implicit_groups_and_reject_admin(self):
        account = SimpleNamespace(pw_uid=499, pw_gid=499, pw_shell='/usr/bin/false', pw_dir='/var/empty')
        record = {'uid': 499, 'gid': 499}
        names = {499: '_tgassistant', 12: 'everyone', 61: 'localaccounts', 80: 'admin'}
        with patch.object(deploy.pwd, 'getpwnam', return_value=account), patch.object(deploy.grp, 'getgrnam', return_value=SimpleNamespace(gr_gid=499)), patch.object(deploy.grp, 'getgrgid', side_effect=lambda gid: SimpleNamespace(gr_name=names[gid])):
            with patch.object(deploy.os, 'getgrouplist', return_value=[499, 12, 61]):
                self.assertEqual(deploy.account_check(record), account)
            with patch.object(deploy.os, 'getgrouplist', return_value=[499, 80]):
                with self.assertRaises(deploy.Refusal):
                    deploy.account_check(record)

    def test_stop_only_our_two_jobs_and_is_idempotent(self):
        active = {deploy.LABEL, deploy.BACKUP_LABEL}
        calls = []
        def command(args, **kw):
            calls.append(args)
            active.discard(args[-1].removeprefix('system/'))
        with patch.object(deploy, 'loaded', side_effect=lambda label: label in active), patch.object(deploy, 'command', side_effect=command):
            deploy.stop()
            deploy.stop()
        self.assertEqual(calls, [['/bin/launchctl', 'bootout', 'system/' + deploy.BACKUP_LABEL],
                                 ['/bin/launchctl', 'bootout', 'system/' + deploy.LABEL]])

    def test_public_nested_groups_require_evidence_and_no_explicit_grant(self):
        prefix = 'dsAttrTypeStandard:'
        records = {
            '/Users/_tgassistant': {prefix + 'GeneratedUID': ['service-guid']},
            '/Groups/everyone': {prefix + 'GeneratedUID': ['everyone-guid']},
            '/Groups/localaccounts': {prefix + 'GeneratedUID': ['local-guid']},
            '/Groups/_lpoperator': {prefix + 'NestedGroups': ['local-guid']},
            '/Groups/com.apple.sharepoint.group.1': {prefix + 'NestedGroups': ['everyone-guid']},
        }
        def read(args):
            return SimpleNamespace(stdout=plistlib.dumps(records[args[-1]]).decode())
        with patch.object(deploy, 'command', side_effect=read) as commands:
            self.assertTrue(deploy.inherited_public_group('_lpoperator'))
            self.assertTrue(deploy.inherited_public_group('com.apple.sharepoint.group.1'))
            commands.reset_mock()
            self.assertFalse(deploy.inherited_public_group('admin'))
            self.assertFalse(deploy.inherited_public_group('custom'))
            commands.assert_not_called()
            group = records['/Groups/_lpoperator']
            group[prefix + 'GroupMembership'] = ['_tgassistant']
            self.assertFalse(deploy.inherited_public_group('_lpoperator'))
            del group[prefix + 'GroupMembership']
            group[prefix + 'GroupMembers'] = ['service-guid']
            self.assertFalse(deploy.inherited_public_group('_lpoperator'))
            del group[prefix + 'GroupMembers']
            group[prefix + 'NestedGroups'] = ['other-guid']
            self.assertFalse(deploy.inherited_public_group('_lpoperator'))
            records['/Users/_tgassistant'] = {}
            self.assertFalse(deploy.inherited_public_group('_lpoperator'))

    def test_stop_waits_for_asynchronous_bootout_before_next_job(self):
        with patch.object(deploy, 'loaded', side_effect=[True, True, False, True, False]), patch.object(deploy, 'command') as command, patch.object(deploy.time, 'sleep') as sleep:
            deploy.stop()
        sleep.assert_called_once_with(0.25)
        self.assertEqual(command.call_args_list[0].args[0][-1], 'system/' + deploy.BACKUP_LABEL)
        self.assertEqual(command.call_args_list[1].args[0][-1], 'system/' + deploy.LABEL)

    def test_stop_timeout_refuses_further_maintenance_without_killing_processes(self):
        with patch.object(deploy, 'loaded', return_value=True), patch.object(deploy, 'command') as command, patch.object(deploy.time, 'monotonic', side_effect=[0, 451]), patch.object(deploy.time, 'sleep') as sleep:
            with self.assertRaises(deploy.Refusal):
                deploy.stop()
        command.assert_called_once_with(['/bin/launchctl', 'bootout', 'system/' + deploy.BACKUP_LABEL])
        sleep.assert_not_called()

    def test_account_accepts_only_verified_public_inheritance(self):
        account = SimpleNamespace(pw_uid=499, pw_gid=499, pw_shell='/usr/bin/false', pw_dir='/var/empty')
        names = {499: '_tgassistant', 100: '_lpoperator', 701: 'com.apple.sharepoint.group.1'}
        with patch.object(deploy.pwd, 'getpwnam', return_value=account), patch.object(deploy.grp, 'getgrnam', return_value=SimpleNamespace(gr_gid=499)), patch.object(deploy.grp, 'getgrgid', side_effect=lambda gid: SimpleNamespace(gr_name=names[gid])), patch.object(deploy.os, 'getgrouplist', return_value=list(names)):
            with patch.object(deploy, 'inherited_public_group', return_value=True):
                self.assertEqual(deploy.account_check({'uid': 499, 'gid': 499}), account)
            with patch.object(deploy, 'inherited_public_group', return_value=False):
                with self.assertRaises(deploy.Refusal):
                    deploy.account_check({'uid': 499, 'gid': 499})

    def test_maintenance_child_drops_all_supplementary_groups(self):
        account = SimpleNamespace(pw_uid=499, pw_gid=499)
        with patch.object(deploy, 'account_check', return_value=account), patch.object(deploy.subprocess, 'run') as run:
            deploy.as_user({'release': self.tag}, ['--health'])
        args, kwargs = run.call_args
        self.assertEqual(args[0][-3:], ['-m', 'tg_assistant', '--health'])
        self.assertEqual(kwargs['user'], 499)
        self.assertEqual(kwargs['group'], 499)
        self.assertEqual(kwargs['extra_groups'], [])
        self.assertEqual(kwargs['cwd'], deploy.DATA / 'state')
        self.assertEqual(kwargs['env'], deploy.ENV)

    def test_power_assertions_release_even_on_exception_without_real_iokit(self):
        io, cf = Mock(), Mock()
        cf.CFStringCreateWithCString.return_value = 123
        created = []
        def create(kind, level, reason, destination):
            created.append(len(created) + 1)
            destination._obj.value = created[-1]
            return 0
        io.IOPMAssertionCreateWithName.side_effect = create
        with patch('tg_assistant.service.ctypes.CDLL', side_effect=[cf, io]), patch('tg_assistant.service.sys.platform', 'darwin'):
            with self.assertRaisesRegex(RuntimeError, 'synthetic'):
                with prevent_sleep(True):
                    raise RuntimeError('synthetic failure')
        self.assertEqual(io.IOPMAssertionRelease.call_count, 2)
        self.assertEqual([call.args[0] for call in io.IOPMAssertionRelease.call_args_list], [1, 2])
        self.assertEqual(cf.CFRelease.call_count, 4)

    def test_partial_power_assertion_failure_releases_first(self):
        io, cf = Mock(), Mock()
        cf.CFStringCreateWithCString.return_value = 123
        io.IOPMAssertionCreateWithName.side_effect = [0, 1]
        from tg_assistant.storage import StorageError
        with patch('tg_assistant.service.ctypes.CDLL', side_effect=[cf, io]), patch('tg_assistant.service.sys.platform', 'darwin'):
            with self.assertRaises(StorageError):
                with prevent_sleep(True):
                    self.fail('must not start')
        self.assertEqual(io.IOPMAssertionRelease.call_count, 1)


if __name__ == '__main__':
    unittest.main()

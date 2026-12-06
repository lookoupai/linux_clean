import gzip
import importlib.util
import json
import os
import socket
import sqlite3
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location('cleaner', Path(__file__).parents[1] / 'artifact-cleaner.py')
c = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(c)


class CleanupSafetyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='linux-clean-test-', dir='/tmp')
        self.root = Path(self.tmp.name)
        self.now = time.time() + 10 * 86400
        self.policy = {'version': 1, 'projects': [{'id': 'demo', 'releases': []}], 'archives': []}
        for day in (1, 2):
            d = self.root / str(day)
            d.mkdir()
            for name in ('main.db', 'lab.db', 'probe.db'):
                with sqlite3.connect(d / name) as db:
                    db.execute('create table evidence (value)')
                    db.execute('insert into evidence values (1)')
            (d / 'done.json').write_text(json.dumps({'passed': True, 'completed_at': time.time() - (3-day)*86400}))
            self.policy['projects'][0]['releases'].append({
                'root': str(d), 'rollback': ['main.db', 'lab.db'], 'scratch': ['probe.db'],
                'evidence': [{'file': 'done.json', 'equals': {'passed': True}, 'completed_at_key': 'completed_at'}]})

    def tearDown(self):
        self.tmp.cleanup()

    def plan(self, activity=None, verifier=lambda *args: None):
        return c.build_plan(self.policy, activity or c.Activity(), self.now, verifier)

    def paths(self, plan):
        return {r['path'] for g in plan['groups'] for r in g['delete']}

    def test_keep_complete_latest_set_and_delete_only_registered_files(self):
        unknown = self.root / '1' / 'new-important.txt'
        unknown.write_text('keep')
        plan = self.plan()
        self.assertEqual(len(self.paths(plan)), 4)
        self.assertNotIn(str(self.root / '2' / 'main.db'), self.paths(plan))
        result = c.apply_plan(plan, activity_scan=c.Activity)
        self.assertEqual(len(result['deleted']), 4)
        self.assertTrue(unknown.exists())
        self.assertTrue((self.root / '2' / 'main.db').exists())
        self.assertTrue((self.root / '2' / 'lab.db').exists())
        self.assertTrue((self.root / '1').is_dir())

    def test_old_parent_new_file_is_preserved(self):
        f = self.root / '1' / 'probe.db'
        os.utime(f.parent, (0, 0))
        os.utime(f, (self.now, self.now))
        self.assertNotIn(str(f), self.paths(self.plan()))

    def test_socket_is_never_unlinked(self):
        f = self.root / '1' / 'probe.db'
        f.unlink()
        with socket.socket(socket.AF_UNIX) as sock:
            sock.bind(str(f))
            p = self.plan()
            self.assertTrue(p['blocked'])
            self.assertTrue(f.exists())

    def test_symlink_and_symlink_parent_are_rejected(self):
        f = self.root / '1' / 'probe.db'
        f.unlink()
        f.symlink_to(self.root / '2' / 'main.db')
        self.assertTrue(self.plan()['blocked'])
        with self.assertRaises((c.Unsafe, OSError)):
            c.inspect_file(str(f))
        alias = self.root / 'alias'
        alias.symlink_to(self.root / '2', target_is_directory=True)
        with self.assertRaises((c.Unsafe, OSError)):
            c.inspect_file(str(alias / 'main.db'))

    def test_hardlink_rejected(self):
        os.link(self.root / '1' / 'probe.db', self.root / 'copy')
        self.assertTrue(self.plan()['blocked'])

    def test_missing_latest_member_blocks_whole_project(self):
        (self.root / '2' / 'lab.db').unlink()
        p = self.plan()
        self.assertTrue(p['blocked'])
        self.assertFalse(self.paths(p))

    def test_corrupt_retained_backup_blocks(self):
        (self.root / '2' / 'lab.db').write_text('corrupt')
        self.assertTrue(self.plan(verifier=c.verify)['blocked'])

    def test_failed_release_evidence_blocks(self):
        (self.root / '2' / 'done.json').write_text(json.dumps({'passed': False, 'completed_at': time.time()}))
        self.assertTrue(self.plan()['blocked'])

    def test_open_file_detected_in_real_proc_scan(self):
        f = self.root / '1' / 'probe.db'
        with f.open('rb'):
            active = c.Activity.scan()
            self.assertTrue(active.uses(c.inspect_file(str(f))))
            self.assertNotIn(str(f), self.paths(self.plan(active)))

    def test_mapped_database_set_and_recent_sidecar_are_preserved(self):
        f = self.root / '1' / 'probe.db'
        activity = c.Activity()
        activity.paths.add(str(f))
        self.assertNotIn(str(f), self.paths(self.plan(activity)))
        side = Path(str(f) + '-wal')
        side.write_text('new WAL')
        os.utime(side, (self.now, self.now))
        self.assertNotIn(str(f), self.paths(self.plan()))

    def test_mutation_after_preview_stops_group(self):
        p = self.plan()
        (self.root / '1' / 'probe.db').write_text('changed')
        r = c.apply_plan(p, activity_scan=c.Activity)
        self.assertTrue(r['errors'])
        self.assertFalse(r['deleted'])

    def test_changed_retained_set_stops_deletion(self):
        p = self.plan()
        (self.root / '2' / 'main.db').unlink()
        r = c.apply_plan(p, activity_scan=c.Activity)
        self.assertTrue(r['errors'])
        self.assertTrue((self.root / '1' / 'main.db').exists())

    def test_nonempty_retained_wal_rejected(self):
        f = self.root / '2' / 'main.db'
        Path(str(f) + '-wal').write_text('uncheckpointed')
        with self.assertRaises(c.Unsafe):
            c.verify_payload(str(f), 'sqlite')

    def test_archive_latest_preserved_and_nested_files_ignored(self):
        d = self.root / 'archives'
        d.mkdir()
        for day in (1, 2):
            with gzip.open(d / f'{day}.gz', 'wb') as stream:
                stream.write(b'backup')
        nested = d / 'nested'
        nested.mkdir()
        (nested / '1.gz').write_text('do not recurse')
        self.policy['projects'] = []
        self.policy['archives'] = [{'id': 'archive', 'root': str(d), 'filename_regex': r'\d\.gz',
                                    'format': 'gzip', 'retention_days': 7}]
        # Permit only our isolated test directory as an archive root.
        with patch.object(c, 'validate_root'):
            p = self.plan(verifier=c.verify)
        self.assertFalse(p['blocked'])
        self.assertEqual(self.paths(p), {str(d / '1.gz')})

    def test_unapproved_roots_and_parent_traversal_rejected(self):
        for path in ['/tmp', '/var/tmp', '/www/wwwroot/project', '/tmp/systemd-private-test', '/tmp/*']:
            with self.assertRaises(c.Unsafe):
                c.validate_root(path)
        with self.assertRaises(c.Unsafe):
            c.child_path(str(self.root), '../production.db')

    def test_dry_plan_does_not_change_database_files(self):
        paths = list(self.root.glob('*/*.db'))
        before = {str(p): p.stat().st_mtime_ns for p in paths}
        p = self.plan(verifier=c.verify)
        self.assertFalse(p['blocked'])
        self.assertEqual(before, {str(p): p.stat().st_mtime_ns for p in paths})
        self.assertFalse(list(self.root.glob('*/*-shm')))

    def test_policy_in_cleaner_command_line_does_not_block_apply(self):
        policy_file = self.root / 'policy.json'
        policy_file.write_text('{}')
        p = self.plan()
        for g in p['groups']:
            g['guards'].append(dict(c.inspect_file(str(policy_file)), allow_reader=True))
        activity = c.Activity()
        activity.paths.add(str(policy_file))
        result = c.apply_plan(p, activity_scan=lambda: activity)
        self.assertFalse(result['errors'])
        self.assertEqual(len(result['deleted']), 4)

    def test_new_process_after_group_check_blocks_unlink(self):
        p = self.plan()
        busy = c.Activity()
        busy.paths.add(str(self.root / '2' / 'probe.db'))
        checks = iter([c.Activity(), busy])
        result = c.apply_plan(p, activity_scan=lambda: next(checks))
        self.assertTrue(result['errors'])
        self.assertFalse(result['deleted'])

    def test_second_cleanup_is_idempotent(self):
        c.apply_plan(self.plan(), activity_scan=c.Activity)
        self.assertFalse(self.paths(self.plan()))

    def test_apply_refuses_expired_plan(self):
        p = self.plan()
        p['created'] = time.time() - 3601
        with self.assertRaises(c.Unsafe):
            c.apply_plan(p, activity_scan=c.Activity)

    def test_shell_old_temp_switch_and_extra_glob_cannot_delete_tmp(self):
        victim = self.root / 'old-directory'
        victim.mkdir()
        (victim / 'new-important.txt').write_text('keep')
        os.utime(victim, (0, 0))
        config = self.root / 'test.conf'
        config.write_text(f'LOG_DIR="{self.root}/logs"\nTMP_RETENTION_DAYS="7"\n'
                          f'BACKUP_RETENTION_DAYS="7"\nEXTRA_CLEAN_GLOBS=("{victim}")\n')
        result = subprocess.run(['bash', str(Path(__file__).parents[1] / 'linux-clean.sh'),
                                 '--config', str(config)], capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((victim / 'new-important.txt').exists())
        self.assertIn('拒绝全局 /tmp', result.stdout)
        self.assertIn('旧 BACKUP_GLOBS 清理接口已停用', result.stdout)

    def test_exclusive_lock_supports_run_tmpfs_and_blocks_second_writer(self):
        path = f'/run/lock/linux-clean-test-{os.getpid()}.lock'
        try:
            with c.exclusive_lock(path):
                with self.assertRaises(BlockingIOError):
                    with c.exclusive_lock(path):
                        self.fail('second writer acquired lock')
        finally:
            if os.path.exists(path):
                os.unlink(path)


if __name__ == '__main__':
    unittest.main()

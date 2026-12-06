#!/usr/bin/env python3
"""Clean explicitly registered artifacts. Never recurse through /tmp to delete.

See docs/safe-cleanup.md for the policy, failure modes and recovery procedure.
Only the Python standard library is needed. The default mode is a dry run.
"""

import argparse
import contextlib
import fcntl
import gzip
import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
import time
import uuid
import zipfile
from pathlib import Path, PurePosixPath
from urllib.parse import quote


class Unsafe(RuntimeError):
    pass


def canonical(path):
    if not isinstance(path, str) or not path.startswith('/'):
        raise Unsafe('path must be absolute')
    if path != str(PurePosixPath(path)) or '..' in PurePosixPath(path).parts:
        raise Unsafe('non-canonical path: ' + path)
    return path


@contextlib.contextmanager
def parent_fd(path, allow_other_devices=False):
    """Walk every parent without following symlinks or crossing mount devices."""
    parts = PurePosixPath(canonical(path)).parts[1:]
    if not parts:
        raise Unsafe('filesystem root is forbidden')
    fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    device = os.fstat(fd).st_dev
    try:
        for component in parts[:-1]:
            child = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                            dir_fd=fd)
            os.close(fd)
            fd = child
            if not allow_other_devices and os.fstat(fd).st_dev != device:
                raise Unsafe('cross-device path: ' + path)
        yield fd, parts[-1]
    finally:
        os.close(fd)


@contextlib.contextmanager
def directory_fd(path):
    """Open a directory through checked parent handles without following links."""
    path = canonical(path)
    with parent_fd(path + '/.audit-sentinel') as (fd, _):
        yield fd


def fingerprint(s):
    return [s.st_dev, s.st_ino, s.st_mode, s.st_nlink, s.st_size,
            s.st_mtime_ns, s.st_ctime_ns]


def inspect_file(path):
    with parent_fd(path) as (fd, name):
        s = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if not stat.S_ISREG(s.st_mode) or s.st_nlink != 1:
            raise Unsafe('not an ordinary single-link file: ' + path)
        if s.st_dev != os.fstat(fd).st_dev:
            raise Unsafe('cross-device file: ' + path)
        return {'path': path, 'fingerprint': fingerprint(s), 'bytes': s.st_blocks * 512,
                'size': s.st_size, 'age_time': max(s.st_mtime, s.st_ctime),
                'mtime': s.st_mtime}


def unchanged(record):
    return inspect_file(record['path'])['fingerprint'] == record['fingerprint']


def read_json(path):
    before = inspect_file(path)
    if before['size'] > 2 * 1024 * 1024:
        raise Unsafe('JSON file too large: ' + path)
    with parent_fd(path) as (fd, name):
        file_fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd)
        with os.fdopen(file_fd, 'r') as stream:
            if fingerprint(os.fstat(stream.fileno())) != before['fingerprint']:
                raise Unsafe('JSON changed while opening: ' + path)
            value = json.load(stream)
    if not unchanged(before):
        raise Unsafe('JSON changed while reading: ' + path)
    return value, before


def child_path(root, name):
    if not isinstance(name, str) or name in ('', '.') or name.startswith('/'):
        raise Unsafe('artifact name must be relative')
    if str(PurePosixPath(name)) != name or '..' in PurePosixPath(name).parts:
        raise Unsafe('invalid artifact name: ' + name)
    return canonical(root + '/' + name)


def validate_root(root, archive=False):
    canonical(root)
    prefixes = ('/www/backup/', '/var/backups/') if archive else (
        '/tmp/', '/var/tmp/', '/var/backups/')
    if not any(root.startswith(p) and root != p.rstrip('/') for p in prefixes):
        raise Unsafe('unapproved artifact root: ' + root)
    if any(c.startswith(('systemd-private-', '.X11-unix')) for c in PurePosixPath(root).parts):
        raise Unsafe('system temporary directory forbidden: ' + root)
    # Explicit roots, no wildcard matching of project directories.
    if any(c in root for c in '*?[]'):
        raise Unsafe('wildcards in artifact root forbidden: ' + root)


def validate_policy(policy):
    if policy.get('version') != 1:
        raise Unsafe('unsupported policy version')
    ids, paths = set(), set()
    for project in policy.get('projects', []):
        if project['id'] in ids or not project['releases']:
            raise Unsafe('duplicate or empty project')
        ids.add(project['id'])
        for release in project['releases']:
            validate_root(release['root'])
            if not release['rollback'] or not release['evidence']:
                raise Unsafe('release needs a complete rollback set and success evidence')
            for name in release['rollback'] + release.get('scratch', []):
                p = child_path(release['root'], name)
                if p in paths or not p.endswith('.db'):
                    raise Unsafe('duplicate artifact or unsupported database extension: ' + p)
                paths.add(p)
            for proof in release['evidence']:
                if not proof.get('equals'):
                    raise Unsafe('success evidence needs explicit assertions')
                child_path(release['root'], proof['file'])
    for archive in policy.get('archives', []):
        if archive['id'] in ids:
            raise Unsafe('duplicate group id')
        ids.add(archive['id'])
        validate_root(archive['root'], archive=True)
        if archive['format'] not in ('gzip', 'zip') or archive['retention_days'] < 1:
            raise Unsafe('invalid archive format or retention')
        re.compile(archive['filename_regex'])
    if policy.get('scratch_hours', 24) < 24 or policy.get('rollback_hours', 48) < 48:
        raise Unsafe('minimum scratch/rollback retention is 24/48 hours')


class Activity:
    """Read-only process scan; incomplete permissions fail closed."""

    def __init__(self):
        self.paths, self.inodes = set(), set()

    @classmethod
    def scan(cls):
        result = cls()
        for proc in Path('/proc').iterdir():
            if not proc.name.isdigit():
                continue
            try:
                links = [proc / 'cwd', proc / 'exe'] + list((proc / 'fd').iterdir())
                for link in links:
                    try:
                        target = os.readlink(link).removesuffix(' (deleted)')
                        if target.startswith('/'):
                            result.paths.add(target)
                        s = os.stat(link)
                        result.inodes.add((s.st_dev, s.st_ino))
                    except (FileNotFoundError, ProcessLookupError):
                        pass
                for line in (proc / 'maps').read_text().splitlines():
                    parts = line.split(maxsplit=5)
                    if len(parts) == 6 and parts[5].startswith('/'):
                        result.paths.add(parts[5].removesuffix(' (deleted)'))
                for arg in (proc / 'cmdline').read_bytes().split(b'\0'):
                    text = os.fsdecode(arg)
                    candidate = text.split('=', 1)[-1]
                    if candidate.startswith('/'):
                        result.paths.add(candidate)
            except (FileNotFoundError, ProcessLookupError):
                continue
            except PermissionError as e:
                raise Unsafe('incomplete process scan: ' + str(proc)) from e
        return result

    def uses(self, record):
        return (tuple(record['fingerprint'][:2]) in self.inodes or
                record['path'] in self.paths)

    def under(self, root):
        return any(p == root or p.startswith(root + '/') for p in self.paths)


def verify_payload(path, kind):
    """Invoked in a bounded subprocess; immutable SQLite never writes sidecars."""
    inspect_file(path)
    if kind == 'sqlite':
        for suffix in ('-wal', '-journal'):
            side = path + suffix
            if os.path.lexists(side) and inspect_file(side)['size']:
                raise Unsafe('backup is not checkpointed: ' + side)
        uri = 'file:' + quote(path, safe='/') + '?mode=ro&immutable=1'
        with sqlite3.connect(uri, uri=True) as db:
            if db.execute('PRAGMA quick_check(1)').fetchall() != [('ok',)]:
                raise Unsafe('SQLite integrity check failed')
    elif kind == 'gzip':
        with gzip.open(path, 'rb') as stream:
            while stream.read(1024 * 1024):
                pass
    elif kind == 'zip':
        with zipfile.ZipFile(path) as archive:
            if archive.testzip() is not None:
                raise Unsafe('ZIP integrity check failed')
    else:
        raise Unsafe('unknown verification format')


def verify(record, kind, timeout=300):
    result = subprocess.run([sys.executable, __file__, '--verify', kind, record['path']],
                            capture_output=True, text=True, timeout=timeout)
    if result.returncode or not unchanged(record):
        raise Unsafe('retained backup failed verification or changed: ' + record['path'])


def evidence(release, now):
    records, completed = [], None
    for proof in release['evidence']:
        value, record = read_json(child_path(release['root'], proof['file']))
        for key, expected in proof['equals'].items():
            observed = value
            for component in key.split('.'):
                observed = observed[component]
            if observed != expected:
                raise Unsafe('release validation has not passed: ' + record['path'])
        if proof.get('completed_at_key'):
            completed = value[proof['completed_at_key']]
        records.append(record)
    if not isinstance(completed, (int, float)) or not 0 < completed <= now:
        raise Unsafe('missing or invalid release completion time')
    return completed, records


def database_set(root, names, required=False):
    result = []
    for name in names:
        path = child_path(root, name)
        if not os.path.lexists(path):
            if required:
                raise Unsafe('retained rollback member missing: ' + path)
            # Orphaned WAL/SHM are not deleted without their main database.
            continue
        result.append(inspect_file(path))
        for suffix in ('-wal', '-shm', '-journal'):
            side = path + suffix
            if os.path.lexists(side):
                result.append(inspect_file(side))
    return result


def build_plan(policy, activity, now=None, verifier=verify):
    validate_policy(policy)
    now = time.time() if now is None else now
    plan = {'version': 1, 'created': now, 'groups': [], 'blocked': []}
    for project in policy.get('projects', []):
        group = {'id': project['id'], 'guards': [], 'delete': [], 'keep': [], 'skip': []}
        try:
            releases = []
            for release in project['releases']:
                completed, proofs = evidence(release, now)
                releases.append((completed, release, proofs))
                group['guards'].extend(proofs)
            releases.sort(key=lambda r: r[0], reverse=True)
            latest = releases[0][1]
            retained = database_set(latest['root'], latest['rollback'], required=True)
            if activity.under(latest['root']) or any(activity.uses(r) for r in retained):
                raise Unsafe('retained rollback directory is active')
            group['guards'].extend(retained)
            group['keep'].extend({'path': r['path'], 'reason': 'latest_complete_rollback'} for r in retained)
            for completed, release, _ in releases:
                if activity.under(release['root']):
                    group['skip'].append({'path': release['root'], 'reason': 'active_release_directory'})
                    continue
                for kind in ('scratch', 'rollback'):
                    if kind == 'rollback' and release is latest:
                        continue
                    records = database_set(release['root'], release.get(kind, []))
                    hours = policy.get(kind + '_hours', 24 if kind == 'scratch' else 48)
                    deadline = now - hours * 3600
                    # Delete a database set together, considering every sidecar's age.
                    if completed > deadline or any(r['age_time'] > deadline for r in records):
                        group['skip'].append({'path': release['root'], 'reason': kind + '_too_recent'})
                        continue
                    if any(activity.uses(r) for r in records):
                        group['skip'].append({'path': release['root'], 'reason': 'open_database_set'})
                        continue
                    for r in records:
                        group['delete'].append(dict(r, reason=kind + '_expired', root=release['root']))
            if group['delete']:
                for r in retained:
                    if r['path'].endswith('.db'):
                        verifier(r, 'sqlite')
            plan['groups'].append(group)
        except (OSError, Unsafe, ValueError, KeyError, subprocess.TimeoutExpired) as e:
            plan['blocked'].append({'id': project['id'], 'reason': str(e)})
    for archive in policy.get('archives', []):
        group = {'id': archive['id'], 'guards': [], 'delete': [], 'keep': [], 'skip': []}
        try:
            # scandir via a verified directory descriptor; never recurse.
            with directory_fd(archive['root']) as fd:
                names = os.listdir(fd)
            records = [inspect_file(child_path(archive['root'], n)) for n in names
                       if re.fullmatch(archive['filename_regex'], n)]
            records.sort(key=lambda r: (r['mtime'], r['path']), reverse=True)
            if not records:
                raise Unsafe('no retained archive found')
            latest = records[0]
            group['guards'].append(latest)
            for r in records:
                if r is latest or r['age_time'] > now - archive['retention_days'] * 86400:
                    group['keep'].append({'path': r['path'], 'reason': 'latest_or_within_retention'})
                elif activity.uses(r):
                    group['skip'].append({'path': r['path'], 'reason': 'open_archive'})
                else:
                    group['delete'].append(dict(r, reason='archive_expired', root=archive['root']))
            if group['delete']:
                if activity.uses(latest):
                    raise Unsafe('latest archive is being used')
                verifier(latest, archive['format'])
            plan['groups'].append(group)
        except (OSError, Unsafe, ValueError, subprocess.TimeoutExpired) as e:
            plan['blocked'].append({'id': archive['id'], 'reason': str(e)})
    plan['candidate_bytes'] = sum(r['bytes'] for g in plan['groups'] for r in g['delete'])
    return plan


def unlink_record(record):
    with parent_fd(record['path']) as (fd, name):
        s = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if fingerprint(s) != record['fingerprint'] or not stat.S_ISREG(s.st_mode):
            raise Unsafe('candidate changed: ' + record['path'])
        os.unlink(name, dir_fd=fd)


def apply_plan(plan, activity_scan=Activity.scan, event=lambda x: None):
    if time.time() - plan['created'] > 3600:
        raise Unsafe('plan expired; generate a new preview')
    result = {'deleted': [], 'skipped': [], 'errors': []}
    for group in plan['groups']:
        if not group['delete']:
            continue
        try:
            activity = activity_scan()
            if any(not unchanged(r) or (not r.get('allow_reader') and activity.uses(r))
                   for r in group['guards']):
                raise Unsafe('retained backup or success evidence changed/is active')
            # Validate the entire set before unlinking any member.
            for r in group['delete']:
                if not unchanged(r) or activity.uses(r) or activity.under(r['root']):
                    raise Unsafe('candidate changed or directory active: ' + r['path'])
            for r in group['delete']:
                # Recheck guards for every unlink, including during long-running groups.
                if any(not unchanged(g) for g in group['guards']):
                    raise Unsafe('retained set changed during deletion')
                active_now = activity_scan()
                if active_now.uses(r) or active_now.under(r['root']):
                    raise Unsafe('candidate became active during cleanup: ' + r['path'])
                event({'action': 'intent', 'group': group['id'], **r})
                unlink_record(r)
                result['deleted'].append({'path': r['path'], 'bytes': r['bytes'], 'reason': r['reason']})
                event({'action': 'deleted', 'group': group['id'], 'path': r['path'], 'bytes': r['bytes']})
        except (OSError, Unsafe) as e:
            result['errors'].append({'id': group['id'], 'reason': str(e)})
            event({'action': 'blocked', 'group': group['id'], 'reason': str(e)})
    result['deleted_bytes'] = sum(r['bytes'] for r in result['deleted'])
    return result


@contextlib.contextmanager
def exclusive_lock(path):
    # /run/lock is normally its own tmpfs; this exception only creates a lock.
    with parent_fd(path, allow_other_devices=True) as (parent, name):
        fd = os.open(name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600, dir_fd=parent)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def write_report(path, data):
    with parent_fd(path) as (fd, name):
        output = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                         0o600, dir_fd=fd)
    with os.fdopen(output, 'w') as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2)
        stream.write('\n')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--policy')
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--report', help='explicit JSON report path; must not already exist')
    parser.add_argument('--audit-dir', default='/var/log/linux-clean/artifacts')
    parser.add_argument('--verify', nargs=2, metavar=('FORMAT', 'PATH'), help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.verify:
        verify_payload(args.verify[1], args.verify[0])
        return 0
    if not args.policy:
        parser.error('--policy is required')
    if os.geteuid() != 0:
        raise Unsafe('root is required for a complete process scan')
    policy, policy_record = read_json(os.path.abspath(args.policy))
    lock = exclusive_lock('/run/lock/linux-clean-artifacts.lock') if args.apply else contextlib.nullcontext()
    with lock:
        print('Checking registered artifacts and retained backups...', flush=True)
        plan = build_plan(policy, Activity.scan())
        plan['policy'] = {'path': os.path.abspath(args.policy), 'fingerprint': policy_record['fingerprint']}
        for g in plan['groups']:
            g['guards'].append(dict(policy_record, allow_reader=True))
            for item in g['delete']:
                print(f"CANDIDATE {item['bytes'] / 1024**2:.2f} MiB {item['reason']} {item['path']}", flush=True)
            for item in g['keep'] + g['skip']:
                print(f"KEEP {item['reason']} {item['path']}", flush=True)
        for blocked in plan['blocked']:
            print('BLOCKED ' + json.dumps(blocked, ensure_ascii=False), flush=True)
        print(f"Candidate space: {plan['candidate_bytes'] / 1024**3:.3f} GiB", flush=True)
        report = {'mode': 'apply' if args.apply else 'dry-run', 'plan': plan}
        if args.apply:
            audit = Path(args.audit_dir)
            audit.mkdir(parents=True, exist_ok=True, mode=0o700)
            # Verify all ancestors even when the directory already exists.
            with parent_fd(str(audit / '.check')):
                pass
            run_id = time.strftime('%Y%m%dT%H%M%SZ', time.gmtime()) + '-' + uuid.uuid4().hex[:8]
            write_report(str(audit / (run_id + '-plan.json')), report)
            events_path = str(audit / (run_id + '-events.jsonl'))
            with parent_fd(events_path) as (fd, name):
                event_fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                   0o600, dir_fd=fd)
            with os.fdopen(event_fd, 'w') as stream:
                def event(data):
                    stream.write(json.dumps(dict(data, timestamp=time.time()), ensure_ascii=False) + '\n')
                    stream.flush()
                    os.fsync(stream.fileno())
                def apply_event(data):
                    if not unchanged(policy_record):
                        raise Unsafe('artifact policy changed during cleanup')
                    event(data)
                report['result'] = apply_plan(plan, event=apply_event)
            write_report(str(audit / (run_id + '-result.json')), report)
            result = report['result']
            print(f"Deleted {len(result['deleted'])} files; {result['deleted_bytes'] / 1024**3:.3f} GiB; audit {audit}")
        if args.report:
            write_report(os.path.abspath(args.report), report)
        return 2 if plan['blocked'] or report.get('result', {}).get('errors') else 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (OSError, Unsafe, ValueError, sqlite3.Error) as exc:
        print('SAFE-CLEANUP STOP: ' + str(exc), file=sys.stderr)
        raise SystemExit(2)

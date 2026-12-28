#!/usr/bin/python3
"""One reviewed manual STEALTHX release. Run only on the control VPS as root.

No push, no panel admin calls, no direct subscriber or payment operations, no
automatic database restore or client detachment. Reuses the *installed* trusted
runner's git/staging/isolated-test helpers, never executes a fetched deploy tool.
On success leaves the regular timers stopped and the durable hold in place until
an operator verifies all subscriptions and restores the recorded timer state.
On incomplete but healthy sync, both services stay running with hold. On other
failures after stopping services, stops both and preserves current state,
private backups, and hold for reconciliation. Never use reset --hard or clean.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time

RUNNER = Path('/usr/local/lib/stealthx-autodeploy/autodeploy.py')
SRC = Path('/opt/stealthx-control')
STATE = Path('/var/lib/stealthx-autodeploy')
CACHE = Path('/var/cache/stealthx-autodeploy')
LOCK = Path('/var/lib/stealthx-autocommit/lock')
BOT = 'stealthx@bot.service'
GATEWAY = 'stealthx@gateway.service'
CHECK = 'stealthx-autodeploy-check.service'
TIMERS = ('stealthx-autodeploy.timer', 'stealthx-autocommit.timer')
JOBS = ('stealthx-autodeploy.service', 'stealthx-autocommit.service', CHECK)
OLD = 'c7133bf0860282eb943d6d19e69ee4079a4cc929'
BASE = 'f1f26bcdb24aa405896c4c43135cdbef2a80ac46'
TARGET = '3307621ab5cf111084dc072023955e0684baf859'
SHA = re.compile('[0-9a-f]{40}')
UPSTREAM_FILES = frozenset({
    '.env.commercial.example', '.env.family.example', '.env.gateway.example',
    'README.md', 'commercial/admin.py', 'commercial/admin_extras.py',
    'commercial/client_extras.py', 'commercial/core.py', 'commercial/growth.py',
    'commercial/tariffs.py', 'family/gateway.py', 'tests/test_commercial_core.py',
    'tests/test_long_terms.py',
})
# Exact, independently reviewed path set for this immutable release only.
PATCH_FILES = frozenset({
    '.env.family.example', '.env.gateway.example',
    'commercial/client.py', 'commercial/client_extras.py', 'commercial/core.py',
    'family/gateway.py', 'family/provider.py', 'family/runtime.py',
    'reports/FOUR_PROFILES.md', 'tests/test_client_extras.py',
    'tests/test_commercial_client.py', 'tests/test_profile_membership.py',
})
ENV_FILES = (
    (Path('/etc/stealthx/gateway.env'), 'GW_RU_INBOUND_IDS', 'GW_RU_EXTRA_INBOUND_ID'),
    (Path('/etc/stealthx/bot.env'), 'FAMILY_RU_INBOUND_IDS', 'FAMILY_RU_EXTRA_INBOUND_ID'),
)
DB_FILES = (
    Path('/var/lib/stealthx-gateway/ownership.sqlite3'),
    Path('/var/lib/stealthx-bot/subscriptions.sqlite3'),
    Path('/var/lib/stealthx-bot/subscriptions.sqlite3.commercial.sqlite3'),
)


class Refusal(Exception):
    """Fixed failure messages, never includes file contents or request values."""


def need(ok, msg):
    if not ok:
        raise Refusal(msg)


def root_path(path):
    for p in (path, *path.parents):
        s = p.lstat()
        need(s.st_uid == 0 and not s.st_mode & 0o022 and not stat.S_ISLNK(s.st_mode),
             'unsafe root-owned path')


def root_private(path):
    root_path(path)
    s = path.lstat()
    need(stat.S_ISREG(s.st_mode) and s.st_nlink == 1 and not s.st_mode & 0o077,
         'unsafe private file')


def private_data(path):
    root_path(path.parent.parent)
    d, f = path.parent.lstat(), path.lstat()
    need(stat.S_ISDIR(d.st_mode) and not d.st_mode & 0o077 and
         stat.S_ISREG(f.st_mode) and f.st_nlink == 1 and not f.st_mode & 0o077,
         'data directory or database is not private')


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def durable_write(path, data, mode=0o600, gid=0):
    # Same-directory temporary file, fsync before atomic rename; never print data.
    fd, tmp = tempfile.mkstemp(prefix='.' + path.name + '-', dir=path.parent)
    try:
        os.fchmod(fd, mode)
        os.fchown(fd, 0, gid)
        with os.fdopen(fd, 'wb') as f:
            fd = -1
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        sync_dir(path.parent)
    finally:
        if fd >= 0:
            os.close(fd)
        if os.path.lexists(tmp):
            os.unlink(tmp)


def load_runner():
    root_path(RUNNER)
    need(RUNNER.is_file(), 'installed trusted runner missing')
    spec = importlib.util.spec_from_file_location('stealthx_installed_autodeploy', RUNNER)
    need(spec and spec.loader, 'installed runner import failed')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    need(module.SRC == SRC and module.STATE == STATE and module.CACHE == CACHE and
         module.LOCK == LOCK and module.BOT == BOT and module.CHECK == CHECK and
         module.CAND == CACHE / 'candidate' and
         module.REMOTE == 'git@github.com:garginEG/stealthx-vpn-bot.git',
         'installed runner contract changed')
    return module


def unit_prop(r, unit, prop):
    return r.svc('show', unit, '-p', prop, '--value').stdout.strip().decode('ascii')


def is_running(r, unit):
    return unit_prop(r, unit, 'ActiveState') == 'active'


def wait_jobs(r):
    # Do not terminate an in-progress deploy or snapshot; it may already be writing.
    deadline = time.monotonic() + 180
    while True:
        if all(unit_prop(r, u, 'ActiveState') in ('inactive', 'failed') for u in JOBS):
            return
        need(time.monotonic() < deadline, 'background job still running; timers paused')
        time.sleep(2)


def path_diff(r, a, b):
    raw = r.git('diff', '--no-renames', '--name-only', '-z', a, b).stdout
    return {p.decode('ascii') for p in raw.split(b'\0') if p}


def reviewed_target(r, target):
    r.clean()
    need(r.out('rev-parse', 'HEAD') == OLD, 'live revision changed; re-review required')
    r.git('fetch', '--no-tags', '--no-recurse-submodules', r.REMOTE, 'refs/heads/main')
    need(r.out('rev-parse', '--verify', 'FETCH_HEAD^{commit}') == target,
         'remote main is not the exact reviewed revision')
    need(r.git('merge-base', '--is-ancestor', OLD, BASE, check=False).returncode == 0 and
         r.git('merge-base', '--is-ancestor', BASE, target, check=False).returncode == 0 and
         target != BASE, 'reviewed ancestry mismatch')
    need(path_diff(r, OLD, BASE) == UPSTREAM_FILES, 'upstream review path mismatch')
    actual = path_diff(r, BASE, target)
    need(actual == PATCH_FILES, 'additional patch path not reviewed')
    paths = path_diff(r, OLD, target)
    need(paths <= UPSTREAM_FILES | PATCH_FILES, 'unexpected release path')
    old_tree = {name for name, _ in r.tree(OLD)}
    r.tree(target)  # regular 100644 blobs only, safe names, size bounds
    for name in paths:
        dest = SRC / name
        for parent in dest.parents:
            if parent == SRC:
                break
            if os.path.lexists(parent):
                root_path(parent)
        if os.path.lexists(dest):
            need(name in old_tree, 'would overwrite nontracked or ignored file')
            root_path(dest)
    return len(paths)


def isolated_tests(r, target):
    # Verify the trusted installed check unit still uses a synthetic, isolated runtime.
    for prop, expected in (('DynamicUser', 'yes'), ('PrivateNetwork', 'yes'),
                           ('PrivateTmp', 'yes'), ('NoNewPrivileges', 'yes'),
                           ('ProtectSystem', 'strict'), ('ProtectHome', 'yes')):
        need(unit_prop(r, CHECK, prop) == expected, 'test isolation missing')
    deny = unit_prop(r, CHECK, 'InaccessiblePaths')
    need('/etc/stealthx' in deny and '/var/lib/stealthx-bot' in deny and
         '/opt/stealthx-control/.env' in deny and '/opt/stealthx-control/.git' in deny,
         'test isolation paths missing')
    # The gateway data path must also be 0700, inaccessible to DynamicUser.
    for path in DB_FILES:
        private_data(path)
    r.stage(target)
    try:
        r.svc('start', CHECK, timeout=360)
    finally:
        # Installed stage() creates this exact disposable directory. No source or DB cleanup.
        if r.CAND.exists():
            root_path(r.CAND)
            shutil.rmtree(r.CAND)


def assignment(raw, key):
    keyb = key.encode('ascii')
    # Refuse a noncanonical, repeated, multiline, or exported assignment.
    lines = [line for line in raw.splitlines()
             if re.match(rb'^\s*(?:export\s+)?' + re.escape(keyb) + rb'\s*=', line)]
    need(len(lines) <= 1, 'duplicate environment assignment')
    if not lines:
        return None
    line = lines[0]
    need(line.startswith(keyb + b'='), 'noncanonical environment assignment')
    raw_value = line[len(keyb) + 1:]
    need(raw_value and b'\\' not in raw_value and raw_value == raw_value.strip(),
         'invalid environment assignment')
    if raw_value[:1] in (b'"', b"'"):
        need(len(raw_value) >= 2 and raw_value[-1:] == raw_value[:1], 'invalid environment quoting')
        raw_value = raw_value[1:-1]
    return raw_value


def desired_env(path, base_key, extra_key):
    root_private(path)
    original = path.read_bytes()
    need(len(original) <= 1024 * 1024 and b'\x00' not in original and b'\r' not in original,
         'invalid environment file format')
    base = assignment(original, base_key)
    need(base is not None and set(base.split(b',')) == {b'1', b'2'} and len(base.split(b',')) == 2,
         'base inbound configuration differs from reviewed values')
    extra = assignment(original, extra_key)
    need(extra in (None, b'3'), 'existing additional inbound differs from reviewed value')
    updated = original if extra == b'3' else original + (b'' if original.endswith(b'\n') else b'\n') + extra_key.encode() + b'=3\n'
    info = path.stat()
    return original, updated, stat.S_IMODE(info.st_mode), info.st_gid


def verify_sqlite(conn):
    need(conn.execute('PRAGMA integrity_check').fetchall() == [('ok',)], 'database integrity failed')
    need(conn.execute('PRAGMA foreign_key_check').fetchone() is None, 'database references invalid')


def backup(root, old, target, timers, envs):
    estimate = sum(p.stat().st_size for p in DB_FILES)
    need(shutil.disk_usage(root).free > estimate * 3 + 64 * 1024**2, 'not enough backup space')
    dest = Path(tempfile.mkdtemp(prefix='manual-four-', dir=root))
    os.chmod(dest, 0o700)
    for path, (original, _, mode, gid) in envs.items():
        # Backups stay root-only regardless of original file mode.
        durable_write(dest / path.name, original)
    for path in DB_FILES:
        private_data(path)
        copy = dest / path.name
        with contextlib.closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as src:
            with contextlib.closing(sqlite3.connect(str(copy))) as dst:
                src.backup(dst)
                verify_sqlite(dst)
        copy.chmod(0o600)
        with copy.open('rb') as f:
            os.fsync(f.fileno())
    manifest = {'old': old, 'reviewed_target': target, 'base': BASE,
                'timers_were_active': timers, 'database_backups': len(DB_FILES),
                'environment_backups': len(envs), 'phase': 'backup-complete'}
    durable_write(dest / 'manifest.json', (json.dumps(manifest, indent=2) + '\n').encode())
    sync_dir(dest)
    return dest, manifest


def mark(dest, manifest, phase):
    manifest['phase'] = phase
    durable_write(dest / 'manifest.json', (json.dumps(manifest, indent=2) + '\n').encode())


def ro(path):
    return contextlib.closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=2))


def expected_counts(family_db, ledger_db):
    """The owner verified two active grant generations and two ready per role.
    Recheck this before deploying; don't silently generalize to changed data.
    """
    stamp = int(time.time())
    with ro(family_db) as c:
        total, active, pending = c.execute(
            "SELECT count(*), coalesce(sum(state='active' AND expires>?),0), "
            "coalesce(sum(state IN ('issuing','revoking')),0) FROM family_access", (stamp,)).fetchone()
    with ro(ledger_db) as c:
        ru, pl, unready = c.execute(
            "SELECT coalesce(sum(role='ru' AND ready=1),0), "
            "coalesce(sum(role='pl' AND ready=1),0), coalesce(sum(ready<>1),0) FROM owned").fetchone()
        pairs = c.execute('SELECT count(*) FROM pairs').fetchone()[0]
    need(total == active == ru == pl == pairs == 2 and not pending and not unready,
         'known baseline changed; re-review migration scope')
    return stamp, active


def expected_snapshot(snapshot):
    return expected_counts(snapshot / DB_FILES[1].name, snapshot / DB_FILES[0].name)


def migration_counts(snapshot, stamp):
    # The previously existing identities are joined within SQLite only. No user
    # IDs, hashes, URL, credentials, or row contents leave these local queries.
    with ro(DB_FILES[2]) as db:
        db.execute('ATTACH DATABASE ? AS prior', ((snapshot / DB_FILES[1].name).as_uri() + '?mode=ro',))
        synced = db.execute("""
            SELECT count(*) FROM prior.family_access AS p
            JOIN commercial_profile_sync AS s ON s.ref=p.ref AND s.extra_id=3
            WHERE p.state='active' AND p.expires>?
        """, (stamp,)).fetchone()[0]
    with ro(DB_FILES[0]) as db:
        db.execute('ATTACH DATABASE ? AS prior', ((snapshot / DB_FILES[0].name).as_uri() + '?mode=ro',))
        ru = db.execute("""
            SELECT count(*) FROM prior.owned p JOIN main.owned n
              ON n.role=p.role AND n.email=p.email AND n.uid=p.uid AND n.sub=p.sub
            WHERE p.role='ru' AND p.ready=1 AND n.ready=1
              AND n.extra_id=3 AND n.upgrade_fingerprint IS NULL
        """).fetchone()[0]
        pl = db.execute("""
            SELECT count(*) FROM prior.owned p JOIN main.owned n
              ON n.role=p.role AND n.email=p.email AND n.uid=p.uid AND n.sub=p.sub
            WHERE p.role='pl' AND p.ready=1 AND n.ready=1
              AND n.extra_id IS NULL AND n.upgrade_fingerprint IS NULL
        """).fetchone()[0]
        pairs = db.execute("""
            SELECT count(*) FROM prior.pairs p JOIN main.pairs n ON n.ru=p.ru AND n.pl=p.pl
        """).fetchone()[0]
    return synced, ru, pl, pairs


def wait_migration(snapshot, stamp, expected):
    # Bot startup/reconciliation may take time. Read only aggregates, do not
    # issue, renew, expand, or touch a subscription here. A completed sync marker
    # is application evidence; separately verify live public lists before release.
    deadline = time.monotonic() + 120
    counts = None
    while True:
        try:
            counts = migration_counts(snapshot, stamp)
        except sqlite3.Error:
            # A brief lock/startup race is not a reason to interrupt both healthy
            # services. Keep the durable hold and let normal reconciliation retry.
            counts = None
        if counts == (expected,) * 4:
            print('STEALTHX: subscription sync confirmations:', counts[0],
                  'RU expansions:', counts[1], 'PL preserved:', counts[2],
                  'pairs preserved:', counts[3], flush=True)
            return True
        if time.monotonic() >= deadline:
            if counts is None:
                print('STEALTHX: subscription aggregate readback unavailable; operator check required.', flush=True)
            else:
                print('STEALTHX: partial subscription confirmations:', counts[0],
                      'RU expansions:', counts[1], 'PL preserved:', counts[2],
                      'pairs preserved:', counts[3], flush=True)
            return False
        time.sleep(3)


def gateway_health(r, raw):
    value = assignment(raw, 'GW_PORT') or b'8787'
    need(value.isdigit() and 1 <= int(value) <= 65535, 'invalid gateway port')
    def state():
        return r.svc('show', GATEWAY, '-p', 'MainPID', '-p', 'ActiveState', '-p', 'SubState', '-p', 'NRestarts').stdout
    first = state()
    need(b'ActiveState=active\n' in first and b'SubState=running\n' in first and
         re.search(rb'^MainPID=[1-9][0-9]*$', first, re.M), 'gateway not running')
    # Process/listener check only; no request containing credentials or client IDs.
    with socket.create_connection(('127.0.0.1', int(value)), timeout=3):
        pass
    time.sleep(12)
    need(state() == first, 'gateway restarted or stopped')


def main():
    parser = argparse.ArgumentParser(description='Manual exact-revision control-plane rollout, not unattended deployment.')
    parser.add_argument('--target', required=True, help='Full reviewed main commit SHA')
    parser.add_argument('--apply-reviewed', action='store_true', required=True,
                        help='Operator explicitly authorizes this exact manual rollout')
    args = parser.parse_args()
    need(os.geteuid() == 0 and args.target == TARGET and SHA.fullmatch(args.target), 'run only as root with exact reviewed revision')
    need(args.apply_reviewed, 'reviewed rollout approval required')
    os.umask(0o077)
    sys.dont_write_bytecode = True
    for p in (SRC, SRC / '.git', SRC / '.git/config', STATE, CACHE, LOCK):
        root_path(p)
    need(stat.S_IMODE(STATE.stat().st_mode) & 0o077 == 0, 'deployment state must be private')
    r = load_runner()
    for p in (Path(r.KEY), Path(r.HOSTS)):
        root_path(p)
    hold = STATE / 'hold'
    need(not os.path.lexists(hold), 'existing operator hold; reconcile first')
    for unit in (*TIMERS, *JOBS, BOT, GATEWAY):
        need(unit_prop(r, unit, 'LoadState') == 'loaded', 'required unit not loaded')
    for service in (BOT, GATEWAY):
        need(is_running(r, service) and unit_prop(r, service, 'User') not in ('', '0', 'root'),
             'initial service not running unprivileged')
    need(unit_prop(r, BOT, 'User') != unit_prop(r, GATEWAY, 'User'), 'service users are not separated')
    timers = {u: is_running(r, u) for u in TIMERS}
    for u, active in timers.items():
        if active:
            r.svc('stop', u)
    wait_jobs(r)
    with LOCK.open('r+b') as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refusal('shared deployment lock busy; timers paused') from None
        need(not os.path.lexists(hold), 'operator hold appeared; reconcile first')
        # The hold is retained on crash and on preflight failure. The previous
        # timer states survive independently of a later database backup.
        durable_write(hold, (json.dumps({'phase': 'manual-four-in-progress', 'timers_were_active': timers}) + '\n').encode())
        stopping = False
        snapshot = manifest = None
        phase = 'review'
        try:
            changed = reviewed_target(r, args.target)
            envs = {p: desired_env(p, base, extra) for p, base, extra in ENV_FILES}
            phase = 'isolated-tests'
            isolated_tests(r, args.target)
            print('STEALTHX: isolated tests passed; reviewed paths:', changed, flush=True)
            r.clean()
            need(r.out('rev-parse', 'HEAD') == OLD, 'checkout changed during isolated tests')
            # Refetch under lock to reject late upstream changes; deploy exact SHA only.
            r.git('fetch', '--no-tags', '--no-recurse-submodules', r.REMOTE, 'refs/heads/main')
            need(r.out('rev-parse', '--verify', 'FETCH_HEAD^{commit}') == args.target, 'remote changed during tests')
            phase = 'baseline-precheck'
            expected_counts(DB_FILES[1], DB_FILES[0])
            phase = 'stop-services'
            stopping = True
            r.svc('stop', BOT)
            r.svc('stop', GATEWAY)
            for u in (BOT, GATEWAY):
                need(unit_prop(r, u, 'ActiveState') in ('inactive', 'failed') and unit_prop(r, u, 'MainPID') == '0',
                     'service still running; backup refused')
            # Ensure nobody edited environment after preflight.
            for p, (old_bytes, _, _, _) in envs.items():
                root_private(p)
                need(p.read_bytes() == old_bytes, 'environment changed during isolated tests')
            phase = 'backups'
            snapshot, manifest = backup(STATE, OLD, args.target, timers, envs)
            snapshot_time, expected = expected_snapshot(snapshot)
            manifest['expected_sync_count'] = expected
            manifest['snapshot_time'] = snapshot_time
            mark(snapshot, manifest, 'backup-and-baseline-verified')
            print('STEALTHX: private backups verified; databases:', len(DB_FILES), 'env files:', len(envs), flush=True)
            phase = 'fast-forward'
            r.clean()
            r.git('merge', '--ff-only', '--no-edit', args.target)
            need(r.out('rev-parse', 'HEAD') == args.target, 'unexpected deployed revision')
            r.clean()
            phase = 'config'
            for p, (before, after, mode, gid) in envs.items():
                root_private(p)
                need(p.read_bytes() == before, 'environment changed during rollout')
                if before != after:
                    durable_write(p, after, mode, gid)
                root_private(p)
                need(p.read_bytes() == after, 'environment write verification failed')
            mark(snapshot, manifest, 'code-and-config-ready')
            phase = 'gateway-start'
            # Startup can modify the ledger schema; automatic DB recovery is
            # never safe after this point. Do not perform direct panel attach.
            mark(snapshot, manifest, 'gateway-start-attempted')
            r.svc('start', GATEWAY)
            gateway_health(r, envs[ENV_FILES[0][0]][1])
            phase = 'bot-start'
            # Startup runs reconcile and may issue/revoke or process payment.
            # Mark this BEFORE starting; no DB restore or detach follows failure.
            mark(snapshot, manifest, 'bot-start-attempted')
            r.svc('start', BOT)
            r.healthy()
            phase = 'migration-readback'
            migration_complete = wait_migration(snapshot, snapshot_time, expected)
            # A second gateway PID/listener sample after bot startup.
            gateway_health(r, envs[ENV_FILES[0][0]][1])
            r.healthy()
            need(r.out('rev-parse', 'HEAD') == args.target, 'deployed revision changed')
            mark(snapshot, manifest, 'services-stable-awaiting-operator-verification' if migration_complete
                 else 'services-stable-partial-sync-awaiting-operator-verification')
            print('STEALTHX: both services stable. Hold and paused timers retained pending subscription verification.', flush=True)
        except BaseException:
            # Fail closed after a stop/rollout attempt. Never delete or overwrite
            # live DBs, never revert a user-owned remote commit, never detach.
            if stopping:
                for service in (BOT, GATEWAY):
                    try:
                        r.svc('stop', service, check=False)
                    except Exception:
                        pass
            if snapshot is not None:
                try:
                    mark(snapshot, manifest, 'failed:' + phase)
                except Exception:
                    pass
            # Hold already durable. No exception/response body is ever printed.
            raise Refusal('manual rollout stopped at ' + phase + '; hold retained for reconciliation') from None


if __name__ == '__main__':
    try:
        main()
    except Refusal as exc:
        print('STEALTHX: ' + str(exc), file=sys.stderr)
        sys.exit(1)
    except (OSError, sqlite3.Error, subprocess.TimeoutExpired, ValueError, UnicodeError, KeyboardInterrupt):
        print('STEALTHX: manual rollout blocked; inspect locally (timers may be paused).', file=sys.stderr)
        sys.exit(1)
    except Exception:
        print('STEALTHX: trusted runner refused operation; inspect locally.', file=sys.stderr)
        sys.exit(1)

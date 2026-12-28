#!/usr/bin/python3
"""Root-owned installed copy. Deploys a single private repository, main only."""
import argparse
import contextlib
import fcntl
import hashlib
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time

SRC = Path('/opt/stealthx-control')
STATE = Path('/var/lib/stealthx-autodeploy')
CACHE = Path('/var/cache/stealthx-autodeploy')
CAND = CACHE / 'candidate'
LOCK = Path('/var/lib/stealthx-autocommit/lock')
KEY = '/root/stealthx-install/git_deploy'
HOSTS = '/root/stealthx-install/github_hosts'
REMOTE = 'git@github.com:garginEG/stealthx-vpn-bot.git'
DBDIR = Path('/var/lib/stealthx-bot')
DBS = ('subscriptions.sqlite3', 'subscriptions.sqlite3.commercial.sqlite3')
BOT = 'stealthx@bot.service'
CHECK = 'stealthx-autodeploy-check.service'
ENV = {'HOME':'/nonexistent','PATH':'/usr/bin:/bin','LANG':'C','GIT_CONFIG_NOSYSTEM':'1',
       'GIT_CONFIG_GLOBAL':'/dev/null','GIT_TERMINAL_PROMPT':'0','GIT_ALLOW_PROTOCOL':'ssh',
       'GIT_SSH_COMMAND':f'/usr/bin/ssh -F /dev/null -i {KEY} -o IdentitiesOnly=yes -o BatchMode=yes -o StrictHostKeyChecking=yes -o UserKnownHostsFile={HOSTS} -o ConnectTimeout=10'}
SHA = re.compile('[0-9a-f]{40}')
NAME = re.compile(r'[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*')
APP = re.compile(r'commercial/[A-Za-z_][A-Za-z0-9_]*\.py')
TEST = re.compile(r'tests/test_[A-Za-z0-9_]+\.py')
DOC = re.compile(r'(?:docs|reports)/[A-Za-z0-9_-]+\.md')
UI = {'commercial/client.py','commercial/client_extras.py','commercial/admin.py','commercial/admin_extras.py'}
# These files are never executed from a checkout by the root runner.
POLICY_FILES = {'ops/autodeploy.py','ops/stealthx-autodeploy.service','ops/stealthx-autodeploy.timer','ops/stealthx-autodeploy-check.service','ops/AUTODEPLOY.md'}

class Hold(Exception):
    pass

def need(ok, msg):
    if not ok: raise Hold(msg)

def run(args, *, check=True, timeout=100, env=ENV):
    r = subprocess.run(args, cwd='/',env=env,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=timeout,
                       umask=0o022 if args[0]=='/usr/bin/git' and ('merge' in args or 'reset' in args) else -1)
    if check: need(r.returncode==0,'command failed: '+Path(args[0]).name+' '+(args[1] if args[0]=='/usr/bin/systemctl' else ''))
    return r

def git(*a, check=True):
    return run(['/usr/bin/git','-C',str(SRC),'-c','core.hooksPath=/dev/null','-c','core.fsmonitor=false','-c','submodule.recurse=false','-c','maintenance.auto=false','-c','gc.auto=0',*a],check=check)

def out(*a): return git(*a).stdout.decode().strip()

def svc(*a, check=True, timeout=100):
    return run(['/usr/bin/systemctl',*a],check=check,timeout=timeout)

def root_path(p):
    for q in (p, *p.parents):
        s=q.lstat()
        need(s.st_uid==0 and not s.st_mode&0o022 and not stat.S_ISLNK(s.st_mode),'unsafe root-owned path')

def clean():
    need(out('symbolic-ref','--short','HEAD')=='main','checkout not on main')
    need(not out('status','--porcelain=v1','--untracked-files=normal'),'checkout has local changes')
    for f in ('MERGE_HEAD','CHERRY_PICK_HEAD','REVERT_HEAD','rebase-apply','rebase-merge','index.lock'):
        need(not (SRC/'.git'/f).exists(),'git operation already running')

def approval(target):
    p=STATE/'approved-sha'
    if not p.exists(): return False
    root_path(p)
    return p.read_text().strip()==target

def classify(paths, approved=False):
    for p in paths:
        if p in UI or TEST.fullmatch(p) or p=='README.md' or DOC.fullmatch(p): continue
        if approved and (APP.fullmatch(p) or p in POLICY_FILES or p in {'.gitignore','.env.commercial.example'}): continue
        raise Hold('change outside automatic scope; review required')

def tree(target):
    records=git('ls-tree','-r','-z','-l',target).stdout.split(b'\0')
    files=[]; total=0
    for line in filter(None,records):
        head,path=line.split(b'\t',1)
        mode,kind,oid,size=head.split()
        name=path.decode('ascii')
        need(NAME.fullmatch(name) and all(t not in ('.','..','.git') for t in name.lower().split('/')),'unsafe Git path')
        need(mode==b'100644' and kind==b'blob' and int(size)<=1024*1024,'unsafe tree entry')
        files.append((name,oid.decode()))
        total+=int(size)
    need(0<len(files)<=500 and total<=16*1024*1024,'unexpected tree size')
    return files

def stage(target):
    if CAND.exists(): shutil.rmtree(CAND)
    CAND.mkdir(mode=0o755)
    CAND.chmod(0o755)
    for name,oid in tree(target):
        dst=CAND/name
        dst.parent.mkdir(parents=True,exist_ok=True)
        for directory in dst.parents:
            if directory==CAND: break
            directory.chmod(0o755)
        dst.write_bytes(git('cat-file','blob',oid).stdout)
        dst.chmod(0o644)

def backup(old,new):
    need(shutil.disk_usage(STATE).free > sum((DBDIR/n).stat().st_size for n in DBS)*3+64*1024**2,'not enough disk for backups')
    b=Path(tempfile.mkdtemp(prefix=time.strftime('%Y%m%d-%H%M%S-')+old[:8]+'-',dir=STATE))
    for name in DBS:
        origin=DBDIR/name
        need(origin.is_file() and not origin.is_symlink(),'missing or unsafe database')
        with contextlib.closing(sqlite3.connect(origin.as_uri()+'?mode=ro',uri=True)) as src, contextlib.closing(sqlite3.connect(b/name)) as dst:
            src.backup(dst)
            need(dst.execute('pragma quick_check').fetchall()==[('ok',)],'backup integrity check failed')
    (b/'revisions').write_text(old+'\n'+new+'\n')
    return b

def digest(db):
    h=hashlib.sha256()
    with contextlib.closing(sqlite3.connect(db.as_uri()+'?mode=ro',uri=True)) as c:
        for line in c.iterdump():
            h.update(line.encode()); h.update(b'\0')
    return h.digest()

def healthy():
    def state():
        return svc('show',BOT,'-p','MainPID','-p','ActiveState','-p','SubState','-p','NRestarts').stdout
    first=state()
    need(b'ActiveState=active\n' in first and b'SubState=running\n' in first and not re.search(rb'^MainPID=0$',first,re.M),'bot not running')
    time.sleep(12)
    need(state()==first,'bot restarted or stopped during observation')

def deploy(target,preflight):
    clean()
    old=out('rev-parse','HEAD')
    need(SHA.fullmatch(old) and SHA.fullmatch(target),'invalid revisions')
    if target==old:
        print('unchanged',old[:12]); return
    need(git('merge-base','--is-ancestor',old,target,check=False).returncode==0,'non-fast-forward history')
    paths=[s.decode('ascii') for s in git('diff','--no-renames','--name-only','-z',old,target).stdout.split(b'\0') if s]
    classify(paths, approval(target))
    # Never overwrite ignored files or follow writable/symlinked ancestor directories.
    old_tree={name for name,_ in tree(old)}
    for name in paths:
        dest=SRC/name
        for parent in dest.parents:
            if parent==SRC: break
            if os.path.lexists(parent): root_path(parent)
        if os.path.lexists(dest):
            need(name in old_tree,'would overwrite untracked or ignored file')
            root_path(dest)
    stage(target)
    try: svc('start',CHECK,timeout=360)
    finally:
        if CAND.exists(): shutil.rmtree(CAND)
    print('tests passed',target[:12],flush=True)
    if preflight: return
    clean()
    need(out('rev-parse','HEAD')==old,'checkout moved during checks')
    need(svc('is-active',BOT,check=False).returncode==0,'bot not already active')
    need(svc('show',BOT,'-p','User','--value').stdout.strip() not in (b'',b'0',b'root'),'bot must run unprivileged')
    # A durable sentinel holds all future deploy attempts on crash. Never restore user databases automatically.
    pending=STATE/'hold'
    pending.write_text('deployment in progress '+old+' '+target+'\n')
    b=None; started=False
    try:
        svc('stop',BOT)
        b=backup(old,target)
        git('merge','--ff-only','--no-edit',target)
        need(out('rev-parse','HEAD')==target,'unexpected deployed revision')
        started=True
        svc('start',BOT)
        healthy()
    except BaseException:
        svc('stop',BOT,check=False)
        now=out('rev-parse','HEAD')
        if now==target:
            clean()
            git('reset','--keep',old)
        need(out('rev-parse','HEAD')==old,'manual code rollback required')
        if started and (not b or any(digest(DBDIR/n)!=digest(b/n) for n in DBS)):
            raise Hold('rollout failed after database writes: bot stopped, backups preserved, reconcile before starting') from None
        svc('start',BOT)
        raise
    pending.unlink()
    print('deployed',old[:12],target[:12],flush=True)
    # Keep seven successful/current predecessor backups. Never touch other state.
    backups=sorted([p for p in STATE.iterdir() if p.is_dir() and not p.is_symlink() and (p/'revisions').is_file() and re.fullmatch(r'\d{8}-\d{6}-[a-f0-9]{8}-[A-Za-z0-9_-]+',p.name)])
    for p in backups[:-7]: shutil.rmtree(p)

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--preflight',action='store_true',help='fetch, check scope and run isolated tests only')
    args=parser.parse_args()
    need(os.geteuid()==0,'installed service only')
    os.umask(0o077)
    for p in (SRC,SRC/'.git',SRC/'.git/config',STATE,CACHE,Path(KEY),Path(HOSTS),LOCK): root_path(p)
    need(not (STATE/'hold').exists(),'operator hold; inspect last deployment')
    with LOCK.open('r+b') as flock:
        try: fcntl.flock(flock.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError: print('busy, retry next tick'); return
        git('fetch','--no-tags','--no-recurse-submodules',REMOTE,'refs/heads/main')
        target=out('rev-parse','--verify','FETCH_HEAD^{commit}')
        deploy(target,args.preflight)

if __name__=='__main__':
    try: main()
    except (Hold,OSError,ValueError,subprocess.TimeoutExpired,sqlite3.Error) as e:
        print('STEALTHX autodeploy:',str(e) if isinstance(e,Hold) else type(e).__name__,file=sys.stderr)
        sys.exit(1)

#!/usr/bin/env python3
"""STEALTHX: source-only, non-force review-branch snapshots on a private VPS.

Install a reviewed, root-owned copy OUTSIDE the live checkout. No live Git config,
hooks, tests, imports, filters, index, credentials or checkouts are used.
"""
from __future__ import annotations

import argparse
import contextlib
import difflib
import fcntl
import json
import math
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
from collections import Counter

SOURCE = Path("/opt/stealthx-control")
STATE = Path("/var/lib/stealthx-autocommit")
KEY = Path("/root/stealthx-autocommit/git_key")
HOST_KEYS = Path("/root/stealthx-install/github_hosts")
REPO = "git@github.com:garginEG/stealthx-vpn-bot.git"
BRANCH = "vps-autocommit"
GIT = "/usr/bin/git"
MAX_FILE = 512 * 1024
MAX_TOTAL = 8 * 1024 * 1024
MAX_FILES = 180
_SHA = re.compile(r"[0-9a-f]{40}\Z")
_ROOT_FILES = frozenset({
    "README.md", "requirements.txt", "requirements-test.txt",
    "run_family.py", "check_family.py", ".gitignore", "ops/README.md",
})
_SOURCE_FILE = re.compile(r"(?:commercial|family)/[a-zA-Z_][a-zA-Z0-9_]{0,62}\.py\Z")
_TEST_FILE = re.compile(r"tests/test_[a-zA-Z0-9_]{1,60}\.py\Z")
_SENSITIVE_NAME = re.compile(r"(?:^|_)(?:passwords?|credentials?|tokens?|secrets?|privatekeys?|users_data|dumps?|backup|logs?|database|customer_data)(?:_|\.|$)", re.I)


class Refused(Exception):
    """Only fixed, non-sensitive operator status codes may appear in messages."""


def allowed(path: str) -> bool:
    # Config templates, reports, installed automation policy/code, arbitrary data and
    # non-source assets are deliberately outside unattended snapshot scope.
    return bool(path in _ROOT_FILES or (
        (_SOURCE_FILE.fullmatch(path) or _TEST_FILE.fullmatch(path))
        and not _SENSITIVE_NAME.search(path.rsplit("/", 1)[-1])
        and path != "tests/test_autocommit.py"
    ))


def _check_file(data: bytes):
    if len(data) > MAX_FILE:
        raise Refused("file-size")
    try:
        text = data.decode("utf-8")
    except UnicodeError:
        raise Refused("non-utf8") from None
    if any(ord(c) < 32 and c not in "\r\n\t" or ord(c) == 127 for c in text):
        raise Refused("binary-or-control")
    return text


_PATTERNS = [
    r"(?i)-----BEGIN [^-\r\n]{0,80}(?:PRIVATE|OPENSSH) KEY-----",
    r"(?i)\b(?:gh[pousr]_[a-z0-9]{16,}|github_pat_[a-z0-9_]{16,}|sk-[a-z0-9_-]{16,}|AKIA[A-Z0-9]{16})\b",
    r"\b[0-9]{5,15}:[A-Za-z0-9_-]{20,}\b",  # Bot token
    r"(?i)\b[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\b",
    r"(?i)\b[0-9a-f]{24,}\b",
    r"(?i)\b(?:ssh-(?:rsa|ed25519)|ecdsa-sha2-nistp\d+)\s+[A-Za-z0-9+/=]{20,}",
    r"(?i)\b(?:vless|vmess|trojan|ss|socks5|postgres(?:ql)?|mysql|redis|mongodb(?:\+srv)?|file)://[^\s'\"]+",
    r"(?i)\b(?:authorization|bearer)\s*[:=]?\s*[A-Za-z0-9_./+\-=]{12,}\b",
    r"""(?ix)(?:password|passwd|secret|token|api[_-]?key|private[_-]?key|key|auth|uuid|subscription[_-]?(?:url|link))['"]?\s*[:=]\s*(?:[rbufRBUF]{0,2})['"][^'"]{2,}['"]""",
    r"\b(?:\d{1,3}\.){3}\d{1,3}\b",
    r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}",
    r"(?<![A-Za-z0-9])\d{7,15}(?![A-Za-z0-9])",  # user IDs/real data are reviewed manually
]
_SUSPICIOUS = tuple(re.compile(p) for p in _PATTERNS)
_CHUNK = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z0-9_+/-]{25,}={0,2}(?![A-Za-z0-9_])")
_URL = re.compile(r"""(?i)https?://[^\s<>"'\x60{}\[\](),]+""")


def _literal_url_ok(url):
    # Literal links to test-only domains or the single public source repo are fine.
    from urllib.parse import urlsplit
    try:
        p = urlsplit(url)
        host = p.hostname or ""
        if p.username or p.password:
            return False
    except ValueError:
        return False
    if url.rstrip("/") == "https://github.com/garginEG/stealthx-vpn-bot":
        return True
    return (host in {"example", "invalid", "test", "example.com", "example.org", "example.net"}
            or host.endswith((".example", ".invalid", ".test")))


def scan(before: bytes | None, after: bytes):
    new = _check_file(after)
    old = _check_file(before) if before is not None else ""
    if old == new:
        return
    # The canonical baseline was reviewed manually. Scan additions/replacements,
    # including changes on a line containing a previous literal. No exception for
    # executable code/test fixtures: false positives require ordinary review.
    matcher = difflib.SequenceMatcher(None, old.splitlines(), new.splitlines(), autojunk=True)
    lines = new.splitlines()
    for tag, _, _, i, j in matcher.get_opcodes():
        if tag in {"equal", "delete"}:
            continue
        chunk = "\n".join(lines[i:j])
        if any(p.search(chunk) for p in _SUSPICIOUS):
            raise Refused("secret-or-personal-data")
        if any(not _literal_url_ok(url) for url in _URL.findall(chunk)):
            raise Refused("unreviewed-url")
        for value in _CHUNK.findall(chunk):
            frequencies = Counter(value)
            entropy = -sum(n/len(value)*math.log2(n/len(value)) for n in frequencies.values())
            kinds = sum(bool(re.search(p, value)) for p in (r"[A-Z]", r"[a-z]", r"[0-9]", r"[/+_-]"))
            if entropy >= 3.9 and kinds >= 3:
                raise Refused("encoded-or-random-data")


def _safe_owner(st, owner, *, directory=False):
    if (st.st_uid != owner or st.st_mode & 0o022 or
            not (stat.S_ISDIR(st.st_mode) if directory else stat.S_ISREG(st.st_mode))):
        raise Refused("unsafe-ownership-or-type")
    if not directory and st.st_nlink != 1:
        raise Refused("hardlink")


@contextlib.contextmanager
def _absolute_directory(path: Path):
    # Never follow symlinks in path components; prevent races while opening descendants.
    if not path.is_absolute():
        raise Refused("absolute-path-required")
    fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for component in path.parts[1:]:
            next_fd = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        yield fd
    finally:
        os.close(fd)


@contextlib.contextmanager
def _subdirectory(base_fd, parts, owner):
    fd = os.dup(base_fd)
    try:
        for component in parts:
            nxt = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = nxt
            _safe_owner(os.fstat(fd), owner, directory=True)
        yield fd
    finally:
        os.close(fd)


def _fingerprint(st):
    return st.st_dev, st.st_ino, st.st_mode, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _read(fd, path, owner, limit=MAX_FILE, *, missing=False):
    parts = path.split("/")
    try:
        with _subdirectory(fd, parts[:-1], owner) as directory:
            child = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            with os.fdopen(child, "rb") as f:
                st = os.fstat(f.fileno())
                _safe_owner(st, owner)
                if st.st_size > limit:
                    raise Refused("file-size")
                content = f.read(limit + 1)
                if len(content)>limit or _fingerprint(st)!=_fingerprint(os.fstat(f.fileno())):
                    raise Refused("source-changed-during-read")
                return content
    except FileNotFoundError:
        if missing:
            return None
        raise Refused("path-missing") from None
    except OSError:
        raise Refused("unsafe-file") from None


def source_head(fd, owner):
    head = _read(fd, ".git/HEAD", owner, 256)
    if head != b"ref: refs/heads/main\n":
        raise Refused("source-not-main")
    with _subdirectory(fd, [".git"], owner) as git:
        if set(os.listdir(git)) & {"MERGE_HEAD","CHERRY_PICK_HEAD","REVERT_HEAD","rebase-apply","rebase-merge","index.lock","HEAD.lock"}:
            raise Refused("git-in-progress")
    ref = _read(fd, ".git/refs/heads/main", owner, 128, missing=True)
    if ref is None:
        packed = _read(fd, ".git/packed-refs", owner, MAX_FILE, missing=True) or b""
        matches = [line.split(b" ")[0] for line in packed.splitlines() if line.endswith(b" refs/heads/main")]
        if len(matches) != 1:
            raise Refused("source-main-unknown")
        ref = matches[0]
    sha = ref.decode("ascii").strip()
    if not _SHA.fullmatch(sha):
        raise Refused("source-main-unknown")
    return sha


def read_source(fd, owner):
    files = set(_ROOT_FILES)
    for dirname in ("commercial","family","tests"):
        with _subdirectory(fd, [dirname], owner) as directory:
            for name in os.listdir(directory):
                path = dirname + "/" + name
                if allowed(path):
                    files.add(path)
    if len(files)>MAX_FILES:
        raise Refused("source-file-count")
    result = {}
    total = 0
    for path in sorted(files):
        value = _read(fd, path, owner, missing=True)
        if value is not None:
            _check_file(value)
            total += len(value)
            if total>MAX_TOTAL:
                raise Refused("source-total-size")
            result[path] = value
    return result


class Snapshot:
    def __init__(self, source: Path, state: Path, *, test_repo=None, owner=0):
        self.source = Path(source)
        self.state = Path(state)
        self.owner = owner
        self.repo = self.state / "repo.git"
        # Test-only explicit constructor injection. CLI has no remote/path arguments,
        # no environment overrides, and never enables file or helper transports.
        self.remote = REPO if test_repo is None else str(Path(test_repo).absolute())
        self.test_mode = test_repo is not None
        self.env = {
            "PATH": "/usr/bin:/bin", "HOME": str(self.state), "LANG": "C",
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_TERMINAL_PROMPT": "0", "GIT_SSH_VARIANT": "ssh",
            "GIT_AUTHOR_NAME": "STEALTHX VPS", "GIT_AUTHOR_EMAIL": "stealthx-autocommit@users.noreply.github.com",
            "GIT_COMMITTER_NAME": "STEALTHX VPS", "GIT_COMMITTER_EMAIL": "stealthx-autocommit@users.noreply.github.com",
        }
        if not self.test_mode:
            self.env["GIT_SSH_COMMAND"] = (
                f"/usr/bin/ssh -F /dev/null -i {KEY} -o IdentitiesOnly=yes "
                "-o BatchMode=yes -o PasswordAuthentication=no -o KbdInteractiveAuthentication=no "
                f"-o StrictHostKeyChecking=yes -o GlobalKnownHostsFile=/dev/null -o UserKnownHostsFile={HOST_KEYS} "
                "-o UpdateHostKeys=no -o ClearAllForwardings=yes -o ConnectTimeout=15"
            )

    def git(self, *args, data=None, allowed_codes=(0,), extra_env=None, init=False):
        command = [GIT, "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
                   "-c", "protocol.allow=never", "-c", "protocol.ssh.allow=always",
                   "-c", "protocol.file.allow=" + ("always" if self.test_mode else "never"),
                   "-c", "transfer.fsckObjects=true", "-c", "fetch.recurseSubmodules=false"]
        if not init:
            command.append("--git-dir=" + str(self.repo))
        response = subprocess.run(command + list(args), input=data, capture_output=True,
                                  cwd=self.state, env=self.env | (extra_env or {}), timeout=120)
        if response.returncode not in allowed_codes:
            raise Refused("git-operation-failed")
        # No raw git stdout/stderr is ever logged.
        return response

    def branch(self, ref):
        response = self.git("show-ref", "--hash", "--verify", ref, allowed_codes=(0,128,1))
        if response.returncode:
            return None
        value=response.stdout.decode("ascii").strip()
        if not _SHA.fullmatch(value):
            raise Refused("invalid-ref")
        return value

    def ancestor(self, a, b):
        return self.git("merge-base","--is-ancestor",a,b,allowed_codes=(0,1)).returncode==0

    def read_state(self, state_fd):
        data = _read(state_fd,"checkpoint.json",self.owner,2048,missing=True)
        if data is None:
            return {"last": None,"pending":None}
        obj=json.loads(data)
        if not isinstance(obj,dict) or set(obj)!={"last","pending"} or any(v is not None and (not isinstance(v,str) or not _SHA.fullmatch(v)) for v in obj.values()):
            raise Refused("checkpoint-invalid")
        return obj

    def save_state(self, last, pending):
        fd,name=tempfile.mkstemp(prefix=".checkpoint-",dir=self.state)
        try:
            with os.fdopen(fd,"wb") as file:
                file.write(json.dumps({"last":last,"pending":pending}).encode()); file.flush(); os.fsync(file.fileno())
            os.replace(name,self.state/"checkpoint.json")
            with _absolute_directory(self.state) as directory:
                os.fsync(directory)
        finally:
            with contextlib.suppress(FileNotFoundError): os.unlink(name)

    def tree(self,parent):
        result={}
        for row in self.git("ls-tree","-r","-z",parent).stdout.split(b"\0"):
            if not row:
                continue
            spec,path=row.split(b"\t",1)
            path=path.decode("utf-8")
            if allowed(path):
                mode, kind, oid=spec.decode("ascii").split()
                if mode not in {"100644","100755"} or kind!="blob" or not _SHA.fullmatch(oid):
                    raise Refused("remote-unsafe-source")
                result[path]=(mode,oid)
        return result

    def run(self, dry_run=False):
        with _absolute_directory(self.state) as state_fd:
            _safe_owner(os.fstat(state_fd),self.owner,directory=True)
            if os.fstat(state_fd).st_mode & 0o077:
                raise Refused("state-not-private")
            lock_fd=os.open("lock",os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600,dir_fd=state_fd)
            with os.fdopen(lock_fd,"rb") as lock:
                _safe_owner(os.fstat(lock.fileno()),self.owner)
                try:
                    fcntl.flock(lock.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
                except BlockingIOError:
                    return "busy"
                return self._locked(state_fd,dry_run)

    def _locked(self,state_fd,dry_run):
        if not self.repo.exists():
            self.git("init","--bare","--template=",str(self.repo),init=True)
        with _subdirectory(state_fd,["repo.git"],self.owner):
            pass
        remote_review = self.git("ls-remote", "--refs", self.remote, "refs/heads/"+BRANCH)
        refspecs = ["+refs/heads/main:refs/remotes/snapshot/main"]
        if remote_review.stdout.strip():
            refspecs.append("+refs/heads/"+BRANCH+":refs/remotes/snapshot/"+BRANCH)
        else:
            self.git("update-ref","-d","refs/remotes/snapshot/"+BRANCH)
        # '+' here updates disposable *local tracking refs*, never a remote ref.
        self.git("fetch","--no-tags","--no-auto-gc",self.remote,*refspecs)
        main=self.branch("refs/remotes/snapshot/main")
        review=self.branch("refs/remotes/snapshot/"+BRANCH)
        if not main:
            raise Refused("remote-main-missing")
        checkpoint=self.read_state(state_fd)
        last,pending=checkpoint["last"],checkpoint["pending"]
        if review is None or self.ancestor(review,main):
            if review is None and (last or pending):
                # If an outstanding branch disappears unexpectedly, do not resurrect it.
                base=last or pending
                if not self.ancestor(base,main):
                    raise Refused("review-branch-removed")
            parent=main
        elif review in {last,pending} and self.ancestor(main,review):
            parent=review
        else:
            raise Refused("review-branch-diverged-or-unmanaged")
        with _absolute_directory(self.source) as source_fd:
            _safe_owner(os.fstat(source_fd),self.owner,directory=True)
            if source_head(source_fd,self.owner)!=main:
                raise Refused("source-base-stale")
            files=read_source(source_fd,self.owner)
            # Baseline scope excludes the automation implementation and service units;
            # updating installed code is a separate reviewed root operation.
            baseline=self.tree(parent)
            changed={}
            for path,new in files.items():
                previous=baseline.get(path)
                old=self.git("cat-file","blob",previous[1]).stdout if previous else None
                if new!=old:
                    scan(old,new)
                    changed[path]=new
            for path in set(baseline)-set(files):
                changed[path]=None
            if read_source(source_fd,self.owner)!=files or source_head(source_fd,self.owner)!=main:
                raise Refused("source-changed-during-read")
        if not changed:
            if not dry_run:
                self.save_state(review,None)
            return "unchanged"
        if dry_run:
            return "would-publish"
        # Isolated temporary Git index; live index/HEAD untouched, no add/filters.
        with tempfile.TemporaryDirectory(prefix="stage-",dir=self.state) as staging:
            env={"GIT_INDEX_FILE":str(Path(staging)/"index")}
            self.git("read-tree",parent,extra_env=env)
            for path,body in sorted(changed.items()):
                if body is None:
                    self.git("update-index","-z","--index-info", data=("0 "+"0"*40+"\t"+path+"\0").encode(),extra_env=env)
                    continue
                oid=self.git("hash-object","-w","--stdin",data=body).stdout.decode("ascii").strip()
                if not _SHA.fullmatch(oid):
                    raise Refused("invalid-object")
                mode=baseline.get(path,("100644",None))[0]
                self.git("update-index","--add","--cacheinfo",f"{mode},{oid},{path}",extra_env=env)
            tree=self.git("write-tree",extra_env=env).stdout.decode("ascii").strip()
        if not _SHA.fullmatch(tree):
            raise Refused("invalid-tree")
        commit=self.git("commit-tree",tree,"-p",parent,"-m","STEALTHX: automatic VPS source snapshot").stdout.decode("ascii").strip()
        if not _SHA.fullmatch(commit):
            raise Refused("invalid-commit")
        # Durable pending marker BEFORE push handles interrupted/ambiguous delivery.
        self.save_state(review,commit)
        self.git("push","--porcelain","--no-verify",self.remote,commit+":refs/heads/"+BRANCH)
        self.save_state(commit,None)
        return "published-review-branch"


def main():
    parser=argparse.ArgumentParser(description="Publish only reviewed-scope STEALTHX source snapshots.")
    parser.add_argument("--dry-run",action="store_true",help="Fetch and validate; do not commit or push.")
    args=parser.parse_args()
    try:
        if os.geteuid()!=0:
            raise Refused("root-required")
        for p in (KEY,HOST_KEYS):
            with _absolute_directory(p.parent) as fd:
                parent=os.fstat(fd); _safe_owner(parent,0,directory=True)
                st=os.stat(p.name,dir_fd=fd,follow_symlinks=False); _safe_owner(st,0)
                if p == KEY and st.st_mode & 0o077:
                    raise Refused("key-not-private")
        os.umask(0o077)
        status=Snapshot(SOURCE,STATE).run(args.dry_run)
        print("STEALTHX autocommit: "+status)
    except Refused as exc:
        print("STEALTHX autocommit: refused ("+str(exc)+")",file=sys.stderr)
        return 2
    except Exception:
        print("STEALTHX autocommit: refused (operation-error)",file=sys.stderr)
        return 2
    return 0


if __name__=="__main__":
    raise SystemExit(main())

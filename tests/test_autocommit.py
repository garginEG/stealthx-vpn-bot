import os
from pathlib import Path
import subprocess

import pytest

from ops.autocommit import Refused, Snapshot, scan, allowed


def git(cwd,*args):
    return subprocess.check_output(["git","-C",str(cwd),*args],stderr=subprocess.DEVNULL).decode().strip()


@pytest.fixture
def repo(tmp_path):
    remote,live,state=(tmp_path/x for x in ("remote.git","live","state"))
    remote.mkdir(); live.mkdir(); state.mkdir(mode=0o700)
    git(remote,"init","--bare","--initial-branch=main")
    git(live,"init","--initial-branch=main")
    git(live,"config","user.name","Example")
    git(live,"config","user.email","example@example.invalid")
    for d in ("commercial","family","tests"):
        (live/d).mkdir()
        (live/d/("test_example.py" if d=="tests" else "example.py")).write_text("value = 1\n")
    (live/"README.md").write_text("Reviewed baseline\n")
    git(live,"add","."); git(live,"commit","-m","base")
    git(live,"remote","add","origin",str(remote))
    git(live,"push","-u","origin","main")
    return remote,live,state,Snapshot(live,state,test_repo=remote,owner=os.getuid())


def test_clean_snapshot_added_changed_deleted_and_no_index_changes(repo):
    remote,live,state,worker=repo
    assert worker.run()=="unchanged"
    assert git(remote,"branch","--list","vps-autocommit")==""
    main=git(remote,"rev-parse","main")
    (live/".env").write_text("REAL_CREDENTIAL_DO_NOT_COPY")
    (live/"commercial"/"scratch.db").write_bytes(b"private-client-data")
    (live/"commercial"/"example.py").write_text("value = 2\n")
    git(live,"add","commercial/example.py")
    old_index=(live/".git/index").read_bytes()
    (live/"family"/"example.py").unlink()
    (live/"family"/"new_feature.py").write_text("value = 3\n")
    assert worker.run(dry_run=True)=="would-publish"
    assert worker.run()=="published-review-branch"
    assert old_index==(live/".git/index").read_bytes()
    assert git(remote,"rev-parse","main")==main
    assert git(live,"rev-parse","HEAD")==main
    assert git(remote,"show","vps-autocommit:commercial/example.py")=="value = 2"
    assert git(remote,"show","vps-autocommit:family/new_feature.py")=="value = 3"
    paths=git(remote,"ls-tree","-r","--name-only","vps-autocommit").splitlines()
    assert "family/example.py" not in paths
    assert not set(paths)&{".env","commercial/scratch.db"}
    tip=git(remote,"rev-parse","vps-autocommit")
    assert worker.run()=="unchanged"
    assert git(remote,"rev-parse","vps-autocommit")==tip
    (live/"commercial"/"example.py").write_text("value = 4\n")
    assert worker.run()=="published-review-branch"
    assert git(remote,"rev-parse","vps-autocommit^")==tip


@pytest.mark.parametrize("data",[
    b"token='secretValue'\n",
    b"secret = 'abcdefghijklmnopqrstuvwxyz'\n",
    b"url = 'https://private.vpn.site/subscriber-path'\n",
    b"link='vless://fake@node.example'\n",
    b"uid=12345678\n",
    b"blob=\x00\x01\n",
    b"uuid='01234567-0123-0123-0123-0123456789ab'\n",
])
def test_no_publish_if_suspicious(repo,data):
    remote,live,state,worker=repo
    (live/"commercial"/"example.py").write_bytes(data)
    with pytest.raises(Refused):
        worker.run()
    assert git(remote,"branch","--list","vps-autocommit")==""


def test_reject_symlink_and_hardlink(repo):
    remote,live,state,worker=repo
    (live/".env").write_text("secret")
    path=live/"commercial"/"example.py"
    path.unlink(); path.symlink_to(live/".env")
    with pytest.raises(Refused):
        worker.run()
    path.unlink(); os.link(live/".env",path)
    with pytest.raises(Refused):
        worker.run()


def test_do_not_execute_live_git_config_or_hooks(repo):
    remote,live,state,worker=repo
    marker=live/"unexpected"
    (live/".git"/"hooks"/"pre-commit").write_text("#!/bin/sh\ntouch "+str(marker)+"\n")
    (live/".git"/"hooks"/"pre-commit").chmod(0o755)
    git(live,"config","filter.evil.clean","touch "+str(marker))
    (live/".gitattributes").write_text("*.py filter=evil\n")
    (live/"commercial"/"example.py").write_text("value = 2\n")
    assert worker.run()=="published-review-branch"
    assert not marker.exists()


def test_divergence_and_stale_main_fail_closed(repo):
    remote,live,state,worker=repo
    (live/"commercial"/"example.py").write_text("value = 2\n")
    assert worker.run()=="published-review-branch"
    tip=git(remote,"rev-parse","vps-autocommit")
    # Another operator force-updated a separate branch; the automation itself
    # never force pushes, adopts the external tip, or overwrites it.
    git(live,"checkout","-b","other")
    git(live,"add","commercial/example.py"); git(live,"commit","-m","different")
    git(live,"push","--force","origin","HEAD:refs/heads/vps-autocommit")
    changed=git(remote,"rev-parse","vps-autocommit"); assert tip!=changed
    git(live,"checkout","main")
    with pytest.raises(Refused,match="diverged-or-unmanaged"):
        worker.run()
    assert git(remote,"rev-parse","vps-autocommit")==changed
    git(live,"push","origin","other:main")
    with pytest.raises(Refused,match="source-base-stale"):
        worker.run()


def test_new_main_after_review_is_accepted(repo):
    remote,live,state,worker=repo
    (live/"commercial"/"example.py").write_text("value = 2\n")
    assert worker.run()=="published-review-branch"
    git(live,"fetch","origin")
    git(live,"reset","--hard","origin/vps-autocommit")
    git(live,"push","origin","main")
    assert worker.run()=="unchanged"
    (live/"commercial"/"example.py").write_text("value = 3\n")
    assert worker.run()=="published-review-branch"
    assert git(remote,"show","vps-autocommit:commercial/example.py")=="value = 3"


def test_exclude_runtime_and_policy_files():
    for path in (".env.family",".env.family.example","family/credentials.py","tests/test_autocommit.py","ops/autocommit.py","ops/stealthx-autocommit.service","reports/TESTS.txt","family/users.sqlite3","commercial/nested/control.py","requirements.lock"):
        assert not allowed(path)
    for path in ("README.md","commercial/client.py","family/gateway.py","tests/test_example.py","ops/README.md"):
        assert allowed(path)
    scan(b"ignored literal = 'https://internal.example.com'\n",b"ignored literal = 'https://internal.example.com'\nfix = 1\n")

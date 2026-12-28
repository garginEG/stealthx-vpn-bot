# STEALTHX: GitHub main → control VPS
Poll ~5 min (+ up to 25s timer jitter/slack, tests add time). Source only.
Same exclusive flock as the outbound vps-autocommit snapshotter; no change
to snapshot branch, Telegram token, gateway, proxy panels, subscribers, or billing.
Requires Linux systemd, git/OpenSSH, SQLite via stdlib, a clean root-owned
/opt/stealthx-control checkout on branch main with existing dependencies/test
runner in .venv, and the existing, repo-scoped READ-ONLY SSH deploy key.
Never install an unattended pull as a cron line executing root-owned checkout code.
Trusted installed runner and check service are NEVER updated from a fetched commit.

Automatic scope: commercial/{admin,admin_extras,client,client_extras}.py,
tests/test_*.py, docs/*.md, reports/*.md and README.md. For other flat commercial
modules, .gitignore and the inert .env.commercial.example only, configure an exact SHA only after code and policy review using the
root-only /var/lib/stealthx-autodeploy/approved-sha (one full SHA, no arguments).
Approved SHA still cannot update dependencies, family/gateway, environment
settings or arbitrary service files. Release tooling under ops is inert and may
travel as files with an approved SHA; it must be reviewed/installed separately.
Changes to the four UI modules ARE executable bot code, so restrict main write
access to trusted people; path checks/tests are not a semantic sandbox for the
production bot. Don't approve unsigned/unreviewed risky grants/payment changes.
Only run tests of commits authorized for review. Unapproved changes stay in
GitHub with running bot untouched; do not broaden the scope just to pass a gate.

Install reviewed files as root. On the VPS fetch the exact scoped release branch via the existing read-only key, verify the full expected commit SHA, then extract ops/autodeploy.py, the three units and ops/AUTODEPLOY.md from that SHA into a clean root-only staging directory with git archive. Never install from arbitrary HEAD. From the staging directory:

    install -d -m 755 /usr/local/lib/stealthx-autodeploy /var/cache/stealthx-autodeploy
    install -d -m 700 /var/lib/stealthx-autodeploy
    install -m 644 ops/autodeploy.py /usr/local/lib/stealthx-autodeploy/
    install -m 644 ops/stealthx-autodeploy*.service ops/stealthx-autodeploy.timer /etc/systemd/system/
    systemctl daemon-reload
    /usr/bin/python3 -I -B /usr/local/lib/stealthx-autodeploy/autodeploy.py --preflight
    systemctl start stealthx-autodeploy.service
    systemctl enable --now stealthx-autodeploy.timer

Check `systemctl status stealthx-autodeploy.timer stealthx-autodeploy.service` and
`journalctl -u stealthx-autodeploy.service -n 12`. Final status messages are
'unchanged', 'deployed OLD NEW', 'busy', or sanitized reason. Snapshot branch
is never deployed. A dirty checkout, a diverging history or an unsupported diff
is retained, never reset or stashed. If no updates, preflight is a no-op, not
evidence that test isolation has run. To validate isolation before first use,
stage reviewed candidate and start the check service. Tests run as DynamicUser without host network or production secrets and
databases. The installed venv and other non-sensitive source files are read-only.

On deploy the bot alone stops, the two DBs are backed up using SQLite backup()
and checked, then code fast-forwards and bot starts. Health samples check same
running PID/restarts 12 seconds apart, not real Telegram interactions. Last
seven deployment backups (pair + revisions) are kept root-only. Failed updates
set /var/lib/stealthx-autodeploy/hold. Old code is restored via git reset --keep
only when clean. If failed startup made no logical DB changes, old bot restarts;
otherwise it stays stopped for manual data reconciliation. Backups are never
automatically restored over real user writes. For recovery: suspend timer, check
Git revisions/services, keep both failed current DBs including WAL/SHM, compare
with the recorded pair and reconcile. Remove hold only after verified recovery.
Never reset --hard or git clean, and do not manually copy DB files while live.

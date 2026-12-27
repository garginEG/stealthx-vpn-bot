"""Offline end-to-end issuance: Telegram service + actual provider contract, synthetic panels only."""
import asyncio
import pytest
from family.bot import Access, Settings
from family.provider import FamilyProvider, PanelConfig
from family.runtime import build_provider
from test_family_provider import Panels


def test_two_members_restart_revoke_and_regrant(tmp_path):
    async def case():
        panels = Panels()
        p = FamilyProvider(
            PanelConfig('https://ru-gateway.test.invalid/gateway','ru-test-gateway-secret',(1,2)),
            PanelConfig('https://pl-gateway.test.invalid/gateway','pl-test-gateway-secret',(3,)),
            subscription_url_template='https://subscription.test.invalid/family/{sub_id}',
            subscription_hosts=('subscription.test.invalid',), pl_node_hosts=('pl.test.invalid',),
            identity_secret='synthetic-integration-key-not-for-production')
        p._http = panels.http
        cfg = Settings(frozenset({101}),frozenset({202,303}),tmp_path/'family.sqlite3')
        a = Access(cfg,p)
        try:
            assert await a.grant(101,202) == 'issued'
            assert await a.grant(101,303) == 'issued'
            first, second = a.own_link(202), a.own_link(303)
            assert first != second
            ref = a._row(202)['ref']
            ref2 = a._row(303)['ref']
            assert all(panels.rows[role][p._identity(role,ref)['email']]['client']['enable'] for role in ('ru','pl'))
        finally:
            a.close()
        a=Access(cfg,p)
        try:
            assert a.own_link(202)==first and a.own_link(303)==second
            assert await a.grant(101,202)=='existing'
            assert await a.revoke(101,202)=='revoked'
            assert a.own_link(202) is None and a.own_link(303)==second
            for role in ('ru','pl'):
                assert not panels.rows[role][p._identity(role,ref)['email']]['client']['enable']
                assert panels.rows[role][p._identity(role,ref2)['email']]['client']['enable']
            await a.grant(101,202)
            assert first != a.own_link(202)
        finally:
            a.close(); await p.close()
    asyncio.run(case())


def test_live_default_and_native_admin_rejected(monkeypatch):
    monkeypatch.delenv('FAMILY_LIVE',raising=False)
    with pytest.raises(ValueError,match='disabled'):
        build_provider()
    monkeypatch.setenv('FAMILY_LIVE','1')
    monkeypatch.setenv('FAMILY_API_MODE','native_admin')
    with pytest.raises(ValueError,match='restricted_gateway'):
        build_provider()

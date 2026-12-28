"""Explicit, fail-closed configuration. No implicit legacy .env or real defaults."""
from __future__ import annotations

import os
from family.provider import FamilyProvider, PanelConfig


def required(name: str) -> str:
    val = os.environ.get(name, '').strip()
    if not val or val.startswith('<') or 'REPLACE_ME' in val:
        raise ValueError(f'Missing configuration: {name}')
    return val


def csv(name: str) -> tuple[str, ...]:
    values = tuple(x.strip() for x in required(name).split(',') if x.strip())
    if not values or len(set(values)) != len(values):
        raise ValueError(f'Invalid configuration: {name}')
    return values


def ids(name: str, expected: int) -> tuple[int, ...]:
    try:
        values = tuple(int(v) for v in csv(name))
    except ValueError:
        raise ValueError(f'Invalid configuration: {name}') from None
    if len(values) != expected or any(n <= 0 for n in values) or len(set(values)) != expected:
        raise ValueError(f'Invalid configuration: {name}')
    return values


def build_provider() -> FamilyProvider:
    if os.environ.get('FAMILY_LIVE') != '1':
        raise ValueError('Live access is disabled; set FAMILY_LIVE=1 only after setup checks')
    mode = required('FAMILY_API_MODE')
    if mode != 'restricted_gateway':
        raise ValueError('FAMILY_API_MODE must be restricted_gateway; do not put a native administrator token in the bot')
    ru = PanelConfig(base_url=required('FAMILY_RU_PANEL_URL'), token=required('FAMILY_RU_API_TOKEN'),
                     inbound_ids=ids('FAMILY_RU_INBOUND_IDS', 2))
    pl = PanelConfig(base_url=required('FAMILY_PL_PANEL_URL'), token=required('FAMILY_PL_API_TOKEN'),
                     inbound_ids=ids('FAMILY_PL_INBOUND_IDS', 1))
    return FamilyProvider(ru, pl,
        subscription_url_template=required('FAMILY_RU_SUB_TEMPLATE'),
        subscription_hosts=csv('FAMILY_RU_SUB_HOSTS'),
        pl_node_hosts=csv('FAMILY_PL_NODE_HOSTS'),
        identity_secret=required('FAMILY_IDENTITY_SECRET'),
        ru_extra_id=int(os.environ['FAMILY_RU_EXTRA_INBOUND_ID']) if os.environ.get('FAMILY_RU_EXTRA_INBOUND_ID') else None)

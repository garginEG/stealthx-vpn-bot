# STEALTHX V7 — stability and subscription journeys

- Corrected administrator authorization in tariffs, promotions, trial settings, analytics and giveaways: an obsolete/unavailable personal VPN account no longer disables administrative features, but blocked/non-admin accounts remain excluded.
- Replaced fragile tariff and promo creation with step-by-step validation and explicit confirmation. Tariffs are drafts until published.
- Added direct administrator "Добавить дни подписки" flow with user lookup and before/after expiry preview. Existing time is preserved, expired accounts restart from confirmation. Gateway max duration is unchanged.
- Auto-activation of trial for eligible explicitly allowed accounts, once per user before first subscription. The persisted trial intent is idempotent and can reconcile after restart. A failed operation does not disclose a URL. Outside the allowed list users may submit manual requests; public registration is not permission to issue. Revoking the allowlist cancels pending or revokes completed family-scoped trial access.
- Referral remains +7 days to inviter after the invitee's first verified positive-price paid order. Trial, transfer and free grant do not qualify. Copy invitation link added.
- Default trial is 3 days; existing frozen terms and administrator setting retained. No payment or public issuance setting changed.
- No provider changes, new credentials, subscription data or user logs are included.

Validation: 153 tests and 19 subtests passed locally using synthetic Telegram update/transport and test gateway, including full pricing wizard, trials, role isolation, extension and referral journeys. Independent reviewer ran 14 focused tests on final changes and found no remaining critical issue; live end-user UI and actual provisioning still require separate testing.

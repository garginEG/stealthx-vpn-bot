# Additional client profile

The bot's personal subscriptions support one optional extra RU inbound, while retaining the two existing RU inbounds and the one PL link. New grants (including trials) use the configured exact profile set. Existing active commercial grants are synchronized by the normal reconciler; no new subscription URL, identity, quota, or expiry is issued. Disabled/revoked accounts are not reactivated. Manual panel clients are not adopted by the gateway. STEALTHX WHITE LIST is an experimental profile; availability on a customer's mobile network is not guaranteed.

## Operator rollout

Set `GW_RU_EXTRA_INBOUND_ID` in the gateway and `FAMILY_RU_EXTRA_INBOUND_ID` in the bot to the same verified, distinct RU inbound. Keep the existing base IDs and identity secret. Both services must be updated together. The migration preserves an explicit per-owned-identity membership and a durable pending marker on the gateway; synchronization is idempotent and only confirms when the original personal subscription serves exactly the expected connections. All live secret env files and SQLite ledgers stay off Git.

Before a release, pause deployment jobs, test the exact reviewed revision in isolation, and back up the two bot databases, ownership ledger, and private env files. Restart the gateway first, then the bot. Verify active grant synchronization and profile counts without exposing credentials. Once membership expansion has started, do not roll back gateway code/env/ledger independently or restore databases over live writes. Keep the new gateway running and reconcile the existing records first. The additional profile does not modify the existing three routing rules or public payment configuration.

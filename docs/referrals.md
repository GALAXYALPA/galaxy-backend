# Referral and Earn operations

## Deployment gates

Apply Alembic revision `c72fb8a9e431` after `af186ab46020`. Keep `REFERRALS_MONETARY_ENABLED=false` during deployment and reconciliation. Preview and the existing hosted safety mode reject configuration that enables monetary referral processing. Live activation requires a separate operational review of hosting controls, settlement evidence, budget authorisation, funding and recovery procedures. Configure `REFERRALS_WEBSITE_ORIGIN` with the approved HTTPS customer site origin. With no configured origin the API returns a code without a share link.

Set campaign dates and provide the approved budget evidence reference before publishing a first-purchase bonus. Reuse that same opaque reference on amendments so the budget usage carries across rule versions. Record independent campaign approval and reconciliation in the operating records before enabling payouts. The API restricts changes to super administrators and writes an administrative audit event. Approved budgets do not override treasury funding checks.

Run the existing `scripts.run_reconciliation` scheduled job. It processes referral events in bounded batches and is safe to restart. Monitor pending rewards and recovery records. The runtime switch also pauses existing accruals, maturation, reversals and transfers. Resume only after reconciliation. Pending reversals already recorded by the authoritative utility reversal workflow block customer referral transfers until reviewed.

## Accounting

- A settled utility purchase records one durable reward event using the campaign version present at settlement. The production hook accepts the normal BigiSub transport and excludes the demo and injected mock transports.
- Pending awards are tracked by customer and qualifying purchase. Recurring awards are rounded down to kobo, capped at 30% of positive realized utility margin, and constrained by campaign and customer limits. A promotional award uses its separate approved budget.
- Maturation debits company expense and credits referral payable. At the same time it moves funds from company treasury to the referral reserve.
- Transfer clears referral payable and credits the existing NGN customer liability. It moves backing from referral reserve to restricted funds and posts no duplicate expense. The customer authorizes it with the transaction PIN and independent NGN eligibility.
- When a utility sale reverses, the worker cancels pending earnings or releases recoverable payable amounts through a compensating journal. If funds have already been transferred and there is a shortfall, a recovery record blocks future referral transfers. The NGN wallet is not silently debited. Finance staff must reconcile recovery cases separately.
- The existing general ledger remains the source of truth. Reported profit is based on expenses and processing costs actually booked in the ledger.

## Customer and operator workflow

`/account/register?ref=CODE` validates and prepopulates an optional referral code. On Android the page can open an installed app via `alpagalaxy://referral?ref=CODE`. Android sharing uses the native share sheet. Installed-app HTTPS association and deferred linking across installation are outside the implemented flow.

Customer API routes under `/api/v1/referrals`: `me`, `code`, `statistics`, `wallet`, `rules`, `commissions`, `invited-users`, `transactions`, `validate-code`, and `transfer-to-wallet`. The history routes accept offset and limit. Transfer requires an idempotency header. Customer invitation lists omit contact and identity details.

Administrators can access `/api/v1/admin/referrals`, `/api/v1/admin/referrals/rules` and `/api/v1/admin/referrals/codes/{id}` using existing super-admin access. The report includes date filters, bounded CSV export, campaign results, and review signals for unusually high invitation volume. Shared IPs and devices are not grounds for automatic rejection.

## Source map

- FastAPI: `app/api/v1/routes/referrals.py`, `app/schemas/referrals.py`, `app/services/referrals.py`, `app/api/v1/routes/auth.py`, `app/schemas/auth.py`, `app/bigisub/purchases.py`, `app/bigisub/transport.py`, `app/api/v1/routes/accounting_workflows.py`, `app/services/finance.py`, `app/core/config.py`, `app/core/deployment.py`, `app/core/rate_limits.py`, `app/main.py`, and `scripts/run_reconciliation.py`.
- PostgreSQL: `alembic/versions/c72fb8a9e431_referrals.py`. Tests in `tests/test_phase2.py`.
- Flutter: `lib/features/referrals/referral_screen.dart`, `lib/features/auth/models/register_request.dart`, `lib/features/auth/providers/auth_provider.dart`, `lib/features/auth/screens/register_screen.dart`, `lib/features/home/screens/home_screen.dart`, `lib/main.dart`, Android manifest and MainActivity, and `test/referral_screen_test.dart`.
- Next.js: customer `app/account/register/page.tsx`, `app/app/referrals/page.tsx`, admin `app/referrals/page.tsx`, `components/customer-layout.tsx`, and `components/layout.tsx`.

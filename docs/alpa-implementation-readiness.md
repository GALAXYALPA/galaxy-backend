# ALPA GALAXY implementation and production readiness




## Milestone 6 security and Railway preparation

| Control | Local result |
| --- | --- |
| Authentication | Customer and administrator login issue expiring JWTs with a server-side session ID and realm. Hosted mode rejects older tokens without a session ID. Local legacy token compatibility remains for development fixtures. |
| Revocation | Owner-scoped session listing, individual revocation, all-device revocation and current-device logout. Password, contact, active status and role changes revoke persisted sessions. Password reset serializes on the account and consumes outstanding tokens. |
| Rate limiting | Atomic PostgreSQL one-minute counters use database time, an HMAC of the connected peer and a bounded route scope. The API returns `429` and `Retry-After`. Railway launch disables proxy-header interpretation. A shared proxy or NAT can share one quota, so validate deployed topology and thresholds before traffic. |
| Financial and webhook safety | Existing reservations, ledger constraints, approval gates and provider reconciliation are preserved by regression tests. Deployment preparation keeps financial creation and accounting posting disabled. Existing provider contracts and merchant restrictions remain in force. |
| Notifications | The durable inbox, ownership filters and deduplication remain covered by PostgreSQL regression. |
| Operations | Railway API and cron templates require explicit hosted configuration. The cron uses an advisory lock, reports aggregate pending counts and can optionally run bounded ChangeNOW status reads. It submits no orders. |

| Customer requirement | Closure |
| --- | --- |
| Verified email changes | Existing SMTP integration sends a single-use 15-minute code to the new address after password reauthentication. Confirmation is owner-scoped, changes the address, and revokes sessions. Website profile and Flutter Security screens are connected. |
| Verified phone change | Blocked by the absence of an approved phone verification delivery mechanism. |
| Sessions | Server-side customer and admin endpoints, website all-device logout and server-backed logout in both clients. Dedicated session inventory screens and refresh rotation remain open. |
| History and estimates | Flutter has UTC date range filtering. Full pending provider-history projection and dashboard market estimates remain open. |

### API and implementation

- `GET/DELETE /api/v1/auth/sessions` and `GET/DELETE /api/v1/admin/sessions` list or revoke the caller's own sessions. `DELETE /sessions/{id}` revokes one from the same realm. `POST /api/v1/auth/logout` and `POST /api/v1/admin/logout` revoke the current session. A remote session remains valid until expiration if a local client cannot reach the server to revoke it.
- `POST /api/v1/auth/email-change/request` takes the new email and current password. `POST /api/v1/auth/email-change/confirm` takes the emailed code. Successful confirmation requires a new login.
- Migration `cdbe831b2506` follows `b6c2a703da15`. It adds session, contact challenge and rate-counter tables and account security triggers. Prior financial records are unaffected.
- Backend files. `app/auth/{admin,dependencies,password_reset,security,sessions}.py`, `app/api/v1/routes/{admin,auth,contact,login,sessions}.py`, `app/core/{config,deployment,rate_limits}.py`, `app/database/database.py`, `app/services/email_service.py`, `app/main.py`, `.env.example`, `railway.json`, `railway.worker.json`, `scripts/run_reconciliation.py`, the migration and `tests/test_phase2.py`.
- Website files. `components/{customer-layout,layout}.tsx`, `app/app/profile/page.tsx`. Flutter files. `lib/features/auth/providers/auth_provider.dart` and `lib/features/auth/screens/{email_change,notifications,security}_screen.dart`.

### Local startup and Railway preparation

1. Backend. Create a separate loopback PostgreSQL database and configure `DATABASE_URL` and a random `SECRET_KEY` in local environment variables. Keep initiation flags off. Install `requirements.txt`, run `python -m alembic upgrade head`, then `uvicorn app.main:app --host 127.0.0.1 --port 8000`. Use `/ready` for schema readiness.
2. Website. In the existing admin-panel directory run `npm ci` and `npm run dev`, with `NEXT_PUBLIC_API_URL=http://localhost:8000/api/v1`. Keep merchant initiation off.
3. Flutter. In the existing mobile directory run `flutter pub get` and `flutter run --dart-define=API_BASE_URL=http://10.0.2.2:8000` for an Android emulator. Use the appropriate local host address for the selected device. [Android emulator networking](https://developer.android.com/studio/run/emulator-networking)
4. Railway. Create distinct staging and production database and secret scopes only after approval. Set `ALPA_HOSTED_SECURITY=true`, configure specific HTTPS CORS origins, and keep live initiation and posting off. Configure Railway-injected `PORT` and `/ready`. Run migrations in a single authorised pre-deployment step using a migration role. Start with one API process and a separate cron service referencing `railway.worker.json`. Measure connection budget for each replica and cron process. [Railway health checks](https://docs.railway.com/guides/healthchecks) [Railway cron](https://docs.railway.com/cron-jobs)
5. Recovery. Schedule encrypted daily backups and pre-migration snapshots with restricted access. Agree retention, RPO and RTO before activation, and rehearse restores to an empty isolated database. Verify archive digest, migration head, journal balances, transaction-to-wallet reconciliation, and audit history. Roll back application code only if schema-compatible. Never downgrade across recorded financial migrations or restore over a live database as a routine rollback.
6. Provisioning. An authorised operator can run `python -m scripts.create_admin` from a private terminal against a reviewed target with secrets injected. Use distinct named administrators and strong generated passwords, retain the approval evidence, and restrict script execution to trusted operators. No administrator can change their role through a public API. Routine delegated role provisioning remains open.
7. Monitoring. Use `/ready` for database and schema checks and the cron exit status and aggregate counts for failure and queue-age monitoring. Railway deploy checks do not provide continuous monitoring. Alert delivery, discrepancy schedules and independent runtime alarms remain to be configured and verified.

### Verification and production blockers

- Full backend regression passed with 57 tests on a disposable PostgreSQL 18 database. Coverage includes realm and ownership checks, individual logout, email delivery mocked through the existing SMTP integration, contact code replay, and distributed counters that ignore arbitrary forwarded headers.
- A custom-format disposable backup was hashed, listed, and restored to a separate empty database. Source and restore matched migration head `cdbe831b2506`, 18 journals, 57 audit records, 292 notifications, 56 wallets, and digest checks for wallet balances, journal lines and audit identifiers. There were zero unbalanced journals. This establishes restore consistency for the fixture. It does not establish production wallet reconciliation or recoverability.
- The cron completed twice on the restored fixture and produced the same pending counts. A held advisory lock suppressed overlapping work and a later invocation succeeded after release. Synthetic hosted validation rejected debug, short signing secrets, wildcard CORS, a non-PostgreSQL URL and live payment activation. Paystack, historical Monnify, BytID and BigiSub scheduled reconciliation and automated discrepancy alert delivery remain incomplete. The existing on-demand operations remain subject to provider controls.
- Flutter analysis was clean and all 43 tests passed. Next.js lint has zero warnings, and type checking and the production build passed. Production dependency audit reported one critical Next.js finding and one high PostCSS finding. The registry recommends a major Next.js upgrade to remediate both. Next.js 14 is outside normal support. The remediation and restored production dependency audit are required before launch. [Next.js support policy](https://nextjs.org/support-policy)
- No production service, database, payout, or provider test payment was created. A broader dependency audit, hosted monitoring, webhook rollout checks and runtime production reconciliation remain pending.

### Merchant activation register

| Capability | Required evidence and authority | Activation control and status |
| --- | --- | --- |
| Paystack merchant, deposits, virtual accounts and withdrawals | Paystack approval, bank settlement evidence and finance/compliance sign-off | Paystack merchant, live, virtual-account and withdrawal flags stay off. |
| BytID | Approved project, exact HTTPS verification origin, webhook secret and compliance sign-off | Existing live KYC and webhook settings require staged verification. |
| BigiSub service entitlements and uncertain recovery | Product/account entitlements and restoration evidence from BigiSub, independently approved by finance | Purchase flag and verified service list remain disabled or empty. Voucher encryption key is required before supported activation. |
| ChangeNOW standard, fixed and network validation | Merchant activation, fixed-rate permission and support evidence per network, approved by compliance | Live exchange and optional readback flags default off. |
| Crypto commissions | Provider commission statements, payout ownership and independently reconciled settlement | No treasury recognition or NGN credits. |
| Historical evidence, opening balances and company settlement | Authenticated statements, complete coverage and independent accounting approval | Financial posting stays off in hosted preparation. |
| External company payouts | Verified payout capability, bank authorisation and independent financial approval | Disabled. |
| Regulatory and compliance requirements | Formal legal and compliance review for the applicable jurisdictions, provider terms and AML procedures | Release gate. No local approval substitutes for external evidence. |

The tracked `._.env` blob was checked by file signature without printing its content. It has an AppleDouble header and none of the tested credential assignment markers. This is not a repository-history secret scan. Rotate any credential known to have been exposed, including API, database, SMTP, signing and webhook secrets. Preserve previously issued voucher decryption keys until a tested rotation procedure exists.

## Milestone 5 customer applications and notifications

| Area | Local delivery |
| --- | --- |
| Dashboard | Website reads available and held NGN from the funding-balance API and adds visibility controls, refresh, verification status, unread count and announcement previews. Flutter retains its wallet and verification dashboard and has a backend-driven notification badge. |
| Authentication, profile and KYC | Existing registration, automatic NGN wallet, authentication, hosted BytID and PIN controls are retained. Website profile can set or change a PIN through the existing endpoint. Account recovery continues through the existing password-reset flow. |
| Paystack and BigiSub | Existing customer flows and merchant restrictions remain. Web can copy a returned Paystack account number. Utility voucher secrets stay behind existing owner and PIN checks. |
| ChangeNOW | Standard and fixed creation require a signed reviewed quote. A standard reprice that differs from the reviewed receipt estimate requires a fresh confirmation. Website and Flutter display documented catalogue icons when the returned URL is an HTTPS ChangeNOW-hosted image. |
| Notifications | Durable inbox on both clients, category filtering, unread counts, pagination, individual and bulk read actions, announcement preferences and owner-scoped receipt links. |
| Announcements | Super admins can create plain-text drafts and publish to all active customers or active customers with current approved BytID. Publishing records an audit event and snapshots the recipients. Expiration is enforced at inbox read time. |
| History and receipts | Shared endpoint combines wallet ledger, utility and crypto records. Web supports search, status and UTC date filters. Flutter supports search, status and pagination. Owner-scoped wallet, utility and exchange receipts remain the source of details. |

### Notification architecture

Migration `b6c2a703da15` follows `aa49a360b310` and adds an inbox, announcement preferences, announcement drafts and PostgreSQL domain-transition triggers. The inbox acts as a durable destination for in-app delivery. It is written in the same database transaction as its source event. A unique owner and event key deduplicates repeated state confirmations. Server restarts and client read failures leave the committed inbox intact. No network delivery call runs inside a financial transaction. Customer locks still serialize PIN and KYC changes while allowing foreign-key checks for concurrent notification entries.

The trigger writes controlled status text and reference IDs. Provider payloads, verification links, identity documents, passwords, PINs, bank credentials and voucher secrets are excluded. Customers can hide announcements. Financial and security notices remain visible. Published announcements are copies for recipients active at publication time. Push delivery is unavailable until an approved delivery mechanism exists.

### API contracts and modified files

- `GET /api/v1/notifications` accepts optional `category`, `before` and `limit`, and returns `items`, `next_before` and total `unread_count`. `POST /notifications/{id}/read` and `POST /notifications/read-all` update only the authenticated inbox.
- `GET/PUT /api/v1/notification-preferences` manages the `announcements` flag. `GET/POST /api/v1/admin/announcements` lists or creates drafts. `POST /api/v1/admin/announcements/{id}/publish` publishes once.
- `GET /api/v1/customer/history` accepts `search`, `status`, `start`, `end`, `offset` and `limit`. Dates use UTC and the end is exclusive. `GET /api/v1/customer/wallet-receipts/{id}` is owner-scoped.
- Backend changes include `app/api/v1/routes/{notifications,customer_history}.py`, `app/main.py`, `app/bytid.py`, `app/changenow/{intents,service}.py`, the notification migration and `tests/test_phase2.py`.
- Next.js changes include the customer dashboard, layout, profile, wallet, notification inbox, history and receipt routes, ChangeNOW asset display and the existing admin finance navigation with its announcement page.
- Flutter changes include the notification and unified history screens, existing Home navigation and badge, and ChangeNOW icon parsing and rendering.

### Verification

- Backend. 54 tests passed on disposable PostgreSQL. Coverage includes notification ownership and read state, duplicate prevention, rollback persistence, announcement authorization and audience, sensitive-data exclusion, owner-scoped history and receipts, and unsigned exchange rejection.
- Flutter. Static analysis was clean and all 43 regression tests passed.
- Next.js. Lint reported zero warnings. Type checking and the production build passed.
- Mocked website captures are `artifacts/alpa-milestone-5/customer-dashboard.png`, `customer-notifications.png`, and `customer-history.png`. The captures use synthetic API fixtures.

### Open items

Verified contact-change workflows and server-side session inventory and revocation remain unavailable. Flutter history date filtering and dedicated dashboard market estimate cards remain incomplete. The combined history includes committed wallet transactions and does not independently project every pending provider-side deposit or hold. Live financial operations and merchant-dependent capabilities remain disabled. No additional provider or Firebase was introduced. [ChangeNOW catalogue image guidance](https://support.changenow.io/hc/en-us/articles/22686695418396-Integration-Transaction-management-and-troubleshooting)

## Milestone 4 administration

| Area | Local status |
| --- | --- |
| Financial overview and company wallet | Existing ledger-backed liabilities, safeguarded funds, treasury, provider costs, gross profit, expenses and independent approvals remain connected. |
| Customers and wallets | Existing customer and wallet monitoring pages. Restriction changes require super-admin authorization. |
| BytID | Paginated, redacted attempt history and provider reconciliation from the operations page. Status comes from BytID. There is no manual approval action. |
| Paystack | Read-only paginated deposit and withdrawal listings and existing provider reconciliation actions. Existing held-fund, beneficiary and reversal routes retain their controls. |
| BigiSub and ChangeNOW | Existing pricing and monitoring pages and provider reconciliation. Full BigiSub reversals can post locally against independently verified evidence. Unsupported merchant outcomes remain restricted. |
| Incidents | Unified case intake for refund, reversal, chargeback and dispute across supported rails. Independent review records evidence and a decision. Incident approval does not move money or report an outcome to a provider. |
| Audit | Database trigger blocks audit update, deletion and truncation. Audit responses expose controlled metadata and omit free-form notes, IP addresses and user-agent strings. |
| Reporting | UTC date filters, paginated journal query and a bounded, formula-safe journal CSV export. The existing daily closing export remains available. |
| Admin interface | Existing black-and-gold layout, provider operations and dispute review pages. Eight React Hook warnings were fixed using explicit callback dependencies and submitted search state. |

| Permission | Active administrator | Finance operator | Super admin |
| --- | --- | --- | --- |
| Customer, wallet, KYC attempt and redacted audit reads | Yes | Yes | Yes |
| Finance reporting, evidence and case preparation | By finance role | Yes | Yes |
| Customer and wallet restrictions, BytID reconciliation and Paystack operations | No | No | Yes |
| Accounting approval and evidence review | No | No | Yes, independent reviewer rules apply |

### API and migration

- `GET /api/v1/kyc/users/{id}/attempts?offset=0` lists attempt identifiers, timestamps, environments and normalized status. `POST /api/v1/kyc/users/{id}/reconcile` reads BytID under a customer lock.
- `GET /api/v1/admin/paystack/deposits?offset=0` lists deposit summaries alongside the existing withdrawals endpoint. Reconciliation uses existing per-reference routes.
- `GET /api/v1/admin/finance/journals?start=YYYY-MM-DD&end=YYYY-MM-DD&offset=0` optionally filters by UTC posting date. `GET /api/v1/admin/finance/reports/journals.csv` requires the date bounds and returns up to 1000 rows per offset. End dates are exclusive.
- `POST /api/v1/admin/accounting/cases` accepts `incident` (rail, issue, provider_reference, occurred_at and reason) and `utility_reversal` (purchase_id, provider_reference, restoration_reference, restored_kobo and occurred_at). Use existing evidence submission, independent evidence review and case decision endpoints.
- A utility reversal requires confirmed full restoration of booked provider cost. It uses two exact compensating journals to offset the sale and the original reservation. A separate, deterministic wallet credit restores customer liability. The original intent is preserved, treasury stays unchanged, and safeguarded funds must cover the refund. The original sale and provider restoration record cannot be applied twice.
- `aa49a360b310` follows `ab4e1ac39802` and protects audit rows. Existing accounting and utility tables are reused. No historical records were rewritten.

### Verification

- Backend. 53 tests passed on disposable PostgreSQL, including evidence and independent approval, full utility reversal, customer liability protection, incident intake without ledger movement, audit immutability and redaction, CSV access controls and KYC history redaction.
- Flutter. Analysis clean and all 43 tests passed.
- Next.js. Lint passed with zero warnings, TypeScript passed, and the production build generated all 35 static pages. Both mocked administration captures succeeded.

### Files, evidence and limits

Backend changes are in `app/api/v1/routes/{accounting_workflows,admin,admin_audit,admin_finance,admin_paystack,kyc,utilities}.py`, `alembic/versions/aa49a360b310_immutable_admin_audit.py` and `tests/test_phase2.py`. Next.js changes are in `app/finance/{page.tsx,accounting/page.tsx,operations/page.tsx}` and the affected customer, wallet, transaction, Monnify and ChangeNOW admin list/detail pages. Flutter was regression-tested without product changes.

Mocked web captures are `artifacts/alpa-milestone-4/provider-operations.png` and `artifacts/alpa-milestone-4/disputes-and-reversals.png`. No live provider transactions or production database changes were made.

Role provisioning remains outside the dashboard. Dispute cases record local review in the existing accounting workflow. Automatic provider dispute submission and partial reversals remain outside the supported workflows. Production posting remains gated by authorised evidence, approval and configuration.

## Milestone 3 ChangeNOW

Changes in this section supersede the historical notes below about web creation and Flutter activation.

| Feature | Local acceptance |
| --- | --- |
| Asset and network selection | Existing authenticated catalogue, network filters, buy/sell availability and provider pair/limit checks. The website adds name, ticker and network filtering. |
| Indicative markets | Separate provider estimate and timestamp. Website refresh and a five-minute stale indicator. |
| Standard and fixed quotations | Both provide customer and pair-bound signed context. Standard context expires after five minutes and the provider reprices at execution. Fixed flow uses the provider rate identifier and expiry. Legacy standard API clients can omit the token and receive a fresh server quote during creation. |
| Exchange creation | Website uses approved-KYC endpoints, authoritative destination validation and a unique idempotency key. Flutter uses backend capabilities rather than hardcoded availability. Durable intent precedes provider submission. No automatic resubmission after an uncertain outcome. |
| Deposit and tracking | Both clients show returned deposit instructions and status or receipt details. QR encodes the returned address only when separately entered memo is unnecessary. Web shows copy controls and a recovery prompt if submission becomes uncertain. History omits funding instructions. Order details show them only after a successful provider status check and an approved BytID check. |
| Admin and recovery | Explicit per-order provider reconciliation and audit. Admin detail shows available deposit, payout and refund hashes and last provider-check time. The admin UI asks for a provider reference only for an unbound intent, and the recovery API verifies correlation before binding. |
| AML and webhook | Provider-confirmed AML and status reporting. Existing relay signature is an ALPA-managed mechanism, and callbacks are only hints for server-to-server lookup. No direct native ChangeNOW signing was established. |
| Commissions and settlement | Merchant fee and settlement access are unverified. No platform commission activation, treasury recognition, custody or NGN credits. |

### API changes

- Authenticated `GET /api/v1/changenow/capabilities` returns `provider_configured` and `exchange_creation_enabled` without credentials. Creation is disabled by configuration.
- `POST /api/v1/changenow/quote` returns `quote_token`, `quoted_at` and `valid_until` for both flows. Creation remains `POST /api/v1/changenow/exchanges` with `Idempotency-Key`, provider pair, amount and destination details. Supplied quote context is bound to the user, pair, flow and amount.
- Super-admin `POST /api/v1/admin/changenow/exchanges/{id}/reconcile` refreshes provider status and records an audit event. `POST /api/v1/admin/changenow/exchanges/{id}/recover` remains the supported correlation workflow for unbound requests.
- No new migration. `ab4e1ac39802` and prior ledger, settlement approval and BigiSub controls remain in place.

### Files and screenshots

- Backend. `app/api/v1/routes/changenow.py`, `app/api/v1/routes/admin_changenow.py`, `app/changenow/quotes.py`, `app/changenow/intents.py`, `app/schemas/admin_changenow.py`, and `tests/test_phase2.py`.
- Next.js. `app/app/changenow/page.tsx`, `app/changenow/[id]/page.tsx`, `package.json` and `package-lock.json`. QR dependency runs locally in the browser. Screenshots in web `artifacts/alpa-milestone-3` are `admin-changenow.png`, `customer-changenow-quote.png`, and `customer-changenow-deposit.png`.
- Flutter. `lib/features/crypto/data/crypto_api_service.dart`, `lib/features/crypto/providers/crypto_provider.dart`, and `test/crypto_deposit_test.dart`. The mocked capture is `artifacts/alpa-milestone-3/flutter-changenow-deposit.png`.

### Verification

- Backend. 51 regression tests passed against disposable PostgreSQL, including standard quote expiry, exact decimal preservation and rejection of mismatched owners, networks and amounts. Checkout tests cover ownership, withholding deposit instructions when provider status is unavailable, and showing payout hashes after verification.
- Flutter. Static analysis passed, and 43 regression tests passed. The added widget test checks that QR codes are suppressed when a separate memo is required.
- Next.js. Lint, type checking, production build and the isolated customer creation and admin screenshots passed. Eight existing dependency warnings remain.
- Merchant verification was limited to published documentation and mocked contracts. No real cryptocurrency order, funding, commission or payout was attempted.

### Merchant activation and limits

Verify the merchant API key, fixed-rate and address validation entitlements, network-specific memo coverage, private history permission, partner attribution and access to settlement evidence before activating financial features. ChangeNOW describes custom partner commissions and provider-reported fee fields through merchant APIs. The local exchange workflow does not infer earned commissions from rate estimates or provider fees. Keep `CHANGENOW_LIVE_ENABLED=false` until authorised. [ChangeNOW API documentation](https://changenow.io/api/docs) [Provider integration and tracking](https://support.changenow.io/hc/en-us/articles/22686695418396-Integration-Transaction-management-and-troubleshooting) [Partner commissions and payouts](https://support.changenow.io/hc/en-us/articles/22686447453596-Integration-Commissions-fees-and-payouts)


## Milestone 2 BigiSub utilities

Purchases are disabled by default and in deployment preview. Verification used synthetic accounts, an isolated PostgreSQL cluster and in-process provider responses. Published example products and prices are documentation snapshots. Operators must obtain actual merchant entitlements and verify current product identifiers, costs, provider fees, limits and reconciliation evidence before enabling a category.

| Service | Implemented contract | Checkout and recovery constraints |
| --- | --- | --- |
| Airtime | Four documented network IDs, VTU purchase, phone validation and generic provider verification | Mocked checkout, settlement and protected retry behavior. |
| Data | Provider plan discovery, network and plan ID, phone validation, purchase and generic verification | Configure a fixed-amount product per verified plan. |
| Electricity | DisCo discovery, prepaid and postpaid, meter validation, payment and encrypted prepaid token | Requires customer profile phone and provider cost evidence. Documented processing requery can supply a token or establish provider restoration. |
| Cable | Catalogue variation code and fixed face value, smartcard validation and documented amount-based purchase | Verify that the provider and amount resolve to the selected variation alone. Ambiguous same-price packages remain unavailable until BigiSub documents a way to select one. |
| Exam PINs | Result checker discovery, exam code, single PIN purchase and encrypted receipt | The published response shows a PIN string. Lost original voucher responses require provider support. |
| Recharge PINs | Denomination discovery, plan ID, single voucher and encrypted PIN/serial receipt | Requires the original voucher response or authoritative voucher evidence. |
| Smile | Plan discovery, account validation and top-up request mapping | Checkout unavailable. Confirm reliable independent status and restoration evidence with the merchant. |
| Betting | Biller discovery, customer validation, optional product and validation references, funding request | Generic status must bind recipient, amount and reference. Obtain merchant-backed evidence for failed funds restoration and reference handling. |

Primary references. [Airtime](https://rif.africa/technotronics/api/bigisub/airtime), [data](https://rif.africa/technotronics/api/bigisub/data), [electricity](https://rif.africa/technotronics/api/bigisub/electricity), [cable](https://rif.africa/technotronics/api/bigisub/cable-tv), [examination PINs](https://rif.africa/technotronics/api/bigisub/education), [recharge PINs](https://rif.africa/technotronics/api/bigisub/recharge-pin), [Smile](https://rif.africa/technotronics/api/bigisub/isp), [betting](https://rif.africa/technotronics/api/bigisub/betting), and [transaction status and history](https://rif.africa/technotronics/api/bigisub/transaction-status).

### APIs and accounting

All paths are under `/api/v1`.

- Customer `GET /utilities/products` supplies labels, recipient input requirements, limits and checkout availability. `POST /utilities/quote` takes `product`, `recipient` and integer `face_kobo` and returns a reference, frozen price version, fee, total and expiry. Voucher products use `recipient: "voucher"`. Where available, validation supplies the verified recipient name before confirmation.
- `POST /utilities/purchases/{id}/confirm` takes the transaction PIN. The reference identifies the durable purchase intent and repeated confirmation returns its current state. `GET /utilities/purchases` and `GET /utilities/purchases/{id}` return history and receipt status. `POST /utilities/purchases/{id}/voucher` requires the owner, approved KYC and the transaction PIN. New receipts are encrypted and held out of customer lists and admin payloads.
- `GET /admin/utilities/catalogue` lists current price versions and availability. `GET /admin/utilities/discovery/{service}` reads merchant catalogue metadata when available. `GET /admin/utilities/purchases` supports status filtering. Existing reconcile, recovery proposal and independent approval endpoints remain in use. `GET/POST /admin/pricing/{product}` loads and publishes immutable versions with optional typed provider mapping.
- A reservation locks the wallet and reserves funded provider prepaid assets atomically. Verified success reduces the utility payable, recognises service revenue and releases the reserved provider amount into provider cost. Gross profit is recognised revenue less provider cost. Sales leave treasury unchanged. A verified processing-to-failed requery with provider restoration can release the reservation once. Unknown outcomes retain the reservation. Lost references require an independently reviewed history match. Later reversals of already fulfilled utility purchases still require a verified compensating workflow.
- No migration. Catalogue mappings use existing price-version JSON, and encrypted vouchers use the existing utility fulfilment field. Migration `ab4e1ac39802` and prior evidence and journals are preserved.

### Modified files and previews

- Backend. `app/bigisub/{adapter,catalogue,purchases,transport,vouchers}.py`, `app/api/v1/routes/{pricing,utilities}.py`, `app/core/{config,deployment}.py`, `requirements.txt`, `.env.example`, `tests/test_phase2.py`, and `tests/test_z_bigisub_adapter.py`.
- Next.js. `app/finance/utilities/page.tsx`, `app/finance/page.tsx`, `app/pricing/page.tsx`, `app/app/utilities/page.tsx`, and `lib/customer-api.ts`.
- Flutter. `lib/features/bigisub/presentation/utility_checkout_screen.dart` and `lib/core/api/api_failure.dart`.
- Mock screenshots in the web project. `artifacts/alpa-milestone-2/admin-utility-operations.png`, `utility-quote.png`, and `utility-receipt.png`.

### Verification

- Disposable PostgreSQL. 49 regression tests passed. The standalone Milestone 1 evidence, opening, concurrent settlement and reversal workflow also passed on a separate disposable database.
- Flutter. Static analysis completed with no issues and all 42 regression tests passed.
- Next.js. Lint, TypeScript checking and production build passed. Eight pre-existing React Hook dependency warnings remain on unrelated pages.
- The new PostgreSQL test drove the actual wire adapter using an in-process transport, checked duplicate confirmation and the PIN gate, and asserted a single sale posting and unchanged treasury. The eight-category contract coverage exercises actual request serialization, selected recipient validation responses, and encrypted voucher parsing against synthetic provider examples. A failure fixture tests that the documented processing-to-failed requery can establish provider cost restoration and that failed detail alone cannot. Requery results must bind the reference, service and previous processing state. The PostgreSQL checkout test also verifies that expired quotes, missing approved KYC and insufficient wallet funds produce no purchase submission. Merchant activation and live response shapes require independent verification.

### Merchant activation

Set `BIGISUB_PURCHASES_ENABLED` only after merchant review, supply the explicitly verified categories in `BIGISUB_VERIFIED_SERVICES`, and provision the merchant API token, transaction PIN and a securely backed-up Fernet voucher key. Public docs do not establish ALPA GALAXY merchant entitlements. Merchant evidence is needed for restoration on rails without the documented automatic refund contract and for cases where history cannot uniquely associate a purchase. There is no documented caller-supplied idempotency key. Never resubmit a purchase based on a missing history match.


## Milestone 1 financial accounting

Migration `ab4e1ac39802` follows `96b749d853de`. It adds four append-only tables for evidence, evidence reviews, prepared cases, and decisions, and separates company pending settlements from customer pending settlements. It does not import any balances. Rollback is blocked after workflow records exist.

- Evidence stores the statement reference, reporting bounds, source, provenance, file SHA-256, and a SHA-256 digest binding it to the exact proposal. An independent super admin must attest to both source authenticity and coverage before the evidence is eligible. A hash does not authenticate a provider statement. Keep the source file and verification record in authorised evidence storage. The application records human review and does not fetch provider files or assert authenticity itself.
- An opening proposal supplies `kind: opening`, an ISO 8601 `as_of`, a `wallet_kobo` map keyed by wallet UUID, and an `entries` map of signed integer NGN kobo values. Debit-positive and credit-negative values must balance. Include `customer_liability`, `treasury`, `provider_prepaid`, `restricted_funds`, `pending_settlement`, `company_pending_settlement`, `refund_liability`, and `opening_equity`. Current nonzero NGN wallets must match individually at preparation and again under lock at posting. The operator still must reconcile the reporting cutoff to the evidence. A previously posted legacy or multi-account opening blocks reposting, as do existing entries in opening accounts. Customer and refund liabilities require restricted coverage.
- A settlement case supplies `kind: settlement`, `rail` (paystack, monnify, bigisub, or bank), `provider_reference`, `occurred_at`, `destination` (company or restricted), `expected_kobo`, `received_kobo`, and `fee_kobo`. Expected minus received minus fee is the discrepancy. Approval rejects unresolved discrepancies. A settlement reduces its own pending account. A company settlement credits no revenue and increases treasury by net receipts. A restricted settlement increases safeguarded funds by gross and charges the fee to treasury. These are journal postings only, with no provider API call.
- An `accrual` proposal uses the same fields with received and fee set to zero. It reclassifies verified existing provider prepaid assets or excess restricted assets to the matching pending account. When present, the corresponding accrual must match settlement amount and destination. Opening pending balances can be reduced against individually verified settlement evidence. Treasury cannot draw against customer pending balances. Portfolio-level safeguarded balances and refund liabilities are protected when a posting reduces restricted funds.
- A `reversal` proposal supplies `original_case` and `occurred_at`. Verified independent approval posts an exact compensating journal. Original entries remain immutable, references are unique across concurrent approvals, and each original settlement can be reversed once. For a later correction requiring a new reference, resolve it with finance and independently verified evidence; no replacement payment is initiated.

### Admin API

All paths use the `/api/v1/admin/accounting` prefix. Finance operators and super admins can prepare and read; an independent super admin must review evidence and decide cases. The evidence submitter cannot approve posting.

| Path | Contract |
| --- | --- |
| `POST /cases` | Prepare an opening, accrual, settlement, or reversal. Returns its ID and scope SHA-256. |
| `GET /cases`, `GET /cases/{id}` | Proposal and approval history, discrepancy, and exact proposal detail. |
| `POST /evidence` | Submit `source`, `provenance`, `statement_reference`, `start`, `end`, `file_sha256`, `scope_sha256`. |
| `GET /evidence` | Evidence and review history. |
| `POST /evidence/{id}/review` | Record `verified`, `authentic`, `coverage_complete`, and `reason`. |
| `POST /cases/{id}/decision` | Record `approved`, `evidence_id` for approval, and `reason`. Successful posting includes the journal reference. |

The Next.js `/finance/accounting` page uses these APIs to prepare records from structured JSON, review evidence and cases, and inspect decisions. The existing finance and audit pages retain ledger and audit history. Production posting is disabled with `ACCOUNTING_POSTING_ENABLED=false`. Railway preview rejects posting flags. The old treasury-only opening path is restricted to the explicitly enabled local disposable regression fixture.

Changed backend files include the migration, `app/models/accounting.py`, model registration, `app/api/v1/routes/accounting_workflows.py`, `admin_finance.py`, `app/services/finance.py`, startup settings and router registration, `.env.example`, and the PostgreSQL tests. Next.js changes are `app/finance/accounting/page.tsx` and `app/finance/page.tsx`. No Flutter implementation changed. Mocked admin screenshots are saved under the original web project at `artifacts/alpa-milestone-1/accounting-settlement.png` and `artifacts/alpa-milestone-1/accounting-evidence.png`.

Verification passed on disposable PostgreSQL for all 43 existing regressions plus the dedicated Milestone 1 integration scenario (unverified evidence, incomplete coverage, unbalanced opening, unauthorised and non-independent review, duplicate opening and settlement, concurrent posting, safeguarding, accrual, discrepancy and reversal). All 42 Flutter regressions and the Next.js production build passed. Next.js reports eight existing admin hook dependency warnings. Real source statements, merchant entitlements, and an authorised posting decision remain external prerequisites. The workflow supports independently prepared settlement cases. Automated provider statement ingestion, automatic verified source-event posting, and migration of any existing legacy-opening environment require separate controlled work.


## Statement coverage and completeness checks

The opening-preparation CLI now accepts `--statement-window coverage.json` alongside `--statement`. The coverage object has one `rail`, an `evidence_reference`, and timezone-aware `start` and `end` timestamps. Supply one rail per report and a completed interval no longer than 31 days. The start is inclusive and the end is exclusive. Without this option, the existing supplied-rows-only behavior is preserved.

The coverage comparison also flags terminal local records with a known provider reference that are missing from the supplied statement and labels supplied references whose local creation time falls outside the window. It reports the full missing count and caps the displayed missing rows at 1,000. An empty statement is supported when explicitly checking a declared window. Match the window to **local record creation time**, since provider settlement, finalization, and export times can differ. Investigate exceptions before approval.

This check is read-only and provides no proof of source authenticity, provider export completeness, or eligibility to post opening balances. There is no migration, new HTTP endpoint, client change, or live activation. Implementation files are `app/services/provider_statement.py`, `app/services/financial_reconciliation.py`, `scripts/prepare_financial_opening.py`, and `tests/test_phase2.py`. All 43 backend tests passed on disposable PostgreSQL, including empty-statement, matched, and outside-window cases with a synthetic historical Monnify record.

## Provider statement evidence continuation

The read-only opening tool accepts an optional `--statement path/to/normalized-statement.json`. It compares up to 1,000 supplied NGN rows against the same PostgreSQL snapshot as the wallet and journal checks. It supports Paystack deposits and withdrawals, historical Monnify deposits, and BigiSub purchases. The report distinguishes matches, missing local references, amount mismatches, outcome mismatches, and unresolved local states. Duplicate provider references on the same rail are rejected. Paystack test-mode deposits are excluded.

Each normalized row supplies `rail`, `provider_reference`, `evidence_reference`, integer `amount_kobo`, `currency` equal to `NGN`, and `outcome` in `succeeded`, `failed`, `reversed`, or `pending`. Enter transfer principal for Paystack withdrawals and provider cost for BigiSub purchases. A provider success may correspond to a held customer deposit. The report records the local status separately. [Paystack transaction reference](https://paystack.com/docs/api/transaction/#verify) [Paystack transfer reference](https://paystack.com/docs/api/transfer/#verify) [BigiSub transaction status](https://rif.africa/technotronics/api/bigisub/transaction-status)

Use an approved read-only database connection and obtain statements independently through approved channels. A match compares the supplied row with a local record. The tool does not authenticate source files, prove statement completeness, or approve cutover. It never posts balances. Automated statement ingestion, missing-provider-row checks against complete statements, and multi-account opening approval remain outstanding.

Changed `app/services/provider_statement.py`, `app/services/financial_reconciliation.py`, `scripts/prepare_financial_opening.py`, and `tests/test_phase2.py`. No HTTP contracts, migrations, deployment files, or client interfaces changed in this continuation. All 42 backend tests passed against disposable PostgreSQL, and the CLI matched a synthetic historical Monnify row. Flutter analysis and all 42 Flutter tests passed on rerun. Next.js lint, type checking, and production build passed with the same eight admin hook warnings. The earlier module-by-module delivery, unchanged mocked screenshots, merchant restrictions, and operational blockers follow below.

## Final integration pass

### Implemented and exercised locally

| Module | Delivery |
| --- | --- |
| Reconciliation | One PostgreSQL repeatable-read, read-only snapshot compares NGN wallet balances against recorded movements, verifies selected Paystack deposit and withdrawal links, checks Monnify deposit releases, validates utility wallet and journal links, and reports unresolved provider references, Paystack reviews and historical Monnify pending withdrawals. It reports reference-level discrepancies and category totals. A difference may indicate incomplete historical evidence and requires review. |
| Opening preparation | `python -m scripts.prepare_financial_opening --evidence path/to/evidence.json` compares externally collected evidence references and integer kobo amounts for treasury, customer liabilities, provider prepaid funds, settlements, restricted funds and refunds. Evidence is operator-supplied and unapproved. The tool runs in a database read-only transaction and never posts. Existing independently approved treasury opening remains the only opening posting workflow. |
| Closing and exports | Admin read-only view compares registered balances against the journal. UTC closing reports export account opening, signed movement and closing balances as exact kobo strings. Historical-day closing applies to the journal. Provider and wallet snapshots are explicitly current. |
| Missing BigiSub reference | A finance operator proposes a provider ID and evidence reference after adapter history search identifies exactly one candidate. An independent super admin repeats verification before binding it. The recorded recipient, product, provider cost and provider placement time must match the reservation; the unique provider ID prevents reuse. Binding leaves the purchase pending for the existing status verifier and never resubmits it. |
| BigiSub public contracts | Mock-only request builders cover airtime, data, electricity, cable TV, examination PINs, recharge PINs, Smile and betting. The transport requires an in-process mock. These exercises cover purchase fields, catalogue and verification paths where documented, merchant PIN names, and transaction lookup identity. The production shared engine still has no provider adapter configured. |
| Customer website | Existing wallet now displays available and held balances, KYC status and BytID verification actions, Paystack virtual account and hosted checkout, deposits and verification, bank directory and account name resolution, beneficiary review status, withdrawal quotes and fee review, transaction PIN, withdrawal tracking, and deposit and withdrawal receipts. Order submissions remain subject to backend flags and eligibility. |
| Flutter and ChangeNOW | Flutter reads the backend total for held deposits in its wallet. Existing wallet, utility and crypto flows are preserved. Customer web ChangeNOW now displays separate timestamped indicative market estimates and quote timestamps with provider expiry when present. |
| Railway | Preview start rejects active financial initiation, weak/default signing secrets, debug mode, unsigned crypto callbacks and legacy Monnify credentials. Browser origins must be explicit HTTPS origins in preview. Railway reads `/ready`, which checks the database revision against bundled Alembic heads without migrating. The Docker context excludes local PostgreSQL clusters and AppleDouble files. |

### New and updated API contracts

Paths below are relative to `/api/v1`. Finance routes reuse the existing role checks.

| Method and path | Contract |
| --- | --- |
| `GET /admin/finance/reconciliation?day=YYYY-MM-DD&limit=50` | Current exact-kobo snapshots, discrepancy counts and bounded references, and an optional past-day journal closing. |
| `GET /admin/finance/closing.csv?day=YYYY-MM-DD` | Download the UTC closing data. Debit-positive and credit-negative values are in kobo. |
| `POST /admin/utilities/purchases/{id}/recovery` | Finance operator supplies `provider_reference` and `evidence_reference`. Verified lookup returns an audit proposal ID for review. |
| `POST /admin/utilities/purchases/{id}/recovery/{proposal}/approve` | A different super admin rechecks evidence and binds a verified unique provider reference. |
| `GET /wallet/funding-balances` | Owner-only available and held NGN amounts as exact kobo strings. Excludes Paystack test-mode holds. |
| `GET /wallet` | Additive `held_deposits` decimal field used by Flutter. |
| `POST /changenow/quote` | Additive UTC `quoted_at` field. Existing fixed-rate expiry and token behavior is preserved. |
| `GET /ready` | Outside the API prefix. Returns 200 only when the database matches the bundled migration head. |

This pass adds no migration. The head remains `96b749d853de`, following company journal revision `31dd6c020f4b`. The previous history is never rewritten by reconciliation.

### Deployment preparation

1. Use an isolated PostgreSQL database to rehearse `alembic upgrade head`. Take and restore-test a backup before any future database migration. Compare reviewed liability totals and safeguarded balances at a fixed cutover instant; keep financial initiation disabled while any differences remain. Apply migrations deliberately using a migration role. Use a separate least-privilege application role and a read-only reporting role for the preparation command.
2. Configure Railway-managed secrets separately from repository files. Set `DEBUG=false`, a strong randomly generated `SECRET_KEY`, an explicit `DATABASE_URL`, and `ALPA_CORS_ORIGINS` as a comma-separated list of exact HTTPS browser origins. Keep Paystack, ChangeNOW and Monnify initiation off and do not load Monnify credentials in this preview. No live credentials are required for the mock captures. Keep test and live provider credentials and webhook endpoints separate.
3. The preview start command in `railway.json` enables the startup guard. The readiness endpoint checks schema compatibility and Railway routes traffic after a successful response. Railway's deploy healthcheck is not a continuous uptime check. Configure separate monitoring for availability, PostgreSQL connection saturation, reconciliation backlog and discrepancy counts before enabling provider traffic. [Railway healthchecks](https://docs.railway.com/deployments/healthchecks)
4. Existing bounded workers `python -m scripts.reconcile_paystack` and `python -m scripts.reconcile_changenow` recover records from PostgreSQL. They remain available for isolated testing. Do not enable a live schedule until worker roles, permitted outbound access, webhook signature verification, retry and alert policy, and restart recovery against merchant fixtures have been reviewed. Wrap future schedules in operational locking or verify current database locks for each worker. No Railway schedules were configured.
5. Store provider statements, webhook signing secrets, access controls and recovery evidence in the approved operational systems. Test backups, rollback and alert delivery from a restore before setting a cutover date. General authentication/API rate limiting and continuous Railway monitoring remain outstanding. Transaction PIN rate limiting is already enforced in PostgreSQL.

### Verification and screenshot files

- PostgreSQL 18: all 41 backend tests passed against a disposable loopback database, including the earlier 37. The new tests cover opening evidence preparation, historical discrepancies, CSV export, missing-reference recovery and startup checks. A smoke check returned HTTP 200 from `/ready` at the expected Alembic head.
- One preliminary backend test run loaded the local database configuration during test discovery and timed out before connecting. The mock contract module now imports no application settings. The final suite ran with an explicit loopback database URL and live financial flags disabled.
- Flutter: `flutter analyze --no-pub` reported no issues. All 42 regression tests passed and the separate mocked wallet capture passed.
- Next.js: lint, TypeScript check and production build passed. The build generated 32 pages. Lint reports eight existing hook dependency warnings in admin views.
- Browser screenshots used an in-process fixture API on loopback. In the original Next.js project see `artifacts/alpa-final-preview/customer-wallet.png`, `company-finances.png` and `financial-reconciliation.png`. In the original Flutter project see `artifacts/alpa-final-wallet/wallet.png`, `add-money.png` and `held-deposit-receipt.png`.
- Keep general account/API rate limiting, browser session hardening, restricted database credentials, restore drills and alert delivery on the launch checklist. The existing web portal retains browser storage for bearer credentials. Transaction PINs and provider verification URLs are not stored in the new checkout idempotency state.

### Remaining activation, unsupported capabilities and incomplete scope

- **Awaiting merchant activation or evidence.** Paystack virtual accounts, deposit checkout and payouts depend on verified merchant permissions and preview flags. BigiSub's public documentation lists all requested service categories, but it offers no sandbox and retains no caller idempotency key. The mock request builders are not production adapters. Service-specific live product mapping, fulfillment secret handling, authoritative history normalization, signed webhooks and real merchant entitlements remain unverified. [BigiSub API](https://rif.africa/technotronics/api/bigisub) [Transaction status](https://rif.africa/technotronics/api/bigisub/transaction-status)
- **Unsupported or unverified financial capabilities.** ChangeNOW fixed-rate activation, address validation coverage, and commission settings need merchant confirmation. No platform fee setting, custodial balance, permanent deposit address, crypto-to-NGN credit, or external company payout was enabled. [ChangeNOW transaction management](https://support.changenow.io/hc/en-us/articles/22686695418396-Integration-Transaction-management-and-troubleshooting)
- **Incomplete functionality.** The reconciliation snapshot uses local provider records and supplied evidence. Independent provider statement ingestion, a multi-account opening posting workflow, per-wallet verified cutover, and ongoing settlement postings across legacy rails remain open. Financial reporting does not treat disparities as approved adjustments. Web ChangeNOW order creation and QR rendering, full notification parity, full admin KYC and dispute review UI coverage, and operational Railway verification also remain open.

### Files

- Backend: `app/services/financial_reconciliation.py`, `app/api/v1/routes/reconciliation.py`, `scripts/prepare_financial_opening.py`, `app/bigisub/mock_contracts.py`, `app/bigisub/errors.py`, utility recovery and purchase modules, wallet and ChangeNOW routes and schemas, `app/core/deployment.py`, runtime configuration, Railway configuration, Docker ignore rules and backend regression tests.
- Next.js: `app/app/wallet/page.tsx`, `app/app/changenow/page.tsx`, `app/finance/page.tsx`, `app/finance/reconciliation/page.tsx`, `lib/customer-api.ts`, and the project's Next.js ESLint configuration.
- Flutter: wallet response model, Wallet screen the existing Stage D screenshot harness, and four existing screens touched for analyzer-only fixes.

## Company ledger and utility checkout continuation

### Accounting and treasury

- Revision `31dd6c020f4b` creates the NGN chart of accounts, journals, journal entries and treasury approval requests. The migration seeds account codes only. It does not import or infer balances from customer wallets or provider accounts. The existing customer wallet ledger remains in service.
- Amounts use exact integer kobo. Positive entries debit an account and negative entries credit it. PostgreSQL enforces nonzero entries, a balanced journal, atomic creation of the journal and all of its entries, immutability after posting, and a single exact compensation per original journal. The service locks accounts in a stable order and checks protected balances before posting. Reversals have separate journal references.
- The chart separates company cash and withdrawal holds, customer liabilities, restricted cash, pending settlements, refund liabilities, utility reservations, provider prepaid and reserved balances, revenue, provider costs, expenses, and opening equity. The statement returns exact kobo strings and calculates gross profit from posted revenue less posted provider costs. The new ledger liability figure does not represent all existing customer obligations until reconciled.
- A finance operator or super admin can request an opening reconciliation, internal expense debit, company withdrawal reservation, or expense reversal. An independent super admin reviews the request. Admins record the reference to the signed reconciliation, invoice, or original receipt and the approval reason. An approved withdrawal moves company cash into an internal hold. A later release uses a compensating journal. External payouts remain disabled. Expense posting and approval create receipts and use the existing admin audit log.
- The Next.js finance dashboard uses backend statements, UTC activity, expense categories, journal filters, approval history, internal receipts, and utility reconciliation. Browser preview figures came from a loopback fixture. They are not platform balances.

### Utility checkout

- Revision `96b749d853de` adds durable utility intents and immutable quote terms linked to the existing price version. Five-minute quotes include the fee, selling price, total deduction and recipient suffix. Provider cost remains server-side. Confirmations require approved BytID KYC and the existing persistent PIN limiter.
- A confirmation consumes its quote reference as the idempotency key. It atomically reserves the customer wallet funds and records the matching liability and provider prepayment holds. An unresolved purchase blocks a second order for the same customer, product and recipient. A lost submission response preserves the hold without automatic resubmission or refund.
- The adapter verifies the provider identifier, product, recipient and cost before recognizing revenue or cost. Confirmed failure with verified non-charge or provider reimbursement reverses the reservation and credits the customer wallet once. A failed status without provider cost restoration remains in reconciliation.
- Website and Flutter use the shared product, quote, confirm, history and receipt contract. They display authoritative prices and wallet balances and hide PIN confirmation when the server says purchasing is unavailable. The website also uses customer ChangeNOW endpoints for network selection, quotes and exchange receipts. Flutter renders a local QR for eligible order addresses when a separate memo is not required.

### API contracts

Paths are relative to `/api/v1`. Company finance reads require the finance operator or super admin role. Decisions and release require a super admin independent of the requester.

| Method and path | Contract |
| --- | --- |
| `GET /admin/finance/statement` | Current ledger balances and period revenue, costs, profit and expenses. Optional timezone-aware `start` and exclusive `end`. Treasury is null until reconciled. |
| `GET /admin/finance/activity` | Daily UTC revenue, cost and expense entries and expense-category totals over `days`. |
| `GET /admin/finance/journals` | Posted journal history with optional `kind`, `category` and `offset`. |
| `GET /admin/finance/journals/{reference}` | Internal receipt with debit and credit lines. |
| `GET /admin/finance/requests` | Approval history, evidence references and actions available to the operator. |
| `POST /admin/finance/requests` | Client-generated request UUID, kind, integer kobo and description. Expenses require a category and invoice reference. Opening and reversal require supporting references. |
| `POST /admin/finance/requests/{id}/decision` | Boolean approval and review reason. A company withdrawal approval reserves funds internally. |
| `POST /admin/finance/requests/{id}/release` | Cancellation evidence for releasing an existing withdrawal hold. |
| `GET /utilities/products` | Active configured utility codes and limits. Catalogue presence alone does not confirm provider entitlement. |
| `POST /utilities/quote` | Product, recipient and integer `face_kobo`. Returns versioned customer terms, expiry and purchase availability. |
| `POST /utilities/purchases/{id}/confirm` | Opaque quote UUID and four-digit transaction PIN. Idempotent confirmation of that quote. |
| `GET /utilities/purchases`, `GET /utilities/purchases/{id}` | Owner-only history and purchase or refund receipt. |
| `GET /admin/utilities/purchases`, `POST /admin/utilities/purchases/{id}/reconcile` | Admin review queue and provider verification when a verified provider identifier is available. |

### Verification and screenshots

- Disposable PostgreSQL passed 37 tests, including all 35 previous tests. New coverage includes immutable and balanced journals, treasury isolation, unavailable or insufficient funds, concurrent approvals, independent approval and release, immutable expense reversal, pending settlement separation, quote changes, duplicate confirmation, provider timeout, verified failure, revenue, provider cost and single refunds.
- The full Flutter suite passed 42 tests, including the mocked utility quote, confirmation and refund receipt. The Next.js production build passed and generated 31 pages.
- The loopback browser exercised finance rendering and an end-to-end mocked web utility quote, PIN submission and receipt. Screenshots in the original Next.js project under `artifacts/alpa-finance-preview` are `company-finances.png`, `utility-quote.png` and `utility-receipt.png`.
- The disposable cluster used loopback port 55491. Production database, provider, deployment and publishing operations were outside this run.

### Main files for this continuation

- Backend: `app/services/finance.py`, `app/models/finance.py`, `app/models/utility_intent.py`, `app/api/v1/routes/admin_finance.py`, `app/api/v1/routes/utilities.py`, `app/bigisub/purchases.py`, the two migrations above, route and model registration, and `tests/test_phase2.py`.
- Next.js: `app/finance/page.tsx`, `app/app/utilities/page.tsx`, `app/app/changenow/page.tsx`, both navigation layouts, `lib/customer-api.ts`, and the three PNG previews.
- Flutter: `utility_checkout_screen.dart`, the home Services entry point, utility PIN error handling, `crypto_history_screen.dart`, the QR rendering dependency and lockfile, and `test/utility_checkout_test.dart`.

### Unsupported or remaining before live use

- Existing customer and provider balances still require reconciliation, a documented opening cutover and ongoing postings from deposits, withdrawals, safeguarded cash and settlement sources. The new chart and statements do not supply that historical or ongoing reconciliation. External company payouts remain disabled.
- The utility checkout engine was verified with an injected mock adapter. Production returns unavailable because no live adapter is configured. BigiSub's public catalogue describes all eight categories but does not establish this merchant's entitlements. Provider-specific product fields, provider PIN handling, signed webhooks, and matching unknown submissions to provider records still require verified merchant contracts. The provider does not preserve caller idempotency keys. An intent without a verified provider transaction ID stays reserved for investigation. [BigiSub catalogue](https://rif.africa/technotronics/api/bigisub) [BigiSub recovery contract](https://rif.africa/technotronics/api/bigisub/transaction-status)
- ChangeNOW merchant fee support, custody and NGN settlement were not verified. No platform crypto fees or custodial features were added. The customer website supports quotes and viewing existing exchanges. It does not create exchanges or render deposit QR codes. Flutter omits raw-address QR codes for memo-bearing networks to avoid bypassing the separate required memo.
- Per-service live acceptance, production reconciliation workers, complete website deposit and withdrawal parity, full rail accounting migration, and Railway operational verification remain open.

## Earlier implementation pass

This work used the original FastAPI, Next.js, and Flutter workspaces. Backend work began with existing modified and untracked code. The website and mobile directories had no Git metadata available to the working shell. Local verification used a disposable loopback PostgreSQL database and simulated provider traffic.

## Implemented in this pass

- Super admins can publish and deactivate versioned NGN prices from the Product pricing screen. The backend accepts configured provider cost, explicit selling price or fixed and percentage markups, a customer fee, and minimum and maximum amounts. Percentages are in basis points. Percentage markup rounds to the nearest kobo with ties rounded up.
- Each publish supplies the previous version. A stale version receives HTTP 409. Publication and the corresponding administrator audit entry commit in one transaction. PostgreSQL rejects edits, deletes, and truncation of the price-version table. The migration rejects downgrade after price versions exist.
- Bigisub data uses product codes of the form `bigisub.data.<provider plan id>`. Publish a verified, positive provider cost and limits that include that cost. The public-facing catalogue returns only available provider plans with active configured prices, uses configured cost as the pricing base, and displays the price including fees. Provider-side prices remain available to administrators through the existing provider catalogue. The purchase path and final cost settlement are pending.
- Flutter uses the existing beneficiary, Paystack quote, submission, and withdrawal detail contracts. It displays amounts, fees, total debit, balance, limits and backend eligibility, requests a PIN only for available quotes, and refreshes wallet and history after a recorded withdrawal. The retry key is scoped to backend origin, customer, beneficiary and amount in secure storage. Repeating that request after an ambiguous response reuses the key. Check history before retrying an ambiguous request, especially when a fresh quote is unavailable. PINs and quote tokens are kept out of persistent storage.
- Legacy Bigisub purchase routes return HTTP 503. The former unauthenticated provider login proxy was removed, and the provider balance route now requires admin authentication. The Bigisub client suppresses raw upstream HTTP error bodies and refuses redirects. Monnify customer withdrawals now require the default-off `MONNIFY_WITHDRAWALS_ENABLED` switch. Existing Monnify reconciliation remains callable for historical transfers.
- The Flutter crypto model now renders the asset ticker and network label. The existing ChangeNOW backend tests cover standard and fixed-rate quotes, address and memo handling, creation idempotency, callback reconciliation, and AML states.

## API and migration

All paths below are relative to `/api/v1`.

| Method and path | Contract |
| --- | --- |
| `GET /admin/pricing/{product}` | Super-admin price history, descending and paginated with optional `before_version`. |
| `POST /admin/pricing/{product}` | Super-admin publication. Supply `previous_version: 0` for the first version. Publish with `active: false` to deactivate. |
| `GET /pricing/{product}/quote?face_value_kobo=...` | Authenticated NGN quote with price version, selling price, fee, total, and limits. |
| `GET /bigisub/data/plans` | Authenticated priced catalogue with sanitized plan metadata and exact totals. |
| `POST /paystack/withdraw/quote`, `POST /paystack/withdraw` | Existing contracts connected to Flutter. Submission requires the idempotency header and opaque quote token for new intents. See [Paystack withdrawal contract](paystack-withdrawals.md). |

Revision `6fdb2b7abf10` adds `product_price_versions` after `b63a90fbd982`. A pricing version is a publication record. Booking a utility transaction still requires an immutable snapshot tied to the financial operation, including the applied version and its final provider cost. Existing financial transactions were left intact.

## Provider capabilities and launch gaps

- Bigisub publicly lists airtime, data, electricity, cable, examination PINs, recharge PINs, Smile and betting. Confirm the merchant's approved services, costs, provider PIN handling and webhook signing configuration. Bigisub does not offer a sandbox or store a caller-supplied idempotency key. An ambiguous purchase must enter reconciliation using provider records and controlled operator review. Customer wallet reservations, verified refunds, receipts, and the matching company journal entries remain to be implemented for purchases. [Bigisub API](https://rif.africa/technotronics/api/bigisub) [Transaction recovery contract](https://rif.africa/technotronics/api/bigisub/transaction-status)
- ChangeNOW's business documentation lists activation requirements for fixed rate, address validation and custody. Its fiat product requires KYB and uses a separate provider, and it does not establish an NGN settlement relationship for this merchant. Merchant-specific entitlement, per-network confirmation evidence and NGN settlement were not verified. Standalone crypto wallets, custody and NGN credits from crypto settlement are out of this delivery. [ChangeNOW integration guide](https://support.changenow.io/hc/en-us/articles/20066260886556-ChangeNOW-Integration-guide) [Transaction management and custody](https://support.changenow.io/hc/en-us/articles/22686695418396-Integration-Transaction-management-and-troubleshooting)
- Company accounting remains open. The system needs separate journal accounts for customer obligations, restricted funds, refund liabilities, pending settlements, company cash, provider assets and costs, revenue and expenses. Treasury availability requires verified company assets and reconciled liabilities. Utility success should post the customer debit, revenue and provider cost atomically, with an immutable source reference and compensating entries for corrections. Company debits require scoped permissions, approval history and an operator receipt. No customer wallet funds were promoted to treasury.
- Remaining application work includes full customer website wallet, KYC, withdrawal and crypto parity, utility purchase flows in both clients, company and reconciliation dashboards, broader pricing integration including crypto fees, notification coverage, and operational verification of Railway migration, reconciliation workers, backups, observability and recovery. Keep financial initiation disabled until isolated acceptance tests and merchant approvals cover each rail.

## Verification

- FastAPI and PostgreSQL: 35 tests passed on a disposable database. Coverage included migration upgrade and downgrade protection, pricing authorization and immutability, data catalogue projection, BytID, Paystack withdrawals and deposits, Monnify reconciliation, and ChangeNOW.
- Flutter: the mocked withdrawal capture is generated locally with `flutter test --no-pub test/stage_e_capture.dart`. It writes overview, quote and receipt PNGs to `artifacts/alpa-withdrawal-review` in the original mobile project. The quote fixture deliberately reports live withdrawals as disabled.
- Production readiness: suitable for isolated development and review. Live processing remains disabled for this delivery. No production database, deployment, or financial transaction was used.

## Files changed in this pass

| Project | Files |
| --- | --- |
| FastAPI | `.env.example`, `app/core/config.py`, `app/main.py`, `app/api/v1/routes/pricing.py`, `app/api/v1/routes/bigisub.py`, `app/api/v1/routes/monnify.py`, `app/bigisub/client.py`, `app/models/__init__.py`, `app/models/product_price.py`, `alembic/versions/6fdb2b7abf10_add_product_pricing.py`, `tests/test_phase2.py`, and this report. |
| Next.js | `app/pricing/page.tsx`, `components/layout.tsx`, `app/app/bigisub/data/page.tsx`, `app/reset-password/page.tsx`. |
| Flutter | `lib/core/api/api_client.dart`, `lib/core/storage/secure_storage.dart`, `lib/features/wallet/withdrawals/withdrawal_screen.dart`, `lib/features/wallet/withdrawals/withdrawal_setup_api.dart`, `lib/features/wallet/withdrawals/withdrawal_setup_screen.dart`, `lib/features/crypto/models/crypto_currency.dart`, `test/stage_e_setup_test.dart`, `test/stage_e_capture.dart`, and three PNGs under `artifacts/alpa-withdrawal-review`. |

The full Flutter regression suite passed 41 tests. The separately invoked screenshot test passed and produced all three previews.

The Next.js production build passed and generated all 29 pages after adding a Suspense boundary around the existing reset-password form.

## Payment release recheck

The backend now exposes `GET /api/v1/admin/payments/status` for super administrators. It returns non-secret configuration indicators, pending/failed Paystack account and deposit counts, and quarantined Topify event counts. It does not make provider network calls and reports merchant entitlement and API connectivity as unconfirmed/not probed. Public payment capabilities now distinguish disabled configuration, unavailable credentials, invalid provider origin, and disabled live operations. Flutter presents those backend reason codes without enabling a disabled provider.

The Topify customer deposit path remains unavailable. The current adapter supports sandbox requests and quarantines signed `charge.success` events. It has no configured/verified merchant business ID, no account-provisioning customer flow, and no verified settlement-to-wallet posting path. Topify account creation must remain disabled until merchant business approval and the full settlement accounting flow are validated. Paystack DVA remains conditional on merchant go-live, NGN eligibility, and an actual supported provider slug. The account status page does not treat a configured flag or key as evidence of entitlement.

Source OpenAPI lists `POST /api/v1/paystack/webhook` and the compatibility `POST /api/v1/webhooks/paystack`, plus `POST /api/v1/webhooks/topify`, `POST /api/v1/kyc/webhook`, `POST /api/v1/changenow/webhook`, and the legacy `POST /api/v1/monnify/webhook`. Confirm production OpenAPI before registering or changing provider webhook destinations.

Local validation for this recheck completed Python compilation, 22 backend tests and 19 subtests. The repository's 54 database-backed tests were skipped because `PHASE2_TEST_DATABASE_URL` was not provided to this process. The four focused provider/bootstrap assertions passed. Flutter analysis and tests passed after correcting the provider explanation widget. Next.js lint reported zero warnings, TypeScript validation passed during the production build, and the production build passed. The Android release APK built successfully at `galaxyalpa_mobile/build/app/outputs/flutter-apk/app-release.apk` (56.8 MB). Only an emulator was listed by ADB, so no physical-device installation or flow validation was claimed. No production service, database, provider setting, credential, or customer record was changed.

Production health/OpenAPI requests were unreachable from the local environment. Railway CLI status was unavailable because this working copy is not linked to the Railway project. Do not deploy or enable payment operations until a recoverable production backup, rotated previously exposed credentials, verified customer/admin HTTPS origins, merchant entitlements, and production reachability are confirmed.

## Data purchase redesign follow-up

## Product pricing catalogue follow-up — 2026-12-21

- Replaced the `/pricing` manual product-code workflow with a responsive black-and-gold catalogue dashboard. It loads saved versioned prices, supports search and category/network/plan filters, shows provider availability and stale state, offers history and CSV export, and provides per-product plus bulk pricing publication with reason capture.
- Added `GET /api/v1/admin/pricing/catalogue` for saved pricing versions and optional read-only provider refresh, and `POST /api/v1/admin/pricing-bulk` for atomic, optimistic-version-checked batch publications. Existing `GET/POST /api/v1/admin/pricing/{product}` history/publication APIs remain. Admin-only catalogue data includes provider cost. Existing customer catalogue and quote APIs remain the authoritative source for customer clients. The Next.js utilities pages consume `/utilities/products`, `/utilities/quote`, and purchase confirmation APIs. Flutter’s existing backend-driven utility selection and quotation flow remains price-authoritative and was not changed in this pass.
- Added provider catalogue projection for documented BigiSub data, airtime, electricity, cable, betting, Smile, examination PIN and recharge PIN catalogues, including provider product IDs, network/operator metadata and available validity/denomination details. Catalogue reads never submit purchases. A failed provider refresh preserves the last saved pricing versions and marks them stale. Provider products without approved saved prices remain unpriced and inactive.
- Pricing validation now rejects fixed selling prices for variable-value products, supports an explicit minimum permitted margin, validates promotional margin against supplier cost and records administrator change reasons. Bulk publications are atomic and audited per product. No floating-point financial posting path was introduced. No migration is required because immutable pricing versions already store the full rule snapshot in the existing table.
- Wallet deposit, withdrawal and cryptocurrency fee categories remain unavailable because verified fee configurations/capabilities are absent. Scheduled catalogue refresh is not implemented in this pass. Manual refresh is available to an authorized administrator. Provider refresh was not exercised against live credentials, and provider entitlement remains subject to merchant confirmation.
- Validation on the available Python 3.12.10 environment: compilation and application import passed; the full locally runnable backend suite passed with 47 passed, 54 database tests skipped, and 19 subtests passed. The skipped tests require an isolated PostgreSQL test URL, which was unavailable in this process. Focused catalogue/pricing tests were included in the full run. Next.js lint passed with zero warnings, TypeScript checking passed, and the production build passed with `/pricing` included. Flutter verification could not be completed because `flutter --version`/`flutter pub get` remained blocked before emitting output; the invocations were interrupted without removing SDK files or locks. No Flutter source was changed. `scripts/create_admin.py` was also corrected to copy scalar output values before session closure and print success only after commit.
- The effective backend database configuration inspected in this environment resolves to Railway production (`maglev.proxy.rlwy.net`, database `railway`), not the requested local `alpa_galaxy_local`. No database reads requiring credentials, writes, migrations, provider purchases, deployments, or financial operations were performed. The local browser walkthrough and screenshots could not be captured because this process had no verified local service/database context. Do not treat the pricing feature as release-accepted until an isolated local database, authenticated admin walkthrough, final web/Flutter checks, and the `create_admin.py` correction verification are completed.
- Files changed for this follow-up: `app/api/v1/routes/pricing.py`, `app/bigisub/client.py`, `app/bigisub/service.py`, `scripts/create_admin.py`, `tests/test_product_pricing_catalogue.py`, `app/pricing/page.tsx`, and this readiness document. No migration was created.

## Local development launcher and acceptance follow-up — 2026-12-22

- Added `scripts/start_local_backend.ps1`. It uses `.venv312`, prompts with a hidden PostgreSQL password input, constructs an encoded connection URL, and verifies the only accepted target is `alpa_local_user@127.0.0.1:5432/alpa_galaxy_local` before connecting. It creates a process-local signing key, sets loopback CORS/trusted hosts and Redis, disables all payment, utility purchase, cryptocurrency, accounting-posting, referral-monetary and attachment flags, clears inherited/provider `.env` credentials for the child process, and binds FastAPI only to `127.0.0.1:8000`. It does not edit `.env` or migrate the database. Redis ping is required by default, with an explicit `-SkipRedisCheck` option for REST-only startup.
- Added `scripts/start-local.ps1` in the existing Next.js project. It sets `NEXT_PUBLIC_API_URL=http://127.0.0.1:8000/api/v1` and binds the dev server to `127.0.0.1:3000`. Added website `.gitignore` and `.dockerignore` rules for local environment files, generated output and dependencies.
- Both PowerShell launchers parse successfully. The website source uses the same backend utility catalogue and quote APIs already present. No Flutter source was changed.
- Local acceptance remains blocked in this environment. Read-only loopback TCP checks found ports 8000, 3000, 5432 and 6379 unavailable, so the local DB user, local administrator account, DB migration revision, browser acceptance and screenshot could not be verified. The launcher was not run because no local PostgreSQL/Redis service was listening. The backend process configuration inspected earlier pointed to Railway production; it was not modified or contacted for writes.
- The Flutter SDK contains `bin/cache/lockfile`. No Flutter/Dart/Java process was visible through the available process listing, but lock ownership could not be conclusively established in this managed session. The lock was left untouched. Flutter CLI checks remain blocked at command startup.
- The `/admin/pricing/catalogue?refresh=true&category=<service>` path now limits a manual read-only refresh to the selected service category; omitting the category refreshes all supported provider catalogues. It still is not a durable scheduled sync service. It does not persist provider catalogue sync history or emit durable supplier-cost-change notifications. Current customer pricing remains unchanged if supplier costs shift. Wallet charge and crypto fee categories remain disabled because no verified reusable fee product/quote contract or merchant capability was found. These were not represented as operational.
- After the category-scoped refresh change, Python compilation and focused pricing/catalogue tests passed (16 passed). The full backend suite remained at 47 passed, 54 database tests skipped and 19 subtests passed. Website lint/type-check/production build all passed again with `/pricing` included. Both launchers parse. Ports 8000, 3000, 5432 and 6379 were confirmed unavailable via loopback TCP checks. No admin login or screenshot was possible.
- No database migration, production connection, provider transaction, deployment, or Git push was performed for this follow-up.

## Windows PowerShell launcher correction — 2026-12-22

- Moved the embedded database/Redis Python snippets to `scripts/verify_local_environment.py`; the PowerShell launcher now invokes that file directly with `.venv312\Scripts\python.exe`. This fixes Windows PowerShell 5.1 argument quote stripping and the direct-script import path by explicitly adding the project root to `sys.path`.
- Database verification validates the parsed URL against only `alpa_local_user@127.0.0.1:5432/alpa_galaxy_local`, then executes `SET TRANSACTION READ ONLY` and checks `current_database()`, `current_user`, server address and port. It never creates, migrates, resets, or updates data. Redis ping is in the same verifier, with the pre-existing `-SkipRedisCheck` option for REST-only work.
- PowerShell 5.1 AST parsing passed. The verifier was invoked as a Python file from Windows PowerShell 5.1. With the expected loopback database URL and deliberately invalid test password, it failed safely with a sanitized connection message. With a remote host and database `railway`, it rejected the target before connecting. No password or URL was printed. This demonstrates the runtime argument fix and isolation guard, but does not establish that local PostgreSQL is running or credentials are valid.
- Docker Desktop detection now checks the Docker engine and, on a failed prerequisite check, prints a safe startup instruction when the desktop executable is present or directs the operator to start approved local PostgreSQL/Redis services. The desktop executable was found, but local service ports were unavailable in this session. No Docker container or database was created.
- Remaining gates are unchanged: local database and Redis must be started and authenticated; no local admin account was verified; the full local dashboard walkthrough and screenshots remain pending; Flutter CLI remains blocked on its SDK lock; scheduled durable catalogue synchronization and cost-change notification storage remain incomplete. Production payment capabilities remain disabled.

## PostgreSQL identity normalization correction — 2026-12-22

- The identity check now queries `current_database()`, `current_user`, `session_user`, `host(inet_server_addr())`, and `inet_server_port()` in a read-only transaction. Address comparison uses Python `ipaddress` normalization, supporting SQLAlchemy IPv4/IPv6 address objects, textual addresses, and IPv4-mapped IPv6. Port values are normalized to integers.
- Each identity field is compared independently. Mismatch diagnostics display only expected and actual identity values. They never print connection strings, passwords, or provider credentials. The PowerShell launcher now suppresses Docker startup advice for exit code 3 (identity mismatch); Docker guidance is limited to unavailable-service exit codes.
- Added regression cases for IPv4Address objects, string addresses, wrong database/user/session user, and wrong server port.
- Verification: full backend test suite 52 passed, 54 database integration cases skipped (local PG is not reachable), and 19 subtests passed. Python compilation passed. Windows PowerShell 5.1 parsed the launcher and invoked the verifier. Remote target rejection returned its dedicated exit code 3 and produced field-level diagnostics. Loopback ports 5432 and 6379 were unavailable in this execution environment, so successful database/Redis checks and the complete interactive launcher startup were not claimed.

- Corrected the BigiSub API origin for the documented catalogue calls. The local configuration had the legacy customer website origin `https://bigisub.ng`; the current API documentation specifies `https://api.bigisub.ng`, `GET /api/v2/vtu/data/plans/`, and `GET /api/v2/vtu/cable/plans/`, with `Authorization: Token …`. Catalogue GETs now use short timeouts, no proxy environment, reject redirects and unapproved origins, sanitize upstream errors, and retry once only for transport or provider 5xx failures. The backend still returns 502 when the provider is unavailable, credentials are rejected, or the provider contract fails. This machine could not resolve external DNS during a live read-only catalogue check, so the production 502’s precise runtime cause remains unconfirmed.
- The authenticated data catalogue continues to show only provider-returned, enabled products that have an active centralized `ProductPriceVersion`. It returns the configured price version and customer total. No local product identifiers or selling prices were added as fallbacks. Explicit featured promotions use the same versioned price terms and are exposed only inside their start/expiry window. The backend refuses promotional prices below provider cost or above the regular price.
- Admin pricing can publish product price versions with a data plan’s featured flag, promotional price and dates. Price history is preserved, and publication still uses the existing super-admin permission and audit transaction. No database migration was needed because the additional fields are within the existing JSON pricing terms.
- Flutter now provides normalized Nigerian phone entry, the native single-contact phone picker, an NCC-prefix-based likely-network suggestion with manual operator correction, responsive 2/3-column plan cards, Hot Deals/Daily/Weekly/Monthly tabs and conditional Night/Other tabs. The operator identifiers remain the documented provider IDs 1–4. No network-logo files were present in the project, so selectable operator initials are used until approved logo assets are supplied. Prefix mapping is only a suggestion because number portability can change the serving network. [NCC allocation table](https://ncc.gov.ng/operators/mobile-number-allocation-table)
- Selecting a plan now leads through the existing server quote and transaction-PIN-confirmed `POST /api/v1/utilities/purchases/{id}/confirm` flow. The client sends product, recipient and face value only. Selling price, fees and purchase availability are computed by the existing backend engine. Wallet and purchase history providers refresh after completion, and an in-session receipt includes reference, operator, recipient, bundle, validity, amount and status. No live purchase adapter was enabled.
- The customer website data page uses the same authenticated BigiSub catalogue, wallet, utility quote, purchase-confirmation and history endpoints. Operator and category filtering are responsive, and the UI shows only backend promotion flags and prices. The browser does not independently calculate the selling price.
- BigiSub’s published contract confirms network IDs 1 MTN, 2 Glo, 3 Airtel, 4 9Mobile, numeric catalogue plan IDs, the 11-digit local phone number format, and `plan_disabled` availability. The published catalogue is a live credential endpoint, not a sandbox. [BigiSub data API documentation](https://rif.africa/technotronics/api/bigisub/data)
- Paystack and Topify were not activated by this change. Topify’s customer provisioning and verified settlement-to-wallet path remain incomplete and require merchant entitlement and authoritative settlement support. Paystack dedicated account/transfer enablement remains merchant-dependent. No payment credentials or live rails were changed.
- No Alembic migration was added. Existing financial ledger, purchase reservation, reconciliation and idempotent reversal code was reused. The isolated PostgreSQL tests remain unavailable because this session has no `PHASE2_TEST_DATABASE_URL`; those tests are reported as skipped, not passed.
- Current follow-up checks at the time of this entry reported Python compilation and 28 backend tests with 19 subtests passing and 54 database tests skipped. Flutter analysis passed after removing three findings from the first pass, and 61 Flutter tests passed including 320 px and 720 px data-screen rendering/selection tests. A debug APK built successfully before the final small prefix/receipt-only edits and must be rebuilt after those edits. Next.js lint and production build passed for the first website implementation; direct `npx tsc --noEmit` passed. Rerun all three frontend checks after final edits before release.
- Production backend health and BigiSub catalogue requests were unreachable from this session. No production configuration, migration, deployment, payment, purchase, customer account, or administrator record was changed.

### Final validation after the last source edits

- Backend: Python 3.12 `compileall` passed; application import passed; Alembic has one head, `f20a91c3d27b`; full available suite passed 29 tests and 19 subtests. Fifty-four database-backed tests were skipped because no isolated `PHASE2_TEST_DATABASE_URL` was available.
- Flutter: `flutter pub get`, `flutter analyze` with no issues, and all 61 tests passed. `flutter build apk --debug` passed. Output is `galaxyalpa_mobile/build/app/outputs/flutter-apk/app-debug.apk` (approximately 199 MB). ADB reported no connected devices, and its server could not start, so there was no physical-device installation or purchase-flow validation.
- Website/admin: `npm run lint` passed with zero warnings, `npx tsc --noEmit` passed, and `npm run build` passed. The data page is `/app/bigisub/data` and admin price controls remain on `/pricing`.
- Environment and release: local configuration indicates a BigiSub API key is set, but purchases are disabled and no verified BigiSub services are configured. The read-only provider probe failed at DNS resolution from this environment. Production `/health` was also unreachable. Railway was not deployed, no source was pushed, and no production database or provider settings were changed. A real production database backup, Railway linked project and verified production state, actual website origins, rotated credentials, and merchant capability evidence remain release blockers.

## Final release execution attempt

- Added and locally committed the reviewed BigiSub catalogue and promotion changes as `4737a9c` on `main`. The commit contains only `app/api/v1/routes/bigisub.py`, `app/api/v1/routes/pricing.py`, `app/bigisub/client.py`, `app/core/config.py`, and `tests/test_bigisub_catalogue.py`. Other pre-existing working-tree changes and `.railway/` were left uncommitted and untouched.
- `git ls-remote origin refs/heads/main` failed because this environment could not resolve `github.com`. No dry-run or real push was attempted. The existing source connection is production-linked, so pushing remains blocked pending repository reachability and production backup/migration checks.
- Railway access is authenticated as `musasaniontime`, but that account's accessible project list does not contain `c63bcad5-6331-42e4-9b35-88a37acd3a50`. Describing that project returns a viewer-role access error. No Railway variables, deployments, databases, backups, logs, or domains were changed or read.
- Local PostgreSQL tooling exists, but `127.0.0.1:5432` had no response and this session could not inspect Windows services. `PHASE2_TEST_DATABASE_URL` was absent. The 54 database integration tests remain unexecuted, and the admin provisioning script was not run against a database.
- The requested production-URL Android release APK built at `galaxyalpa_mobile/build/app/outputs/flutter-apk/app-release.apk`, SHA-256 `7353ECA1D1C51C7978ED63D527227BC486E4B57AF2636F9A9DF0E83D47428176`. The Android release build configuration signs with the debug key. Treat this APK as a local validation artifact, not a distributable production package. ADB listed no device and could not start its local server.
- Topify documentation specifies `https://apipay.topify.ng/api/v1`, Bearer secret-key authentication, a required approved `businessId` for dedicated account reservation, and HMAC-SHA512 signed webhook events in kobo. Existing code remains a sandbox-only quarantined-event path. Dedicated customer account persistence and verified settlement-to-wallet posting are incomplete. Dedicated accounts stay disabled pending merchant Business ID approval and validated accounting/reconciliation. [Topify API documentation](https://pay.topify.ng/docs)
- The BytID implementation uses the documented `POST /v1/kyc/requests` hosted-verification flow and `/kyc/requests/{id}` lookup. The customer route translates upstream transport, authentication, HTTP, or response-validation failures into a sanitized 502. Since DNS and production access were unavailable, the live 502 cause cannot be isolated to credentials, key restrictions, request data, or provider availability. [BytID API documentation](https://www.bytid.com/docs)
- Paystack code contains customer, dedicated-account, checkout, webhook, verification, and reconciliation paths. The provider is disabled by configuration in this release, merchant entitlements and the actual dedicated-account provider slug were not confirmed, and no live payment operation was attempted.

## Critical startup correction follow-up — 2026-12-21

- Railway production deployment `ce3ec30f-f9b0-4ab2-9f5b-b0312ad6e52c` is crashed on commit `67e432e`. Its deployment log confirms the preview-only financial guard was invoked during hosted startup.
- Local `app/core/deployment.py` separates mandatory hosted security from preview restrictions. Hosted security validates HTTPS CORS, explicit trusted hosts, signing secret and private/TLS PostgreSQL. Preview financial prohibitions run only when `ALPA_DEPLOYMENT_PREVIEW=true`.
- Hosted provider readiness now disables invalid optional provider capabilities independently. Hosted Paystack test keys cannot activate hosted spendable-wallet funding. Core hosted security failures, unsigned ChangeNOW callbacks and legacy opening fixtures remain fatal.
- Added startup-mode tests for hosted security, preview restrictions, optional provider failure isolation, hosted sandbox Paystack denial and core security failures.
- Verification: full locally available backend suite 38 passed, 54 skipped, 19 subtests passed. Skips are database integration tests because isolated PostgreSQL is unavailable. Python compilation and application import passed. Three warnings are dependency deprecation and pytest cache permission warnings.
- Railway production currently reports the backend crashed. `/health`, `/ready` and `/openapi.json` are unreachable from this environment. PostgreSQL and Redis services report healthy, but production variables are redacted to this OAuth session, preventing safe inspection of the payment capability flags. PostgreSQL has zero Railway backups and no backup schedule.
- Current local branch is `main`, five commits ahead of `origin/main`. The new release-hardening changes are uncommitted. Git index write is explicitly denied by the execution environment; no lock file exists and no Git process was found. The untracked `.railway/` directory was preserved and not staged.
- Do not deploy until owner-reviewed production flags confirm payment capabilities remain disabled as intended, a recoverable PostgreSQL backup exists, and the staged release diff is reviewed. Topify account reservation and verified settlement are still incomplete; no production provider activation is authorized.

## BigiSub catalogue persistence correction — 2026-12-23

- Root cause: the prior administration refresh assembled supplier rows for the response but did not persist supplier products. The saved view queried only immutable price versions, so it could show only priced records after reload.
- Added the durable `bigisub_catalogue_products`, `bigisub_catalogue_syncs`, and `bigisub_catalogue_alerts` tables in additive Alembic revision `b7c4e1d9a602`, directly after `f20a91c3d27b`. The revision was validated against fresh disposable PostgreSQL databases, including downgrade and re-upgrade, and has not been applied to the production database.
- Supplier synchronization now persists verified provider identifiers, service/network/product metadata, plan size and validity when supplied, provider costs, limits and availability. It preserves existing immutable customer price versions, marks products unavailable only after a successful service response omits them, and records partial/failed provider responses without deleting saved rows. Duplicate provider rows are rejected for that service sync.
- A database advisory lock prevents overlapping manual and scheduled synchronization. The scheduler defaults to enabled at a configurable 30-minute interval. `BIGISUB_CATALOGUE_AUTO_SYNC_ENABLED=false` can disable it and the interval setting is bounded from 5 to 1440 minutes. The isolated test runner explicitly disables the scheduled real-provider calls.
- Supplier cost increase alerts are durable and administrator-visible in the pricing page. Current supplier cost and current expected margin are displayed separately from the cost captured in an approved price version. A product is withheld from customer utility lists and quotes when the current supplier cost exceeds its approved customer total plus the configured profit floor. Confirmed purchase intents bind the current supplier cost and reject if it changes before confirmation.
- The authenticated admin catalogue endpoint continues to return saved products on non-refresh reads. `refresh=true` now performs supplier reads and persists them. The sync response contains retrieved, created, changed, unchanged, unavailable and awaiting-pricing counts, provider status/errors and supplier-cost changes. Customer utility APIs expose only synced, available products with active approved prices.
- Backend validation on Python 3.12: compileall and application import passed. Isolated full regression passed with 54 unit tests and 55 PostgreSQL-backed integration tests. The complete Alembic chain reached `b7c4e1d9a602`; the test runner also downgraded and re-upgraded the complete chain successfully. Tests use synthetic provider responses and no live purchases.
- Website validation: Next.js lint passed with zero warnings, TypeScript passed, 9 website tests passed, and the production build passed. The pricing refresh message now reflects backend synchronization counts and provider failures; the page surfaces cost-change alerts and acknowledges review through the backend.
- No production migration, supplier synchronization, account change, financial operation, Railway deployment or Vercel deployment has occurred. The validated backend catalogue branch was pushed as commit `0c56c5ff68832249905230d83fdd35c90cfa69f0`. Railway reports the production PostgreSQL service has no backups and no backup schedule, and manual backups are unavailable on the current workspace plan. The website correction is committed locally as `8062224b46524cca6944ef8bccb65f1936f7f369` but its push was rejected because this environment used the `GALAXYALPA` identity, which has no write permission to the website repository; the configured `sarkielyakub-design` token is invalid in this environment. Production catalogue persistence and dashboard counts therefore remain unverified.
- Local branch is `release/catalogue-persistence`, based on the published `release/pricing-catalogue-safety` release. `.railway/` remains untracked and was deliberately excluded. The payment branch and its changes were not merged into this catalogue branch.
- Customer data-plan follow-up: the authenticated API now returns a `catalogue_status` summary distinguishing empty supplier catalogues, plans awaiting administrator pricing, unavailable/stale products, and eligible/featured products while retaining the existing `success` and `data` fields. API errors remain HTTP errors rather than empty catalogues. Integration coverage uses synthetic provider ID `93` and validates returned/eligible/priced/unpriced counts.
- Mobile data-plan follow-up: filters only plans with backend-issued product identifiers and positive authoritative face-value and total-price fields. `All Plans` is available, default selection falls back to a nonempty category when no featured promotion exists, and Hot Deals is shown only for featured active promotions. Category fallback is calculated against the selected network; zero wallet balance does not gate browsing. Validity classification and MTN/Glo/Airtel/9Mobile network selection have focused widget/utility tests.
- Production browser observation on 2026-12-23: the authenticated admin pricing page visibly showed one saved product, one active, zero disabled, zero featured and zero unpriced. BigiSub product 93 was shown as `mtn · 1 GB · DataTransfer · 30 Days SME`, provider availability unverified/stale, supplier cost ₦610.00 and saved selling price ₦616.40. This is an admin saved-pricing view only, not the authenticated customer `/api/v1/bigisub/data/plans` response. No customer token/session was available to capture that response body, so customer endpoint production counts and eligibility remain unverified.
- Follow-up regression execution: complete backend unit and PostgreSQL integration suites passed after the response-summary change (54 unit, 55 integration; fresh loopback-only databases, full migration chain to `b7c4e1d9a602`). The ID 93 data API integration case passed separately. Python compilation/import passed. Flutter analysis passed, all 65 tests passed and the debug APK rebuilt successfully. No APK was installed on a device in this follow-up.

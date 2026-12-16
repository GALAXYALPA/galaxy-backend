# Payment infrastructure and account security

## Local environment and availability

Use the original FastAPI checkout and the isolated demo database `alpa_demo`. Host port 8008 serves the demo. Map Android port 8000 to that backend with `adb -s R3CX605KJ2F reverse tcp:8000 tcp:8008`. Flutter reads `API_BASE_URL` at build time and supplies its own API path prefix. For a debug build use `--dart-define=API_BASE_URL=http://127.0.0.1:8000 --dart-define=PAYSTACK_SANDBOX_ENABLED=true`. The previous Add Money message was caused by an absent `PAYSTACK_SANDBOX_ENABLED` flag, regardless of connectivity or provider status. The current screen also reports server capability and independent NGN eligibility.

## Provider contracts

Topify Gateway is operated by Topify Digital Services Limited in Nigeria. Its developer reference uses `https://apipay.topify.ng` for the merchant API, with bearer test credentials, documented customer and dedicated account APIs, and raw-body HMAC-SHA512 in `X-Topify-Signature`. Its marketing site uses a different hostname in one checkout example. Use the developer-reference host for the sandbox adapter. Confirm the approved business ID, available bank rails and their identity requirements, settlement schedule and pricing with the merchant account. [Topify developer documentation](https://pay.topify.ng/docs)

The Topify sandbox adapter supports customer creation, dedicated account reservation and lookup, and reference verification. The signed-event inbox deduplicates exact deliveries and validates status, currency, and integer amounts. The published verification example confirms reference, amount, fee and status, but does not independently return currency and the credited bank account. The operator can compare amount and fee against verified readback. Customer Topify account display, live provisioning, automatic wallet credit, and automated settlement and reversals require merchant confirmation of the ownership and settlement contract. Provide the sandbox secret key and webhook secret through the backend environment if authorised to test. Sandbox tests must not credit real wallets.

Paystack checkout, assigned bank accounts, bank resolution, transfer recipients and withdrawal reconciliation continue through the existing integration. Use a test key for sandbox payments. Dedicated accounts need separately enabled DVA entitlements, the approved bank slug, and applicable identity validation. Live transfers need their own entitlement, limits and controls. Existing Paystack webhooks remain supported at the legacy path and at `/api/v1/webhooks/paystack`. The handler validates legacy raw-body signatures and the documented optional signed-header format before storing routing identifiers. [Paystack DVA guide](https://paystack.com/docs/payments/dedicated-virtual-accounts/) · [Paystack webhook guide](https://paystack.com/docs/payments/webhooks/)

## Provisioning and ledger

`GET /api/v1/payments/capabilities` and `deposit-methods` expose current capability. `deposit-accounts` and `deposit-accounts/status` return the caller's stored account snapshot. `POST /api/v1/payments/deposit-accounts/provision` enqueues one Paystack account job for that customer and mode. Approved NGN reviews enqueue eligible customers when the DVA capability is enabled. Registration still creates the NGN wallet and referral profile without sending a provider request. The existing direct Paystack routes continue to support account request, checkout, verification, and history.

The scheduled reconciliation script processes Paystack webhook events and account jobs in bounded batches. It waits on ambiguous provider creation and uses lookup and reconciliation before any further progress. An authorised super administrator can preview backfill counts, queue bounded batches with an approval reference, and audit a failed-job retry. The admin payment page displays the queue and Topify event verification.

Authoritative Paystack verification records provider fees when present. With the existing accounting-posting switch enabled after reconciled opening balances, a live wallet credit and its gross pending-settlement and customer-liability entries post atomically. Approved settlement still moves cash to safeguarded funds and records fees under the existing accounting flow. Booked deposits require independently reconciled reversals. Customer-paid or platform markup fee configuration and integrated pre-checkout fee quotes remain pending. Preserve Paystack and historical Monnify data. Keep checkout and other live initiation disabled in demo environments.

## Security

Migration `e1284e66d172` follows `c72fb8a9e431`. It adds PIN recovery challenges, rotating device sessions and replay records, Paystack provisioning jobs and per-deposit fee metadata, and the Topify event inbox.

The legacy PIN API and four-digit format remain compatible. Status, explicit create/change routes, and password-reauthenticated recovery use verified email, a ten-minute one-time challenge, a sixty-second resend cooldown, five attempts, and a signed-in session binding. Recovery revokes customer sessions and old withdrawal quotes stop matching after a PIN change. Recovery needs the existing verified-email and SMTP configuration.

Flutter uses local_auth for device capability detection and uses the secure-storage biometric vault to guard the refresh credential. The Android vault uses strong biometric authentication for each access. iOS uses a device-only passcode-protected Keychain item tied to the current biometric set. Credentials rotate through the backend and replay of a used credential revokes its session. Password sign-in remains available. Keep sensitive values out of diagnostic logs.

Native recognition requires on-device validation. Configure production Android signing and validate the iOS Keychain and signing configuration on macOS before mobile release.

## Source inventory

- Backend routes: `app/api/v1/routes/auth.py`, `pin_recovery.py`, `device_sessions.py`, `sessions.py`, `payment_capabilities.py`, `paystack.py`, `admin_paystack.py`, `topify.py`, and `verification_capabilities.py`.
- Backend services and configuration: `app/auth/sessions.py` is reused by the new routes. Changed files are `app/paystack/provisioning.py`, `app/paystack/deposits.py`, `app/paystack/withdrawals.py`, `app/services/topify.py`, `app/models/paystack.py`, `app/core/config.py`, `app/core/rate_limits.py`, `app/main.py`, `.env.example`, `scripts/run_reconciliation.py`, and `tests/test_phase2.py`.
- Flutter payment files: `lib/features/wallet/deposits/add_money_screen.dart`, `virtual_account_screen.dart`, `checkout_coordinator.dart`, `deposit_status_screen.dart`, `deposit_repository.dart`, and `deposit_models.dart`.
- Flutter security files: `lib/features/auth/data/biometric_vault.dart`, `lib/features/auth/providers/auth_provider.dart`, `lib/features/auth/screens/biometric_settings_screen.dart`, `security_screen.dart`, `login_screen.dart`, `pin_recovery_screen.dart`, `lib/core/api/api_client.dart`, and `test/payment_security_test.dart`. Platform configuration includes `pubspec.yaml` and dependency lock, Android manifest and activity themes, and `ios/Runner/Info.plist`.
- Next.js: customer `app/app/wallet/page.tsx`, `app/app/profile/page.tsx`, and `app/app/profile/pin-recovery/page.tsx`. Administration `app/finance/payments/page.tsx` and `components/layout.tsx`.

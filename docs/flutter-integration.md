# ALPA GALAXY Flutter integration

Use the environment-specific backend HTTPS origin. Customer paths below start at `/api/v1`. Send JSON and `Authorization: Bearer <access_token>` on authenticated routes. Keep credentials out of logs. UUIDs, references, bank codes, account numbers and memos are strings. Paystack financial amounts use integer kobo. Wallet and ChangeNOW decimal amounts are strings. Timestamps are ISO 8601.

## Authentication, PIN and KYC

| Method and path | Request | Success response |
| --- | --- | --- |
| `POST /auth/register` | `{email,password,phone?,first_name?,last_name?}`. Password 8–128 characters. | `201 {id,email,wallet_currency,account_number,bank_name,bank_code,message}`. The new internal wallet is NGN and bank fields are null. |
| `POST /auth/login` | `{email,password}` | `{access_token,token_type:"bearer"}` |
| `GET /auth/me` | No body | `{id,email,phone,first_name,last_name,is_verified,is_active,created_at,has_transaction_pin}`. Phone and names may be null. |
| `POST /auth/forgot-password` | `{email}` | `{message}` |
| `POST /auth/reset-password` | `{token,new_password}` | `{message}` |
| `POST /auth/transaction-pin` | `{pin,current_pin?}`. Four ASCII digits. Supply `current_pin` when replacing an existing PIN. | `{message,pin_set:true}` |
| `GET /kyc` | No body | `{status,verification_url}` |
| `POST /kyc/submit` | No body | Same KYC object, creating the first attempt if needed |
| `POST /kyc/reconcile` | No body | Same KYC object after checking the provider |
| `POST /kyc/resubmit` | No body | Same KYC object. Rejected or expired attempts may be restarted. |

Customer JWT lifetime is controlled by `ACCESS_TOKEN_EXPIRE_MINUTES` and defaults to 60 minutes. This API has no refresh route. On an invalid or expired bearer token, clear the stored session and sign in again. An incorrect transaction PIN can also return 401. Keep that error in the PIN flow. A temporary PIN lock returns 429 and `Retry-After` in seconds. `is_verified` on the profile is independent of financial eligibility.

Configure `FRONTEND_URL` to the hosted site handling `/reset-password?token=...` and configure SMTP. If the mobile app handles the link, coordinate HTTPS App Links or Universal Links for that domain, with a web fallback. The reset token is single-use and expires in 30 minutes. Keep it out of telemetry and submit it only to the reset endpoint. A reset does not issue a new access token.

KYC status values are `not_started`, `pending`, `approved`, `rejected`, `expired`, and `revoked`. Open the complete HTTPS `verification_url` including its fragment in a browser that supports camera permissions. Only display the verification action for a pending attempt. Configure optional server setting `BYTID_REDIRECT_URL` to the coordinated HTTPS return page or verified mobile link. Treat the return as navigation and call `POST /kyc/reconcile` or refresh `GET /kyc` on resume. Redirect query fields provide no proof of approval. Existing verification links retain their original redirect configuration. Only approved live KYC can authorize restricted financial operations. [BytID verification-link API](https://www.bytid.com/docs)

## NGN wallet and Paystack

| Method and path | Request | Success response |
| --- | --- | --- |
| `GET /wallet` | No body | `{id,user_id,currency,balance,status,created_at,updated_at,account_number,bank_name,account_name}`. Nullable account fields are historical Monnify details. |
| `GET /wallet/transactions` | No body | Array of `{id,wallet_id,reference,transaction_type,direction,amount,balance_before,balance_after,currency,status,provider,provider_reference,description,created_at}`. Provider fields and description can be null. |
| `POST /paystack/customer` | No body | `{customer_code,mode}`, where mode is `live` or `test` |
| `POST /paystack/virtual-account` and `GET /paystack/virtual-account` | No body | `{status,account_number,bank_name,account_name}`, where status is `not_started`, `pending`, `active`, `inactive` or `failed`. Account fields are nullable. |
| `POST /paystack/deposit/initialize` | `Idempotency-Key` and `{amount_kobo,channels?}`. Allowed channels are `card`, `bank`, `ussd`, `bank_transfer`. Default is `["card","bank_transfer"]`. | Deposit object with nullable `authorization_url` for hosted checkout |
| `GET /paystack/deposit/verify/{reference}` | No body | Deposit object |
| `POST /paystack/deposit/{reference}/release` | No body | Deposit object after checking held-fund eligibility |
| `GET /paystack/deposits?offset=0` | Up to 100 per page | Array of deposit objects |

A deposit object contains `{reference,mode,source,amount_kobo,currency,status,under_review,transaction_id,created_at}`. Source is `checkout` or `virtual_account`. Status values are `pending`, `held`, `credited`, `reversed`, and `test_verified`. Transaction ID is nullable. Checkout redirects trigger verification, never local crediting. Held and test payments do not contribute to spendable NGN. A dispute or conflicting settlement can restrict spending even when the wallet displays a positive ledger balance.

Show Paystack virtual-account instructions only for active accounts. The account name comes from an authenticated Paystack response matched to the stored account and customer. Hide the name when the server returns null. Use hosted checkout when dedicated virtual accounts are unavailable. Registration is independent of either provider. History and eligible releases use the owning customer session. [Paystack dedicated account API](https://paystack.com/docs/api/dedicated-virtual-account/)

Use the [withdrawal contract](paystack-withdrawals.md) for exact bank, beneficiary, quote, submission and history schemas and status values. Require `available:true` and an unexpired quote before confirmation. Keep the original idempotency key after a network failure. Use the returned reference and status to track accepted transfers. Never use the wallet ledger balance as the withdrawal eligibility check.

## ChangeNOW

The [ChangeNOW contract](changenow-integration.md) covers directory and network discovery, market estimates, validation, limits, quotes, destination and memo validation, creation, provider deposit instructions, tracking, customer history, AML review, idempotency and operator reconciliation. Use provider estimates only as informational prices. Show funding instructions only when the response contains `deposit_address`. Preserve order references and direct users in `hold` or `verifying` to the official provider tracking page.

Live Paystack deposits and withdrawals and live ChangeNOW exchange creation remain disabled. The integration is external-wallet crypto-to-crypto. Keep Paystack-funded crypto purchases, crypto-to-Paystack settlement and managed crypto custody unavailable. Historical Monnify records remain under `/wallet/transactions` and `/monnify/deposits`. An existing held legacy deposit can be checked for release with `POST /monnify/deposits/{reference}/release`. New Flutter funding and payout flows should use Paystack contracts.

## BigiSub utilities

Existing authenticated purchases under `/bigisub` are `POST /airtime/purchase` with `{network,phone_number,amount,airtime_type?,pin}` and `POST /electricity/purchase` with `{disco,meter_number,meter_type,amount}`. The amount is a string, `airtime_type` defaults to `vtu`, and `meter_type` is `prepaid` or `postpaid`. Success bodies are provider JSON. The PIN in the airtime contract goes to BigiSub and is separate from the ALPA transaction PIN. The existing handlers call BigiSub directly, with no ALPA wallet reservation, purchase reconciliation or ALPA idempotency contract. These purchases were audited from source without funded calls.

The following authenticated catalogue routes return provider JSON. Purchase support remains unavailable in ALPA. The provider routes below document capabilities for a separately approved integration.

| Service | ALPA catalogue GET under `/bigisub` | BigiSub capability missing in ALPA |
| --- | --- | --- |
| Data | `/data/plans` | [Purchase a data plan](https://rif.africa/technotronics/api/bigisub/data) by network and plan ID |
| Cable television | `/cable/plans` | [Purchase a cable subscription](https://rif.africa/technotronics/api/bigisub/cable-tv) for the smart card |
| Exam and result PIN | `/result-checker/prices` | [Purchase result-checker PINs](https://rif.africa/technotronics/api/bigisub/education) by exam type and quantity |
| Recharge PIN | `/recharge-pin/plans` | [Purchase printable recharge vouchers](https://rif.africa/technotronics/api/bigisub/recharge-pin) by denomination and quantity |
| Smile internet | `/smile/plans` | [Top up a Smile account](https://rif.africa/technotronics/api/bigisub/isp) by provider account and plan |
| Betting | `/betting/billers` | [Biller products, customer validation, funding and requery](https://rif.africa/technotronics/api/bigisub/betting) |

## Error handling

Use the HTTP status and parse `detail` as either a message string or a validation array with `loc`, `msg`, and `type`. Some FastAPI validation responses include extra fields. Sensitive auth and withdrawal routes redact input values. Typical statuses are 401 for failed authentication or PIN, 403 for eligibility, 404 for a missing or inaccessible record, 409 for a stale quote or other state conflict, 422 for request validation or a configured limit, 429 for PIN lock, 502 for an unconfirmed provider response and 503 for unavailable configuration or a disabled feature. Use resource status and the documented reconciliation flow after any ambiguous submit outcome.

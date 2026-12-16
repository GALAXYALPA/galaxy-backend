# Paystack NGN withdrawals

All customer routes require an existing ALPA GALAXY bearer token. The customer supplies only a bank code, account number, beneficiary ID, amount and transaction PIN as appropriate. Treat UUIDs, bank codes, account numbers and references as strings. Amounts and fees are JSON integers in kobo. Timestamps are ISO 8601 UTC. Errors use `{"detail":"..."}` or a validation error list. A PIN lock returns HTTP 429 with `Retry-After` in seconds.

## Customer API

| Method and path under `/api/v1/paystack` | Request | Success response |
| --- | --- | --- |
| `GET /banks` | Optional query `q` up to 100 characters, searched by name or code | `200 {"banks":[{"code":"001","name":"Example Bank"}],"stale":false}` |
| `POST /validate-bank-account` | `{"bank_code":"001","account_number":"0000000001"}` | `200 {"bank_code":"001","bank_name":"Example Bank","account_number":"0000000001","account_name":"RESOLVED NAME","ownership_verified":false}` |
| `POST /beneficiaries` | Same bank account request | `200` beneficiary object. Repeating the same request returns the existing beneficiary |
| `GET /beneficiaries` | Optional integer query `offset`, default 0, 100 results maximum | `200` array of beneficiary objects |
| `POST /withdraw/quote` | `{"beneficiary_id":"<uuid>","amount_kobo":20000}` | `200` quote object, including an unavailable state. A foreign or unknown beneficiary returns 404. |
| `POST /withdraw` | Header `Idempotency-Key` and `{"beneficiary_id":"<uuid>","amount_kobo":20000,"transaction_pin":"1234","quote_token":"<opaque token>"}` | `202` withdrawal object, which can already report a final state |
| `GET /withdrawals` | Optional integer query `offset`, default 0, 100 results maximum | `200` array of withdrawal objects |
| `GET /withdrawals/{reference}` | Server-generated withdrawal reference | `200` withdrawal object for its owner |

`bank_code` is 3 to 12 ASCII digits, `account_number` exactly 10 ASCII digits, and `transaction_pin` exactly 4 ASCII digits. Do not strip leading zeroes. The idempotency key is 1 to 100 characters from letters, digits, dot, underscore, colon and dash. Store a new random key for each intended withdrawal and reuse that key and the same beneficiary and amount on every retry. A changed payload under the same key returns 409. A 202 response means read `status` and use the detail route to refresh. Never initiate a replacement solely because a transfer is pending, unknown, or an HTTP response was lost.

The quote shape is:

```json
{
  "beneficiary_id": "<uuid>",
  "currency": "NGN",
  "amount_kobo": 20000,
  "fee_kobo": 100,
  "total_debit_kobo": 20100,
  "minimum_kobo": 10000,
  "maximum_kobo": 100000,
  "daily_limit_kobo": 150000,
  "daily_remaining_kobo": 130000,
  "available_spendable_balance_kobo": 100000,
  "beneficiary_eligible": true,
  "available": true,
  "unavailable_reasons": [],
  "expires_at": "2026-12-08T12:05:00Z",
  "quote_token": "<opaque token>"
}
```

Amounts are examples in integer kobo. With missing or inconsistent financial configuration, fee, total, minimum, maximum, daily limit and daily remaining are null. An unavailable quote has null `quote_token` and `expires_at`. Reasons are `configuration_unavailable`, `withdrawals_disabled`, `kyc_required`, `beneficiary_ineligible`, `pin_required`, `pin_locked`, `wallet_unavailable`, `amount_outside_limits`, `daily_limit_exceeded`, and `insufficient_balance`. Wallet restrictions result in zero spendable kobo. Held deposits stay outside this balance.

Quote before displaying confirmation. The quote performs local eligibility checks and neither reserves funds nor contacts the bank. It expires after at most five minutes or at the UTC daily limit reset, whichever is sooner. Submission rechecks current KYC, PIN, beneficiary and bank mapping, funds and limits. A missing, expired, or mismatched quote blocks new requests. If financial terms change, refresh and confirm the new quote before retrying. For an already accepted request, the same idempotency key and payload return the stored intent without a fresh quote while authorization and PIN checks still apply. Treat the token as opaque. Keep it out of logs.

The beneficiary shape is:

```json
{
  "id": "<uuid>",
  "bank_code": "001",
  "bank_name": "Example Bank",
  "account_last4": "0001",
  "account_name": "RESOLVED NAME",
  "status": "pending_review"
}
```

Beneficiary status is `pending_review` or `verified`. A verified beneficiary is tied to the current approved live BytID attempt. Paystack account resolution displays a bank-provided name. Staff independently check that the account belongs to the identity verified by BytID, record a restricted evidence reference, and approve or revoke the beneficiary. The application stores the Paystack recipient ID and code internally. Customer profiles and submitted display names are never ownership evidence. A changed bank-resolved name blocks dispatch and requires a new review.

The withdrawal shape is:

```json
{
  "reference": "wd-<32-lowercase-hex-digits>",
  "beneficiary_id": "<uuid>",
  "amount_kobo": 20000,
  "fee_kobo": 100,
  "total_debit_kobo": 20100,
  "currency": "NGN",
  "status": "pending",
  "transaction_id": "<uuid>",
  "refund_transaction_id": null,
  "created_at": "2026-12-07T10:00:00Z"
}
```

Kobo values shown here are examples and are not fee defaults. The principal is transferred to the beneficiary. Principal plus the configured fee is reserved from the wallet. The daily principal limit runs on UTC calendar days and counts all intents created that day, including refunded attempts.

| Status | Customer meaning |
| --- | --- |
| `queued` | Reservation committed and waiting for dispatch |
| `unknown` | Dispatch may have occurred. Funds remain reserved while Paystack is checked |
| `pending` | Paystack is processing the transfer |
| `approval_required` | Paystack requires merchant-side OTP or approval |
| `provider_review` | Paystack reports abandoned, blocked or rejected. Funds remain reserved for operator review |
| `completed` | Paystack reports success. The receiving bank can still take time to post it |
| `failed`, `reversed` | Paystack confirmed the outcome and the full reservation was restored once |
| `conflict` | Provider status contradicts the settled ledger. Spending is restricted pending finance review |

An existing PIN now requires `current_pin` when calling `POST /api/v1/auth/transaction-pin` with the replacement `pin`. First-time setup still accepts just `pin`. Five incorrect attempts within 15 minutes lock transaction PIN checks for 15 minutes. Monnify and Paystack share the same database-backed limiter.

## Operator API and activation

The super-admin routes below use a separate admin bearer token.

| Method and path | Request | Success response |
| --- | --- | --- |
| `GET /api/v1/admin/paystack/beneficiaries` | Required `user_id` UUID query and optional `offset` | Beneficiary objects with `user_id`, nullable `kyc_attempt_id` and `account_number` |
| `POST /api/v1/admin/paystack/beneficiaries/{identifier}/approve` | `{"confirmed_account_name":"RESOLVED NAME","evidence_reference":"CASE-123"}` | Beneficiary object |
| `POST /api/v1/admin/paystack/beneficiaries/{identifier}/revoke` | `{"reason":"Ownership evidence no longer valid"}` | Beneficiary object |
| `GET /api/v1/admin/paystack/withdrawals` | Optional `offset` | Withdrawal objects with `user_id`, nullable `provider_status`, `transfer_code` and `checked_at` |
| `POST /api/v1/admin/paystack/withdrawals/{reference}/reconcile` | Empty body | Withdrawal object |
| `POST /api/v1/admin/paystack/withdrawals/{reference}/retry` | `{"reason":"Verified missing transfer by reference"}` | Withdrawal object. Uses the original reference and funds reservation |
| `POST /api/v1/admin/monnify/withdrawals/{reference}/reconcile` | Empty body | `{"reference":"...","status":"...","transaction_id":"<uuid>"}` |

Use the existing authenticated Paystack webhook URL for transfer success, failure and reversal. Run `python -m scripts.reconcile_paystack` regularly. It drains the durable inbox, dispatches eligible queued withdrawals when enabled, and polls unresolved and completed transfers. Unknown submissions are queried by reference. Staff may retry a missing reference after investigation. The retry uses the same Paystack reference and requires fresh eligibility checks. Runbook cases include confirmed-provider inconsistencies, conclusive non-refund outcomes, unsent reservations blocked by changed eligibility, and OTP or merchant approval that cannot be completed. Keep these reservations intact until formally resolved. Handle merchant approval using the approved Paystack-side process and reconcile afterwards. Keep merchant OTP and approval credentials outside the customer application.

Keep the live and withdrawal flags false until written merchant approval covers this exact business model and payout flow. Configure approved minimum, maximum, UTC daily cap and fee in integer kobo, including an explicit zero if the approved customer fee is zero. Use the official origin, confirm payout entitlement, prefund the correct merchant account, configure the matching webhook signing mode, and verify provider and worker delivery before activation. Test keys cannot submit wallet withdrawals. Enabling Paystack withdrawals closes the Monnify customer initiation route. Existing Paystack deposits and ChangeNOW remain separate. The legacy Monnify reconciliation route verifies historical outcomes by reference, currency and amount before recording an idempotent refund.

Official references include the [transfer API](https://paystack.com/docs/api/transfer/), [transfer lifecycle](https://paystack.com/docs/transfers/how-transfers-work/), [recipient API](https://paystack.com/docs/api/transfer-recipient/), [bank directory](https://paystack.com/docs/api/miscellaneous/), and [account resolution](https://paystack.com/docs/identity-verification/verify-account-number/).

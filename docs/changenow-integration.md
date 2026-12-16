# ChangeNOW integration

This contract is for external-wallet crypto-to-crypto swaps. ChangeNOW generates a deposit address for each order, receives the deposit on the selected blockchain, and delivers the payout to the customer's destination address. ALPA GALAXY maintains exchange history. The API exposes no crypto custody balance, withdrawal, fiat funding, Paystack settlement, or private-transfer API.

## Authentication and identifiers

Customer routes use the existing bearer token and are under `/api/v1/changenow`. Exchange creation, standalone address checks, and access to funding instructions require current approved live BytID KYC. History remains available after KYC revocation. The client never supplies a ChangeNOW credential, partner payload, pay-in address, or provider status.

Discovery, market estimates, pair checks, limits and quotes can be called before KYC if the server has ChangeNOW credentials. A quote does not enable exchange creation. With live creation disabled, an otherwise eligible creation request returns 503. See the [consolidated Flutter contract](flutter-integration.md) for authentication and error handling.

Use the exact ticker and network returned by the catalogue. Send both networks for multi-network tickers. The backend infers a network only when the ticker has one catalogue match. Decimal amounts are returned as strings and clients should submit decimal strings. Blockchain addresses, memos and hashes are strings. Preserve leading zeroes in memos. Timestamps are ISO 8601.

## Discovery and verification

| Method and path | Request | Success response |
| --- | --- | --- |
| `GET /currencies` | Optional `flow=standard\|fixed-rate`, `q`, `network` | Array of `{ticker,network,name,buy,sell,isFiat,supportsFixedRate,hasExternalId,isExtraIdSupported,tokenContract,legacyTicker}`. The last two are nullable strings. |
| `GET /networks` | Optional `flow` | Sorted array of network identifiers |
| `GET /market-price` | `currency`, optional `quote_currency=usd` | `{currency,quote_currency,price,source,informational,retrieved_at}`. Price is the provider's informational amount for one unit of the base ticker. |
| `GET /validate` | `from_currency`, `to_currency`, optional `from_network`, `to_network`, `flow` | `{valid:true,from_currency,to_currency,from_network,to_network}` after matching the provider range |
| `GET /limits` | Same query as `/validate` | `{from_currency,to_currency,from_network,to_network,flow,min_amount,max_amount}`. A null maximum means the provider returned no maximum. |
| `POST /validate-address` | `{currency,network,address,extra_id?}` | `{currency,network,valid,activated,memo_checked}`. `activated` is nullable. |

Market prices are ticker-level ChangeNOW estimates without fees. The Flutter app should label them as informational, separate from exchange quotes. Price availability depends on partner access and upstream coverage. The server returns an error when the provider cannot confirm a price or validate an address.

`hasExternalId` describes a deposit memo requirement. `isExtraIdSupported` identifies an asset that accepts an extra ID on payout. The app must ask whether the receiving wallet requires a memo and include it when needed. The backend checks supported XRP destination-tag and Stellar memo syntax. On a network without implemented memo validation, supplying a memo returns 422. This avoids guessing network rules. Use the provider-returned pay-in memo exactly as supplied.

## Quotes and creation

`POST /quote` accepts `{from_currency,to_currency,from_network?,to_network?,from_amount,flow?}`. It returns the resolved pair, flow, `from_amount`, `to_amount`, `min_amount`, nullable `max_amount`, nullable `deposit_fee` and `withdrawal_fee` in the source and destination asset respectively, and nullable `warning`, `rate_id`, `valid_until`, and `quote_token`. The quoted output comes directly from ChangeNOW. A standard quote can change. The fixed-rate token binds the quote to the authenticated customer, pair, amount, rate ID and provider expiry.

`POST /exchanges` accepts the quote fields plus `address`, optional `extra_id`, `refund_address`, `refund_extra_id`, and `exchange_type=direct`. For fixed-rate creation, pass the `quote_token`. If also supplied, `rate_id` must match the token. Standard creation obtains a fresh estimate. The only order direction is direct, with a known input amount.

Generate a unique `Idempotency-Key` per intended order. The key accepts 1 to 100 letters, digits, periods, underscores, colons, or hyphens. Reuse the original key and payload when retrying. A different payload under the same key or an equivalent active exchange under a different key returns 409. HTTP 201 means confirmed creation, 200 means a replay of an existing confirmed exchange, and 202 means the intent has no confirmed provider ID. Poll the same exchange or contact support. A timeout can occur after ChangeNOW received the order, so the backend does not re-submit an uncertain order.

`GET /exchanges?offset=0&limit=50` returns the owner's cached exchange records, newest first, up to 100 per page. `GET /exchanges/{id}` accepts the local UUID and attempts an authoritative refresh when a provider ID exists. On a provider error, it returns the last committed record. Use `checked_at` when displaying how recently the record was verified. A missing or different owner's record returns 404.

Every exchange response contains the following fields:

- Identity and pair — `id`, `provider`, nullable `provider_transaction_id`, `from_currency`, `to_currency`, nullable `from_network` and `to_network` for historical records, `from_amount`, nullable `to_amount`, nullable `flow` and `rate_id`.
- Payout and refund — `destination_address`, nullable `destination_extra_id`, `refund_address`, and `refund_extra_id`.
- Funding — nullable `deposit_address`, `deposit_extra_id`, `deposit_memo_required`, and `deposit_valid_until`. Show a funding action only when `deposit_address` is present. Use the selected source network, exact amount, provider address and required memo. Funding details are withheld when live creation is disabled, KYC is invalid, the funding window has ended, or the provider is past the funding phase.
- Tracking — `status`, `compliance_required`, nullable `provider_tracking_url`, `payin_hash`, `payout_hash`, `refund_hash`, and `checked_at`, plus `created_at` and `updated_at`.

Expected status values are `new`, `waiting`, `confirming`, `exchanging`, `sending`, `finished`, `failed`, `refunded`, `expired`, `hold`, and `verifying`. Local statuses `creation_unknown` and `creation_blocked` need operator review or a fresh intent as advised. `hold` and `verifying` require customer or operator follow-up with ChangeNOW. Show the official tracking link and provider support. BytID approval does not satisfy a separate ChangeNOW AML check. Collect AML evidence through ChangeNOW's approved process.

## Operations and safety

`POST /api/v1/changenow/webhook` accepts a bounded JSON object with the provider transaction ID in `id`, `transactionId`, or `transaction_id`. The current partner reference does not document a native callback signing contract for this flow. For an ALPA-managed relay, set a high-entropy `CHANGENOW_WEBHOOK_SECRET`. The relay sends the Unix timestamp in `X-Alpa-Timestamp` and lowercase hex HMAC-SHA256 of `timestamp + "." + rawBody` in `X-Alpa-Signature`. The server checks a five-minute window and coalesces repeated signed bodies per exchange. `CHANGENOW_WEBHOOK_ALLOW_UNSIGNED=true` explicitly permits untrusted lookup hints only when a relay secret is absent. Both modes fetch status using the authenticated ChangeNOW API. A failed lookup leaves a durable reconciliation request. Callback financial fields are ignored.

Schedule `python -m scripts.reconcile_changenow` or use the super-admin `POST /api/v1/admin/changenow/reconcile` for a bounded reconciliation batch. Known exchanges reconcile even with creation disabled. An unknown provider ID requires operator investigation. If ChangeNOW enabled partner payloads, configure `CHANGENOW_PARTNER_PAYLOAD_ENABLED` before creating exchanges. The super-admin `POST /api/v1/admin/changenow/exchanges/{id}/recover` accepts `{"provider_transaction_id":"..."}`. It only binds an authenticated provider record whose echoed correlation and exchange details match the original intent. Without an echoed correlation, coordinate with ChangeNOW support. Historical admin history and reconciliation routes are retained.

Keep `CHANGENOW_LIVE_ENABLED=false` until operational approval. Configure a server-side partner key for the official API origin. Confirm enabled quote, address, fixed-rate, market and partner payload capabilities before activating the corresponding flows. Configure callback delivery or a relay and schedule reconciliation. Existing on-chain addresses previously shared with customers may still be usable externally. No live orders are made during automated tests.

[ChangeNOW partner API reference](https://changenow.io/api/docs) · [ChangeNOW support and partner capabilities](https://support.changenow.io/hc/en-us/articles/22686695418396-Integration-Transaction-management-and-troubleshooting) · [ChangeNOW AML policy](https://changenow.io/terms-of-use/aml-kyc)

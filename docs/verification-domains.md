# Verification domains

| Domain | Authority | Customer access |
| --- | --- | --- |
| Account | Existing authentication, account state, sessions, PIN and verified-email challenge | Registration creates the NGN wallet. Active accounts can log in, access history and manage beneficiaries. |
| NGN | Active NGN wallet plus the latest independent eligibility decision in the immutable administrative audit | Eligibility is necessary for spending and funding. Each rail continues to enforce its availability, identity, ownership, PIN, balance and limit rules. |
| Cryptocurrency | The current production-environment BytID attempt and authoritative provider updates | Active accounts can browse. Exchange creation and actionable deposit instructions require approved cryptocurrency verification. |

`GET /api/v1/auth/capabilities` exposes account and email status, independent NGN and cryptocurrency statuses, service eligibility and restriction reasons. Features still check transaction-specific eligibility at execution. `GET /api/v1/admin/users/{id}/capabilities` returns the same projection to administrators. `GET /api/v1/admin/users` supports `active`, `email_verified` and `ngn_approved` filters. The customer detail page shows BytID attempt history from `GET /api/v1/kyc/users/{id}/attempts`.

A super administrator can record an NGN decision with `POST /api/v1/admin/users/{id}/ngn-eligibility`. Submit `approved` and an opaque `evidence_reference` for a case reviewed under the NGN compliance process. Do not enter identity numbers or documents in the reference. Reviewers must establish regulatory and provider requirements independently before recording approval. This records a decision and reviewer in the audit log. Paystack account-name resolution confirms the provider's account record. Recipient ownership still requires independent approval. Provider confirmation remains required for credits and settlement.

## Migration and cutover

Revision `af186ab46020` follows `cdbe831b2506`. It adds a nullable email-verification timestamp and nullable beneficiary link to an NGN audit decision. Existing rows have no inferred verification. Existing BytID records remain usable for cryptocurrency under the prior provider rules. Old beneficiary records are retained and require renewed ownership review before withdrawal. The downgrade is blocked when new verification links or timestamps exist. Apply the revision before starting updated application instances.

The existing email-change challenge now marks the changed address verified only after valid confirmation. The audited registration path activates the base account directly and did not have an initial email or phone OTP challenge. Those fields remain unverified without evidence. Production registration OTP and phone OTP would require an approved delivery workflow.

## Local and production constraints

The local demonstration uses host port 8008. Android maps its port 8000 to that backend with `adb -s R3CX605KJ2F reverse tcp:8000 tcp:8008`. Build from the existing Flutter project with `flutter build apk --debug --dart-define=API_BASE_URL=http://127.0.0.1:8000`. The demo bank directory and resolution are synthetic. Use Demo Bank and account `0000000001` for a local beneficiary that stays pending review.

Paystack customer identification for virtual accounts remains independent and fail-closed. Pending merchant entitlements, BytID check configuration, provider-specific limits and the NGN compliance review process must be validated before live activation. The launch did not enable deposits, transfers or crypto orders. [Paystack virtual account identity requirements](https://paystack.com/docs/identity-verification/validate-customer/)
## Verification results

- Disposable PostgreSQL regression suite passed all 58 tests. Mocked checks covered independent approval and revocation, suspended sessions, providers, PIN controls and ledger regressions.
- Flutter analysis found no issues and all 43 tests passed. The Android debug build succeeded and installed on the connected test device.
- Next.js lint reported no warnings or errors. Type checking and the production build succeeded.
- The isolated demo returned healthy and passed a synthetic API smoke flow for registration, login, wallet creation, beneficiary management and cryptocurrency market access before verification.

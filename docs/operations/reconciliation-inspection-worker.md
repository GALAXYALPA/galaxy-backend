# Read-only reconciliation inspection worker

The inspection worker reports grouped status counts for payment, utility,
identity and exchange workflows. It does not call payment or identity
providers, and it has no ledger-writing code.

## Railway service setup

Create a separate Railway service from the reviewed backend repository and
use this start command:

```text
python scripts/run_reconciliation_inspection_worker.py
```

Keep these settings on the worker disabled until the service configuration is
reviewed:

```text
RECONCILIATION_INSPECTION_ENABLED=true
RECONCILIATION_INSPECTION_INTERVAL_SECONDS=300
RECONCILIATION_INSPECTION_MAX_RETRIES=3
```

The worker needs the same PostgreSQL connection and hosted-security setting as
the backend. Configure those using Railway variable references. Do not copy
credential values into repository files, deployment commands or chat. Keep
provider operation flags disabled on the worker.

## Safety and monitoring

Each inspection takes a PostgreSQL advisory lock before it reads. A second
worker instance emits a `skipped_lock` heartbeat and does not inspect. The
inspection transaction is explicitly read-only. Transient failures receive a
bounded exponential retry, and logs contain only status categories, aggregate
counts, elapsed time and error type. They do not include exception messages,
customer identifiers, provider references, balances or transaction amounts.

Use Railway service logs to monitor `worker_started`, `heartbeat` and
`worker_stopped` events. This process does not create a persistent heartbeat
table. Financial-writing reconciliation remains a separate, disabled
operational path and requires its own approval and validation.

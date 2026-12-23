# Backend regression acceptance

## Standard command

From the backend checkout, run the complete standard suite with:

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File scripts\run_phase2_tests.ps1 -Suite All
```

`-Suite All` starts separate unit and PostgreSQL integration processes. Each process receives a new database named `phase2_test_*`. If the checkout does not contain `.venv312`, pass an installed project interpreter explicitly with `-PythonExecutable`. The catalogue worktree can use the payment worktree’s Python 3.12 environment, for example:

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File scripts\run_phase2_tests.ps1 -Suite All -PythonExecutable "C:\Users\user\Desktop\ztech_solution_universal\galaxyalpa\.venv312\Scripts\python.exe"
```

Use `-Suite Unit` or `-Suite Integration` to run one half. The runner requires the dedicated `alpa-payment-test` PostgreSQL 18.7 container, published only on `127.0.0.1`, with the `alpa_test` role. It creates a fresh database and does not drop it. The integration fixture verifies emptiness and applies/rolls back/reapplies migrations itself. Do not pre-migrate its database.

The runner sets `DATABASE_URL`, `PHASE2_TEST_DATABASE_URL`, a synthetic signing key, and synthetic provider configuration before Python imports application modules. Its SQLAlchemy guard checks the connected database and role, and refuses non-empty databases. Outbound non-loopback socket connections are blocked during test execution. Existing caller environment values are restored afterward. Credentials are read only into process memory.

## Test discovery

The standard `unittest` discovery pattern is `test*.py`. The unit process discovers those files while excluding only `test_phase2.py`, which is run by the integration process. The two processes together cover all standard discovered tests. The standalone `tests/accounting_milestone.py` has a separate `M1_TEST_DATABASE_URL` contract and is not part of default unittest discovery. It remains present and unchanged, and must only be run using its explicitly named loopback database and port.

No tests were removed or assertions weakened for this acceptance. Branch-specific test counts differ because the payment branch includes Topify integration tests. The catalogue branch has migration head `f20a91c3d27b`. The payment branch has migration head `c1d4a8b7e2f9`.

## Verified local results

- Catalogue branch: 54 unit tests and 54 PostgreSQL integration tests passed.
- Payment branch: 60 unit tests and 58 PostgreSQL integration tests passed.

These are isolated local results. They do not establish provider merchant entitlement or authorize live financial operations.

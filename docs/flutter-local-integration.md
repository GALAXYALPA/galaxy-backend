# Flutter local integration

Use the original checkout at `C:/Users/user/Desktop/ztech_solution_universal/galaxyalpa` and the dedicated local demo on host port 8008. Its launcher is `$env:TEMP/AlpaGalaxyDemo/backend_demo.py` and its loopback PostgreSQL database is `alpa_demo` on port 55507. The database reports Alembic revision `af186ab46020`. The launcher supplies synthetic catalogue, bank, BytID and ChangeNOW fixtures for local use. It keeps live payment and exchange operations disabled.

The separate listener on port 8000 is an `app.main:app` Uvicorn process started from the same checkout. Both listeners advertised 157 OpenAPI paths, including the verification capabilities route. The older listener did not expose its effective database identity or migration revision. The checkout's environment file points to a non-loopback database. An environment file does not establish which values a process inherited. Leave the older listener outside the demo workflow.

## Android

From the Flutter checkout:

```powershell
adb devices -l
adb -s R3CX605KJ2F reverse tcp:8000 tcp:8008
adb -s R3CX605KJ2F reverse --list
flutter build apk --debug --dart-define=API_BASE_URL=http://127.0.0.1:8000
adb -s R3CX605KJ2F install -r build/app/outputs/flutter-apk/app-debug.apk
adb -s R3CX605KJ2F shell am start -W -n com.example.galaxyalpa_mobile/.MainActivity
```

The port in the Flutter define is the device port. Repeat the reverse command after reconnecting USB. The Windows process on port 8000 is outside this route.

## Rendering and API checks

- Cable's Subscribe and Smile's Buy Now buttons sit inside horizontal plan-card rows. The global elevated button theme imposed an infinite minimum width on intrinsically sized buttons. The primary layout assertion was reproduced with the production theme, followed by RenderBox, sliver-size, and null assertions as Flutter attempted to paint the failed layout.
- The theme now sets the minimum height independently of width. Catalogue headings and actions wrap when text and buttons do not fit side by side. Nullable catalogue data produces an empty state. A missing plan price displays as unavailable.
- Isolated authenticated HTTP checks returned 200 for Cable, Smile, wallet balances, wallet history, independent capabilities, notifications, and notification preferences. The API normalizer produces one `/api/v1` prefix for existing relative callers. Both running OpenAPI documents advertised zero duplicate-prefix paths.
- Cable and Smile tests cover loading, plans with nullable fields, empty and failed responses, and narrow and wide viewports. The broader suite exercises wallet, verification, session expiration, paystack, utility checkout and crypto flows.
- The historical ListTile ink warning was not reproduced by the catalogue tests. Retained device logs lacked its originating widget, so that warning could not be assigned to a particular screen.
- Local simulated catalogue entries are for browsing and confirmation layout testing. Live Cable and Smile purchases remain subject to provider and merchant approval and the authorised utility checkout.

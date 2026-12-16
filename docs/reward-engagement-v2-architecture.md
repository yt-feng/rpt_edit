# Daily check-in feature flag

## Turning check-in on or off

The repository Actions variable `PORTAL_CHECKIN_ENABLED` defaults to `false`. Set it to the lowercase string `true` to enable daily check-in or `false` to disable it. Run `portal-worker-emergency-deploy.yml` on `main` with `allow_manual_deploy=true` to apply the change. The workflow validates the value, publishes the Worker and checks both the public health response and the routes. Changing the variable alone leaves the running version unchanged.

After the initial site release with the session-aware loader, switching this flag requires only the API Worker deployment. Confirm that `GET /api/health` reports the intended value of `daily_checkin_enabled`. Refresh a signed-in page to get the current session features.

| Behavior | Disabled or unset | Enabled |
| --- | --- | --- |
| Registration, login and session refresh | No check-in feature advertised | The verified user has `features.daily_checkin = true` |
| Navigation and account panel | No entry, script or status request | The verified session loads the daily check-in module |
| `GET /api/daily-checkin.js` | HTTP 410 | HTTP 200 with the module |
| `GET /api/rewards` and `POST /api/rewards` | HTTP 410 before authentication or account storage access | HTTP 401 for anonymous clients, normal check-in for authenticated clients |
| `POST /api/rewards/claim` | HTTP 410 | HTTP 410 |

## Balances and history

When disabled, the Worker returns `checkin_retired` for old check-in clients. A cached browser entry or an earlier session cannot award points. Existing points, records and historical analytics stay in place.

When enabled, the Worker awards 10 points once per account per UTC+8 calendar day. The highest applicable bonus is 5 extra points every third day, 20 every seventh day or 100 every thirtieth day. The first seven-day streak records one protection card. A gap in calendar dates resets the current streak, including a gap while the feature was off. The balance and longest streak persist. The Worker records a usage event for a newly committed check-in. Public analytics submissions cannot manufacture those events.

## Report downloads

Report redemption remains retired regardless of the flag. The claim endpoint returns `checkin_report_download_retired`. Previously issued vouchers, points and mirrored redemption records cannot authorize a download. The entitlement check can still read historical redemptions to distinguish them from purchases. Independent paid purchases, subscriptions and manual grants retain their existing access rules.

## Verification

Run `node --test portal_suite/tests/engagement-rewards.test.mjs portal_suite/tests/reward-ux-v2.test.mjs` and `python3 -B scripts/test_portal_worker_emergency_deploy_workflow.py` locally. Cover repeated requests, a disabled interval, reactivation, existing history and independent paid access. Use anonymous requests for production smoke checks.

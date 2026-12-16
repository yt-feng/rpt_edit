# Retired check-in service and report access

## Daily check-in

The portal no longer offers daily check-ins. Account pages do not request balances or display streaks. The Worker has stopped awarding points, bonuses and protection cards. It rejects new check-in and redemption events at the public analytics endpoint. Historical events remain available for reporting.

Both `GET /rewards` and `POST /rewards` return HTTP 410 with `checkin_retired`. The public URLs use the `/api` prefix. Signed-in, anonymous and expired sessions receive the same response before the Worker reads request data or account storage.

## Report downloads

Check-ins and check-in points no longer unlock reports. The site has retired the welcome voucher, the three-day voucher and the 70-point report redemption. Previously issued vouchers and report access obtained through these rewards cannot authorize a download. An old compatibility purchase record created by a reward claim has the same restriction.

A reader who also purchased the report or has an independent valid subscription or manual access grant keeps the access that entitlement provides. The report’s existing institution and membership restrictions continue to apply.

`POST /rewards/claim` returns HTTP 410 with the error code `checkin_report_download_retired`. This applies to both `daily` and `points` requests, including requests from an older browser session. The endpoint creates no grant and spends no points. Historical reward records can remain in storage without granting current access.

## Verification

Check the retired routes with anonymous and authenticated requests. Verify that the stored balance and history stay unchanged and that no new ledger appears for a new account. Test an old redemption and a separate paid purchase of the same report. The purchase must still work. Verify that all published account bundles omit the controls and calls, including bundles retained from an earlier translation.

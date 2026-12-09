# Check-in rewards and report access

## Daily check-in

The portal records one check-in per account per UTC+8 calendar date. A successful check-in awards 10 points. The highest applicable streak bonus is 5 extra points every third day, 20 every seventh day or 100 every thirtieth day. The account retains its points, check-in history and longest streak. The first seven-day streak records a protection-card milestone.

The Worker handles the calendar, balances and milestones. `GET /rewards` reads the signed-in account’s status. `POST /rewards` records its check-in. Repeating the request on the same day leaves the balance unchanged.

## Report downloads

Check-ins and check-in points no longer unlock reports. The site has retired the welcome voucher, the three-day voucher and the 70-point report redemption. Previously issued vouchers and report access obtained through these rewards cannot authorize a download. An old compatibility purchase record created by a reward claim has the same restriction.

A reader who also purchased the report or has an independent valid subscription or manual access grant keeps the access that entitlement provides. The report’s existing institution and membership restrictions continue to apply.

`POST /rewards/claim` returns HTTP 410 with the error code `checkin_report_download_retired`. This applies to both `daily` and `points` requests, including requests from an older browser session. The endpoint creates no grant and spends no points. Historical reward records can remain in storage without granting current access.

## Verification

Test the first check-in, a repeated check-in, a milestone and a pre-existing balance. Check that the retired endpoint cannot issue access, that a reward record alone cannot authorize a download, and that independent paid or manual access still works. Registration and account screens should describe the benefits that remain available.

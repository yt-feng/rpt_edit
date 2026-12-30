# Queue reconciliation

Each independent calendar targets one confirmed opening per local day. The
worker checks today before tomorrow and rotates the preferred destination.
Occupied days, manual entries, existing drafts, approved locations and provider
limits are respected. Existing queued entries are never removed to meet a
lower target. A known unsupported mode moves on to another available route.
An ambiguous write stops the attempt until the next fresh remote snapshot.

Scheduled and sent are separate. Only a sent item with an external link
counts as a linked receipt. Linked receipts do not establish visits.
The optional private ranking profile uses approved terms and a display label.
Source verification, destination-specific exclusions, attribution, length,
and media constraints still apply. No settings or content appear in the log.

The worker compares an approved source set with a remote queue. It checks the current record, pending work, recent results and capacity before choosing an open time. A missing source or an incomplete remote snapshot stops the affected operation.

A manual run defaults to a read-only preview. Apply mode verifies the remote receipt after each batch. The separate correction mode checks an explicit list of previously recorded slots and original text. It leaves existing record identifiers and times intact. An unavailable or changed record stops the correction before any writes.

Keep credentials, source mappings, destination identifiers, policies and dated repair instructions outside this repository. The public summary uses route numbers and aggregate results. Keep the private route mapping with the operator instructions.

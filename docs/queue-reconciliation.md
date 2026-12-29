# Queue reconciliation

The worker compares an approved source set with a remote queue. It checks the current record, pending work, recent results and capacity before choosing an open time. A missing source or an incomplete remote snapshot stops the affected operation.

A manual run defaults to a read-only preview. Apply mode verifies the remote receipt after each batch. The separate correction mode checks an explicit list of previously recorded slots and original text. It leaves existing record identifiers and times intact. An unavailable or changed record stops the correction before any writes.

Keep credentials, source mappings, destination identifiers, policies and dated repair instructions outside this repository. The public summary uses route numbers and aggregate results. Keep the private route mapping with the operator instructions.

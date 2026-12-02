Type: Added

- Add optional phase 1 governor observation from exact allowlisted operator relay files and managed status exports, with bounded deterministic digests, attention drought, explicit source gaps and no model or managed mutation authority.
- Deliver digests through the governor project's durable operator relay and expose read-only governor status and paged digest commands. Document two-project setup, source uncertainty, retry behaviour and port boundaries.
- Suppress unchanged digest mail and quiet-hour submissions, add a bounded configurable liveness heartbeat, recover semantic identity across restarts and label attention as source claims. Split relay records only at newline and detect stalled cursors. Strengthen security boundary tests and document disclosure blocking.
- Exclude managed log revision from digest identity while retaining it in the body, and report unterminated relay records after two collection passes.

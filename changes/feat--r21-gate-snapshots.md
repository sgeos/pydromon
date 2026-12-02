Type: Changed

- Supervised working tree gates copy tracked and nonignored untracked regular files into private snapshots before execution and record a digest of copied inputs. Queued gates capture at dispatch. Links and inputs exceeding capture bounds are refused.
- Show queued source identity and retain the last four dequeued lifecycle records, including outcomes, resulting runs and the most recent retarget, in line and client run status.
- Snapshot gates use a fixed private environment and record its variable names, refuse secret inputs and report end integrity checks.
- Changed or unverifiable snapshot inputs fail gate verification even after command exit zero and cannot establish starting snapshot coverage.

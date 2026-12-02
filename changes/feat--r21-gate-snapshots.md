Type: Changed

- Supervised working tree gates copy tracked and nonignored untracked regular files into private snapshots before execution and record a digest of copied inputs. Queued gates capture at dispatch. Links and inputs exceeding capture bounds are refused.
- Show queued source identity and retain the last four dequeued lifecycle records, including outcomes, resulting runs and the most recent retarget, in line and client run status.

Type: Fixed

- Superseded budget handoff requests are withdrawn when their reset passes or
  the current budget recovers. Budget-caused relinquishments recheck eligibility
  at submission and deferred settlement. Voluntary handoffs remain available.
- A child that exits before its input pipe is connected still closes the writer.
- Cancelling a run check does not start another check during loop shutdown.
- Acknowledging a budget request clears its suppression across replay, allowing a
  new low window to request another handoff. Prepared budget transfers proceed at
  zero or at the threshold and are refused as lapsed only on observed recovery.
- Older or expired window observations cannot replace a newer active budget or
  withdraw its handoff request. This also corrects pre-existing snapshot ordering.

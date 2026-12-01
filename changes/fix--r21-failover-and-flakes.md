Type: Fixed

- Superseded budget handoff requests are withdrawn when their reset passes or
  the current budget recovers. Budget-caused relinquishments recheck eligibility
  at submission and deferred settlement. Voluntary handoffs remain available.
- A child that exits before its input pipe is connected still closes the writer.
- Cancelling a run check does not start another check during loop shutdown.

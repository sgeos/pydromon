Type: Fixed

- Give snapshot gates a short private temporary directory with checked ownership and cleanup so Unix socket tests fit system path limits and temporary workspaces do not inherit real home ancestor configuration.
- Keep temporary cleanup blind to nested markers, bind reuse and removal to the created directory identity, and record the random name before creating the directory.

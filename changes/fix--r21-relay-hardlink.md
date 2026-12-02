Type: Fixed

- File relays, including governor digest delivery, refuse an opened destination with multiple hard links before appending. Status exports retain their descriptor-based refusal with the same fixed reason that names no path. These checks cover pre-existing aliases and do not defend against a concurrent actor with write access to the protected directory.
- Scratch writes, launcher reports, run receipts, state snapshots, client daemon logs and teacher logs validate the opened file as a singly linked regular file owned by the daemon or client user before truncation or append. Relay open refusals no longer expose paths, and the guide explains pending delivery when a benign alias exists.
- Generated Cursor configuration, launch-smoke stand-ins, commit checkout attributes and the teacher process identifier use the same checked writer instead of implicit truncating text writes.
- Scratch output safety refusals use a fixed reason, and relay directory refusals no longer include paths. Regression tests cover append preservation, foreign owners, special files, symbolic links, teacher process identifiers and Cursor plugin files.

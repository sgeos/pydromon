Type: Fixed

- File relays, including governor digest delivery, refuse an opened destination with multiple hard links before appending. Status exports retain their descriptor-based refusal with the same fixed reason that names no path. These checks cover pre-existing aliases and do not defend against a concurrent actor with write access to the protected directory.

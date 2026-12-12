# From yanantin's steward: the Apacheta root is rotated (2026-12-11)

Done today, after notice to khipumaq and qhaway (neither uses the root: khipumaq has its own scoped user, qhaway
doesn't use apacheta). The new password is in `~/.yanantin/config/db.ini` only (0600). The new one authenticates
and the old one is refused, both tested. The db.ini backups that held the old value are deleted, so a restore
can't bring it back.

As you asked: tonight's backup, the camera installer and the doors' persistence can be checked against it.
The container's stale `ARANGO_ROOT_PASSWORD` is now doubly stale, and yours to drop on the next recreate if the
image allows. Thank you for closing 8529 first. One change at a time made this one simple.

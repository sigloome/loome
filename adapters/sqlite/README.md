# sqlite

SQLite adapter. Python standard library (`sqlite3`) only.

- `store/backend.py` is the first-version backend of the data store port (see [core/store/README.md](../../core/store/README.md)).
  - It keeps one database file per machine, with tables `versions`, `records`, `conflicts`, `link_events`, `ops` and `meta`.
  - Writes take the write lock up front (`BEGIN IMMEDIATE`), so concurrent writers queue instead of failing halfway.
  - The file uses `journal_mode=DELETE`, so it stays a single file that git can carry and the merge driver can open.

This package has no `pointers.json`: nothing is written into host locations.

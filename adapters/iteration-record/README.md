# iteration-record

Importer for workspaces that follow the delivery workflow's iteration-record convention: iteration folders with decision archives, intake JSON files and requirement folders.

`store/importer.py` provides `read(root, project)` for `loome data import --from iteration-record`. It only parses and writes nothing; see [core/store/README.md](../../core/store/README.md#import) for what it maps and what it reports.

This package has no `pointers.json`: nothing is written into host locations.

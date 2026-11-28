# TAPD timesheet

TAPD facts for timesheet sync. The generic rules (delta math, single writer, receipts, capability record) are in [interaction-protocol.md](../../../core/delivery-workflow/docs/interaction-protocol.md).

## Tools

| Tool | Use |
| --- | --- |
| `get_timesheets` | read the remote record (the `remote_snapshot` for `delivery.py prepare-sync`) and read back after a write |
| `add_timesheets` | create the record when none exists for the object, person and date |
| `update_timesheets` | change an existing record |

Names may carry a host prefix such as `mcp__mcp-server-tapd__`. Check the declarations before calling.

## Facts

- **One record per object + person + date** in a workspace ([create API](https://open.tapd.cn/document/api-doc/API%E6%96%87%E6%A1%A3/api_reference/timesheet/add_timesheet.html)). A rerun updates that record; it never adds a second one.
- **`timespent` on update is absolute** ([update API](https://open.tapd.cn/document/api-doc/API%E6%96%87%E6%A1%A3/api_reference/timesheet/update_timesheet.html)): write `target = current remote + delta`, never the delta alone.
- **No atomic increment or conditional (versioned) write** in the public parameters or the MCP declaration. Use the protocol's single write authority, and accept that a concurrent edit by another client can be lost.
- **Units:** person-day or person-hour ([timesheet guide](https://cloud.tencent.com/document/product/624/44330)). Record the workspace's unit, precision and hours per day in the capability record; don't default to 8 hours.
- **Parent/child rollup must be verified.** The guide describes estimate inheritance between parent and child; that does not confirm how actual time rolls up or how reports dedupe. Check detail rows, the parent total and the report rules for the workspace. Write at one level only.
- **Remaining-effort side effects.** The guide says spent time may change remaining effort and progress, and zero remaining on a task may tie to its done status. Verify this before the first real write; don't test it with real writes.
- **Operation markers.** Use a memo or comment as a searchable marker only after verifying it works in this workspace, and keep existing human notes in it. It is not a permanent log.

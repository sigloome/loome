# DingTalk document sync

How to publish a repo Markdown document (technical design, research conclusions and so on, with Mermaid diagrams, tables and links) as a DingTalk online document after human review. This is the `docs-sync/` port for the generic [technical design convention](../../../core/delivery-workflow/docs/tech-design-doc.md).

The CLI route is preferred and has been run end to end. UI import is a fallback for when the CLI is unavailable. Items still marked "unverified" were not covered by the runs so far. Records of actual syncs (doc addresses, source commits, problems met) belong in the project's iteration records, not here.

## Preconditions

1. **Human review is done.** Drafts that are not fully reviewed are not synced.
2. **The user explicitly agrees to this sync and names the target** (which space, which folder). Do not guess the location or default to a space's root.
3. **The repo Markdown is the only source of truth; the DingTalk doc is a read-only copy.** Edit the body only in the repo, then sync. Do not edit the body in DingTalk.
4. **Feedback in DingTalk flows back to the repo.** The agent reads comments and relays them to the user. Once the user decides, change the repo source (business decisions go in the iteration record per the project's convention) and sync again. The agent does not reply to or resolve comments in DingTalk unless the user asks.
5. Channels and forbidden actions for DingTalk follow the `reading-dingtalk-chats` skill, which loome does not ship yet (see [the adapter README](../README.md)); use it where the environment has it; where this guide conflicts with it, the skill wins. Without it, this guide's rules apply on their own: read only, nothing sent or published without the user's explicit yes.

## Sync with the CLI (preferred)

The DingTalk CLI `dws` (DingTalk Workspace CLI) has a `doc` service that can create, read and fully overwrite documents and insert images. It needs no screen control, and the doc address stays the same. Where this section conflicts with the steps below, this section wins.

1. **Check the login first.** `dws auth status` shows a logged-in session for the user's own org and account. Each command takes about 30 seconds; several docs can run in parallel. Redirect stdin from `/dev/null`, or a command may hang waiting for input.
2. **The copy is Markdown.** Same rules as "Prepare the copy": drop the H1 (the DingTalk doc name is the title), add the source note at the top, replace relative links with DingTalk addresses or plain text. Render each Mermaid diagram to PNG and replace it in the copy with a placeholder line on its own (for example `IMGSLOT-<image key>`).
3. **Create new docs first.** `dws doc +create --name <title> --folder <folder ID> --content <placeholder>` creates an empty doc; note its address. Generate the copies only after all addresses exist, so links to new docs are right the first time. Get the folder ID from the `folderId` of `dws doc info --node <existing doc in that folder>`.
4. **Overwrite existing docs in full.** `dws doc +checkpoint-update --node <address> --mode overwrite --content @<copy> --yes` saves a history version you can roll back to, then overwrites. Use `--yes` only after the user has agreed to this sync.
5. **Replace the images.** Use `dws doc block list` to find the paragraphs whose text equals a placeholder, insert the image with `dws doc +media-insert --file <png> --ref-block <block ID> --where after --yes`, then remove the placeholder with `dws doc block delete`. An insert sometimes reports failure although the image is in. Trust a fresh lookup of the placeholders and the count from `dws doc +media-list`; do not just insert again.
6. **Check by reading back, not by the built-in check.** The read-back check built into `+create` and `+checkpoint-update` reports failure every time, though the content is written. Fetch the Markdown with `dws doc read` and compare text, link targets and image count with the copy. The read-back Markdown differs from what was written in a few export-only ways while storage is correct (confirmed with `--content-format jsonml`). Normalise these before comparing: width of table separator rows; `_` inside code in tables written as `&#95;`; `\` before punctuation; the space between two adjacent code spans; bold split into several pieces by code spans; indentation of nested lists.
7. **Comments.** Before overwriting, read all comments with `dws doc +comment-list` and relay them to the user. In testing, inline comments survived a full overwrite. The CLI can also reply to and resolve comments; per precondition 4, do not unless the user asks.

## UI import (when the CLI is unavailable)

The UI path that worked:

1. **The import copy is Word (.docx) with embedded images.** Render each Mermaid block to PNG first, then convert the Markdown to docx with pandoc. Importing Markdown directly, and whether Mermaid renders, were not tried.
2. **The doc title comes from the file name.** DingTalk uses the file name as the title, so an H1 in the body would repeat it. Drop the H1 in the copy and name the file after the doc title.
3. **Make tables full width.** pandoc tables import with narrow columns and very tall cells. After converting, set every table to 100% width and fixed layout, and size columns by content length.
4. **UI import needs full-screen control.** "Upload → Import as online doc → From local file" opens a system file dialog: press cmd+shift+g, type the path, press Return, then click "Open". Background clicks do not reach the dialog.
5. **A whole folder can be imported at once.** "Import as online doc → From local folder" creates a folder with the same name and imports every file in it. The dialog takes one folder at a time.
6. **Sometimes "Open" does not start the import and shows no error.** Look for the task panel at the bottom right. If it is missing, reopen the dialog, select the file by hand, and click "Open" again.
7. **Solve links between docs by importing in batches.** Import the docs without navigation links first. Use "Copy link" in each row's menu to get each address. Then regenerate the overview and summary docs with those addresses and import them. Links in the earlier docs that point back to an overview can only be text; making them clickable takes another round.
8. **Getting links means reading the clipboard.** If clipboard-read permission was not granted, with the user's explicit consent read it with `pbpaste` in a terminal. Ask the user not to copy anything else meanwhile, and check that each address differs from the previous one.
9. **The row menu moves.** For rows near the bottom of the list the menu opens upwards, so "Copy link" and "Delete" are in different places. Take a screenshot before clicking on lower rows; do not click at a fixed offset.
10. **The scroll wheel does not work in the doc body.** Click the body once, then use PageDown.

## Process

### 1. Prepare the copy

Generate an "import copy" in a temporary folder. Do not change the source; the copy is not committed.

1. **Record the source.** Source file path, commit, sync date. Add one line at the top of the copy: "Synced from repo Markdown, source commit `<commit>`, synced on `<date>`. Do not edit the body here; leave comments instead."
2. **Mermaid diagrams.** Whether DingTalk import renders Mermaid is unverified. Default: render each Mermaid block to PNG, replace it with an image reference in the copy, and keep a caption line under the image. On a first import, test with a small file that has a Mermaid block; if it renders, keep the code blocks instead.
3. **Local images.** Whether relative-path images survive import is unverified. If images are lost: insert them one by one after import, or convert to Word with embedded images first and import that.
4. **Relative links.** Relative links always break after import. Replace each one in the copy:
   - To another doc in the same sync: leave a placeholder and fill in its DingTalk address after import (see step 3).
   - To a repo file that is not synced: use its web address on the code hosting platform; if there is none, use plain text with the file location.
   - In-page anchors (`#heading`): whether they survive is unverified; if broken, use plain text such as "see the 'X' section".
5. **Several files (overall document plus sub-documents).** Create one folder at the target; one Markdown file becomes one DingTalk doc, titled like the source H1. Import the sub-documents first and the overall document last, so its links can be filled in once.
6. **Check "What must not be synced"** (below). Fix any hit in the source first, then regenerate the copy.
7. **Count the source's baseline numbers** for the check: headings per level, tables and each table's rows and columns, code blocks, diagrams, links and each link's target, bold spans.

### 2. Import through the UI

1. Confirm with the user: the file list, the target, whether to create a folder.
2. Import each copy with the DingTalk docs UI ("Upload" → "Import as online doc" → "From local file").
3. Known issue: when automation drives the file dialog, the import may not start and show no error (see the skill's test notes). Do not retry over and over; handle it as that skill says. If that fails, ask the user to pick the file and finish the import; the agent then does the check.
4. Drag-and-drop upload gives an original-format file, not an online doc. That does not count as imported.
5. After a successful import, note each doc's address.

### 3. Consistency check

1. Fetch the DingTalk content. In the UI route, check section by section with screenshots, and state in the report that the comparison was manual.
2. Compare item by item using the checklist below: counts first, then content.
3. Replace the placeholder links from step 1 with the real DingTalk addresses, then check the links again.

### 4. Fix

1. If a difference comes from how the source is written (syntax the importer does not accept): change the copy and import again. If that syntax will always break, note it in the iteration record.
2. If a difference is in a single spot (one bold, one link, one image): fix it directly in the DingTalk doc, only until it matches the source. Do not reword while you are there.
3. After fixing, rerun the affected checks. List differences you could not fix for the user, who decides whether to accept them or change approach.

### 5. Record

1. Add one line in the index of the source's folder, or in the iteration record: DingTalk doc address, source commit, sync date.
2. Record problems met during the sync, with cause and fix, in the project's iteration record. Fold stable conclusions back into this guide's steps or checklist, and replace the matching "unverified" with the result and date.
3. Report to the user: which docs were imported, the check result, remaining differences, and what the user must do themselves (for example set sharing permissions).

### Syncing again (after the source changes)

- Rule: **one source file always maps to the same DingTalk address**, so links others saved keep working.
- Before syncing, read all open comments and relay them to the user. Whether comment anchors survive a full overwrite in the UI route is unverified.
- With the CLI, overwrite the existing doc in full (see "Sync with the CLI"); the address stays the same.
- If only UI import is possible, UI import always creates a new doc. After the new content is imported as a new doc and passes the check, add "(superseded by a newer version)" to the old doc's title and link to the new doc at its top. Do not delete it. Update every link to the old address. Whether the UI has an "overwrite existing doc" entry is unverified.
- No incremental patching. Local hand edits drift from the source; however small the change, sync the whole doc again and check the whole doc.

## Consistency checklist

| Item | How to check | When it differs |
|---|---|---|
| Heading levels | count, order and text of headings per level, one by one | fix the heading level; do not fake headings with bold paragraphs |
| Paragraph text | diff the plain text of both sides with markup removed | restore missing, garbled or truncated paragraphs from the source |
| Tables | table count; rows and columns per table; cell text cell by cell, watching merged cells, line breaks in cells and `\|` escapes | fix the table; if a whole table is shifted, change the copy and import again |
| Bold and other emphasis | count and position of bold spans; check bold in tables cell by cell. In option-comparison tables bold marks the better option, so losing it changes the meaning | restore each one, then count again |
| Code blocks and inline code | number of code blocks, language tags; content character by character, including indentation and blank lines | paste the code block again; do not accept it as a plain paragraph |
| Diagrams | number and position; open each and check that node and edge text is clear and matches the Mermaid source | render or insert again; raise the render scale if blurry |
| Internal links | open each link to another synced doc and confirm it lands on the right DingTalk doc; no relative paths or placeholders left | replace with the right address |
| External links | link count; compare each target with the source (task platform, code hosting and so on), watching for rewritten `&`, `#` or non-ASCII characters | restore the original address |
| Lists | levels and numbering of ordered and unordered lists; whether numbering restarts at 1 | fix indentation and numbering |
| Table of contents | DingTalk's built-in outline matches the heading levels; anchors in a hand-written TOC work | if a hand-written TOC is broken, remove it and use DingTalk's outline |

## What must not be synced

- Passwords, tokens, private keys, cookies, full auth configs.
- Real user data (names, phone numbers, orders and so on), including in screenshots.
- Local absolute paths, local ports and process details.
- Content under machine-local output folders that are not in Git, and links to them.

On a hit, redact or remove it in the source first, then sync. Do not fix it only in the import copy, or the next sync will miss it.

## Operations that need the user's confirmation

| Operation | What to confirm |
|---|---|
| Import | file list, target |
| Overwrite an existing doc, rename an old doc | which doc; whether a history version was saved before overwriting |
| Delete a doc | not by default; if the user asks, confirm each doc |
| Share, change permissions, @-mention someone, send a doc link | the agent does not do these; the user does them |

Confirmation is per occasion and per doc; an earlier consent does not carry over.

## Still unverified

- Whether Mermaid code blocks render (all were converted to images).
- Whether relative-path images survive UI import.
- Whether in-page anchors survive.
- How well code block language tags survive.
- UI import's supported formats and size limits.
- Whether the UI can overwrite an existing doc.

## Sources

- CLI commands and options: `dws doc --help` and each subcommand's `--help` (checked and run 2026-11-20).
- UI import entry, the file dialog problem, drag-and-drop not converting to an online doc, allowed and forbidden actions: the workspace's `reading-dingtalk-chats` skill (tested 2026-10-27; not shipped in loome yet).
- The DingTalk open platform docs only describe APIs to insert or overwrite doc content as Markdown, and overwriting clears the old content: [Documentation FAQ](https://help.dingtalk.io/zh/open/development/documentation-faq.md) (checked 2026-11-16).
- The DingTalk help center has no official notes on UI import formats, table and image handling, Mermaid, relative links or size limits (searched 2026-11-16); all are treated as unverified.

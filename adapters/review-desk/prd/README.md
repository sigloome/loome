# PRD source format

`tools/build_specs.py` turns PRD Markdown into `specs.json` (features,
acceptance cases, shared rules). The review shell only reads that JSON.

It supports two input formats that emit the same output shape below:

1. **Real PRD Markdown (`--edu-dir` / `--com-md`, structured multi-book / single-doc format)** —
   kept in git-ignored `local/` and built to `local/specs.json` + `local/prd/img/`:
   ```bash
   # Edu multi-book Markdown (0*.md)
   python3 tools/build_specs.py \
     --edu-dir local/prd/edu \
     --out local/specs.json \
     --asset-out local/prd/img \
     --clean-assets --strict

   # Combined Edu + Commerce/Finance single-doc Markdown
   python3 tools/build_specs.py \
     --edu-dir local/prd/edu \
     --com-md local/prd/com.md \
     --out local/specs.json \
     --asset-out local/prd/img \
     --clean-assets --strict
   ```
   - Passing `--src <dir>` without `prds.json` auto-detects `0*.md` Edu books.
   - Images are resized via macOS `sips` when available and copied as-is when
     `sips` is absent. `--clean-assets` refuses directories containing `.md` files
     or overlapping source paths.
   - Add `--js` only if you need the legacy `window.PRD_DATA = ...;` JS format.

2. **Fictional committed sample (`--src prd/sample`, default)** — builds
   `data/specs.json` for self-testing and unit tests without real business data.

**Real PRD source stays out of git.** Put real PRDs in a workspace `data_dir` or
git-ignored `local/prd/` and build to `local/specs.json`. `tools/serve.py` serves
`local/specs.json` and `/local/prd/...` in place of the bundled sample, and
`tools/check_data.py` checks against it.

Only the fictional sample under `prd/sample/` and its `data/specs.json` are
bundled with the plugin. Never put real user data, account details or screenshots
with personal data in any committed PRD source.

## Real PRD Markdown conventions (`--edu-dir` / `--com-md`)

Note: `plain-language-prd`'s generic template allows `01` IDs and a 3-column test
table. PRDs parsed by `tools/build_specs.py` must follow these stricter columns
and IDs (use `--strict` to catch missing sections, missing tests, or broken image
paths):

- **Edu books (`0*.md`)**:
  - H1 `# <分册名>`
  - H2 `1. 功能总览`: Markdown table with columns `编号 | 功能点 | 类型 | 原来的功能 | 本次要求`,
    feature IDs like `BJ-01`, `KC-05A`.
  - H2 `2. 共用业务规则`: `### 2.1`–`2.4` become book-level shared rules;
    `### 2.5 ...` splits on `#### <ID> ...` into per-feature `rules`.
  - H2 `3. 管理后台`, `4. 移动端 App` (or `4. 课程版教务`, and optional `小程序` chapter):
    text before `####` becomes surface `flow`; `#### <ID> ...` becomes that
    surface's section for `<ID>`.
  - H2 `5. 验收要点` (or any H2 containing `验收要点`): Markdown table with columns
    `用例／功能 | 数据与前提 | 操作 | 预期结果 | 状态`, test IDs like `BJ-01-T01`.
  - Relative image links (`![caption](../原型图/...)`) are resolved against the
    Markdown file and written to `--asset-out`.
- **Commerce & Finance single doc (`--com-md`)**:
  - H2 `2. ...` becomes shared rules across all books.
  - H2 `3.`–`10.` map to book IDs `SC1, SC2, ZX, GK, CW1, CW2, CW3, JT`, each
    containing `### 功能总览`, `### 验收要点`, and surface subsections
    `### 管理后台` / `### 移动端 App` / `### 小程序` with `#### <ID> ...`.
- Open product questions are **not** kept as `待核定` in new PRD source: record
  them as loome prototype decisions (`review-desk-loome` skill).

## Sample Input (`prd/sample/`)

Which source set is built is chosen with `--src` (default `prd/sample`).

### `prds.json`

```json
{ "edu": { "title": "教务", "source": "示例 PRD v1" } }
```

### One file per book (业务域), e.g. `KC.md`

````markdown
---
book: KC
title: 课程
prd: edu
source: 示例 PRD v1 · 01_课程
---

# 本册共用
Markdown: shared rules, glossary, units.

# 操作流程
## admin
Flow on the admin web.
## app
Flow in the course app.

# KC-01 课程基本信息
type: 修改
key: true
before: What exists online today.
after: What this release changes.

## 业务规则
- Rule one.

## admin
**现状：** …  **预期：** …
![管理后台｜KC-01 课程列表](assets/kc01-admin.png)

## app
…

## 验收用例
| 编号 | 数据 | 操作 | 预期 | 状态 |
|---|---|---|---|---|
| KC-01-T01 | test data | steps | expected result | 待执行 |
````

Rules:

- A feature heading is `# <ID> <name>`; IDs look like `KC-01`, `KC-05A`, `SC1-02`.
- The key lines (`type`, `key`, `before`, `after`) come right under the heading.
  `type` is 新增 / 修改 / 删除; `key: true` marks a key feature (关键).
- `## 业务规则` becomes section `rules`. `## admin`, `## app`, `## mini` become one
  section per surface (ids from `data/surfaces.json`); a feature involves a surface
  when it has that section.
- `## 验收用例` is a table; status defaults to 待执行.
- Markdown supported: paragraphs, `-` lists, `**bold**`, `### subheading`, images.
  Images are paths relative to the source folder and are served from there.
- Open product questions are **not** written into the PRD (no 待核定 text): they are
  loome decisions, see the `review-desk-loome` skill.

## Output: `data/specs.json`

Same shape as `window.PRD_DATA`:

```text
{ generated, prds: {id: {title, source}},
  books: [{id, title, prd, source, specs: [specId], shared: html, flow: {surface: html}}],
  specs: {specId: {id, name, type, book, before, after, key,
                   sections: [{key, title, html, text}],
                   tests: [{id, spec, data, op, expect, status}]}} }
```

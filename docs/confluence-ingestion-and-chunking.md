# Confluence Ingestion & Chunking – Solution Design

|                                      |                                                                                                         |
| ------------------------------------ | ------------------------------------------------------------------------------------------------------- |
| **Status**                           | Draft for review                                                                                        |
| **Applies to**                       | `connectors/confluence/`, `ingestion/`, `ingestion/chunking/`, `storage/`, `vectorstore/`, `retrieval/` |
| **Confluence edition**               | Data Center / Server (PAT authentication)                                                               |
| **Reference page used for examples** | *POM-664: Technical Requirements* (space `POM`, page id `275252964`)                                    |
| **Last updated**                     | 2026-11-30                                                                                              |

---

## Table of contents

1. [Summary](#1-summary)
2. [Key terms](#2-key-terms)
3. [End-to-end flow](#3-end-to-end-flow)
4. [What we fetch from Confluence](#4-what-we-fetch-from-confluence)
5. [Page tree (navigation) and linking](#5-page-tree-navigation-and-linking)
6. [Content format catalogue – every element, problem and solution](#6-content-format-catalogue--every-element-problem-and-solution)
7. [Chunking strategy](#7-chunking-strategy)
8. [Zero data loss – how we prove it](#8-zero-data-loss--how-we-prove-it)
9. [Schemas](#9-schemas)
10. [Sync, updates and deletions](#10-sync-updates-and-deletions)
11. [Security and permissions](#11-security-and-permissions)
12. [Testing and acceptance criteria](#12-testing-and-acceptance-criteria)
13. [Known limitations and phases](#13-known-limitations-and-phases)
14. [Open decisions](#14-open-decisions)

---

## 1. Summary

We read Confluence pages and cut them into small pieces called **chunks**. When a user asks a
question, the system finds the best 3–5 chunks and gives **only those** to the AI. The AI never sees
the full page.

So every chunk must follow the **golden rule**:

> **Every chunk must be COMPLETE, LABELLED and UNCHANGED.**
>
> - **Complete** – no half tables, half lists or half JSON.
> - **Labelled** – it says which space, page, section, point and row it came from.
> - **Unchanged** – nothing is deleted, moved, reworded or "auto-corrected".

To guarantee this we:

1. Read the page in Confluence's own **storage format** (the source of truth), never PDF/Word exports.
2. Save the raw page exactly as received (**raw layer**).
3. Convert it to clean, structured **Markdown** (**canonical layer**).
4. Cut the Markdown into chunks using structure-aware rules (**chunk layer**).
5. Run **automatic loss checks** between every layer. A page that fails is **not indexed**.
6. Store the **page tree** (parent/child navigation) so every chunk knows where it lives and how it
   relates to other pages.

---

## 2. Key terms

| Term                       | Simple meaning                                                                                                                 |
| -------------------------- | ------------------------------------------------------------------------------------------------------------------------------ |
| **Storage format**         | The page exactly as Confluence saves it (XHTML with Confluence tags such as `<ac:structured-macro>`). Nothing is missing here. |
| **Macro**                  | A Confluence widget inside a page: code block, info panel, Jira issue, table of contents, draw.io diagram, etc.                |
| **Block**                  | One structural unit of a page after parsing: heading, paragraph, list, table, code, image.                                     |
| **Canonical Markdown**     | The clean text version of the whole page that we cut into chunks.                                                              |
| **Chunk**                  | One small piece of a page (about 500 tokens) that gets searched.                                                               |
| **Label** (context header) | A few lines on top of every chunk saying where it came from (page, section, point, row).                                       |
| **Body**                   | The actual page content inside a chunk (without the label).                                                                    |
| **Token**                  | Roughly ¾ of a word. Models measure text size in tokens.                                                                       |
| **Embedding**              | A list of numbers that represents the meaning of a chunk, used for search.                                                     |
| **Metadata**               | Searchable tags stored with a chunk (space, epic, section, Jira keys, permissions…).                                           |
| **ACL**                    | Access Control List – who is allowed to see the page.                                                                          |
| **Page tree**              | The parent/child navigation of pages shown in the Confluence sidebar.                                                          |
| **Epic key**               | The Jira-style key at the start of an epic page title, e.g. `POM-664`.                                                         |

---

## 3. End-to-end flow

```mermaid
flowchart LR
  A[Discover pages<br/>walk page tree] --> B[Fetch page<br/>body.storage + metadata]
  B --> C[(Raw layer<br/>saved as-is)]
  C --> D[Parse<br/>storage XHTML → blocks]
  D --> E{Check 1<br/>word audit}
  E -- pass --> F[(Canonical Markdown<br/>+ blocks + references)]
  E -- fail --> X[Page = FAILED<br/>keep last good version]
  F --> G[Chunk<br/>structure-aware]
  G --> H{Check 2<br/>coverage}
  H -- pass --> I[Embed]
  H -- fail --> X
  I --> J[(Vector store<br/>+ metadata DB)]
  B --> K[Attachments / comments<br/>/ users / includes]
  K --> L{Check 3<br/>inventory}
  L --> J
  A --> M{Check 4<br/>tree completeness}
```

| Layer            | What it holds                                                                     | Why we keep it                                                                                  |
| ---------------- | --------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------- |
| **1. Raw**       | Storage XHTML + API metadata, byte-for-byte                                       | If the parser improves, we re-parse without calling Confluence again. The source is never lost. |
| **2. Canonical** | Clean Markdown + typed blocks + references (links, users, attachments, Jira keys) | One clean, readable version of the page that the chunker works on.                              |
| **3. Chunks**    | Labelled pieces + metadata + embeddings                                           | What search and the AI use.                                                                     |

---

## 4. What we fetch from Confluence

### 4.1 Which body format and why

Confluence can return a page in several formats. **We use `storage`.**

| Format                        | What it is                    | Decision                   | Reason                                                                                     |
| ----------------------------- | ----------------------------- | -------------------------- | ------------------------------------------------------------------------------------------ |
| **`storage`**                 | The original saved markup     | ✅ **Use**                  | Complete: nesting, tables, macro settings, link URLs, mentions, code text are all present. |
| `view`                        | HTML a browser shows          | ❌                          | UI clutter (scripts, CSS, buttons); macro details such as code language are lost.          |
| `export_view`                 | Cleaner HTML used for exports | ❌ (optional fallback only) | Still loses some macro information.                                                        |
| `styled_view` / `editor`      | Internal formats              | ❌                          | Not meant for integrations.                                                                |
| `atlas_doc_format` (ADF JSON) | Cloud-only JSON               | ❌                          | Not available on Data Center.                                                              |
| PDF / Word export             | What a user downloads         | ❌                          | **Proven lossy** on POM-664 (see 6.3, 6.4, 6.6).                                           |

**Problem seen with PDF (POM-664, page 2):** the nested list inside the interfaces table became flat
lines and the numbers `1. a. i.` were pushed to the top of the PDF page as orphan markers. The
storage format keeps the real `<ol><li>` nesting. Details in [6.3](#63-lists).

### 4.2 API calls (Data Center, PAT)

All calls use the header `Authorization: Bearer <PAT>`. The PAT belongs to a **read-only service
account** that can only see the spaces we ingest.

| Data                           | Call                                                                                                                                                                      | Notes                                                            |
| ------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------- |
| Space root pages               | `GET /rest/api/space/{spaceKey}/content/page?depth=root`                                                                                                                  | Starting point of the tree walk.                                 |
| Child pages (in sidebar order) | `GET /rest/api/content/{id}/child/page?limit=200&start=N`                                                                                                                 | Order returned = sidebar order → stored as `position`.           |
| Page body + metadata           | `GET /rest/api/content/{id}?expand=body.storage,version,ancestors,space,history,metadata.labels,restrictions.read.restrictions.user,restrictions.read.restrictions.group` | One call gives almost everything.                                |
| Changed pages (incremental)    | `GET /rest/api/content/search?cql=space="POM" and type in (page,blogpost) and lastmodified > "2026/11/29 10:00"&expand=version`                                           | Used by scheduled sync.                                          |
| Comments (footer + inline)     | `GET /rest/api/content/{id}/child/comment?depth=all&expand=body.storage,version,extensions.location,extensions.inlineProperties,extensions.resolution`                    | Comments often hold decisions.                                   |
| Attachments                    | `GET /rest/api/content/{id}/child/attachment?expand=version,metadata` then download `_links.download`                                                                     | Images, draw.io files, PDFs, Office files.                       |
| Users (mentions)               | `GET /rest/api/user?key={userkey}`                                                                                                                                        | Body only has the user key; we resolve the display name. Cached. |
| Included / linked pages        | `GET /rest/api/content?spaceKey={key}&title={title}`                                                                                                                      | Resolve `include` / `excerpt-include` / page links to a page id. |
| Blog posts                     | Same as pages with `type=blogpost`                                                                                                                                        | Optional per space.                                              |

Rules for every call: timeouts, retry with backoff on `429`/`5xx` (honour `Retry-After`),
pagination until no `next` link, limited parallelism.

### 4.3 What the page body does **not** contain

"Entire data" needs more than `body.storage`:

| Not in the body                  | What the body has instead                                            | How we get the real data              |
| -------------------------------- | -------------------------------------------------------------------- | ------------------------------------- |
| Comments                         | Nothing (inline comments only have a marker on the highlighted text) | Comments API                          |
| Image / file content             | A reference: `<ri:attachment ri:filename="x.png"/>`                  | Attachments API + download            |
| User display names               | A user key: `<ri:user ri:userkey="8a7f..."/>`                        | Users API                             |
| Included page content            | A reference to the included page                                     | Fetch that page                       |
| Jira issue titles                | Only the key, e.g. `POM-680`                                         | Jira connector (later)                |
| draw.io / Gliffy diagram content | Macro with a diagram name                                            | Download the diagram attachment (XML) |
| Children list (`children` macro) | Only the macro, the list is generated when viewed                    | Our own page tree (section 5)         |

---

## 5. Page tree (navigation) and linking

### 5.1 What the tree looks like

From the `POM` space sidebar:

```
POM space
├── Release Train Dashboard
└── Promotion & Offer Manager (WLS)
    └── Initiative 1: Epics
        ├── POM-0 Sample Epic
        ├── POM-94 - Promotion Distribution - MVP
        ├── POM-103 - Promotion Lifecycle Compliance
        ├── POM-306 - Promotion/Promotion Code - (SLO's) - PC…   (title cut off by the sidebar)
        ├── POM-378 - POM Benefits - Adjustments
        ├── POM-379 - POM Benefits - Data Bonus
        ├── POM-380 - POM Benefits - Hardware Financing
        ├── POM-381 - Incorporate POM into the HUP flows
        ├── POM-382 - Incorporate POM into the PPC flows
        ├── POM-383 - Regular Promotion WITHOUT Promo Code…
        ├── POM-384 - Upload of 1:One Promo Codes
        ├── POM-385 - CTN/BAN Locking for Promo Codes
        ├── POM-386 - Promotion Stacking- Multi-promotion sta…
        ├── …
        └── POM-664 - Multiple Benefits Per Promotion          (expected location)
            ├── POM-664: Technical Requirements                (our reference page)
            └── … (other epic sub-pages, e.g. business requirements)
```

### 5.2 Problems if we ignore the tree

| #   | Problem                                           | Example                                                                                                                                                                                  |
| --- | ------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| T1  | A chunk doesn't know **which epic** it belongs to | A chunk from "Technical Requirements" says *"max 2 HW benefits"*. Which epic? Many epics have a "Technical Requirements" page.                                                           |
| T2  | **Same page title** under different epics         | Every epic can have a child called *"Technical Requirements"*. Search results look identical.                                                                                            |
| T3  | **Folder pages** have no real text                | *"Initiative 1: Epics"* is mostly a `children` macro. Question *"Which epics exist for POM benefits?"* has no answer because the list is generated by the macro, not stored in the body. |
| T4  | **Dashboard pages** are mostly live reports       | *"Release Train Dashboard"* is usually Jira report macros. Indexing it as text gives empty or misleading chunks.                                                                         |
| T5  | **Template/sample pages** pollute answers         | *"POM-0 Sample Epic"* is a template. Its placeholder text could be returned as if it were a real requirement.                                                                            |
| T6  | **Truncated titles**                              | Sidebar shows *"POM-306 - Promotion/Promotion Code - (SLO's) - PC…"*. We must use the full title from the API, never the UI text.                                                        |
| T7  | Page **moved or renamed**                         | If *POM-664* is moved under *"Initiative 2"*, old chunks still say *"Initiative 1"*.                                                                                                     |
| T8  | **Permissions are inherited**                     | A view restriction on *"Promotion & Offer Manager (WLS)"* also hides all child pages. If we only look at the page's own restrictions, we leak content.                                   |
| T9  | **Parent deleted**                                | Deleting an epic page removes its whole subtree. Chunks of the children must be removed too.                                                                                             |
| T10 | **Related pages are disconnected**                | The technical page of POM-664 references stacking rules from *"POM-680 Stacking Verify API"* and *"POM-386 - Promotion Stacking"*. Without links the AI can't follow them.               |

### 5.3 Solution

#### 5.3.1 Store the full tree

For every page we store a **page tree node** (schema in [9.2](#92-page-tree-node)):
`page_id`, `parent_id`, `ancestor_ids`, `ancestor_titles`, `depth`, `position` (sidebar order),
`children_count`, `page_kind`, `epic_key`.

The tree is built by walking from the space root pages using the child-page API, so we also get the
**sidebar order**.

#### 5.3.2 Classify every page (`page_kind`)

| `page_kind`    | Rule (configurable in `configs/sources.yaml`)                    | Example                                              | How it is indexed                                          |
| -------------- | ---------------------------------------------------------------- | ---------------------------------------------------- | ---------------------------------------------------------- |
| `dashboard`    | Title in a configured list, or body is mostly report/Jira macros | Release Train Dashboard                              | Static text only + a directory chunk. Excluded by default. |
| `folder`       | Body empty or only navigation macros (`children`, `pagetree`)    | Promotion & Offer Manager (WLS), Initiative 1: Epics | A generated **directory chunk** (5.3.4).                   |
| `epic`         | Title matches `^(?<key>[A-Z][A-Z0-9]+-\d+)\b`                    | POM-94 - Promotion Distribution - MVP                | Normal content + directory chunk of its sub-pages.         |
| `epic_subpage` | Any descendant of an `epic` page                                 | POM-664: Technical Requirements                      | Normal content.                                            |
| `template`     | Title in the exclude list                                        | POM-0 Sample Epic                                    | **Not indexed.** Listed in the audit report as "excluded". |
| `page`         | Anything else                                                    | –                                                    | Normal content.                                            |

#### 5.3.3 Epic key inheritance (fixes T1, T2)

- `epic_key` = the key from the page's own title, or from the **nearest ancestor** whose title has a key.
- Every chunk of every descendant page gets that `epic_key` in its label and metadata.

| Page                                                      | `epic_key` | Why                          |
| --------------------------------------------------------- | ---------- | ---------------------------- |
| POM-664 - Multiple Benefits Per Promotion                 | `POM-664`  | Own title                    |
| POM-664: Technical Requirements                           | `POM-664`  | Own title (and parent)       |
| A child page named "Technical Requirements" under POM-380 | `POM-380`  | Inherited from parent        |
| Initiative 1: Epics                                       | –          | No key in title or ancestors |

This also lets us **link each epic page to the Jira epic** with the same key (Jira connector).

#### 5.3.4 Directory chunks for folders and epics (fixes T3, T4)

Because the `children` macro has no stored text, we **generate** a directory chunk from our own page
tree. It is clearly marked as generated.

```
Document: Initiative 1: Epics
Location: POM > Promotion & Offer Manager (WLS) > Initiative 1: Epics
Type: Page directory (generated from the page tree)

Child pages (in sidebar order):
1. POM-94 - Promotion Distribution - MVP
2. POM-103 - Promotion Lifecycle Compliance
3. POM-306 - Promotion/Promotion Code - (SLO's) - PC <full title from API>
4. POM-378 - POM Benefits - Adjustments
5. POM-379 - POM Benefits - Data Bonus
6. POM-380 - POM Benefits - Hardware Financing
...
```

Now *"Which epic covers hardware financing?"* → **POM-380**. (`POM-0 Sample Epic` is left out because
it is a template.) If an epic page has its own text (for example a summary paragraph or an `excerpt`),
the first ~2 lines of that text are added next to the child title.

#### 5.3.5 Breadcrumb in every chunk label (fixes T1, T2, T7)

```
Document: POM-664: Technical Requirements
Location: POM > Promotion & Offer Manager (WLS) > Initiative 1: Epics > POM-664 - Multiple Benefits Per Promotion
Epic: POM-664
Section: Technical Solution Overview > New/Modified/Decommissioned Interfaces
```

#### 5.3.6 Links between pages (fixes T10)

Every link found in a page is stored as a **page link** record (schema in [9.3](#93-page-link)):

| `link_type`                   | Comes from                           | Example in POM-664                                                    |
| ----------------------------- | ------------------------------------ | --------------------------------------------------------------------- |
| `parent` / `child`            | Page tree                            | POM-664 epic → Technical Requirements                                 |
| `page_link`                   | `<ac:link><ri:page …/>`              | *"details here POM-680 Stacking Verify API#R726…"*                    |
| `include` / `excerpt_include` | `include` / `excerpt-include` macros | (shared NFR pages, if used)                                           |
| `jira_issue`                  | `jira` macro or Jira key in text     | POM-21072, POM-21125, POM-20069, POM-20385                            |
| `attachment`                  | `<ri:attachment>`                    | SSP mock screenshots                                                  |
| `user_mention`                | `<ri:user>`                          | Cheryl Vardon, Shilp Pancholi, Srinivasa Venkatesh, Ryan Lahaie-Cohen |
| `external_url`                | `<a href>`                           | Swagger UI, Figma (OVUXD-1182/1191/1183), Commerce Connect swagger    |

How retrieval uses the tree and links:

| Need                               | How                                                                                                                 |
| ---------------------------------- | ------------------------------------------------------------------------------------------------------------------- |
| "Only search inside POM-664"       | Filter `epic_key = "POM-664"`                                                                                       |
| "Only search under Initiative 1"   | Filter `ancestor_ids CONTAINS <id of Initiative 1>`                                                                 |
| Answer needs the business page too | After finding a Technical Requirements chunk, also fetch top chunks from **sibling pages with the same `epic_key`** |
| Answer mentions POM-680            | Follow the `page_link` to the POM-680 page chunks                                                                   |
| "Who owns the SalesHub HLD?"       | `user_mention` links with resolved names                                                                            |

#### 5.3.7 Moves, renames, permissions and deletes (fixes T7, T8, T9)

| Event                          | Detected by                                                       | Action                                                                                                                      |
| ------------------------------ | ----------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------- |
| Page moved                     | `ancestor_ids` changed                                            | Update the tree node; rebuild labels; **re-embed the page and all its descendants** (labels are part of the embedded text). |
| Parent renamed                 | `title` of an ancestor changed                                    | Same as move, for all descendants.                                                                                          |
| Permission changed on a parent | Restrictions changed on any ancestor                              | Recalculate `effective_acl` for the whole subtree (section 11).                                                             |
| Page or parent deleted/trashed | Page missing from tree walk / API returns 404 or `status=trashed` | Delete all chunks of the page **and its subtree**.                                                                          |
| Page archived                  | `status=archived`                                                 | Excluded by default (configurable).                                                                                         |

---

## 6. Content format catalogue – every element, problem and solution

Each element below lists: **what it is → problem → solution → example**.
The quick-reference table at the end ([6.21](#621-quick-reference-table)) summarises everything.

### 6.1 Text and formatting

| Element                      | Storage                                                              | Problem                                                                                                           | Solution                                                            | Output                             |
| ---------------------------- | -------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------- | ---------------------------------- |
| Paragraph                    | `<p>`                                                                | –                                                                                                                 | One paragraph block                                                 | plain text                         |
| Bold / italic                | `<strong>`, `<em>`                                                   | Lost emphasis on key words                                                                                        | Keep as Markdown                                                    | `**max 2**`, `*csv*`               |
| Strikethrough                | `<s>`, `<del>`                                                       | In requirement pages a struck-out line means **"removed"**. Dropping the marker makes a removed rule look active. | **Always keep**                                                     | `~~old rule~~`                     |
| Underline, colour, font size | `<u>`, `<span style>`                                                | Pure styling                                                                                                      | Text kept, styling dropped                                          | plain text                         |
| Inline code                  | `<code>`                                                             | Field names merge with prose                                                                                      | Keep backticks                                                      | `` `multiBenefit` ``               |
| Line break                   | `<br/>`                                                              | Two lines joined into one sentence                                                                                | New line                                                            | `\n`                               |
| Horizontal rule              | `<hr/>`                                                              | –                                                                                                                 | Dropped (no content)                                                | –                                  |
| Quote                        | `<blockquote>`                                                       | –                                                                                                                 | Markdown quote                                                      | `> text`                           |
| Sub/superscript              | `<sub>`, `<sup>`                                                     | –                                                                                                                 | Text kept                                                           | plain text                         |
| Special characters           | `&nbsp; &rarr; &mdash; &amp;`                                        | XML parser errors / odd spaces                                                                                    | Converted to real characters; non-breaking space → normal space     | `→`, `—`, `&`                      |
| Invisible characters         | zero-width space `\u200b`                                            | Splits words invisibly (`multi​Benefit` ≠ `multiBenefit` for search)                                              | Removed (they carry no data)                                        | `multiBenefit`                     |
| Non-English text             | French names, e.g. `"displayNameFR": "Promo, 20$x24M, 5G Populaire"` | Mangled accents                                                                                                   | Unicode kept as-is; use a multilingual embedding model              | `Populaire`, `Promotion des tests` |
| Typos                        | `mutliBenefit`, `"multiBenefit "`, `Commere`, `Conflunce`, `inturns` | "Fixing" them changes what the spec says                                                                          | **Never change text.** Fuzzy/synonym matching happens at query time | unchanged                          |

### 6.2 Headings and sections

**Problem.** POM-664 is one 37-page page covering ~12 systems (PQS, POM UI, CITSEL, OneView,
SalesHub, SSP, Offer Tool, Offer Grid, RB360/RBCEL, Digital, Commerce Connect, Mobile, ED&A, DZone).
A chunk with:

```
Enhancement on Submit Order(V2) API ... This service will be implemented based authentication method. Oauth
```

does not say it belongs to **CITSEL**.

**Solution.**

- Headings `h1`–`h6` build a **section path**.
- Chunks are cut on section boundaries first; a chunk never mixes two systems (except tiny sections, 7.7).
- The section path goes in every chunk label.

```
Section: POM-664 - Multiple Benefits Per Promotion - HLD > CITSEL HL Solution
```

**Edge cases.**

| Case                                                                              | Handling                                                                                                                   |
| --------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------- |
| Skipped levels (`h1` → `h4`)                                                      | Path uses the headings that exist; no fake levels.                                                                         |
| Empty heading                                                                     | Ignored.                                                                                                                   |
| Bold paragraph used as a heading (`<p><strong>High Level Solution:</strong></p>`) | Kept as text; also used as a **sub-label** when it is a short line ending with `:` directly followed by a list/table/code. |
| Heading inside a table cell / panel                                               | Rendered as bold text; does not change the section path.                                                                   |
| Text before the first heading                                                     | Section path = page title only.                                                                                            |

### 6.3 Lists

**Problem (real example, POM-664 interfaces table, POM UI row).**

How Confluence shows it:

```
1. POM UI change
   a. Longer description length
   b. To support multiple benefits, with following details
      i.  Max 2, if benefit is of type HW
          1. Hardware Financing credit override
          2. One of:
             a. Hardware Save&Return credit
             b. Hardware Trade-In credit
      ii. OR Max 8 non HW benefits
          1. Non HW discount codes should be unique
      iii. Options to select multi vs single benefit
2. Promo Management API (Config time) to support multiple actions/benefits
   a. No API schema change "action" resource on promotion is already a list ...
```

What the PDF gave:

```
POM UI change
Longer description length
To support multiple benefits, with following details
 Max 2, if benefit is of type HW
Hardware Financing credit override
One of:
Hardware Save&Return credit
Hardware Trade-In credit
OR Max 8 non HW benefits
Non HW discount codes should be unique
Options to select multi vs single benefit
```

All 5 levels are gone. The AI can't tell that *Save&Return* / *Trade-In* are the two choices under
*"One of:"*, or that *"codes should be unique"* applies only to non-HW benefits.

**Solution.**

- Read nested `<ol>/<ul>/<li>` from storage format.
- Rebuild indentation and **numbering style per level** the way Confluence displays it
  (`1.` → `a.` → `i.` → `1.` → `a.` …). Respect `start="N"`.
- Never split inside a list item. When a list is too big, split **between top-level items** first,
  then between sub-items.
- When a list is split, the label carries the **parent point**:

```
Point: 1. POM UI change > b. To support multiple benefits, with following details
```

**Other list types.**

| Type                             | Storage                                                | Output                                                                                   |
| -------------------------------- | ------------------------------------------------------ | ---------------------------------------------------------------------------------------- |
| Bullet                           | `<ul><li>`                                             | `- item`                                                                                 |
| Numbered                         | `<ol><li>`                                             | `1.` / `a.` / `i.` by level                                                              |
| Task list                        | `<ac:task-list><ac:task>` with `complete`/`incomplete` | `- [x] Confirm CSV format` / `- [ ] Update swagger` (assignee mention and due date kept) |
| List item with code/table inside | `<li>` containing a macro or `<table>`                 | Kept **inside** the item, indented                                                       |
| Item with only a sub-list        | `<li><ul>…</ul></li>`                                  | Empty marker kept so numbering stays correct                                             |

### 6.4 Tables

**Problem A – table becomes word soup (POM-664 stacking table).**

PDF text:

```
ID Benefit Type Safety net check to allow stacking with 1 Multiple Hardware 2,4 2 Multiple Service 1,3,4 3 Single Hardware 2,4,3 (with checks) 4 Single Service 1,2,3,4
```

And the NFR table: `Rogers500`, `Fido300`, `HW200` (label and value glued together).

**Problem B – row split away from its columns.** In the interfaces table, if a chunk contains only
the long *Change description* cell, it no longer says it is **Consuming: POM UI → Producing: Promo
Management API**.

**Problem C – link hidden.** The *Link to API Specification* column shows only the word `Link`; the
URL is lost in the PDF.

**Problem D – merged cells.** A `rowspan` cell (for example *"Modified"* spanning rows) appears only
in the first row; later rows look like they have no change type.

**Solution – two table modes, chosen automatically.**

| Mode            | When                                                                         | Output                                                                                       |
| --------------- | ---------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------- |
| **Grid mode**   | All cells are short, simple text (no lists, no multiple paragraphs, no code) | Markdown table. Header row repeated on every split part.                                     |
| **Record mode** | Any cell has a list, multiple paragraphs, code or a nested table             | **One block per row**, every value labelled with its column name. Nested content kept as-is. |

Grid mode example (stacking table):

```markdown
| ID  | Benefit Type      | Safety net check to allow stacking with |
| --- | ----------------- | --------------------------------------- |
| 1   | Multiple Hardware | 2,4                                     |
| 2   | Multiple Service  | 1,3,4                                   |
| 3   | Single Hardware   | 2,4,3 (with checks)                     |
| 4   | Single Service    | 1,2,3,4                                 |
```

Record mode example (interfaces table, row 2):

```
Table: New/Modified/Decommissioned Interfaces — row 2 of 14

- Change Type (new, modified, decommission): Modified
- Consuming Application: POM UI
- Producing Application: Promo Management API (TMF 671)
- Link to API Specification: [Link](https://<real swagger url from href>)
- Change description:
  1. POM UI change
     a. Longer description length
     b. To support multiple benefits, with following details
        i. Max 2, if benefit is of type HW
           1. Hardware Financing credit override
           2. One of:
              a. Hardware Save&Return credit
              b. Hardware Trade-In credit
        ii. OR Max 8 non HW benefits
           1. Non HW discount codes should be unique
        iii. Options to select multi vs single benefit
  2. Promo Management API (Config time) to support multiple actions/benefits
     a. No API schema change "action" resource on promotion is already a list ...
```

**Table rules.**

| Case                                                            | Handling                                                                                                   |
| --------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------- |
| Header row(s)                                                   | Rows made only of `<th>` = header. Multiple header rows kept. No `<th>` → first row used as header.        |
| Row headers (first column `<th>`)                               | Kept; in record mode the first column value becomes the row title.                                         |
| `rowspan` / `colspan`                                           | Value **copied** into every cell it covers, so each row is self-contained.                                 |
| Empty cells                                                     | Kept as empty (grid) or `(empty)` (record), so columns don't shift.                                        |
| Pipe `                                                          | ` inside a cell                                                                                            | Escaped `\|` so the table doesn't break. |
| Numbering column (Confluence auto row numbers)                  | Kept as a normal column.                                                                                   |
| Nested table inside a cell                                      | Record mode; inner table rendered inside the cell value.                                                   |
| Very long table                                                 | Split **between rows** only. Every part repeats the header (grid) or the table name + row number (record). |
| One huge row                                                    | Split between **cells** (record mode: between column entries). Label says `row 7 (continued)`.             |
| Table caption                                                   | Kept as the table title.                                                                                   |
| Table wrapped by a 3rd-party macro (Table Filter & Charts)      | Macro treated as transparent; the inner table is processed normally.                                       |
| Sentence just before the table (*"following table describes…"*) | Glued to the table (7.5) and repeated in labels as `About this table:`.                                    |

### 6.5 Code and JSON

**How it is stored.**

```xml
<ac:structured-macro ac:name="code">
  <ac:parameter ac:name="language">json</ac:parameter>
  <ac:parameter ac:name="title">…optional…</ac:parameter>
  <ac:plain-text-body><![CDATA[ …exact text… ]]></ac:plain-text-body>
</ac:structured-macro>
```

`CDATA` = exact text: every space, quote and comment.

**Problem A – JSON cut in half.** The *"Sample response of a multi nonHardware Promotion"* spans PDF
pages 5–7. A naive cut puts `"discountCode": "RP020MAPR"` in one chunk and `"amount": "10.00"` in the
next. *"What is the amount for RP020MAPR?"* → neither chunk knows.

**Problem B – JSON doesn't know what it belongs to.** POM-664 has 5 JSON samples. #3 (PQS) and #5
(CITSEL) look almost identical:

| #   | JSON                                                     | Section                | Sentence before it                                                                                                           |
| --- | -------------------------------------------------------- | ---------------------- | ---------------------------------------------------------------------------------------------------------------------------- |
| 1   | File upload response (`bulkBenefitId`, `duplicateCount`) | PQS HL Solution        | "Sample response for multi HW benefit file upload. Request: POST /v1/promotion-management/benefit/multi-benefit/file-upload" |
| 2   | `"action": [...]` with two `bulkBenefitId`s              | PQS HL Solution        | "When POM UI calls 'create promotion' api … must ensure to send both bulk benefit IDs in the action like below"              |
| 3   | `promotionDetails` with `WL_ServiceDiscount`             | PQS HL Solution        | "Sample response of a multi nonHardware Promotion"                                                                           |
| 4   | `promotionDetails` with `WL_HwCreditOverride`            | PQS HL Solution        | "Sample response of a Multi Hardware Promotion"                                                                              |
| 5   | `promotionDetails` with `WL_ServiceDiscount`             | **CITSEL** HL Solution | "Sample Response:"                                                                                                           |

**Problem C – JSON is not valid JSON.** It contains comments (`// NEW ATTRIBUTE`) and a key with a
trailing space (`"multiBenefit "`). Parsing or pretty-printing would fail or change the spec.

**Solution.**

1. **Copy the code text exactly.** Never parse, validate, re-indent or pretty-print.
2. Keep language (`json`, `sql`, `java`…) and title.
3. Keep the code block **whole** if it fits in one chunk (the ~70-line samples in POM-664 fit).
4. If too big: cut **between whole lines**, preferring blank lines or lines that close an object
   (`}` / `},` / `]`). Every part is re-wrapped as a complete code block.
5. **Lead-in glue:** the sentence directly before the code stays in the same chunk and is repeated
   in every continuation label as `About this code:`.
6. If the code sits inside a numbered point, the point path is in the label (`Point:`).
7. Endpoints mentioned in the lead-in (for example `POST /v1/...`) are stored as `endpoints` metadata.

Example – JSON #4, part 2 of 2:

````
Document: POM-664: Technical Requirements
Location: POM > … > POM-664 - Multiple Benefits Per Promotion
Epic: POM-664
Section: POM-664 HLD > PQS HL Solution > High Level Solution
Point: 2. Enhance existing promotion qualification (v2) api
About this code: Sample response of a Multi Hardware Promotion
(part 2 of 2 – continued)

```json
            "promotionActions": [
              { "actionType": "WL_HwCreditOverride", "bulkBenefitId": "af0a456a-...", "upfrontEdge": "Y", ... },
              { "actionType": "WL_SRCreditOverride", "bulkBenefitId": "af0a456a-...", ... }
            ]
```
````

Example – JSON #5 label (now clearly different from #3):

```
Section: POM-664 HLD > CITSEL HL Solution > High Level Solution
Point: 1. Enhance CITSEL-promotion-qualification-ms service of 3 Existing Apis to return new response element "multiBenefit"
About this code: Sample Response:
```

**Other code-like content.**

| Type                       | Storage                          | Output                                                                                 |
| -------------------------- | -------------------------------- | -------------------------------------------------------------------------------------- |
| `noformat` macro           | `<ac:plain-text-body>`           | Code block, no language                                                                |
| `<pre>`                    | Preformatted HTML                | Code block, no language                                                                |
| JSON pasted as normal text | Many `<p>` lines                 | Text kept line by line; optionally detected as JSON and wrapped in a code block        |
| Code inside a table cell   | Macro in `<td>`                  | Record mode; code kept inside the cell value                                           |
| Math / LaTeX macro         | Plain-text body                  | Code block with language `latex`                                                       |
| HTML macro (raw HTML)      | `<ac:plain-text-body>` with HTML | Kept as **text** in a code block with language `html`. **Never rendered or executed.** |

### 6.6 Links and references

**Problem (POM-664).** The PDF lost the URLs behind *Link*, *Swagger UI* and *Swagger Link: Swagger
UI*, and the Figma links. *"Where is the swagger for reserve/unreserve?"* → *"Swagger UI"* with no URL.

**Solution.** Storage keeps every target. We output Markdown links **and** store a page link record.

| Link type         | Storage                                                                                            | Output                                                                                           |
| ----------------- | -------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------ |
| External URL      | `<a href="https://…">Swagger UI</a>`                                                               | `[Swagger UI](https://…)`                                                                        |
| Confluence page   | `<ac:link><ri:page ri:space-key="POM" ri:content-title="POM-680 Stacking Verify API"/>…</ac:link>` | `[POM-680 Stacking Verify API](confluence:POM/POM-680 Stacking Verify API)` + resolved `page_id` |
| Page + anchor     | `ac:anchor="R726changes…"`                                                                         | `…#R726changes…`                                                                                 |
| Blog post         | `<ri:blog-post>`                                                                                   | Same as page link                                                                                |
| Attachment link   | `<ri:attachment ri:filename="x.pdf"/>`                                                             | `[x.pdf](attachment:x.pdf)`                                                                      |
| Space link        | `<ri:space ri:space-key="POM"/>`                                                                   | `[POM](confluence-space:POM)`                                                                    |
| Mail link         | `<a href="mailto:…">`                                                                              | Kept as text; email addresses are **masked in logs**                                             |
| Link with no text | –                                                                                                  | Target title or URL used as text                                                                 |

### 6.7 User mentions

**Problem (POM-664).** PDF: `SalesHub HLD (  to complete)Cheryl Vardon` and `to checkShilp Pancholi`.
Names moved out of their sentence.

**Solution.** Storage has `<ac:link><ri:user ri:userkey="8a7f…"/></ac:link>` in the right place.

1. Parser outputs `@user:8a7f…` in place.
2. Loader resolves the key with the users API (cached) → `@Cheryl Vardon`.
3. The user key is stored in `mentions` metadata (*"what is pending on Cheryl?"*).
4. Unresolvable/deactivated user → `@user:8a7f… (unknown user)` — never dropped.

Result: `SalesHub HLD (@Cheryl Vardon to complete)`.

### 6.8 Jira macros and Jira keys

| Case              | Storage                         | Output                              | Metadata                        |
| ----------------- | ------------------------------- | ----------------------------------- | ------------------------------- |
| Single issue      | `jira` macro with `key=POM-680` | `[Jira: POM-680]`                   | `jira_keys: ["POM-680"]`        |
| JQL table / count | `jira` macro with `jqlQuery=…`  | `[Jira query: project = POM AND …]` | `jira_queries`                  |
| Key typed as text | `POM-21072` in a sentence       | Unchanged                           | Detected by regex → `jira_keys` |

The result rows of a JQL table are **live Jira data**, not page content. They are indexed by the
Jira connector, not copied into the page.

### 6.9 Panels, expand, status, layouts, tabs

| Element                                   | Problem                                             | Solution                                                   | Output                            |
| ----------------------------------------- | --------------------------------------------------- | ---------------------------------------------------------- | --------------------------------- |
| Info / Note / Warning / Tip / Panel       | Panel type carries meaning (*Warning*)              | Content kept; panel type + title in the label as `Within:` | `Within: Info: Assumption`        |
| Expand                                    | Content is **hidden** in the UI but is real content | Always included; expand title in the label                 | `Within: Expand: Error scenarios` |
| Status lozenge                            | Only a coloured badge                               | Title kept                                                 | `[Status: IN REVIEW]`             |
| Page layouts (multi-column)               | Reading order can mix                               | Section by section, column left → right                    | normal blocks                     |
| Section / Column macros                   | –                                                   | Transparent                                                | normal blocks                     |
| Tabs (3rd-party: UI Tabs, Aura, Localtab) | Only one tab visible in UI                          | All tabs included; tab title in label                      | `Within: Tab: Rogers`             |
| Newer panel format (`ac:adf-extension`)   | Content stored **twice** (node + fallback)          | Use the node, skip the fallback, so no duplicate           | normal blocks                     |

### 6.10 Include, excerpt, page properties

| Element                                   | Problem                                                                     | Solution                                                                                                                                                                                     |
| ----------------------------------------- | --------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `include` (whole page)                    | Body has only a reference; content would be missing from this page's chunks | Fetch the included page; insert its content **in place**, labelled `Included from: <page>`. Max depth 3, cycle protection. Included content keeps the **stricter** permission of both pages. |
| `excerpt-include`                         | Same, but only the excerpt part                                             | Same as above, excerpt only.                                                                                                                                                                 |
| `excerpt`                                 | Marks the page summary                                                      | Content kept normally; also stored as `page_summary` (used in directory chunks 5.3.4).                                                                                                       |
| Page properties (`details`)               | Key/value table (Owner, Status, Epic, Target release)                       | Content kept (grid table) **and** stored as `page_properties` metadata for filtering.                                                                                                        |
| Page properties report (`detailssummary`) | Generated table from other pages                                            | Dropped (dynamic). The data is indexed from the source pages.                                                                                                                                |

### 6.11 Navigation and dynamic macros

These macros **generate** content when viewed. Nothing is stored in the body, so there is nothing
to lose. We drop them and **count** them in the audit report.

`toc`, `toc-zone`, `children`, `pagetree`, `pagetreesearch`, `recently-updated`, `contentbylabel`,
`content-report-table`, `livesearch`, `blog-posts`, `page-index`, `space-details`, `attachments`
(list), `tasks-report`, `popular-labels`, `listlabels`, `detailssummary`.

`children` and `pagetree` are replaced by **directory chunks** built from our own tree (5.3.4).

### 6.12 Images

**Problem (POM-664).** The SSP section has captions *"Hardware page for reference only"*, *"Wireless
Plan page tool tip for reference only"*, *"Summary & Confirmation pages for reference only"*, and the
OneView section says *"see mock up below"*. The screenshots carry UI requirements, but the page body
only has a reference to the image file.

```xml
<ac:image ac:alt="Hardware page"><ri:attachment ri:filename="ssp-hardware-page.png"/></ac:image>
```

**Solution.**

| Phase       | What we do                                                                                                                                                                     | Output                                                                                    |
| ----------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ----------------------------------------------------------------------------------------- |
| **Phase 1** | Keep a marker **in the exact place**, with alt text, caption, file name. Store attachment id + download link.                                                                  | `![Hardware page for reference only](attachment:ssp-hardware-page.png)`                   |
| **Phase 2** | Download the image → **OCR** (text in the picture) or a **vision model** (description). Insert below the marker, clearly labelled as generated. Cached per attachment version. | `> [Image text – auto-generated] Promo: $20 HW credit + $15 Trade-in credit, 24 months …` |

Rules: skip icons/emoticons and images under a size threshold; external images (`<ri:url>`) keep
the URL only; screenshots may contain customer data → only approved model endpoints.

### 6.13 Diagrams

| Type                                          | Stored as                                | Phase 1                                          | Phase 2                                                                              |
| --------------------------------------------- | ---------------------------------------- | ------------------------------------------------ | ------------------------------------------------------------------------------------ |
| draw.io                                       | Macro + `.drawio` XML attachment         | `[Diagram: qualification-flow]` + attachment ref | Parse XML → boxes and arrows as text: `OV → Commerce Connect: /v1/eligibleDiscounts` |
| Gliffy                                        | Macro + Gliffy JSON attachment           | Same                                             | Parse JSON labels                                                                    |
| PlantUML / Mermaid / sequence-diagram plugins | Diagram **source text** inside the macro | Source kept as a code block (already readable)   | –                                                                                    |
| Lucidchart / Figma                            | External link                            | Link kept (e.g. OVUXD-1182 Figma)                | – (outside Confluence)                                                               |

POM-664 says *"(Sequence diagram is only available to view online)"* → if the macro has source
text, it is kept; otherwise a marker is kept.

### 6.14 Attachments (files)

| Type                                 | Phase 1                                      | Phase 2                                                           |
| ------------------------------------ | -------------------------------------------- | ----------------------------------------------------------------- |
| Images (png, jpg, gif)               | Marker + inventory                           | OCR / vision                                                      |
| PDF                                  | Inventory record (name, size, version, link) | Text extraction → chunked as its own document, linked to the page |
| Word / Excel / PowerPoint            | Inventory record                             | Text extraction; Excel per sheet in grid/record mode              |
| CSV (e.g. bulk HW benefit templates) | Inventory record                             | Parsed as a table                                                 |
| ZIP, video, binaries                 | Inventory record only                        | –                                                                 |

Every attachment referenced in the body **must** exist in the attachment inventory (check 3).
Size limit (e.g. 20 MB) is configurable; larger files are inventoried, not extracted.

### 6.15 Comments

| Type                   | Problem                                                 | Solution                                                                                                                                       |
| ---------------------- | ------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------- |
| Footer (page) comments | Often contain decisions/clarifications; not in the body | Each thread (comment + replies) = one document linked to the page. Label: `Comment on POM-664: Technical Requirements by @user on 2026-08-12`. |
| Inline comments        | The body only has a marker around the highlighted text  | Keep the highlighted text in the body; store the comment with the **highlighted text** and the **section path** where it sits.                 |
| Resolved comments      | May be outdated                                         | Stored with `resolution=resolved`; excluded from search by default (configurable).                                                             |

### 6.16 Templates and placeholders

**Problem (POM-664).**

```
Use Case Triggers
<Events which trigger this epic>
Assumptions
<List any assumptions made when designing this epic>
Security Impacts
<Highlight any specific security implications for this particular epic>
Data & AI (ED&A) Solution (Srinivasa Venkatesh - EXT to complete)
```

*"What are the security impacts of POM-664?"* could return the template hint as if it were the answer.

**Solution.** Storage tells the two cases apart:

| Case                                                                                      | Storage                              | Handling                                                                     |
| ----------------------------------------------------------------------------------------- | ------------------------------------ | ---------------------------------------------------------------------------- |
| Template hint (grey text, never typed)                                                    | `<ac:placeholder>…</ac:placeholder>` | **Dropped**, counted in the audit report.                                    |
| Template variable                                                                         | `<at:var at:name="…"/>`              | Dropped, counted.                                                            |
| Text typed by the author (e.g. *"(… to complete)"*, or a typed `<List any assumptions…>`) | Normal text                          | **Kept**. Section marked `incomplete: true` when it only contains such text. |
| Whole template/sample page (*POM-0 Sample Epic*)                                          | Page                                 | Excluded by `page_kind = template`.                                          |

The AI can then answer: *"The Security Impacts section of POM-664 is not filled in yet."*

### 6.17 Tasks and decisions

| Element                      | Output                                                          |
| ---------------------------- | --------------------------------------------------------------- |
| Task (`ac:task`)             | `- [x] text` / `- [ ] text`, assignee mention and due date kept |
| Decision list (newer format) | `- Decision: text` (state kept)                                 |

### 6.18 Dates, emoji, anchors

| Element             | Storage                                                                                     | Output                                                                        |
| ------------------- | ------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------- |
| Date picker         | `<time datetime="2026-05-28"/>`                                                             | `2026-05-28`                                                                  |
| Dates typed in text | *"(Updated 2026-05-28)"*, *"Added solution on 2026-08-12"*, *"New Figma Link June 16/2026"* | Unchanged, kept next to the content they describe                             |
| Emoticon / emoji    | `<ac:emoticon ac:name="tick"/>`                                                             | `✅` or `:tick:`                                                               |
| Anchor              | `anchor` macro                                                                              | Dropped (no content); anchor name stored so page links with `#anchor` resolve |

The page `version` and `updated_at` are stored on every chunk, so answers can say how recent the
content is.

### 6.19 Unknown and 3rd-party macros

**Problem.** Marketplace apps add macros we don't know (Scroll, Comala workflow, roadmap planner,
numbered headings, charts, custom plugins). Silently skipping them loses data.

**Solution – never silently drop.**

| The unknown macro has… | Handling                                                      |
| ---------------------- | ------------------------------------------------------------- |
| Rich text body         | Treated as a container; content kept; macro name in `Within:` |
| Plain text body        | Kept as a code block with the macro name as language          |
| Only parameters        | Written out: `[roadmap macro: timeline=Q3]`                   |
| Nothing                | Marker `[macro: name]`                                        |

Every unknown macro name is counted in the audit report so we can add proper handling later.

### 6.20 Page-level states and content types

| Case                                                 | Handling                                                                                                        |
| ---------------------------------------------------- | --------------------------------------------------------------------------------------------------------------- |
| Current page                                         | Indexed                                                                                                         |
| Draft (never published)                              | Not indexed                                                                                                     |
| Archived                                             | Not indexed by default (configurable)                                                                           |
| Trashed / deleted                                    | Chunks deleted (with subtree)                                                                                   |
| Blog post                                            | Indexed if enabled for the space; `content_type = blogpost`                                                     |
| Old versions (history)                               | Not indexed; only the current version. `version` stored for traceability                                        |
| Very large page (POM-664: 37 PDF pages, ~85 KB text) | Normal; produces many chunks                                                                                    |
| Empty page                                           | One directory chunk if it has children; otherwise skipped and listed in the audit                               |
| Broken storage XML                                   | Fallback plain-text extraction (all text kept, structure lost); page flagged `used_fallback`, reviewed manually |

### 6.21 Quick-reference table

| Element                              | Kept as                           | Dropped?                       | Loss check covers it |
| ------------------------------------ | --------------------------------- | ------------------------------ | -------------------- |
| Headings                             | Section path + `#` headings       | No                             | ✅                    |
| Paragraphs, bold, italic, code       | Markdown                          | No                             | ✅                    |
| Strikethrough                        | `~~text~~`                        | No                             | ✅                    |
| Colour / font styling                | Plain text                        | Styling only                   | ✅                    |
| Lists (all levels), tasks            | Nested Markdown                   | No                             | ✅                    |
| Tables (grid / record)               | Markdown table / labelled records | No                             | ✅                    |
| Merged cells                         | Value copied                      | No                             | ✅                    |
| Code / JSON / noformat / pre         | Exact code block                  | No                             | ✅                    |
| Links (page, URL, attachment, space) | Markdown links + link records     | No                             | ✅ + inventory        |
| Mentions                             | `@Name` + user key                | No                             | ✅ + inventory        |
| Jira macro                           | `[Jira: KEY]` + metadata          | No                             | inventory            |
| Panels, expand, tabs, layouts        | Content + `Within:` label         | No                             | ✅                    |
| Status                               | `[Status: X]`                     | No                             | ✅                    |
| Include / excerpt-include            | Inlined + `Included from:`        | No                             | ✅ + inventory        |
| Page properties                      | Table + metadata                  | No                             | ✅                    |
| Navigation macros (toc, children…)   | Directory chunk (from tree)       | Macro only (generated content) | counted              |
| Placeholders / template vars         | –                                 | Yes (not authored content)     | counted              |
| Images                               | Marker (+ OCR later)              | No                             | inventory            |
| Diagrams                             | Marker / source (+ parse later)   | No                             | inventory            |
| Attachments                          | Inventory (+ extraction later)    | No                             | inventory            |
| Comments                             | Separate linked documents         | No                             | inventory            |
| Unknown macros                       | Body / params / marker            | No                             | counted              |
| HTML macro                           | Text only, never executed         | No                             | ✅                    |
| Invisible characters                 | –                                 | Yes (no data)                  | –                    |

---

## 7. Chunking strategy

### 7.1 Rules in order of priority

1. **Split by section first** (headings).
2. Inside a section, split **between blocks** (paragraph, list, table, code, image).
3. If one block is too big, split **inside it at safe points only**:

   | Block        | Safe split points (best first)               | Repeated on every continuation                |
   | ------------ | -------------------------------------------- | --------------------------------------------- |
   | Paragraph    | Sentence end → word                          | – (overlap, 7.6)                              |
   | List         | Top-level item → sub-item → line             | Parent point path (`Point:`)                  |
   | Grid table   | Row → cell                                   | Header row + separator                        |
   | Record table | Row → column entry                           | Table name + row number + column name         |
   | Code         | Blank line / closing bracket line → any line | Code fence with language + `About this code:` |

4. **Last resort** for a single gigantic sentence/word/line: cut at a whitespace boundary. Even then
   nothing is lost (check 2).

### 7.2 Sizes (configurable)

| Setting          | Default                           | Meaning                                               |
| ---------------- | --------------------------------- | ----------------------------------------------------- |
| `target_tokens`  | 500                               | Preferred chunk size                                  |
| `max_tokens`     | 800                               | Hard limit for label + body                           |
| `min_tokens`     | 120                               | Smaller sections are merged with the next one         |
| `overlap_tokens` | 60                                | Only for prose continuing in the same section         |
| Tokenizer        | Embedding model's tokenizer (TBD) | Until chosen, a conservative estimate (`chars / 3.5`) |

### 7.3 Chunk label (context header)

The label is part of the **embedded text** but **not** part of the body checked for loss.

```
Document: <page title>
Location: <space> > <ancestor titles…>
Epic: <epic_key>                         (if any)
Section: <heading path>
Point: <list item path>                  (if split inside a list or code sits in a point)
Table: <table name> — row X of N          (if table content)
About this code/table: <lead-in sentence> (if code/table/image has a lead-in)
Within: <panel / expand / tab / include>  (if inside a container)
(part X of N – continued)                 (if the chunk continues a split block)
```

### 7.4 Glue rules (things that must stay together)

| Rule                                                                                        | Why                                 | Example                                                     |
| ------------------------------------------------------------------------------------------- | ----------------------------------- | ----------------------------------------------------------- |
| **Heading carry** – a heading is never the last thing in a chunk                            | Orphan headings make useless chunks | `### Sample response` moves to the next chunk with its JSON |
| **Lead-in glue** – the paragraph directly before a code block, table or image stays with it | It says what the block is           | *"Sample response of a Multi Hardware Promotion"* + JSON #4 |
| **List item** – never split inside one item                                                 | Keeps a rule with its sub-rules     | *"One of:"* + *Save&Return* + *Trade-In*                    |
| **Table row** – never split inside one row (unless the row alone is too big)                | Keeps values with their columns     | Row 2 of the interfaces table                               |
| **Code line** – never split inside a line                                                   | Keeps keys with values              | `"amount": "10.00"`                                         |

### 7.5 First-part sizing

When a big block must be split and a heading or lead-in sits right above it, the **first part is made
smaller** so it fits in the same chunk as its heading/lead-in.

### 7.6 Overlap

- Only for **paragraphs/lists** that continue in the same section: the last ~60 tokens of the
  previous chunk are repeated at the top as `[…] <tail>`.
- Not used for tables and code (they repeat their header/fence instead).
- Overlap is outside the body, so it never hides a gap.

### 7.7 Small sections

A section under `min_tokens` is merged with the **next section** if the result stays under
`target_tokens`. The label then uses the common part of both section paths; both headings remain
in the body. Example: in POM-664, *"RB360 & RBCEL HL Solution"*, *"Digital Channel HL Solution"* and
*"Commerce Connect HL Solution"* are one line each (mostly a link to another page); they merge into
one chunk instead of three tiny ones.

### 7.8 Duplicates

**Problem (POM-664).** *Best Offer Logic* and *Cases 1–4* appear word for word in both **OneView** and
**SalesHub**. Two defect notes look the same but differ in one word (*"POM **Benefit** name"* vs
*"POM **Promotion** name"*).

**Solution.** Never deduplicate at ingestion. Each copy is its own chunk with its own section
label. `content_hash` lets retrieval merge exact duplicates into one result that cites both sections.

### 7.9 Chunk IDs

`confluence:<page_id>:v<version>:<index>` – stable and repeatable. Same page version → same IDs
and hashes on every run.

### 7.10 Worked example – POM-664 from start to chunks

**Storage (simplified):**

```xml
<h1>Technical Solution Overview</h1>
<p>POM solution is based on TMF 671 Spec …</p>
<h2>New/Modified/Decommissioned Interfaces</h2>
<table>
  <tr><th>Change Type …</th><th>Consuming Application</th><th>Producing Application</th>
      <th>Link to API Specification</th><th>Change description</th></tr>
  <tr><td>Modified</td><td>Promo Management API (TMF 671)</td><td>Promotion Database</td>
      <td><a href="https://…">Link</a></td>
      <td><ol><li>The database already supports 1-many relation …</li>
              <li>New column on Promotion table …</li>
              <li>New Api to accept single bulk HW file …</li></ol></td></tr>
  <tr><td>Modified</td><td>POM UI</td><td>Promo Management API (TMF 671)</td>
      <td><a href="https://…">Link</a></td>
      <td><ol><li>POM UI change<ol><li>Longer description length</li> …</ol></li></ol></td></tr>
  …
</table>
```

**Chunks produced:**

| #   | Label (short)                                   | Body                                                                           |
| --- | ----------------------------------------------- | ------------------------------------------------------------------------------ |
| 0   | Section: Technical Solution Overview            | Heading + TMF 671 paragraph + resource list                                    |
| 1   | Section: … > Interfaces · Table: row 1 of 14    | Record: Modified / Promo Management API / Promotion Database / Link / 3 points |
| 2   | Section: … > Interfaces · Table: row 2 of 14    | Record: Modified / POM UI / … / full 5-level list                              |
| 3   | Section: … > Interfaces · Table: rows 3–4 of 14 | Records: Channels (PQS) / OV and RB 360                                        |
| …   | …                                               | …                                                                              |

Every row chunk can answer on its own, keeps its column names, nesting and real link URL.

---

## 8. Zero data loss – how we prove it

We don't hope nothing is lost; **four automatic checks** prove it on every run.

| #   | Check                 | Compares                                                                                                                           | Fails when                                                   | Action                                                        |
| --- | --------------------- | ---------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------ | ------------------------------------------------------------- |
| 1   | **Word audit**        | Every word in the raw storage XHTML vs the canonical Markdown (ignoring only placeholders, macro parameters and navigation macros) | Any word is missing                                          | Page `FAILED`; keep the last good version in the index; alert |
| 2   | **Coverage**          | Chunk bodies vs canonical Markdown                                                                                                 | Any gap, overlap or changed text between chunks              | Page `FAILED`; alert                                          |
| 3   | **Inventory**         | References in the body (images, attachments, links, mentions, includes, Jira keys) vs stored records                               | Anything referenced is not recorded                          | Page `PARTIAL`; alert                                         |
| 4   | **Tree completeness** | Pages found by the tree walk vs pages with a status                                                                                | A page has no status (not indexed, not failed, not excluded) | Run `INCOMPLETE`; alert                                       |

Why labels, repeated headers and overlap can't hide a gap: they live **outside** the body. Check 2
only looks at the bodies, which must join back into the exact original Markdown.

**Audit report example (one page):**

```json
{
  "page_id": "275252964",
  "version": 42,
  "status": "INDEXED",
  "word_audit": { "missing_words": {}, "source_words": 11873, "output_words": 12410 },
  "coverage": { "ok": true, "chunks": 61 },
  "inventory": { "attachments": 9, "images": 7, "page_links": 4, "mentions": 4, "jira_keys": 9, "missing": [] },
  "dropped": { "toc": 1, "placeholders": 4 },
  "unknown_macros": {},
  "incomplete_sections": ["Use Case Triggers", "Assumptions", "Security Impacts", "Data & AI (ED&A) Solution"],
  "used_fallback": false
}
```

---

## 9. Schemas

### 9.1 Raw page

Table `confluence_raw_page` – one row per page version.

| Field                       | Type           | Example                           | Notes                                        |
| --------------------------- | -------------- | --------------------------------- | -------------------------------------------- |
| `page_id`                   | text (PK part) | `275252964`                       | Confluence content id                        |
| `version`                   | int (PK part)  | `42`                              |                                              |
| `space_key`                 | text           | `POM`                             |                                              |
| `content_type`              | text           | `page`                            | `page` / `blogpost`                          |
| `status`                    | text           | `current`                         | `current` / `archived` / `trashed` / `draft` |
| `title`                     | text           | `POM-664: Technical Requirements` | Full title from API                          |
| `storage_xhtml`             | text           | `<h1>Technical Solution…`         | Byte-for-byte                                |
| `api_payload`               | jsonb          | `{…}`                             | Full API response (without body)             |
| `labels`                    | text[]         | `["pom","hld"]`                   |                                              |
| `created_by` / `updated_by` | text           | user keys                         |                                              |
| `created_at` / `updated_at` | timestamptz    | `2026-08-12T10:21:00Z`            |                                              |
| `fetched_at`                | timestamptz    |                                   |                                              |
| `payload_hash`              | text           | `sha256:…`                        | Detects real changes                         |

### 9.2 Page tree node

Table `confluence_page_tree` – one row per page (current state).

| Field             | Type        | Example                                                                                                   |
| ----------------- | ----------- | --------------------------------------------------------------------------------------------------------- |
| `page_id`         | text PK     | `275252964`                                                                                               |
| `space_key`       | text        | `POM`                                                                                                     |
| `parent_id`       | text        | id of *POM-664 - Multiple Benefits Per Promotion*                                                         |
| `ancestor_ids`    | text[]      | `[<WLS id>, <Initiative 1 id>, <POM-664 epic id>]`                                                        |
| `ancestor_titles` | text[]      | `["Promotion & Offer Manager (WLS)", "Initiative 1: Epics", "POM-664 - Multiple Benefits Per Promotion"]` |
| `depth`           | int         | `3`                                                                                                       |
| `position`        | int         | sidebar order among siblings                                                                              |
| `children_count`  | int         | `0`                                                                                                       |
| `title`           | text        | `POM-664: Technical Requirements`                                                                         |
| `page_kind`       | text        | `epic_subpage`                                                                                            |
| `epic_key`        | text        | `POM-664`                                                                                                 |
| `page_summary`    | text        | from `excerpt`, if any                                                                                    |
| `page_properties` | jsonb       | `{"Owner": "...", "Status": "..."}`                                                                       |
| `effective_acl`   | jsonb       | `{"groups": ["pom-team"], "users": []}`                                                                   |
| `index_status`    | text        | `INDEXED` / `FAILED` / `PARTIAL` / `EXCLUDED` / `DELETED`                                                 |
| `indexed_version` | int         | `42`                                                                                                      |
| `last_seen_at`    | timestamptz | Used to detect deletions                                                                                  |

### 9.3 Page link

Table `confluence_page_link`.

| Field            | Type | Example                                                                                                                          |
| ---------------- | ---- | -------------------------------------------------------------------------------------------------------------------------------- |
| `from_page_id`   | text | `275252964`                                                                                                                      |
| `from_chunk_id`  | text | `confluence:275252964:v42:14`                                                                                                    |
| `link_type`      | text | `page_link` / `include` / `excerpt_include` / `jira_issue` / `attachment` / `user_mention` / `external_url` / `parent` / `child` |
| `target`         | text | `POM:POM-680 Stacking Verify API` / `POM-21072` / `https://…` / user key                                                         |
| `target_page_id` | text | resolved id or null                                                                                                              |
| `anchor`         | text | `R726changes…`                                                                                                                   |
| `link_text`      | text | `Swagger UI`                                                                                                                     |
| `resolved`       | bool | `true`                                                                                                                           |

### 9.4 Attachment

Table `confluence_attachment`.

| Field                | Type    | Example                                                 |
| -------------------- | ------- | ------------------------------------------------------- |
| `attachment_id`      | text PK | `att123456`                                             |
| `page_id`            | text    | `275252964`                                             |
| `filename`           | text    | `ssp-hardware-page.png`                                 |
| `media_type`         | text    | `image/png`                                             |
| `size_bytes`         | int     | `184233`                                                |
| `version`            | int     | `1`                                                     |
| `download_url`       | text    | `/download/attachments/275252964/ssp-hardware-page.png` |
| `referenced_in_body` | bool    | `true`                                                  |
| `extraction_status`  | text    | `PENDING` / `DONE` / `SKIPPED_SIZE` / `UNSUPPORTED`     |
| `extracted_text`     | text    | OCR / vision / PDF text (phase 2)                       |
| `extraction_method`  | text    | `ocr` / `vision` / `pdf_text` / `drawio_xml`            |
| `content_hash`       | text    | Process each version once                               |

### 9.5 Comment

Table `confluence_comment`.

| Field               | Type        | Example                       |
| ------------------- | ----------- | ----------------------------- |
| `comment_id`        | text PK     |                               |
| `page_id`           | text        | `275252964`                   |
| `parent_comment_id` | text        | for replies                   |
| `location`          | text        | `footer` / `inline`           |
| `highlighted_text`  | text        | inline only                   |
| `section_path`      | text[]      | where the inline comment sits |
| `author`            | text        | resolved name                 |
| `storage_xhtml`     | text        | comment body                  |
| `resolution`        | text        | `open` / `resolved`           |
| `created_at`        | timestamptz |                               |

### 9.6 Canonical document and block

In code (`domain/document.py`):

```text
SourceDocument
  source            "confluence"
  source_id         "275252964"
  title             "POM-664: Technical Requirements"
  url               "https://reqcentral.com/wiki/spaces/POM/pages/275252964"
  content           <storage XHTML>
  version           42
  space_key         "POM"
  ancestors         ("Promotion & Offer Manager (WLS)", "Initiative 1: Epics", "POM-664 - Multiple Benefits Per Promotion")
  epic_key          "POM-664"
  page_kind         "epic_subpage"
  labels, acl, author, created_at, updated_at, metadata

Block
  kind              heading | paragraph | list | table | code | image
  markdown          rendered text of this block
  heading_path      ("POM-664 HLD", "PQS HL Solution", "High Level Solution")
  point_path        ("2. Enhance existing promotion qualification (v2) api",)
  container         ("Info: Assumption",)
  lead_in           "Sample response of a Multi Hardware Promotion"
  table_mode        grid | record | null
  split_points      safe split offsets, best level first
  repeat_prefix     table header / code fence opening
  repeat_suffix     code fence closing

StructuredDocument
  markdown          full canonical Markdown
  blocks            list of Block
  offsets           start position of each block in markdown
  references        pages, users, attachments, urls, jira_keys, includes
```

### 9.7 Chunk

Stored in the metadata DB and sent to the vector store.

```json
{
  "chunk_id": "confluence:275252964:v42:2",
  "document_id": "confluence:275252964",
  "index": 2,
  "text": "Document: POM-664: Technical Requirements\nLocation: POM > Promotion & Offer Manager (WLS) > Initiative 1: Epics > POM-664 - Multiple Benefits Per Promotion\nEpic: POM-664\nSection: Technical Solution Overview > New/Modified/Decommissioned Interfaces\nTable: New/Modified/Decommissioned Interfaces — row 2 of 14\n\n- Change Type (new, modified, decommission): Modified\n- Consuming Application: POM UI\n- Producing Application: Promo Management API (TMF 671)\n- Link to API Specification: [Link](https://…)\n- Change description:\n  1. POM UI change\n     a. Longer description length\n     …",
  "body": "- Change Type (new, modified, decommission): Modified\n- Consuming Application: POM UI\n…",
  "start": 1834,
  "end": 3120,
  "token_count": 498,
  "content_hash": "sha256:9f2c…",
  "metadata": {
    "source": "confluence",
    "page_id": "275252964",
    "version": 42,
    "space_key": "POM",
    "title": "POM-664: Technical Requirements",
    "url": "https://reqcentral.com/wiki/spaces/POM/pages/275252964",
    "content_type": "page",
    "page_kind": "epic_subpage",
    "epic_key": "POM-664",
    "ancestor_ids": ["<WLS id>", "<Initiative 1 id>", "<POM-664 epic id>"],
    "ancestor_titles": ["Promotion & Offer Manager (WLS)", "Initiative 1: Epics", "POM-664 - Multiple Benefits Per Promotion"],
    "section_path": ["Technical Solution Overview", "New/Modified/Decommissioned Interfaces"],
    "point_path": [],
    "container": [],
    "block_kinds": ["table"],
    "table": { "name": "New/Modified/Decommissioned Interfaces", "mode": "record", "rows": [2], "total_rows": 14 },
    "code_language": null,
    "lead_in": null,
    "is_continuation": false,
    "continues": false,
    "generated": false,
    "incomplete": false,
    "included_from": null,
    "jira_keys": [],
    "mentions": [],
    "attachments": [],
    "page_links": [],
    "endpoints": [],
    "labels": ["pom"],
    "acl_groups": ["pom-team"],
    "acl_users": [],
    "updated_at": "2026-08-12T10:21:00Z"
  }
}
```

### 9.8 Vector store index fields

| Field                      | Type      | Filterable                       | Used for                                                                 |
| -------------------------- | --------- | -------------------------------- | ------------------------------------------------------------------------ |
| `id`                       | string    | –                                | `chunk_id`                                                               |
| `vector`                   | float[]   | –                                | Semantic search                                                          |
| `text`                     | string    | keyword search                   | Hybrid (keyword + vector) search; exact names like `WL_HwCreditOverride` |
| `space_key`                | keyword   | ✅                                | "only POM"                                                               |
| `page_id`                  | keyword   | ✅                                | Delete/replace page chunks                                               |
| `epic_key`                 | keyword   | ✅                                | "only POM-664"                                                           |
| `ancestor_ids`             | keyword[] | ✅                                | "only under Initiative 1"                                                |
| `page_kind`                | keyword   | ✅                                | Exclude dashboards/directories                                           |
| `section_path`             | keyword[] | ✅                                | "only CITSEL section"                                                    |
| `block_kinds`              | keyword[] | ✅                                | "only JSON samples / tables"                                             |
| `jira_keys`                | keyword[] | ✅                                | "everything about POM-21072"                                             |
| `acl_groups` / `acl_users` | keyword[] | ✅ (**mandatory on every query**) | Permission filter                                                        |
| `updated_at`               | date      | ✅                                | Freshness                                                                |
| `version`                  | int       | –                                | Traceability                                                             |
| `content_hash`             | keyword   | –                                | Duplicate merging                                                        |

### 9.9 Audit report

Table `ingestion_audit` – one row per page per run (example in section 8).

| Field                         | Type                                                                |
| ----------------------------- | ------------------------------------------------------------------- |
| `run_id`                      | text                                                                |
| `page_id` / `version`         | text / int                                                          |
| `status`                      | `INDEXED` / `FAILED` / `PARTIAL` / `EXCLUDED` / `SKIPPED_UNCHANGED` |
| `missing_words`               | jsonb                                                               |
| `coverage_ok`                 | bool                                                                |
| `inventory_missing`           | jsonb                                                               |
| `dropped_macros`              | jsonb                                                               |
| `unknown_macros`              | jsonb                                                               |
| `placeholders`                | int                                                                 |
| `incomplete_sections`         | text[]                                                              |
| `used_fallback`               | bool                                                                |
| `chunk_count` / `token_total` | int                                                                 |
| `error`                       | text                                                                |

### 9.10 Sync state

Table `sync_state`.

| Field                     | Type        | Example                |
| ------------------------- | ----------- | ---------------------- |
| `source`                  | text        | `confluence`           |
| `space_key`               | text        | `POM`                  |
| `last_full_sync_at`       | timestamptz |                        |
| `last_incremental_cursor` | timestamptz | `2026-11-29T10:00:00Z` |
| `last_run_id`             | text        |                        |
| `last_run_status`         | text        | `OK` / `INCOMPLETE`    |

### 9.11 How the tables relate

```mermaid
erDiagram
  confluence_page_tree ||--o{ confluence_raw_page : "has versions"
  confluence_page_tree ||--o{ confluence_page_tree : "parent of"
  confluence_page_tree ||--o{ chunk : "split into"
  confluence_page_tree ||--o{ confluence_attachment : "has"
  confluence_page_tree ||--o{ confluence_comment : "has"
  confluence_page_tree ||--o{ confluence_page_link : "links from"
  chunk ||--o{ confluence_page_link : "contains"
  confluence_page_tree ||--o{ ingestion_audit : "audited in"
```

---

## 10. Sync, updates and deletions

| Job                    | When                            | What it does                                                                                                    |
| ---------------------- | ------------------------------- | --------------------------------------------------------------------------------------------------------------- |
| **Full sync**          | First run, then weekly          | Walk the whole tree; fetch every page; rebuild tree; re-index changed pages; detect deletions (pages not seen). |
| **Incremental sync**   | Every N minutes (configurable)  | CQL `lastmodified >` cursor → fetch only changed pages (plus their attachments/comments).                       |
| **Permission refresh** | Daily                           | Re-read restrictions for all pages; recalculate `effective_acl` for subtrees.                                   |
| **Re-parse**           | When the parser version changes | Re-parse from the raw layer without calling Confluence.                                                         |

Rules:

- A page is re-indexed only if `version` or `payload_hash` changed (or the parser version changed).
- Old chunks of a page are replaced **after** the new chunks pass all checks (no empty window).
- Moves/renames re-index the page **and its subtree** (labels changed).
- Deleted/trashed pages: all chunks, links, attachments and comments removed, including subtree.
- One failing page never stops the run; it is recorded in the audit and retried next run.

---

## 11. Security and permissions

| Topic                      | Rule                                                                                                          |
| -------------------------- | ------------------------------------------------------------------------------------------------------------- |
| PAT storage                | In a secret vault or environment variable only. Never in code, YAML or logs.                                  |
| Service account            | Read-only; only the spaces we ingest.                                                                         |
| XML parsing                | Safe parser (`defusedxml`) – blocks XXE and entity-expansion attacks.                                         |
| HTML macro / raw HTML      | Treated as text; never rendered or executed.                                                                  |
| **Effective ACL**          | Space permission ∩ every **ancestor's** view restriction ∩ the page's own restriction. Stored on every chunk. |
| Included content           | Gets the **stricter** ACL of the including and included page.                                                 |
| Retrieval                  | ACL filter is **mandatory on every query**; no filter → no results.                                           |
| Logs                       | No page body text; emails and tokens masked.                                                                  |
| Images to AI models        | Only approved model endpoints (screenshots can contain customer data).                                        |
| Restricted-space exclusion | Configurable deny-list (e.g. HR, Legal).                                                                      |

---

## 12. Testing and acceptance criteria

**Test fixtures** (`tests/fixtures/confluence/`): synthetic storage XHTML (no confidential text)
shaped like POM-664, covering every element in section 6, plus a small page-tree fixture shaped like
the POM sidebar.

| #   | Acceptance criterion                                                                                        |
| --- | ----------------------------------------------------------------------------------------------------------- |
| A1  | Word audit: **0 missing words** for every fixture.                                                          |
| A2  | Coverage: chunk bodies join back into the exact canonical Markdown.                                         |
| A3  | No chunk exceeds `max_tokens`.                                                                              |
| A4  | 5-level nested list (POM UI row) keeps all levels and `1/a/i` numbering.                                    |
| A5  | Every table part has its header (grid) or table name + row number (record); every row appears exactly once. |
| A6  | `rowspan`/`colspan` values copied into every covered cell.                                                  |
| A7  | Every code part is a complete code block with language; code text is byte-identical.                        |
| A8  | JSON lead-in sentence is in the same chunk and in every continuation label.                                 |
| A9  | PQS and CITSEL JSON samples have different `section_path`.                                                  |
| A10 | Mentions resolved to names; links keep real URLs.                                                           |
| A11 | `ac:placeholder` text never appears in output; typed "to complete" text does.                               |
| A12 | `adf-extension` content appears once (no fallback duplicate).                                               |
| A13 | Unknown macro never silently dropped.                                                                       |
| A14 | Directory chunk for *Initiative 1: Epics* lists all epics in sidebar order, excluding *POM-0 Sample Epic*.  |
| A15 | `epic_key` inherited by all descendants.                                                                    |
| A16 | Moving a page re-labels the page and its subtree.                                                           |
| A17 | Parent view restriction hides all child chunks.                                                             |
| A18 | Same input → same chunk IDs and hashes.                                                                     |

**Quality evaluation** (`evaluation/`): a question set built from POM-664, e.g.

| Question                                                       | Expected source                        |
| -------------------------------------------------------------- | -------------------------------------- |
| What are the HW benefit options in a multi-benefit promotion?  | Interfaces table, row 2                |
| Can Single Hardware stack with Multiple Service?               | Stacking table, row 3                  |
| What does CITSEL return for multiBenefit?                      | CITSEL section, JSON #5                |
| What is the file-upload endpoint and what errors can it throw? | PQS section, JSON #1 + error scenarios |
| Who needs to complete the SalesHub HLD?                        | SalesHub section mention               |
| What are the security impacts of POM-664?                      | Security Impacts → "not filled in yet" |
| Which epic covers hardware financing?                          | Directory chunk → POM-380              |

---

## 13. Known limitations and phases

| Phase       | Scope                                                                                                                                                                      |
| ----------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Phase 1** | Pages + blog posts, all body elements (section 6), page tree + directory chunks, links, mentions, comments, attachment inventory, image/diagram markers, four loss checks. |
| **Phase 2** | OCR / vision for images, draw.io/Gliffy parsing, PDF/Office/CSV attachment text extraction.                                                                                |
| **Phase 3** | Jira issue enrichment for Jira macros/keys, query-time fuzzy matching for typos and field-name variants.                                                                   |

Known limitations:

- Content generated by macros at view time (Jira tables, reports, children lists) is not page
  content; it comes from its real source (Jira connector, page tree).
- Figma, Lucidchart and other external tools are linked, not ingested.
- Text in images is not searchable until phase 2.

---

## 14. Open decisions

| #   | Decision                                     | Options                                     | Impacts                                                             |
| --- | -------------------------------------------- | ------------------------------------------- | ------------------------------------------------------------------- |
| D1  | Embedding model                              | TBD                                         | Tokenizer, real token limits, multilingual quality (French content) |
| D2  | Chunk sizes                                  | 500 / 800 / 120 / 60 (default) or custom    | Retrieval precision vs context                                      |
| D3  | Spaces in scope                              | `POM` + ?                                   | Volume, cost, permissions                                           |
| D4  | Include archived pages / resolved comments?  | Yes / No (default No)                       | Noise vs completeness                                               |
| D5  | Attachments and image OCR in phase 1?        | Yes / No (default No)                       | Cost, timeline                                                      |
| D6  | Dashboard pages                              | Exclude (default) / index static text       | Noise                                                               |
| D7  | Epic title pattern and template exclude list | `^[A-Z][A-Z0-9]+-\d+` ; `POM-0 Sample Epic` | Page classification                                                 |
| D8  | Incremental sync frequency                   | 15 min / hourly / nightly                   | Freshness vs API load                                               |

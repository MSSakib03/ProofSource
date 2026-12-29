<div align="center">

<img src="static/favicon.svg" alt="ProofSource logo" width="96" height="96" />

# ProofSource

**Proofreading contests for every Wikisource**

[![Live](https://img.shields.io/badge/live-proofsource.toolforge.org-236798)](https://proofsource.toolforge.org)
![Platform](https://img.shields.io/badge/hosted%20on-Wikimedia%20Toolforge-294584)
![Login](https://img.shields.io/badge/login-MediaWiki%20OAuth%202.0-006699)
![Languages](https://img.shields.io/badge/UI-26%20languages-294584)

</div>

ProofSource finds every page that is proofread on Wikisource during a contest, lets reviewers (juries) accept or reject them, and keeps a live leaderboard. It works on any language edition of Wikisource, and several projects can join one **central contest** with a combined leaderboard.

> 📖 This is the **user guide** ([বাংলা সংস্করণ](README_bn.md)). For the technical design, see [ARCHITECTURE.md](ARCHITECTURE.md); for the security review, [docs/SECURITY_AUDIT.md](docs/SECURITY_AUDIT.md).

<p align="center">
  <img src="docs/screenshots/home.webp" alt="ProofSource home page" width="49%" />
  <img src="docs/screenshots/contest.webp" alt="A contest dashboard" width="49%" />
</p>
<p align="center">
  <img src="docs/screenshots/review-dark.webp" alt="The review panel in dark mode" width="74%" />
  <img src="docs/screenshots/mobile.webp" alt="A contest on a phone" width="23%" />
</p>
<p align="center">
  <img src="docs/screenshots/submit.webp" alt="Manual submission: choosing pages to submit" width="74%" />
</p>

---

## Table of contents

- [Features](#features)
- [Getting started](#getting-started)
- [For participants](#for-participants)
- [Which pages count](#which-pages-count)
- [For reviewers (juries)](#for-reviewers-juries)
- [For contest admins](#for-contest-admins)
- [Central contests](#central-contests)
- [For Wikisource administrators](#for-wikisource-administrators)
- [For tool admins](#for-tool-admins)
- [FAQ](#faq)

---

## Features

| | |
|---|---|
| 🔍 **Automatic tracking** | Pages proofread inside the contest window are detected from the wiki history. |
| ✅ **Review workflow** | Accept or Reject (a rejected page shows as *Needs Fix*), with notes, quick feedback chips and optional bonus points. |
| ⚖️ **Fair review distribution** | Open for all reviewers, or pages split equally among them in book order. |
| 📝 **Three ways to submit** | Automatic, semi-automatic (participants enrol) or manual (participants pick and submit their pages). |
| ↩️ **Nothing silently disappears** | A page set back to *Not proofread* stays on record as *Rejected* with 0 points. |
| 📦 **Bulk review** | Select many pages (Shift+click) and accept or reject them at once. |
| 🌐 **Central contests** | Several wikis under one control panel and a combined leaderboard. |
| 📚 **Flexible books** | Per-book points, excluded pages (`1-5, 12`) and per-book time windows. |
| 💾 **Backups** | Full JSON backup and restore, CSV exports, automatic snapshots and reminders. |
| 📝 **Activity log** | Every admin action is recorded and cannot be edited. |
| 🌙 **Comfortable UI** | ProofSource's Wikisource-blue theme with Wikimedia (Codex) style components, 26 interface languages (English, Bangla and 24 more; Hind Siliguri / Tiro Bangla fonts for Bangla), right-to-left layout for Arabic, Hebrew, Persian and Urdu, light theme with an optional dark mode, mobile friendly, keyboard shortcuts. |
| 🔒 **Private & safe** | No third-party CDNs or trackers; OAuth tokens encrypted at rest; CSRF, CSP and signed backups. |

---

## Getting started

1. Open **https://proofsource.toolforge.org**.
2. Click **MediaWiki Login** (top right) and press **Allow** on Meta-Wiki. The tool never sees your password. If you logged in from the page of a contest or a central contest, you come back to that page, not to the home page.
3. Use the 文A button in the top bar to pick the language (the menu lists English, Bangla, then the rest in alphabetical order). On your first visit the interface follows your browser's language when the tool has it, otherwise it is in English; a language you pick is remembered. The **AA** button opens **Appearance**: theme (light, dark or the same as your device), text size, digits, spacing, and how leaderboards look: the design, the podium, the points race (each row fills with its share of the first place's points), your own rank at the top, the icon key and how many rows are shown first. Phones and computers are set separately: pick the device at the top of the panel. Your choices are kept in your browser; *Back to defaults* clears them. On computers the moon button switches the theme directly. **Logout** is in the menu under your name.

All dates and times are shown in **UTC**. The browser tab shows the name of the contest that is open.

On the home page, contests are grouped into **Active, Upcoming, Ended and Pending Approval**, with **All** beside them. Use the search box (it finds a contest by its name or by its project) and the **All languages / projects** filter to find yours; when nothing matches on the open tab, a button leads to the matches under **All**. Central contests appear as a folder: expanded while running, folded otherwise. Click the arrow to toggle. On computers, **How it works** opens this guide (the Bangla guide when the interface is in Bangla).

---

## For participants

### Taking part
1. Open the contest from the home page, or use the direct link from the organizers (for example `/contest/bn/wcnov26`). If the link is wrong or the contest was removed, the tool says so and shows the home page.
2. The **Index Books** tab lists the books in the contest, their points per page and any book-specific time window.
3. Click **Proofread Any Page** (you need to be logged in) to open a random unproofread page on Wikisource. You can pick a book first. The page is reserved for you for 20 minutes.
4. Proofread it on Wikisource as usual and save it as **Proofread**. The tool picks it up automatically. Press **Sync** (↻) to refresh immediately.

Under the reviewers, the contest page lists the **Contest admins**; each name opens that person's talk page on the wiki, so you know whom to ask.

### How your pages enter the contest
The organizers choose one of three submission modes; the contest page shows which one is used.

| Mode | What you do |
|---|---|
| **Automatic submission** | Nothing. Every page of yours that meets the rules is listed automatically. |
| **Semi-automatic (enrol)** | Press **Enrol** once (next to *My Pages*). From then on your qualifying pages are listed automatically — including the ones you proofread in this contest before enrolling. Pages of people who did not enrol are not listed. |
| **Manual submission** | Press **Submit pages**. A list of your qualifying pages that are not submitted yet appears; tick the ones you want (or **Select all**) and press **Submit n page(s)**. Use **Check the wiki again** if a page you just proofread is missing. Submitting starts when the contest starts and stays open until 24 hours after it ends; after the end the contest page shows until when. |

### My Pages
**My Pages** opens your own page (`…/me`) with:
- your rank, proofread, accepted and pending counts and total points; *Needs Fix* appears when you have such pages
- a breakdown by book, the book with the most pages first; the first five are shown and **Show more** opens the rest
- every page with its status and the reviewer's note, with the reviewer's name before it; a page that is waiting for review again shows no earlier verdict (on phones: page names are shortened, status and points share one line, and the note appears only when there is one)
- under a page that was put aside, the reason (for example *Status set back on the wiki* or *Outside the contest dates*); under your own *Needs Fix* pages, an **Edit on Wiki** link
- a **Sync Now** button when the list is empty

Click any name on the leaderboard to see that participant's pages in the same way.

### When a page "Needs Fix"
Pages a reviewer sends back appear at the top of the contest page under **Pages Requiring Your Revision**, with the note. The first three are listed; **Show more** opens the rest. Click **Edit on Wiki**, fix the page and save it as *Proofread* again: after the next sync it goes back to the reviewers.

---

## Which pages count

A page counts for you when **both** of these are true:

- ✅ It is below *Proofread* when the contest (or the book's own window) starts, and reaches *Proofread* inside the window. A page that was proofread earlier but set back below *Proofread* **before** the contest counts as open again.
- ✅ **You worked on the text yourself.** You can set *Proofread* in the first edit that creates the page, in the same edit as your corrections, or after several edits of your own. Any change to the text counts, even one that leaves the size unchanged. On a page that was reopened before the contest, the text changes must be made inside the contest.

A page does **not** count when:

- ❌ Someone only changes the status on text written by others.
- ❌ The page is still proofread or validated when the contest starts.
- ❌ A validated page is moved back to proofread. The credit stays with whoever proofread it.
- ❌ The page is later reverted to *Not proofread*.
- ❌ It is an excluded page (e.g. table of contents), or by an excluded user or a bot.

**Proofread again after it was reopened.** If a proofread page is set back below *Proofread* during the contest and someone proofreads it again (still inside the contest, with their own text changes after the reopening), the page moves to that last proofreader. The page shows who had it before and who reopened it:

- *Proofread again* — it was reopened by its own proofreader or by a reviewer/admin of this contest.
- *Taken over* (highlighted for reviewers) — it was reopened by anyone else. With review on, the page goes back to the review queue; the move is also written to the activity log.
- *Back to this proofreader* — after an outside reopening the next person only flipped the status on the same text, so the page stays with the person whose text it is.

If a reviewer or the proofreader reopened it and the next person only flips the status, nobody gets the page.

**Reopening a page and proofreading it again yourself** — before or during the contest, reviewers and admins included — never earns it by itself:
- If someone else proofread the page during the contest and you reopen it and proofread it again inside the contest, the page is **held** in the **Awaiting decision** tab. A contest admin or reviewer (not one of the two people involved) decides who earns it: the earlier proofreader, the one who reopened it, or nobody. Until then it earns no points. The decision can be changed later and stays as long as the page history does not change the case; with review on, the page then goes through review as usual. Every hold and decision is written to the activity log.
- If it happens only after the contest, the page stays with its earlier proofreader (marked *Kept*).
- For a page proofread before the contest, nobody earns it.

**After the contest has ended.** If someone sets a page back to *Not proofread* and it is marked *Proofread* again without new text, or by its own proofreader, the page stays with the person who earned it in the contest. If somebody else proofreads it again with new text after the end, nobody earns it.

A revision without a quality tag (broken page markup) does not change the page's status.

**Rejected pages.** Once a page is in the contest it is never silently removed. If it later stops qualifying — for example someone sets it back to *Not proofread* on the wiki — it stays on record as **Rejected** with **0 points** (in contests with review it is called **Rejected automatically**, so it is not mistaken for a reviewer's rejection), it is not sent for review, and the change is written to the activity log. You can see these pages in their own tab, on the leaderboard and on everyone's page list. If the page is proofread again, it returns to the review queue automatically.

**Points:** in contests *with review*, points are added when a page is **accepted**. In contests *without review*, every eligible page counts directly. Validation earns points only if the contest gives validation points. Validation points are automatic: validated pages are never listed for review, and validating a page that was proofread *before* the contest still counts (the first Proofread → Validated change must happen inside the contest, by someone other than the proofreader). Example: 3 points per proofread and 1 per validation, 5 proofread + 3 validated = 18 points. After the contest has ended, the contest page says that the results are not final yet as long as pages are still waiting for review.

**Leaderboard columns:** *with review* — Proofread, Accepted, Pending, Needs Fix, Points; *without review* — Proofread, Points (no Accepted column, every eligible page is auto-accepted). A **Validated** column is added whenever validation earns points (and **Rejected** — **Rejected automatically** in contests with review — when a page stopped qualifying). In contests with review the CSV and wikitable exports show the bonus as well; the wikitable leaves out Pending, Needs Fix and Rejected. Automatically rejected pages are in neither.

---

## For reviewers (juries)

If you are a reviewer, the contest page shows a **Review (n)** button. The number is the number of pages the panel opens with: the pages waiting for review, never your own; in *Equal share*, the pages waiting in your own share (also for an admin who is one of the reviewers).

### The review panel
- **Filters:** beside the two tabs: book, participant and status (pending / accepted / needs fix / all).
- **Page chips:** all pages in the filter are listed at the top; click one to open it.
- **Views:** **Rendered View**, **Wikitext** and **Diff (1st vs Latest)** (the first revision against the latest). **Wikitext** is for reading: its fields are greyed, and **Edit on Wiki** opens the page for editing on the wiki. Only in a contest that validates directly on Wikisource is this tab the **Wikitext Editor**; what you change there is saved on Wikisource when you accept the page. The scanned page is on the right, with zoom; on tablets held upright and phones it is a tab. On computers and tablets the text and the scan fill the screen, with the decision buttons always in sight.
- **Quick Feedback:** one-click notes such as "Spelling errors", or write your own. When a page comes back after a fix, the note it got last time is shown above the page; it is not filled in again.
- **Bonus:** if the contest allows it, add bonus points when accepting.
- **Decisions:** Accept or Reject; the participant sees a rejected page as *Needs Fix*. **Skip** (Alt+N) moves on without deciding. The next page loads immediately. The ready-made notes are in the language of the contest's wiki, whatever language you use the tool in.
- **Reviewed by me:** the second tab lists your own decisions, *Accepted* and *Rejected*, with book and participant filters. The re-review button (↻ on phones) opens the page again with the earlier note above it; after deciding you are back in the list. **Select pages** there gives several of them the other verdict at once, even when bulk review is off.

If the contest uses **"Validate directly on Wikisource"**, accepting also sets the page to *Validated* on Wikisource under your name. With **"Immediately revert"**, rejecting sets it back to *Not proofread*.

### Keyboard shortcuts
They work with any keyboard layout, including Bangla/Avro, and never fire while you are typing a note.

| Shortcut | Action |
|---|---|
| <kbd>Alt</kbd> + <kbd>A</kbd> | Accept (and next) |
| <kbd>Alt</kbd> + <kbd>R</kbd> | Reject |
| <kbd>Alt</kbd> + <kbd>N</kbd> | Next Page |

### Rules
- **You can never review your own pages.** They do not appear in your queue.
- In **Equal share** mode you only see the pages assigned to you; the number on the **Review** tab is what is left of your share.
- An open page is locked to you for 10 minutes so two reviewers don't work on it at once.

### Bulk review
If the admin has enabled it, the panel shows **Select pages**:
1. Filter as needed (for example by book or by participant).
2. Click **Select pages**, then click page chips. <kbd>Shift</kbd>+click selects a range, and **Select shown** selects every visible chip.
3. Click **Accept selected** or **Reject selected**, then confirm.
4. A summary shows done, skipped (own) and failed pages. A failure never undoes the pages that succeeded.

Contest admins also get **Select all in filter**, for example to accept every page of one participant.

---

## For contest admins

### Creating a contest
Click **Create Contest** on the home page and fill in:

| Field | Notes |
|---|---|
| Name, project, description | The project list holds every Wikisource and updates itself when a new one is created. Open it and scroll, or type a language code (`bn`, `as`) or a name and press Enter. For a wiki that is not listed yet choose **Other Wikisource (not in the list)…** and type only its language code; `.wikisource.org` is already there. The project cannot be changed once pages are recorded. |
| Link slug | e.g. `wcnov26` → `/contest/bn/wcnov26`. Leave empty for a random one. |
| Start / end (UTC) | |
| Points | Default points per page; validation points (0 = validation is not counted or shown); max bonus. |
| Admins, reviewers | Comma-separated Wikimedia usernames. |
| Excluded users | Bots are excluded automatically. |
| Review | *With Review*, or *Without Review* (like a Proofread Week). |
| Review distribution | *Open for all* or *Equal share*. |
| Conflicts of interest | Whose pages a reviewer never gets, for example a relative's; another reviewer gets them. Holds both ways, in both distributions and for admins too. Only admins see the list. |
| Review mode | Accept/reject in the tool only, or validate directly on Wikisource. |
| Submission | *Automatic*, *Semi-automatic (enrol)* or *Manual submission* (see [How your pages enter the contest](#how-your-pages-enter-the-contest)). Switching to automatic lists every page that is waiting; switching to semi-automatic lists the waiting pages of enrolled participants. |
| Rejected pages | Revert in one batch after the contest, or immediately. |
| Announcements | English and Bangla. |
| Books (the **Books** tab) | Start typing an index name and pick a suggestion, or type the full name and press Enter; a pasted list (one book per line) is added in one go. Each book is checked on the wiki and shown with its page count before it is added. Points per page and an own start/end can be set for all the listed books at once. |

Press **Save Configuration**: a short summary of the settings appears. Check it and press **Confirm & save** (or go back to editing). The same summary appears when you save changes later.

If you are an administrator of that Wikisource, the contest is active immediately. Otherwise it waits until a local administrator or the tool admin approves it.

If the contest is rejected, its page says so to its organisers: only its admins and those who can approve it still see it (under **All** on the home page), and a tool admin or a Wikisource administrator can still approve it later. Until a contest is approved, its page has no **Sync** and no **Review** button. A contest without books says so on its page, and its admins get an **Add Book** button there, which opens the **Books** tab.

### Configuration (⚙)
- **New contest:** the tabs are walked through with **Next**; only the last tab (**Books**) has **Save Configuration**.
- **Existing contest:** edits made on one tab are kept when you switch tabs or save a book; a dot marks tabs with unsaved edits, and the confirmation lists only what changed.
- **Required fields** are marked with a red `*`: contest name, Wikisource project, start and end time (central: also at least one project).
- **Once the contest has started** its link slug and Wikisource project are fixed. The start time can still be moved after confirming a warning, because it changes which pages count. The end time can move too, earlier or later, also into the past or after the contest has ended. Pages and points then follow the new dates at the next sync: pages proofread after a new, earlier end stop counting and are listed as *Rejected — outside the contest dates*; when the end moves later again, they come back with the review they had. Extending an ended contest counts the pages proofread since. Risky changes to a running contest (points, excluded users, review mode, submission mode) show a ⚠ explanation in the confirmation. When the submission mode stops being automatic, the admin chooses whether the pages still waiting for review stay in the contest or are taken out until their proofreaders enrol or submit them; reviewed pages always stay. A book's own dates must stay inside the contest's dates (if the contest end moves before a book's own end, the contest end applies).
- **Excluded by mistake:** when a user, or pages of a book, are excluded and then included again, the pages return at the next sync with the reviewers' decisions, bonus and notes, as they do after a date change. Only a page that was set back on the wiki in the meantime is reviewed again.
- Every setting can be changed later, and each change is recorded in the **Activity Log**.
- The configuration page has tabs: **General**, **Rules & points**, **Review**, **Books**, **Close** and **Backup**. The first three are saved together with **Save Configuration**.
- **Books:** every book is one row; **Edit** opens it to set custom points, excluded pages and a book-specific time window, then press **Save book**. Books are saved one at a time, not with **Save Configuration**.
  - Excluded pages: `1-5, 12` excludes pages 1 to 5 and page 12. Invalid input is rejected with a message.
  - An empty book window means the contest window applies. A book window must lie inside the contest dates.
- **Removing a book:** *Retain Proofread Pages & Points* stops tracking but keeps earned points; *Delete Book & Deduct Points* removes its pages and points. The rules of the contest still apply to the kept pages: if you later exclude a user or a page of that book, or move the dates, the pages concerned stop counting, and they count again when you take the change back.
- **Changing the slug** keeps old links working; they redirect to the new one.
- **Notice Board:** shown on the dashboard when filled in, completely hidden when empty. Supports `[[Page|text]]`, `[https://link text]` and `'''bold'''`.

### Equal share reviewing
With **Equal share**, pending pages are divided equally among reviewers, keeping consecutive pages of the same book together.
- Turned on **before** the contest, new pages are shared out as they arrive.
- Turned on **midway**, pages already reviewed count toward each reviewer's share. Example: 1000 pages and 5 reviewers means 200 each, so a reviewer who already did 20 gets 180 more.
- Changing the reviewer list or the conflicts of interest re-balances the pages.
- Nobody ever gets their own pages.
- Each reviewer's **Review (n)** button counts the pages waiting in their own share, and **Reviewer Statistics** gets a **Pending** column: the pages waiting with each reviewer.
- As an admin, switch between **Mine / All** in the review panel.

### Results & statistics
- **Generate WikiTable Result Code:** the leaderboard and reviewer statistics as wiki tables, ready to paste on-wiki; the **Copy** button next to it copies the code.
- **Download Leaderboard CSV**
- A daily proofreading chart.
- **Set pages needing a fix to Not Proofread:** with the batch rule, set the pages the reviewers rejected (and nobody has edited since) back to *Not proofread* after the contest (one click works through all of them).

### Messages to participants
On a participant's page, reviewers and admins see **Message about pages** when that person has pages that *need a fix* or were *not accepted*. A message is prefilled (with the reviewer's reasons), freely editable wikitext, and is posted on the participant's talk page on the wiki with your account. A page already mentioned is not offered again until it gets a new decision.

### Closing a contest
In **⚙ Configuration → Close**, a contest admin or a tool admin can **close** a contest once its results are final. A closed contest no longer reads Wikisource, accepts no reviews, submissions, enrolments, book changes or backup restores, and its result-changing settings (dates, points, reviewers, books…) are locked; title, description, link, announcements and admins stay editable. The contest page shows *Closed — results are final*; it has no **Review** button any more and no longer asks participants for corrections (no **Pages Requiring Your Revision**, no edit links). It can be **reopened** at any time from the same tab; reopening catches up with the wiki. Both actions are written to the activity log. Only an approved contest can be closed, and a closed contest has to be reopened before it can be approved. `manage.py rescan` skips closed contests.

### Deleting a contest (tool admin)
Deleting moves a contest to the **Trash** (visible to tool admins only). It is restorable for 7 days, after which it is removed for good; the trash can also be emptied at any time.

### Activity log
Visible to admins only. It records who changed what and when, with old and new values: configuration, books, points, review decisions, bulk reviews, backups and more. Nobody can edit or delete it.

### Backup & restore
In the **Backup** tab of the configuration page:
- **Download full backup (JSON):** the complete contest, restorable. A copy is also kept on the server.
- **Download all pages (CSV):** for spreadsheets.
- **Restore:** choose a JSON backup. It is verified first, then press **Restore this backup**. A safety copy of the current data is saved automatically. Only an intact backup of this same contest is accepted. Every backup is signed by the server; backups made elsewhere (or old, unsigned ones) can only be restored by the tool admin. The contest's name, settings, admins and reviewers go back to those in the file too (the confirmation says so). A restore never changes the contest's approval, creator, wiki or link.
- **Reminders:** you are reminded on the dashboard if no backup was taken for 7 days.

### Deleting a contest
Admins cannot delete a contest themselves. In the **Danger zone** of the configuration page (its **Backup** tab), click **Request deletion**; a dialog asks for the reason, which the tool admin will see. The tool admin reviews the request and deletes the contest, saving a full backup on the server first. **Cancel request** withdraws it at any time before that.

---

## Central contests

Use a central contest when several Wikisource projects run one event together, for example an "Indic Wikisource Contest". The central contest is a **control panel**: it sets the shared rules, and each project configures its own part.

### For organizers
1. Click **New Central Contest** on the home page.
2. Enter the name, slug, description, event page link, start/end (UTC), points per page, validation points and the central admins.
3. Under **Rules for all projects**, choose **Allowed / Not allowed / Project decides** for:
   - custom points per book
   - bonus points
   - jury review
   - page submission (*Automatic / Semi-automatic / Manual / Project decides*)
4. Under **Included projects**, add each project and its project admins.
5. Save. One contest is created for each project, and they appear as a tree under the central contest on the home page.

Created by the tool admin or by an administrator of any included Wikisource, the central contest is active immediately. Otherwise it waits for their approval.

### For project admins
- Open your project from the central contest page or from the home-page tree.
- In **Configuration**, add Index books, reviewers, announcements, excluded pages and so on, just like a normal contest.
- Dates, points per page, validation points and the centrally fixed rules are locked (greyed out). Rules marked *Project decides* are yours to choose.

### The central contest page
- **Global Leaderboard:** points from all projects combined. The same username on different wikis counts as one person, with a per-project breakdown.
- **Included projects:** each project's admins, books, participants and points.
- **Results & Statistics:** a combined WikiTable result generator (with a copy button), a daily chart and a project comparison.

---

## For Wikisource administrators

If you are an administrator (sysop) of a Wikisource:
- Contests you create on your wiki are active immediately.
- Contests created by others on your wiki show **Approve & Activate** and **Reject** at the top. **Reject** asks you to confirm; a rejected contest can still be approved later, from its own page, by anyone who may approve it.
- You can also approve central contests that include your wiki. A central contest that has a closed project cannot be rejected.

The **Pending Approval** tab on the home page lists everything waiting.

---

## For tool admins

Tool admins can approve any contest, delete contests when their admins ask for it and manage the list of tool admins. Open **Tool settings** in the top menu to see the list:
- **Permanent** tool admins come from the server configuration (`PROOFSOURCE_SUPER_ADMINS`; by default *MS Sakib*) and cannot be removed from the page.
- Any tool admin can **add** another tool admin by Wikimedia username, or **remove** one that was added there. Every change is recorded.

**Leaderboard design.** Tool admins choose how leaderboards look, separately for phones and for computers:
- For the whole tool: **Tool settings → Default appearance**. The other defaults (theme, text size, podium, rank…) are there too, and so is the list **Designs open to everyone**: visitors can pick one of those for themselves. With none ticked, everyone sees the default.
- For one contest: **Configuration → Appearance** (only tool admins see this tab). *Default* there means the contest follows the tool-wide choice.

The designs are *Classic* (the default on computers), *Progress bar*, *Icons*, *Compact* (tap a row for its counts), *Small table* (the default on phones), *Podium* and *Points race*. A central contest's combined leaderboard follows the tool's choice. The podium, *Your rank* and the points race can be used with any of them. A visitor's own choice comes first, then the contest's design, then the tool's.

---

## Translating the interface
Every text of the interface is in `translations/<code>.json`: `en.json` is the reference, `bn.json` the Bangla one, and one file for each other language. To fix a wording, edit the JSON file; to add a language, copy `en.json` to `<code>.json`, translate it, and add the language to `_LANGS` in `i18n_tools.py` (code, its own name, English name, text direction). A visitor's page carries English plus their own language; the others are fetched when picked. Keep placeholders such as `{n}` unchanged. Check your work with `python3 manage.py check-i18n` (same keys in every language, same placeholders, nothing missing).

## FAQ

<details>
<summary><b>My proofread page is not on the leaderboard. Why?</b></summary>

Press **Sync** (↻) first. Then check:
- Is the page in one of the contest books?
- Was it proofread for the first time inside the contest or book window?
- Did you work on the text yourself?
- Is it in the excluded pages?

See [Which pages count](#which-pages-count).
</details>

<details>
<summary><b>I renamed my account during the contest. What happens to my pages?</b></summary>

Nothing is lost. ProofSource reads each wiki's rename log, so within a few minutes everything recorded under your old name moves to the new one: proofread and validated pages, review decisions, points, your enrolment or submitted pages, and your place in the reviewer and admin lists. The leaderboard shows one row, under the new name, and a link with the old name opens the new one. Reviews already made are kept. The contest's activity log records the rename.
</details>

<details>
<summary><b>Why don't I see my own pages in the review panel?</b></summary>

Reviewers can never review their own pages, so they are hidden from your queue.
</details>

<details>
<summary><b>Why do I see only some of the pages?</b></summary>

The contest probably uses *Equal share*, so you see only the pages assigned to you.
</details>

<details>
<summary><b>Login does not work.</b></summary>

A failed or cancelled login shows a small page with a **Back to ProofSource** link (a wrong address and a server error show the same kind of page). Go back, reload the page (<kbd>Ctrl</kbd>+<kbd>F5</kbd>) and click **MediaWiki Login** again. If it still fails, contact the tool maintainer.
</details>

<details>
<summary><b>Does it work on mobile?</b></summary>

Yes. The whole tool works on phones, tablets and desktops. On phones the tables (leaderboards, reviewer statistics, activity log, results, a participant's pages) turn into cards instead of scrolling sideways. The person who runs the tool can bring back the old scrolling leaderboard on phones with the setting `PROOFSOURCE_PHONE_LEADERBOARD=table`.
</details>

---

<div align="center">
<sub>Made for the Wikisource community · Hosted on Wikimedia Toolforge</sub>
</div>

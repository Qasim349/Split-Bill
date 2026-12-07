# SharedFund

A shared-expense portal for a small group (flatmates, family, office kitchen) where **one person holds the cash** and everyone else tops it up. Every spend is recorded with *what*, *why*, *who paid* and *who shared it*; balances update automatically; non-admins submit entries that the **admin approves**.

Python / Flask, deployable on Vercel, data in Postgres.

## How the money works

Each member has a **balance**: what they have "in the pot".

| Event | Effect on balance |
|---|---|
| Contribution (you give cash to the admin) | **+** amount |
| Expense **paid from the common fund** | each person who shared it: **−** their share |
| Expense **paid from someone's own pocket** | payer: **+** full amount, then everyone who shared it (payer included, if they shared) **−** their share |
| Payout / refund (admin hands cash back) | **−** amount |

Positive = in credit. Negative = used more than they put in (shown in red, with the amount to top up).
The total of all balances always equals the cash the fund holder should have; the dashboard checks this for you.

**Who shares an expense** is chosen per entry. Three split modes: *Equal* (default), *By shares* (e.g. 2:1:1), *Exact amounts*. Splits are done in whole paisa/cents with the leftover paisa handed out fairly, so the parts always add up exactly.

Your examples:
* *Admin lacked cash, Ali paid, only Ali and Sara used it:* Ali adds the entry (paid by Ali, shared by Ali + Sara). It stays **pending**. When the admin approves: Sara −half, Ali +half (he's owed the other half).
* *Admin pays from the fund for all 4:* each balance drops by a quarter.
* *Admin pays from his own pocket:* choose "Admin paid from their own pocket" so he gets the extra credit.

## Roles and approval

* **Admin**: entries are approved immediately. Approves/rejects member entries (a reason is required to reject), edits or voids anything, manages accounts, records payouts.
* **Member**: can add expenses and contributions (always *pending* until approved), edit their own pending/rejected entries (editing sends it back for approval), see everything.
* Pending entries **never change balances** until approved.
* Nothing is ever deleted: wrong entries are **voided** and stay in the history.
* **Audit trail**: every create / edit (old → new values) / approve / reject / void, and account changes, with who and when. Shown on each entry and on the Activity page.

## Extra features beyond the brief

* Month-by-month **report** with opening balance → closing balance per member, spending by category, CSV export and print view.
* **Statement** per member: every line with the running balance.
* Live **split preview** while filling the form, and a "use as template" button for repeating bills (rent, internet...).
* Entries list with filters (month, type, status, person, category, search) and CSV export.
* Receipt/proof **link** on entries, invite-code sign-up, password change, temporary-password reset, account lockout after 5 wrong passwords, deactivating members without losing their history.

## Run locally

```bash
python -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -r requirements.txt
flask --app app run --debug
```
Open http://127.0.0.1:5000 . The first visit asks you to create the group and the admin account. Locally it uses a SQLite file in `./data/`.

Run the tests: `pip install pytest && pytest`

## Deploy on Vercel (GitHub → live)

1. **Push to GitHub**: create an empty repository, then
   ```bash
   git remote add origin https://github.com/<you>/<repo>.git
   git push -u origin main
   ```
2. **Import it in Vercel**: *Add New → Project → pick the repo*. Vercel detects Flask from `app.py`; no build settings needed.
3. **Add a database** (Vercel has no permanent disk, so Postgres is required): in the project open **Storage**, add a Postgres database (e.g. **Neon** from the Marketplace) and connect it to the project. This adds `DATABASE_URL` / `POSTGRES_URL` for you. Supabase or any other Postgres works too: add its connection string as `DATABASE_URL`.
4. **Add a secret**: *Settings → Environment Variables* → `SECRET_KEY` = a long random string (`python -c "import secrets; print(secrets.token_hex(32))"`). Optional: `APP_TZ` (default `Asia/Karachi`).
5. **Redeploy** (Deployments → ⋯ → Redeploy) so the variables take effect.
6. Open your Vercel URL. The first visitor sets up the group and becomes admin, so **do this yourself right away**. Then give your members the invite code from **Admin → Invite code** (or add them yourself).

Tables are created automatically on the first request. Until the database and `SECRET_KEY` are set, the site shows a "setup needed" page instead of running without storage.

## Project layout

```
app.py          routes, auth, approval flow, audit log
logic.py        money parsing, splitting, balances (pure, unit-tested)
db.py           SQLite (local) / Postgres (Vercel) layer + schema
templates/      HTML pages           public/   CSS + JS (served by the Vercel CDN)
tests/          pytest suite         vercel.json, requirements.txt, .python-version
```

## Good next steps

* Email/WhatsApp notification when something needs approval or a balance goes negative.
* Recurring entries (rent, internet) created by a Vercel Cron job each month.
* Per-category monthly budgets with warnings, receipt photo upload (needs file storage such as Vercel Blob).
* Direct member-to-member settlement entries, and a "close the month" lock that freezes old months.

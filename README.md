# Kalshi paper monitor: Android-only setup (GitHub Actions, free)

**What it does:** about every 5 minutes, on GitHub's free servers, it finds the current BTC and ETH 15-minute Kalshi markets, reads their public prices and order books, works out expected value after that market's own fee, saves everything to CSV files, records hypothetical ("paper") entries, settles them later from Kalshi's published results, and opens a GitHub Issue when a paper signal qualifies.

**What it never does:** place real orders. The code only sends read-only GET requests and has no login, key-signing or trading code. It never invents probabilities: with no EloEdge key and no entries from you, every scan says NO_TRADE.

## Read this first

1. **The repository must be public** (that is what makes GitHub Actions free). Everything in it is visible to anyone: your CSV files, paper results, alerts and logs. Never put a password or API key into any file. Keys go in GitHub Secrets only (Step 8).
2. **GitHub's schedule is best-effort.** 5 minutes is the shortest interval GitHub allows, and runs can start late or be skipped. A 15-minute market gets about 3 looks at best, sometimes fewer.
3. **Useful signals need the EloEdge API key** (Step 8). Without it you only have manual probabilities (Step 9), which go stale within minutes. Treat manual mode as practice.
4. **The Kalshi and EloEdge connections have not been tested live by the author.** Step 7 is where you test them. Do not trust any result until `check-kalshi` shows PASSED.
5. Paper results prove very little until you have hundreds of settled trades. This is not financial advice.

## The files and where each one goes

| File | Where it goes in your repository |
|---|---|
| `kalshi_monitor.py` | Top level (root). Exact name. |
| `requirements.txt` | Top level (root). |
| `model_input.csv` | Top level (root). Header only; you add rows in Step 9. |
| `README.md` | Top level (root). |
| `kalshi.yml` | Must end up at `.github/workflows/kalshi.yml` (Step 5). |
| `data/` folder | Do not create it. The bot creates it and saves results there. |

## Step 1. GitHub account (free, no credit card)

1. In Chrome, open github.com/signup and create an account. Confirm your email.
2. Tap Chrome's menu (three dots) and turn on **Desktop site**. GitHub's repo buttons are easier to find that way. Leave it on for the rest of the setup.

## Step 2. Create the repository

1. Open github.com/new.
2. Repository name: `kalshi-paper-monitor`.
3. Choose **Public**.
4. Leave "Add a README", ".gitignore" and "license" **unticked**.
5. Tap **Create repository**.

## Step 3. Download the files

Download all five files from the Claude chat to your phone's Downloads folder. Check that the names are exactly as in the table above.

## Step 4. Upload them

1. On your new empty repository page, tap **uploading an existing file** (or **Add file**, then **Upload files**).
2. Tap **choose your files**, open Downloads, and select all five files (press and hold one file, then tap the others).
3. Wait for the upload bars to finish, then tap **Commit changes** (commit directly to `main`).

## Step 5. Move `kalshi.yml` into the workflow folder

GitHub only runs workflows from `.github/workflows/`. You can create that folder by renaming the file.

1. In the repository, tap `kalshi.yml`.
2. Tap the **pencil** (Edit) icon.
3. Tap at the very start of the file name box at the top, and type `.github/workflows/` so the name reads `.github/workflows/kalshi.yml`.
4. Tap **Commit changes**, then commit again.
5. Check: Code tab, then `.github`, then `workflows`, then `kalshi.yml`.

*If the rename does not work on your phone:* tap **Add file**, then **Create new file**, type `.github/workflows/kalshi.yml` as the name, paste the contents of `kalshi.yml`, and commit. Then delete the extra `kalshi.yml` in the root.

## Step 6. Turn on Actions and permissions

1. Open the **Actions** tab. If you see a green button saying "I understand my workflows, go ahead and enable them", tap it.
2. Open **Settings**, then **Actions**, then **General**. Under **Workflow permissions** choose **Read and write permissions** and tap **Save**. The bot needs this to save the CSV files.

## Step 7. Run the tests (in this order)

**How to run one:** Actions tab, tap **Kalshi paper monitor** in the workflow list, tap **Run workflow** (right side), pick a mode, tap the green **Run workflow** button. Wait about a minute, refresh, and tap the newest run. The **Run workflow** button only appears once the file is at the exact path from Step 5.

1. **`selftest`**: checks the program's logic with pretend data. It does not touch the internet. A green tick, and "SELFTEST PASSED" in the "Offline self-test" step, means the logic works.
2. **`check-kalshi`**: the first real test. Open the run and read the **Summary** (or expand the "Live Kalshi check" step).
   - **PASSED** means GitHub's servers can read Kalshi's public data. It shows the market ticker, strike, closing time, fee type and order-book depth.
   - **FAILED** shows the exact error. For example, "HTTP 403" would mean Kalshi blocks GitHub's servers, and this setup cannot work from GitHub. Send me the exact message.
   - "no open market right now" can happen briefly between windows. Run it again after a minute.
3. **`check-eloedge`**: only after Step 8. It prints counts only, never your key.

You do not need to run `scan` by hand: the schedule starts on its own once Actions is enabled, though the first scheduled run can take a while to appear. To start right away, run **scan** from the same menu.

## Step 8 (optional). EloEdge API key for automatic probabilities

EloEdge documents a direct JSON API with a personal key (it starts with `ek_`). Their pages say keys come with Plus, Pro or Lifetime plans, and they have described a free trial, but trial terms may require a card. Check EloEdge's current terms yourself. If you cannot or do not want to get a key, skip to Step 9.

1. Sign in to EloEdge in Chrome, open your account page, and create an API key.
2. In your GitHub repository: **Settings**, then **Secrets and variables**, then **Actions**, then **New repository secret**.
3. Name: `ELOEDGE_API_KEY` (exactly). Secret: paste the key. Tap **Add secret**.
4. Run **check-eloedge** (Step 7). **PASSED** means the key works and the data was read.
   - `401` means the key is wrong or missing. `402` means your plan does not include the API. `429` means too many requests.

Never paste the key into a file, an Issue, or the chat. When this secret is set, each scan makes one EloEdge request and uses only values less than 10 seconds old.

## Step 9 (only without an API key). Manual probabilities

Open `model_input.csv`, tap the pencil, and add one line under the header for a market you want to test:

`<market ticker>,<probability 0 to 1>,<strike>,<time in UTC>`

- **Market ticker:** the exact ticker of the current Kalshi 15-minute market. The "Market" column in `data/summary.md` shows the one the bot is watching.
- **Probability:** the model's chance that YES wins, taken from EloEdge or from Claude. Never a guess.
- **Strike:** optional but recommended. If blank, the strike check is skipped and the entry is marked `manual_nostrike`.
- **Time in UTC:** when you got the number, written like `2026-12-09T15:02:00Z`.

Rules: a row only works for that one 15-minute window, and it is ignored if it is more than 5 minutes old (default). Manual entries always get confidence LOW. In practice you will rarely get a row in before it expires, so use this to practise, not to trade.

## Step 10. See your results

Open your repository and tap the **data** folder (it appears after the first scan). Tap any CSV to see it as a table.

- `summary.md`: the latest scan, discovery status, EloEdge status, and your paper record.
- `scan_log-YYYY-MM.csv`: every scan with prices, order-book top, fees, model probability and decision.
- `paper_trades.csv`: each hypothetical entry and, once settled, win or loss and profit after fees.
- `results.csv`: Kalshi's published results for markets the bot scanned.

The same summary appears on each run's **Summary** tab under **Actions**. **Alerts** appear as Issues under the **Issues** tab, one per new paper entry. Installing the free GitHub mobile app and turning on notifications may push them to your phone.

## What the settings mean (defaults)

Change them by editing the `python kalshi_monitor.py --mode scan` line in the workflow, for example `--mode scan --min-edge 0.05`.

| Setting | Default | Meaning |
|---|---|---|
| `--contracts` | 1 | Paper position size |
| `--min-edge` | 0.04 | Minimum edge per contract after fees and haircut |
| `--haircut` | 0.03 | Subtracted from the model's win probability for model error |
| `--slippage` | 0.01 | Paper fills are this much worse than the visible price |
| `--max-spread` | 0.04 | Skip if the bid-ask gap is wider |
| `--min-secs` | 120 | Skip if less time remains |
| `--max-api-age` / `--max-manual-age` | 10 / 300 | Oldest model value accepted, in seconds |

Request volume is small: a scan makes about 9 to 30 public Kalshi requests and at most one EloEdge request, about 288 EloEdge calls per day.

## Pause, stop or delete

- **Pause:** Actions tab, tap **Kalshi paper monitor**, open the three-dot menu, tap **Disable workflow**.
- **Delete everything:** Settings, scroll to the bottom, **Delete this repository**.
- GitHub can turn off scheduled workflows in a public repository after about 60 days without activity. This bot's saved CSV commits should count as activity, but if a banner says the schedule was disabled, tap **Enable**.

## Troubleshooting

| Problem | What to do |
|---|---|
| No **Run workflow** button | `kalshi.yml` is not at `.github/workflows/kalshi.yml`. Redo Step 5. |
| Red X on a run | Open it, expand the red step, read the last lines. |
| Runs work but no `data` folder or no new commits | Redo Step 6, part 2 (Read and write permissions). |
| Few scheduled runs | Normal for GitHub's schedule. Use **Run workflow**, then **scan**, for extra looks. |
| Every scan says "no model probability" | Expected until you add the EloEdge secret (Step 8) or a manual row (Step 9). |
| Scan says "DATA UNAVAILABLE" | Kalshi was unreachable or blocked. Run `check-kalshi` and read the error. |

## Safety recap

The code contains no order, portfolio or login logic, and the self-test fails if such code is ever added. It only reads public Kalshi data and, with your secret, EloEdge's model values. All trades are hypothetical.

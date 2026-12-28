# rowcall

Make one API call per row of a CSV file, safely.

You have a spreadsheet of records and an API that only takes them one at a
time. rowcall fills in a request template for each row, checks every row
before anything is sent, asks before sending, and writes a results file you
can open in a spreadsheet.

![rowcall catching bad rows in a dry run, then sending four requests](docs/demo.gif)

## Install

Needs Python 3.10 or newer. From a copy of this repository:

```bash
python -m venv .venv
.venv/Scripts/activate        # macOS/Linux: source .venv/bin/activate
pip install .
```

## Try it

```bash
export DEMO_TOKEN=anything    # PowerShell: $env:DEMO_TOKEN = "anything"
rowcall run examples/jsonplaceholder/posts.csv \
  -t examples/jsonplaceholder/create-post.yaml --dry-run
```

The dry run checks every row and previews the first few requests. Secrets
from environment variables are shown as `****`. Nothing is sent.

Drop `--dry-run` to send for real. JSONPlaceholder is a free fake API, so
nothing is actually saved there. rowcall shows how many requests it is about
to send and where, and waits for you to type `yes` (or pass `--yes`).

## Use it in your browser

```bash
rowcall ui
```

This opens a page where you choose a CSV, pick which columns to send and where
each one goes in the JSON, check the rows, and send them. It follows the same
rules as the command line.

![The rowcall page after a check, with two problem rows](docs/ui.png)

- Add several CSV files to check them together and send them one after another.
  While a file is being sent you can set up the next one and add it to the
  queue. The queue waits for you if you press Stop, or if every request in a
  file fails.
- Paste a curl example from an API's docs into the template box or the URL box,
  and it is turned into a template. Keys in it are replaced with `${NAME}`. A
  bare JSON example becomes the body of the request already there. Then use Map
  columns to choose which of its fields, or parts of its URL, each column fills.
- Save setups by name (the request, duplicates and pace) and switch between
  them. Secrets typed into the page are not saved. Setups are kept in
  `setups.json` in `%APPDATA%\rowcall` on Windows and `~/.config/rowcall`
  elsewhere.
- The fields you map and the template text are two views of the same request.
  Save the template and it works with `rowcall run` too.
- It runs only on your computer. The address has a random key in it, so other
  websites cannot use it.
- Secrets come from environment variables. If one is not set, the page asks
  for it and keeps it in memory until you close rowcall.
- Results files go in the folder you started it from, or `--results-dir`.
- Closing the tab does not stop a run. Use Stop on the page, or Ctrl+C in the
  terminal. A request already in progress is allowed to finish.
- `--port` picks a port, and `--no-browser` only prints the address.

## Several files

```bash
rowcall run monday.csv tuesday.csv -t call.yaml
```

Every file is checked before anything is sent, and you confirm once. The files
are sent in order, each with its own results file. If every request in a file
fails, the rest are not started. Duplicates are looked for within each file
unless you add `--across-files` (see [Duplicates](#duplicates)).

## Safety

- **Every row is checked first.** If any row has a problem (for example an
  empty value), nothing is sent until you fix it, or pass `--skip-invalid` to
  send only the good rows.
- **Duplicates are pointed out.** If several rows would make exactly the same
  request, the check says so. See [Duplicates](#duplicates) to skip them.
- **You confirm before anything is sent.**
- **Secrets stay secret.** They come from environment variables, are masked in
  previews, and are replaced with `****` if an API echoes them back.
- **Results are written as each row finishes**, so if a run is interrupted you
  still know exactly which rows went through. Existing results files are never
  overwritten.
- **It goes at a polite pace, and slows down when asked.** At most 5 requests
  per second by default, retries included. See [Pace](#pace).
- **It retries only when retrying cannot do something twice.** See below.
- **Ctrl+C stops cleanly.** Every row still ends up in the results file: the
  one in progress is marked `interrupted` (check whether it went through) and
  the rest are marked `not_sent`.

## Pace

Set the fastest pace with `--rate`, in whatever unit the API uses: `--rate 5`
(per second), `--rate 100/min`, or `--rate 1000/hour`. `--rate 0` means no limit.

If the API answers `429 Too Many Requests` (or `503` with a `Retry-After`),
rowcall halves its pace and tries that row again. After 20 good answers in a row
it speeds up a little, staying below the pace that hit the limit and never
going above `--rate`. Pass `--fixed-rate` to turn this off.

On the page you can also change the pace while a run is going.

## Retries

A failed request is retried (up to `--retries`, default 3) only when that is
safe. `429` gets up to 8 retries, so rows do not fail while a limit resets:

| What happened | Retried? | Why |
|---------------|----------|-----|
| Could not reach the server | Always | The request never arrived |
| `429 Too Many Requests` or `503 Unavailable` | Always | The server says it did nothing |
| Timeout, dropped connection, `502`, `504` | Only GET, PUT, DELETE, HEAD, OPTIONS | The server may already have acted. Repeating these is harmless, but repeating a POST or PATCH could create duplicates |
| Any other error (`400`, `401`, `404`, `500`, ...) | Never | Trying again will not change the answer |

rowcall waits as long as the server's `Retry-After` header asks. Otherwise it
waits 1s, 2s, 4s, and so on. If the server asks for a wait longer than
`--max-wait` (default 60 seconds), rowcall gives up on that row and says why.

## Duplicates

`--skip-duplicates` sends only the first of each set of matching rows and marks
the rest as skipped in the results file. You choose what counts as a match:

| Options | Rows match when |
|---------|-----------------|
| `--skip-duplicates` | the finished request is the same, so columns the template does not use make no difference |
| `--skip-duplicates --match-on email` | they have the same `email` |
| `--skip-duplicates --match-on email --match-on region` | they have the same `email` and `region` |

Add `--ignore-case` to any of these to treat `Ann@example.com` and
`ann@example.com` as the same. Rows that are blank in every matched column are
never treated as duplicates, and rows with problems are not compared.

With several files, add `--across-files` to also skip rows that match one
already sent from an earlier file. This is decided as each row comes up, so a
row is only skipped if the earlier request worked or may have worked. Rows that
were never sent, or that the API clearly turned down, are still sent. On the
page, files are compared only if they use the same request and duplicate rules.

## Results file

Every input column, plus:

| Column | Meaning |
|--------|---------|
| `rowcall_line` | line number in the input CSV |
| `rowcall_outcome` | `sent_ok`, `sent_failed`, `skipped`, `interrupted`, or `not_sent` |
| `rowcall_status` | HTTP status code (blank if no response) |
| `rowcall_error` | what went wrong, if anything |
| `rowcall_response` | first 500 characters of the response |
| `rowcall_ms` | how long the last attempt took |
| `rowcall_attempts` | how many times the request was sent |

## Templates

```yaml
method: POST
url: https://api.example.com/users/{{user_id}}
headers:
  Authorization: Bearer ${API_TOKEN}
body:
  email: "{{email}}"
```

- `{{column}}` is filled in from the CSV row. Values in the URL are URL-encoded.
- `{{column | number}}` sends `42` instead of `"42"`, and
  `{{column | true/false}}` sends `true` or `false`. A cell that does not fit is
  reported as a problem.
- `{{column | optional}}` leaves the field out when the cell is empty. It can be
  combined, as in `{{age | number | optional}}`. These work for whole JSON
  values, not inside longer text.
- `${NAME}` is filled in from an environment variable, so secrets never live
  in the template or the CSV.
- For HTTP Basic auth, use an `auth` section instead of an `Authorization`
  header (see below).
- A mapping or list `body` is sent as JSON. A text `body` is sent as-is.
- A row with an empty value for a column the template uses is reported as a
  problem instead of being sent, so `DELETE /users/{{id}}` can never become
  `DELETE /users/`.

### Files without column names

If the first line of the CSV is data, pass `--no-header` (or untick the box on
the page) and use `{{column_1}}`, `{{column_2}}`, and so on.

### Basic auth

Some APIs take the API key as a Basic auth username with an empty password.
rowcall builds the encoded header for you:

```yaml
method: POST
url: https://api.example.com/customers/delete
auth:
  basic:
    username: ${API_KEY}
    password: ""              # optional, empty if left out
body:
  email: "{{email}}"
```

The encoded value can be turned back into the key, so it is hidden everywhere
the key is: in previews, on screen, and in the results file.

## Exit codes

| Code | Meaning |
|------|---------|
| 0 | every row is ready (dry run) or was sent successfully |
| 1 | some rows have problems or failed (duplicates you chose to skip do not count) |
| 2 | the template, CSV, or settings need fixing before anything can run |
| 3 | you answered no at the confirmation prompt |
| 130 | stopped with Ctrl+C |

## Roadmap

1. [x] Templates and dry run
2. [x] Send requests and write a results CSV
3. [x] Rate limiting, retries (honoring `Retry-After`), clean stop on Ctrl+C
4. [x] Demo GIF and a first release (0.1.0)
5. [x] A local page in the browser (`rowcall ui`)

## Later (not in version 1)

- Resume a run from its results file
- OAuth sign-in flows, pagination, GraphQL, scheduling

## Development

```bash
pip install -e ".[dev]"
pytest
```

The tests send real HTTP requests to a small server they start on your own
machine, so they need no network access. To re-record the demo GIF after
changing the output:

```bash
pip install -e ".[demo]"
python scripts/make_demo_gif.py
```

## License

MIT

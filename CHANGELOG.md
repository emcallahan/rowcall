# Changelog

## Unreleased

- `rowcall ui`: check, preview, and send from a page in your browser, served
  only to your own computer
- Basic auth: an `auth` section in the template takes a username and an
  optional password, for APIs that use the API key as the username
- `--skip-duplicates`: send only the first of each set of matching rows. Match
  on the whole request or on chosen columns (`--match-on`), and optionally
  `--ignore-case`. `--across-files` also skips rows already sent from an
  earlier file. The check points out repeated requests either way
- Map CSV columns to JSON fields on the page, including nested fields and lists
- `{{column | number}}`, `{{column | true/false}}` and `{{column | optional}}`
- `--no-header` for files whose first line is data
- Fixed: `{{First Name}}` and other column names with spaces were sent as
  literal text instead of being filled in
- Fixed: `${NAME}` inside a CSV cell was replaced with that environment
  variable. Cells are now always sent as they are
- `--rate` takes units, like `100/min` or `1000/hour`
- Slows down by itself when the API answers that there are too many requests,
  then carefully speeds up again (`--fixed-rate` turns this off). The page can
  change the pace during a run
- `429 Too Many Requests` gets up to 8 retries, so rows do not fail while a
  limit resets
- Queue several files, on the page or with `rowcall run a.csv b.csv`
- Paste a curl or JSON example on the page to turn it into a template, then map
  your columns to its fields
- Save setups by name on the page
- A CSV or template that is not UTF-8 text now gets a clear error instead of a
  crash

## 0.1.0 - 2026-11-16

First release.

- Request templates in YAML: `{{column}}` from the CSV, `${NAME}` from
  environment variables
- Dry run that checks every row and previews requests with secrets masked
- Sending with a confirmation prompt, and a results CSV written as each row
  finishes
- Rows with problems block the run unless `--skip-invalid` is given
- Rate limiting (`--rate`), and retries only where they cannot do something
  twice, honoring `Retry-After`
- Clean stop on Ctrl+C with every row accounted for in the results file

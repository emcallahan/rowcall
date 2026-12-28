# Changelog

## Unreleased

- `rowcall ui`: check, preview, and send from a page in your browser, served
  only to your own computer
- Basic auth: an `auth` section in the template takes a username and an
  optional password, for APIs that use the API key as the username
- `--skip-duplicates`: when several rows make exactly the same request, send
  only the first. The check points out repeats either way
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

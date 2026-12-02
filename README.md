# Vidigami Downloader

An unofficial, privacy-first command-line archive tool for media you are
authorized to access in Vidigami.

It uses Vidigami's current OAuth/OIDC and GraphQL surface—without browser
automation, browser-profile access, or cookie scraping. The API is undocumented
and may change.

## What it selects

Each sync takes the union of:

- every media item found in the configured page IDs, including untagged media;
- every media item tagged with any configured user ID, even outside those pages.

The SQLite state remains canonical rather than baking in that filter. For each
media item it records actual container/page IDs and face-tag ID plus tagged-user
ID pairs, with observation timestamps. Reports derive the current selection from
those IDs, so changing the configured pages or tagged users does not rewrite the
underlying metadata.

Google Photos upload is intentionally out of scope. The archive directory is
ordinary local files that another tool can import.

For optional local, semi-automatic review and person tagging of downloaded
photos, see the suggested companion project [`frrad/photo-person-review`](https://github.com/frrad/photo-person-review).

## Privacy model

The public repository contains code and synthetic examples only. Git ignores:

- `config.toml` and other local configuration;
- credentials, tokens, and local privacy patterns;
- SQLite state, downloaded media, reports, metadata, and logs.

Tokens are stored in the ignored `.env` next to the selected `config.toml`.
Downloads use hashed local filenames, and signed download URLs are neither stored nor printed. Reports
contain opaque IDs, not names, email addresses, or URLs.

Before every commit, run:

```console
python scripts/privacy_check.py
```

For extra local protection, create an ignored `.privacy-patterns` file with one
regular expression per private value or pattern to reject.

## Installation

Python 3.12 or newer is required.

```console
python -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[dev]'
cp config.example.toml config.toml
```

Edit only the ignored `config.toml`. Use opaque Vidigami IDs, not display names.
Specific albums can be watched with `vidigami.album_ids`; use the opaque event
ID from the album URL and omit UI query parameters such as `?page=1`.
The production OAuth client currently uses `client_secret_basic`; if the
provider requires it, put the authorized client secret only in local config.

## Usage

```console
vidigami doctor
vidigami auth login
vidigami auth status
vidigami relationships
vidigami pages
vidigami sync --dry-run
vidigami sync
vidigami status
vidigami report
vidigami verify
vidigami metadata
```

`auth login` uses Vidigami's direct HTTP sign-in flow. It reads optional
`VIDIGAMI_USERNAME` and `VIDIGAMI_PASSWORD` environment variables or the `.env`
file next to the selected `config.toml`, prompting for any missing values.
Without saved credentials, the command does not persist the username or password.
It retains cookies and the OAuth Authorization Code + PKCE state only in memory,
and stops before requesting the registered `https://app.vidigami.com/auth-callback`
redirect. Use `auth login --browser` to try the system-browser loopback flow.
Subsequent scheduled runs use refresh tokens from `.env` when the
provider issues one.

To save credentials for later sign-ins, copy `.env.example` to `.env`, fill in
both values, and run `chmod 600 .env`. This file contains your password in plain
text and is ignored by Git. Environment variables take precedence over `.env`;
passwords are read literally without `${...}` expansion. Login reads only the
two credential variables; the file does not modify the process environment.

When a saved session is missing or its refresh fails, API commands (including
scheduled `sync`) automatically sign in using these credentials and save the new
session in `.env` under `VIDIGAMI_OAUTH_SESSION`. Token writes are atomic,
preserve other variables, and restrict file permissions to the owner. Existing
Keychain sessions are not read or migrated. Automatic login requires both values
and never prompts. If the provider requires an interactive step, run `vidigami auth login`.
Removing the saved session with `auth logout` does not remove saved credentials;
remove them from `.env` and the environment to disable automatic sign-in.
`auth login --browser` ignores the saved username/password.

`sync` prints stage counters and elapsed time to stderr as it discovers sources,
checks metadata, fetches download links, and downloads files. A heartbeat every
10 seconds shows the latest counters even while an API request is waiting.
Download progress includes reused and failed counts. The final JSON summary
remains on stdout, so redirecting it to a file still produces valid JSON.
Progress is also available during `sync --dry-run`.

`sync` first completes page, album, and tagged-user enumeration and reconciles those
source IDs in SQLite. Deep metadata, container, and face-tag hydration is then
limited to new items and prior hydration failures; successfully hydrated old
items are not rehydrated on later runs.

It then checks local files before requesting download links. A completed file
with matching requested quality, path, byte count, modification time and change
time is reused without reading its contents, extracting metadata, or rewriting
its download record. Download links are requested only for missing files.
Progress separates "Checking local files" from actual "Downloading files"; the
summary's completed count includes reused files. Completion, metadata and
verification changes are committed in batches of up to 50 files.

New downloads are checksummed and fsynced to a temporary file before atomic
publication, and never overwrite an existing destination. Before publication,
the checksum and intended path are committed as a pending download so a crash
cannot strand a published file without a trusted baseline. Restarting sync
checks and recovers published pending files, or retries missing ones.
New files are read back and compared with the streamed checksum before their
timestamps are cached. Image metadata is
inspected only for newly downloaded files (or through the explicit metadata
backfill). Existing files with changed attributes, or old database records with
no attribute cache, are hashed once and compared against the saved checksum.
Successful comparison refreshes verification facts while preserving the checksum
baseline and original download completion time.

A checksum mismatch fails the item, preserves its local bytes and the saved
checksum, and makes sync exit nonzero. Files without a recorded checksum are
also preserved for inspection instead of silently adopted. Run `vidigami verify`
to investigate, and preserve suspect files before restoring a trusted copy.
A missing file can be downloaded again, but its contents must match an existing
checksum baseline. Changing the configured quality for a recorded file requires
a separate archive and state database; sync will not silently reuse or replace
the prior quality. Legacy records whose actual fallback quality differs from
the requested quality need inspection because the old schema did not retain
the requested quality.

Attribute checks are a performance shortcut, not full integrity verification:
corruption that leaves those attributes unchanged can go unnoticed by sync.
Use `vidigami verify` periodically and after migrations for a full SHA-256
comparison against saved checksums. Verification includes previously failed
items that retain a checksum baseline, never replaces that baseline, and
refreshes the attribute cache only after a successful comparison. The first
sync after upgrading may need one full comparison pass for old records;
running `verify` first establishes that cache instead.

`pages` lists every page in the configured `space_id` using the GraphQL API.
Its JSON output contains each page's opaque ID and display name, for example
`{"pages":[{"id":"page|example","name":"Example Page"}]}`. Names are
returned only by this explicit listing command and are not stored in
configuration, SQLite state, or reports. The command follows API cursors until
the complete list is returned.

`metadata` is a local-only, idempotent backfill for completed downloads. It
uses the original file bytes to identify MIME type and image dimensions, and
uses EXIF `DateTimeOriginal` (then `DateTimeDigitized`) for `captured_at`.
EXIF timestamps without an offset remain timezone-unknown wall-clock values;
filesystem times and Vidigami `createdAt` are never treated as camera capture
time. Unsupported formats such as HEIC remain safely unfilled until a decoder
is available. The command neither contacts Vidigami nor redownloads files.

## Scheduling on Linux

`vidigami cron` is a single unattended run built for cron: it syncs, then
writes both reports. It takes the `sync.lock` file next to the database so
scheduled runs never overlap, and appends progress, the full JSON results, and
start/end times to `cron-sync.log` in `storage.logs_directory`. New files are
created private (umask 077), and relative `[storage]` paths resolve against
the config file's folder.

It prints only when there is something to report, so cron emails you only
then:

- new files were downloaded (a short summary);
- some downloads failed, or the sync errored (with the last log lines);
- the run was skipped because another sync held the lock.

A run with nothing new prints nothing. Routine runs do not include a full
checksum pass; run `vidigami verify` separately.

For a daily 17:00 run, add an entry to your user's crontab using absolute paths:

```cron
0 17 * * * /absolute/checkout/.venv/bin/vidigami cron --config /absolute/checkout/config.toml
```

Don't wrap it in `flock`: `vidigami cron` takes the lock itself, and an outer
`flock` on the same file would make every run report itself as skipped.

Cron uses the host timezone; confirm it matches the intended local timezone, including daylight saving time.

## Scheduling on macOS

For periodic unattended runs, use the included launchd setup. It installs a
per-user agent that runs daily at 18:15 local time, and once at login after a
shutdown or missed run. Each invocation runs from the repository root and
executes `sync`, `report --format both`, and `verify` in a fail-fast sequence.
The generated plist contains your local repository path and lives outside this
repository:

```console
./scripts/launchd-install.sh
```

Output is written to the ignored `logs/launchd.out.log` and
`logs/launchd.err.log`. To remove the schedule, run:

```console
./scripts/launchd-uninstall.sh
```

The agent reads the saved OAuth session from `.env` in the repository root.
If refresh fails, saved login credentials allow it to sign in again automatically.
The scheduler cannot complete additional interactive steps such as MFA.

## Development and CI

```console
ruff check .
mypy src
python scripts/privacy_check.py
pytest
```

GitHub Actions runs all four checks on pushes and pull requests, using Python
3.12 and strict mypy settings.

## Prior art

[`cytocracy/vidigami`](https://github.com/cytocracy/vidigami) demonstrated a
legacy cookie-and-CDN approach in 2023. This project does not reuse its exposed
cookie pattern or URL construction; it targets the current bearer-authenticated
GraphQL API and asks Vidigami for fresh download URLs.

## Responsible use

Use this only with an account and media you are authorized to access. Keep the
archive private, respect the school's policies and Vidigami's terms, and avoid
aggressive request rates.

## License

MIT. See [`LICENSE`](LICENSE).

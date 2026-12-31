# Architecture

`build-local` is a MonkeyTester build plugin. It is one Python process (standard library only)
that speaks the `monkeytester-build-plugin` contract, version 1 (`BUILD_PLUGIN_API.md`, kept in
the MonkeyTester repo). It reads a repo from Gitea or GitHub, fetches a branch with git, runs the
app repo's own build scripts on the plugin's host, and uploads the apps to the viewer. It can
also open a pull request that adds a recorded test (capability `write_tests`). For setup,
configuration and the endpoint list, see [README.md](README.md). For the threat model, see
[SECURITY.md](SECURITY.md).

## Where it fits

```
 Browser ──► MonkeyTester viewer (:8089)                       Code host
               │  Build & Test page, Devices page              (Gitea or GitHub)
               │                                                   ▲   ▲
               │ HTTP + pairing token (X-Plugin-Token)             │   │ REST API, token
               ▼                                                   │   │ (read; write for tests)
        build-local  (this repo, :8094) ───────────────────────────┘   │
               │   │                                                   │
               │   └── git fetch over http/https/ssh, token per command ┘
               │
               ├── bash .monkeytester/build-<platform>.sh   (in the checkout)
               │
               └── python3 submit.py --no-wait   ──►  viewer  GET /ci/submit.py (script)
                                                       and uploads built apps / build errors
```

- The viewer calls this plugin. This plugin calls the code host and, for uploads, the viewer.
- The code host URL and token live only in the plugin's `config.json`. The viewer never sees them.
- Default port is 8094 (`PLUGIN_PORT`). `GET /health` is the only route without the token.
- The app repo supplies the build scripts. This repo ships examples in `templates/`.

## Components

```
┌─ build_plugin.py ─────────────────────────────────────────────────┐
│  main() ► ThreadingHTTPServer ► Handler ► route()                 │
│     Plugin (health, config, start_build, write_tests)             │
│     plugin_core.py   validation.py   config_store.py   host.py    │
│              │                              │                     │
│              ▼                              ▼                     │
│   sources/__init__.py ──► gitea.py | github.py   (code host)      │
│              │                                                    │
│              ▼                                                    │
│   runner.py  Runner: FIFO queue + one worker thread               │
│     build_steps.py (fetch, upload)  process_group.py (each step)  │
│     build_env.py (child env, timeouts)  state_files.py (JSON)     │
│   docs_page.py: README.md ► HTML for GET /docs                    │
└───────────────────────────────────────────────────────────────────┘
 state dir: config.json  builds.json  checkouts/  out/<build_ref>/
```

| File | Responsibility |
|---|---|
| `build_plugin.py` | Entry point. HTTP routing (`Handler`), pairing-token check, JSON error replies, `Plugin` (health, config, builds, recorded tests), `GET /docs` and `/template`, server start/stop. Re-exports every name of the four helper modules below |
| `plugin_core.py` | Plugin identity (`PLUGIN_NAME`, contract, capabilities, `DEFAULT_KIND`), `PluginError` + `STATUS_FOR_CODE`, `log`, `source_call` |
| `validation.py` | Allowlist regexes and checks for repo, branch, case, request id; `check_write_tests` (the `POST /repos/<o>/<r>/tests` body) |
| `config_store.py` | `ConfigStore` (`config.json`, 0600; `BUILD_LOCAL_IMPORT` bootstrap), `public_config` (never the token), viewer URL check |
| `host.py` | `detect_platforms`, `is_loopback` / `bind_error` (startup bind rules) |
| `runner.py` | Build queue and worker: `Runner` (FIFO queue, `builds.json`, the build sequence, cancel, log reads, pruning of `out/`). Re-exports the names of the four modules below |
| `build_steps.py` | `BuildStepsMixin`: git fetch into the checkout, upload through the viewer's `submit.py` |
| `process_group.py` | `ProcessGroupMixin`: each step in its own process group, output to the logs, timeout/cancel/stop kill; `Cancelled`, `Stopping` |
| `build_env.py` | Child environments (`child_env`, `git_env`: secrets stripped, git transports restricted), per-platform timeout, build error summary |
| `state_files.py` | `write_private_json` (atomic, 0600), `read_json`, `contained` (path containment) |
| `sources/__init__.py` | Shared code-host helpers: `PLATFORMS`, `RECIPES`, `mt-tests` case listing, `DEVICE` header parsing with a blob-sha cache, `forge_urlopen` (redirects never carry the token to another host), `get(kind)` |
| `sources/gitea.py` | Gitea REST client: token check, repo/branches/cases, clone URL and git auth, `write_tests` |
| `sources/github.py` | GitHub REST client (also GitHub Enterprise Server API base): same functions as `gitea.py` |
| `docs_page.py` | Small Markdown to HTML renderer for `GET /docs` (strict CSP, no scripts) |
| `templates/build-android.sh`, `build-ios.sh` | Example build scripts returned by `GET /template?platform=` |
| `packaging/systemd/`, `packaging/launchd/` | Service units for Linux and macOS |
| `flake.nix` | `nix run .` (plugin), `nix run .#tests`, dev shell. Builds from git-tracked files only |
| `tests/` | Unit tests with in-process fake Gitea, fake GitHub and fake viewer (`fake_*.py`, `helpers.py`) |
| `.github/workflows/test.yml` | CI: `python3 -m unittest discover -s tests -v` on pull requests to `master` |

Each source module exposes the same functions (listed in the `sources/__init__.py` docstring).
Adding a code host means adding one module with that interface.

## Data and control flow

### 1. Build a branch (`POST /builds`)

1. `Plugin.start_build` validates `repo`, `branch`, `platforms`, `cases`, `request_id`.
2. It rejects platforms this host cannot build (see `detect_platforms`).
3. It calls `list_cases(..., devices=False)` and rejects the request if the branch lacks a
   needed `.monkeytester/build-<platform>.sh`.
4. `Runner.submit` stores a record in `builds.json` and queues it. The answer is `201` with
   `build_ref` (`br_` plus 16 hex digits).
5. The single worker thread takes the next build. Builds never run in parallel.
6. Fetch: into `checkouts/<kind>/<owner>/<repo>`: `git init` or `remote set-url`, shallow
   `git fetch --depth 1 origin refs/heads/<branch>`, `checkout --force FETCH_HEAD`,
   `clean -ffdx`, and submodules when `.gitmodules` exists.
7. For each platform: `bash .monkeytester/build-<p>.sh` from the checkout root, in its own
   process group, with `MT_PLATFORM`, `MT_OUTPUT`, `MT_BRANCH`, `MT_CASES`, `MT_REQUEST_ID`.
   Success means exit 0 and a non-empty file at `MT_OUTPUT`. Otherwise the platform failed and
   its last `error:` lines become the message.
8. Upload: download `<viewer>/ci/submit.py` into `out/<ref>/`, run it with `--no-wait`, the built
   apps, and `--<p>-build-error` / `--<p>-build-log` for failed platforms.
9. Conclusion: `success` if at least one platform built and the upload worked. `failure` if
   every platform failed, or the fetch or upload failed.

The viewer polls `GET /builds/<ref>` and tails `GET /builds/<ref>/log?offset=`
(`X-Log-Size`, `X-Log-Complete`). A failed build is still HTTP 200.

### 2. List repo data (`GET /repos/...`)

1. `route()` validates the names, then asks the configured source module.
2. `cases` lists folders `mt-tests/<case>/` that hold `INSTRUCTION.txt`, plus which recipes exist.
3. Each `INSTRUCTION.txt` is read as a git blob in parallel (8 workers) and its `DEVICE` header
   lines are cached by blob sha. If any blob cannot be read, `devices` is omitted.

### 3. Record a test (`POST /repos/<o>/<r>/tests`)

1. `check_write_tests` validates everything before the code host is contacted. Content limit is
   256 KiB, body limit 1 MiB.
2. The source module checks the `base` branch and paths (`file_exists`, `case_exists`,
   `unknown_case`).
3. It creates branch `mt-record/<case>-<stem>-<UTC timestamp>` with one commit, then opens a
   pull request into `base`. If opening the PR fails, the new branch is deleted.
4. No local clone is used. Existing branches are never pushed to.

### Storage and auth

- State dir: `BUILD_PLUGIN_STATE_DIR`, default `~/.config/monkeytester-build-local/`.
  `config.json` and `builds.json` are written as private JSON (mode 0600, per the README).
  `builds.json` keeps the newest 500 records. `out/` keeps files of the newest 50 builds.
- Pairing token: `PLUGIN_TOKEN`, compared in constant time with `X-Plugin-Token` or
  `Authorization: Bearer`. Without it the plugin refuses to bind to a non-loopback host (exit 2).
- Code host token: stored in `config.json`, never returned (`GET /config` shows only
  `configured` and the last four characters). Git gets it per command through `GIT_CONFIG_*`
  environment variables, not `.git/config`, URL or argv.
- Build scripts and `submit.py` run with the plugin's environment minus `PLUGIN_TOKEN`,
  `BUILD_LOCAL_IMPORT` and any `GIT_CONFIG_*` (`child_env`).

## Key decisions

- **Standard library only, Python 3.10+.** Why: runs on a Mac or Linux box with no install step.
  Tradeoff: hand-written HTTP server, Markdown renderer and REST clients.
- **One build at a time (FIFO).** Why: builds use one checkout per repo and the host's SDKs and
  keychain. Tradeoff: no parallelism. Cancel is the only way to skip the queue.
- **A failed platform does not fail the build if another built.** Why: the failed platform is
  uploaded as a build error with its log, so its devices show tests as Unavailable. Tradeoff:
  a `success` build can contain a failed platform.
- **Build failures are HTTP 200.** Why: the contract treats a failed build as data, not a
  transport error (README).
- **Plugin owns the code host token.** Why: the viewer never sees it. Tradeoff: plaintext at rest
  in `config.json` (0600). Encrypting it on the same disk would add no real protection (README).
- **Token passed to git via `GIT_CONFIG_*`, transports limited to http/https/ssh.** Why: keeps the
  token out of `.git/config` and logs, and blocks `ext::` and local transports. Tests add `file`
  only through `CLONE_URL_OVERRIDE`.
- **Recipes run in their own process group.** Why: cancel, timeout and shutdown can kill the
  script and its children (SIGTERM, then SIGKILL after 10 s).
- **Bind to `0.0.0.0` by default, but require `PLUGIN_TOKEN`.** Why: the viewer on another host
  reaches a Mac over the LAN. See `bind_error()`.
- **Test PRs use code host APIs, not a clone.** Why: no write credentials in git config and no
  local state to clean up. Tradeoff: two code paths (Gitea contents API, GitHub git data API).
- **`DEVICE` lines passed through uninterpreted.** Why: the viewer parses them. The plugin only
  extracts the header the way the MonkeyTester runner does.

## Failure modes and operations

| Situation | What happens |
|---|---|
| Code host unreachable | Listing and `write_tests` answer `502 forge_unreachable`. A build fails at fetch with `fetch failed: ...` in the log |
| Code host token missing or read-only | `409 not_configured`. `write_tests` with a read-only token answers `403 forbidden` |
| Viewer unreachable at upload | Build ends `failure` with `could not download submit.py from the viewer: ...` or `submit.py exited with status N` |
| Build script fails or times out | That platform is marked failed (timeout default 3600 s, env `BUILD_LOCAL_TIMEOUT_<PLATFORM>`). Others continue |
| Plugin stopped mid-build | The process group is killed. At next start, unfinished builds become `failure` with `interrupted: ...` |
| Worker bug | Logged as `internal error`, build marked failed, worker keeps running |
| No Android SDK or Xcode | `platforms` is empty and `/health` has an `error`. Override with `BUILD_LOCAL_PLATFORMS` |
| Bad or missing pairing token | `401 unauthorized` (except `/health`) |

- Logs: plugin messages go to stderr (journald or launchd log). Per-request access log only
  when `BUILD_PLUGIN_ACCESS_LOG` is non-empty. Per-build logs are `out/<ref>/build.log` and
  `<platform>-build.log`.
- State lives only in the state dir. To reset, stop the plugin and delete `builds.json`,
  `checkouts/` and `out/`. Deleting `config.json` also forgets the code host, token and viewer URL.
- Cancel: `POST /builds/<ref>/cancel` removes a queued build or kills the running one.
- Not verified: behaviour on a real Mac with Xcode, and real Gitea/GitHub servers.

## Constraints and extension points

- **Add an endpoint:** add the route in `Handler.route()` and a method on `Plugin`. Update the
  README endpoint table in the same PR (see [AGENTS.md](AGENTS.md)).
- **Add a code host:** new module in `sources/` with the same functions, then register it in
  `sources.get()` and `sources.KINDS`. Add a fake in `tests/`.
- **Add a platform:** extend `PLATFORMS`, `RECIPES`, and `runner.APP_NAMES` / `JOB_NAMES`, plus
  detection in `detect_platforms` (`host.py`). The contract is owned by the MonkeyTester repo.
- **Do not change:** the contract name and version, the `MT_*` variable names, the recipe paths
  (`.monkeytester/build-<platform>.sh`) or the `mt-tests/<case>/INSTRUCTION.txt` layout. App repos
  and the viewer depend on them.
- **Do not weaken:** the token handling (`child_env`, `git_env`, `forge_urlopen`), the `contained()` path checks,
  the branch and name regexes, or the rule that `write_tests` only creates new `mt-record/...`
  branches.
- **Not shared state safe:** one `Runner` per state dir. Two plugins on one directory are not
  supported. Unknown: whether the code guards against that.
- Tests must stay offline: they use in-process fakes on 127.0.0.1.

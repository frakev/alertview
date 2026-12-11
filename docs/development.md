# Development

## Layout

```
src/main.rs        server, background poller, API, Content-Security-Policy
src/config.rs      configuration: parsing, validation, unknown-key messages
src/alerts.rs      source clients (Alertmanager, Grafana, Zabbix), links, grouping
static/            the web page — embedded in the binary at build time
tests/frontend/    frontend tests (Node)
tests/e2e/         end-to-end test: fake sources, API, SSE, browser
0*-*.yaml          Kubernetes manifests
```

There is no bundler: `static/app.js` is served as written. Changing a file in
`static/` needs a rebuild, since it is embedded in the binary.

## Build and run

Needs a stable Rust toolchain ([rustup](https://rustup.rs)).

```bash
cargo run -- config.example       # http://localhost:8080
cargo build --release             # target/release/alertview
docker build -t alertview .
```

The version shown in the page and in `--version` is the crate version, or
`APP_VERSION` when set at build time (CI sets it from the git tag).

## Tests

Three suites, all run by CI:

```bash
cargo test                          # Rust
node tests/frontend/render.test.js  # frontend, Node only, no npm install
tests/e2e/run.sh                    # end-to-end, about a minute
```

**Rust tests** sit next to the code, in `#[cfg(test)]` modules. There is no
library target, so tests that need a server spawn one: a stub source is a small
axum router on a random port (`spawn_stub` in `src/alerts.rs`,
`spawn_counting_stub` in `src/main.rs`). The poller and the API are tested by
calling `poll_once` and `get_alerts` directly, e.g.
`test_a_browser_request_never_reaches_a_source`.

Parse configuration through `Config::from_yaml` (the `config_from` helper in
`src/config.rs`), not `serde_yaml` directly: it is the entry point that refuses
unknown keys and validates.

**The documentation is tested too**: `mod docs` in `src/main.rs` fails when a
link-template placeholder, an `ALERTVIEW_*` variable or an internal link in the
docs does not match the code, and when a YAML block marked `alertview-config`
is not a configuration AlertView accepts.

**Frontend tests** run the real functions of `static/app.js`:
`tests/frontend/extract.js` lifts them out of the file unchanged. To test a new
function, add its name to `FNS` in `render.test.js` and call it through `H`.

**The end-to-end test** runs the release binary as a user would. It starts
fake Alertmanager, Grafana and Zabbix servers (`tests/e2e/fakes.py`), each
checking its credentials. AlertView reads a configuration laid out like a
mounted Kubernetes ConfigMap. Then:

- `ui.mjs` loads the dashboard in headless Chrome and checks what it shows;
- `scenario.py` checks the API and the SSE stream while alerts change
  upstream, a source fails and recovers, and the ConfigMap is updated several
  times;
- `run.sh` checks that SIGTERM stops the process, then that the polling
  method reloads too.

It needs `python3` (standard library only) and `curl`. The browser part needs
Node 22 and Chrome or Chromium, and is skipped without them; set `CHROME` to a
browser binary if it is not in your `PATH`. `E2E_BIN` tests a given
binary instead of building one, and `E2E_BASE_PORT` (default 19100) moves the
21 ports it uses.

It covers what unit tests cannot: the inotify watcher passed every unit test
for releases while the real program never saw a change.

To extend it, give `fakes.py` a new `scenario` and add checks to
`scenario.py`; each check is one `check(name, condition, detail)` line.

Name a test after the property it protects
(`test_a_failing_source_is_reported_not_hidden`), and say in a comment which
bug it guards against.

## Before opening a pull request

The same checks as CI:

```bash
cargo fmt --check
cargo clippy --all-targets --locked -- -D warnings
cargo test --locked
cargo audit                         # cargo install cargo-audit, once
node --check static/app.js && node --check static/sw.js && node --check static/theme.js
node tests/frontend/render.test.js
tests/e2e/run.sh
```

- Commit messages follow [Conventional Commits](https://www.conventionalcommits.org/):
  `feat:`, `fix:`, `docs:`, `chore:`…
- Add a line to the `[Unreleased]` section of the [CHANGELOG](../CHANGELOG.md).
- A new configuration option goes in `config.example` and in
  [Configuration](configuration.md) or [Display](display.md).

## Releasing

1. Move `[Unreleased]` to a new version in the CHANGELOG, and bump the version
   in `Cargo.toml` and in the image of `03-deployment.yaml`.
2. Commit `chore(release): x.y.z`, tag `vx.y.z`, push the tag.

The tag triggers the Docker image (`ghcr.io/frakev/alertview:x.y.z` and
`latest`) and the GitHub release with the Linux binary.

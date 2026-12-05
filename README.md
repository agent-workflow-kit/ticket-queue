# ticket-queue

Answers "which ticket should I do next?" with filters, scoring and claims.

## Status

Implemented; the released version is in the [changelog](CHANGELOG.md). The interface is specified in [docs/interface.md](docs/interface.md) (the normative source, which carries no version of its own) and the decisions are in [docs/design.md](docs/design.md). Still open and human-only: the live runs against a real ticketctl and `claude`, and the macOS checklist (see [docs/plan.md](docs/plan.md)).

## Layer

L2 (composite). Works fully standalone; it does not need the `awkit` harness, tmux or any notifier.

## What it does

- Keeps a local pool of candidate tickets per board, read through ticketctl and refreshed periodically (incrementally, with a periodic full rebuild).
- Decides eligibility locally, rule by rule (status, pointed, sprint, unblocked, assignee, parent allow and deny lists, hidden, claimed, skipped), and records why a ticket is excluded.
- Scores eligible tickets deterministically from configurable weights (priority, sprint, prioritized epics, due date, assignee, age, labels, size). `why KEY` explains every term.
- Optionally lets a model re-rank the top of the list against per-board goals, through the bundled `rank-tickets` skill run headless via claude-session (or any command you configure). A bad or missing result never changes the deterministic order.
- Applies manual pins, moves and skips, which always win over scores and re-rank (a pin never overrides a hard rule: done, gone, hidden, claimed, skipped; a pin of a ticket in no pool stays dormant).
- Claims: `next --claim` and `claim KEY` reserve a ticket so it is not handed out twice; a claim is held until `release`, with a TTL only for claims that are not renewed (a holder's renewal survives a ticket that became done or skipped, with a warning); `next --claim` is not idempotent, so after an unknown outcome run `claims --holder H`. `release KEY --failed` records a failed start; after N consecutive failed releases the ticket is auto-skipped and a hook fires. A claim is local: ticket-queue never writes to the ticket system.
- A query language (`list --query`, `next --query`, the TUI panel) shared by the CLI and the terminal UI.
- An optional terminal UI, `browse`, with a query panel, saved named views, pins, moves, skips, claims, a detail pane and a result file for callers (see [Terminal UI](#terminal-ui)).

Bundles a Claude Code plugin named `ticket-queue` in `plugin/` with the default `rank-tickets` skill (`ticket-queue:rank-tickets`).

## Commands

Specified in [docs/interface.md](docs/interface.md#commands).

- `ticket-queue refresh`, `list`, `show`, `why`, `next [--claim]`
- `ticket-queue claim` (`claim KEY... --renew` renews several claims, one transaction each; a script reads `results[].ok` and `error.code`, since exit 12 does not say which keys failed or whether a retry helps), `release [--failed]`, `claims`
- `ticket-queue pin`, `unpin`, `move`, `skip`, `unskip`
- `ticket-queue rerank`
- `ticket-queue boards`, `validate [--probe]`, `cron install|uninstall`, `export`, `prune`, `browse`

Exit codes follow the design guide. The tool-specific codes are 22 (`next` found no eligible candidate; `list` always exits 0 and reports `empty`) and 11 (`claim KEY` was vetoed by the `pre-claim` hook: `vetoed`, reason `pre_claim`). Errors carry a closed `error.code` per exit (`invalid_argument`, `not_found`, `partial_results`, `lower_failed`, `refused`, `ambiguous_key`, `vetoed` and others) and a separate `error.reason` such as `claimed`, `done`, `gone`, `skipped`, `hidden`, `holder_mismatch`, `not_held`, `not_in_pool`, `pre_claim`, `bad_query`, `invalid_config` (an invalid config is exit 2 `invalid_argument`, reason `invalid_config`), `unsafe_path`, `unsafe_block`, `too_many_labels`, `result_file_exists`, `contended` or `deadline`. A board has the status `ok`, `refresh_failed`, `truncated`, `disabled` (a configuration error, retried on every refresh) or `excluded` (`enabled: false`; never affects an exit code). Every command accepts `--yes` and ignores it (no command asks for confirmation). See [Exit codes](docs/interface.md#exit-codes).

## Quick start

```sh
ticket-queue validate          # checks config, the bundled plugin, ticketctl and claude-session
ticket-queue refresh           # reads each board's pool through ticketctl
ticket-queue list              # candidates in order
ticket-queue why PROJ-1        # why a ticket is, or is not, a candidate
ticket-queue next --claim --holder me
ticket-queue release PROJ-1    # release --failed when starting failed
```

A minimal `config.yaml` names one board with a ticketctl named query (see [config.example.yaml](config.example.yaml), which documents every key). `validate --probe` also makes one real, billed re-rank call on a built-in sample.

## Cron

`ticket-queue cron install [--interval D]` writes one tagged block into your crontab (default every 15 minutes: `refresh --quiet`, plus a daily `prune --quiet`); `cron uninstall` removes it. Both accept `--dry-run`, which prints what would change and writes nothing. Set `cron.env_file` (an absolute path to a user-owned file with mode 0600 or 0400) when the refresh needs environment variables such as ticketctl's credentials. See [Cron](docs/interface.md#cron).

## Re-rank

Off by default and advisory: it only reorders the top candidates of a board and never changes eligibility, pins or the deterministic score. `rerank.enabled: true` turns it on, `rerank` runs it now, `rerank.auto` runs it after a refresh that changed the input, and `rerank.max_cost` caps the dollars automatic re-runs may spend per local day (a manual run is never blocked). See [Re-rank](docs/interface.md#re-rank) and [Dollar cap](docs/interface.md#dollar-cap).

## Terminal UI

`ticket-queue browse` needs the `tui` extra. Keys include `p` pin, `K` and `J` move a pinned ticket up or down the pin list, `x` skip or unskip, `c` claim, `u` release your own claim, `U` force-release any claim after a confirmation that shows the holder and labels, `o` open the ticket in a browser (the opener is chosen by platform; no config key), `S` select the ticket to start, `F` the query panel (`v` and `s` pick and save named views from the `views` config key, written only to `config.d/50-views.yaml`) and `?` for the full table. With `--result-file PATH` the TUI writes `{"intent": "start"|"open"|"back", "selected": [...]}` on exit (mode 0600; exit 12 `unavailable` when the write fails); `S` is refused without it. The TUI delivers no post-hooks itself: the next writing command or cron run delivers the events its actions wrote. See [TUI](docs/interface.md#tui) and [Saved views](docs/interface.md#saved-views).

## Safety notes

- A claim is a local reservation; ticket-queue never writes to the ticket system.
- Ticket text is untrusted: it never reaches a command line, an environment variable, a label or a hook payload, and the re-rank validates the model's output strictly and discards any violation.
- A stored ticket row that cannot be read is skipped and counted (`unreadable_rows` warning, failing `validate` check `tickets`), never shown and never fatal.
- `pre-claim` hooks fail open: only an explicit exit 11 vetoes.
- Allowing the tool allows its config and hooks; see [Trust boundary](docs/interface.md#trust-boundary) and [Residual risks](docs/interface.md#residual-risks).

## Dependencies

- ticketctl: binding A (hard). Read commands only (`search`, `get`, `whoami`, `fields check`). Install: `uv tool install git+https://github.com/agent-workflow-kit/ticketctl`. Configure its sites, field mappings and named queries in ticketctl's own config.
- claude-session (version 0.37.0 or later): binding A, only for the optional re-rank. Install: `uv tool install --link-mode=copy git+https://github.com/agent-workflow-kit/claude-session`. On Linux and WSL2 the sandbox also needs `bubblewrap` and `socat`.
- the re-rank command: binding B, configured with `rerank.command` (default: the bundled implementation).

A missing sibling produces an error naming its install command.

## Configuration

`~/.config/ticket-queue/config.yaml` plus `config.d/*.yaml`; see [config.example.yaml](config.example.yaml) and [Config](docs/interface.md#config). Environment variables are `TICKET_QUEUE_<KEY>`. ticket-queue reads no credentials itself, and allowing the tool allows its config (see [Trust boundary](docs/interface.md#trust-boundary)): ticketctl's variables are named in ticketctl's config and are handed to ticketctl only when listed in `ticketctl.pass_env`.

## Hooks

`post-claim`, `post-release`, `post-auto-skip`, `post-refresh` (fires on changes), `post-rerank` (failed runs only), delivered at least once with an `event_id` and a `seq`, by the commands that write. `pre-claim` is the one synchronous hook: it runs before a new claim (`claim KEY`, `next --claim`) and a hook that exits 11 vetoes it; any other outcome fails open with a `pre_claim_failed` warning, and no event is written. See [Hooks](docs/interface.md#hooks).

## Install

```sh
uv tool install git+https://github.com/agent-workflow-kit/ticket-queue
```

The terminal UI needs the extra: `uv tool install "ticket-queue[tui] @ git+https://github.com/agent-workflow-kit/ticket-queue"`.

## Documentation

- [Interface](docs/interface.md)
- [Design](docs/design.md)
- [awkit architecture](../awkit-docs/architecture.md) ([published](https://github.com/agent-workflow-kit/awkit-docs/blob/main/architecture.md))
- [awkit design guide](../awkit-docs/design-guide.md) ([published](https://github.com/agent-workflow-kit/awkit-docs/blob/main/design-guide.md))

## License

MIT — see LICENSE.

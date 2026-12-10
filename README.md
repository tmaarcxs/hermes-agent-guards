# hermes-agent-guards

A monorepo of self-contained Hermes Agent plugins for provider error recovery,
background Hindsight memory review, read-streak batching reminders, and scan-budget relaxation. Checks fail open: an internal error
never blocks a turn.

Each plugin is an independent folder with its own `plugin.yaml`, its own
`register()`, and no imports into a sibling folder. Install and enable the ones
you want; they do not depend on each other.

## The plugins

### `provider-guards` — upstream provider failures

Answers: *can narrowly identified upstream failures recover?*

- `transform_api_error_classification` classifies HTTP 424 `byok_upstream_provider_failed` as a retryable `server_error`, so the core retries in the same session instead of ending the turn.
- Copilot HTTP 400 with both `upstream_request_rejected` and the exact message `The model provider rejected the request.` permits configured fallback without retrying the rejected primary.
- Other errors, including explicit content-policy and parameter failures, stay with the core. Fails open; no Hermes core or model-configuration changes.

### `hindsight-reviewer` — background Hindsight memory review

Answers: *did recalled Hindsight memories hold up against the user's message?*

- Reviews injected memories at end of turn in the background against the user's message, confirming or retiring stale entries without blocking the active reply.
- Supports Telegram private chats, native Desktop turns, and remote Desktop WebSocket sessions; unattended and unsupported surfaces stay idle.

- **`read-streak-guard/`** — appends a one-line batching reminder to `terminal` output after 3 consecutive single-call read-only turns; parallel calls, compound commands, batch CLIs, writes, and errors reset the streak.

- **`scan-budget-relax/`** — treats budget-capped hardline shell scans as complete once they clear `_hardline_fallback`, preventing scan-incomplete refusals under YOLO mode without editing Hermes core; restores the original recorder cleanly on unload.

Each folder's `README.md` documents its own rules in full.

## Install

```
hermes plugins install tmaarcxs/hermes-agent-guards#provider-guards
hermes plugins install tmaarcxs/hermes-agent-guards#hindsight-reviewer
hermes plugins install tmaarcxs/hermes-agent-guards#read-streak-guard
hermes plugins install tmaarcxs/hermes-agent-guards#scan-budget-relax
```

The `#<subdir>` fragment is the CLI's subdirectory syntax (see
`_resolve_git_url` in `hermes_cli/plugins_cmd.py`): the repository is cloned
once and only the named folder is installed. The `owner/repo/<subdir>` form
resolves the same way.

Do not pass `--ref <sha>` for a plugin that must keep receiving updates: the
flag writes `pinned: true` in the install metadata and `hermes plugins update`
then refuses to move it. Install without `--ref`, and `hermes plugins update
<name>` tracks the default branch. Reinstalling with `--force` keeps the old
`pinned` flag, so remove and install again instead.

## Layout

```
provider-guards/     one self-contained plugin (upstream HTTP 424 retry / Copilot rejection fallback)
hindsight-reviewer/  one self-contained plugin (background Hindsight memory review)
read-streak-guard/   one self-contained plugin (consecutive single-read terminal batching reminder)
scan-budget-relax/   one self-contained plugin (relax scan-incomplete refusals under YOLO)
tests/               cross-plugin, E2E, privacy, and scanner checks
pytest.ini           runs all folders plus tests/ in one command
```

## Reviewer model failover

The Hindsight reviewer uses the cron model first. If the host's structured
call still raises a provider error (including HTTP 424), every proposal and skeptical
confirmation can try the configured `fallback_providers` chain in order. Each distinct
provider/model pair is attempted once per stage by plugin code; host-normalized
provider aliases and duplicate model pairs cannot re-attempt the primary. Hermes' own transport recovery is unchanged.
There is no batch splitting, queue or same-route plugin retry. Empty/exhausted chains
retain skip-on-failure behavior. A later stage starts on the cron route again.

Fallback calls go through the same `ctx.llm` trust gate, provider authentication,
model-specific wire routing, schema validation and existing write/readback safeguards.
Invalid output, a denied override or a rejected decision does not trigger failover.
Inline endpoint, credential or API-mode overrides in fallback entries are skipped:
configure a named provider instead, so the host can resolve that transport safely.
The host may already recover an eligible error before it reaches the plugin; this
change covers errors that escape that existing recovery, not a replacement retry engine.

The small failover helper is copied into each independently installable reviewer
folder, following this repository's self-contained-plugin convention.

## Tests

Reviewer event E2E coverage requires an installed Hermes core. Set
`HERMES_REVIEWER_E2E_CORE` when it is not in the usual `~/.hermes` location:

```sh
python -m pytest -q tests/test_reviewer_fallback_e2e.py
```

The fixture enters registered `pre_gateway_dispatch`/`post_llm_call` events, uses native
`PluginContext.llm`, trust and auxiliary routing, and drives actual reviewer threads.
It seeds the consumed recall metadata and serves synthetic model/Hindsight HTTP responses
on loopback. No real chat, provider or bank is contacted;
non-loopback socket connections fail. Scenarios cover healthy primary, provider failover,
exhaustion, malformed output, rejected confirmation, denied fallback trust, duplicate
routes, and Hindsight noise confirmation. Set `HERMES_REVIEWER_E2E_ROOT` to a baseline
checkout to run exactly the same consumer scenarios against its plugin code.

```
PYTHONPATH="$HOME/.hermes/hermes-agent" ~/.hermes/hermes-agent/venv/bin/python -m pytest
```

Run from the repo root; the suite needs Python 3.10+ and the Hermes checkout on
`PYTHONPATH`. A `pytest.ini` at the root collects every plugin folder plus
`tests/` in one command.

## Privacy guard

This repository is public. `tests/test_public_privacy.py` fails the root suite
when any tracked file carries an employer identifier, and `tools/check_privacy.sh`
applies the same pattern as a pre-push hook so a leak never leaves the machine.
A fresh clone has no hook installed; link the versioned script into the local
hooks directory:

```
ln -s ../../tools/check_privacy.sh .git/hooks/pre-push
```

The hook rejects any push whose added lines match, so never bypass it with
`git push --no-verify`; fix the content instead.


## Remote Desktop Hindsight review

`hindsight-reviewer` 0.14.1 (0.14.0 plus a comment-to-docstring fix in `legacy_desktop.py`) also supports Desktop chats routed through `hermes serve`
and its legacy WebSocket server. The plugin resolves the existing live server
record, task-local UI id, route, transcript and profile; it does not trust a
Desktop label by itself. A read-only persisted user-row fence cancels review
on newer input. Notices use the originating agent’s `review.summary` sender
after reply completion. Detached, ambiguous, TUI and unattended contexts stay
idle. Native delivery and all memory confirmation/readback gates are unchanged.

## Native Desktop reviewer support

`hindsight-reviewer` 0.13.1 binds native Desktop turns to the active profile authority and its exact unfinished agent. Reports use the agents existing `review.summary` sender after reply completion, without another agent turn or Telegram redirection. Unsupported/unbound local surfaces and unattended runs stay idle; Telegram private delivery and group suppression remain unchanged. Existing memory write gates are not relaxed. Registered-event E2E covers both Desktop and Telegram with isolated persistence.

The Desktop owner is looked up by its stable chat id, so transcript-id rotation does not disable review. Repeated unfinished worker holders for the same cached agent are deduplicated; distinct matching agents remain ambiguous and fail closed. The validated sender is captured once when the local turn is admitted, then removed from the origin metadata before job construction.

Native Desktop does not need a prior messaging dispatch to bind the gateway: when the ingress cache is empty, the resolver reads the existing gateway runners weak reference from the already-loaded core module. The same active-profile, Desktop-policy, stable-owner, current-transcript and unattended gates still apply. No module import, gateway creation or core mutation is performed.

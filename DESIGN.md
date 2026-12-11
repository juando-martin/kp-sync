# kp-sync design

This index and the chapters under `design/` together form the authoritative
architecture and safety design. Start here, then read the chapters relevant
to the task. Each decision has one authoritative home; other chapters refer
to it rather than duplicating its rules.

`PLAN.md` tracks current implementation and acceptance; a developer's
deployment notes stay outside the repository. Superseded work
descriptions remain in Git history; retain only lessons with continuing
value, not parallel narrative archives. Design text is not proof that
a feature is implemented: explicit planned decisions, including disposable
session retirement, remain pending until the implementation plan says
otherwise. Historical wording in the chapters is preserved by this
structure-only reorganization.

## Chapter index

| Chapter | Sections |
|---|---|
| [Architecture and safety](design/architecture.md) | [Goals](design/architecture.md#goals), [existing pieces](design/architecture.md#existing-pieces), [packaging decisions](design/architecture.md#packaging-decisions), [concepts](design/architecture.md#concepts), [error handling and safety](design/architecture.md#error-handling-and-safety), [feature parity](design/architecture.md#feature-parity-with-the-replaced-scripts) |
| [History, synchronization and restore](design/history-and-sync.md) | [Baseline store](design/history-and-sync.md#baseline-store), [sync algorithm](design/history-and-sync.md#sync-algorithm-kp-sync-sync), [restoring an old version](design/history-and-sync.md#restoring-an-old-version) |
| [Daemon and runtime lifecycle](design/lifecycle.md) | [Daemon and leases](design/lifecycle.md#daemon-and-leases), [runtime state](design/lifecycle.md#runtime-state-all-under-xdg_runtime_dirkp-sync) |
| [Endpoints and remote access](design/endpoints-and-access.md) | [Machines and pendrives](design/endpoints-and-access.md#machines-and-pendrives), [integration points](design/endpoints-and-access.md#integration-points) |
| [Relay: Windows access through an intermediary](design/relay.md) | [Decisions](design/relay.md#decisions), [laptop server](design/relay.md#laptop-server), [relay program](design/relay.md#the-relay-program), [control channel](design/relay.md#control-channel), [bootstrap](design/relay.md#bootstrap), [safety invariants](design/relay.md#safety-invariants), [migration](design/relay.md#migration-from-kp-access) |
| [Applications, interaction and credentials](design/interaction.md) | [Applications](design/interaction.md#applications-keepassxc-and-others), [user interaction](design/interaction.md#user-interaction), [credentials](design/interaction.md#credentials) |
| [Qt GUI client](design/gui.md) | [Decisions](design/gui.md#decisions), [process model](design/gui.md#process-model), [dialog helper protocol](design/gui.md#dialog-helper-protocol), [conflict review window](design/gui.md#conflict-review-window), [configuration changes](design/gui.md#configuration-changes-and-the-running-daemon), [pages and wizards](design/gui.md#pages-wizards-and-what-they-call), [safety rules](design/gui.md#safety-rules) |
| [Configuration and command contracts](design/configuration-cli.md) | [Configuration](design/configuration-cli.md#configuration-toml), [commands](design/configuration-cli.md#commands) |
| [Development and implementation planning](design/development.md) | [Testing](design/development.md#testing), [documentation and integration API](design/development.md#documentation-and-integration-api), [implementation phases](design/development.md#implementation-phases), [open points](design/development.md#open-points) |

Section-name references in existing chapters and plans resolve through this
index, even when the referenced section now lives in another chapter.
Search all design text with `rg PATTERN DESIGN.md design/`.

## Safety-invariant reference

This is a navigation aid, not a second specification of the rules.

| Concern | Authoritative sections |
|---|---|
| Unknown/stale copies, foreign saves, verification, backups and atomic promotion | [Sync algorithm](design/history-and-sync.md#sync-algorithm-kp-sync-sync) |
| Shared history reconciliation, database identity, publication checks, pruning, session retirement, drive decommissioning and retired machines/cloud copies | [Baseline store](design/history-and-sync.md#baseline-store) |
| Lease ownership, synchronization serialization and runtime cleanup | [Daemon and leases](design/lifecycle.md#daemon-and-leases), [error handling and safety](design/architecture.md#error-handling-and-safety) |
| Private runtime storage and explicit persistence exceptions | [Runtime state](design/lifecycle.md#runtime-state-all-under-xdg_runtime_dirkp-sync), [baseline store](design/history-and-sync.md#baseline-store), [configuration](design/configuration-cli.md#configuration-toml), [credentials](design/interaction.md#credentials) |
| Credential lifetime, browser approval and secrets outside IPC/logs | [Credentials](design/interaction.md#credentials) |
| Safe deferral, pending decisions and question/progress lifecycle | [User interaction](design/interaction.md#user-interaction), [dialog helper protocol](design/gui.md#dialog-helper-protocol) |
| GUI: secrets outside argv/logs, masked protected values, close/timeout/crash defer, no bypassing refusals | [GUI safety rules](design/gui.md#safety-rules), [credentials](design/interaction.md#credentials) |
| SSH confinement, revocation, staged-copy retention and access uploads | [Integration points](design/endpoints-and-access.md#integration-points) |
| Relay: key-file lifetime, approval and credentials, PROXY trust, names that never change | [Relay safety invariants](design/relay.md#safety-invariants), [approval and credentials](design/relay.md#approval-and-credentials) |
| Synthetic validation and safety mutations | [Testing](design/development.md#testing) |

## Task reading guide

| Task | Read together |
|---|---|
| Sync, classification, merge, restore or history changes | Architecture, history/sync, interaction, testing |
| Daemon scheduling, leases or cleanup | Lifecycle, safety, history/sync, interaction, testing |
| Disposable session retirement | Baseline store, lifecycle, integration points, command/status contracts, testing |
| Key drive decommissioning | Baseline store, unknown copies, endpoints/access (udevmon actions), command/status contracts, testing |
| Endpoints, pendrives, SSH or the relay | Endpoints/access, lifecycle, history/sync, configuration, testing |
| Relay (Windows access) | Relay, endpoints/access (integration points), lifecycle, configuration/commands, interaction, testing |
| udevmon integration (drive setup/retire, doctor) | Endpoints/access (integration points), configuration/commands, baseline store (decommissioned drives), testing |
| Cloud reachability and offline launch warnings | Endpoints/access (rclone, cloud reach check), lifecycle (launch), configuration/commands (`doctor`), interaction, testing |
| UI, applications or credentials | Interaction, lifecycle, configuration/commands, testing |
| Qt GUI (dialogs, review, main window, wizards) | GUI, interaction, lifecycle, configuration/commands, testing; `GUI-PLAN.md` |
| Configuration or CLI changes | Configuration/commands and the chapter owning the affected behavior |
| Packaging, documentation or API work | Development, packaging decisions, affected contracts |
| Upgrading an installation | Configuration/commands (upgrading), packaging decisions, lifecycle, testing |

## Maintaining this design

- Read the applicable chapters before proposing or implementing changes.
- Put each new decision in its owning chapter and link to it elsewhere.
- Keep this index and contributor instructions consistent when moving or
  adding sections; remove resolved questions from Open points.
- Keep implementation progress and acceptance evidence in `PLAN.md`.
  Update it when implementing a planned decision.
- Structural moves should preserve section wording; substantive design
  revisions should be reviewed separately.

  Approved maintenance extensions (short status hashes, explicit base cleanup
  and daemon service controls) are specified in configuration/commands,
  history/sync and lifecycle. PLAN.md tracks their implementation.

Offline pendrive history is retained alongside cloud history; the baseline
store chapter owns publication and cold-start safeguards.

Symmetric daemon install/uninstall and activation enable/disable are specified
in the configuration/commands chapter, with lifecycle links.

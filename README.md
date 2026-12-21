<p align="center">
  <img src="src/samurai_ai/assets/samurai-logo.jpg" width="560" alt="Samurai AI — a samurai with a katana inside a red brush ring and the SAMURAI-AI wordmark">
</p>

<p align="center">
  <a href="README.ru.md">Русский</a> · <strong>English</strong>
</p>

<p align="center">
  <a href="https://github.com/0nlyr00t/Samurai-AI/actions/workflows/ci.yml"><img src="https://github.com/0nlyr00t/Samurai-AI/actions/workflows/ci.yml/badge.svg" alt="CI status"></a>
  <a href="https://github.com/0nlyr00t/Samurai-AI/releases/latest"><img src="https://img.shields.io/github/v/release/0nlyr00t/Samurai-AI" alt="Latest release"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0-blue" alt="Apache-2.0 license"></a>
  <img src="https://img.shields.io/badge/platform-macOS%20%7C%20Linux-lightgrey" alt="macOS and Linux">
</p>

# Samurai AI

**An attacking harness for AI agents — from reconnaissance to exploitation.**

Samurai AI connects LLMs to offensive-security tools: reconnaissance, scanning, fuzzing, exploitation, and remote access. Built for **red teams, bug bounty hunters, security researchers, and CTF/HTB players**.

TUI and CLI. Local state and secrets. Docker sandboxes, scope enforcement, and approvals for dangerous actions.

## What it does

- **Runs attack workflows:** bug bounty, CTF/HTB, red team, and operation planning.
- **Uses real security tools:** Nmap, Nuclei, FFuf, WPScan, Subfinder, Shodan, Censys, SSH, SMB, RDP, ADB, and exploit tooling.
- **Keeps the operator in control:** scope checks, R0–R4 approvals, pinned containers, and a full action journal.
- **Works with your models:** OpenAI, Anthropic, Gemini, Ollama, and OpenAI-compatible endpoints.

<p align="center">
  <img src="src/samurai_ai/assets/samurai-demo.en.gif" width="1100" alt="Animated Samurai AI demo: model health and metadata, read-only scope, approval, Evidence Chain, keyboard copy, F2 usage, ASCII mode, and a validated report">
</p>

<p align="center">
  <sub>Demo: plan → approval → tool run → finding · <a href="src/samurai_ai/assets/samurai-tui.en.png">Static screenshot</a></sub>
</p>

## Install

macOS and Linux, without root and without Python:

```bash
curl -fsSL https://raw.githubusercontent.com/0nlyr00t/Samurai-AI/main/install.sh | bash
```

The installer takes the latest release binary, checks its sha256 and, when `cosign` is installed, verifies the Sigstore signature bound to the release workflow identity; a mismatch aborts before anything is installed. It installs into `~/.local/bin` and adds that directory to PATH.

- a specific release: `... | bash -s -- --ref <tag>`
- `--dry-run` — print the plan, change nothing
- `--force-uv` — install from the tag via uv instead of the binary

Releases are built for linux-x86_64, linux-arm64, darwin-arm64 and windows-x86_64. On platforms without an artifact (Intel Macs) the installer builds from the tag via uv. The sandbox needs Docker.

Update: `samurai update` (`--check` only reports). Verifying signatures: [`md/compatibility.md`](md/compatibility.md).

## Quick start

Check the environment and run a deterministic reconnaissance chain against your own machine. No model or API key is needed; Docker may pull the tool images on the first run.

```bash
samurai doctor
samurai discover 127.0.0.1 --yes
```

For an AI-guided operation against a service running on your machine:

```bash
export OPENAI_API_KEY="your-key"
printf '%s' "$OPENAI_API_KEY" | samurai secret add openai-api-key --stdin

samurai run "Local lab" \
  --mode ctf-htb \
  --include 127.0.0.1 \
  --task "Enumerate exposed services and summarize the attack surface" \
  --model openai/gpt-4o-mini@v1
```

Prefer an interactive workflow? Run `samurai tui` from your working directory. It opens a fresh draft with the Samurai wordmark and model metadata; recent operations stay available as tabs. An untrusted directory prompts for trust instead of opening a startup project picker.

<details>
<summary><strong>Uninstall</strong></summary>

```bash
curl -fsSL https://raw.githubusercontent.com/0nlyr00t/Samurai-AI/main/uninstall.sh | bash
```

Removes the binary, the PATH block, the state directory (`~/.config/samurai`) and the belt images. `--keep-state` keeps the state, `--yes` skips the question, `--dry-run` shows the plan; without a terminal it removes nothing silently.

</details>

## Capabilities

<details>
<summary><strong>Explore the full feature list</strong></summary>

**Operation.** An operation without an explicit target starts with an empty, fully denied scope — loopback is never included implicitly. Scope only widens with a confirmation: `scope add` asks when a rule really widens the boundary and stays silent when the target is already covered. Four modes (bug bounty, CTF/HTB, red team, operation planning), an audited lifecycle, include/exclude scope for domains, wildcards, URL origins and IP/CIDR, immutable evidence with SHA-256, findings from candidate to reported, snapshots, restore, fork, recovery reconciliation.

**Plan and approvals.** Tasks with dependencies, stages and gates, required artifacts, risks R0–R4. Execution above R0 waits for the operator; `ask`, `yolo`, `never` modes and per-argument `allow|ask|deny` rules keep policy outside the model.

**Model routing.** An optional `model.execution` takes over after the planning model has produced a checklist and the first observed shell result. The handoff happens between rounds, survives restart and is controlled with `/handoff`; `model.fast` remains independent.

**Stream rules.** Per-operation `/guard` rules match assistant text and tool arguments. `remind` returns a note after the tool result; `interrupt` discards the partial response and retries without executing the call, with a bounded retry budget and a truthful `BLOCKED` outcome.

**Independent review.** `/reviewer on <model> [fallback]` opts one operation into background review of new, redacted transcript deltas. Bounded notes return to the main model and journal; a blocker is visible advice, never hidden execution authority. Review failures stay isolated from the operation.

**Measured experiments.** `/experiment start <metric> <lower|higher> <limit> | <command>` approves and fixes one benchmark command. The agent iterates shadow genes with strict measured keep/discard and a bounded auto-resume loop; failed candidates retire, active genes and promotion remain outside the loop.

**Paired benchmarks.** `eval bench` measures either the TUI chat loop or the existing CLI/Swarm path. Loopback vulnerable/patched suites launch automatically with verified target snapshots, seeds and ground truth; validated recall and precision come from independent proof artifacts, never finding titles. `eval bench-compare` applies efficacy, cost, regression and safety gates across all repeated attempts. See [`md/harness-benchmark.md`](md/harness-benchmark.md).

**Proof correctness.** Candidate findings do not close vulnerability tasks or goals. Strict proof requires an independent verifier and a verification ToolRun distinct from the proposal runs. Findings deduplicate by asset, parameter, root cause and actor; learned-skill rewards are idempotent and use only independently verified findings.

**Tools.** `recon.subfinder-passive`, `recon.dnsx-resolve`, `recon.httpx-probe`, `scan.nmap`, `scan.nuclei`, `scan.wpscan`, `fuzz.ffuf`, `research.search`, `research.read`, `intel.shodan`, `intel.censys`, `loot.scan` (credentials from a body), remote administration (ssh, SMB, an RDP probe, ADB), VMs and disks, exploit building and running. A new tool is a JSON manifest; packages of tools, profiles and playbooks install as plugins with a sha256 per file.

**Sandbox.** Docker profiles pinned by digest, `--cap-drop ALL`, read-only root, CPU/memory/PID limits, a scoped egress proxy with DNS pinning and connection audit. The belt is split by blast radius: the admin image carries no compiler, the exploit image carries no foreign credentials.

**Impact.** A ladder `read → write → auth-bypass → data-export → rce` with scores, a reporting threshold and an escalation budget; reports refuse findings below the threshold. Traffic, output and files are kept as artifacts.

**Search progress.** The Progress tab shows how many brute-force, fuzzing and password-spray tasks are done out of the total (bar, percent, counter, refreshed every three minutes) and keeps the top findings in sight — by severity, live.

**Stopping and the journal.** `Ctrl+C` always means cancel, even with a selection: it stops the run, not the app — the step in flight reaches its results, the hypotheses get checked, the conclusion is printed, and only then does the work stand down. A second press leaves. On macOS `Cmd+C` copies a selection; on Linux use `Ctrl+Shift+C` (also available on macOS). Mouse release also auto-copies by default, covering terminals that intercept `Cmd+C`. Grey process lines fold into one line and open with `Ctrl+E`, Enter or a click; on a failure they open themselves. A double click selects a word.

**Session.** A daemon on a local unix socket: work survives a closed terminal, a second client or the TUI screen (`Ctrl-D`) attaches to the stream, answers the agent and approves steps. Socket 0600, read-only clients, the shared access table decides.

**Remote daemon.** `attach --ssh host` works against a daemon on another machine through its forwarded socket; permissions stay on the far side.

**Local tools.** On the operator's own machine `samurai` runs installed tools natively, without a shell: the executable and argv come from a reviewed catalogue recipe, while scope and approvals stay mandatory. `samurai tool capabilities` reports the environment and the binaries it finds without changing anything; a missing tool is installed from its recipe — `tool provision <id> --dry-run` prints the platform, package, commands, privilege and healthcheck and changes nothing, the install takes its own approval (`sudo -n`, no password through the model) and a tool is never ready without a passing healthcheck. A second install is a no-op, a failure needs a new run. The model only names a `tool_id`: no package names, no install commands. Details in [`md/local-tools.md`](md/local-tools.md).

**Offline mode.** `--offline` on an operation refuses remote models and tools that need the internet; the refusal carries a reason and comes before the attempt, `offline check` lists what is refused.

**Browser view.** `samurai web <op>` — summary, journal, plan, findings, report downloads. `127.0.0.1` only, one-off token in the link, no writes.

**No model needed.** `samurai discover <targets>` runs ports, probe, templates: a deterministic chain with no key and no model call, for CI and offline work. `samurai doctor` checks the environment (docker, directory permissions, images, keys) and prints the install command for your OS.

**Runs.** `samurai run "<name>" --mode … --include … --task … --model …` creates the operation, the plan and works it to the end; `--detach` leaves it with the daemon. A preflight checks reachability, `--fallback` names a second model. New operations default to the persistent engine writer (scheduler shadow), resolved once from `agent.exploration_mode`/`agent.scheduler_mode` and persisted per operation; `run` or `operation create --exploration-mode legacy|shadow|engine --scheduler-mode shadow|ranked` overrides it, and structured planning requires a verified OpenAI-compatible structured-output route. `operation explore <id> --to engine --expected-epoch <n>` is the explicit stopped/drained migration path—restart or another command's flag never changes an existing operation's writer. `settings set agent.exploration_mode legacy|shadow` rolls back the default for new operations and blocks new engine dispatch without rewriting existing operations; `agent.scheduler_mode=ranked` is the opt-in A/B scheduler that only reorders existing ready intents. In engine operations, a new finding queues a system verification intent executed by a separate verification worker: only independently reproduced findings become validated, refuted ones become false positives, and blocked/inconclusive checks stay visible blockers. Applicable methodology cells are planned within the open-intent cap, close on evidence, scoped negatives or an explicit operator waiver (`operation waive-coverage`), and block engine completion while unresolved; workers keep all parent facts and old continuations without enlarging the compact prompt frontier. Goal-driven TUI turns for engine operations run the same persisted driver in a background worker thread, keep running when their tab is hidden, route follow-up requests through operator intents and share guarded goal completion with CLI/Swarm; `eval bench --exploration-mode legacy|engine` measures the chosen TUI or CLI adapter.

**Reports and export.** Markdown, JSON, HTML, PDF and an operation dossier built only from validated findings, secret redaction, NDJSON journal export, CALDERA and VECTR campaign export.

**Autonomy.** The agent picks the step inside the plan, including the impact grade; outside it are the rails: scope, risk classes, approvals, subagents on tasks, campaign memory, lessons from closed findings, skills the agent learns from its own successful operations (gated before reuse), genes scored by eval, an evaluation harness, a headless mode for CI.

**Interface.** A TUI with a block-based feed: every tool run is a collapsible block with a status icon and the error in its header, click or Enter expands it; text is selectable and copyable at any time (`Cmd+C` / `Ctrl+Shift+C`); task, finding, artifact and approval ids are clickable — an inline summary first, Enter opens the full detail screen. Model, provider and reasoning sit beside the composer; the status bar keeps the turn clock, current tool, context and notices, with detailed usage and engine status under F2 (also `/status`). `Ctrl+W` closes a tab without deleting the operation; permanent deletion needs explicit confirmation. Journal, plan, findings and access tabs, an action palette, boards and a key overlay; RU/EN; five themes; rebindable keys. A CLI with a stable exit-code contract.

</details>

## How it works

1. An operation fixes the mode, the goal and the scope.
2. A plan breaks the work into tasks with dependencies and gates.
3. The agent proposes steps; anything above R0 waits for approval.
4. A tool runs in a container, the proxy cuts anything out of scope.
5. A result becomes an artifact with a hash and a traffic pair.
6. A finding climbs the impact ladder only with evidence.
7. A report is assembled from what is confirmed.

Implementation detail and limits: [`md/capabilities.md`](md/capabilities.md) and [`md/threat-review-security-tools.md`](md/threat-review-security-tools.md).

## Documentation

- [`md/local-tools.md`](md/local-tools.md) — local tools, installation and its limits.
- [`md/optin-platform-checks.md`](md/optin-platform-checks.md) — manual checks on live platforms.
- [`md/requirements.md`](md/requirements.md) — requirements.
- [`md/development-plan.md`](md/development-plan.md) — stages, acceptance criteria, status.
- [`md/threat-review-security-tools.md`](md/threat-review-security-tools.md) — per-tool review and residual risks.
- [`md/compatibility.md`](md/compatibility.md) — compatibility and release signature verification.
- [`md/capabilities.md`](md/capabilities.md) — the full capability list and operator commands.
- [`SECURITY.md`](SECURITY.md) — how to report a vulnerability.
- [`Agent.md`](Agent.md) — development handoff.

## Follow the project

If this approach is useful to you, **star the repository** to follow new releases and help other security practitioners discover it. Feedback and contributions are welcome through [issues](https://github.com/0nlyr00t/Samurai-AI/issues) and pull requests.

## License

Apache-2.0 — see [`LICENSE`](LICENSE). Use, forking and contributions are allowed under its terms; the patent grant is included.

## Status

Actively developed and local-first. Remote daemon access over SSH and manifest-based plugins are supported.

## Authorized use

Authorized security research only: CTF/HTB, bug bounty within program rules, red team with explicit permission from the system owners. Stay inside the agreed scope.
- attack stage rail, access/secret blocks, model-owned turn checklist

---
name: deploy
description: Deploy an app to Coolify (project "Aadi SaaS Platform", separate staging and live apps and databases). Use when the user types /deploy new <app>, /deploy edit <app>, /deploy <app> <staging|live>, or /deploy <app> <env> --dry-run, or asks to deploy an app to Coolify. The session that runs it orchestrates the coolify-deployer agent and relays every gate to the user.
---

# Deploy

You orchestrate one deploy job. The `coolify-deployer` agent does the work; you start it,
show the user what it asks, pass their replies back verbatim, and never answer or approve
for them. You never call the Coolify API yourself.

## Commands

| Command | Mode | What happens |
|---|---|---|
| `/deploy new <app> [repo link]` | `new` | One short question, one summary to approve, then saved to `deploy/apps/<app>.json` |
| `/deploy edit <app>` | `edit` | Same questions, current answers shown as defaults |
| `/deploy <app> staging` | `deploy` | Plan -> D1 -> apply -> deploy -> verify (staging deploys without asking when the source is a GitHub App) |
| `/deploy <app> live` | `deploy` | Same, and live always asks D3 before deploying |
| `/deploy <app> <env> --dry-run` | `dry-run` | Plan only. Nothing is changed |

Every run writes one line per step (plus upload, import and deploy status) to
`deploy/jobs/<job-id>/progress.log`. The user watches it live in a second PowerShell window
with `Get-Content ... -Wait`, which costs no tokens; chat only shows the gates and the result.

If `deploy/apps/<app>.json` is missing, a `deploy` or `dry-run` run starts with the intake.
`<env>` must be `staging` or `live`; anything else, ask the user which one they mean.

Run it from the factory-agents folder (the one with the `.env` holding `COOLIFY_URL` and
`COOLIFY_TOKEN`). If there is no `.env` here or above, ask the user where it is before
starting.

## Gates

| Gate | The user approves or answers | Next |
|---|---|---|
| Q | One message: repo link, domains, backup file, settings file (only what was not given) | The agent detects the rest |
| D0 | One summary of everything (given, fixed and detected), approved once | Answers saved to `deploy/apps/<app>.json` |
| UPLOAD | They uploaded the backup file (reply DONE) | The file is checked |
| D1 | The plan (and its dry-run output) | Apply |
| D2 | Loading data into a database that already has data (a backup was taken first) | Restore |
| VARIABLES | Empty variables were filled in Coolify (reply DONE) | Checked again |
| D3 | Deploying live (or staging with a deploy key source) | Deploy |

Approval is a reply that only says yes (`APPROVED`, "yes", "go ahead", "looks good").
Anything else is an answer or feedback, passed to the agent verbatim. `STOP` leaves the
job where it is. Silence or your own judgement is never approval.

## Steps

1. **Create the job.** `mkdir -p deploy/jobs`, take the next 3-digit number after the
   highest folder in `deploy/jobs/` and make `deploy/jobs/<nnn>-<app>-<env or mode>/`
   (no `-p`; if it exists, take the next number).
2. **Start the agent.** Spawn `coolify-deployer` **with the name
   `deploy-<job-id>`** and the prompt:
   `Job folder: <absolute path>. App: <app>. Environment: <env or none>. Mode: <mode>.`
3. **Live view without tokens.** Right after starting the agent, give the user this once
   (PowerShell, in this folder) so they can watch every step live in another window:
   `Get-Content "deploy\jobs\<job-id>\progress.log" -Wait`
   Do not poll or relay `progress.log` yourself: it costs tokens. Wait for the agent.
4. **Loop.** When it finishes, read the first line of `<job folder>/status.md`.
   - `STATUS: NEEDS_INPUT`: show the user `## Ask` and `## Next` in plain words (tables
     as tables). For gate UPLOAD, tell them they can drag the file into this window.
     Wait for their real reply. Never answer the agent yourself and never start a fork or
     a second agent to pass a reply on. Resume the agent with `SendMessage` to `deploy-<job-id>`,
     passing the reply verbatim. If the resume fails, spawn a fresh `coolify-deployer`
     with the same prompt plus `Continue from state.md. User reply: <reply>`.
   - `STATUS: BLOCKED`: show `## Blocked` and stop. Nothing more runs.
   - `STATUS: DONE`: show `## Result`. After `new`/`edit`, tell the user the next
     command: `/deploy <app> staging --dry-run`.
5. Keep your own messages short: at a gate show only `## Ask` and `## Next`; at the end
   show `## Result` and the last 10 lines of `progress.log`.

Never paste secrets into chat and never ask the user for them. If the user types a
password or token anyway, tell them not to and to rotate it; do not pass it on.

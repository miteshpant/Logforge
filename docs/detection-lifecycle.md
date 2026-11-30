# Detection lifecycle

A rule earns its way to paging someone:

```
draft ──► testing ──► staged ──► enabled
  ▲          │           │          │
  └──────────┴───────────┴──► disabled (and back to draft or testing)
```

| Stage | What the rule does | To get here |
|---|---|---|
| draft | nothing | where a rule is worked on |
| testing | nothing | an **owner**, and its **fixtures pass** the same gate as a new or git-synced rule |
| staged | runs on live events; what it matches is **counted per day, not raised** | a **backtest** in the last 7 days (`POST /v1/security/rules/{id}/backtest`) |
| enabled | alerts | from staged, once its staged counts show the noise is acceptable |
| disabled | nothing | from any stage |

An enabled rule can go back to staged to be watched again. A rule with no
lifecycle record is enabled, so every rule that existed before keeps
alerting.

## Owner, review date and history

Every rule that has left draft has an **owner**, and can have a **review
date**. `PUT /v1/security/rules/{id}/lifecycle/owner` changes them without
changing the stage. Every change is kept with who made it, the stage and a
note: transitions, owner changes, and each backtest with its result. The
evidence for a move is stored with it: "fixtures passed", or the backtest it
relied on.

## On the Rules page

![Rule lifecycle](images/rule-lifecycle.png)

Security → Detection Rules shows a count per stage above the list, along
with how many reviews are due. Each rule that isn't enabled has a stage
badge. The branch button on a row opens the rule's lifecycle:

- its stage, owner and review date;
- its staged matches per day;
- the moves allowed from its stage;
- **Backtest**, which replays the last 7 days and can take up to three
  minutes on a busy tenant;
- **Save owner**;
- its history.

When a gate refuses a move, the panel shows the reason, for example that
the rule needs an owner or a recent backtest.

## API

| | |
|---|---|
| `GET /v1/security/rules/lifecycle` | every rule with a lifecycle: stage, owner, review date, staged matches over 14 days, `reviews_due` (review date passed), counts per stage |
| `GET /v1/security/rules/{id}/lifecycle` | the rule's stage, owner, review date, full history and staged matches over 30 days |
| `POST /v1/security/rules/{id}/lifecycle` | `{"stage": "...", "owner"?, "review_by"?, "note"?}`. If a move isn't allowed or its gate fails, the answer is 422 with the reason. |
| `PUT /v1/security/rules/{id}/lifecycle/owner` | `{"owner", "review_by"?, "note"?}` |

Reading needs `security:read`, changing needs `security:write`.

## How it runs

The detection engine asks, for each match, what the rule's stage is. The
answer is cached for 30 seconds per tenant, so a change takes effect within
30 seconds.

- **Enabled:** the alert is published as before.
- **Staged:** the match is added to a per-day count in
  `rule_staged_matches_mt`. Counts are written every 30 seconds, and within
  30 seconds of the first match of a burst even if no further match comes. A
  worker that stops loses up to 30 seconds of them.
- **Other stages:** the match is dropped.

If the lifecycle tables can't be read, rules alert: an alert is never lost
to the lifecycle. Migration 048.

## Tested

`tests/test_rule_lifecycle_live.py` (also run in CI against ClickHouse)
covers:

- every gate: no owner, fixtures that don't fire, no recent backtest, a
  backtest older than 7 days;
- the allowed moves;
- the engine counting a staged rule's matches, dropping a draft's, and
  alerting on a rule with no lifecycle;
- the whole flow through the API: disabled → draft → testing (fixtures) →
  backtest → staged (three counted matches) → owner changed → enabled.
  The history lists every step with who made it;
- staged counts being written when no later match comes.

`apps/ui/tests/35-rule-lifecycle.spec.ts` goes through the same steps on the
Rules page:

1. the owner gate's refusal;
2. a backtest;
3. staging with a note;
4. the badge and count in the list;
5. enabling the rule again.

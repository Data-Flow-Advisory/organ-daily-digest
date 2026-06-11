# organ-daily-digest

A pure decision organ that decides **which recurring digest subscriptions are
due to send right now**, in each recipient's local timezone.

## Overview

This organ implements the **pure organ contract** from the Data-Flow-Advisory
orchestrator. It extracts the scheduling decision from discovery-engine
`app/services/daily_digest.py` (`is_subscription_due` + the dispatch loop in
`send_due_digests`) and strips every side effect — no database, no Claude
synthesis, no mailer, no template rendering.

- **Input**: a snapshot of digest subscriptions + a reference instant.
- **Decision**: which subscriptions are *due* to dispatch now, which are
  *skipped* (and the reason for each).
- **Output**: structured dispatch lists with a rationale and a confidence
  metric.
- Deterministic (given `now_utc`), side-effect-free, stdlib-only.
- Fail-safe: empty/missing state returns a valid `unknown` response rather
  than raising.

It deliberately covers ONLY the schedule decision. Building and sending the
digest body (which needs DB reads, Claude, a Flask request context and the
Gmail mailer) is impure and stays in the host service. An orchestrator runs
this organ to get the dispatch list, then hands each due subscription to the
impure builder.

## Signature

```python
def decide(state: dict, context: dict) -> dict:
    """Decide which digest subscriptions are due to send right now.

    Args:
        state:   {"subscriptions": [<subscription dict>, ...]}
                 (a bare list of subscriptions is also accepted)
        context: {"now_utc": "<ISO-8601>"}  # injected for determinism
                 {"default_send_time": "HH:MM"}  # optional, defaults 09:00

    Returns:
        {
            "output": {
                "due":     [<decision>, ...],
                "skipped": [<decision>, ...],
                "overall": "due" | "idle" | "unknown",
                "summary": {"due", "skipped", "subscriptions", "malformed"},
                "now_utc": "<ISO-8601 anchor>"
            },
            "rationale": "...",
            "self_metric": {"confidence": 0.0-1.0}
        }
    """
```

## Subscription format

Each subscription dict mirrors the `DigestSubscription` row the source
service iterates:

```json
{
  "id": 1,
  "scope": "global_activity",
  "recipient_email": "jules@dataflowadvisory.com",
  "enabled": true,
  "timezone": "Europe/London",
  "send_time_local": "07:00",
  "last_sent_at": "2026-06-10T06:05:00"
}
```

- `enabled` (bool) — a disabled subscription is never due.
- `timezone` (IANA name) — unknown names fall back to UTC (flagged malformed).
- `send_time_local` (`HH:MM`) — bad values default to `09:00` (flagged).
- `last_sent_at` (ISO-8601, naive = UTC) — `null`/missing means never sent.

## Decision rules (preserved from the source service)

A subscription is **due** when, in the recipient's local timezone:

1. `enabled` is true, AND
2. current local time ≥ `send_time_local`, AND
3. `last_sent_at` projects to a **prior local day** — or it was never sent.

Otherwise it is **skipped** with a stable `reason`:

| reason | meaning |
|--------|---------|
| `disabled` | `enabled` is false / missing |
| `before_send_time` | local time hasn't reached `send_time_local` |
| `already_sent_today` | last send was earlier the same local day |
| `never_sent` | due — no `last_sent_at` recorded |
| `new_local_day` | due — last send was a prior local day |
| `malformed_record` | `last_sent_at` couldn't be parsed (won't re-send) |

The timezone projection matters: a 23:00 UTC send for an `Australia/Sydney`
recipient is "this morning" in Sydney, so the organ does not re-send it — the
exact bug the source code comments warn about.

## Return value

### `output`

- **due** / **skipped** (lists): per-subscription decision dicts, each with at
  least `id`, `scope`, `recipient_email`, `due` (bool) and `reason`. Due/
  skipped lists are sorted by `id` for a stable dispatch order (the source
  iterates non-deterministic DB order).
- **overall**: `"due"` if any subscription is due, `"idle"` if subscriptions
  exist but none are due, `"unknown"` if no subscriptions were supplied.
- **summary**: counts (`due`, `skipped`, `subscriptions`, `malformed`).
- **now_utc**: the instant the decision was anchored to.

### `rationale`

Human-readable explanation, e.g. `"DUE: 1 of 3 subscription(s) ready to send
now (scopes: global_activity). 2 skipped."`

### `self_metric`

- **confidence** (0.0–1.0): high (≈0.95) with a deterministic `now_utc` and
  well-formed records; reduced when `now_utc` is absent (clock-anchored, a
  subscription could sit on a send boundary) or when records are malformed
  (timezone/HH:MM/last_sent_at fallbacks engaged). Floored at 0.1.

## Usage

```python
from organ import decide

state = {"subscriptions": [
    {"id": 1, "scope": "global_activity",
     "recipient_email": "jules@dataflowadvisory.com",
     "enabled": True, "timezone": "Europe/London",
     "send_time_local": "07:00", "last_sent_at": "2026-06-10T06:05:00"},
]}

result = decide(state, {"now_utc": "2026-06-11T09:30:00+00:00"})

print(result["output"]["overall"])          # "due"
print(result["self_metric"]["confidence"])  # 0.95
for d in result["output"]["due"]:
    print(d["scope"], "->", d["recipient_email"], f"({d['reason']})")
```

There is also a thin boolean predicate mirroring the source helper:

```python
from organ import is_subscription_due
is_subscription_due(subscription, now_utc="2026-06-11T09:30:00+00:00")  # -> bool
```

## Examples

See `samples/`:

- `all_due_state.json` — every subscription due.
- `none_due_state.json` — all skipped (already sent / before time / disabled).
- `mixed_state.json` — a realistic mix.
- `usage_example.py` — runnable demo (anchored to a fixed instant).

```bash
cd samples/
python usage_example.py
```

## Tests

```bash
python -m pytest test_organ.py -v
# or
python test_organ.py
```

Coverage:

- Pure-function contract (deterministic given `now_utc`, same input → same
  output)
- Return shape (`output`, `rationale`, `self_metric.confidence`)
- Empty-state fail-safe
- Due / skipped classification for every reason
- Timezone projection (Sydney late-UTC send, London BST before-time)
- Malformed-record handling (bad tz, bad HH:MM, unparseable `last_sent_at`)
- Confidence behaviour

## Design decisions

### Why only the schedule decision?

`daily_digest.py` interleaves a pure scheduling decision with heavily impure
work (cross-tenant DB queries, GitHub API calls, Claude synthesis, Jinja
rendering, the Gmail mailer). Only the *when-to-send* decision is a pure
function of the subscription records + the clock — so that is what this organ
isolates. The orchestration pattern is:

1. Orchestrator gathers subscription rows → feeds them here.
2. This organ returns the due list + confidence.
3. Parent system dispatches each due subscription to the impure builder.

### The single point of non-determinism

Reading "now" from the wall clock is the only impurity, and it is isolated in
`_resolve_now`. Pass `context["now_utc"]` to make the organ fully
deterministic (and to backtest a schedule for any instant). Confidence is
shaded down slightly when the clock is read directly, signalling the
boundary-condition ambiguity to the parent.

### Stdlib-only

Imports are limited to `datetime`, `zoneinfo` and `typing` — no third-party
dependencies, Python 3.9+ (for `zoneinfo`).

## Integration with orchestrator

- **Input**: orchestrator feeds the subscription snapshot from
  `DigestSubscription` rows.
- **Decision**: this organ ranks/filters to the due set with a confidence.
- **Output**: parent (worker tick / Godmode) dispatches due subscriptions and
  can escalate low-confidence cases (e.g. malformed records) to a human.

## License

Part of Data-Flow-Advisory platform. See parent repo for license.

---

**Source**: extracted from `discovery-engine/app/services/daily_digest.py`
**Organ format**: Pure orchestrator contract
**Python**: 3.9+

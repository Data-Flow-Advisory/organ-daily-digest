"""Daily Digest Dispatch Decision Organ — Pure organ per orchestrator CONTRACT.

This organ decides, for a set of recurring digest subscriptions, which ones
are *due to send right now* in each recipient's local timezone. It extracts
the pure scheduling decision from discovery-engine
``app/services/daily_digest.py`` (``is_subscription_due`` + the dispatch loop
in ``send_due_digests``) and strips every side effect: no database, no Claude
synthesis, no mailer, no template rendering.

Pure: no side effects, deterministic (given ``now_utc``), stdlib-only.

Signature: decide(state: dict, context: dict) -> dict
Returns: {output, rationale, self_metric} with self_metric.confidence required.

Scheduling rules (preserved verbatim from the source service):

* A subscription is considered only when ``enabled`` is true.
* It is due when the recipient's *current local time* has reached or passed
  its ``send_time_local`` (``HH:MM``, defaulting to 09:00 on parse error)
  AND ``last_sent_at`` (naive UTC) projects to a *prior local day* in the
  recipient's timezone — or has never been sent.
* All timezone math goes through :mod:`zoneinfo` (Python 3.9+ stdlib). An
  unknown timezone name falls back to UTC, mirroring the source.
"""
from datetime import datetime, time as dt_time, timezone
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo


# Reasons a subscription is due / not due. Stable tokens so an orchestrator
# can branch on them without parsing prose.
REASON_DISABLED = "disabled"
REASON_BEFORE_SEND_TIME = "before_send_time"
REASON_ALREADY_SENT_TODAY = "already_sent_today"
REASON_NEVER_SENT = "never_sent"
REASON_NEW_LOCAL_DAY = "new_local_day"
REASON_BAD_RECORD = "malformed_record"


def decide(state: Dict[str, Any], context: Dict[str, Any]) -> Dict[str, Any]:
    """Decide which digest subscriptions are due to send right now.

    Args:
        state: ``{"subscriptions": [<subscription dict>, ...]}``. Each
            subscription dict carries (at minimum):
              - ``enabled`` (bool)
              - ``timezone`` (IANA name, e.g. "Europe/London")
              - ``send_time_local`` ("HH:MM"; defaults to "09:00")
              - ``last_sent_at`` (ISO-8601 naive-UTC string, or null/None)
              - ``id`` / ``scope`` / ``recipient_email`` (optional, echoed back)
            ``state`` may also be passed as a bare list of subscriptions.
            Empty / missing yields a valid fail-safe response.
        context: Optional ``{"now_utc": "<ISO-8601>"}`` injected for
            determinism + testability (production callers may omit it, in
            which case the current UTC clock is read once). May also carry
            ``{"default_send_time": "HH:MM"}`` to override the 09:00 default.

    Returns:
        {
            "output": {
                "due":     [<decision>, ...],   # ready to dispatch now
                "skipped": [<decision>, ...],   # not due (with reason)
                "overall": "due" | "idle" | "unknown",
                "summary": {"due": N, "skipped": N, "subscriptions": N,
                            "malformed": N},
                "now_utc": "<ISO-8601 the decision was anchored to>"
            },
            "rationale": "...",
            "self_metric": {"confidence": 0.0-1.0}
        }
    """
    subscriptions = _extract_subscriptions(state)

    now_utc = _resolve_now(context)

    if not subscriptions:
        return {
            "output": {
                "due": [],
                "skipped": [],
                "overall": "unknown",
                "summary": {
                    "due": 0,
                    "skipped": 0,
                    "subscriptions": 0,
                    "malformed": 0,
                },
                "now_utc": now_utc.isoformat(),
            },
            "rationale": "No subscriptions provided; nothing to dispatch.",
            "self_metric": {"confidence": 0.3},
        }

    default_send_time = _parse_hhmm(
        (context or {}).get("default_send_time", "09:00")
    )

    due: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    malformed = 0

    for index, sub in enumerate(subscriptions):
        decision = _evaluate(sub, now_utc, default_send_time, index)
        if decision.get("malformed"):
            malformed += 1
        if decision["due"]:
            due.append(decision)
        else:
            skipped.append(decision)

    # Deterministic ordering: due items sorted by id then scope so the
    # dispatch order is stable across calls (the source iterates DB order,
    # which is non-deterministic — we improve on it).
    due.sort(key=_sort_key)
    skipped.sort(key=_sort_key)

    overall = "due" if due else "idle"
    rationale = _build_rationale(due, skipped, malformed, len(subscriptions))
    confidence = _compute_confidence(
        len(subscriptions), malformed, context
    )

    return {
        "output": {
            "due": due,
            "skipped": skipped,
            "overall": overall,
            "summary": {
                "due": len(due),
                "skipped": len(skipped),
                "subscriptions": len(subscriptions),
                "malformed": malformed,
            },
            "now_utc": now_utc.isoformat(),
        },
        "rationale": rationale,
        "self_metric": {"confidence": confidence},
    }


# ---------------------------------------------------------------------------
# Core per-subscription evaluation
# ---------------------------------------------------------------------------

def _evaluate(
    sub: Dict[str, Any],
    now_utc: datetime,
    default_send_time: dt_time,
    index: int,
) -> Dict[str, Any]:
    """Decide a single subscription. Returns a decision dict.

    Mirrors ``daily_digest.is_subscription_due`` exactly, including its
    fail-soft fallbacks (bad timezone → UTC, bad HH:MM → 09:00). Never
    raises — a malformed record is flagged and treated as not-due.
    """
    base = {
        "id": sub.get("id"),
        "scope": sub.get("scope"),
        "recipient_email": sub.get("recipient_email"),
        "index": index,
    }

    if not isinstance(sub, dict):
        return {**base, "due": False, "reason": REASON_BAD_RECORD,
                "malformed": True}

    if not sub.get("enabled", False):
        return {**base, "due": False, "reason": REASON_DISABLED}

    tz_name = sub.get("timezone") or "UTC"
    tz, tz_ok = _resolve_zone(tz_name)
    local_now = now_utc.astimezone(tz)

    raw_send_time = sub.get("send_time_local")
    if raw_send_time:
        send_time, send_ok = _parse_hhmm_checked(raw_send_time)
    else:
        send_time, send_ok = default_send_time, True

    malformed = (not tz_ok) or (not send_ok)

    if local_now.time() < send_time:
        return {
            **base,
            "due": False,
            "reason": REASON_BEFORE_SEND_TIME,
            "local_now": local_now.isoformat(),
            "send_time_local": send_time.strftime("%H:%M"),
            "timezone": tz_name,
            **({"malformed": True} if malformed else {}),
        }

    last_sent_at = sub.get("last_sent_at")
    if not last_sent_at:
        return {
            **base,
            "due": True,
            "reason": REASON_NEVER_SENT,
            "local_now": local_now.isoformat(),
            "timezone": tz_name,
            **({"malformed": True} if malformed else {}),
        }

    last_local = _project_last_sent(last_sent_at, tz)
    if last_local is None:
        # Unparseable last_sent_at: treat as malformed but, matching the
        # spirit of the source (a sent record exists), do NOT re-send.
        return {
            **base,
            "due": False,
            "reason": REASON_BAD_RECORD,
            "malformed": True,
            "timezone": tz_name,
        }

    if last_local.date() < local_now.date():
        return {
            **base,
            "due": True,
            "reason": REASON_NEW_LOCAL_DAY,
            "local_now": local_now.isoformat(),
            "last_sent_local": last_local.isoformat(),
            "timezone": tz_name,
            **({"malformed": True} if malformed else {}),
        }

    return {
        **base,
        "due": False,
        "reason": REASON_ALREADY_SENT_TODAY,
        "local_now": local_now.isoformat(),
        "last_sent_local": last_local.isoformat(),
        "timezone": tz_name,
        **({"malformed": True} if malformed else {}),
    }


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------

def _extract_subscriptions(state: Any) -> List[Dict[str, Any]]:
    """Accept either ``{"subscriptions": [...]}`` or a bare list."""
    if isinstance(state, dict):
        subs = state.get("subscriptions")
    elif isinstance(state, list):
        subs = state
    else:
        subs = None
    if not isinstance(subs, list):
        return []
    return [s for s in subs if isinstance(s, dict)]


def _resolve_now(context: Optional[Dict[str, Any]]) -> datetime:
    """Resolve the reference 'now' as a tz-aware UTC datetime.

    Prefers ``context["now_utc"]`` (ISO-8601) for deterministic operation.
    Falls back to the wall clock when absent — the single, documented point
    of non-determinism, isolated here so the rest of the organ stays pure.
    """
    raw = (context or {}).get("now_utc")
    if raw:
        parsed = _parse_iso_utc(raw)
        if parsed is not None:
            return parsed
    return datetime.now(timezone.utc)


def _parse_iso_utc(value: str) -> Optional[datetime]:
    """Parse an ISO-8601 string into a tz-aware UTC datetime.

    Naive inputs are interpreted as UTC (the app stores naive-UTC). A
    trailing 'Z' is tolerated. Returns None on parse failure.
    """
    if not isinstance(value, str):
        return None
    text = value.strip().replace("Z", "+00:00") if value.endswith("Z") else value
    try:
        dt = datetime.fromisoformat(text)
    except (ValueError, TypeError):
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _resolve_zone(tz_name: str) -> Tuple[ZoneInfo, bool]:
    """Return ``(ZoneInfo, ok)``. Unknown names fall back to UTC, ok=False."""
    try:
        return ZoneInfo(tz_name), True
    except Exception:
        return ZoneInfo("UTC"), False


def _parse_hhmm(value: str) -> dt_time:
    """Parse ``HH:MM`` into a ``time``; default 09:00 on any error."""
    parsed, _ = _parse_hhmm_checked(value)
    return parsed


def _parse_hhmm_checked(value: Any) -> Tuple[dt_time, bool]:
    """Parse ``HH:MM`` → ``(time, ok)``. ``ok=False`` means default used."""
    try:
        hh, mm = str(value).split(":", 1)
        hh_i, mm_i = int(hh), int(mm)
        if 0 <= hh_i <= 23 and 0 <= mm_i <= 59:
            return dt_time(hour=hh_i, minute=mm_i), True
    except (ValueError, AttributeError):
        pass
    return dt_time(hour=9, minute=0), False


def _project_last_sent(
    last_sent_at: Any, tz: ZoneInfo
) -> Optional[datetime]:
    """Project a naive-UTC ``last_sent_at`` into the recipient's timezone.

    Returns None when the value can't be parsed.
    """
    parsed = _parse_iso_utc(last_sent_at) if isinstance(last_sent_at, str) else None
    if parsed is None:
        return None
    return parsed.astimezone(tz)


def _sort_key(decision: Dict[str, Any]) -> Tuple[int, str, int]:
    """Stable sort key: numeric id first (None last), then scope, then index."""
    raw_id = decision.get("id")
    if isinstance(raw_id, int):
        id_bucket, id_val = 0, raw_id
    else:
        id_bucket, id_val = 1, 0
    scope = decision.get("scope") or ""
    return (id_bucket, str(scope), id_val if id_bucket == 0 else decision.get("index", 0))


def _build_rationale(
    due: List[Dict[str, Any]],
    skipped: List[Dict[str, Any]],
    malformed: int,
    total: int,
) -> str:
    """Human-readable explanation of the dispatch decision."""
    if due:
        scopes = ", ".join(
            sorted({str(d.get("scope") or "?") for d in due})
        )
        msg = (
            f"DUE: {len(due)} of {total} subscription(s) ready to send now "
            f"(scopes: {scopes}). {len(skipped)} skipped."
        )
    else:
        msg = (
            f"IDLE: 0 of {total} subscription(s) due right now; "
            f"{len(skipped)} skipped (before send time or already sent today)."
        )
    if malformed:
        msg += (
            f" {malformed} record(s) had a bad timezone, send time or "
            f"last_sent_at and were handled fail-soft."
        )
    return msg


def _compute_confidence(
    total: int, malformed: int, context: Optional[Dict[str, Any]]
) -> float:
    """Confidence in the dispatch decision.

    Higher when: a deterministic ``now_utc`` was supplied and all records are
    well-formed. Lower when: records are malformed (fallbacks engaged) or the
    decision was anchored to the live clock (slight ambiguity near a send
    boundary).
    """
    if total == 0:
        return 0.3

    base = 0.95
    if not (context or {}).get("now_utc"):
        # Anchored to wall clock — a subscription could be right on its
        # send-time boundary; shade confidence down slightly.
        base -= 0.1

    if malformed:
        # Each malformed record erodes confidence, floored so we stay
        # actionable.
        base -= min(0.5, 0.15 * malformed)

    return round(max(0.1, min(1.0, base)), 2)


# ---------------------------------------------------------------------------
# Convenience: single-subscription predicate (mirrors the source helper)
# ---------------------------------------------------------------------------

def is_subscription_due(
    subscription: Dict[str, Any],
    now_utc: Optional[str] = None,
) -> bool:
    """Pure boolean predicate for one subscription, mirroring
    ``daily_digest.is_subscription_due``. Thin wrapper over :func:`decide`.
    """
    result = decide(
        {"subscriptions": [subscription]},
        {"now_utc": now_utc} if now_utc else {},
    )
    return result["output"]["summary"]["due"] == 1

# ── steps `delivery_failed` / `finalize_failed` (payments-webhook) ──────────
# The delivery was already acked, so Stripe will not retry: end the run FAILED
# so it is visible, and leave payment_events/{event_id} pending for
# muno/playbooks/payments-replay (docs/architecture/payments-stripe.md, Webhook failures).
import json
_f = failure if isinstance(failure, dict) else {}
if isinstance(failure, str):
    try:
        _f = json.loads(failure)
    except Exception:
        _f = {}
raise RuntimeError("stripe webhook %s not handled at %s (%s, pending_recorded=%s); payments-replay retries it"
                   % (_f.get("event_id"), _f.get("stage") or "handle", _f.get("error"), _f.get("pending_recorded")))

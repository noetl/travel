# ── step `handle_event` (payments-webhook): entry ───────────────────────────
# One verified delivery, or a hand replay of one known event id. Draining
# payment_events is NOT reachable from this caller-callable playbook: that is
# muno/playbooks/payments-replay (replay.py), restricted to the scheduler.
result = _deliver(_text(event_id))

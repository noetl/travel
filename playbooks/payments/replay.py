# ── step `replay_next` (payments-replay): drain one pending webhook event ────
# SYSTEM ONLY. A scheduler executes muno/playbooks/payments-replay with no
# workload of its own; the run takes the payment_events record that failed
# longest ago and sends it through the webhook handler -> finalize -> check
# path. The scan uses the service account's Firestore access and finalizes as
# the checkout's own uid, so it must not be reachable by a traveller.
#
# AUTHORIZATION is the same identity the owner-only actions use: `uid` is the
# caller, and behind the gateway it is overwritten with the session's verified
# Auth0 subject (the `_owned` check in run.py relies on the same thing). Only a
# subject listed in REPLAY_SYSTEM_UIDS may run a replay. It is a CONSTANT, not
# workload (a workload allowlist would be caller-controlled), and it ships
# EMPTY, so every caller is refused until the owner adds the scheduler's
# principal (e.g. its Auth0 machine-to-machine subject) and re-registers
# (docs/architecture/payments-stripe.md, go-live checklist).
#
# The result is counts and ids only (replay_view.py): no checkout view, title,
# amount or provider reference of somebody else's checkout.
REPLAY_SYSTEM_UIDS = ()


def _replay_authorized(caller):
    caller = _text(caller)
    return _uid_ok(caller) and caller in REPLAY_SYSTEM_UIDS


def _replay_once():
    if not _replay_authorized(globals().get("uid")):
        return dict(_err("replay", "forbidden", "replay is restricted to the payments scheduler identity"),
                    route="done")
    try:
        eid = _next_pending()
    except PaymentError as exc:
        # The scan itself failed (Firestore down, missing index): fail visibly.
        return _retry(_err("replay", exc.code, exc.message), "", exc.code, exc.message)
    if not eid:
        return dict(_ok("replay"), transition="nothing_pending", route="done")
    return _deliver(eid)


result = _replay_view(_replay_once())

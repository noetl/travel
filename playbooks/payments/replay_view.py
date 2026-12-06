# ── payments-replay result: counts and ids only ─────────────────────────────
# The replay acts on other users' checkouts, so its step results carry no
# checkout view (title, amounts, line items, provider references) and no free
# text: status, error code, ids, the checkout state and routing only.
# `finalize_uid` is kept on a finalize route: the next step needs it to run
# finalize as the checkout's owner.
REPLAY_VIEW_KEYS = ("status", "schema", "final", "error", "event_id", "checkout_id", "state",
                    "transition", "stage", "route", "retryable", "pending_recorded", "finalize_uid")


def _replay_view(full):
    full = _as_dict(full)
    out = {k: full[k] for k in REPLAY_VIEW_KEYS if k in full}
    out["action"] = "replay"
    if out.get("route") != "finalize":
        out.pop("finalize_uid", None)
    if "state" not in out and _as_dict(full.get("checkout")).get("state"):
        out["state"] = _as_dict(full.get("checkout")).get("state")
    out["replayed"] = 1 if out.get("event_id") else 0
    return out

# ── step `check_finalize` (payments-webhook): did the finalize child land? ───
# The finalize child is awaited (return_result), but its result shape depends
# on which child step answered (`run` or `settle`), so the checkout document is
# the authority: a checkout still `authorized` after the child returned was not
# finalized (the child failed before or at the claim, or timed out). That is a
# transient failure like any other: record payment_events/{id} pending and fail
# the run (`finalize_failed`). `booking` (claimed, not settled) with a child
# error is the same (the child crashed or timed out after its claim). `booking`
# without one may be the SPA's concurrent finalize: an existing record stays
# pending until a settled state. Any settled state resolves the record.
CHILD_ERROR_STATUSES = ("error", "failed", "failure", "timeout", "cancelled", "canceled")


def _child_error(value, depth=0):
    if depth > 4:
        return ""
    v = _as_dict(value)
    if _text(v.get("status")).lower() in CHILD_ERROR_STATUSES:
        return _text(v.get("error"), "child_error")[:100]
    for key in ("finalize", "result", "data", "output"):
        if key in v:
            found = _child_error(v[key], depth + 1)
            if found:
                return found
    return ""


def _check():
    h = _as_dict(handle)
    eid, cid = _text(h.get("event_id")), _text(h.get("checkout_id"))
    out = {"event_id": eid, "checkout_id": cid, "stage": "finalize", "route": "done"}
    if not CHECKOUT_ID_RE.match(cid):
        raise PaymentError("internal", "finalize routed without a checkout id")
    doc, _ut = _get_checkout(cid)  # store_unavailable raises: retried below
    state = (doc or {}).get("state")
    child_error = _child_error(finalize_result)
    out.update(state=state, child_error=child_error)
    if doc is None or state == "authorized":
        code = "finalize_failed" if child_error else "finalize_incomplete"
        message = "checkout %s still %s after the finalize child (%s)" % (cid, state, child_error or "no error")
        return _retry(dict(_err("webhook", code, message), **out), eid, code, message)
    if state == "booking" and child_error:
        # Claimed but not settled, and the child failed (crash, timeout after
        # the claim): nothing else will settle it if the SPA is gone. Keep the
        # record pending and fail the run; the replay re-runs finalize, whose
        # stuck check moves it to needs_review after STUCK_BOOKING_MS.
        code = "finalize_unsettled"
        message = "checkout %s still booking after the finalize child failed (%s)" % (cid, child_error)
        return _retry(dict(_err("webhook", code, message), **out), eid, code, message)
    if state == "booking":
        # A finalize (the SPA's, or this child within STUCK_BOOKING_MS) still
        # owns the claim. Not a failure, but not settled either: a record a
        # failed run left stays pending (no attempt counted) for the next
        # replay; with no record (the usual case) this is a no-op.
        _defer_pending(eid, "booking")
        out["transition"] = "booking_in_progress"
        return dict(_ok("webhook"), **out)
    _resolve_pending(eid, "finalized:%s" % state)
    return dict(_ok("webhook"), **out)


try:
    result = _check()
except PaymentError as exc:
    result = _retry(dict(_err("webhook", exc.code, exc.message), stage="finalize"),
                    _text(_as_dict(handle).get("event_id")), exc.code, exc.message)
except Exception as exc:
    result = _retry(dict(_err("webhook", "internal", type(exc).__name__), stage="finalize"),
                    _text(_as_dict(handle).get("event_id")), "internal", type(exc).__name__)
result.setdefault("route", "done")

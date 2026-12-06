# ── payment_events/{event_id}: webhook deliveries pending replay ────────────
# The gateway acks a Stripe delivery once forwarded, so Stripe never redelivers.
# Any transient failure (handler or finalize child) writes the event id here as
# `pending`; muno/playbooks/payments-replay (a scheduler-driven, system-only
# playbook) picks the least recently failed one and runs it through the same idempotent
# path. After MAX_REPLAY_ATTEMPTS failures the record goes to `exhausted` (an
# ops alert, see docs/architecture/payments-stripe.md) so it stops being retried.
EVENT_ID_RE = re.compile(r"^evt_[A-Za-z0-9]{6,128}$")
PENDING_EVENTS = "payment_events/"
MAX_REPLAY_ATTEMPTS = 8
REPLAY_SCAN_LIMIT = 50


def _record_pending(eid, code, message):
    if not EVENT_ID_RE.match(eid):
        return False
    try:
        status, body = _fs_call("GET", PENDING_EVENTS + eid)
        prior = {k: _fs_decode(v) for k, v in _as_dict(body.get("fields")).items()} if status == 200 else {}
        attempts = _int(prior.get("attempts")) + 1
        now = _now_ms()
        status, _body = _fs_call("PATCH", PENDING_EVENTS + eid, body={"fields": {
            k: _fs_encode(v) for k, v in {
                "event_id": eid,
                "state": "pending" if attempts < MAX_REPLAY_ATTEMPTS else "exhausted",
                "error": {"code": code, "message": _text(message)[:300]},
                "attempts": attempts,
                "first_failed_at_ms": _int(prior.get("first_failed_at_ms")) or now,
                "failed_at_ms": now}.items()}})
        return status == 200
    except Exception:
        return False


def _resolve_pending(eid, resolution):
    # Only touches a record a failed run left; a 404/precondition miss is the
    # usual case and is ignored.
    if not EVENT_ID_RE.match(eid):
        return
    try:
        _fs_call("PATCH", PENDING_EVENTS + eid,
                 query=[("currentDocument.exists", "true"), ("updateMask.fieldPaths", "state"),
                        ("updateMask.fieldPaths", "resolution"), ("updateMask.fieldPaths", "resolved_at_ms")],
                 body={"fields": {"state": _fs_encode("resolved"), "resolution": _fs_encode(_text(resolution)[:100]),
                                  "resolved_at_ms": _fs_encode(_now_ms())}})
    except Exception:
        pass


def _next_pending():
    # The pending record that failed longest ago ("" when none). Firestore
    # orders the scan (state == pending ORDER BY failed_at_ms), so records past
    # the first REPLAY_SCAN_LIMIT are never starved by document-name order.
    # Needs the composite index payment_events (state ASC, failed_at_ms ASC) in
    # firestore.indexes.json; without it the query fails (store_unavailable)
    # and the replay run ends FAILED, it never silently skips records.
    query = {"structuredQuery": {
        "from": [{"collectionId": PENDING_EVENTS.rstrip("/")}],
        "where": {"fieldFilter": {"field": {"fieldPath": "state"}, "op": "EQUAL",
                                  "value": {"stringValue": "pending"}}},
        "orderBy": [{"field": {"fieldPath": "failed_at_ms"}, "direction": "ASCENDING"},
                    {"field": {"fieldPath": "__name__"}, "direction": "ASCENDING"}],
        "limit": REPLAY_SCAN_LIMIT}}
    req = urllib.request.Request(_fs_root().rstrip("/") + ":runQuery", data=json.dumps(query).encode("utf-8"),
                                 headers={"Authorization": "Bearer " + _metadata_token(),
                                          "Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            rows = json.loads(resp.read().decode("utf-8") or "[]")
    except urllib.error.HTTPError as exc:
        raise PaymentError("store_unavailable", "Firestore query failed (%s)" % exc.code)
    except Exception as exc:
        raise PaymentError("store_unavailable", "Firestore query failed (%s)" % type(exc).__name__)
    # Re-checked here too (a malformed row is skipped, not replayed).
    best = None
    for row in _as_list(rows):
        doc = _as_dict(_as_dict(row).get("document"))
        fields = {k: _fs_decode(v) for k, v in _as_dict(doc.get("fields")).items()}
        eid = _text(fields.get("event_id")) or _text(doc.get("name")).rsplit("/", 1)[-1]
        if fields.get("state") != "pending" or not EVENT_ID_RE.match(eid):
            continue
        key = (_int(fields.get("failed_at_ms")), eid)
        if best is None or key < best:
            best = key
    return best[1] if best else ""


def _defer_pending(eid, note):
    # Keep an existing record pending without counting an attempt: its event is
    # waiting on a claimed (`booking`) checkout, not failing. Bumping
    # failed_at_ms moves it to the back of the replay queue. No record (the
    # usual case: nothing failed) is a 404 and ignored.
    if not EVENT_ID_RE.match(eid):
        return
    try:
        _fs_call("PATCH", PENDING_EVENTS + eid,
                 query=[("currentDocument.exists", "true"), ("updateMask.fieldPaths", "failed_at_ms"),
                        ("updateMask.fieldPaths", "waiting")],
                 body={"fields": {"failed_at_ms": _fs_encode(_now_ms()), "waiting": _fs_encode(_text(note)[:100])}})
    except Exception:
        pass


def _retry(result, eid, code, message):
    result.update(route="retry", retryable=True, event_id=eid,
                  pending_recorded=_record_pending(eid, code, message))
    return result

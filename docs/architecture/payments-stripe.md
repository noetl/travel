# Stripe payments for muno checkouts (TEST MODE)

Status: built on branches, **not registered, not deployed, test mode only**. Owner
decision 2026-11-26: **option A, Adiona is the merchant of record**. The traveller's
card is charged into Adiona's Stripe account; Adiona pays the providers (Duffel
wallet balance, HotelBeds invoice). Price = provider total as-is (markup and fee
are wired but zero). Charged in the offer's currency.

## Pieces

| Repo | Piece |
|---|---|
| noetl/travel (this repo) | `muno/playbooks/payments`, `muno/playbooks/payments-webhook`, `muno/playbooks/payments-replay` (system only), Subscription `muno/subscriptions/stripe-test`, the `payments_checkout_mode` planner flag, the `payment_checkout` widget, `checkouts/**` rules |
| adiona/frontend | Payment Element checkout replacing the raw card fields |
| noetl/ops | `automation/agents/mcp/stripe` (the reusable Stripe MCP agent; `payments.yaml` inlines the same client for latency) |
| noetl/gateway + noetl/server | the `stripe_signature` ingress verify type |

Sources: `playbooks/payments/*.py` and `*.yaml.in`.
`python3 scripts/build_payments_playbooks.py` renders the three playbooks; never
edit their `code:` blocks by hand (`scripts/payments_build_sync_test.py`).

## Flow: authorize, book, then capture

```
SPA                      payments (run)            Stripe        provider        settle
create_checkout ───────▶ re-price (Duffel offer /
                         HotelBeds checkRate)
                         write checkouts/{id}
                         PI create (manual capture,
                         Idempotency-Key) ─────────▶
◀── client_secret
confirmPayment (Payment Element; card data goes to Stripe only) ─▶ hold placed
finalize ──────────────▶ GET PI: requires_capture?
                         CAS authorized→booking
                         kind: playbook ───────────────────────▶ create_order /
                                                                 book_hotel ──▶ ok:      capture
                                                                                error:   cancel (hold released)
                                                                                unknown: hold kept, needs_review
get_status (poll) ◀───────────────────────────────────────────────────────────── confirmed | booking_failed_released | needs_review
```

`settle` releases the hold **only on an explicit provider error** (`isError`,
`ok: false`, or a HotelBeds `FAILED`/`CANCELLED` status). No result at all (the
180s child timed out, the envelope was lost, the worker died) or an ok answer
without a booking reference is an *unknown* outcome: the provider may have
booked, so the checkout goes to `needs_review` with
`error.code = provider_outcome_unknown` (and `ops_review.reason` the same), the
hold is neither captured nor cancelled, and ops reconcile with the provider
(HotelBeds `clientReference` = checkout id) before capturing or cancelling.

The webhook (`payment_intent.amount_capturable_updated`) runs the same `finalize`
as the checkout's own uid, so 3DS redirects and closed tabs still complete.
`finalize` never trusts its caller: it re-reads the PaymentIntent from Stripe, and
only `requires_capture` with `amount` **and** `amount_capturable` both exactly the
quoted total (under- or over-authorised is `amount_mismatch`), the quoted
currency and `metadata.checkout_id` claims the checkout. The claim is a Firestore compare-and-set
(`currentDocument.updateTime`), so two finalizes book once.

## Checkout states (`checkouts/{checkout_id}`)

`checkout_id` = `co_` + sha256(uid + "\n" + client_request_id)[:24], so a retried
create returns the same checkout and the same PaymentIntent.

| state | meaning |
|---|---|
| `created` | document written, PaymentIntent not yet created (a retry finishes it) |
| `requires_payment` | PI exists; waiting for the card |
| `payment_failed` | declined; the traveller can retry on the same PI |
| `authorized` | hold placed (set by the webhook; finalize also claims from earlier states) |
| `booking` | claimed; the provider booking is running |
| `confirmed` | provider confirmed and the hold captured |
| `booking_failed_released` | provider failed; the hold was cancelled, nothing charged |
| `canceled` | the PI was cancelled or expired before a booking |
| `refund_pending` / `refunded` | after `cancel_booking` / `charge.refunded` |
| `needs_review` | capture failed after a booking, unknown provider outcome (hold kept), amount mismatch, booking stuck >10 min, or a capture without a booking |

`ops_review` records non-terminal flags (`provider_price_drift`, `dispute`).

## Result the SPA parses

The step result with `schema: "muno.payments.v1"` and `final: true` (on the booking
path that is `settle`, otherwise `run`):

```
{ status: "ok" | "error", schema, action, final, error?: code, message?,
  checkout: { checkout_id, state, kind, title, amount_minor, currency,
              display_amount, line_items[], provider_ref?, provider_booking?,
              error?: {code, message} },
  client_secret?   // create_checkout only
}
```

## Secrets and guards (names only, no values anywhere in a repo)

| Name | Where | Holds |
|---|---|---|
| `stripe-api-test` | GSM, project `shastaratech-noetl-prod` | Stripe **test** secret or restricted key: bare string, `{"token": …}` or `{"data": {"token": …}}` |
| `stripe_webhook_test` | NoETL Wallet credential alias | `{"secret": "whsec_…"}` from the test webhook endpoint |
| `REACT_APP_STRIPE_PUBLISHABLE_KEY` | adiona/frontend build env | `pk_test_…` (public by design, still not committed) |
| `duffel-api-test`, `hotelbeds-hotels-test` | GSM (existing) | re-pricing |

Guards fail closed: a key that is not `sk_test_`/`rk_test_` gives `live_key_refused`
before any request; any Stripe object or event with `livemode: true` gives
`livemode_refused`; Duffel must be `duffel_test_`; HotelBeds must be the sandbox
host. Hosts, secret names, the Firestore project/database (`FIRESTORE_PROJECT`,
`FIRESTORE_DATABASE`) and pricing are constants in code, not workload (a workload
variable is caller-controlled through the gateway; a caller-chosen Firestore
project could hold a forged checkout that finalize would book). Every Stripe POST
carries `Idempotency-Key: checkout:{id}:{create|capture|cancel|refund:n}`.

The webhook trusts only the event `id` from the delivered body and re-fetches the
event from Stripe.

### Webhook failures (the delivery is already acked)

The gateway acks a delivery once it forwards it, so Stripe **never redelivers**,
and the SPA may be closed. A transient handler failure therefore must not end as a
normal result. Design (smallest one that fits the push ingress as built):

- **Permanent** (no/malformed event id, a live-mode event, an id Stripe answers 404
  for): a normal `status: error` result, route `done`; there is nothing to retry.
- **Transient** (Firestore or Stripe unreachable/5xx/429, credential errors, CAS
  conflicts exhausted, any unexpected exception): the event id is written to
  `payment_events/{event_id}` (`state: pending`, `error`, `failed_at_ms`), the
  result carries `route: retry`, `retryable: true`, `pending_recorded`, and the run
  goes to `delivery_failed`, which raises so the execution ends **FAILED** (visible
  in execution traces and alerting). Nothing is added to `events_seen`.
- **Finalize failures** are handled the same way. The `finalize_checkout` child is
  awaited (`return_result`, 300s timeout, which covers `run`, the 180s provider
  booking and `settle`), then `check_finalize` re-reads the checkout. If it is still
  `authorized` (the child errored, timed out, or returned without claiming), the
  event is written to `payment_events` as pending (`finalize_failed` /
  `finalize_incomplete`) and the run ends **FAILED** at `finalize_failed`. A
  checkout in `booking` (claimed, not settled) **with** a child error (the
  worker died or the child timed out after its claim) is the same failure
  (`finalize_unsettled`): the record stays pending, so a closed SPA cannot leave
  an uncaptured hold that nothing revisits. `booking` **without** a child error
  may be the SPA's own concurrent finalize: the run completes
  (`booking_in_progress`), and a record left by an earlier failure stays pending
  (its `failed_at_ms` is bumped, no attempt is counted). Only a settled state
  (`confirmed`, `needs_review`, `booking_failed_released`, …) resolves it.
- **Automatic replay** is a separate, **system-only** playbook,
  `muno/playbooks/payments-replay` (source `payments-replay.yaml.in`, `replay.py`).
  The caller-callable `payments-webhook` has no replay switch: a workload flag
  there would let any caller trigger the service-account scan and finalize other
  users' checkouts. `payments-replay` authorizes the caller by `uid`, which the
  gateway overwrites with the session's verified Auth0 subject (the identity the
  owner checks in `run.py` rely on), against the code constant
  `REPLAY_SYSTEM_UIDS`. It ships **empty**, so every caller (including any
  traveller) gets `error: forbidden` and nothing is read. Each run takes the
  pending record that failed longest ago (Firestore `runQuery`
  `state == pending ORDER BY failed_at_ms, __name__`, limit 50; the composite index
  `payment_events (state, failed_at_ms)` is in `firestore.indexes.json`, so
  records past the first 50 by name are not starved) and runs it through the
  same handler → finalize → check path. Its results carry ids and counts only
  (`event_id`, `checkout_id`, `state`, `transition`, `route`, `replayed`), never a
  checkout view. A failure bumps `attempts` and `failed_at_ms`, so the record
  goes to the back of the queue. After 8 attempts it becomes `state: exhausted`
  and is no longer retried. With nothing pending, the run completes with
  `transition: nothing_pending`. `payments-webhook` with `{"id": "evt_…"}` still
  replays one known event by hand. The handler is idempotent: a recorded event is
  a `duplicate`, and a duplicate capture event for a checkout still `authorized`
  **or `booking`** routes to `finalize` again (its CAS claim books once; a
  `booking` claim older than 10 minutes goes to `needs_review` /
  `booking_stuck`). A record resolves (`state: resolved`, `resolution`) only
  once its checkout reaches a settled state.
- If Firestore itself is down, the pending write fails too (`pending_recorded:
  false`); the FAILED execution and Stripe's own event log (`GET /v1/events`,
  30 days) are then the record to replay from.

This repo has no scheduler. The schedule that executes `payments-replay` (a
NoETL schedule or Subscription) is registered outside it and is a go-live
requirement (checklist below). Tests: `scripts/payments_checkout_test.py` covers
a failed finalization followed by a replay run that books, captures once and
resolves the record; a child that claims and then crashes (pending until
`booking_stuck` moves it to `needs_review`); ordinary, empty and guest identities
refused by `payments-replay`; the ids-only result; and the ordered scan past 50
records.

## Refunds and cancellation (sketch)

- Booking fails after the hold: cancel the PI (no refund needed). Built.
- Capture fails after the provider booked: `needs_review` with the reference; ops
  cancels the provider booking or re-captures. Built (state + flag).
- Traveller cancels a confirmed booking: `cancel_booking` refunds through Stripe
  with `checkout:{id}:refund:1`. **Disabled** (`CANCEL_BOOKING_ENABLED = False`)
  until it also cancels at the provider (Duffel `order_cancellations`, HotelBeds
  `DELETE /bookings/{ref}`) and refunds the provider's refund quote, not the total.
- `charge.refunded` / `charge.dispute.created` are mapped by the webhook.

## Chat path flag

`itinerary-planner` `extract_turn` constants `PAYMENTS_CHECKOUT_MODE` (`off`
shipped: the direct TEST booking is unchanged; `canary`: only
`PAYMENTS_CANARY_UIDS`; `on`) and `PAYMENTS_CANARY_UIDS` (empty). They are
**constants in code, not workload**: a workload value is caller-controlled through
the gateway, so it cannot gate a rollout. There is no trusted server-side config
source in this repo yet; turning the flag on is a code change and a re-register.
When active, the Book CTA emits a `payment_checkout` widget and requests no provider
tool. `scripts/payments_flag_test.py` checks that `off` is decision-for-decision
identical to `origin/main`.

## Test plan

Unit (no key, no network): `scripts/payments_checkout_test.py`,
`scripts/payments_flag_test.py`, `scripts/payments_build_sync_test.py`, plus the
existing schema, topology, policy and widget guards.

Real test-card run (after the owner's go-live steps below):

| Card | Expect |
|---|---|
| 4242 4242 4242 4242 | hold, booking, capture: `confirmed` |
| 4000 0025 0000 3155 | 3DS challenge, then `confirmed` |
| 4000 0000 0000 9995 | decline: `payment_failed`, retry allowed |
| 4242… with an expired Duffel offer | `booking_failed_released`, PI `canceled` |

## Go-live checklist (TEST mode; owner's actions)

1. Create a Stripe **test-mode** restricted key (PaymentIntents write, Refunds
   write, Events read) and load it: `gcloud secrets create stripe-api-test …` in
   `shastaratech-noetl-prod`, then grant the worker GSA
   `roles/secretmanager.secretAccessor` on it.
2. Add a Stripe **test-mode** webhook endpoint `https://<gateway>/ingress/stripe-test`
   for the six events above, and store its signing secret as the Wallet credential
   `stripe_webhook_test` (`{"secret": "whsec_…"}`).
3. Release the gateway and server with `stripe_signature`, then register
   `playbooks/payments.yaml`, `playbooks/payments-webhook.yaml` and
   `playbooks/subscriptions/stripe-test.yaml` (`payments-replay.yaml` in step 6) (pin first, per AGENT-GUIDE §4).
4. Build adiona/frontend with `REACT_APP_STRIPE_PUBLISHABLE_KEY=pk_test_…`.
5. Run the cards above with a QA account; trace each execution.
6. **Before go-live**, set up the replay:
   - deploy the composite index `payment_events (state ASC, failed_at_ms ASC)`
     from `firestore.indexes.json` (without it every replay run fails at the
     query, visibly, with `store_unavailable`);
   - create a dedicated scheduler identity (for example an Auth0
     machine-to-machine client; never a traveller account), add its verified
     subject to `REPLAY_SYSTEM_UIDS` in `playbooks/payments/replay.py`, re-render,
     and register `playbooks/payments-replay.yaml`;
   - register a schedule (or a timer Subscription) that executes
     `muno/playbooks/payments-replay` **through the gateway as that identity**
     (so `uid` is the verified subject), for example every 2 minutes. Each run
     drains one pending event. Do not expose this path to the SPA. A direct NoETL
     execution (bypassing the gateway) can set any `uid`, as for every payments
     playbook, so NoETL's execute API must stay operator-only.
   Without this schedule, a failed webhook or finalize leaves the checkout
   `authorized` (or `booking`) until someone replays it by hand.
7. Alert on FAILED `payments-webhook` and `payments-replay` executions (they include
   `pending_recorded=false` failures, which have no record to replay), on
   `payment_events` records with `state: exhausted`, and on checkouts
   in `needs_review` (any `error.code`, including `provider_outcome_unknown`,
   `capture_failed`, `booking_stuck` and `release_failed`). `needs_review` keeps
   the card hold, and card authorisations expire after about **7 days**, so ops
   must reconcile each one (capture or cancel) well inside that window. Set the
   alert to page within a day. Otherwise the hold lapses on a booking that may
   already have been made.

Live keys and real money are out of scope and remain the owner's decision.

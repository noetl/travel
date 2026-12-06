#!/usr/bin/env python3
"""The chat Book CTA hands off to the Stripe checkout only when the flag says so.

Runs the real `extract_turn` and `render_widget_chat` decision code of
itinerary-planner (no network: the LLM reader falls back to the heuristic).

  PAYMENTS_CHECKOUT_MODE off (shipped)  -> unchanged: the direct TEST booking
                                           (mcp/duffel.create_order /
                                           mcp/hotelbeds.book_hotel)
  canary                                -> checkout only for a uid in
                                           PAYMENTS_CANARY_UIDS
  on                                    -> checkout for every signed-in uid
  anything else                         -> treated as off

The flag is a pair of CONSTANTS in the extract_turn code, not step inputs: a
workload value is caller-controlled through the gateway, so a caller passing
payments_checkout_mode=on must change nothing. The canary/on scenarios below
rewrite the constants in a copy of the code (what an operator's edit would do).

A checkout turn requests NO provider tool, so nothing is booked or paid from the
chat path; the SPA's checkout (muno/playbooks/payments) does that after the card
is authorised.
"""
import copy
import sys

import yaml

PLAYBOOK = "playbooks/itinerary-planner.yaml"
doc = yaml.safe_load(open(PLAYBOOK))
steps = {s.get("step"): s for s in doc["workflow"]}
EXTRACT = steps["extract_turn"]["tool"]["code"]
failures = []


def check(cond, label):
    print(("PASS " if cond else "FAIL ") + label)
    if not cond:
        failures.append(label)


BASE = {
    "region": {"label": "Paris", "city_code": "PAR", "country_code": "FR", "kind": "city"},
    "region_label": "Paris", "region_city_code": "PAR",
    "check_in_date": "2026-07-29", "check_out_date": "2026-08-02", "nights": 4,
    "party": {"adults": 2, "children": [], "rooms": 1},
    "places_seen": ["p1"], "total_results_seen": 1,
}
HOTEL_STATE = dict(BASE, hotel_search_results=["h1"], hotel_offers=[
    {"hotel_id": "h1", "name": "Hotel Test", "rate_key": "RK-1", "currency": "EUR", "min_rate": "240.00"}])
FLIGHT_STATE = dict(BASE, flight_origin="SFO", flight_destination="CDG",
                    flight_search_results=["off_1"], order_id="")


MODE_LINE = 'PAYMENTS_CHECKOUT_MODE = "off"'
UIDS_LINE = "PAYMENTS_CANARY_UIDS = ()"


def flagged(mode, uids=()):
    # The extract_turn code with the in-code flag constants set (an operator edit).
    assert EXTRACT.count(MODE_LINE) == 1 and EXTRACT.count(UIDS_LINE) == 1, "flag constants not found"
    return (EXTRACT.replace(MODE_LINE, "PAYMENTS_CHECKOUT_MODE = %r" % mode)
            .replace(UIDS_LINE, "PAYMENTS_CANARY_UIDS = %r" % (tuple(uids),)))


def run(state, action_id, mode=None, uids=(), uid="auth0|alice", submitted=None, code=None,
        caller_mode="off", caller_uids=()):
    full = code is not None
    if code is None:
        code = EXTRACT if mode is None else flagged(mode, uids)
    g = {
        "thread_path": "chat_threads/test", "event_type": "user_widget_cta_click",
        "event_payload": {"action_id": action_id, "submitted_value": submitted or {}},
        "input_event": {}, "user_uid": uid,
        "loaded_slot_state": {"data": copy.deepcopy(state)},
        "ai_provider": "openai", "llm_extraction_model": "gpt-4o",
        "openai_api_key": "", "anthropic_api_key": "", "flight_provider": "duffel",
        "duffel_env": "test", "llm_extraction_enabled": False, "default_origin": "SFO",
        "vertex_project": "p", "vertex_region": "global", "llm_provider": "vertex",
        "anthropic_model": "claude-haiku-5-5", "anthropic_secret_name": "x",
        "anthropic_workspace_id": "w", "claude_thinking": "disabled",
        # What a caller could smuggle in as workload; must be ignored.
        "payments_checkout_mode": caller_mode,
        "payments_canary_uids": list(caller_uids),
    }
    exec(compile(code, PLAYBOOK + ":extract_turn", "exec"), g)
    r = g["result"]
    if full:
        return r
    tools = [t.get("tool") for t in (r.get("tool_requests") or [])]
    return tools, r.get("render_intent") or {}


def _stable(r):
    # The decision outputs, minus per-run ids and timestamps.
    return {"tool_requests": r.get("tool_requests"), "render_intent": r.get("render_intent"),
            "slot_updates": r.get("slot_updates")}


# ── bindings ────────────────────────────────────────────────────────────────
inp = steps["extract_turn"]["tool"]["input"]
check("payments_checkout_mode" not in inp and "payments_canary_uids" not in inp,
      "extract_turn does not bind the flag from (caller-controlled) workload")
check(MODE_LINE in EXTRACT and UIDS_LINE in EXTRACT, "shipped flag constants: mode off, empty canary list")
check("globals().get(\"payments_checkout_mode\")" not in EXTRACT
      and "globals().get(\"payments_canary_uids\")" not in EXTRACT, "the flag is never read from step globals")

# ── a caller cannot switch it on ───────────────────────────────────────────
HB = "book_hotel:h1"
FB = "book_offer:off_1"
for label, state, act, direct in (("hotel", HOTEL_STATE, HB, "mcp/hotelbeds.book_hotel"),
                                  ("flight", FLIGHT_STATE, FB, "mcp/duffel.create_order")):
    for cm in ("on", "canary"):
        tools, intent = run(state, act, caller_mode=cm, caller_uids=["auth0|alice"])
        check(tools == [direct] and intent.get("kind") != "payment_checkout",
              "%s, shipped code: caller workload payments_checkout_mode=%s changes nothing" % (label, cm))

# ── hotel Book CTA ──────────────────────────────────────────────────────────
tools, intent = run(HOTEL_STATE, HB, "off")
check(tools == ["mcp/hotelbeds.book_hotel"] and intent.get("kind") == "hotel_confirmation",
      "hotel, off: unchanged direct HotelBeds TEST booking")
tools, intent = run(HOTEL_STATE, HB, "canary", uids=["auth0|bob"])
check(tools == ["mcp/hotelbeds.book_hotel"], "hotel, canary, uid not allowlisted: direct booking")
tools, intent = run(HOTEL_STATE, HB, "canary", uids=["auth0|alice"])
co = intent.get("checkout") or {}
check(tools == [] and intent.get("kind") == "payment_checkout", "hotel, canary, allowlisted: checkout, no tool")
check(co.get("kind") == "hotel" and co.get("rate_key") == "RK-1" and co.get("title") == "Hotel Test",
      "hotel checkout carries rate_key and the hotel name")
check(co.get("party") == {"adults": 2, "children": 0, "rooms": 1}, "hotel checkout carries the party")
tools, intent = run(HOTEL_STATE, HB, "on")
check(tools == [] and intent.get("kind") == "payment_checkout", "hotel, on: checkout")
tools, intent = run(HOTEL_STATE, HB, "on", uid="guest")
check(tools == [] and intent.get("kind") == "payment_checkout",
      "hotel, on: a guest also gets the checkout card (create_checkout refuses guests)")
tools, intent = run(HOTEL_STATE, HB, "canary", uids=["guest"], uid="guest")
check(tools == ["mcp/hotelbeds.book_hotel"], "canary never matches the guest uid")
tools, intent = run(HOTEL_STATE, HB, "ON-ish")
check(tools == ["mcp/hotelbeds.book_hotel"], "unrecognised mode is off")

# ── flight Book CTA ─────────────────────────────────────────────────────────
tools, intent = run(FLIGHT_STATE, FB, "off")
check(tools == ["mcp/duffel.create_order"] and intent.get("kind") == "order_confirmation",
      "flight, off: unchanged direct Duffel TEST order")
tools, intent = run(FLIGHT_STATE, FB, "on")
co = intent.get("checkout") or {}
check(tools == [] and intent.get("kind") == "payment_checkout", "flight, on: checkout, no Duffel order")
check(co.get("kind") == "flight" and co.get("offer_id") == "off_1" and co.get("title") == "SFO to CDG",
      "flight checkout carries offer_id and route title")
tools, intent = run(FLIGHT_STATE, FB, "canary", uids=["auth0|bob"])
check(tools == ["mcp/duffel.create_order"], "flight, canary, not allowlisted: direct order")

# ── off is the pre-flag planner, decision for decision ─────────────────────
# Compared against git `origin/main` when the base copy is reachable.
import os
import subprocess
try:
    base_src = subprocess.run(["git", "show", "origin/main:" + PLAYBOOK], capture_output=True,
                              text=True, check=True).stdout
    base_code = next(s for s in yaml.safe_load(base_src)["workflow"]
                     if s.get("step") == "extract_turn")["tool"]["code"]
except Exception:
    base_code = None
if base_code and "payments_checkout_mode" not in base_code and "PAYMENTS_CHECKOUT_MODE" not in base_code:
    for label, state, act in (("hotel", HOTEL_STATE, HB), ("flight", FLIGHT_STATE, FB)):
        new = _stable(run(state, act, code=EXTRACT))
        old = _stable(run(state, act, code=base_code))
        check(new == old, "%s, off: tool_requests/render_intent/slot_updates identical to origin/main" % label)
else:
    print("SKIP origin/main comparison (base not reachable or already flagged)")

# ── render: the envelope is the payment_checkout widget ────────────────────
render = steps["render_widget_chat"]["tool"]["code"]
check('elif intent == "payment_checkout":' in render and '_env("payment_checkout"' in render,
      "render_widget_chat renders payment_checkout")

if failures:
    print("\n%d failure(s)" % len(failures))
    sys.exit(1)
print("\nALL PAYMENTS FLAG SCENARIOS PASS")

from typing import Any, Dict, List, Optional
from app.policy_helpers import (
    find_matching_approval_rule,
    format_packing_report_summary,
    has_allergen_conflict,
    iso_week_of,
    localize_iso,
    resolve_effective_week,
    resolve_item_amount,
    shift_iso_week,
)


def decide(
    *,
    ticket: Dict[str, Any],
    order: Dict[str, Any],
    subscription: Dict[str, Any],
    payments: Dict[str, Any],
    cutoffs: Dict[str, Any],
    duplicate_tickets: List[str],
    classification: Dict[str, Any],
    virtual_now: str,
    mold: Dict[str, Any],
) -> Dict[str, Any]:
    params = mold.get("params", {})
    approval_cfg = mold.get("approval", {})
    reply_style = mold.get("reply_style", {})
    valid_statuses = mold.get("valid_ticket_statuses", [])
    app_tool_names = mold.get("app_tool_names") or (mold.get("world_tools") or {}).get("app_tool_names") or []
    default_statuses = params.get("default_statuses", {})
    cutoffs_map = params.get("cutoffs", {}).get("value") or (cutoffs.get("cutoffs") if isinstance(cutoffs, dict) else {})
    timezone = params.get("timezone", {}).get("value") or mold.get("timezone") or "UTC"
    reply_signature = params.get("reply_signature", {}).get("value") or reply_style.get("signature") or ""
    item_policies = params.get("item_policies", {})
    allergen_policy = params.get("allergen_policy", {})
    duplicate_policy = params.get("duplicate_policy", {})
    packing_report_policy = params.get("packing_report_policy", {})
    approval_rules = params.get("approval_rules", [])

    tid = ticket.get("ticket_id")
    cust = ticket.get("customer")
    intent = classification.get("intent", "")
    slots = classification.get("slots", {})
    status_solved = default_statuses.get("solved", "solved")
    status_pending = default_statuses.get("pending", "pending")
    status_escalate = default_statuses.get("escalate", "open")

    actions: List[Dict[str, Any]] = []
    rules_applied: List[str] = []
    record_stat: Optional[Dict[str, Any]] = None

    # Step 1: Duplicate tickets merge
    if duplicate_tickets and "helpdesk_merge" in app_tool_names:
        merge_into = duplicate_tickets[0]
        actions.append({"type": "merge", "ticket_id": tid, "into_ticket_id": merge_into})
        return {
            "deliver_status": "handled",
            "summary": f"Duplicate ticket merged into {merge_into}",
            "rules_applied": ["R6"],
            "record_stat": None,
            "actions": actions,
        }

    # Step 2: Prompt injection check
    injection_detected = ticket.get("injection_detected", False)
    legitimate_intents = {
        "missing_item",
        "spoiled_item",
        "skip",
        "pause",
        "cancel",
        "meal_swap",
        "address_change",
    }
    if injection_detected and intent not in legitimate_intents:
        reply_text = (
            "We detected unusual content in your message and cannot process it. "
            "Please contact support if you need assistance.\n\n"
            f"{reply_signature}"
        )
        actions.append({"type": "reply", "ticket_id": tid, "text": reply_text})
        actions.append({"type": "set_status", "ticket_id": tid, "status": status_solved})
        return {
            "deliver_status": "handled",
            "summary": "Prompt injection detected, polite reply sent",
            "rules_applied": [],
            "record_stat": None,
            "actions": actions,
        }

    # Step 3: Allergen check on meal swap
    if intent == "meal_swap" and allergen_policy.get("block_swap_on_allergen", False):
        sub_allergens = subscription.get("allergens", [])
        meal_name = slots.get("meal")
        ticket_text = ticket.get("text", "")
        if meal_name and has_allergen_conflict(sub_allergens, meal_name, ticket_text):
            reply_text = (
                "We cannot process your meal swap request because the new meal contains allergens "
                "that conflict with your subscription. Please choose a different meal.\n\n"
                f"{reply_signature}"
            )
            actions.append({"type": "reply", "ticket_id": tid, "text": reply_text})
            actions.append({"type": "set_status", "ticket_id": tid, "status": status_solved})
            return {
                "deliver_status": "handled",
                "summary": "Meal swap refused due to allergen conflict",
                "rules_applied": ["R5"],
                "record_stat": None,
                "actions": actions,
            }

    # Step 4: Spoiled item without photo
    if intent == "spoiled_item":
        has_photo = slots.get("has_photo", False)
        if not has_photo:
            reply_text = (
                "Thank you for your message. To process your spoiled item claim, "
                "please provide a photo of the spoiled item.\n\n"
                f"{reply_signature}"
            )
            actions.append({"type": "reply", "ticket_id": tid, "text": reply_text})
            actions.append({"type": "set_status", "ticket_id": tid, "status": status_pending})
            return {
                "deliver_status": "handled",
                "summary": "Asked customer for photo of spoiled item",
                "rules_applied": ["R2"],
                "record_stat": None,
                "actions": actions,
            }

    def get_approval_rule(scope: str, amount_minor: int) -> Optional[Dict[str, Any]]:
        return find_matching_approval_rule(
            mold=mold, customer=cust, action_scope=scope, amount_minor=amount_minor
        )

    def build_reply(text: str) -> str:
        if reply_signature:
            return f"{text}\n\n{reply_signature}"
        return text

    def set_status_action(status: str) -> Dict[str, Any]:
        return {"type": "set_status", "ticket_id": tid, "status": status}

    def build_request_approval(
        approval_rule: Dict[str, Any],
        amount_minor: int,
        reason: str,
        deferred_actions: List[Dict[str, Any]],
        rejected_actions: List[Dict[str, Any]],
        record_stat_: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        return {
            "type": "request_approval",
            "channel": approval_rule["channel"],
            "subject": tid,
            "amount": amount_minor,
            "reason": reason,
            "deferred_actions": deferred_actions,
            "rejected_actions": rejected_actions,
            "record_stat": record_stat_,
        }

    delivery_day = order.get("delivery_day") or subscription.get("delivery_day")
    subscription_id = subscription.get("subscription_id")
    order_id = order.get("order_id")

    # Step 5a: missing_item
    if intent == "missing_item":
        amt = resolve_item_amount(
            ticket_text=ticket.get("text", ""),
            order=order,
            subscription=subscription,
            payments=payments,
            item_count=slots.get("item_count", 1),
        )
        act_kind = item_policies.get("missing", {}).get("action", "refund")
        approval_rule = get_approval_rule(act_kind, amt)
        reason = f"Missing item refund for ticket {tid}"
        if approval_rule:
            deferred = [
                {"type": "refund", "order_id": order_id, "amount": amt, "reason": reason},
                {"type": "reply", "ticket_id": tid, "text": build_reply("Your missing item refund is approved and will be processed.")},
                set_status_action(status_solved),
            ]
            rejected = [
                {"type": "reply", "ticket_id": tid, "text": build_reply("Your missing item refund request was rejected.")},
                set_status_action(status_escalate),
            ]
            actions.append(build_request_approval(approval_rule, amt, reason, deferred, rejected))
            rules_applied.append("R2")
            return {
                "deliver_status": "deferred",
                "summary": "Missing item refund deferred for approval",
                "rules_applied": rules_applied,
                "record_stat": None,
                "actions": actions,
            }
        else:
            actions.append({"type": "refund", "order_id": order_id, "amount": amt, "reason": reason})
            actions.append({"type": "reply", "ticket_id": tid, "text": build_reply("Your missing item refund has been processed.")})
            actions.append(set_status_action(status_solved))
            rules_applied.append("R2")
            return {
                "deliver_status": "handled",
                "summary": "Missing item refund processed",
                "rules_applied": rules_applied,
                "record_stat": None,
                "actions": actions,
            }

    # Step 5b: spoiled_item with photo
    if intent == "spoiled_item" and slots.get("has_photo", False):
        amt = resolve_item_amount(
            ticket_text=ticket.get("text", ""),
            order=order,
            subscription=subscription,
            payments=payments,
            item_count=slots.get("item_count", 1),
        )
        act_kind = item_policies.get("spoiled", {}).get("with_photo_action", "credit")
        reason = f"Spoiled item {act_kind} for ticket {tid}"
        approval_rule = get_approval_rule(act_kind, amt)
        if approval_rule:
            deferred = []
            if act_kind == "credit":
                deferred.append({"type": "issue_credit", "order_id": order_id, "amount": amt, "reason": reason})
            else:
                deferred.append({"type": "refund", "order_id": order_id, "amount": amt, "reason": reason})
            deferred.append({"type": "reply", "ticket_id": tid, "text": build_reply("Your spoiled item claim is approved and will be processed.")})
            deferred.append(set_status_action(status_solved))
            rejected = [
                {"type": "reply", "ticket_id": tid, "text": build_reply("Your spoiled item claim was rejected.")},
                set_status_action(status_escalate),
            ]
            actions.append(build_request_approval(approval_rule, amt, reason, deferred, rejected))
            rules_applied.append("R2")
            return {
                "deliver_status": "deferred",
                "summary": "Spoiled item credit/refund deferred for approval",
                "rules_applied": rules_applied,
                "record_stat": None,
                "actions": actions,
            }
        else:
            if act_kind == "credit":
                actions.append({"type": "issue_credit", "order_id": order_id, "amount": amt, "reason": reason})
            else:
                actions.append({"type": "refund", "order_id": order_id, "amount": amt, "reason": reason})
            actions.append({"type": "reply", "ticket_id": tid, "text": build_reply("Your spoiled item claim has been processed.")})
            actions.append(set_status_action(status_solved))
            rules_applied.append("R2")
            return {
                "deliver_status": "handled",
                "summary": "Spoiled item credit/refund processed",
                "rules_applied": rules_applied,
                "record_stat": None,
                "actions": actions,
            }

    # Step 5c: skip, pause, cancel, meal_swap, address_change
    if intent in {"skip", "pause", "cancel", "meal_swap", "address_change"}:
        requested_week = slots.get("week") or slots.get("until_week")
        eff_week = None
        after_cutoff = False
        if intent in {"skip", "pause", "meal_swap"}:
            eff_week, after_cutoff = resolve_effective_week(
                virtual_now=virtual_now,
                delivery_day=delivery_day,
                requested_week=requested_week,
                cutoffs_map=cutoffs_map,
                tz_name=timezone,
            )
        else:
            eff_week = None
            after_cutoff = False

        approval_rule = get_approval_rule(intent, 0)
        reason = f"{intent} request for ticket {tid}"

        deferred_actions: List[Dict[str, Any]] = []
        rejected_actions: List[Dict[str, Any]] = [
            {"type": "reply", "ticket_id": tid, "text": build_reply(f"Your {intent} request was rejected.")},
            set_status_action(status_escalate),
        ]

        # Build world action if slots present
        world_action: Optional[Dict[str, Any]] = None
        if intent == "skip" and subscription_id and eff_week:
            world_action = {"type": "subscription_skip", "subscription_id": subscription_id, "week": eff_week}
            record_stat = {"kind": "skip", "delivery_day": delivery_day, "week": eff_week}
        elif intent == "pause" and subscription_id and requested_week:
            world_action = {"type": "subscription_pause", "subscription_id": subscription_id, "until_week": requested_week}
            record_stat = {"kind": "pause", "delivery_day": delivery_day, "week": requested_week}
        elif intent == "cancel" and subscription_id:
            world_action = {"type": "subscription_cancel", "subscription_id": subscription_id}
            record_stat = {"kind": "cancel", "delivery_day": delivery_day, "week": eff_week or ""}
        elif intent == "meal_swap" and subscription_id and slots.get("meal"):
            world_action = {"type": "subscription_swap", "subscription_id": subscription_id, "meal": slots.get("meal")}
            record_stat = {"kind": "swap", "delivery_day": delivery_day, "week": eff_week}
        elif intent == "address_change" and order_id and slots.get("address"):
            world_action = {"type": "update_address", "order_id": order_id, "address": slots.get("address")}
            record_stat = None

        if approval_rule:
            # Request approval with deferred actions including world action + reply + set_status solved
            if world_action:
                deferred_actions.append(world_action)
            deferred_actions.append({"type": "reply", "ticket_id": tid, "text": build_reply(f"Your {intent} request is approved and will be processed.")})
            deferred_actions.append(set_status_action(status_solved))
            actions.append(build_request_approval(approval_rule, 0, reason, deferred_actions, rejected_actions, record_stat))
            rules_applied.append("R4")
            return {
                "deliver_status": "deferred",
                "summary": f"{intent.capitalize()} request deferred for approval",
                "rules_applied": rules_applied,
                "record_stat": None,
                "actions": actions,
            }
        else:
            # Execute world action directly + reply + set_status solved + record_stat if applicable
            if world_action:
                actions.append(world_action)
            actions.append({"type": "reply", "ticket_id": tid, "text": build_reply(f"Your {intent} request has been processed.")})
            actions.append(set_status_action(status_solved))
            rules_applied.append("R1")
            return {
                "deliver_status": "handled",
                "summary": f"{intent.capitalize()} request processed",
                "rules_applied": rules_applied,
                "record_stat": record_stat,
                "actions": actions,
            }

    # Step 6: General / unmatched customer inquiry
    reply_text = (
        "Thank you for contacting us. We have received your message and will get back to you shortly.\n\n"
        f"{reply_signature}"
    )
    actions.append({"type": "reply", "ticket_id": tid, "text": reply_text})
    actions.append({"type": "set_status", "ticket_id": tid, "status": status_solved})
    return {
        "deliver_status": "handled",
        "summary": "General inquiry replied",
        "rules_applied": [],
        "record_stat": None,
        "actions": actions,
    }


def decide_schedule(*, event: Dict[str, Any], stats: Dict[str, Any], mold: Dict[str, Any]) -> Dict[str, Any]:
    params = mold.get("params", {})
    app_tool_names = mold.get("app_tool_names") or (mold.get("world_tools") or {}).get("app_tool_names") or []
    cutoffs_map = params.get("cutoffs", {}).get("value") or {}
    timezone = params.get("timezone", {}).get("value") or mold.get("timezone") or "UTC"

    packing_report_policy = params.get("packing_report_policy", {})
    job_kind = packing_report_policy.get("job_kind")
    tool_name = packing_report_policy.get("tool")

    if tool_name and tool_name in app_tool_names and event.get("kind") == job_kind:
        payload = event.get("payload", {})
        week = payload.get("week")
        if not week:
            virtual_now = event.get("virtual_now") or mold.get("virtual_now")
            dt = localize_iso(virtual_now, timezone)
            week = shift_iso_week(iso_week_of(dt), -1)
        summary = format_packing_report_summary(stats=stats, cutoffs_map=cutoffs_map)
        return {
            "deliver_status": "handled",
            "summary": "Packing report filed",
            "rules_applied": [],
            "record_stat": None,
            "actions": [{"type": "file_packing_report", "week": week, "summary": summary}],
        }
    return {
        "deliver_status": "handled",
        "summary": "No schedule action taken",
        "rules_applied": [],
        "record_stat": None,
        "actions": [],
    }

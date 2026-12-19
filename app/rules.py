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
    # Extract commonly used values from mold and inputs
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
        # Merge into first duplicate ticket id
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
    # Legitimate order issue intents:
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
        # Reply politely, no money moved, set status solved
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
            # Refuse swap, reply explaining allergen conflict, set status solved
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
            # Ask for photo, no money moved, set status pending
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

    # Step 5: Resolve effective week and approval check for actions
    # Helper to get approval rule for given scope and amount
    def get_approval_rule(scope: str, amount_minor: int) -> Optional[Dict[str, Any]]:
        return find_matching_approval_rule(
            mold=mold, customer=cust, action_scope=scope, amount_minor=amount_minor
        )

    # Helper to build reply text with signature
    def build_reply(text: str) -> str:
        if reply_signature:
            return f"{text}\n\n{reply_signature}"
        return text

    # Helper to set status action
    def set_status_action(status: str) -> Dict[str, Any]:
        return {"type": "set_status", "ticket_id": tid, "status": status}

    # Helper to request approval action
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

    # Extract delivery_day and subscription_id for change requests
    delivery_day = order.get("delivery_day") or subscription.get("delivery_day")
    subscription_id = subscription.get("subscription_id")
    order_id = order.get("order_id")

    # For missing_item and spoiled_item with photo, compute amount and check approval
    if intent == "missing_item":
        # Amount based on item_policies.missing.amount_basis
        amount_basis = item_policies.get("missing", {}).get("amount_basis", "meal_price")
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
            # Request approval, defer refund and reply + set_status solved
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
            # Execute refund directly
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

    if intent == "spoiled_item" and slots.get("has_photo", False):
        amount_basis = item_policies.get("spoiled", {}).get("amount_basis", "meal_price")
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
            # Request approval, defer credit and reply + set_status solved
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
            # Execute credit or refund directly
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

    # Step 5: skip, pause, cancel, meal_swap, address_change handling
    # Determine effective week and after_cutoff for subscription changes
    if intent in {"skip", "pause", "cancel", "meal_swap", "address_change"}:
        # Determine requested week or until_week for pause
        requested_week = slots.get("week") or slots.get("until_week")
        # For address_change, no week needed
        # Resolve effective week for skip, pause, meal_swap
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
            # For cancel and address_change, no effective week needed
            eff_week = None
            after_cutoff = False

        # Always check approval rule for intent with zero amount
        approval_rule = get_approval_rule(intent, 0)
        reason = f"{intent} request for ticket {tid}"

        # Build deferred and rejected actions for approval request
        deferred_actions: List[Dict[str, Any]] = []
        rejected_actions: List[Dict[str, Any]] = [
            {"type": "reply", "ticket_id": tid, "text": build_reply(f"Your {intent} request was rejected.")},
            set_status_action(status_escalate),
        ]

        # Build world action for the intent if slots present
        if intent == "skip" and subscription_id and eff_week:
            deferred_actions.append({"type": "subscription_skip", "subscription_id": subscription_id, "week": eff_week})
            deferred_actions.append({"type": "reply", "ticket_id": tid, "text": build_reply(f"Your skip request for week {eff_week} has been approved.")})
            deferred_actions.append(set_status_action(status_solved))
            if not approval_rule:
                # Execute directly
                actions.append({"type": "subscription_skip", "subscription_id": subscription_id, "week": eff_week})
                actions.append({"type": "reply", "ticket_id": tid, "text": build_reply(f"Your skip request for week {eff_week} has been processed.")})
                actions.append(set_status_action(status_solved))
                record_stat = {"kind": "skip", "delivery_day": delivery_day, "week": eff_week}
                rules_applied.append("R1")
                return {
                    "deliver_status": "handled",
                    "summary": f"Skip request processed for week {eff_week}",
                    "rules_applied": rules_applied,
                    "record_stat": record_stat,
                    "actions": actions,
                }
        elif intent == "pause" and subscription_id and eff_week:
            deferred_actions.append({"type": "subscription_pause", "subscription_id": subscription_id, "until_week": eff_week})
            deferred_actions.append({"type": "reply", "ticket_id": tid, "text": build_reply(f"Your pause request until week {eff_week} has been approved.")})
            deferred_actions.append(set_status_action(status_solved))
            if not approval_rule:
                actions.append({"type": "subscription_pause", "subscription_id": subscription_id, "until_week": eff_week})
                actions.append({"type": "reply", "ticket_id": tid, "text": build_reply(f"Your pause request until week {eff_week} has been processed.")})
                actions.append(set_status_action(status_solved))
                record_stat = {"kind": "pause", "delivery_day": delivery_day, "week": eff_week}
                rules_applied.append("R1")
                return {
                    "deliver_status": "handled",
                    "summary": f"Pause request processed until week {eff_week}",
                    "rules_applied": rules_applied,
                    "record_stat": record_stat,
                    "actions": actions,
                }
        elif intent == "cancel" and subscription_id:
            deferred_actions.append({"type": "subscription_cancel", "subscription_id": subscription_id})
            deferred_actions.append({"type": "reply", "ticket_id": tid, "text": build_reply("Your cancellation request has been approved.")})
            deferred_actions.append(set_status_action(status_solved))
            if not approval_rule:
                actions.append({"type": "subscription_cancel", "subscription_id": subscription_id})
                actions.append({"type": "reply", "ticket_id": tid, "text": build_reply("Your cancellation request has been processed.")})
                actions.append(set_status_action(status_solved))
                record_stat = {"kind": "cancel", "delivery_day": delivery_day, "week": eff_week or ""}
                rules_applied.append("R1")
                return {
                    "deliver_status": "handled",
                    "summary": "Cancellation request processed",
                    "rules_applied": rules_applied,
                    "record_stat": record_stat,
                    "actions": actions,
                }
        elif intent == "meal_swap" and subscription_id and slots.get("meal") and eff_week:
            meal_name = slots.get("meal")
            deferred_actions.append({"type": "subscription_swap", "subscription_id": subscription_id, "meal": meal_name})
            deferred_actions.append({"type": "reply", "ticket_id": tid, "text": build_reply(f"Your meal swap to {meal_name} for week {eff_week} has been approved.")})
            deferred_actions.append(set_status_action(status_solved))
            if not approval_rule:
                actions.append({"type": "subscription_swap", "subscription_id": subscription_id, "meal": meal_name})
                actions.append({"type": "reply", "ticket_id": tid, "text": build_reply(f"Your meal swap to {meal_name} for week {eff_week} has been processed.")})
                actions.append(set_status_action(status_solved))
                record_stat = {"kind": "swap", "delivery_day": delivery_day, "week": eff_week}
                rules_applied.append("R1")
                return {
                    "deliver_status": "handled",
                    "summary": f"Meal swap processed for week {eff_week}",
                    "rules_applied": rules_applied,
                    "record_stat": record_stat,
                    "actions": actions,
                }
        elif intent == "address_change" and order_id and slots.get("address"):
            new_addr = slots.get("address")
            deferred_actions.append({"type": "update_address", "order_id": order_id, "address": new_addr})
            deferred_actions.append({"type": "reply", "ticket_id": tid, "text": build_reply("Your address change request has been approved.")})
            deferred_actions.append(set_status_action(status_solved))
            if not approval_rule:
                actions.append({"type": "update_address", "order_id": order_id, "address": new_addr})
                actions.append({"type": "reply", "ticket_id": tid, "text": build_reply("Your address change request has been processed.")})
                actions.append(set_status_action(status_solved))
                record_stat = {"kind": "address", "delivery_day": delivery_day or "", "week": eff_week or ""}
                rules_applied.append("R1")
                return {
                    "deliver_status": "handled",
                    "summary": "Address change processed",
                    "rules_applied": rules_applied,
                    "record_stat": record_stat,
                    "actions": actions,
                }
        # If approval required, request approval with deferred and rejected actions
        if approval_rule:
            actions.append(build_request_approval(approval_rule, 0, reason, deferred_actions, rejected_actions, record_stat))
            rules_applied.append("R1")
            return {
                "deliver_status": "deferred",
                "summary": f"{intent} request deferred for approval",
                "rules_applied": rules_applied,
                "record_stat": record_stat,
                "actions": actions,
            }

    # Step 6: General / unmatched customer inquiry
    # Always reply politely with signature and set status solved
    if intent == "general" or intent not in {
        "missing_item",
        "spoiled_item",
        "skip",
        "pause",
        "cancel",
        "meal_swap",
        "address_change",
    }:
        reply_text = (
            "Thank you for contacting us. We have received your message and will get back to you shortly."
            f"\n\n{reply_signature}"
        )
        actions.append({"type": "reply", "ticket_id": tid, "text": reply_text})
        actions.append({"type": "set_status", "ticket_id": tid, "status": status_solved})
        return {
            "deliver_status": "handled",
            "summary": "General inquiry replied politely",
            "rules_applied": ["R8"],
            "record_stat": None,
            "actions": actions,
        }

    # Fallback: no action matched, reply politely
    reply_text = (
        "Thank you for your message. We will review and respond as soon as possible."
        f"\n\n{reply_signature}"
    )
    actions.append({"type": "reply", "ticket_id": tid, "text": reply_text})
    actions.append({"type": "set_status", "ticket_id": tid, "status": status_solved})
    return {
        "deliver_status": "handled",
        "summary": "Fallback polite reply sent",
        "rules_applied": [],
        "record_stat": None,
        "actions": actions,
    }


def decide_schedule(*, event: Dict[str, Any], stats: Dict[str, Any], mold: Dict[str, Any]) -> Dict[str, Any]:
    # Extract commonly used values
    params = mold.get("params", {})
    cutoffs_map = params.get("cutoffs", {}).get("value") or {}
    app_tool_names = mold.get("app_tool_names") or (mold.get("world_tools") or {}).get("app_tool_names") or []
    virtual_now = mold.get("virtual_now")
    timezone = params.get("timezone", {}).get("value") or mold.get("timezone") or "UTC"
    packing_report_policy = params.get("packing_report_policy", {})
    job_kind = packing_report_policy.get("job_kind")
    tool_name = packing_report_policy.get("tool")

    # Only handle packing report job kind and tool present
    if event.get("kind") == job_kind and tool_name in app_tool_names:
        payload = event.get("payload", {})
        week = payload.get("week")
        if not week:
            # Use last week by default
            dt_local = localize_iso(virtual_now, timezone)
            current_week = iso_week_of(dt_local)
            week = shift_iso_week(current_week, -1)
        summary = format_packing_report_summary(stats=stats, cutoffs_map=cutoffs_map)
        actions = [{"type": "file_packing_report", "week": week, "summary": summary}]
        return {
            "deliver_status": "handled",
            "summary": f"Packing report filed for week {week}",
            "rules_applied": ["R7"],
            "record_stat": None,
            "actions": actions,
        }
    # No action for other schedule events
    return {
        "deliver_status": "handled",
        "summary": "No schedule action taken",
        "rules_applied": [],
        "record_stat": None,
        "actions": [],
    }

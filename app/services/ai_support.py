import json
from datetime import UTC, datetime

import httpx
from sqlalchemy.orm import Session

from app.config import settings
from app.models.order import Order
from app.models.rider import Rider
from app.models.user import User
from app.services.orders import get_order_for_user
from app.services.riders import is_rider_online
from app.services.tracking import compute_order_eta_seconds
from app.utils.errors import AppError

SYSTEM_PROMPT = (
    "You are Tomato Live order support. Answer ONLY using the data returned by tools. "
    "Never invent or guess an order status, rider location, or ETA. "
    "If information is unavailable, say so clearly. Keep your answer brief and helpful."
)

TOOL_DEFINITIONS = [
    {
        "type": "function",
        "function": {
            "name": "get_order_details",
            "description": "Fetch the real status, payment status, total, and timestamps for an order.",
            "parameters": {
                "type": "object",
                "properties": {"order_id": {"type": "string"}},
                "required": ["order_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_rider_location",
            "description": "Fetch the assigned rider's latest coordinates, online state, and estimated ETA.",
            "parameters": {
                "type": "object",
                "properties": {"order_id": {"type": "string"}},
                "required": ["order_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_order_delay_information",
            "description": "Fetch elapsed minutes per stage and the ops delay classification for an order.",
            "parameters": {
                "type": "object",
                "properties": {"order_id": {"type": "string"}},
                "required": ["order_id"],
            },
        },
    },
]


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _minutes_between(start: datetime | None, end: datetime) -> float | None:
    if start is None:
        return None
    return round((_as_utc(end) - _as_utc(start)).total_seconds() / 60.0, 1)


def get_order_details(db: Session, order_id: str, user: User) -> dict:
    order = get_order_for_user(db, order_id, user)
    return {
        "order_id": order.id,
        "status": order.status,
        "payment_status": order.payment_status,
        "total": float(order.total),
        "rider_assigned": order.rider_id is not None,
        "created_at": order.created_at.isoformat(),
        "accepted_at": order.accepted_at.isoformat() if order.accepted_at else None,
        "ready_at": order.ready_at.isoformat() if order.ready_at else None,
        "picked_up_at": order.picked_up_at.isoformat() if order.picked_up_at else None,
        "delivered_at": order.delivered_at.isoformat() if order.delivered_at else None,
    }


def get_rider_location(db: Session, order_id: str, user: User) -> dict:
    order = get_order_for_user(db, order_id, user)
    if order.rider_id is None:
        return {"available": False, "reason": "No rider assigned to this order yet"}

    rider = db.get(Rider, order.rider_id)
    if rider is None or rider.lat is None or rider.lng is None:
        return {"available": False, "reason": "Rider location has not been reported yet"}

    return {
        "available": True,
        "rider_id": rider.user_id,
        "lat": rider.lat,
        "lng": rider.lng,
        "is_online": is_rider_online(rider),
        "eta_seconds": compute_order_eta_seconds(order, rider),
        "eta_basis": "estimated_straight_line_25kmh",
    }


def get_order_delay_information(db: Session, order_id: str, user: User) -> dict:
    order = get_order_for_user(db, order_id, user)
    now = datetime.now(UTC)

    if order.status == "CANCELLED":
        return {"delay_reason": "CANCELLED", "minutes_in_current_stage": 0.0}
    if order.status == "DELIVERED":
        return {
            "delay_reason": "ON_TIME",
            "total_minutes": _minutes_between(order.created_at, order.delivered_at or now),
        }

    stage_start: datetime | None = order.created_at
    if order.status == "ACCEPTED":
        stage_start = order.accepted_at or order.updated_at
    elif order.status == "READY":
        stage_start = order.ready_at or order.updated_at
    elif order.status == "PICKED_UP":
        stage_start = order.picked_up_at or order.updated_at

    stage_minutes = _minutes_between(stage_start, now) or 0.0
    reason = "ON_TIME"

    if order.status == "PLACED" and stage_minutes > 5:
        reason = (
            "PAYMENT_PENDING"
            if order.payment_status != "SUCCEEDED"
            else "RESTAURANT_ACCEPTANCE_DELAY"
        )
    elif order.status == "ACCEPTED" and stage_minutes > 20:
        reason = "RESTAURANT_PREP_DELAY"
    elif order.status == "READY" and order.rider_id is None and stage_minutes > 5:
        reason = "NO_RIDER_AVAILABLE"
    elif order.status == "READY" and order.rider_id is not None and stage_minutes > 10:
        reason = "RIDER_PICKUP_DELAY"
    elif order.status == "PICKED_UP" and stage_minutes > 30:
        reason = "DELIVERY_TRANSIT_DELAY"

    return {
        "order_id": order.id,
        "status": order.status,
        "delay_reason": reason,
        "minutes_in_current_stage": stage_minutes,
    }


def _execute_tool(db: Session, user: User, name: str, arguments: dict, fallback_order_id: str) -> dict:
    order_id = str(arguments.get("order_id") or fallback_order_id)
    if name == "get_order_details":
        return get_order_details(db, order_id, user)
    if name == "get_rider_location":
        return get_rider_location(db, order_id, user)
    if name == "get_order_delay_information":
        return get_order_delay_information(db, order_id, user)
    return {"error": f"Unknown tool: {name}"}


def _call_ollama(messages: list[dict]) -> dict:
    url = f"{settings.ollama_base_url.rstrip('/')}/api/chat"
    body = {
        "model": settings.ollama_model,
        "messages": messages,
        "tools": TOOL_DEFINITIONS,
        "stream": False,
    }
    try:
        response = httpx.post(url, json=body, timeout=30.0)
    except httpx.HTTPError:
        raise AppError(
            503,
            "LLM_UNAVAILABLE",
            f"Local Ollama service is unavailable at {settings.ollama_base_url}",
        )

    if response.status_code != 200:
        raise AppError(
            503,
            "LLM_UNAVAILABLE",
            f"Local Ollama returned HTTP {response.status_code} for model '{settings.ollama_model}'",
        )

    return response.json()


def _call_groq(messages: list[dict]) -> dict:
    url = "https://api.groq.com/openai/v1/chat/completions"
    headers = {
        "Authorization": f"Bearer {settings.groq_api_key}",
        "Content-Type": "application/json",
    }
    body = {
        "model": settings.groq_model,
        "messages": messages,
        "tools": TOOL_DEFINITIONS,
        "tool_choice": "auto",
    }
    try:
        response = httpx.post(url, json=body, headers=headers, timeout=30.0)
    except httpx.HTTPError:
        raise AppError(503, "LLM_UNAVAILABLE", "Groq API service is unreachable")

    if response.status_code != 200:
        raise AppError(
            503,
            "LLM_UNAVAILABLE",
            f"Groq API returned HTTP {response.status_code} for model '{settings.groq_model}'",
        )

    data = response.json()
    choices = data.get("choices") or []
    message = choices[0].get("message", {}) if choices else {}
    return {"message": message}


def _call_llm(messages: list[dict]) -> tuple[dict, str]:
    if settings.groq_api_key:
        return _call_groq(messages), settings.groq_model
    return _call_ollama(messages), settings.ollama_model


def _grounded_support_answer(
    question: str,
    order_details: dict,
    rider_location: dict,
    delay_info: dict,
) -> str | None:
    lowered = question.casefold()
    asks_where = any(word in lowered for word in ("where", "location", "track", "status"))
    asks_why = any(word in lowered for word in ("why", "late", "delay"))
    if not asks_where and not asks_why:
        return None

    status = order_details["status"]
    parts: list[str] = []
    if asks_where:
        if not rider_location["available"]:
            parts.append(
                f"Your order is {status}. {rider_location['reason']}."
            )
        else:
            lat = rider_location["lat"]
            lng = rider_location["lng"]
            online_state = "online" if rider_location["is_online"] else "offline"
            eta_seconds = rider_location["eta_seconds"]
            eta = (
                f"Estimated ETA: {max(0, (eta_seconds + 59) // 60)} min."
                if eta_seconds is not None
                else "ETA is unavailable."
            )
            parts.append(
                f"Your order is {status}. The rider is {online_state} at "
                f"{lat:.5f}, {lng:.5f}. {eta}"
            )

    if asks_why:
        reason = delay_info["delay_reason"]
        explanations = {
            "PAYMENT_PENDING": "Payment has not completed yet",
            "RESTAURANT_ACCEPTANCE_DELAY": "The restaurant has not accepted the paid order yet",
            "RESTAURANT_PREP_DELAY": "Restaurant preparation is taking longer than expected",
            "NO_RIDER_AVAILABLE": "The order is ready, but no rider is currently available",
            "RIDER_PICKUP_DELAY": "The assigned rider has not picked up the order yet",
            "DELIVERY_TRANSIT_DELAY": "The delivery is taking longer than expected in transit",
            "CANCELLED": "The order was cancelled",
            "ON_TIME": "The order is not currently classified as delayed",
        }
        explanation = explanations.get(reason, "The delay reason is unavailable")
        parts.append(f"{explanation}. Current order status: {status}.")

    return " ".join(parts)


def ask_support(db: Session, order_id: str, question: str, user: User) -> dict:
    # Verify access upfront before calling the LLM (also rejects unknown/unauthorized orders fast).
    order: Order = get_order_for_user(db, order_id, user)
    order_details = get_order_details(db, order.id, user)
    rider_location = get_rider_location(db, order.id, user)
    delay_info = get_order_delay_information(db, order.id, user)
    grounded_tools = [
        "get_order_details",
        "get_rider_location",
        "get_order_delay_information",
    ]
    grounded_answer = _grounded_support_answer(
        question, order_details, rider_location, delay_info
    )
    if grounded_answer is not None:
        return {
            "order_id": order.id,
            "answer": grounded_answer,
            "delay_reason": delay_info["delay_reason"],
            "tools_used": grounded_tools,
            "model": "database-tools",
        }

    messages: list[dict] = [
        {
            "role": "system",
            "content": (
                f"{SYSTEM_PROMPT}\nVerified tool results: "
                f"{json.dumps({'order_details': order_details, 'rider_location': rider_location, 'delay': delay_info})}"
            ),
        },
        {
            "role": "user",
            "content": f"Order ID: {order.id}\nQuestion: {question}",
        },
    ]

    tools_used: list[str] = grounded_tools.copy()
    answer = ""
    model_used = settings.groq_model if settings.groq_api_key else settings.ollama_model

    for _ in range(5):
        result, model_used = _call_llm(messages)
        assistant_msg = result.get("message") or {}
        tool_calls = assistant_msg.get("tool_calls") or []

        if not tool_calls:
            answer = (assistant_msg.get("content") or "").strip()
            break

        messages.append(
            {
                "role": "assistant",
                "content": assistant_msg.get("content") or "",
                "tool_calls": tool_calls,
            }
        )
        for call in tool_calls:
            func = call.get("function") or {}
            tool_name = str(func.get("name", ""))
            tool_args = func.get("arguments") or {}
            if isinstance(tool_args, str):
                try:
                    tool_args = json.loads(tool_args)
                except json.JSONDecodeError:
                    tool_args = {}
            tool_result = _execute_tool(db, user, tool_name, tool_args, order.id)
            tools_used.append(tool_name)
            tool_msg: dict = {"role": "tool", "content": json.dumps(tool_result)}
            if call.get("id"):
                tool_msg["tool_call_id"] = call["id"]
            messages.append(tool_msg)

    if not answer:
        raise AppError(
            503,
            "LLM_UNAVAILABLE",
            "LLM did not return a final grounded response",
        )

    return {
        "order_id": order.id,
        "answer": answer,
        "delay_reason": delay_info["delay_reason"],
        "tools_used": tools_used,
        "model": model_used,
    }

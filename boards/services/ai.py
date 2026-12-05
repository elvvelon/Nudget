"""Groq LLM integration: board context serialization, AI chat and goal-to-tasks breakdown."""

import json
import logging
from urllib import error, request

from django.conf import settings
from django.db.models import Prefetch
from rest_framework import status
from rest_framework.exceptions import APIException, ValidationError

from boards.models import Board, BoardMember, Card, Column

logger = logging.getLogger(__name__)

MAX_HISTORY_MESSAGES = 10
VALID_PRIORITIES = {choice.value for choice in Card.Priority}


class AINotConfiguredError(APIException):
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    default_detail = "AI assistant is not configured (missing GROQ_API_KEY)."
    default_code = "ai_not_configured"


class AIRateLimitError(APIException):
    status_code = status.HTTP_429_TOO_MANY_REQUESTS
    default_detail = "AI provider rate limit exceeded. Please try again in a moment."
    default_code = "ai_rate_limit"


class AIServiceError(APIException):
    status_code = status.HTTP_502_BAD_GATEWAY
    default_detail = "AI service failed to generate a valid response."
    default_code = "ai_service_error"


def serialize_board_for_ai(board: Board) -> dict:
    """Build a compact JSON-serializable snapshot of the entire board from the DB.

    Includes board metadata, members, columns, existing cards and subtasks so the LLM
    understands project context and avoids suggesting duplicate tasks.
    """
    members = BoardMember.objects.filter(board=board).select_related("user")
    columns = (
        Column.objects.filter(board=board)
        .prefetch_related(
            Prefetch(
                "cards",
                queryset=Card.objects.prefetch_related("assignees", "subtasks").order_by("position"),
            )
        )
        .order_by("position")
    )

    return {
        "board": {
            "id": board.id,
            "title": board.title,
            "description": board.description,
        },
        "members": [
            {
                "id": membership.user_id,
                "username": membership.user.username,
                "display_name": membership.user.display_name or membership.user.username,
                "role": membership.role,
            }
            for membership in members
        ],
        "columns": [
            {
                "id": column.id,
                "title": column.title,
                "is_done_column": column.is_done_column,
                "cards": [
                    {
                        "id": card.id,
                        "title": card.title,
                        "description": card.description,
                        "priority": card.priority,
                        "due_date": card.due_date.isoformat() if card.due_date else None,
                        "assignees": [
                            user.display_name or user.username for user in card.assignees.all()
                        ],
                        "subtasks": [
                            {"title": sub.title, "is_completed": sub.is_completed}
                            for sub in card.subtasks.all()
                        ],
                    }
                    for card in column.cards.all()
                ],
            }
            for column in columns
        ],
    }


def call_groq(
    messages: list[dict], *, json_mode: bool = False, temperature: float = 0.4
) -> tuple[str, str]:
    """Send a chat completion request to Groq's OpenAI-compatible REST API.

    Returns (reply_text, model_name).
    """
    api_key = getattr(settings, "GROQ_API_KEY", "")
    if not api_key:
        raise AINotConfiguredError()

    api_url = getattr(
        settings, "GROQ_API_URL", "https://api.groq.com/openai/v1/chat/completions"
    )
    model = getattr(settings, "GROQ_MODEL", "openai/gpt-oss-120b")
    timeout = getattr(settings, "GROQ_TIMEOUT_SECONDS", 30)

    payload = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
    }
    if json_mode:
        payload["response_format"] = {"type": "json_object"}

    req = request.Request(
        api_url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": "Nudget/1.0",
        },
        method="POST",
    )

    try:
        with request.urlopen(req, timeout=timeout) as response:
            data = json.loads(response.read().decode("utf-8"))
    except error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:500]
        logger.warning("Groq API HTTP %s: %s", exc.code, body)
        if exc.code == 429:
            raise AIRateLimitError() from exc
        raise AIServiceError() from exc
    except (error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        logger.warning("Groq API request failed: %s", exc)
        raise AIServiceError() from exc

    try:
        content = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        logger.warning("Unexpected Groq response structure: %s", data)
        raise AIServiceError() from exc

    return content, model


def chat_with_board_assistant(
    board: Board, message: str, history: list[dict] | None = None
) -> dict:
    """Answer a user's question using the full current board state as context."""
    board_json = json.dumps(serialize_board_for_ai(board), ensure_ascii=False)

    system_prompt = (
        "You are Nudget AI, a concise, practical Kanban & anti-procrastination assistant.\n"
        "You are given the full current state of the user's Kanban board in JSON below.\n"
        "Rules:\n"
        "- Reply in the same language as the user's message.\n"
        "- Base your answers strictly on the provided board data; do not invent tasks or members.\n"
        "- Help with prioritization, spotting bottlenecks, suggesting next steps, or clarifying scope.\n"
        "- Keep responses structured and concise.\n\n"
        f"CURRENT BOARD STATE (JSON):\n{board_json}"
    )

    messages = [{"role": "system", "content": system_prompt}]
    for item in (history or [])[-MAX_HISTORY_MESSAGES:]:
        role = item.get("role")
        content = str(item.get("content", "")).strip()
        if role in ("user", "assistant") and content:
            messages.append({"role": role, "content": content})
    messages.append({"role": "user", "content": message})

    reply, model = call_groq(messages, json_mode=False, temperature=0.5)
    return {"reply": reply.strip(), "model": model}


def _parse_json_response(raw_text: str) -> dict:
    """Parse JSON returned by the LLM, stripping markdown code fences if present."""
    cleaned = raw_text.strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if len(lines) >= 2 and lines[-1].strip() == "```":
            cleaned = "\n".join(lines[1:-1]).strip()
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        logger.warning("Failed to parse LLM JSON output: %s", raw_text[:500])
        raise AIServiceError("AI returned invalid JSON.") from exc
    if not isinstance(parsed, dict):
        raise AIServiceError("AI JSON root must be an object.")
    return parsed


def _sanitize_subtasks(raw_subtasks) -> list[str]:
    """Normalize subtask entries whether the model returns plain strings or {'title': ...} dicts."""
    if not isinstance(raw_subtasks, list):
        return []
    result = []
    for item in raw_subtasks:
        text = item.get("title", "") if isinstance(item, dict) else item
        title = str(text).strip()[:200]
        if title:
            result.append(title)
    return result


def generate_task_breakdown(
    board: Board, goal: str, target_column: Column | None = None
) -> dict:
    """Ask Groq to break a high-level goal into a validated JSON draft of cards and subtasks."""
    default_column = (
        target_column
        or board.columns.filter(is_done_column=False).order_by("position").first()
        or board.columns.order_by("position").first()
    )
    if default_column is None:
        raise ValidationError("This board has no columns to place generated tasks into.")

    snapshot = serialize_board_for_ai(board)
    board_json = json.dumps(snapshot, ensure_ascii=False)
    valid_column_ids = {col["id"] for col in snapshot["columns"]}
    valid_member_ids = {member["id"] for member in snapshot["members"]}

    system_prompt = (
        "You are Nudget AI, an expert project planner for Kanban teams.\n"
        "Given the current board JSON and a user's high-level goal, break the goal down into "
        "concrete, actionable Kanban task cards with checklists (subtasks).\n\n"
        "You MUST respond ONLY with a valid JSON object matching this exact schema:\n"
        "{\n"
        '  "summary": "Short 1-2 sentence overview of the breakdown",\n'
        '  "tasks": [\n'
        "    {\n"
        '      "title": "Short actionable card title (max 200 chars)",\n'
        '      "description": "Clear implementation details and acceptance criteria",\n'
        '      "priority": "low | medium | high | critical",\n'
        f'      "column_id": {default_column.id},\n'
        '      "assignee_ids": [],\n'
        '      "subtasks": ["Concrete checklist item 1", "Concrete checklist item 2"]\n'
        "    }\n"
        "  ]\n"
        "}\n\n"
        "Rules:\n"
        "- Respond in the SAME language as the user's goal.\n"
        "- Inspect the existing cards in the board JSON and DO NOT duplicate tasks that already exist.\n"
        "- Generate between 3 and 10 well-scoped cards, each with 1 to 5 concise subtasks.\n"
        f"- Use column_id {default_column.id} unless another non-done column from the board clearly fits better.\n"
        "- Only include user IDs from the board's members list in assignee_ids; leave [] if unsure.\n"
        "- Output raw JSON only, with no markdown fences or extra text.\n\n"
        f"CURRENT BOARD STATE (JSON):\n{board_json}"
    )

    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": f"Goal:\n{goal}"},
    ]

    raw_content, model = call_groq(messages, json_mode=True, temperature=0.3)
    parsed = _parse_json_response(raw_content)

    raw_tasks = parsed.get("tasks")
    if not isinstance(raw_tasks, list):
        raise AIServiceError("AI response is missing a valid 'tasks' list.")

    sanitized_tasks = []
    for raw_task in raw_tasks:
        if not isinstance(raw_task, dict):
            continue
        title = str(raw_task.get("title", "")).strip()[:200]
        if not title:
            continue

        description = str(raw_task.get("description", "")).strip()
        priority = str(raw_task.get("priority", Card.Priority.MEDIUM)).lower().strip()
        if priority not in VALID_PRIORITIES:
            priority = Card.Priority.MEDIUM

        column_id = raw_task.get("column_id")
        if column_id not in valid_column_ids:
            column_id = default_column.id

        raw_assignees = raw_task.get("assignee_ids") or []
        assignee_ids = []
        if isinstance(raw_assignees, list):
            for uid in raw_assignees:
                if isinstance(uid, int) and uid in valid_member_ids and uid not in assignee_ids:
                    assignee_ids.append(uid)

        sanitized_tasks.append(
            {
                "title": title,
                "description": description,
                "priority": priority,
                "column_id": column_id,
                "assignee_ids": assignee_ids,
                "subtasks": _sanitize_subtasks(raw_task.get("subtasks")),
            }
        )

    if not sanitized_tasks:
        raise AIServiceError("AI returned no valid tasks.")

    return {
        "summary": str(parsed.get("summary", "")).strip(),
        "tasks": sanitized_tasks,
        "model": model,
    }

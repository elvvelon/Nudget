"""Business logic for Discord assignment notifications, manual nudges and auto-nudges."""

from collections import defaultdict
from datetime import timedelta

from django.conf import settings
from django.db.models import F, Q
from django.utils import timezone
from rest_framework import status
from rest_framework.exceptions import APIException, ValidationError

from boards.models import Board, BoardMember, Card, CardActivity

from .discord import format_mention, format_mentions, send_discord_webhook

DEFAULT_MANUAL_NUDGE_COOLDOWN_HOURS = 1


class NudgeCooldownError(APIException):
    status_code = status.HTTP_429_TOO_MANY_REQUESTS
    default_detail = "This card was nudged recently. Please wait before nudging again."
    default_code = "nudge_cooldown"


class DiscordWebhookError(APIException):
    status_code = status.HTTP_502_BAD_GATEWAY
    default_detail = "Failed to deliver reminder to Discord."
    default_code = "discord_webhook_error"


def _pluralize_tasks(count: int) -> str:
    noun = "task" if count == 1 else "tasks"
    return f"**{count}** stale {noun}"


def notify_card_assigned(card: Card, new_assignees: list, assigned_by=None) -> bool:
    """Notify newly assigned users in the board's Discord channel."""
    board = card.column.board
    if not board.discord_webhook_url:
        return False

    recipients = [user for user in new_assignees if user != assigned_by]
    if not recipients:
        return False

    mentions = format_mentions(recipients)
    content = (
        f"📌 {mentions} — you have been assigned a new task **{card.title}** "
        f"(column *{card.column.title}* on board *{board.title}*)."
    )
    return send_discord_webhook(board.discord_webhook_url, content=content)


def send_manual_nudge(card: Card, nudged_by, now=None, target_user_ids=None) -> Card:
    """Send a manual Discord reminder to selected board members or all card assignees."""
    now = now or timezone.now()
    board = card.column.board

    if not board.discord_webhook_url:
        raise ValidationError("Discord webhook URL is not configured for this board.")
    if card.column.is_done_column:
        raise ValidationError("Cannot nudge a card in a Done column.")

    if target_user_ids is None:
        recipients = list(card.assignees.all())
        if not recipients:
            raise ValidationError("This card has no assignees to nudge.")
    else:
        if not isinstance(target_user_ids, list) or not target_user_ids:
            raise ValidationError("Select at least one user to nudge.")
        try:
            requested_ids = list(dict.fromkeys(int(uid) for uid in target_user_ids))
        except (TypeError, ValueError) as exc:
            raise ValidationError("user_ids must be a list of user IDs.") from exc

        memberships = (
            BoardMember.objects.filter(board=board, user_id__in=requested_ids)
            .select_related("user")
        )
        users_by_id = {m.user_id: m.user for m in memberships}
        if len(users_by_id) != len(requested_ids):
            raise ValidationError("Every nudged user must be a member of this board.")
        recipients = [users_by_id[uid] for uid in requested_ids]

    cooldown_hours = getattr(
        settings, "MANUAL_NUDGE_COOLDOWN_HOURS", DEFAULT_MANUAL_NUDGE_COOLDOWN_HOURS
    )
    if card.last_nudged_at and now - card.last_nudged_at < timedelta(hours=cooldown_hours):
        raise NudgeCooldownError()

    mentions = format_mentions(recipients)
    content = (
        f"🔔 {mentions} — {nudged_by} is nudging you about **{card.title}** "
        f"(column *{card.column.title}* on board *{board.title}*)."
    )
    if not send_discord_webhook(board.discord_webhook_url, content=content):
        raise DiscordWebhookError()

    # Use QuerySet.update so Card.updated_at (auto_now=True) is not overwritten.
    Card.objects.filter(pk=card.pk).update(last_nudged_at=now)
    card.last_nudged_at = now

    CardActivity.objects.bulk_create(
        [
            CardActivity(
                card=card,
                user=nudged_by,
                target_user=recipient,
                action_type=CardActivity.ActionType.NUDGED,
            )
            for recipient in recipients
        ]
    )
    return card


def _build_board_digest(board: Board, cards_by_user: dict) -> str:
    """Format a single Discord digest message grouping stale cards per assignee."""
    lines = [f'⏰ **Reminders for board "{board.title}"**']
    for user in sorted(cards_by_user.keys(), key=lambda u: u.id):
        cards = cards_by_user[user]
        titles = ", ".join(f"*{card.title}*" for card in cards)
        lines.append(
            f"• {format_mention(user)} — you have {_pluralize_tasks(len(cards))}: {titles}"
        )
    return "\n".join(lines)


def run_auto_nudges(*, dry_run: bool = False, now=None) -> dict:
    """Find stagnant cards on all enabled boards and send grouped Discord digests."""
    now = now or timezone.now()
    summary = {
        "boards_checked": 0,
        "boards_notified": 0,
        "cards_nudged": 0,
        "failed_boards": 0,
    }

    boards = Board.objects.filter(auto_nudge_enabled=True).exclude(discord_webhook_url="")
    for board in boards:
        summary["boards_checked"] += 1
        cooldown_cutoff = now - timedelta(hours=board.nudge_cooldown_hours)

        candidates = (
            Card.objects.filter(
                column__board=board,
                column__is_done_column=False,
                auto_nudge_count__lt=board.max_auto_nudges,
                assignees__isnull=False,
            )
            .filter(Q(last_nudged_at__isnull=True) | Q(last_nudged_at__lte=cooldown_cutoff))
            .distinct()
            .select_related("column")
            .prefetch_related("assignees")
        )

        stale_cards = [
            card
            for card in candidates
            if card.updated_at <= now - timedelta(days=card.column.stagnation_days)
        ]
        if not stale_cards:
            continue

        cards_by_user = defaultdict(list)
        for card in stale_cards:
            for assignee in card.assignees.all():
                cards_by_user[assignee].append(card)

        message = _build_board_digest(board, cards_by_user)
        if dry_run:
            summary["boards_notified"] += 1
            summary["cards_nudged"] += len(stale_cards)
            continue

        if send_discord_webhook(board.discord_webhook_url, content=message):
            Card.objects.filter(pk__in=[card.pk for card in stale_cards]).update(
                last_nudged_at=now,
                auto_nudge_count=F("auto_nudge_count") + 1,
            )
            summary["boards_notified"] += 1
            summary["cards_nudged"] += len(stale_cards)
        else:
            summary["failed_boards"] += 1

    return summary

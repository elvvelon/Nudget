from django.db import transaction
from django.db.models import Max, Prefetch
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import mixins, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response

from .models import Board, BoardMember, Card, CardActivity, Column, Subtask
from .permissions import require_role
from .serializers import (
    AddMemberSerializer,
    AIBreakdownApplySerializer,
    AIBreakdownRequestSerializer,
    AIChatRequestSerializer,
    BoardDetailSerializer,
    BoardMemberSerializer,
    BoardSerializer,
    CardDetailSerializer,
    CardSerializer,
    ColumnSerializer,
    SubtaskSerializer,
)
from .services.ai import chat_with_board_assistant, generate_task_breakdown
from .services.nudges import notify_card_assigned, send_manual_nudge

OWNER = BoardMember.Role.OWNER
MEMBER = BoardMember.Role.MEMBER
VIEWER = BoardMember.Role.VIEWER

DEFAULT_COLUMNS = [
    ("To Do", False, 5),
    ("In Progress", False, 3),
    ("Review", False, 3),
    ("Done", True, 3),
]

CARD_TEXT_FIELDS = ["title", "description", "priority", "due_date"]


def next_position(queryset):
    """Position right after the last item, so new items go to the end of the list."""
    last = queryset.aggregate(last=Max("position"))["last"]
    return 0 if last is None else last + 1


class BoardViewSet(viewsets.ModelViewSet):
    """Boards the current user belongs to, plus member and column management.

    Boards where the user is not a member are hidden (404), not forbidden.
    """

    http_method_names = ["get", "post", "patch", "delete"]

    def get_queryset(self):
        queryset = (
            Board.objects.filter(members__user=self.request.user)
            .distinct()
            .order_by("-created_at")
        )
        if self.action == "retrieve":
            cards = Card.objects.prefetch_related("assignees", "subtasks")
            queryset = queryset.prefetch_related(
                Prefetch("members", queryset=BoardMember.objects.select_related("user")),
                Prefetch("columns__cards", queryset=cards),
            )
        return queryset

    def get_serializer_class(self):
        if self.action == "retrieve":
            return BoardDetailSerializer
        return BoardSerializer

    @transaction.atomic
    def perform_create(self, serializer):
        """Create the board, make the creator its owner and add the default columns."""
        board = serializer.save()
        BoardMember.objects.create(board=board, user=self.request.user, role=OWNER)
        Column.objects.bulk_create(
            Column(
                board=board,
                title=title,
                position=index,
                is_done_column=is_done,
                stagnation_days=stagnation_days,
            )
            for index, (title, is_done, stagnation_days) in enumerate(DEFAULT_COLUMNS)
        )

    def perform_update(self, serializer):
        require_role(self.request.user, serializer.instance, OWNER)
        serializer.save()

    def perform_destroy(self, instance):
        require_role(self.request.user, instance, OWNER)
        instance.delete()

    @action(detail=True, methods=["post"], url_path="members")
    def add_member(self, request, pk=None):
        """POST /api/boards/{id}/members/ — invite a user by username or email (owner only)."""
        board = self.get_object()
        require_role(request.user, board, OWNER)
        serializer = AddMemberSerializer(data=request.data, context={"board": board})
        serializer.is_valid(raise_exception=True)
        member = BoardMember.objects.create(
            board=board,
            user=serializer.validated_data["user"],
            role=serializer.validated_data["role"],
        )
        return Response(BoardMemberSerializer(member).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["patch", "delete"], url_path=r"members/(?P<member_id>\d+)")
    def member_detail(self, request, pk=None, member_id=None):
        """PATCH changes a member's role (owner only).
        DELETE removes a member (owner, or the member leaving the board).

        A board always keeps at least one owner.
        """
        board = self.get_object()
        member = get_object_or_404(BoardMember, pk=member_id, board=board)
        is_last_owner = (
            member.role == OWNER and board.members.filter(role=OWNER).count() == 1
        )

        if request.method == "PATCH":
            require_role(request.user, board, OWNER)
            role = serializers.ChoiceField(choices=BoardMember.Role.choices).run_validation(
                request.data.get("role")
            )
            if is_last_owner and role != OWNER:
                raise ValidationError("The board must keep at least one owner.")
            member.role = role
            member.save(update_fields=["role"])
            return Response(BoardMemberSerializer(member).data)

        if member.user != request.user:
            require_role(request.user, board, OWNER)
        if is_last_owner:
            raise ValidationError("The board must keep at least one owner.")
        member.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=True, methods=["post"], url_path="columns")
    def add_column(self, request, pk=None):
        """POST /api/boards/{id}/columns/ — add a column to the board (owner only)."""
        board = self.get_object()
        require_role(request.user, board, OWNER)
        serializer = ColumnSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        position = serializer.validated_data.get("position", next_position(board.columns))
        serializer.save(board=board, position=position)
        return Response(serializer.data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["post"], url_path="ai-chat")
    def ai_chat(self, request, pk=None):
        """POST /api/boards/{id}/ai-chat/ — chat with AI assistant using full board context (member+)."""
        board = self.get_object()
        require_role(request.user, board, MEMBER)
        serializer = AIChatRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        result = chat_with_board_assistant(
            board,
            message=serializer.validated_data["message"],
            history=serializer.validated_data["history"],
        )
        return Response(result, status=status.HTTP_200_OK)

    @action(detail=True, methods=["post"], url_path="ai-breakdown")
    def ai_breakdown(self, request, pk=None):
        """POST /api/boards/{id}/ai-breakdown/ — generate a JSON draft of tasks from a goal (member+)."""
        board = self.get_object()
        require_role(request.user, board, MEMBER)
        serializer = AIBreakdownRequestSerializer(data=request.data, context={"board": board})
        serializer.is_valid(raise_exception=True)
        result = generate_task_breakdown(
            board,
            goal=serializer.validated_data["goal"],
            target_column=serializer.validated_data.get("column"),
        )
        return Response(result, status=status.HTTP_200_OK)

    @action(detail=True, methods=["post"], url_path="ai-breakdown/apply")
    @transaction.atomic
    def ai_breakdown_apply(self, request, pk=None):
        """POST /api/boards/{id}/ai-breakdown/apply/ — save approved AI draft tasks to the board (member+)."""
        board = self.get_object()
        require_role(request.user, board, MEMBER)
        serializer = AIBreakdownApplySerializer(data=request.data, context={"board": board})
        serializer.is_valid(raise_exception=True)

        default_column = (
            board.columns.filter(is_done_column=False).order_by("position").first()
            or board.columns.order_by("position").first()
        )
        if default_column is None:
            raise ValidationError("This board has no columns to add tasks to.")

        column_positions = {}
        created_card_ids = []
        pending_notifications = []

        for task in serializer.validated_data["tasks"]:
            column = task.get("column") or default_column
            if column.id not in column_positions:
                column_positions[column.id] = next_position(column.cards)
            position = column_positions[column.id]
            column_positions[column.id] += 1

            card = Card.objects.create(
                column=column,
                title=task["title"],
                description=task.get("description", ""),
                priority=task.get("priority", Card.Priority.MEDIUM),
                due_date=task.get("due_date"),
                position=position,
            )
            created_card_ids.append(card.id)

            CardActivity.objects.create(
                card=card,
                user=request.user,
                action_type=CardActivity.ActionType.CREATED,
                destination_column=column,
            )

            subtasks = [title.strip() for title in task.get("subtasks", []) if title.strip()]
            if subtasks:
                Subtask.objects.bulk_create(
                    [
                        Subtask(card=card, title=title, position=idx)
                        for idx, title in enumerate(subtasks)
                    ]
                )

            assignees = list(task.get("assignees", []))
            if assignees:
                card.assignees.set(assignees)
                CardActivity.objects.bulk_create(
                    [
                        CardActivity(
                            card=card,
                            user=request.user,
                            target_user=assignee,
                            action_type=CardActivity.ActionType.ASSIGNED,
                        )
                        for assignee in assignees
                    ]
                )
                pending_notifications.append((card, assignees))

        if pending_notifications:
            def _dispatch_notifications():
                for card, assignees in pending_notifications:
                    notify_card_assigned(card, assignees, assigned_by=request.user)

            transaction.on_commit(_dispatch_notifications)

        cards_by_id = {
            card.id: card
            for card in Card.objects.filter(id__in=created_card_ids)
            .select_related("column__board")
            .prefetch_related(
                "assignees",
                "subtasks",
                Prefetch(
                    "activities",
                    queryset=CardActivity.objects.select_related(
                        "user", "target_user", "source_column", "destination_column"
                    ),
                ),
            )
        }
        ordered_cards = [cards_by_id[card_id] for card_id in created_card_ids]
        return Response(
            {
                "created_count": len(ordered_cards),
                "cards": CardDetailSerializer(ordered_cards, many=True).data,
            },
            status=status.HTTP_201_CREATED,
        )


class ColumnViewSet(
    mixins.UpdateModelMixin, mixins.DestroyModelMixin, viewsets.GenericViewSet
):
    """Edit or delete a column (owner only) and create cards inside it (member+)."""

    serializer_class = ColumnSerializer
    http_method_names = ["post", "patch", "delete"]

    def get_queryset(self):
        return Column.objects.filter(board__members__user=self.request.user).distinct()

    def perform_update(self, serializer):
        require_role(self.request.user, serializer.instance.board, OWNER)
        serializer.save()

    def perform_destroy(self, instance):
        require_role(self.request.user, instance.board, OWNER)
        instance.delete()

    @action(detail=True, methods=["post"], url_path="cards")
    @transaction.atomic
    def create_card(self, request, pk=None):
        """POST /api/columns/{id}/cards/ — create a card and log a 'created' activity (member+)."""
        column = self.get_object()
        require_role(request.user, column.board, MEMBER)
        serializer = CardSerializer(data=request.data, context={"board": column.board})
        serializer.is_valid(raise_exception=True)
        position = serializer.validated_data.get("position", next_position(column.cards))
        card = serializer.save(column=column, position=position)
        CardActivity.objects.create(
            card=card,
            user=request.user,
            action_type=CardActivity.ActionType.CREATED,
            destination_column=column,
        )
        assignees = list(card.assignees.all())
        if assignees:
            CardActivity.objects.bulk_create(
                [
                    CardActivity(
                        card=card,
                        user=request.user,
                        target_user=assignee,
                        action_type=CardActivity.ActionType.ASSIGNED,
                    )
                    for assignee in assignees
                ]
            )
            transaction.on_commit(
                lambda: notify_card_assigned(card, assignees, assigned_by=request.user)
            )
        return Response(CardSerializer(card).data, status=status.HTTP_201_CREATED)


class CardViewSet(
    mixins.RetrieveModelMixin,
    mixins.UpdateModelMixin,
    mixins.DestroyModelMixin,
    viewsets.GenericViewSet,
):
    """Read (viewer+), edit, move or delete a card (member+), and add subtasks (member+).

    Every change is written to the card's activity history.
    """

    http_method_names = ["get", "post", "patch", "delete"]

    def get_queryset(self):
        return (
            Card.objects.filter(column__board__members__user=self.request.user)
            .distinct()
            .select_related("column__board")
            .prefetch_related(
                "assignees",
                "subtasks",
                Prefetch(
                    "activities",
                    queryset=CardActivity.objects.select_related(
                        "user", "target_user", "source_column", "destination_column"
                    ),
                ),
            )
        )

    def get_serializer_class(self):
        if self.action == "retrieve":
            return CardDetailSerializer
        return CardSerializer

    @transaction.atomic
    def perform_update(self, serializer):
        """Save the change and log 'updated', 'assigned' and/or 'moved' activities."""
        card = serializer.instance
        board = card.column.board
        require_role(self.request.user, board, MEMBER)

        old_column = card.column
        old_assignees = set(card.assignees.all())
        old_text = {field: getattr(card, field) for field in CARD_TEXT_FIELDS}

        data = serializer.validated_data
        new_column = data.get("column", old_column)
        extra = {"auto_nudge_count": 0}
        if new_column != old_column and "position" not in data:
            extra["position"] = next_position(new_column.cards)
        card = serializer.save(**extra)

        def log(action_type, **fields):
            CardActivity.objects.create(
                card=card, user=self.request.user, action_type=action_type, **fields
            )

        if any(getattr(card, field) != old_text[field] for field in CARD_TEXT_FIELDS):
            log(CardActivity.ActionType.UPDATED)

        new_assignees = [user for user in card.assignees.all() if user not in old_assignees]
        for assignee in new_assignees:
            log(CardActivity.ActionType.ASSIGNED, target_user=assignee)
        if new_assignees:
            transaction.on_commit(
                lambda: notify_card_assigned(card, new_assignees, assigned_by=self.request.user)
            )

        if card.column != old_column:
            log(
                CardActivity.ActionType.MOVED,
                source_column=old_column,
                destination_column=card.column,
            )

    def perform_destroy(self, instance):
        require_role(self.request.user, instance.column.board, MEMBER)
        instance.delete()

    @action(detail=True, methods=["post"], url_path="nudge")
    def nudge(self, request, pk=None):
        """POST /api/cards/{id}/nudge/ — send a Discord reminder to selected users or assignees (member+)."""
        card = self.get_object()
        require_role(request.user, card.column.board, MEMBER)
        user_ids = request.data.get("user_ids") if isinstance(request.data, dict) else None
        send_manual_nudge(card, nudged_by=request.user, target_user_ids=user_ids)
        return Response(
            {"detail": "Reminder sent.", "last_nudged_at": card.last_nudged_at},
            status=status.HTTP_200_OK,
        )

    @action(detail=True, methods=["post"], url_path="subtasks")
    def add_subtask(self, request, pk=None):
        """POST /api/cards/{id}/subtasks/ — add a checklist item to the card (member+)."""
        card = self.get_object()
        require_role(request.user, card.column.board, MEMBER)
        serializer = SubtaskSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        position = serializer.validated_data.get("position", next_position(card.subtasks))
        serializer.save(card=card, position=position)
        Card.objects.filter(pk=card.pk).update(updated_at=timezone.now(), auto_nudge_count=0)
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class SubtaskViewSet(
    mixins.UpdateModelMixin, mixins.DestroyModelMixin, viewsets.GenericViewSet
):
    """Tick, rename, reorder or delete a checklist item (member+)."""

    serializer_class = SubtaskSerializer
    http_method_names = ["patch", "delete"]

    def get_queryset(self):
        return (
            Subtask.objects.filter(card__column__board__members__user=self.request.user)
            .distinct()
            .select_related("card__column__board")
        )

    def perform_update(self, serializer):
        require_role(self.request.user, serializer.instance.card.column.board, MEMBER)
        subtask = serializer.save()
        Card.objects.filter(pk=subtask.card_id).update(
            updated_at=timezone.now(), auto_nudge_count=0
        )

    def perform_destroy(self, instance):
        require_role(self.request.user, instance.card.column.board, MEMBER)
        card_id = instance.card_id
        instance.delete()
        Card.objects.filter(pk=card_id).update(updated_at=timezone.now(), auto_nudge_count=0)

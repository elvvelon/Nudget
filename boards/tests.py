"""Tests for the boards API: boards, members, columns, cards, subtasks, activity history, nudges and AI."""

import json
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.test import override_settings
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from users.models import User

from .models import Board, BoardMember, Card, CardActivity, Column, Subtask
from .services.nudges import run_auto_nudges

PASSWORD = "Str0ng-pass-123"


class BoardAPITestCase(APITestCase):
    """Common setup: a board owned by `owner`, with a member, a viewer and an outsider."""

    def setUp(self):
        self.owner = self.make_user("owner")
        self.member = self.make_user("member")
        self.viewer = self.make_user("viewer")
        self.outsider = self.make_user("outsider")

        self.login(self.owner)
        self.board = Board.objects.get(
            pk=self.client.post("/api/boards/", {"title": "Final project"}).data["id"]
        )
        BoardMember.objects.create(board=self.board, user=self.member, role="member")
        BoardMember.objects.create(board=self.board, user=self.viewer, role="viewer")
        self.todo = self.board.columns.get(title="To Do")
        self.done = self.board.columns.get(title="Done")

    def make_user(self, username):
        return User.objects.create_user(username, f"{username}@example.com", PASSWORD)

    def login(self, user):
        """Log in through the API and send the access token with every request."""
        tokens = self.client.post(
            "/api/auth/login/", {"username": user.username, "password": PASSWORD}
        ).data
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {tokens['access']}")

    def owner_membership(self):
        return BoardMember.objects.get(board=self.board, user=self.owner)


class BoardTests(BoardAPITestCase):
    def test_boards_require_login(self):
        self.client.credentials()

        response = self.client.get("/api/boards/")

        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_new_board_gets_owner_and_default_columns(self):
        self.assertEqual(self.owner_membership().role, "owner")
        self.assertEqual(
            list(self.board.columns.values_list("title", flat=True)),
            ["To Do", "In Progress", "Review", "Done"],
        )
        self.assertEqual(self.todo.stagnation_days, 5)
        self.assertEqual(self.board.columns.get(title="In Progress").stagnation_days, 3)
        self.assertTrue(self.done.is_done_column)

    def test_list_shows_only_my_boards(self):
        Board.objects.create(title="Someone else's board")

        response = self.client.get("/api/boards/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([board["title"] for board in response.data], ["Final project"])
        self.assertEqual(response.data[0]["my_role"], "owner")

    def test_detail_contains_members_and_columns(self):
        response = self.client.get(f"/api/boards/{self.board.id}/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data["members"]), 3)
        self.assertEqual(len(response.data["columns"]), 4)

    def test_outsider_gets_404_not_403(self):
        """Boards of other teams are hidden, so their existence is not revealed."""
        self.login(self.outsider)

        response = self.client.get(f"/api/boards/{self.board.id}/")

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_owner_can_rename_board(self):
        response = self.client.patch(f"/api/boards/{self.board.id}/", {"title": "Nudget"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.board.refresh_from_db()
        self.assertEqual(self.board.title, "Nudget")

    def test_member_cannot_rename_or_delete_board(self):
        self.login(self.member)

        patch = self.client.patch(f"/api/boards/{self.board.id}/", {"title": "Mine"})
        delete = self.client.delete(f"/api/boards/{self.board.id}/")

        self.assertEqual(patch.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(delete.status_code, status.HTTP_403_FORBIDDEN)
        self.assertTrue(Board.objects.filter(pk=self.board.id).exists())

    def test_owner_can_delete_board(self):
        response = self.client.delete(f"/api/boards/{self.board.id}/")

        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(Board.objects.filter(pk=self.board.id).exists())


class MemberTests(BoardAPITestCase):
    def members_url(self, member_id=None):
        url = f"/api/boards/{self.board.id}/members/"
        return f"{url}{member_id}/" if member_id else url

    def test_owner_invites_user_by_email(self):
        response = self.client.post(
            self.members_url(), {"email": "outsider@example.com", "role": "viewer"}
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data["role"], "viewer")
        self.assertTrue(
            BoardMember.objects.filter(board=self.board, user=self.outsider).exists()
        )

    def test_invite_needs_exactly_one_of_username_or_email(self):
        response = self.client.post(self.members_url(), {"role": "member"})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_cannot_invite_existing_member(self):
        response = self.client.post(self.members_url(), {"username": "member"})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_member_cannot_invite(self):
        self.login(self.member)

        response = self.client.post(self.members_url(), {"username": "outsider"})

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_owner_changes_member_role(self):
        membership = BoardMember.objects.get(board=self.board, user=self.viewer)

        response = self.client.patch(self.members_url(membership.id), {"role": "member"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        membership.refresh_from_db()
        self.assertEqual(membership.role, "member")

    def test_last_owner_cannot_be_demoted(self):
        response = self.client.patch(
            self.members_url(self.owner_membership().id), {"role": "member"}
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self.owner_membership().role, "owner")

    def test_last_owner_cannot_leave(self):
        response = self.client.delete(self.members_url(self.owner_membership().id))

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_member_can_leave_board(self):
        membership = BoardMember.objects.get(board=self.board, user=self.member)
        self.login(self.member)

        response = self.client.delete(self.members_url(membership.id))

        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(BoardMember.objects.filter(pk=membership.id).exists())

    def test_member_cannot_remove_someone_else(self):
        membership = BoardMember.objects.get(board=self.board, user=self.viewer)
        self.login(self.member)

        response = self.client.delete(self.members_url(membership.id))

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)


class ColumnTests(BoardAPITestCase):
    def test_owner_adds_column_to_the_end(self):
        response = self.client.post(
            f"/api/boards/{self.board.id}/columns/", {"title": "Backlog"}
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data["position"], 4)

    def test_member_cannot_add_column(self):
        self.login(self.member)

        response = self.client.post(
            f"/api/boards/{self.board.id}/columns/", {"title": "Backlog"}
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_owner_renames_and_deletes_column(self):
        rename = self.client.patch(f"/api/columns/{self.todo.id}/", {"title": "Backlog"})
        delete = self.client.delete(f"/api/columns/{self.done.id}/")

        self.assertEqual(rename.status_code, status.HTTP_200_OK)
        self.assertEqual(delete.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(Column.objects.filter(pk=self.done.id).exists())

    def test_member_cannot_delete_column(self):
        self.login(self.member)

        response = self.client.delete(f"/api/columns/{self.todo.id}/")

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)


class CardTests(BoardAPITestCase):
    def create_card(self, column=None, **data):
        column = column or self.todo
        return self.client.post(
            f"/api/columns/{column.id}/cards/", {"title": "Write tests", **data}
        )

    def test_member_creates_card_and_activity_is_logged(self):
        self.login(self.member)

        response = self.create_card(priority="high")

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data["priority"], "high")
        card = Card.objects.get(pk=response.data["id"])
        self.assertEqual(card.activities.get().action_type, "created")

    def test_viewer_cannot_create_card(self):
        self.login(self.viewer)

        response = self.create_card()

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_new_cards_go_to_the_end_of_the_column(self):
        first = self.create_card().data
        second = self.create_card().data

        self.assertEqual((first["position"], second["position"]), (0, 1))

    def test_assignee_must_be_board_member(self):
        response = self.create_card(assignee_ids=[self.outsider.id])

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("assignee_ids", response.data)

    def test_card_cannot_move_to_another_board(self):
        card_id = self.create_card().data["id"]
        other_board_id = self.client.post("/api/boards/", {"title": "Other"}).data["id"]
        foreign_column = Column.objects.filter(board_id=other_board_id).first()

        response = self.client.patch(
            f"/api/cards/{card_id}/", {"column_id": foreign_column.id}
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("column_id", response.data)

    def test_moving_card_logs_moved_activity(self):
        card_id = self.create_card().data["id"]

        response = self.client.patch(f"/api/cards/{card_id}/", {"column_id": self.done.id})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        moved = CardActivity.objects.get(card_id=card_id, action_type="moved")
        self.assertEqual(moved.source_column, self.todo)
        self.assertEqual(moved.destination_column, self.done)

    def test_assigning_and_editing_card_are_logged(self):
        card_id = self.create_card().data["id"]

        self.client.patch(
            f"/api/cards/{card_id}/",
            {"assignee_ids": [self.member.id, self.owner.id], "title": "Write more tests"},
        )

        actions = set(
            CardActivity.objects.filter(card_id=card_id).values_list("action_type", flat=True)
        )
        self.assertEqual(actions, {"created", "updated", "assigned"})
        self.assertEqual(
            CardActivity.objects.filter(card_id=card_id, action_type="assigned").count(), 2
        )

    def test_viewer_can_read_card_with_history(self):
        card_id = self.create_card().data["id"]
        self.login(self.viewer)

        response = self.client.get(f"/api/cards/{card_id}/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data["activities"]), 1)
        self.assertEqual(response.data["subtasks"], [])

    def test_viewer_cannot_edit_or_delete_card(self):
        card_id = self.create_card().data["id"]
        self.login(self.viewer)

        patch = self.client.patch(f"/api/cards/{card_id}/", {"title": "Hacked"})
        delete = self.client.delete(f"/api/cards/{card_id}/")

        self.assertEqual(patch.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(delete.status_code, status.HTTP_403_FORBIDDEN)

    def test_outsider_gets_404_for_card(self):
        card_id = self.create_card().data["id"]
        self.login(self.outsider)

        response = self.client.get(f"/api/cards/{card_id}/")

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_member_deletes_card(self):
        card_id = self.create_card().data["id"]
        self.login(self.member)

        response = self.client.delete(f"/api/cards/{card_id}/")

        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(Card.objects.filter(pk=card_id).exists())


class SubtaskTests(BoardAPITestCase):
    def setUp(self):
        super().setUp()
        self.card = Card.objects.create(column=self.todo, title="Write tests")

    def test_member_adds_subtask(self):
        self.login(self.member)

        response = self.client.post(
            f"/api/cards/{self.card.id}/subtasks/", {"title": "Auth tests"}
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertFalse(response.data["is_completed"])

    def test_viewer_cannot_add_subtask(self):
        self.login(self.viewer)

        response = self.client.post(
            f"/api/cards/{self.card.id}/subtasks/", {"title": "Auth tests"}
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_ticking_subtask_updates_board_progress(self):
        subtask = Subtask.objects.create(card=self.card, title="Auth tests")
        Subtask.objects.create(card=self.card, title="Board tests")

        response = self.client.patch(f"/api/subtasks/{subtask.id}/", {"is_completed": True})
        board = self.client.get(f"/api/boards/{self.board.id}/").data

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        card_on_board = board["columns"][0]["cards"][0]
        self.assertEqual(card_on_board["subtasks_total"], 2)
        self.assertEqual(card_on_board["subtasks_done"], 1)

    def test_member_deletes_subtask(self):
        subtask = Subtask.objects.create(card=self.card, title="Auth tests")
        self.login(self.member)

        response = self.client.delete(f"/api/subtasks/{subtask.id}/")

        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(Subtask.objects.filter(pk=subtask.id).exists())


class DiscordNudgeTests(BoardAPITestCase):
    WEBHOOK_URL = "https://discord.com/api/webhooks/123456/secret-token"

    def setUp(self):
        super().setUp()
        self.board.discord_webhook_url = self.WEBHOOK_URL
        self.board.auto_nudge_enabled = True
        self.board.save()
        self.in_progress = self.board.columns.get(title="In Progress")

        self.member.discord_id = "111222333"
        self.member.save(update_fields=["discord_id"])
        self.owner.display_name = "Team Lead"
        self.owner.save(update_fields=["display_name"])

    @patch("boards.services.nudges.send_discord_webhook", return_value=True)
    def test_assigning_card_sends_discord_notification_excluding_actor(self, mock_send):
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                f"/api/columns/{self.todo.id}/cards/",
                {"title": "Implement webhooks", "assignee_ids": [self.owner.id, self.member.id]},
            )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        mock_send.assert_called_once()
        _, kwargs = mock_send.call_args
        mentions_part = kwargs["content"].split("—")[0]
        self.assertIn("<@111222333>", mentions_part)
        self.assertNotIn("Team Lead", mentions_part)
        self.assertIn("Implement webhooks", kwargs["content"])

    @patch("boards.services.nudges.send_discord_webhook", return_value=True)
    def test_manual_nudge_mentions_all_assignees_and_preserves_updated_at(self, mock_send):
        card = Card.objects.create(column=self.in_progress, title="Fix auth")
        card.assignees.set([self.member, self.owner])
        old_updated_at = timezone.now() - timedelta(days=4)
        Card.objects.filter(pk=card.pk).update(updated_at=old_updated_at)

        self.login(self.member)
        response = self.client.post(f"/api/cards/{card.id}/nudge/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_send.assert_called_once()
        _, kwargs = mock_send.call_args
        self.assertIn("<@111222333>", kwargs["content"])
        self.assertIn("Team Lead", kwargs["content"])

        card.refresh_from_db()
        self.assertIsNotNone(card.last_nudged_at)
        self.assertEqual(card.updated_at, old_updated_at)
        self.assertEqual(
            CardActivity.objects.filter(card=card, action_type="nudged").count(), 2
        )

    @patch("boards.services.nudges.send_discord_webhook", return_value=True)
    def test_manual_nudge_enforces_permissions_and_cooldown(self, mock_send):
        card = Card.objects.create(column=self.in_progress, title="Fix auth")
        card.assignees.set([self.member])

        self.login(self.viewer)
        forbidden = self.client.post(f"/api/cards/{card.id}/nudge/")
        self.assertEqual(forbidden.status_code, status.HTTP_403_FORBIDDEN)

        self.login(self.owner)
        first = self.client.post(f"/api/cards/{card.id}/nudge/")
        second = self.client.post(f"/api/cards/{card.id}/nudge/")
        self.assertEqual(first.status_code, status.HTTP_200_OK)
        self.assertEqual(second.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertEqual(mock_send.call_count, 1)

    def test_manual_nudge_rejects_done_or_unassigned_cards(self):
        unassigned = Card.objects.create(column=self.todo, title="No owner")
        done_card = Card.objects.create(column=self.done, title="Finished")
        done_card.assignees.set([self.member])

        r1 = self.client.post(f"/api/cards/{unassigned.id}/nudge/")
        r2 = self.client.post(f"/api/cards/{done_card.id}/nudge/")

        self.assertEqual(r1.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(r2.status_code, status.HTTP_400_BAD_REQUEST)

    @patch("boards.services.nudges.send_discord_webhook", return_value=True)
    def test_manual_nudge_supports_targeted_user_ids(self, mock_send):
        card = Card.objects.create(column=self.in_progress, title="Target check")
        card.assignees.set([self.member, self.owner])

        bad = self.client.post(
            f"/api/cards/{card.id}/nudge/",
            {"user_ids": [self.outsider.id]},
            format="json",
        )
        self.assertEqual(bad.status_code, status.HTTP_400_BAD_REQUEST)

        response = self.client.post(
            f"/api/cards/{card.id}/nudge/",
            {"user_ids": [self.member.id]},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_send.assert_called_once()
        _, kwargs = mock_send.call_args
        mentions_part = kwargs["content"].split("—")[0]
        self.assertIn("<@111222333>", mentions_part)
        self.assertNotIn("Team Lead", mentions_part)
        self.assertEqual(
            CardActivity.objects.filter(card=card, action_type="nudged").count(), 1
        )

    @patch("boards.services.nudges.send_discord_webhook", return_value=True)
    def test_auto_nudge_respects_column_thresholds_and_stops_at_max(self, mock_send):
        now = timezone.now()

        # To Do needs 5 days: 4 days old should NOT trigger, 6 days old SHOULD trigger.
        todo_fresh = Card.objects.create(column=self.todo, title="Todo 4d")
        todo_stale = Card.objects.create(column=self.todo, title="Todo 6d")
        # In Progress needs 3 days: 4 days old SHOULD trigger.
        prog_stale = Card.objects.create(column=self.in_progress, title="InProg 4d")
        # Done should NEVER trigger.
        done_stale = Card.objects.create(column=self.done, title="Done 10d")

        for c in (todo_fresh, todo_stale, prog_stale, done_stale):
            c.assignees.set([self.member])

        Card.objects.filter(pk=todo_fresh.pk).update(updated_at=now - timedelta(days=4))
        Card.objects.filter(pk=todo_stale.pk).update(updated_at=now - timedelta(days=6))
        Card.objects.filter(pk=prog_stale.pk).update(updated_at=now - timedelta(days=4))
        Card.objects.filter(pk=done_stale.pk).update(updated_at=now - timedelta(days=10))

        # 1st auto-nudge
        summary = run_auto_nudges(now=now)
        self.assertEqual(summary["boards_notified"], 1)
        self.assertEqual(summary["cards_nudged"], 2)
        _, kwargs = mock_send.call_args
        self.assertIn("<@111222333>", kwargs["content"])
        self.assertIn("2", kwargs["content"])
        self.assertIn("Todo 6d", kwargs["content"])
        self.assertIn("InProg 4d", kwargs["content"])
        self.assertNotIn("Todo 4d", kwargs["content"])
        self.assertNotIn("Done 10d", kwargs["content"])

        # Within 24h cooldown: nothing sent
        summary_cd = run_auto_nudges(now=now + timedelta(hours=12))
        self.assertEqual(summary_cd["cards_nudged"], 0)

        # 2nd and 3rd auto-nudges succeed; todo_stale and prog_stale reach max_auto_nudges=3
        run_auto_nudges(now=now + timedelta(hours=25))
        run_auto_nudges(now=now + timedelta(hours=50))
        todo_stale.refresh_from_db()
        prog_stale.refresh_from_db()
        self.assertEqual(todo_stale.auto_nudge_count, 3)
        self.assertEqual(prog_stale.auto_nudge_count, 3)

        # At +75h only todo_fresh (which crossed 5 days at +25h) gets its 3rd nudge;
        # todo_stale and prog_stale are already stopped at 3.
        summary_75 = run_auto_nudges(now=now + timedelta(hours=75))
        self.assertEqual(summary_75["cards_nudged"], 1)
        todo_stale.refresh_from_db()
        prog_stale.refresh_from_db()
        todo_fresh.refresh_from_db()
        self.assertEqual(todo_stale.auto_nudge_count, 3)
        self.assertEqual(prog_stale.auto_nudge_count, 3)
        self.assertEqual(todo_fresh.auto_nudge_count, 3)

        # At +100h all stagnant cards have reached max_auto_nudges=3 -> nothing sent
        summary_stopped = run_auto_nudges(now=now + timedelta(hours=100))
        self.assertEqual(summary_stopped["cards_nudged"], 0)
        self.assertEqual(mock_send.call_count, 4)

        # Updating a subtask resets auto_nudge_count back to 0
        subtask = Subtask.objects.create(card=prog_stale, title="Step 1")
        self.client.patch(f"/api/subtasks/{subtask.id}/", {"is_completed": True})
        prog_stale.refresh_from_db()
        self.assertEqual(prog_stale.auto_nudge_count, 0)

    @patch("boards.services.nudges.send_discord_webhook", return_value=True)
    def test_management_command_dry_run_does_not_send(self, mock_send):
        card = Card.objects.create(column=self.in_progress, title="Stale task")
        card.assignees.set([self.member])
        Card.objects.filter(pk=card.pk).update(updated_at=timezone.now() - timedelta(days=5))

        out = StringIO()
        call_command("send_auto_nudges", "--dry-run", stdout=out)

        mock_send.assert_not_called()
        card.refresh_from_db()
        self.assertEqual(card.auto_nudge_count, 0)
        self.assertIn("[DRY RUN]", out.getvalue())
        self.assertIn("cards nudged 1", out.getvalue())


class AIAssistantTests(BoardAPITestCase):
    def setUp(self):
        super().setUp()
        self.in_progress = self.board.columns.get(title="In Progress")
        self.existing_card = Card.objects.create(
            column=self.in_progress, title="Existing Auth API", priority="high"
        )
        self.existing_card.assignees.set([self.member])
        Subtask.objects.create(card=self.existing_card, title="JWT login", is_completed=True)

    @patch(
        "boards.services.ai.call_groq",
        return_value=("Start by finishing Existing Auth API.", "openai/gpt-oss-120b"),
    )
    def test_ai_chat_passes_board_context_and_history(self, mock_groq):
        self.login(self.member)

        response = self.client.post(
            f"/api/boards/{self.board.id}/ai-chat/",
            {
                "message": "What should I focus on?",
                "history": [
                    {"role": "user", "content": "Hi"},
                    {"role": "assistant", "content": "Hello!"},
                ],
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["reply"], "Start by finishing Existing Auth API.")
        self.assertEqual(response.data["model"], "openai/gpt-oss-120b")

        messages = mock_groq.call_args.args[0]
        self.assertEqual(messages[0]["role"], "system")
        self.assertIn("Existing Auth API", messages[0]["content"])
        self.assertIn("JWT login", messages[0]["content"])
        self.assertEqual(messages[-1], {"role": "user", "content": "What should I focus on?"})
        self.assertEqual(len(messages), 4)

    @override_settings(GROQ_API_KEY="")
    def test_ai_chat_returns_503_when_api_key_missing(self):
        response = self.client.post(
            f"/api/boards/{self.board.id}/ai-chat/",
            {"message": "Hello"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)

    def test_viewer_cannot_use_ai_endpoints(self):
        self.login(self.viewer)

        r_chat = self.client.post(
            f"/api/boards/{self.board.id}/ai-chat/", {"message": "Hi"}, format="json"
        )
        r_break = self.client.post(
            f"/api/boards/{self.board.id}/ai-breakdown/", {"goal": "Build chat"}, format="json"
        )
        r_apply = self.client.post(
            f"/api/boards/{self.board.id}/ai-breakdown/apply/",
            {"tasks": [{"title": "Task"}]},
            format="json",
        )

        self.assertEqual(r_chat.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(r_break.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(r_apply.status_code, status.HTTP_403_FORBIDDEN)

    @patch("boards.services.ai.call_groq")
    def test_ai_breakdown_returns_sanitized_draft_without_saving(self, mock_groq):
        llm_payload = {
            "summary": "Plan for OAuth",
            "tasks": [
                {
                    "title": "Add Google OAuth",
                    "description": "Integrate OAuth flow",
                    "priority": "URGENT_INVALID",
                    "column_id": 999999,
                    "assignee_ids": [self.member.id, self.outsider.id, 999999],
                    "subtasks": ["Configure OAuth app", {"title": "Add callback endpoint"}],
                }
            ],
        }
        mock_groq.return_value = (json.dumps(llm_payload), "openai/gpt-oss-120b")

        response = self.client.post(
            f"/api/boards/{self.board.id}/ai-breakdown/",
            {"goal": "Add Google OAuth login"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["summary"], "Plan for OAuth")
        self.assertEqual(len(response.data["tasks"]), 1)

        task = response.data["tasks"][0]
        self.assertEqual(task["priority"], "medium")
        self.assertEqual(task["column_id"], self.todo.id)
        self.assertEqual(task["assignee_ids"], [self.member.id])
        self.assertEqual(task["subtasks"], ["Configure OAuth app", "Add callback endpoint"])
        # Draft endpoint must not write new cards to the DB
        self.assertEqual(Card.objects.filter(column__board=self.board).count(), 1)
        self.assertTrue(mock_groq.call_args.kwargs["json_mode"])

    @patch("boards.services.ai.call_groq", return_value=("not valid json", "openai/gpt-oss-120b"))
    def test_ai_breakdown_returns_502_on_invalid_json(self, _mock_groq):
        response = self.client.post(
            f"/api/boards/{self.board.id}/ai-breakdown/",
            {"goal": "Build something"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_502_BAD_GATEWAY)

    @patch("boards.services.nudges.send_discord_webhook", return_value=True)
    def test_ai_breakdown_apply_creates_cards_subtasks_and_notifies(self, mock_webhook):
        self.board.discord_webhook_url = "https://discord.com/api/webhooks/1/tok"
        self.board.save(update_fields=["discord_webhook_url"])
        self.member.discord_id = "555666777"
        self.member.save(update_fields=["discord_id"])

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                f"/api/boards/{self.board.id}/ai-breakdown/apply/",
                {
                    "tasks": [
                        {
                            "title": "Design schema",
                            "description": "Draft models",
                            "priority": "high",
                            "column_id": self.todo.id,
                            "assignee_ids": [self.member.id],
                            "subtasks": ["Create models", "Run migrations"],
                        },
                        {
                            "title": "Write API docs",
                            "priority": "low",
                            "subtasks": ["Update Postman"],
                        },
                    ]
                },
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data["created_count"], 2)
        self.assertEqual(len(response.data["cards"]), 2)

        first_card = Card.objects.get(title="Design schema")
        second_card = Card.objects.get(title="Write API docs")
        self.assertEqual((first_card.position, second_card.position), (0, 1))
        self.assertEqual(
            list(first_card.subtasks.values_list("title", flat=True)),
            ["Create models", "Run migrations"],
        )
        self.assertEqual(list(first_card.assignees.all()), [self.member])
        self.assertEqual(
            CardActivity.objects.filter(card=first_card, action_type="created").count(), 1
        )
        self.assertEqual(
            CardActivity.objects.filter(card=first_card, action_type="assigned").count(), 1
        )
        mock_webhook.assert_called_once()
        self.assertIn("<@555666777>", mock_webhook.call_args.kwargs["content"])

    def test_ai_breakdown_apply_rejects_foreign_column_or_outsider(self):
        other_board_id = self.client.post("/api/boards/", {"title": "Other"}).data["id"]
        foreign_column = Column.objects.filter(board_id=other_board_id).first()

        r_col = self.client.post(
            f"/api/boards/{self.board.id}/ai-breakdown/apply/",
            {"tasks": [{"title": "Bad col", "column_id": foreign_column.id}]},
            format="json",
        )
        r_user = self.client.post(
            f"/api/boards/{self.board.id}/ai-breakdown/apply/",
            {"tasks": [{"title": "Bad user", "assignee_ids": [self.outsider.id]}]},
            format="json",
        )

        self.assertEqual(r_col.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(r_user.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(Card.objects.filter(column__board=self.board).count(), 1)

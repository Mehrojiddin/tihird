import copy
import random
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

from telegram import Chat, User
from durak import (Durak, TeamGame, computer_action, apply_computer_action)


class ComputerEngineTests(unittest.TestCase):
    def test_200_complete_games_with_human_pauses(self):
        for seed in range(200):
            g = TeamGame(((1, -1), (-2, -3)), random.Random(seed))
            for step in range(10000):
                cards = g.deck + g.discard + sum(g.hands.values(), []) + [
                    c for pair in g.table for c in pair if c is not None]
                self.assertEqual(sorted(cards), list(range(36)))
                if g.finished:
                    break
                action = computer_action(g, {-1, -2, -3})
                if action is None:
                    # Emulate the human only after the real computer policy pauses.
                    action = computer_action(g, set(g.players))
                    self.assertIsNotNone(action, (seed, step))
                    self.assertEqual(action[0], 1)
                apply_computer_action(g, action)
                self.assertLessEqual(len(g.table), g.limit)
            else:
                self.fail(f'Game did not finish: {seed}')


class SoloAdapterTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.controller = Durak()
        self.api = NS(username='Footballbozibot', send_message=AsyncMock(return_value=NS(message_id=10)),
                      edit_message_text=AsyncMock(), get_chat_member=AsyncMock())
        self.context = NS(bot=self.api)
        self.command = NS(effective_chat=Chat(1, 'private'), effective_user=User(1, 'Игрок', False),
                          effective_message=NS(reply_text=AsyncMock()))
        await self.controller.solo_command(self.command, self.context)
        self.room = self.controller.rooms[1]

    def update(self, action, *args, player=1):
        button = (self.room.play_button(1, 'test', action, *args)
                  if action in ('attack', 'pass', 'pogon', 'take', 'defend')
                  else self.room.button('test', action, *args))
        return NS(callback_query=NS(data=button.callback_data, from_user=User(player, 'Игрок', False),
                  answer=AsyncMock(), message=NS(chat=Chat(1, 'private'))))

    async def click(self, action, *args):
        update = self.update(action, *args)
        await self.controller.callback(update, self.context)
        self.assertFalse(update.callback_query.answer.call_args.kwargs.get('show_alert'),
                         update.callback_query.answer.call_args)

    async def test_all_ten_lessons_through_buttons(self):
        await self.click('lesson')
        for stage in range(10):
            g = self.room.game
            self.assertFalse(g.pickup_streak)
            self.assertEqual(self.room.series.progress, [stage, 0])
            for card in ([17, 16] if stage == 9 else [8, 7]):
                await self.click('attack', card)
                self.assertTrue(g.taking)
                await self.click('pass')
            self.assertEqual(g.pickup_streak, [(0, -2), (0, -3)])
            await self.click('pogon')
            self.assertTrue(g.finished)
            self.assertEqual(g.awarded_pogon, 0)
            self.assertEqual(self.room.series.progress, [stage + 1, 0])
            if stage < 9:
                old = self.update('pogon')
                await self.click('next')
                await self.controller.callback(old, self.context)
                self.assertTrue(old.callback_query.answer.call_args.kwargs['show_alert'])
        self.assertEqual(self.room.series.winner, 0)
        for call in self.api.send_message.call_args_list + self.api.edit_message_text.call_args_list:
            self.assertEqual(call.kwargs['chat_id'], 1)

    async def test_random_start_and_no_overwrite(self):
        await self.click('start')
        self.assertFalse(self.room.lesson)
        self.assertLessEqual(len(self.room.game.deck), 12)
        game = self.room.game
        await self.controller.solo_command(self.command, self.context)
        self.assertIs(self.room.game, game)
        self.command.effective_message.reply_text.assert_awaited()

    async def test_duplicates_and_strangers_cannot_move(self):
        await self.click('lesson')
        move = self.update('attack', 8)
        await self.controller.callback(move, self.context)
        state = copy.deepcopy(self.room.game.hands)
        await self.controller.callback(move, self.context)
        self.assertTrue(move.callback_query.answer.call_args.kwargs['show_alert'])
        stranger = self.update('pass', player=99)
        await self.controller.callback(stranger, self.context)
        self.assertTrue(stranger.callback_query.answer.call_args.kwargs['show_alert'])
        self.assertEqual(self.room.game.hands, state)

    async def test_cancel_invalidates_solo_buttons(self):
        old = self.update('start')
        await self.controller.cancel(self.command, self.context)
        self.assertNotIn(1, self.controller.rooms)
        await self.controller.callback(old, self.context)
        self.assertTrue(old.callback_query.answer.call_args.kwargs['show_alert'])

    async def test_group_hands_are_private_and_cpu_batch_is_bounded(self):
        await self.click('lesson')
        self.room.chat_id = -100
        self.controller.rooms = {-100: self.room}
        self.api.send_message.reset_mock()
        self.api.edit_message_text.reset_mock()
        await self.controller.publish(self.room, self.api)
        for call in self.api.send_message.call_args_list + self.api.edit_message_text.call_args_list:
            self.assertIn(call.kwargs['chat_id'], (1, -100))
            if 'Ваши карты:' in call.kwargs['text']:
                self.assertEqual(call.kwargs['chat_id'], 1)
        self.room.game.attack(1, 8)
        self.controller.advance_computers(self.room, max_steps=0)
        self.assertTrue(self.room.computer_pending)
        self.controller.advance_computers(self.room)
        self.assertFalse(self.room.computer_pending)
        self.assertTrue(self.room.game.taking)

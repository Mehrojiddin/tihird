import asyncio
import copy
import random
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from telegram import Chat, Message, User
from telegram.error import Forbidden
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, PollAnswerHandler

import bot
from durak import Durak, Game, Room, RuleError, beats, register_durak


def fixture(hands, attacker=1, trump=3, deck=()):
    g = Game(list(hands), random.Random(1))
    g.hands = copy.deepcopy(hands)
    g.active = list(hands)
    g.attacker = attacker
    g.trump = trump
    g.deck = list(deck)
    g.discard = [c for c in range(36) if c not in g.deck and all(c not in h for h in hands.values())]
    g._new_round()
    return g


class RulesTests(unittest.TestCase):
    def test_deal_and_lowest_trump(self):
        for count in range(2, 7):
            for seed in range(20):
                g = Game(list(range(count)), random.Random(seed))
                self.assertEqual([len(h) for h in g.hands.values()], [6] * count)
                self.assertEqual(sorted(g.deck + sum(g.hands.values(), [])), list(range(36)))
                trumps = [(c % 9, p) for p, h in g.hands.items() for c in h if c // 9 == g.trump]
                self.assertEqual(g.attacker, min(trumps)[1] if trumps else 0)
                if g.deck:
                    self.assertEqual(g.deck[0], g.trump_card)

    def test_player_limits(self):
        for players in ([1], list(range(7)), [1, 1]):
            with self.assertRaises(RuleError):
                Game(players)

    def test_beating_all_pairs(self):
        for trump in range(4):
            for attack in range(36):
                for card in range(36):
                    expected = (card // 9 == attack // 9 and card % 9 > attack % 9) or (
                        card // 9 == trump != attack // 9)
                    self.assertEqual(beats(card, attack, trump), expected)

    def test_illegal_moves_do_not_mutate(self):
        g = fixture({1: [0, 9], 2: [1, 10], 3: [18, 20]})
        for action in (lambda: g.attack(3, 18), lambda: g.attack(2, 1),
                       lambda: g.attack(1, 35), lambda: g.take(2), lambda: g.pass_turn(1)):
            before = copy.deepcopy(g.__dict__)
            with self.assertRaises(RuleError):
                action()
            # rng is not changed by actions.
            self.assertEqual({k:v for k,v in g.__dict__.items() if k != 'rng'},
                             {k:v for k,v in before.items() if k != 'rng'})
        g.attack(1, 0)
        for action in (lambda: g.attack(3, 20), lambda: g.defend(1, 9, 0),
                       lambda: g.defend(2, 10, 0), lambda: g.defend(2, 1, -1)):
            with self.assertRaises(RuleError):
                action()

    def test_throw_rank_of_defense_and_limit(self):
        g = fixture({1: [0, 10, 19], 2: [1, 11], 3: [18, 28]})
        g.attack(1, 0)
        g.defend(2, 1, 0)
        g.attack(1, 10)  # rank of the defense card is allowed
        with self.assertRaises(RuleError):
            g.attack(3, 28)  # defender started with only two cards

    def test_take_allows_throw_and_skips_defender(self):
        g = fixture({1: [0, 9, 5], 2: [1, 2, 3], 3: [18, 20]})
        g.attack(1, 0)
        g.take(2)
        g.attack(3, 18)
        self.assertTrue(g.taking)
        with self.assertRaises(RuleError):
            g.defend(2, 1, 0)
        g.pass_turn(1)
        g.pass_turn(3)
        self.assertTrue({0, 18}.issubset(g.hands[2]))
        self.assertEqual(g.attacker, 3)

    def test_successful_defender_attacks_next(self):
        g = fixture({1: [0, 8], 2: [1, 7], 3: [18, 20]})
        g.attack(1, 0)
        g.defend(2, 1, 0)
        g.pass_turn(1)
        self.assertTrue(g.table)  # third player still has opportunity to throw
        g.pass_turn(3)
        self.assertEqual(g.attacker, 2)
        self.assertTrue({0, 1}.issubset(g.discard))

    def test_draw_order_defender_last(self):
        g = fixture({1: [0], 2: [1], 3: [18]}, deck=[27, 28, 29, 30, 31, 32, 33])
        g.attack(1, 0)
        g.defend(2, 1, 0)
        self.assertEqual(g.hands[1], [33, 32, 31, 30, 29, 28])
        self.assertEqual(g.hands[3], [18, 27])
        self.assertEqual(g.hands[2], [])
        self.assertNotIn(2, g.active)

    def test_loser_and_draw(self):
        g = fixture({1: [0], 2: [1]})
        g.attack(1, 0)
        g.take(2)
        self.assertTrue(g.finished)
        self.assertEqual(g.loser, 2)
        g = fixture({1: [0], 2: [1]})
        g.attack(1, 0)
        g.defend(2, 1, 0)
        self.assertTrue(g.finished)
        self.assertIsNone(g.loser)

    def test_500_complete_games_card_conservation(self):
        for count in range(2, 7):
            for seed in range(100):
                rng = random.Random(seed)
                g = Game(list(range(count)), rng)
                for step in range(10000):
                    cards = g.deck + g.discard + sum(g.hands.values(), []) + [
                        c for pair in g.table for c in pair if c is not None]
                    self.assertEqual(sorted(cards), list(range(36)))
                    if g.finished:
                        self.assertLessEqual(len(g.active), 1)
                        break
                    if not g.table:
                        g.attack(g.attacker, rng.choice(g.hands[g.attacker]))
                        continue
                    target = next((i for i, (_, b) in enumerate(g.table) if b is None), None)
                    if target is not None and not g.taking:
                        options = [c for c in g.hands[g.defender] if beats(c, g.table[target][0], g.trump)]
                        if options and rng.random() < .9:
                            g.defend(g.defender, rng.choice(options), target)
                        else:
                            g.take(g.defender)
                        continue
                    candidates = [p for p in g.active if p != g.defender and g.hands[p] and p not in g.passed]
                    self.assertTrue(candidates)
                    p = rng.choice(candidates)
                    options = [c for c in g.hands[p] if g.can_attack(p, c)]
                    if options and rng.random() < .7:
                        g.attack(p, rng.choice(options))
                    else:
                        g.pass_turn(p)
                else:
                    self.fail(f"Game did not terminate: players={count}, seed={seed}")


class AdapterTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.controller = Durak()
        self.room = Room(-100, 1, 'Тест')
        self.controller.rooms[-100] = self.room
        self.api = NS(username='Footballbozibot', send_message=AsyncMock(return_value=NS(message_id=10)),
                      edit_message_text=AsyncMock(), get_chat_member=AsyncMock())
        self.context = NS(bot=self.api)

    def update(self, player, action, *args, revision=None, private=False):
        data = self.room.data(action, *args)
        if revision is not None:
            fields = data.split(':')
            fields[2] = str(revision)
            data = ':'.join(fields)
        query = NS(data=data, from_user=User(player, f'Игрок {player}', False), answer=AsyncMock(),
                   message=NS(chat=Chat(player if private else -100, 'private' if private else 'group')))
        return NS(callback_query=query)

    async def click(self, player, action, *args, **kwargs):
        update = self.update(player, action, *args, **kwargs)
        await self.controller.callback(update, self.context)
        return update.callback_query

    async def test_lobby_start_and_private_cards(self):
        await self.click(1, 'join')
        await self.click(2, 'join')
        await self.click(2, 'start')
        self.assertIsNone(self.room.game)
        await self.click(1, 'start')
        self.assertIsNotNone(self.room.game)
        for call in self.api.edit_message_text.call_args_list:
            if 'Ваши карты:' in call.kwargs['text']:
                self.assertIn(call.kwargs['chat_id'], (1, 2))
        for p in (1, 2):
            text, markup = self.controller.hand(self.room, p)
            self.assertIn('Ваши карты:', text)
            for row in markup.inline_keyboard:
                for b in row:
                    self.assertLessEqual(len(b.callback_data.encode()), 64)

    async def test_blocked_dm_does_not_join(self):
        self.api.send_message.side_effect = Forbidden('blocked')
        q = await self.click(1, 'join')
        self.assertFalse(self.room.names)
        self.assertTrue(q.answer.call_args.kwargs['show_alert'])

    async def test_blocked_before_start_does_not_deal(self):
        self.room.names = {1: 'А', 2: 'Б'}
        self.api.send_message.side_effect = Forbidden('blocked')
        await self.click(1, 'start')
        self.assertIsNone(self.room.game)

    async def test_double_click_stale_foreign_and_group_buttons(self):
        self.room.names = {1: 'А', 2: 'Б'}
        self.room.game = fixture({1: [0, 9, 8], 2: [1, 2, 3]})
        await self.click(99, 'attack', 0, private=True)
        await self.click(1, 'attack', 0)  # group must never control a hand
        self.assertFalse(self.room.game.table)
        await asyncio.gather(self.click(1, 'attack', 0, private=True, revision=0),
                             self.click(1, 'attack', 0, private=True, revision=0))
        self.assertEqual(self.room.game.table, [[0, None]])
        self.assertEqual(self.room.revision, 1)
        await self.click(1, 'attack', 9, private=True, revision=0)
        self.assertEqual(len(self.room.game.table), 1)

    async def test_target_defend_and_refresh(self):
        self.room.names = {1: 'А', 2: 'Б'}
        self.room.game = fixture({1: [0, 8], 2: [1, 2]})
        await self.click(1, 'attack', 0, private=True)
        await self.click(2, 'target', 0, private=True)
        await self.click(2, 'defend', 1, 0, private=True)
        self.assertEqual(self.room.game.table, [[0, 1]])
        q = await self.click(2, 'refresh', private=True, revision=0)
        q.answer.assert_awaited_once_with()

    async def test_lobby_cap_duplicate_and_old_game(self):
        for p in range(1, 7):
            await self.click(p, 'join')
        await self.click(1, 'join')
        await self.click(7, 'join')
        self.assertEqual(len(self.room.names), 6)
        self.room.updated = -100000
        q = await self.click(1, 'start')
        self.assertFalse(self.controller.rooms)
        self.assertTrue(q.answer.call_args.kwargs['show_alert'])

    async def test_delivery_failure_keeps_committed_state(self):
        self.room.names = {1: 'А', 2: 'Б'}
        self.room.game = fixture({1: [0, 8], 2: [1, 2]})
        self.api.send_message.side_effect = Forbidden('blocked')
        await self.click(1, 'attack', 0, private=True)
        self.assertEqual(self.room.game.table, [[0, None]])
        self.assertEqual(self.room.revision, 1)

    async def test_private_recovery_and_two_groups(self):
        self.room.names = {1: 'А', 2: 'Б'}
        self.room.game = Game([1, 2])
        second = Room(-200, 3, 'Другая группа', names={3: 'В', 4: 'Г'}, game=Game([3, 4]))
        self.controller.rooms[-200] = second
        update = NS(effective_chat=Chat(1, 'private'), effective_user=User(1, 'А', False),
                    effective_message=NS(reply_text=AsyncMock()))
        await self.controller.command(update, self.context)
        self.assertEqual(self.api.send_message.await_count, 1)
        self.assertEqual(self.api.send_message.call_args.kwargs['chat_id'], 1)


class RegressionTests(unittest.TestCase):
    def test_existing_health_and_report(self):
        with bot.web.test_client() as client:
            self.assertEqual(client.get('/').status_code, 200)
        with patch.dict(bot.poll_votes, {'test': {1: {'name': 'Alice', 'choice': 0},
                                                2: {'name': 'Bob', 'choice': 1}}}):
            report = bot.build_report('test')
            self.assertIn('Alice', report)
            self.assertIn('Bob', report)

    def test_actual_main_registers_old_and_new_handlers(self):
        application = Application.builder().token('123:TEST').build()
        with patch.object(bot, 'BOT_TOKEN', '123:TEST'), patch.object(bot.threading, 'Thread'), \
                patch.object(bot.Application, 'builder') as builder, \
                patch.object(Application, 'run_polling'):
            builder.return_value.token.return_value.post_init.return_value.build.return_value = application
            bot.main()
        handlers = application.handlers[0]
        commands = set().union(*(h.commands for h in handlers if isinstance(h, CommandHandler)))
        self.assertTrue({'start', 'football', 'durak', 'durak_teams', 'durak_cancel'} <= commands)
        self.assertTrue(any(isinstance(h, PollAnswerHandler) for h in handlers))
        self.assertTrue(any(isinstance(h, CallbackQueryHandler) for h in handlers))


if __name__ == '__main__':
    unittest.main()

import asyncio
import copy
import random
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

from telegram import Chat, User
from telegram.error import Forbidden

from durak import Durak, POGONS, Room, RuleError, TeamGame, TeamSeries, beats


def team_fixture(hands, seat=0, trump=3, deck=()):
    g = TeamGame(((1, 3), (2, 4)), random.Random(1))
    g.hands = copy.deepcopy(hands)
    g.active = [p for p in g.players if g.hands[p]]
    g.attacker_seat = seat
    g.trump = trump
    g.deck = list(deck)
    g.discard = [c for c in range(36) if c not in g.deck and all(c not in h for h in hands.values())]
    g._new_round()
    return g


def prepared_pogon(stage=0, shared=False, trump=3):
    """Reach eligibility through two real, completed pickup rounds."""
    pair = [6] if stage == 9 else [stage, stage + 9]
    setup = [27 + (stage + 1) % 9, 27 + (stage + 2) % 9]
    remaining = [c for c in range(36) if c not in pair + setup]
    hands = {1: setup + (pair[:1] if shared else pair), 2: remaining[:3],
             3: pair[1:] if shared else [], 4: remaining[3:6]}
    g = team_fixture(hands, trump=trump)
    g.targets = (stage, 0)
    for card, defender in zip(setup, (2, 4)):
        g.attack(1, card)
        g.take(defender)
        for player in (1, 3):
            if g.table and g.hands[player]:
                g.pass_turn(player)
    return g


class PogonTests(unittest.TestCase):
    def test_both_opponents_must_take_before_pogon_round(self):
        g = team_fixture({1: [0, 9], 2: [1, 2, 3], 3: [], 4: [10, 11, 12]})
        for history in ([], [(0, 2)], [(0, 2), (0, 2)], [(1, 2), (0, 4)]):
            g.pickup_streak = history
            before = copy.deepcopy(g.hands)
            with self.assertRaises(RuleError):
                g.declare_pogon(1)
            self.assertEqual(g.hands, before)
        ready = prepared_pogon()
        self.assertEqual(ready.pickup_streak, [(0, 2), (0, 4)])
        self.assertTrue(ready.pogon_ready(0))

    def test_second_pickup_cannot_unlock_pogon_in_same_round(self):
        g = team_fixture({1: [0, 9], 2: [1, 2, 3], 3: [18], 4: [10, 11, 12]}, seat=2)
        g.pickup_streak = [(0, 2)]
        g.attack(3, 18)
        g.take(4)
        self.assertTrue(g.table)
        with self.assertRaises(RuleError):
            g.declare_pogon(1)
        g.pass_turn(1)
        self.assertEqual(g.pickup_streak, [(0, 2), (0, 4)])
        self.assertTrue(g.pogon_ready(0))

    def test_successful_defense_resets_both_pickups(self):
        g = team_fixture({1: [0, 9, 2], 2: [3, 4], 3: [], 4: [10, 11]})
        g.pickup_streak = [(0, 2), (0, 4)]
        g.attack(1, 2)
        g.defend(2, 3, 0)
        g.pass_turn(1)
        self.assertEqual(g.pickup_streak, [])
        self.assertFalse(g.pogon_ready(0))

    def test_all_rank_pairs_and_terminal_spade(self):
        for stage in range(10):
            with self.subTest(stage=stage):
                g = prepared_pogon(stage)
                g.declare_pogon(1)
                self.assertIsNone(g.awarded_pogon)
                g.take(g.defender)
                self.assertTrue(g.finished)
                self.assertEqual(g.winner, 0)
                self.assertEqual(g.awarded_pogon, 0)
                self.assertEqual(sorted(g.deck + g.discard + sum(g.hands.values(), [])), list(range(36)))

    def test_final_spade_is_allowed_as_trump_but_regular_queen_is_not(self):
        g = prepared_pogon(9, trump=0)
        g.declare_pogon(1)
        g.take(g.defender)
        self.assertEqual(g.awarded_pogon, 0)
        g = prepared_pogon(6, trump=0)
        with self.assertRaises(RuleError):
            g.declare_pogon(1)
        g = prepared_pogon(9)
        g.hands[1] = [15]  # Queen of hearts is never the terminal pogon.
        with self.assertRaises(RuleError):
            g.declare_pogon(1)

    def test_no_pogon_for_early_exit_or_unfinished_deck(self):
        for extra_partner, extra_deck in (([20], []), ([], [20])):
            g = prepared_pogon()
            g.hands[3] = extra_partner
            g.deck = extra_deck
            with self.assertRaises(RuleError):
                g.declare_pogon(1)
        # A player may simply go out with the right pair while a teammate stays;
        # even winning later does not retroactively award that earlier pair.
        g = team_fixture({1: [0, 9], 2: [1, 2], 3: [18], 4: [10, 11]})
        g.pickup_streak = [(0, 2), (0, 4)]
        g.attack(1, 0)
        g.attack(1, 9)
        g.take(2)
        self.assertFalse(g.finished)
        self.assertNotIn(1, g.active)
        self.assertIsNone(g.awarded_pogon)
        g.attack(3, 18)
        g.take(4)
        self.assertTrue(g.finished)
        self.assertIsNone(g.awarded_pogon)

    def test_pogon_must_be_taken_not_beaten(self):
        g = team_fixture({1: [0, 9], 2: [1, 10, 2], 3: [], 4: [11, 12]})
        g.pickup_streak = [(0, 2), (0, 4)]
        g.declare_pogon(1)
        g.defend(2, 1, 0)
        g.defend(2, 10, 1)
        self.assertTrue(g.finished)
        self.assertEqual(g.winner, 0)
        self.assertIsNone(g.awarded_pogon)
        self.assertEqual(g.pickup_streak, [])

    def test_atomic_pair_obeys_remaining_capacity_and_table_rank(self):
        for defender, attack in (([1], None), ([1, 2], 18), ([1, 2, 3], 20)):
            g = team_fixture({1: [0, 9], 2: defender, 3: [], 4: [10, 11]})
            g.pickup_streak = [(0, 2), (0, 4)]
            if attack is not None:
                g.table = [[attack, None]]
            before = copy.deepcopy((g.hands, g.table, g.action_versions, g.pogon_consents))
            with self.assertRaises(RuleError):
                g.declare_pogon(1)
            self.assertEqual((g.hands, g.table, g.action_versions, g.pogon_consents), before)

    def test_shared_pair_needs_both_consents_and_wins_once(self):
        g = prepared_pogon(shared=True)
        g.declare_pogon(1)
        self.assertEqual(g.hands[1], [0])
        self.assertFalse(g.table)
        with self.assertRaises(RuleError):
            g.declare_pogon(1)
        g.declare_pogon(3)
        self.assertEqual(g.table, [[0, None], [9, None]])
        g.take(g.defender)
        self.assertTrue(g.finished)
        self.assertEqual(g.awarded_pogon, 0)

    def test_shared_consent_invalidated_by_ordinary_move(self):
        g = prepared_pogon(shared=True)
        g.declare_pogon(1)
        g.attack(3, 9)
        self.assertFalse(g.pogon_consents)
        with self.assertRaises(RuleError):
            g.declare_pogon(1)  # one ordinary card + one claim cannot become a pair
        g.attack(1, 0)
        g.take(g.defender)
        self.assertIsNone(g.awarded_pogon)

    def test_single_remaining_opponent_needs_one_completed_pickup(self):
        g = team_fixture({1: [0, 9], 2: [], 3: [], 4: [1, 2, 3]})
        self.assertEqual(g.defender, 4)
        with self.assertRaises(RuleError):
            g.declare_pogon(1)
        g.pickup_streak = [(0, 4)]
        g.declare_pogon(1)
        g.take(4)
        self.assertEqual(g.awarded_pogon, 0)

    def test_series_all_ten_stages_idempotence_and_end(self):
        series = TeamSeries(((1, 3), (2, 4)))
        for stage in range(10):
            g = prepared_pogon(stage, shared=stage < 9)
            series.game = g
            g.declare_pogon(1)
            if stage < 9:
                g.declare_pogon(3)
            g.take(g.defender)
            series.record_result()
            series.record_result()
            self.assertEqual(series.progress, [stage + 1, 0])
            if stage < 9:
                next_game = series.next_game(random.Random(stage))
                self.assertEqual(next_game.targets, (stage + 1, 0))
                self.assertEqual(next_game.teams, ((1, 3), (2, 4)))
                self.assertFalse(next_game.pickup_streak)
        self.assertEqual(series.winner, 0)
        with self.assertRaises(RuleError):
            series.next_game()

    def test_losses_and_ordinary_wins_preserve_both_teams_progress(self):
        series = TeamSeries(((1, 3), (2, 4)))
        series.progress = [4, 7]
        g = team_fixture({1: [0], 2: [1, 2], 3: [], 4: [10, 11]})
        series.game = g
        with self.assertRaises(RuleError):
            series.next_game()
        g.attack(1, 0)
        g.take(2)
        series.record_result()
        self.assertEqual(series.progress, [4, 7])
        self.assertEqual(series.next_game().targets, (4, 7))


class TeamRulesTests(unittest.TestCase):
    def test_seating_and_validation(self):
        game = TeamGame(((10, 30), (20, 40)), random.Random(2))
        self.assertEqual(game.players, [10, 20, 30, 40])
        for teams in (((1,), (2, 3)), ((1, 2), (2, 3)), ((1, 2, 3), (4,))):
            with self.assertRaises(RuleError):
                TeamGame(teams)

    def test_either_teammate_opens_but_defenders_partner_cannot_throw(self):
        g = team_fixture({1: [0, 8], 2: [1, 2], 3: [9, 17], 4: [18, 26]})
        g.attack(3, 9)
        self.assertEqual(g.attacker, 1)  # the seat does not move to the actual thrower
        g.attack(1, 0)
        for action in (lambda: g.attack(4, 18), lambda: g.defend(4, 26, 0), lambda: g.pass_turn(4)):
            with self.assertRaises(RuleError):
                action()

    def test_one_against_two_owns_both_seats(self):
        g = team_fixture({1: [], 2: [1, 2, 3], 3: [0, 9, 8, 7], 4: [10, 11, 12]})
        self.assertEqual((g.seat_owner(0), g.seat_owner(2)), (3, 3))
        g.attack(3, 0)
        g.take(2)
        g.pass_turn(3)
        self.assertEqual(g.attacker_seat, 2)
        self.assertEqual((g.attacker, g.defender), (3, 4))
        g.attack(3, 9)
        g.defend(4, 10, 0)
        g.pass_turn(3)
        self.assertEqual(g.attacker_seat, 3)
        self.assertEqual((g.attacker, g.defender), (4, 3))
        g.attack(4, 11)
        g.take(3)
        g.pass_turn(2)
        g.pass_turn(4)
        self.assertEqual(g.attacker_seat, 1)
        self.assertEqual(g.defender, 3)
        self.assertEqual(g.hands[1], [])

    def test_exiting_defender_hands_next_seat_to_partner(self):
        g = team_fixture({1: [0, 8], 2: [1], 3: [9, 17], 4: [10, 11]})
        g.attack(1, 0)
        g.defend(2, 1, 0)  # limit one, automatic end
        self.assertNotIn(2, g.active)
        self.assertEqual((g.attacker_seat, g.attacker, g.defender), (1, 4, 3))

    def test_two_survivors_keep_four_seats(self):
        g = team_fixture({1: [], 2: [], 3: [0, 9, 8], 4: [1, 10, 17]})
        for expected in (1, 2, 3, 0):
            card = next((c for c in g.hands[g.attacker]
                         if any(beats(d, c, g.trump) for d in g.hands[g.defender])), None)
            if card is None:
                break
            g.attack(g.attacker, card)
            defense = next(c for c in g.hands[g.defender] if beats(c, card, g.trump))
            g.defend(g.defender, defense, 0)
            if g.table:
                g.pass_turn(g.attacker)
            if g.finished:
                break
            self.assertEqual(g.attacker_seat, expected)
        self.assertEqual(g.hands[1], [])
        self.assertEqual(g.hands[2], [])

    def test_draw_before_exit_and_defender_draws_last(self):
        g = team_fixture({1: [0], 2: [1], 3: [18], 4: [19]}, deck=list(range(27, 36)))
        g.attack(1, 0)
        g.defend(2, 1, 0)
        self.assertEqual(g.hands[1], [35, 34, 33, 32, 31, 30])
        self.assertEqual(g.hands[3], [18, 29, 28, 27])
        self.assertEqual(g.hands[2], [])
        self.assertNotIn(2, g.active)
        self.assertFalse(g.finished)

    def test_team_win_and_draw(self):
        g = team_fixture({1: [0], 2: [1, 2], 3: [9], 4: [10, 11]})
        g.attack(1, 0)
        g.attack(3, 9)
        g.take(2)
        self.assertTrue(g.finished)
        self.assertEqual(g.winner, 0)
        self.assertEqual(set(g.active), {2, 4})
        g = team_fixture({1: [], 2: [1], 3: [0], 4: []})
        g.attack(3, 0)
        g.defend(2, 1, 0)
        self.assertTrue(g.finished)
        self.assertIsNone(g.winner)

    def test_300_complete_team_games(self):
        for seed in range(300):
            rng = random.Random(seed)
            g = TeamGame(((1, 3), (2, 4)), rng)
            for _ in range(10000):
                cards = g.deck + g.discard + sum(g.hands.values(), []) + [
                    c for pair in g.table for c in pair if c is not None]
                self.assertEqual(sorted(cards), list(range(36)))
                if g.finished:
                    self.assertTrue(any(all(not g.hands[p] for p in team) for team in g.teams))
                    break
                self.assertNotEqual(g.team_of[g.attacker], g.team_of[g.defender])
                self.assertEqual(g.defender_seat, (g.attacker_seat + 1) % 4)
                self.assertLessEqual(len(g.table), g.limit)
                if not g.table:
                    player = rng.choice([p for p in g.active if g.is_attacking(p)])
                    g.attack(player, rng.choice(g.hands[player]))
                    continue
                target = next((i for i, (_, b) in enumerate(g.table) if b is None), None)
                if target is not None and not g.taking:
                    options = [c for c in g.hands[g.defender] if beats(c, g.table[target][0], g.trump)]
                    if options and rng.random() < .9:
                        g.defend(g.defender, rng.choice(options), target)
                    else:
                        g.take(g.defender)
                    continue
                players = [p for p in g.active if g.is_attacking(p) and g.hands[p] and p not in g.passed]
                self.assertTrue(players)
                player = rng.choice(players)
                options = [c for c in g.hands[player] if g.can_attack(player, c)]
                if options and rng.random() < .7:
                    g.attack(player, rng.choice(options))
                else:
                    g.pass_turn(player)
            else:
                self.fail(f"Team game did not terminate: {seed}")


class TeamAdapterTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.controller = Durak()
        self.room = Room(-100, 1, 'Тест', mode='teams')
        self.controller.rooms[-100] = self.room
        self.api = NS(username='Footballbozibot', send_message=AsyncMock(return_value=NS(message_id=10)),
                      edit_message_text=AsyncMock(), get_chat_member=AsyncMock())
        self.context = NS(bot=self.api)

    def update(self, player, action, *args, stamp=None, private=False):
        button = (self.room.play_button(player, 'test', action, *args) if private
                  else self.room.button('test', action, *args))
        data = button.callback_data
        if stamp is not None:
            parts = data.split(':')
            parts[2] = stamp
            data = ':'.join(parts)
        return NS(callback_query=NS(data=data, from_user=User(player, f'Игрок {player}', False),
                  answer=AsyncMock(), message=NS(chat=Chat(player if private else -100,
                                                         'private' if private else 'group'))))

    async def click(self, player, action, *args, **kwargs):
        update = self.update(player, action, *args, **kwargs)
        await self.controller.callback(update, self.context)
        return update.callback_query

    def set_game(self, hands):
        self.room.names = {p: f'Игрок {p}' for p in range(1, 5)}
        self.room.team_choices = {1: 0, 2: 1, 3: 0, 4: 1}
        self.room.game = team_fixture(hands)
        return self.room.game

    async def test_lobby_capacity_team_switching_and_start(self):
        await self.click(1, 'team', 0)
        await self.click(3, 'team', 0)
        await self.click(2, 'team', 0)
        self.assertNotIn(2, self.room.names)
        await self.click(1, 'start')
        self.assertIsNone(self.room.game)
        await self.click(3, 'team', 1)
        self.assertEqual(self.room.team_choices[3], 1)
        await self.click(2, 'team', 0)
        await self.click(4, 'team', 1)
        await self.click(5, 'team', 1)
        self.assertNotIn(5, self.room.names)
        await self.click(2, 'start')
        self.assertIsNone(self.room.game)
        await self.click(1, 'start')
        self.assertIsInstance(self.room.game, TeamGame)
        self.assertEqual(self.room.game.players, [1, 3, 2, 4])
        for call in self.api.send_message.call_args_list + self.api.edit_message_text.call_args_list:
            if 'Ваши карты:' in call.kwargs['text']:
                self.assertGreater(call.kwargs['chat_id'], 0)

    async def test_blocked_private_chat_cannot_join(self):
        self.api.send_message.side_effect = Forbidden('blocked')
        await self.click(1, 'team', 0)
        self.assertFalse(self.room.names)
        self.assertFalse(self.room.team_choices)

    async def test_simultaneous_teammates_and_duplicate_click(self):
        g = self.set_game({1: [0, 8], 2: [1, 2, 3], 3: [9, 17], 4: [10, 11]})
        updates = [self.update(1, 'attack', 0, private=True), self.update(3, 'attack', 9, private=True)]
        await asyncio.gather(*(self.controller.callback(u, self.context) for u in updates))
        self.assertEqual(g.table, [[0, None], [9, None]])
        await self.controller.callback(updates[0], self.context)
        self.assertEqual(len(g.table), 2)
        for u in updates:
            self.assertLessEqual(len(u.callback_query.data.encode()), 64)

    async def test_racing_limit_and_incompatible_opening(self):
        for defender, other, expected in (([1], 9, 1), ([1, 2], 10, 1)):
            g = self.set_game({1: [0, 8], 2: defender, 3: [other, 17], 4: [20, 21]})
            updates = [self.update(1, 'attack', 0, private=True), self.update(3, 'attack', other, private=True)]
            await asyncio.gather(*(self.controller.callback(u, self.context) for u in updates))
            self.assertEqual(len(g.table), expected)
            self.assertIn(other, g.hands[3])

    async def test_old_round_buttons_and_pass_after_table_change_rejected(self):
        g = self.set_game({1: [0, 9, 8], 2: [1, 10, 2], 3: [18, 17], 4: [20, 21]})
        g.attack(1, 0)
        g.defend(2, 1, 0)
        stale_pass = self.update(3, 'pass', private=True)
        await self.click(1, 'attack', 9, private=True)
        g.defend(2, 10, 1)
        await self.controller.callback(stale_pass, self.context)
        self.assertNotIn(3, g.passed)
        old_attack = self.update(3, 'attack', 18, private=True)
        updates = [self.update(1, 'pass', private=True), self.update(3, 'pass', private=True)]
        await asyncio.gather(*(self.controller.callback(u, self.context) for u in updates))
        self.assertFalse(g.table)
        await self.controller.callback(old_attack, self.context)
        self.assertFalse(g.table)

    async def test_foreign_user_and_group_card_button_rejected(self):
        g = self.set_game({1: [0, 8], 2: [1, 2], 3: [9, 17], 4: [10, 11]})
        update = self.update(1, 'attack', 0, private=True)
        update.callback_query.from_user = User(99, 'Чужой', False)
        await self.controller.callback(update, self.context)
        update = self.update(1, 'attack', 0, private=True)
        update.callback_query.message.chat = Chat(-100, 'group')
        await self.controller.callback(update, self.context)
        self.assertFalse(g.table)

    async def test_shared_pogon_through_callbacks_and_next_deal(self):
        self.set_game({1: [0], 2: [1, 2, 3], 3: [9], 4: [10, 11, 12]})
        g = prepared_pogon(shared=True)
        self.room.game = g
        self.room.series = TeamSeries(g.teams)
        self.room.series.game = g
        self.room.series.number = 1
        for player in (1, 3):
            _, markup = self.controller.hand(self.room, player)
            self.assertTrue(any(':pogon' in b.callback_data for row in markup.inline_keyboard for b in row))
        updates = [self.update(1, 'pogon', private=True), self.update(3, 'pogon', private=True)]
        await asyncio.gather(*(self.controller.callback(u, self.context) for u in updates))
        self.assertEqual(g.table, [[0, None], [9, None]])
        old_refresh = self.update(1, 'refresh', private=True)
        await self.click(g.defender, 'take', private=True)
        self.assertEqual(self.room.series.progress, [1, 0])
        self.assertIn('Погон 6 засчитан', self.controller.summary(self.room))
        group_calls = [c for c in self.api.edit_message_text.call_args_list if c.kwargs['chat_id'] == -100]
        self.assertTrue(any(':next' in b.callback_data for row in group_calls[-1].kwargs[
            'reply_markup'].inline_keyboard for b in row))
        # /durak must not replace a completed team game and silently lose progress.
        update = NS(effective_chat=Chat(-100, 'group', title='Тест'), effective_user=User(1, 'А', False))
        await self.controller.command(update, self.context)
        self.assertIs(self.room, self.controller.rooms[-100])
        await self.click(2, 'next')
        self.assertIs(self.room.game, g)
        next_update = self.update(1, 'next')
        await self.controller.callback(next_update, self.context)
        self.assertIsNot(self.room.game, g)
        self.assertEqual(self.room.series.number, 2)
        self.assertEqual(self.room.game.targets, (1, 0))
        self.assertEqual(self.room.game.teams, ((1, 3), (2, 4)))
        await self.controller.callback(next_update, self.context)
        self.assertEqual(self.room.series.number, 2)
        await self.controller.callback(old_refresh, self.context)
        self.assertTrue(old_refresh.callback_query.answer.call_args.kwargs['show_alert'])

    async def test_failed_next_deal_preserves_progress_and_cards(self):
        g = self.set_game({1: [0], 2: [1, 2], 3: [], 4: [10, 11]})
        self.room.series = TeamSeries(g.teams)
        self.room.series.game = g
        self.room.series.progress = [3, 5]
        g.attack(1, 0)
        g.take(2)
        self.room.series.record_result()
        token = self.room.token
        self.api.send_message.side_effect = Forbidden('blocked')
        await self.click(1, 'next')
        self.assertIs(self.room.game, g)
        self.assertEqual(self.room.token, token)
        self.assertEqual(self.room.series.progress, [3, 5])

    async def test_shared_pogon_duplicate_and_foreign_consent(self):
        self.set_game({1: [0], 2: [1, 2], 3: [9], 4: [10, 11]})
        g = prepared_pogon(shared=True)
        self.room.game = g
        first = self.update(1, 'pogon', private=True)
        await self.controller.callback(first, self.context)
        await self.controller.callback(first, self.context)
        self.assertEqual(g.pogon_consents, {1})
        await self.click(2, 'pogon', private=True)
        self.assertEqual(g.pogon_consents, {1})
        await self.click(3, 'pogon', private=True)
        self.assertEqual(g.table, [[0, None], [9, None]])

    async def test_series_champion_has_no_continue_button(self):
        self.set_game({1: [6], 2: [1, 2], 3: [], 4: [10, 11]})
        g = prepared_pogon(9, trump=0)
        self.room.game = g
        self.room.series = TeamSeries(g.teams)
        self.room.series.progress = [9, 7]
        self.room.series.game = g
        await self.click(1, 'pogon', private=True)
        await self.click(g.defender, 'take', private=True)
        self.assertEqual(self.room.series.winner, 0)
        self.assertIn('Серия завершена', self.controller.summary(self.room))
        group_calls = [c for c in self.api.edit_message_text.call_args_list if c.kwargs['chat_id'] == -100]
        self.assertFalse(group_calls[-1].kwargs['reply_markup'].inline_keyboard)
        await self.click(1, 'next')
        self.assertIs(self.room.game, g)

    async def test_new_teams_command_and_mode_switch_before_join(self):
        await self.click(2, 'mode', 'classic')
        self.assertEqual(self.room.mode, 'teams')
        await self.click(1, 'mode', 'classic')
        self.assertEqual(self.room.mode, 'classic')
        await self.click(1, 'mode', 'teams')
        await self.click(1, 'team', 0)
        await self.click(1, 'mode', 'classic')
        self.assertEqual(self.room.mode, 'teams')
        self.controller.rooms.clear()
        update = NS(effective_chat=Chat(-100, 'group', title='Тест'), effective_user=User(1, 'А', False))
        await self.controller.teams_command(update, self.context)
        self.assertEqual(self.controller.rooms[-100].mode, 'teams')


if __name__ == '__main__':
    unittest.main()

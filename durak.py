"""Подкидной дурак: independent rules engine and PTB 21.x adapter.

Games live in one process. A restart ends games; no tokens or hands are logged.
"""
import asyncio
import logging
import random
import secrets
import time
from dataclasses import dataclass, field

from telegram import InlineKeyboardButton as Button, InlineKeyboardMarkup as Markup
from telegram.error import BadRequest, TelegramError
from telegram.ext import CallbackQueryHandler, CommandHandler

LOG = logging.getLogger(__name__)
SUITS = "♠♥♦♣"
RANKS = ("6", "7", "8", "9", "10", "В", "Д", "К", "Т")
POGONS = (*RANKS, "Д♠")
IDLE_SECONDS = 2 * 60 * 60


def label(card):
    return RANKS[card % 9] + SUITS[card // 9]


def beats(card, attack, trump):
    return (card // 9 == attack // 9 and card % 9 > attack % 9) or (
        card // 9 == trump and attack // 9 != trump
    )


class RuleError(ValueError):
    """A user-visible rule violation; never changes game state."""


@dataclass
class Game:
    players: list
    rng: object = field(default_factory=random.SystemRandom, repr=False)
    hands: dict = field(init=False)
    deck: list = field(init=False)
    table: list = field(default_factory=list)
    discard: list = field(default_factory=list)
    passed: set = field(default_factory=set)
    taking: bool = False
    finished: bool = False
    loser: object = None

    def __post_init__(self):
        if not 2 <= len(self.players) <= 6 or len(set(self.players)) != len(self.players):
            raise RuleError("Нужно от 2 до 6 разных игроков.")
        self.players = list(self.players)
        self.active = list(self.players)
        self.deck = list(range(36))
        self.rng.shuffle(self.deck)
        self.trump_card = self.deck[0]  # Last card drawn, including with six players.
        self.trump = self.trump_card // 9
        self.hands = {p: [] for p in self.players}
        for _ in range(6):
            for p in self.players:
                self.hands[p].append(self.deck.pop())
        trumps = [(c % 9, p) for p in self.players for c in self.hands[p] if c // 9 == self.trump]
        self.attacker = min(trumps)[1] if trumps else self.players[0]
        self._new_round()

    def _new_round(self):
        self.defender = self.active[(self.active.index(self.attacker) + 1) % len(self.active)]
        self.limit = min(6, len(self.hands[self.defender]))
        self.table = []
        self.passed = set()
        self.taking = False

    def _player(self, player):
        if self.finished or player not in self.active:
            raise RuleError("Вы не участвуете в текущем ходе.")

    def can_attack(self, player, card):
        return (not self.finished and player in self.active and player != self.defender
                and card in self.hands[player] and len(self.table) < self.limit
                and (player == self.attacker if not self.table else
                     card % 9 in {c % 9 for pair in self.table for c in pair if c is not None}))

    def attack(self, player, card):
        self._player(player)
        if not self.can_attack(player, card):
            raise RuleError("Нельзя подкинуть эту карту: проверьте очередь, достоинство и лимит.")
        self.hands[player].remove(card)
        self.table.append([card, None])
        self.passed.clear()
        self._maybe_finish_round()

    def defend(self, player, card, target):
        self._player(player)
        if (player != self.defender or self.taking or card not in self.hands[player]
                or not 0 <= target < len(self.table) or self.table[target][1] is not None
                or not beats(card, self.table[target][0], self.trump)):
            raise RuleError("Этой картой нельзя побить выбранную карту.")
        self.hands[player].remove(card)
        self.table[target][1] = card
        self.passed.clear()
        self._maybe_finish_round()

    def take(self, player):
        self._player(player)
        if player != self.defender or not self.table or self.taking:
            raise RuleError("Сейчас нельзя взять карты.")
        self.taking = True
        self.passed.clear()
        self._maybe_finish_round()

    def pass_turn(self, player):
        self._player(player)
        if (player == self.defender or not self.table
                or (not self.taking and any(b is None for _, b in self.table))):
            raise RuleError("Сначала дождитесь ответа защищающегося.")
        self.passed.add(player)
        self._maybe_finish_round()

    def _maybe_finish_round(self):
        if not self.table or (not self.taking and any(b is None for _, b in self.table)):
            return
        opponents = [p for p in self.active if p != self.defender and self.hands[p]]
        if len(self.table) == self.limit or all(p in self.passed for p in opponents):
            self._finish_round()

    def _finish_round(self):
        old = self.active[:]
        defender = self.defender
        taking = self.taking
        cards = [c for pair in self.table for c in pair if c is not None]
        (self.hands[defender] if taking else self.discard).extend(cards)
        order = old[old.index(self.attacker):] + old[:old.index(self.attacker)]
        order.remove(defender)
        order.append(defender)
        for p in order:
            while len(self.hands[p]) < 6 and self.deck:
                self.hands[p].append(self.deck.pop())
        self.active = [p for p in old if self.hands[p]]
        self.table = []
        if len(self.active) <= 1:
            self.finished = True
            self.loser = self.active[0] if self.active else None
            return
        start = old.index(defender) + (1 if taking else 0)
        self.attacker = next(old[(start + i) % len(old)] for i in range(len(old))
                             if old[(start + i) % len(old)] in self.active)
        self._new_round()


class TeamGame(Game):
    """Four fixed alternating seats; an exited seat belongs to its teammate.

Hands and draws belong to people, never to seats. Empty hands leave only
after the round is settled and everyone has drawn.
"""

    def __init__(self, teams, rng=None, targets=(0, 0)):
        if (len(teams) != 2 or any(len(team) != 2 for team in teams)
                or len({p for team in teams for p in team}) != 4):
            raise RuleError("Нужны две команды по два разных игрока.")
        self.teams = tuple(tuple(team) for team in teams)
        self.team_of = {p: t for t, team in enumerate(self.teams) for p in team}
        seats = [self.teams[0][0], self.teams[1][0], self.teams[0][1], self.teams[1][1]]
        self.attacker_seat = None
        self.round_no = 0
        self.action_versions = dict.fromkeys(seats, 0)
        self.table_epoch = 0
        self.winner = None
        if len(targets) != 2 or any(type(t) is not int or not 0 <= t < 10 for t in targets):
            raise RuleError("Некорректная ступень погон.")
        self.targets = tuple(targets)
        # Only completed, consecutive pickup rounds count. The current round
        # cannot supply its own prerequisite for a pogon declaration.
        self.pickup_streak = []
        self.pogon_consents = set()
        self.pogon_claim = None
        self.awarded_pogon = None
        super().__init__(seats, rng or random.SystemRandom())

    def seat_owner(self, seat):
        player = self.players[seat % 4]
        if player in self.active:
            return player
        return next((p for p in self.teams[self.team_of[player]] if p in self.active), None)

    def _new_round(self):
        if self.attacker_seat is None:
            self.attacker_seat = self.players.index(self.attacker)
        self.defender_seat = (self.attacker_seat + 1) % 4
        self.attacker = self.seat_owner(self.attacker_seat)
        self.defender = self.seat_owner(self.defender_seat)
        self.limit = min(6, len(self.hands[self.defender]))
        self.table = []
        self.passed = set()
        self.taking = False
        self.round_no += 1
        self.pogon_consents.clear()
        self.pogon_claim = None

    def is_attacking(self, player):
        return (not self.finished and player in self.active
                and self.team_of[player] == self.team_of[self.attacker])

    def can_attack(self, player, card):
        return (self.is_attacking(player) and card in self.hands[player]
                and len(self.table) < self.limit
                and (not self.table or card % 9 in {
                    c % 9 for pair in self.table for c in pair if c is not None}))

    def attack(self, player, card):
        super().attack(player, card)
        self.pogon_consents.clear()
        self.action_versions[player] += 1
        self.table_epoch += 1

    def defend(self, player, card, target):
        super().defend(player, card, target)
        self.pogon_consents.clear()
        self.action_versions[player] += 1
        self.table_epoch += 1

    def take(self, player):
        super().take(player)
        self.pogon_consents.clear()
        self.action_versions[player] += 1
        self.table_epoch += 1

    def pass_turn(self, player):
        if not self.is_attacking(player):
            raise RuleError("Подтверждают завершение только игроки атакующей команды.")
        super().pass_turn(player)
        self.action_versions[player] += 1

    def _maybe_finish_round(self):
        if not self.table or (not self.taking and any(b is None for _, b in self.table)):
            return
        opponents = [p for p in self.active if self.is_attacking(p) and self.hands[p]]
        if len(self.table) == self.limit or all(p in self.passed for p in opponents):
            self._finish_round()

    def _finish_round(self):
        defender = self.defender
        taking = self.taking
        attacking_team = self.team_of[self.attacker]
        if taking:
            if self.pickup_streak and self.pickup_streak[-1][0] != attacking_team:
                self.pickup_streak.clear()
            self.pickup_streak.append((attacking_team, defender))
            self.pickup_streak = self.pickup_streak[-2:]
        else:
            self.pickup_streak.clear()
        cards = [c for pair in self.table for c in pair if c is not None]
        (self.hands[defender] if taking else self.discard).extend(cards)
        # Resolve seats before exits. A survivor appears twice, but draws once.
        order = []
        for offset in range(4):
            player = self.seat_owner(self.attacker_seat + offset)
            if player is not None and player != defender and player not in order:
                order.append(player)
        order.append(defender)
        for player in order:
            while len(self.hands[player]) < 6 and self.deck:
                self.hands[player].append(self.deck.pop())
        self.active = [p for p in self.active if self.hands[p]]
        self.table = []
        completed = [t for t, team in enumerate(self.teams) if not any(p in self.active for p in team)]
        if completed:
            self.finished = True
            self.winner = completed[0] if len(completed) == 1 else None
            if taking and self.pogon_claim == self.winner and self.winner is not None:
                self.awarded_pogon = self.winner
            return
        self.attacker_seat = (self.defender_seat + (1 if taking else 0)) % 4
        self._new_round()

    def pogon_ready(self, team):
        opponents = {p for p in self.active if self.team_of[p] != team}
        recent = self.pickup_streak[-len(opponents):] if opponents else []
        return (bool(opponents) and len(recent) == len(opponents)
                and all(t == team for t, _ in recent) and {p for _, p in recent} == opponents)

    def pogon_plan(self, player):
        """Return every contributor's last cards, without exposing them to chat."""
        if not self.is_attacking(player) or self.deck or not self.hands[player]:
            raise RuleError("Погон ставится последними картами всей команды, когда колода пуста.")
        team = self.team_of[player]
        if not self.pogon_ready(team):
            raise RuleError("Сначала соперники должны взять карты подряд по очереди в завершённых ходах.")
        plan = {p: tuple(self.hands[p]) for p in self.teams[team] if self.hands[p]}
        cards = [c for hand in plan.values() for c in hand]
        target = self.targets[team]
        if target == 9:
            valid = cards == [6]  # Queen of spades, even when spades are trump.
        else:
            valid = len(cards) == 2 and all(c % 9 == target and c // 9 != self.trump for c in cards)
        if not valid:
            raise RuleError(f"Нужны последние карты всей команды: погон {POGONS[target]}.")
        if len(self.table) + len(cards) > self.limit or any(
                not self.can_attack(p, c) for p, hand in plan.items() for c in hand):
            raise RuleError("Погон не подходит к столу или превышает лимит карт защитника.")
        return plan

    def declare_pogon(self, player):
        plan = self.pogon_plan(player)
        if player in self.pogon_consents:
            raise RuleError("Вы уже подтвердили общий погон. Ждите напарника.")
        self.pogon_consents.add(player)
        self.action_versions[player] += 1
        if not set(plan) <= self.pogon_consents:
            return  # Each teammate must authorize playing their own last card.
        # Validate the whole pair before moving either card; never partially play
        # a pair when a racing callback has consumed the defender's last slot.
        self.pogon_claim = self.team_of[player]
        for contributor, cards in plan.items():
            for card in cards:
                self.hands[contributor].remove(card)
                self.table.append([card, None])
        self.pogon_consents.clear()
        self.passed.clear()
        self.table_epoch += 1
        self._maybe_finish_round()

    def stamp(self, player):
        return f"t{self.round_no}.{self.action_versions[player]}.{self.table_epoch}"

    def check_stamp(self, player, stamp, action):
        try:
            if not stamp.startswith("t"):
                raise ValueError
            round_no, version, epoch = map(int, stamp[1:].split("."))
        except (ValueError, AttributeError):
            raise RuleError("Некорректная кнопка. Обновите руку.") from None
        # A teammate's action may change the table, but does not consume this
        # player's button. The engine always validates against the current table.
        if (round_no != self.round_no or version != self.action_versions[player]
                or epoch > self.table_epoch or (action == "pass" and epoch != self.table_epoch)):
            raise RuleError("Кнопка устарела. Обновите руку.")


class TeamSeries:
    """Progress belongs to teams and is settled once per completed game."""

    def __init__(self, teams):
        self.teams = tuple(tuple(team) for team in teams)
        self.progress = [0, 0]
        self.game = None
        self.settled_game = None
        self.number = 0
        self.winner = None

    def record_result(self):
        game = self.game
        if game is None or not game.finished or self.settled_game is game:
            return
        if game.awarded_pogon is not None:
            team = game.awarded_pogon
            self.progress[team] += 1
            if self.progress[team] == len(POGONS):
                self.winner = team
        self.settled_game = game

    def next_game(self, rng=None):
        if self.game is not None and not self.game.finished:
            raise RuleError("Сначала завершите текущую партию.")
        self.record_result()
        if self.winner is not None:
            raise RuleError("Серия завершена. Создайте новую командой /durak_teams.")
        self.game = TeamGame(self.teams, rng, targets=self.progress)
        self.number += 1
        return self.game


def setup_pogon_lesson(game):
    """A clearly labelled late-game exercise, not a random deal or real score.

No pickup history is fabricated: the trainee must complete both pickup rounds
through the same engine before the normal pogon button becomes available.
"""
    human, partner = game.teams[0]
    first, second = game.teams[1]
    stage = game.targets[0]
    if stage == 9:
        game.hands = {human: [17, 16, 6], partner: [], first: [9, 10, 11], second: [12, 13, 14]}
        game.trump, game.trump_card = 0, 8
    else:
        game.hands = {human: [8, 7, 9 + stage], partner: [18 + stage],
                      first: [0, 1, 2], second: [3, 4, 5]}
        game.trump, game.trump_card = 3, 35
    game.deck = []
    used = {c for hand in game.hands.values() for c in hand}
    game.discard = [c for c in range(36) if c not in used]
    game.active = [p for p in game.players if game.hands[p]]
    game.attacker_seat = 0
    game.pickup_streak.clear()
    game._new_round()


def computer_action(game, computers, lesson=False):
    """Choose one legal action, or None when human input is needed.

The basic policy uses its own cards, table and public counts. It asks the
engine whether a joint pogon is available but never selects a human's card.
"""
    if game.finished:
        return None
    attackers = [p for p in game.active if game.is_attacking(p)]
    bots = [p for p in attackers if p in computers and game.hands[p]]
    awaiting_consent = False
    for p in bots:
        try:
            game.pogon_plan(p)
        except RuleError:
            continue
        if p not in game.pogon_consents:
            return p, "pogon", ()
        awaiting_consent = True
    if awaiting_consent:
        return None  # Joint pair awaits another contributor's consent.
    if game.table and not game.taking:
        target = next((i for i, (_, b) in enumerate(game.table) if b is None), None)
        if target is not None:
            if game.defender not in computers:
                return None
            cards = [c for c in game.hands[game.defender] if beats(c, game.table[target][0], game.trump)]
            if cards:
                card = min(cards, key=lambda c: (c // 9 == game.trump, c % 9, c))
                return game.defender, "defend", (card, target)
            return game.defender, "take", ()
    humans_waiting = [p for p in attackers if p not in computers and game.hands[p] and p not in game.passed]
    if humans_waiting and (game.table or lesson):
        return None
    for p in bots:
        if p in game.passed:
            continue
        cards = [c for c in game.hands[p] if game.can_attack(p, c)]
        if cards and not lesson:
            card = min(cards, key=lambda c: (c // 9 == game.trump, c % 9, c))
            return p, "attack", (card,)
        if game.table:
            return p, "pass", ()
    return None


def apply_computer_action(game, action):
    player, name, args = action
    method = {"attack": game.attack, "defend": game.defend, "take": game.take,
              "pass": game.pass_turn, "pogon": game.declare_pogon}[name]
    method(player, *args)


@dataclass
class Room:
    chat_id: int
    host: int
    title: str
    token: str = field(default_factory=lambda: secrets.token_hex(6))
    names: dict = field(default_factory=dict)
    game: object = None
    revision: int = 0
    message_id: object = None
    private_messages: dict = field(default_factory=dict)
    updated: float = field(default_factory=time.monotonic)
    mode: str = "classic"
    team_choices: dict = field(default_factory=dict)
    series: object = None
    computers: set = field(default_factory=set)
    lesson: bool = False
    computer_events: list = field(default_factory=list)
    computer_pending: bool = False

    def data(self, action, *args):
        return ":".join(map(str, ("dk", self.token, self.revision, action, *args)))

    def button(self, text, action, *args):
        return Button(text, callback_data=self.data(action, *args))

    def play_button(self, player, text, action, *args):
        if isinstance(self.game, TeamGame):
            data = ":".join(map(str, ("dk", self.token, self.game.stamp(player), action, *args)))
            return Button(text, callback_data=data)
        return self.button(text, action, *args)


class Durak:
    def __init__(self):
        self.rooms = {}
        self.lock = asyncio.Lock()

    def expire(self):
        # Lazy expiry also makes all old keyboards invalid after two idle hours.
        for chat_id, room in list(self.rooms.items()):
            if time.monotonic() - room.updated > IDLE_SECONDS:
                del self.rooms[chat_id]

    def series_summary(self, room):
        if room.series is None:
            return ""
        series = room.series
        lines = [f"Серия · партия {series.number}"]
        for team, progress in enumerate(series.progress):
            target = POGONS[progress] if progress < len(POGONS) else "все погоны поставлены"
            names = ", ".join(room.names[p] for p in series.teams[team])
            lines.append(f"Команда {team + 1} ({names}): {progress}/10 · следующий: {target}")
        if series.winner is not None:
            lines.append(f"🏆 Серия завершена! Победила команда {series.winner + 1}.")
        return "\n".join(lines) + "\n"

    def advance_computers(self, room, max_steps=200):
        if not room.computers or not room.game:
            return
        room.computer_pending = False
        for _ in range(max_steps):
            action = computer_action(room.game, room.computers, room.lesson)
            if action is None:
                break
            player, name, args = action
            apply_computer_action(room.game, action)
            descriptions = {"attack": "подкинул", "defend": "побил", "take": "берёт",
                            "pass": "больше не подкидывает", "pogon": "подтвердил погон"}
            event = f"{room.names[player]}: {descriptions[name]}"
            if name in ("attack", "defend"):
                event += " " + label(args[0])
            room.computer_events = (room.computer_events + [event])[-6:]
            room.revision += 1
            room.updated = time.monotonic()
            room.series.record_result()
        else:
            # Bound CPU work under the shared lock. A rare long bot-only tail
            # remains resumable rather than hanging the whole Telegram bot.
            room.computer_pending = computer_action(room.game, room.computers, room.lesson) is not None

    def solo_note(self, room):
        if not room.computers:
            return ""
        title = "🧪 Учебная серия погон" if room.lesson else "🤖 Тренировка: вы и три компьютера"
        note = title + "\nКоманда 1: вы и Компьютер 1. Команда 2: Компьютер 2 и Компьютер 3.\n"
        if room.lesson:
            note += ("Это подготовленная концовка, не случайная раздача. Сначала сходите тузом, "
                     "затем королём, каждый раз завершив взятие кнопкой «Больше не подкидываю». "
                     "Потом подтвердите погон. Прогресс только в этой учебной серии.\n")
        if room.computer_events:
            note += "Последние действия:\n" + "\n".join(room.computer_events) + "\n"
        return note + "\n"

    def summary(self, room):
        g = room.game
        if not g:
            if room.computers:
                return ("🤖 Дурак 2 на 2 с компьютерами\nВы + компьютер против двух компьютеров.\n\n"
                        "«Начать игру» — случайная раздача по обычным командным правилам.\n"
                        "«Проверить погоны» — отдельная учебная серия подготовленных концовок "
                        "от шестёрок до дамы пик.\n\nОтмена: /durak_cancel")
            if room.mode == "teams":
                teams = "\n".join(f"Команда {t + 1}: " + (", ".join(
                    room.names[p] for p in room.names if room.team_choices.get(p) == t) or "пусто")
                    for t in range(2))
                return ("🃏 Командный дурак 2 на 2 · 36 карт\n" + teams
                        + "\n\nОткройте бота в личном чате, нажмите Start, затем выберите команду. "
                        "По два игрока в команде; места чередуются. Начинает создатель лобби.\n"
                        "Отмена: /durak_cancel. После 2 часов без действий лобби истекает.")
            players = "\n".join(f"{i}. {name}" for i, name in enumerate(room.names.values(), 1))
            return ("🃏 Подкидной дурак · 36 карт\nОт 2 до 6 игроков.\n\n"
                    + (players or "Пока никто не присоединился.")
                    + "\n\nСначала откройте бота в личных сообщениях и нажмите Start, "
                    "затем «Присоединиться». Начинает создатель игры.\n"
                    "Отмена: /durak_cancel. После 2 часов без ходов игра истекает.")
        if g.finished:
            if isinstance(g, TeamGame):
                result = (f"🃏 Партия окончена! Победила команда {g.winner + 1}."
                          if g.winner is not None else "🃏 Партия окончена! Ничья.")
                if g.awarded_pogon is not None:
                    result += f"\nПогон {POGONS[g.targets[g.awarded_pogon]]} засчитан: +1 ступень."
                else:
                    result += "\nПогон не засчитан. Прогресс обеих команд сохранён."
                return self.solo_note(room) + result + "\n\n" + self.series_summary(room)
            return (f"🃏 Игра окончена! Проиграл: {room.names[g.loser]}." if g.loser is not None
                    else "🃏 Игра окончена! Ничья — все остались без карт.")
        table = "\n".join(f"{i + 1}. {label(a)} → {label(b) if b is not None else '…'}"
                          for i, (a, b) in enumerate(g.table)) or "Стол пуст."
        counts = "\n".join(f"{room.names[p]}: {len(g.hands[p])} карт"
                           + (" · вышел" if p not in g.active else "") for p in g.players)
        team_text = ""
        if isinstance(g, TeamGame):
            seats = " → ".join(f"{i + 1}: {room.names[g.seat_owner(i)]}"
                               for i in range(4))
            team_text = (f"Атакует команда {g.team_of[g.attacker] + 1}; "
                         f"защита — место {g.defender_seat + 1}.\nМеста: {seats}\n"
                         "Оба напарника могут атаковать без ожидания друг друга.\n")
            streak = " → ".join(room.names[p] for _, p in g.pickup_streak) or "нет"
            team_text += (self.series_summary(room) + f"Взяли подряд: {streak}.\n"
                          + ("Подготовка к погону выполнена.\n" if g.pogon_ready(g.team_of[g.attacker])
                             else "Перед погоном заставьте соперников взять подряд по очереди.\n"))
        return (self.solo_note(room) + f"🃏 {room.title}\nКозырь: {label(g.trump_card)} · В колоде: {len(g.deck)}\n"
                f"Ходит: {room.names[g.attacker]}\nЗащищается: {room.names[g.defender]}\n\n"
                f"{team_text}{table}\n\n{counts}\n\n"
                + ("Защищающийся берёт. Можно ещё подкинуть или нажать «Больше не подкидываю»."
                   if g.taking else "Подкидывайте по достоинству любой карты на столе. "
                   "После защиты все нападающие подтверждают «Больше не подкидываю»."))

    def lobby_markup(self, room, username):
        rows = [[Button("Открыть бота", url=f"https://t.me/{username}?start=durak")]]
        if room.computers:
            return Markup([[room.button("Начать игру", "start"),
                            room.button("Проверить погоны", "lesson")]])
        if room.mode == "teams":
            rows.append([room.button("Команда 1", "team", 0), room.button("Команда 2", "team", 1)])
            rows.append([room.button("Начать игру", "start")])
            rows.append([room.button("Обычный режим", "mode", "classic")])
        else:
            rows.append([room.button("Присоединиться", "join"), room.button("Начать игру", "start")])
            rows.append([room.button("Командный режим 2 на 2", "mode", "teams")])
        return Markup(rows)

    def hand(self, room, player, target=None):
        g = room.game
        def button(text, action, *args):
            return room.play_button(player, text, action, *args)
        text = self.summary(room) + "\n\nВаши карты: " + (
            " ".join(label(c) for c in sorted(g.hands[player])) or "нет")
        rows = []
        if not g.finished and player in g.active:
            if player == g.defender and not g.taking:
                if target is None:
                    rows += [[button(f"Побить {label(a)}", "target", i)]
                             for i, (a, b) in enumerate(g.table) if b is None]
                elif 0 <= target < len(g.table) and g.table[target][1] is None:
                    text += f"\nВыберите карту против {label(g.table[target][0])}:"
                    buttons = [button(label(c), "defend", c, target) for c in sorted(g.hands[player])
                               if beats(c, g.table[target][0], g.trump)]
                    rows += [buttons[i:i + 4] for i in range(0, len(buttons), 4)]
                    if not buttons:
                        text += "\nПодходящих карт нет."
                if g.table:
                    rows.append([button("Беру", "take")])
            elif (g.is_attacking(player) if isinstance(g, TeamGame) else player != g.defender):
                buttons = [button(label(c), "attack", c) for c in sorted(g.hands[player])
                           if g.can_attack(player, c)]
                rows += [buttons[i:i + 4] for i in range(0, len(buttons), 4)]
                if isinstance(g, TeamGame):
                    try:
                        plan = g.pogon_plan(player)
                    except RuleError:
                        plan = None
                    if plan:
                        if player in g.pogon_consents:
                            text += "\nВы подтвердили общий погон. Ждите подтверждения напарника."
                        else:
                            title = "Подтвердить общий погон" if len(plan) == 2 else "Поставить погон"
                            rows.append([button(title, "pogon")])
                if g.table and (g.taking or all(b is not None for _, b in g.table)):
                    rows.append([button("Больше не подкидываю", "pass")])
            rows.append([button("Обновить руку", "refresh")])
        return text, Markup(rows)

    async def put(self, bot, chat_id, message_id, text, markup):
        if message_id:
            try:
                await bot.edit_message_text(chat_id=chat_id, message_id=message_id,
                                            text=text, reply_markup=markup)
                return message_id
            except BadRequest as exc:
                if "message is not modified" in str(exc).lower():
                    return message_id
                # Deleted/too old messages can be replaced without changing game state.
        msg = await bot.send_message(chat_id=chat_id, text=text, reply_markup=markup)
        return msg.message_id

    async def publish(self, room, bot):
        failures = []
        if room.game:
            for player in room.names:
                if player in room.computers:
                    continue  # Synthetic IDs must never reach Telegram API.
                try:
                    text, markup = self.hand(room, player)
                    room.private_messages[player] = await self.put(
                        bot, player, room.private_messages.get(player), text, markup)
                except TelegramError:
                    failures.append(room.names[player])
        text = self.summary(room)
        if failures:
            text += ("\n\nНе удалось обновить личные сообщения: " + ", ".join(failures)
                     + ". Откройте бота и отправьте /durak в личном чате для восстановления руки.")
        markup = self.lobby_markup(room, bot.username) if not room.game else Markup([])
        if room.series and room.game.finished and room.series.winner is None:
            markup = Markup([[room.button("Следующая партия · сохранить погоны", "next")]])
        elif room.computer_pending:
            markup = Markup([[room.button("Продолжить ходы компьютеров", "resume_ai")]])
        try:
            room.message_id = await self.put(bot, room.chat_id, room.message_id, text, markup)
        except TelegramError:
            LOG.warning("Durak group update failed")

    async def command(self, update, context, mode="classic"):
        async with self.lock:
            self.expire()
            chat, user = update.effective_chat, update.effective_user
            if not chat or not user:
                return
            if chat.type == "private":
                found = False
                for room in self.rooms.values():
                    if room.game and user.id in room.names:
                        text, markup = self.hand(room, user.id)
                        msg = await context.bot.send_message(chat_id=user.id, text=text, reply_markup=markup)
                        room.private_messages[user.id] = msg.message_id
                        found = True
                if not found:
                    await update.effective_message.reply_text("Начните игру командой /durak в группе.")
                return
            if chat.type not in ("group", "supergroup"):
                return
            print(f"Telegram durak command received: mode={mode}", flush=True)
            room = self.rooms.get(chat.id)
            if room is None or (room.game and room.game.finished
                                and (room.series is None or room.series.winner is not None)):
                room = Room(chat.id, user.id, (chat.title or "Подкидной дурак")[:100], mode=mode)
                self.rooms[chat.id] = room
            await self.publish(room, context.bot)

    async def teams_command(self, update, context):
        await self.command(update, context, mode="teams")

    async def solo_command(self, update, context):
        async with self.lock:
            self.expire()
            chat, user = update.effective_chat, update.effective_user
            if not chat or not user or chat.type not in ("private", "group", "supergroup"):
                return
            room = self.rooms.get(chat.id)
            if room is not None:
                await update.effective_message.reply_text(
                    "Здесь уже есть игра или серия. Завершите её через /durak_cancel, "
                    "либо отправьте /durak_solo в личном чате бота.")
                return
            room = Room(chat.id, user.id, "Тренировка 2 на 2", mode="teams",
                        names={user.id: user.full_name[:80], -1: "🤖 Компьютер 1",
                               -2: "🤖 Компьютер 2", -3: "🤖 Компьютер 3"},
                        computers={-1, -2, -3}, team_choices={user.id: 0, -1: 0, -2: 1, -3: 1})
            self.rooms[chat.id] = room
            await self.publish(room, context.bot)

    async def cancel(self, update, context):
        async with self.lock:
            chat, user = update.effective_chat, update.effective_user
            if not chat or not user:
                return
            room = self.rooms.get(chat.id)
            if not room:
                await update.effective_message.reply_text("В этой группе нет игры.")
                return
            if user.id != room.host:
                member = await context.bot.get_chat_member(chat.id, user.id)
                if member.status not in ("creator", "administrator"):
                    await update.effective_message.reply_text("Отменить игру может создатель или администратор.")
                    return
            del self.rooms[chat.id]
            await update.effective_message.reply_text("Игра и серия отменены. Новая игра: /durak или /durak_teams")

    async def callback(self, update, context):
        query = update.callback_query
        if not query:
            return
        async with self.lock:
            self.expire()
            try:
                parts = query.data.split(":")
                if len(parts) < 4 or parts[0] != "dk":
                    raise RuleError("Некорректная кнопка.")
                _, token, revision, action, *args = parts
                room = next((r for r in self.rooms.values() if r.token == token), None)
                if room is None:
                    raise RuleError("Игра завершена или истекла. Начните /durak в группе.")
                user = query.from_user
                if not query.message:
                    raise RuleError("Откройте исходное сообщение игры.")
                if action == "resume_ai":
                    if (not room.computers or not room.computer_pending or user.id != room.host
                            or query.message.chat.id != room.chat_id or int(revision) != room.revision):
                        raise RuleError("Эта кнопка недоступна или устарела.")
                elif action == "next":
                    if (query.message.chat.id != room.chat_id or room.series is None
                            or not room.game.finished or int(revision) != room.revision):
                        raise RuleError("Кнопка следующей партии устарела или партия ещё идёт.")
                    if user.id != room.host:
                        raise RuleError("Следующую партию начинает создатель серии.")
                    if room.series.winner is not None:
                        raise RuleError("Серия завершена. Новая серия: /durak_teams.")
                elif action in ("join", "start", "team", "mode", "lesson"):
                    if action == "lesson" and not room.computers:
                        raise RuleError("Учебные погоны доступны только в /durak_solo.")
                    if query.message.chat.id != room.chat_id or room.game:
                        raise RuleError("Набор в эту игру уже закрыт.")
                    if room.computers and (user.id != room.host or action not in ("start", "lesson")):
                        raise RuleError("Это личная тренировка создателя с компьютерами.")
                else:
                    if (not room.game or user.id not in room.names
                            or query.message.chat.type != "private" or query.message.chat.id != user.id):
                        raise RuleError("Управляйте своей рукой в личном чате с ботом.")
                    if action != "refresh":
                        if isinstance(room.game, TeamGame):
                            room.game.check_stamp(user.id, revision, action)
                        elif int(revision) != room.revision:
                            raise RuleError("Кнопка устарела. Нажмите «Обновить руку» или отправьте /durak в личном чате.")
                if action == "mode":
                    if user.id != room.host:
                        raise RuleError("Режим выбирает создатель лобби.")
                    if args[0] not in ("classic", "teams"):
                        raise RuleError("Неизвестный режим.")
                    if room.names:
                        raise RuleError("Режим меняется до присоединения игроков. Для нового лобби: /durak_cancel.")
                    room.mode = args[0]
                elif action == "team":
                    if room.mode != "teams":
                        raise RuleError("Выбор команды доступен только в режиме 2 на 2.")
                    team = int(args[0])
                    if team not in (0, 1):
                        raise RuleError("Неизвестная команда.")
                    if room.team_choices.get(user.id) == team:
                        raise RuleError("Вы уже в этой команде.")
                    if sum(t == team for t in room.team_choices.values()) >= 2:
                        raise RuleError("В этой команде уже два игрока.")
                    if user.id not in room.names:
                        try:
                            await context.bot.send_message(chat_id=user.id,
                                text=f"Вы присоединились к игре 2 на 2 в группе «{room.title}».")
                        except TelegramError:
                            raise RuleError("Откройте @" + context.bot.username
                                            + ", нажмите Start и снова выберите команду.") from None
                    room.names[user.id] = user.full_name[:80]
                    room.team_choices[user.id] = team
                elif action == "join":
                    if room.mode != "classic":
                        raise RuleError("В режиме 2 на 2 нажмите кнопку своей команды.")
                    if user.id in room.names:
                        raise RuleError("Вы уже присоединились.")
                    if len(room.names) >= 6:
                        raise RuleError("В игре уже 6 игроков.")
                    try:
                        await context.bot.send_message(chat_id=user.id,
                            text=f"Вы присоединились к игре в группе «{room.title}». Ждите начала.")
                    except TelegramError:
                        raise RuleError("Откройте @" + context.bot.username
                                        + ", нажмите Start и снова присоединитесь.") from None
                    room.names[user.id] = user.full_name[:80]
                elif action in ("start", "next", "lesson"):
                    if user.id != room.host:
                        raise RuleError("Начать игру может только её создатель.")
                    if room.mode == "teams":
                        if len(room.names) != 4 or any(
                                sum(t == team for t in room.team_choices.values()) != 2 for team in (0, 1)):
                            raise RuleError("Для начала нужны две команды по два игрока.")
                    elif not 2 <= len(room.names) <= 6:
                        raise RuleError("Для начала нужны от 2 до 6 игроков.")
                    for player, name in room.names.items():
                        if player in room.computers:
                            continue
                        try:
                            await context.bot.send_message(chat_id=player, text="Проверка связи перед раздачей 🃏")
                        except TelegramError:
                            raise RuleError(f"Не удалось написать игроку {name}. Он должен открыть бота.") from None
                    if room.mode == "teams":
                        if action == "lesson" and not room.computers:
                            raise RuleError("Учебные погоны доступны только в /durak_solo.")
                        if action in ("start", "lesson"):
                            room.lesson = action == "lesson"
                            teams = [[p for p in room.names if room.team_choices[p] == t] for t in (0, 1)]
                            room.series = TeamSeries(teams)
                        room.game = room.series.next_game()
                        if room.lesson:
                            setup_pogon_lesson(room.game)
                        room.computer_events.clear()
                        room.token = secrets.token_hex(6)  # Old-deal buttons can never play the new hand.
                    else:
                        room.game = Game(list(room.names))
                elif action in ("refresh", "target"):
                    target = int(args[0]) if action == "target" else None
                    text, markup = self.hand(room, user.id, target)
                    await query.answer()
                    room.private_messages[user.id] = await self.put(context.bot, user.id,
                        room.private_messages.get(user.id), text, markup)
                    return
                elif action == "attack":
                    room.game.attack(user.id, int(args[0]))
                elif action == "defend":
                    room.game.defend(user.id, int(args[0]), int(args[1]))
                elif action == "take":
                    room.game.take(user.id)
                elif action == "pass":
                    room.game.pass_turn(user.id)
                elif action == "pogon" and isinstance(room.game, TeamGame):
                    room.game.declare_pogon(user.id)
                elif action == "resume_ai":
                    pass  # advance_computers below resumes the bounded batch.
                else:
                    raise RuleError("Неизвестное действие.")
                room.revision += 1
                room.updated = time.monotonic()
                if room.series:
                    room.series.record_result()
                self.advance_computers(room)
                await query.answer()
                await self.publish(room, context.bot)
            except (RuleError, ValueError, IndexError, TypeError) as exc:
                message = str(exc) if isinstance(exc, RuleError) else "Некорректная кнопка. Обновите руку."
                await query.answer(message[:200], show_alert=True)
            except TelegramError:
                LOG.warning("Durak Telegram request failed; state is available via /durak")


def register_durak(application):
    controller = Durak()
    application.add_handler(CommandHandler("durak", controller.command))
    application.add_handler(CommandHandler("durak_teams", controller.teams_command))
    application.add_handler(CommandHandler("durak_solo", controller.solo_command))
    application.add_handler(CommandHandler("durak_cancel", controller.cancel))
    application.add_handler(CallbackQueryHandler(controller.callback, pattern=r"^dk:"))
    return controller

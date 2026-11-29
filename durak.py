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

    def data(self, action, *args):
        return ":".join(map(str, ("dk", self.token, self.revision, action, *args)))

    def button(self, text, action, *args):
        return Button(text, callback_data=self.data(action, *args))


class Durak:
    def __init__(self):
        self.rooms = {}
        self.lock = asyncio.Lock()

    def expire(self):
        # Lazy expiry also makes all old keyboards invalid after two idle hours.
        for chat_id, room in list(self.rooms.items()):
            if time.monotonic() - room.updated > IDLE_SECONDS:
                del self.rooms[chat_id]

    def summary(self, room):
        g = room.game
        if not g:
            players = "\n".join(f"{i}. {name}" for i, name in enumerate(room.names.values(), 1))
            return ("🃏 Подкидной дурак · 36 карт\nОт 2 до 6 игроков.\n\n"
                    + (players or "Пока никто не присоединился.")
                    + "\n\nСначала откройте бота в личных сообщениях и нажмите Start, "
                    "затем «Присоединиться». Начинает создатель игры.\n"
                    "Отмена: /durak_cancel. После 2 часов без ходов игра истекает.")
        if g.finished:
            return (f"🃏 Игра окончена! Проиграл: {room.names[g.loser]}." if g.loser is not None
                    else "🃏 Игра окончена! Ничья — все остались без карт.")
        table = "\n".join(f"{i + 1}. {label(a)} → {label(b) if b is not None else '…'}"
                          for i, (a, b) in enumerate(g.table)) or "Стол пуст."
        counts = "\n".join(f"{room.names[p]}: {len(g.hands[p])} карт"
                           + (" · вышел" if p not in g.active else "") for p in g.players)
        return (f"🃏 {room.title}\nКозырь: {label(g.trump_card)} · В колоде: {len(g.deck)}\n"
                f"Ходит: {room.names[g.attacker]}\nЗащищается: {room.names[g.defender]}\n\n"
                f"{table}\n\n{counts}\n\n"
                + ("Защищающийся берёт. Можно ещё подкинуть или нажать «Больше не подкидываю»."
                   if g.taking else "Подкидывайте по достоинству любой карты на столе. "
                   "После защиты все нападающие подтверждают «Больше не подкидываю»."))

    def lobby_markup(self, room, username):
        return Markup([[Button("Открыть бота", url=f"https://t.me/{username}?start=durak")],
                       [room.button("Присоединиться", "join"), room.button("Начать игру", "start")]])

    def hand(self, room, player, target=None):
        g = room.game
        text = self.summary(room) + "\n\nВаши карты: " + (
            " ".join(label(c) for c in sorted(g.hands[player])) or "нет")
        rows = []
        if not g.finished and player in g.active:
            if player == g.defender and not g.taking:
                if target is None:
                    rows += [[room.button(f"Побить {label(a)}", "target", i)]
                             for i, (a, b) in enumerate(g.table) if b is None]
                elif 0 <= target < len(g.table) and g.table[target][1] is None:
                    text += f"\nВыберите карту против {label(g.table[target][0])}:"
                    buttons = [room.button(label(c), "defend", c, target) for c in sorted(g.hands[player])
                               if beats(c, g.table[target][0], g.trump)]
                    rows += [buttons[i:i + 4] for i in range(0, len(buttons), 4)]
                    if not buttons:
                        text += "\nПодходящих карт нет."
                if g.table:
                    rows.append([room.button("Беру", "take")])
            elif player != g.defender:
                buttons = [room.button(label(c), "attack", c) for c in sorted(g.hands[player])
                           if g.can_attack(player, c)]
                rows += [buttons[i:i + 4] for i in range(0, len(buttons), 4)]
                if g.table and (g.taking or all(b is not None for _, b in g.table)):
                    rows.append([room.button("Больше не подкидываю", "pass")])
            rows.append([room.button("Обновить руку", "refresh")])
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
        try:
            room.message_id = await self.put(bot, room.chat_id, room.message_id, text, markup)
        except TelegramError:
            LOG.warning("Durak group update failed")

    async def command(self, update, context):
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
            room = self.rooms.get(chat.id)
            if room is None or (room.game and room.game.finished):
                room = Room(chat.id, user.id, (chat.title or "Подкидной дурак")[:100])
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
            await update.effective_message.reply_text("Игра отменена. Новая игра: /durak")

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
                if action in ("join", "start"):
                    if query.message.chat.id != room.chat_id or room.game:
                        raise RuleError("Набор в эту игру уже закрыт.")
                else:
                    if (not room.game or user.id not in room.names
                            or query.message.chat.type != "private" or query.message.chat.id != user.id):
                        raise RuleError("Управляйте своей рукой в личном чате с ботом.")
                    if int(revision) != room.revision and action != "refresh":
                        raise RuleError("Кнопка устарела. Нажмите «Обновить руку» или отправьте /durak в личном чате.")
                if action == "join":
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
                elif action == "start":
                    if user.id != room.host:
                        raise RuleError("Начать игру может только её создатель.")
                    if not 2 <= len(room.names) <= 6:
                        raise RuleError("Для начала нужны от 2 до 6 игроков.")
                    for player, name in room.names.items():
                        try:
                            await context.bot.send_message(chat_id=player, text="Проверка связи перед раздачей 🃏")
                        except TelegramError:
                            raise RuleError(f"Не удалось написать игроку {name}. Он должен открыть бота.") from None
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
                else:
                    raise RuleError("Неизвестное действие.")
                room.revision += 1
                room.updated = time.monotonic()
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
    application.add_handler(CommandHandler("durak_cancel", controller.cancel))
    application.add_handler(CallbackQueryHandler(controller.callback, pattern=r"^dk:"))
    return controller

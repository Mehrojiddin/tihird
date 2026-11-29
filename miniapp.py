"""Authenticated, private views of the existing team engine for Telegram Mini App."""
import hashlib
import hmac
import json
import secrets
import threading
import time
from urllib.parse import parse_qsl

from flask import jsonify, request, send_from_directory
from durak import Room, TeamSeries, RuleError, Durak, beats, setup_pogon_lesson


def authenticate(raw, token, now=None):
    try:
        if not token or not isinstance(raw, str) or len(raw) > 8192:
            raise ValueError
        pairs = parse_qsl(raw, strict_parsing=True)
        data = dict(pairs)
        if len(data) != len(pairs):
            raise ValueError
        digest = data.pop('hash')
        secret = hmac.digest(b'WebAppData', token.encode(), 'sha256')
        check = '\n'.join(f'{k}={v}' for k, v in sorted(data.items()))
        if not hmac.compare_digest(hmac.new(secret, check.encode(), hashlib.sha256).hexdigest(), digest):
            raise ValueError
        age = (time.time() if now is None else now) - int(data['auth_date'])
        if not -30 <= age <= 7200:
            raise ValueError
        user = json.loads(data['user'])
        if type(user.get('id')) is not int or user['id'] <= 0:
            raise ValueError
        return {'id': user['id'], 'name': str(user.get('first_name', 'Игрок'))[:80]}
    except (ValueError, KeyError, TypeError, AttributeError):
        raise PermissionError('Откройте приложение заново через кнопку «Играть» в Telegram.') from None


class Tables:
    def __init__(self):
        self.rooms = {}
        self.lock = threading.RLock()
        self.controller = Durak()

    def execute(self, user, body):
        # Flask threads, computer actions and all mutations share this lock.
        with self.lock:
            now = time.monotonic()
            self.rooms = {k: r for k, r in self.rooms.items() if now - r.updated < 7200}
            uid, op = user['id'], body.get('op', 'list')
            if op == 'list':
                return {'rooms': [{'code': k, 'lesson': r.lesson, 'solo': bool(r.computers)}
                                  for k, r in self.rooms.items() if uid in r.names]}
            if op == 'create':
                if sum(uid in r.names for r in self.rooms.values()) >= 3 or len(self.rooms) >= 500:
                    raise RuleError('Закройте один из своих столов перед созданием нового.')
                mode = body.get('mode')
                if mode not in ('teams', 'solo', 'lesson'):
                    raise RuleError('Неизвестный режим.')
                r = Room(0, uid, 'Mini App', mode='teams', names={uid: user['name']},
                         team_choices={uid: 0}, lesson=mode == 'lesson')
                if mode != 'teams':
                    r.computers = {-1, -2, -3}
                    r.names.update({-1: 'Компьютер 1', -2: 'Компьютер 2', -3: 'Компьютер 3'})
                    r.team_choices.update({-1: 0, -2: 1, -3: 1})
                    self.start(r)
                code = secrets.token_hex(5).upper()
                self.rooms[code] = r
                return self.view(code, r, uid)
            code = str(body.get('code', '')).upper()
            r = self.rooms.get(code)
            if not r:
                raise RuleError('Стол не найден или истёк. Вернитесь в меню.')
            if op == 'join' and uid not in r.names:
                if r.game or r.computers or len(r.names) >= 4:
                    raise RuleError('Набор за этот стол закрыт.')
                if sum(uid in x.names for x in self.rooms.values()) >= 3:
                    raise RuleError('У вас уже три стола.')
                r.names[uid] = user['name']
                r.revision += 1
            if uid not in r.names:
                raise PermissionError('Вы не участник этого стола.')
            if op in ('state', 'join'):
                return self.view(code, r, uid)
            if op in ('team', 'start', 'next', 'close', 'resume'):
                if body.get('revision') != r.revision:
                    raise RuleError('Стол обновился. Повторите действие.')
                if op != 'team' and uid != r.host:
                    raise RuleError('Это действие доступно создателю стола.')
                if op == 'close':
                    del self.rooms[code]
                    return {'closed': True}
                if op == 'team':
                    team = body.get('team')
                    if r.game or type(team) is not int or team not in (0, 1):
                        raise RuleError('Сейчас нельзя выбрать команду.')
                    if r.team_choices.get(uid) != team and sum(t == team for t in r.team_choices.values()) >= 2:
                        raise RuleError('В команде уже два игрока.')
                    r.team_choices[uid] = team
                elif op == 'start':
                    if r.game:
                        raise RuleError('Игра уже началась.')
                    self.start(r)
                elif op == 'next':
                    if not r.series or not r.game.finished:
                        raise RuleError('Сначала завершите партию.')
                    r.game = r.series.next_game()
                    if r.lesson:
                        setup_pogon_lesson(r.game)
                    r.token = secrets.token_hex(6)
                    r.computer_events.clear()
                elif not r.computer_pending:
                    raise RuleError('Компьютеры ожидают ваш ход.')
            elif op in ('attack', 'defend', 'take', 'pass', 'pogon'):
                g = r.game
                if not g or body.get('deal') != r.token:
                    raise RuleError('Эта раздача уже закончилась.')
                g.check_stamp(uid, body.get('stamp'), op)
                if op in ('attack', 'defend'):
                    card = body.get('card')
                    if type(card) is not int or not 0 <= card < 36:
                        raise RuleError('Выберите карту своей руки.')
                    if op == 'attack':
                        g.attack(uid, card)
                    else:
                        target = body.get('target')
                        if type(target) is not int or not 0 <= target < len(g.table):
                            raise RuleError('Выберите карту на столе.')
                        g.defend(uid, card, target)
                else:
                    {'take': g.take, 'pass': g.pass_turn, 'pogon': g.declare_pogon}[op](uid)
            else:
                raise RuleError('Неизвестное действие.')
            r.updated = now
            r.revision += 1
            if r.series:
                r.series.record_result()
                self.controller.advance_computers(r)
            return self.view(code, r, uid)

    def start(self, r):
        teams = [[p for p in r.names if r.team_choices.get(p) == t] for t in (0, 1)]
        if any(len(t) != 2 for t in teams):
            raise RuleError('Нужно четыре игрока: по двое в каждой команде.')
        r.series = TeamSeries(teams)
        r.game = r.series.next_game()
        if r.lesson:
            setup_pogon_lesson(r.game)
        r.token = secrets.token_hex(6)
        self.controller.advance_computers(r)

    def view(self, code, r, uid):
        g = r.game
        result = {'code': code, 'revision': r.revision, 'deal': r.token, 'you': uid, 'host': r.host,
                  'lesson': r.lesson, 'solo': bool(r.computers), 'pending': r.computer_pending,
                  'events': r.computer_events, 'players': [
                      {'id': p, 'name': r.names[p], 'team': r.team_choices.get(p),
                       'count': len(g.hands[p]) if g else 0} for p in (g.players if g else r.names)]}
        if not g:
            return result
        attacks = [c for c in g.hands[uid] if not g.finished and g.can_attack(uid, c)]
        defenses = {str(i): [c for c in g.hands[uid] if beats(c, a, g.trump)]
                    for i, (a, b) in enumerate(g.table)
                    if b is None and not g.finished and not g.taking and g.defender == uid}
        pogon = False
        if not g.finished:
            try:
                g.pogon_plan(uid)
                pogon = uid not in g.pogon_consents
            except RuleError:
                pass
        result.update(hand=list(g.hands[uid]), table=[list(pair) for pair in g.table],
                      deck=len(g.deck), trump=g.trump, trump_card=g.trump_card, discard=len(g.discard),
                      attacker=g.attacker, defender=g.defender, taking=g.taking, finished=g.finished,
                      winner=g.winner, progress=list(r.series.progress), series_winner=r.series.winner,
                      number=r.series.number, stamp=g.stamp(uid), attacks=attacks, defenses=defenses,
                      pogon=pogon, consent=uid in g.pogon_consents,
                      can_take=bool(not g.finished and uid == g.defender and g.table and not g.taking),
                      can_pass=bool(not g.finished and g.is_attacking(uid) and g.hands[uid]
                                    and uid not in g.passed and g.table and
                                    (g.taking or all(b is not None for a, b in g.table))))
        return result


def install(web, token_provider):
    tables = Tables()
    web.config['MAX_CONTENT_LENGTH'] = 16384

    @web.get('/play')
    def play_page():
        return send_from_directory(web.static_folder, 'miniapp.html')

    @web.post('/api/game')
    def game_api():
        try:
            user = authenticate(request.headers.get('X-Telegram-Init-Data'), token_provider())
            body = request.get_json(silent=True)
            if not isinstance(body, dict):
                raise RuleError('Ожидается JSON-запрос.')
            response = jsonify(tables.execute(user, body))
        except PermissionError as exc:
            response = jsonify(error=str(exc))
            response.status_code = 401
        except RuleError as exc:
            response = jsonify(error=str(exc))
            response.status_code = 409
        response.headers['Cache-Control'] = 'no-store'
        response.headers['X-Content-Type-Options'] = 'nosniff'
        return response

    return tables

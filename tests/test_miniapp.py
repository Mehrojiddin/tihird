import concurrent.futures
import hashlib
import hmac
import json
import time
import unittest
from urllib.parse import urlencode
from flask import Flask

from miniapp import authenticate, install

TOKEN = '123:unit-test-only'


def signed(uid=1, when=None, name='Игрок'):
    fields = {'auth_date': str(int(time.time()) if when is None else when),
              'user': json.dumps({'id': uid, 'first_name': name}), 'query_id': 'test'}
    key = hmac.digest(b'WebAppData', TOKEN.encode(), 'sha256')
    fields['hash'] = hmac.new(key, '\n'.join(f'{k}={v}' for k, v in sorted(fields.items())).encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


class MiniAppTests(unittest.TestCase):
    def setUp(self):
        self.web = Flask(__name__)
        self.tables = install(self.web, lambda: TOKEN)

    def req(self, body, uid=1, status=200):
        with self.web.test_client() as client:
            response = client.post('/api/game', json=body, headers={'X-Telegram-Init-Data': signed(uid)})
            self.assertEqual(response.status_code, status, response.get_json())
            self.assertEqual(response.headers['Cache-Control'], 'no-store')
            return response.get_json()

    def move(self, s, op, uid=1, status=200, **extra):
        return self.req(dict(code=s['code'], revision=s['revision'], deal=s['deal'],
                             stamp=s.get('stamp'), op=op, **extra), uid, status)

    def test_authentication_signature_age_identity_and_duplicate_fields(self):
        self.assertEqual(authenticate(signed(), TOKEN)['id'], 1)
        for raw in ('', signed()+'x', signed(when=1), signed(when=int(time.time())+100),
                    signed()+'&user={}', signed(uid=-1), signed(uid=True)):
            with self.assertRaises(PermissionError):
                authenticate(raw, TOKEN)
        with self.web.test_client() as client:
            self.assertEqual(client.post('/api/game', json={'op':'list'}).status_code, 401)
            self.assertEqual(client.post('/api/game', json=[], headers={'X-Telegram-Init-Data':signed()}).status_code, 409)

    def test_lobby_teams_privacy_and_host_controls(self):
        s = self.req({'op':'create','mode':'teams'})
        self.move(s, 'state', uid=9, status=401)
        for uid in (2, 3, 4):
            s = self.move(s, 'join', uid=uid)
            s = self.move(s, 'team', uid=uid, team=1-uid%2)
        self.move(s, 'join', uid=5, status=409)
        self.move(s, 'start', uid=2, status=409)
        s = self.move(s, 'start')
        r = self.tables.rooms[s['code']]
        for uid in (1, 2, 3, 4):
            view = self.move(s, 'state', uid=uid)
            self.assertEqual(view['hand'], r.game.hands[uid])
            self.assertNotIn('hands', view)
            self.assertNotIn('hands', json.dumps(view['players']))
            self.assertEqual(sum(p['count'] for p in view['players']) + view['deck'], 36)
        self.move(s, 'close', uid=2, status=409)
        self.move(s, 'close')
        self.move(s, 'state', status=409)

    def test_all_ten_pogons_via_authenticated_api_and_replayed_deals(self):
        s = self.req({'op':'create','mode':'lesson'})
        for stage in range(10):
            self.assertEqual(s['progress'], [stage, 0])
            for card in ([17, 16] if stage == 9 else [8, 7]):
                old = s
                s = self.move(s, 'attack', card=card)
                self.move(old, 'attack', card=card, status=409)
                self.assertTrue(s['taking'])
                s = self.move(s, 'pass')
            self.assertTrue(s['pogon'])
            s = self.move(s, 'pogon')
            self.assertTrue(s['finished'])
            self.assertEqual(s['progress'], [stage+1, 0])
            if stage < 9:
                old = s
                s = self.move(s, 'next')
                self.move(old, 'attack', card=8, status=409)
        self.assertEqual(s['series_winner'], 0)
        self.move(s, 'next', status=409)

    def test_parallel_duplicate_clicks_only_apply_once(self):
        s = self.req({'op':'create','mode':'lesson'})
        body = dict(op='attack', code=s['code'], stamp=s['stamp'], deal=s['deal'], card=8)
        def click():
            with self.web.test_client() as c:
                return c.post('/api/game', json=body, headers={'X-Telegram-Init-Data':signed()}).status_code
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            self.assertEqual(sorted(pool.map(lambda _:click(), range(2))), [200,409])

    def test_simultaneous_partners_and_defense_through_api(self):
        from test_durak_teams import team_fixture
        s = self.req({'op':'create','mode':'teams'})
        for uid in (2, 3, 4):
            s = self.move(s, 'join', uid=uid)
            s = self.move(s, 'team', uid=uid, team=1-uid%2)
        s = self.move(s, 'start')
        r = self.tables.rooms[s['code']]
        r.game = r.series.game = team_fixture({1:[0,8],2:[1,10,17],3:[9,16],4:[18,19]})
        views = [self.move(s, 'state', uid=p) for p in (1,3)]
        def attack(pair):
            p,c,v=pair
            return self.move(v,'attack',uid=p,card=c)
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            list(pool.map(attack,[(1,0,views[0]),(3,9,views[1])]))
        self.assertEqual(len(r.game.table),2)
        defender = self.move(s,'state',uid=2)
        target = next(i for i,pair in enumerate(defender['table']) if pair[0]==0)
        self.assertIn(1,defender['defenses'][str(target)])
        defended = self.move(defender,'defend',uid=2,card=1,target=target)
        self.assertEqual(defended['table'][target],[0,1])

    def test_invalid_actions_cannot_change_hand_and_capacity_is_bounded(self):
        s = self.req({'op':'create','mode':'lesson'})
        for card in (True, -1, 36, '8', None, [], {}):
            self.move(s, 'attack', card=card, status=409)
        self.assertEqual(self.move(s, 'state')['hand'], s['hand'])
        self.req({'op':'create','mode':'solo'})
        self.req({'op':'create','mode':'solo'})
        self.req({'op':'create','mode':'solo'}, status=409)
        self.assertEqual(len(self.req({'op':'list'})['rooms']), 3)

    def test_static_entry_and_bot_play_buttons(self):
        import bot
        with bot.web.test_client() as c:
            self.assertEqual(c.get('/play').status_code, 200)
            self.assertIn(b'miniapp.js', c.get('/play').data)
            self.assertEqual(c.get('/static/miniapp.js').status_code, 200)
        self.assertTrue(bot.play_markup().inline_keyboard[0][0].web_app.url.endswith('/play'))
        self.assertIsNone(bot.play_markup(False).inline_keyboard[0][0].web_app)

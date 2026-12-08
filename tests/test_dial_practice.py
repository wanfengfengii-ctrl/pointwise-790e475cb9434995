import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from dial_fixture import open_dial
from tests.http_fixture import BrowserCase, cells


class DialBrowserCase(BrowserCase):
    def setUp(self):
        super().setUp()
        self.dial_directory = TemporaryDirectory(prefix='river-dial-port-test-')
        self.addCleanup(self.dial_directory.cleanup)
        self.dial_db = Path(self.dial_directory.name) / 'dial.sqlite3'
        self._previous_dial_db = os.environ.get('POINTWISE_DIAL_DB')
        os.environ['POINTWISE_DIAL_DB'] = str(self.dial_db)
        self.addCleanup(self._restore_dial_env)
        with open_dial(self.dial_db) as dial:
            dial.initialize()

    def _restore_dial_env(self):
        if self._previous_dial_db is None:
            os.environ.pop('POINTWISE_DIAL_DB', None)
        else:
            os.environ['POINTWISE_DIAL_DB'] = self._previous_dial_db

    def port(self):
        return open_dial(self.dial_db)

    def post_event(self, seq, delta, event=None, dial='dial-1'):
        return self.request('/dial/event', {
            'dial': dial,
            'event': event or f'turn-{seq}',
            'seq': str(seq),
            'delta': str(delta),
        })

    def round_state(self, document):
        return self.element(document, 'dial-round-state').attrib

    def event_row(self, document, event):
        ledger = document.find('.//section[@id="dial-events-ledger"]')
        self.assertIsNotNone(ledger, 'dial-events-ledger section')
        row = ledger.find(f'.//tr[@data-event="{event}"]')
        self.assertIsNotNone(row, f'ledger row {event}')
        return row

    def open_round(self, desk='annex', old='A', new='B'):
        base = self.get('/base', desk=desk)
        self.assertIsNotNone(base.find('.//form[@id="dial-start-form"]'))
        status, document = self.submit_form(
            base, 'dial-start-form', old_channel=old, new_channel=new,
        )
        self.assertEqual(status, 200)
        state = self.round_state(document)
        return int(state['data-round']), document

    def switch_form(self, rid, form_id='dial-switch-form', **changes):
        page = self.get('/dial', round=rid)
        return self.submit_form(page, form_id, **changes)


class TestDialPracticeScenario(DialBrowserCase):
    """DIAL.md 的一轮现场输入：A 从 95 上拨 10 再下拨 10，后拨先送。"""

    def test_new_lamp_first_path_with_lost_reply_and_replay(self):
        status, base = self.tune('A', '95')
        self.assertEqual(status, 200)
        self.assertEqual(self.base_values(base), {'A': '95', 'B': '25'})

        rid, opened = self.open_round()
        state = self.round_state(opened)
        self.assertEqual(state['data-dial'], 'dial-1')
        self.assertEqual((state['data-old-channel'], state['data-new-channel']), ('A', 'B'))
        self.assertEqual(state['data-switch-state'], 'none')
        channel_rows = {
            row.attrib['data-channel']: cells(row)
            for row in opened.findall('.//section[@id="dial-round-state"]//tr[@data-channel]')
        }
        self.assertEqual(channel_rows['A'][3], '95')
        self.assertEqual(channel_rows['B'][3], '25')

        with self.port() as dial:
            self.assertEqual(dial.capture(10)['seq'], 1)
            self.assertEqual(dial.capture(-10)['seq'], 2)

        # 后拨（第 2 拨 -10）先送到；分界未核清，只收件不实办。
        status, result = self.post_event(2, -10)
        self.assertEqual(status, 200)
        result_state = self.element(result, 'dial-event-result').attrib
        self.assertEqual(result_state['data-state'], 'pending')
        self.assertEqual(result_state['data-round'], str(rid))

        page = self.get('/dial', round=rid)
        row2 = self.event_row(page, 'turn-2')
        self.assertEqual(row2.attrib['data-state'], 'received')
        self.assertEqual(row2.attrib['data-channel'], '')
        self.assertIn('待核', cells(row2)[3])

        # 下一笔新控制办妥后丢确认：网页申请换接。
        with self.port() as dial:
            dial.drop_next_reply()
        status, switched = self.switch_form(rid, kind='mark')
        self.assertEqual(status, 200)
        state = self.round_state(switched)
        self.assertEqual(state['data-switch-state'], 'requested')
        self.assertEqual(state['data-boundary'], '')
        self.assertIsNotNone(switched.find('.//*[@id="dial-switch-pending"]'))
        self.assertIsNotNone(switched.find('.//form[@id="dial-recheck-form"]'))
        self.assertEqual(self.element(switched, 'dial-switch-op').attrib['data-op'],
                         f'switch-r{rid}')
        # 失答不另开换接：库里只有一个换接号。
        self.assertEqual(
            self.sql('SELECT switch_op FROM dial_rounds WHERE round_id = ?', (rid,)),
            [(f'switch-r{rid}',)],
        )

        # 刷新页面凭原换接号续核：原执 through=2，分界查清。
        page = self.get('/dial', round=rid)
        state = self.round_state(page)
        self.assertEqual(state['data-switch-state'], 'verified')
        self.assertEqual(state['data-boundary'], '2')
        row2 = self.event_row(page, 'turn-2')
        self.assertEqual(row2.attrib['data-channel'], 'A')
        self.assertEqual(row2.attrib['data-state'], 'received')
        self.assertIn('turn-1', cells(row2)[8])  # 欠前拨说明

        # 核清分界后先办新灯：第 3 拨 +10 归 B，25 -> 35，实办次序 1。
        with self.port() as dial:
            third = dial.capture(10)
        self.assertEqual(third['seq'], 3)
        status, result = self.post_event(3, 10)
        self.assertEqual(status, 200)
        attrs = self.element(result, 'dial-event-result').attrib
        self.assertEqual((attrs['data-state'], attrs['data-level-after'], attrs['data-order']),
                         ('executed', '35', '1'))
        page = self.get('/dial', round=rid)
        row3 = self.event_row(page, 'turn-3')
        self.assertEqual((row3.attrib['data-channel'], row3.attrib['data-order'],
                          row3.attrib['data-level-after'], row3.attrib['data-state']),
                         ('B', '1', '35', 'executed'))
        self.assertEqual(self.base_values(self.get('/base', desk='annex'))['B'], '35')
        self.assertEqual(self.base_values(self.get('/base', desk='annex'))['A'], '95')

        # 同号同内容复领原执：turn-2 仍欠前件，不重复登记。
        status, replay = self.post_event(2, -10)
        self.assertEqual(status, 200)
        self.assertEqual(self.element(replay, 'dial-event-result').attrib['data-replayed'], '1')
        self.assertEqual(self.sql('SELECT COUNT(*) FROM dial_events WHERE round_id = ?', (rid,)),
                         [(2,)])
        # 已办的 turn-3 同号同内容复领原执。
        status, replay3 = self.post_event(3, 10)
        self.assertEqual(status, 200)
        attrs3 = self.element(replay3, 'dial-event-result').attrib
        self.assertEqual((attrs3['data-replayed'], attrs3['data-order'], attrs3['data-level-after']),
                         ('1', '1', '35'))

        # 同号异内容 -> 409，原记录保留。
        status, conflict = self.post_event(2, -9)
        self.assertEqual(status, 409)
        self.assertIn('同号异内容', self.element(conflict, 'message').text)
        self.assertEqual(
            self.sql('SELECT delta, state FROM dial_events WHERE event = "turn-2"'),
            [('-10', 'received')],
        )

        # 补送先采原件 turn-1：A 95 截幅后 100（+10 本应 105），
        # 随后同灯后拨 turn-2 按序 100 -> 90。
        status, result = self.post_event(1, 10)
        self.assertEqual(status, 200)
        attrs1 = self.element(result, 'dial-event-result').attrib
        self.assertEqual((attrs1['data-level-after'], attrs1['data-order']), ('100', '2'))
        page = self.get('/dial', round=rid)
        expected = {
            'turn-1': ('A', '2', '95', '100'),
            'turn-2': ('A', '3', '100', '90'),
            'turn-3': ('B', '1', '25', '35'),
        }
        for event, (channel, order, before, after) in expected.items():
            row = self.event_row(page, event)
            self.assertEqual(row.attrib['data-channel'], channel, event)
            self.assertEqual(row.attrib['data-order'], order, event)
            self.assertEqual(row.attrib['data-level-after'], after, event)
            self.assertEqual(cells(row)[5], before, event)  # 办前亮度
            self.assertEqual(cells(row)[2], f'{10 if event == "turn-1" or event == "turn-3" else -10:+d}')
        self.assertEqual(
            self.base_values(self.get('/base', desk='annex')),
            {'A': '90', 'B': '35'},
        )

        # 欠执办齐后停拨结练；结练后普通底灯入口解锁。
        status, finished = self.submit_form(page, 'dial-finish-form')
        self.assertEqual(status, 200)
        self.assertEqual(self.round_state(finished)['data-finished'], '1')
        self.assertIsNone(finished.find('.//form[@id="dial-finish-form"]'))
        status, tuned = self.tune('A', '70')
        self.assertEqual(status, 200)
        self.assertEqual(self.base_values(tuned)['A'], '70')

        # 轮次列表与按轮号查回仍然可用。
        home = self.get('/dial')
        self.assertIsNotNone(home.find(f'.//tr[@data-round="{rid}"]'))
        again = self.get('/dial', round=rid)
        self.assertEqual(self.round_state(again)['data-finished'], '1')
        self.assertEqual(len(again.findall('.//tr[@data-event]')), 3)

        # 结练后重投同号同内容仍复领原执；同号异内容仍返回 409。
        status, replay_after = self.post_event(2, -10)
        self.assertEqual(status, 200)
        attrs = self.element(replay_after, 'dial-event-result').attrib
        self.assertEqual((attrs['data-replayed'], attrs['data-order'], attrs['data-level-after']),
                         ('1', '3', '90'))
        status, conflict_after = self.post_event(2, -9)
        self.assertEqual(status, 409)
        self.assertIn('同号异内容', self.element(conflict_after, 'message').text)


class TestDialPausePathAndLinkRecovery(DialBrowserCase):
    def test_pause_wait_offline_recover_complete_and_finish(self):
        self.assertEqual(self.tune('A', '95')[0], 200)
        rid, _ = self.open_round()

        with self.port() as dial:
            dial.capture(10)
            dial.capture(-10)
        self.assertEqual(self.post_event(2, -10)[0], 200)

        # 申请换接前断开控制联络：申请登记原换接号但控制未送达。
        with self.port() as dial:
            dial.set_online(False)
        page = self.get('/dial', round=rid)
        status, offline_doc = self.submit_form(page, 'dial-switch-form', kind='pause')
        self.assertEqual(status, 200)
        state = self.round_state(offline_doc)
        self.assertEqual(state['data-switch-state'], 'requested')
        self.assertIn('断开', self.element(offline_doc, 'message').text)

        # 断联期间续核仍为待核，且不另开换接。
        status, still_pending = self.submit_form(
            self.get('/dial', round=rid), 'dial-recheck-form',
        )
        self.assertEqual(status, 200)
        self.assertEqual(self.round_state(still_pending)['data-switch-state'], 'requested')
        self.assertEqual(
            self.sql('SELECT COUNT(*) FROM dial_rounds WHERE round_id = ? AND switch_op = ?',
                     (rid, f'switch-r{rid}')),
            [(1,)],
        )

        # 恢复联络后凭原换接号续核，控制以 pause 受理，分界 through=2。
        with self.port() as dial:
            dial.set_online(True)
        status, verified = self.submit_form(
            self.get('/dial', round=rid), 'dial-recheck-form',
        )
        self.assertEqual(status, 200)
        state = self.round_state(verified)
        self.assertEqual(state['data-switch-state'], 'verified')
        self.assertEqual(state['data-boundary'], '2')
        self.assertIsNotNone(verified.find('.//form[@id="dial-complete-form"]'))

        # 办妥换接：pause 路径用新的恢复控制号 resume-rN 恢复采集。
        status, settled = self.submit_form(verified, 'dial-complete-form')
        self.assertEqual(status, 200)
        self.assertEqual(self.round_state(settled)['data-switch-state'], 'settled')
        self.assertEqual(
            self.sql('SELECT resume_op, resume_state FROM dial_rounds WHERE round_id = ?', (rid,)),
            [(f'resume-r{rid}', 'done')],
        )
        with self.port() as dial:
            self.assertEqual(dial.observe(), {'paused': False, 'through': 2})
            self.assertEqual(dial.capture(10)['seq'], 3)

        self.assertEqual(self.post_event(3, 10)[0], 200)
        self.assertEqual(self.post_event(1, 10)[0], 200)
        page = self.get('/dial', round=rid)
        ledger = page.find('.//section[@id="dial-events-ledger"]')
        rows = {row.attrib['data-event']: row for row in ledger.findall('.//tr[@data-event]')}
        self.assertEqual(rows['turn-1'].attrib['data-level-after'], '100')
        self.assertEqual(rows['turn-2'].attrib['data-level-after'], '90')
        self.assertEqual(rows['turn-3'].attrib['data-level-after'], '35')

        status, finished = self.submit_form(page, 'dial-finish-form')
        self.assertEqual(status, 200)
        self.assertEqual(self.round_state(finished)['data-finished'], '1')
        with self.port() as dial:
            self.assertTrue(dial.observe()['paused'])
        # 旧表单不能再次换接：对已结练轮次提交换接返回 409。
        status, again = self.request('/dial/switch', {'round': str(rid), 'kind': 'mark'})
        self.assertEqual(status, 409)
        self.assertIn('已停拨结练', self.element(again, 'message').text)


class TestDialLocksAndRoundRules(DialBrowserCase):
    def test_ordinary_entries_locked_but_other_desks_and_score_continue(self):
        self.assertEqual(self.tune('A', '95')[0], 200)
        rid, _ = self.open_round()

        # 轮内普通底灯入口改写两灯 -> 409，数值不变。
        for channel in ('A', 'B'):
            status, doc = self.tune(channel, '80')
            self.assertEqual(status, 409, channel)
            self.assertIn('锁定', self.element(doc, 'message').text)
        self.assertEqual(self.base_values(self.get('/base', desk='annex')),
                         {'A': '95', 'B': '25'})

        # 轮内更改 annex 标定 -> 409，版本不变。
        setup = self.get('/setup', desk='annex')
        _, setup_fields = self.form_fields(setup, 'setup-form')
        channels = json.loads(setup_fields['channels'])
        channels[0]['high'] = '99'
        status, changed = self.submit_form(
            setup, 'setup-form', channels=json.dumps(channels, ensure_ascii=False),
        )
        self.assertEqual(status, 409)
        self.assertIn('标定已锁定', self.element(changed, 'message').text)
        profile = self.element(self.get('/setup', desk='annex'), 'desk-profile')
        self.assertEqual(profile.attrib['data-version'], '1')

        # 相同标定内容保存仍为 200 且保留版本。
        status, same = self.submit_form(setup, 'setup-form')
        self.assertEqual(status, 200)
        self.assertEqual(self.element(same, 'desk-profile').attrib['data-version'], '1')

        # 其他台面普通底灯照常。
        status, studio_base = self.tune('A', '12', desk='studio')
        self.assertEqual(status, 200)
        self.assertEqual(self.base_values(studio_base)['A'], '12')

        # 整谱领谱与逐拍办理照常（示例 evening 源台 studio，相容台 annex）。
        release, run, document = self.new_run()
        self.assertEqual(self.run_state(document)['data-run'], str(run))
        status, performed = self.submit_form(document, 'perform-form')
        self.assertEqual(status, 200)
        self.assertEqual(self.samples(performed, 0, 'A')[0], '5')
        # 轮次仍在，锁仍然有效。
        self.assertEqual(self.tune('A', '1')[0], 409)

        # 同一拨轮不能同时开第二轮。
        status, conflict = self.request('/dial/start', {
            'desk': 'annex', 'old_channel': 'A', 'new_channel': 'B',
        })
        self.assertEqual(status, 409)
        self.assertIn('已有进行中的轮次', self.element(conflict, 'message').text)
        self.assertEqual(self.sql('SELECT COUNT(*) FROM dial_rounds'), [(1,)])

    def test_start_requires_two_distinct_calibrated_channels(self):
        # solo 只有 A 一条灯道：网页不提供开轮表单，直接提交也返回 400。
        solo = self.get('/base', desk='solo')
        self.assertIsNone(solo.find('.//form[@id="dial-start-form"]'))
        status, doc = self.request('/dial/start', {
            'desk': 'solo', 'old_channel': 'A', 'new_channel': 'B',
        })
        self.assertEqual(status, 400)
        self.assertIn('没有已标定灯道 B', self.element(doc, 'message').text)

        # 两条灯道相同 -> 400。
        status, doc = self.request('/dial/start', {
            'desk': 'annex', 'old_channel': 'A', 'new_channel': 'A',
        })
        self.assertEqual(status, 400)
        self.assertIn('两条灯道必须不同', self.element(doc, 'message').text)
        self.assertEqual(self.sql('SELECT COUNT(*) FROM dial_rounds'), [(0,)])

    def test_finish_blocked_by_owed_and_undelivered_original(self):
        self.assertEqual(self.tune('A', '95')[0], 200)
        rid, page = self.open_round()
        # 采了第 1 拨但尚未投送：结练被端口未送原件拦住。
        with self.port() as dial:
            dial.capture(10)
        status, blocked = self.submit_form(page, 'dial-finish-form')
        self.assertEqual(status, 409)
        self.assertIn('尚未投送', self.element(blocked, 'message').text)
        self.assertEqual(self.round_state(blocked)['data-finished'], '0')

        # 投送但分界未核清 -> 仍欠执，结练继续被拦。
        self.assertEqual(self.post_event(1, 10)[0], 200)
        page = self.get('/dial', round=rid)
        status, blocked = self.submit_form(page, 'dial-finish-form')
        self.assertEqual(status, 409)
        self.assertIn('欠执', self.element(blocked, 'message').text)

        # 申请并核清 mark 分界（through=1）后该拨办理，结练成功。
        with self.port() as dial:
            dial.drop_next_reply()
        status, switched = self.switch_form(rid, kind='mark')
        self.assertEqual(status, 200)
        self.assertEqual(self.round_state(switched)['data-switch-state'], 'requested')
        page = self.get('/dial', round=rid)  # 刷新续核
        self.assertEqual(self.round_state(page)['data-switch-state'], 'verified')
        row1 = self.event_row(page, 'turn-1')
        self.assertEqual(row1.attrib['data-state'], 'executed')
        self.assertEqual(row1.attrib['data-level-after'], '100')
        status, finished = self.submit_form(page, 'dial-finish-form')
        self.assertEqual(status, 200)
        self.assertEqual(self.round_state(finished)['data-finished'], '1')

    def test_round_and_ledger_survive_server_reopen(self):
        self.assertEqual(self.tune('A', '95')[0], 200)
        rid, _ = self.open_round()
        with self.port() as dial:
            dial.capture(10)
        self.post_event(1, 10)
        with self.port() as dial:
            dial.drop_next_reply()
        self.switch_form(rid, kind='mark')
        self.get('/dial', round=rid)  # 续核落账

        # 重开服务（同一台面库、同一端口库）：轮次与台账仍可按轮号查回。
        self.stop_server()
        from desk.application import initialize_example
        initialize_example(self.database)
        self.start_server()
        page = self.get('/dial', round=rid)
        state = self.round_state(page)
        self.assertEqual(state['data-finished'], '0')
        self.assertEqual(state['data-boundary'], '1')
        row1 = self.event_row(page, 'turn-1')
        self.assertEqual(row1.attrib['data-channel'], 'A')
        self.assertEqual(row1.attrib['data-level-after'], '100')
        with self.port() as dial:
            receipt = dial.receipt(f'switch-r{rid}')
        self.assertEqual(receipt['through'], 1)

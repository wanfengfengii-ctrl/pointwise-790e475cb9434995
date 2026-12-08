"""拨轮练习的工作台业务：开轮、投件归属、逐笔截幅、换接分界与结练。

拨轮端口库（dial_fixture）只记录采集序号、增减和控制原执；台面库
（classroom.sqlite3）保存轮次、投件账本和实办次序。两边各自提交。

关键规则：
* 一轮只用一台台面、一只独立拨轮（dial-1）和两条已标定灯道，全程只换接一次。
* 每拨按采集时的接线归属：换接控制原执里的 ``through`` 是分界，
  ``seq <= through`` 归开轮时的旧灯，其后归换接目标新灯。
* 每灯按自身实拨顺序逐笔办理，亮度逐笔截到该灯标定范围。
* 同灯前拨未到或未办时，不先记同灯后拨；新灯没有前拨时可先办。
* 同号同内容复领原执；同号异内容返回 409。
"""
from dataclasses import dataclass
from fractions import Fraction
import json
import re
import sqlite3
from typing import Mapping

from dial_fixture import DialConflict, LinkUnavailable, LostReply, open_dial
from desk.base_levels import read_base_levels, set_base_level
from desk.store import BadInput, Conflict, NotFound, name
from patch.calibration import Calibration, encode_level
from patch.channels import Channel, get_desk_map


DIAL_ID = 'dial-1'

ROUND_OPEN = 'open'
ROUND_FINISHED = 'finished'

SW_NONE = 'none'
SW_REQUESTED = 'requested'   # 换接号已登记，分界原执尚未核回（失答/断联）
SW_VERIFIED = 'verified'     # 已凭原换接号核回控制原执，分界已落账
SW_SETTLED = 'settled'      # 换接已办妥

EVENT_RECEIVED = 'received'
EVENT_EXECUTED = 'executed'

_DELTA_RE = re.compile(r'^[+-]?[0-9]+$')


def init_dial_schema(connection):
    connection.execute('''
        CREATE TABLE IF NOT EXISTS dial_rounds (
            round_id INTEGER PRIMARY KEY,
            desk_id TEXT NOT NULL REFERENCES desk_maps(desk_id),
            dial_id TEXT NOT NULL,
            seq_floor INTEGER NOT NULL DEFAULT 0,
            old_channel TEXT NOT NULL,
            new_channel TEXT NOT NULL,
            old_role TEXT NOT NULL,
            new_role TEXT NOT NULL,
            old_cal TEXT NOT NULL,
            new_cal TEXT NOT NULL,
            start_levels TEXT NOT NULL,
            switch_op TEXT UNIQUE,
            switch_kind TEXT,
            switch_state TEXT NOT NULL DEFAULT 'none',
            boundary_seq INTEGER,
            boundary_paused INTEGER,
            resume_op TEXT,
            resume_state TEXT,
            finish_op TEXT,
            finish_state TEXT NOT NULL DEFAULT 'open',
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            finished_at TEXT
        )
    ''')
    connection.execute('''
        CREATE TABLE IF NOT EXISTS dial_events (
            event_id INTEGER PRIMARY KEY,
            round_id INTEGER NOT NULL REFERENCES dial_rounds(round_id),
            dial_id TEXT NOT NULL,
            event TEXT NOT NULL,
            seq INTEGER NOT NULL CHECK (seq >= 1),
            delta TEXT NOT NULL,
            channel TEXT,
            state TEXT NOT NULL DEFAULT 'received',
            exec_order INTEGER,
            level_before TEXT,
            level_after TEXT,
            reason TEXT,
            delivered_at TEXT NOT NULL DEFAULT (datetime('now')),
            UNIQUE (round_id, event)
        )
    ''')
    connection.execute('''
        CREATE INDEX IF NOT EXISTS dial_events_round_seq
        ON dial_events (round_id, seq)
    ''')


@dataclass(frozen=True)
class DialRound:
    round_id: int
    desk_id: str
    dial_id: str
    seq_floor: int
    old_channel: str
    new_channel: str
    old_role: str
    new_role: str
    old_cal: Calibration
    new_cal: Calibration
    start_levels: Mapping[str, Fraction]
    switch_op: str | None
    switch_kind: str | None
    switch_state: str
    boundary_seq: int | None
    boundary_paused: bool | None
    resume_op: str | None
    resume_state: str | None
    finish_op: str | None
    finish_state: str
    finished_at: str | None

    @property
    def finished(self):
        return self.finish_state == ROUND_FINISHED

    def cal_for(self, channel):
        return self.old_cal if channel == self.old_channel else self.new_cal

    def role_for(self, channel):
        return self.old_role if channel == self.old_channel else self.new_role


@dataclass(frozen=True)
class DialEventRecord:
    event_id: int
    round_id: int
    dial_id: str
    event: str
    seq: int
    delta: int
    channel: str | None
    state: str
    exec_order: int | None
    level_before: Fraction | None
    level_after: Fraction | None
    reason: str | None


@dataclass(frozen=True)
class SwitchOutcome:
    round: DialRound
    status: str          # verified | lost | offline | settled | idle
    message: str
    receipt: dict | None = None


@dataclass(frozen=True)
class EventIngest:
    round: DialRound
    event: DialEventRecord
    replayed: bool
    executed_now: tuple[DialEventRecord, ...]


def _round_from_row(row):
    return DialRound(
        round_id=row['round_id'],
        desk_id=row['desk_id'],
        dial_id=row['dial_id'],
        seq_floor=row['seq_floor'],
        old_channel=row['old_channel'],
        new_channel=row['new_channel'],
        old_role=row['old_role'],
        new_role=row['new_role'],
        old_cal=Calibration(**json.loads(row['old_cal'])),
        new_cal=Calibration(**json.loads(row['new_cal'])),
        start_levels={k: Fraction(v) for k, v in json.loads(row['start_levels']).items()},
        switch_op=row['switch_op'],
        switch_kind=row['switch_kind'],
        switch_state=row['switch_state'],
        boundary_seq=row['boundary_seq'],
        boundary_paused=(None if row['boundary_paused'] is None else bool(row['boundary_paused'])),
        resume_op=row['resume_op'],
        resume_state=row['resume_state'],
        finish_op=row['finish_op'],
        finish_state=row['finish_state'],
        finished_at=row['finished_at'],
    )


def _event_from_row(row):
    return DialEventRecord(
        event_id=row['event_id'],
        round_id=row['round_id'],
        dial_id=row['dial_id'],
        event=row['event'],
        seq=row['seq'],
        delta=int(row['delta']),
        channel=row['channel'],
        state=row['state'],
        exec_order=row['exec_order'],
        level_before=(None if row['level_before'] is None else Fraction(row['level_before'])),
        level_after=(None if row['level_after'] is None else Fraction(row['level_after'])),
        reason=row['reason'],
    )


def get_round(connection, round_id):
    row = connection.execute('SELECT * FROM dial_rounds WHERE round_id = ?', (round_id,)).fetchone()
    if row is None:
        raise NotFound(f'找不到拨轮轮次 {round_id}')
    return _round_from_row(row)


def get_latest_round_by_dial(connection, dial_id):
    row = connection.execute(
        'SELECT * FROM dial_rounds WHERE dial_id = ? ORDER BY round_id DESC LIMIT 1',
        (dial_id,),
    ).fetchone()
    return _round_from_row(row) if row is not None else None


def list_rounds(connection, desk_id=None, limit=100):
    if desk_id:
        rows = connection.execute(
            'SELECT * FROM dial_rounds WHERE desk_id = ? ORDER BY round_id DESC LIMIT ?',
            (desk_id, limit),
        ).fetchall()
    else:
        rows = connection.execute(
            'SELECT * FROM dial_rounds ORDER BY round_id DESC LIMIT ?', (limit,),
        ).fetchall()
    return tuple(_round_from_row(row) for row in rows)


def get_active_round_by_dial(connection, dial_id):
    row = connection.execute(
        "SELECT * FROM dial_rounds WHERE dial_id = ? AND finish_state = 'open' "
        'ORDER BY round_id DESC LIMIT 1',
        (dial_id,),
    ).fetchone()
    return _round_from_row(row) if row is not None else None


def get_active_round_for_desk(connection, desk_id):
    row = connection.execute(
        "SELECT * FROM dial_rounds WHERE desk_id = ? AND finish_state = 'open' "
        'ORDER BY round_id DESC LIMIT 1',
        (desk_id,),
    ).fetchone()
    return _round_from_row(row) if row is not None else None


def list_events(connection, round_id):
    rows = connection.execute(
        'SELECT * FROM dial_events WHERE round_id = ? ORDER BY seq, event_id', (round_id,),
    ).fetchall()
    return tuple(_event_from_row(row) for row in rows)


def get_event(connection, round_id, event):
    row = connection.execute(
        'SELECT * FROM dial_events WHERE round_id = ? AND event = ?', (round_id, event),
    ).fetchone()
    return _event_from_row(row) if row is not None else None


def parse_delta(raw):
    if not isinstance(raw, str):
        raise BadInput('增减量须为有符号整数')
    text = raw.strip()
    if not _DELTA_RE.fullmatch(text):
        raise BadInput('增减量须为有符号整数')
    return int(text)


def read_port_status():
    """ best-effort 读取端口状态；断联或端口库未就绪时返回 None。"""
    try:
        with open_dial() as dial:
            return dial.observe()
    except Exception:
        return None


def _port_through():
    status = read_port_status()
    return status['through'] if status is not None else 0


def start_round(connection, desk_id, old_channel, new_channel, dial_id=DIAL_ID):
    desk_id = name(desk_id, '台面号')
    dial_id = name(dial_id, '拨轮号')
    old_code = name(old_channel, '开轮接线灯道')
    new_code = name(new_channel, '换接目标灯道')
    desk = get_desk_map(connection, desk_id)
    if desk is None:
        raise BadInput(f'台面 {desk_id} 尚未标定，不能开拨轮练习')
    old = desk.by_code.get(old_code)
    new = desk.by_code.get(new_code)
    if old is None:
        raise BadInput(f'台面 {desk_id} 没有已标定灯道 {old_code}')
    if new is None:
        raise BadInput(f'台面 {desk_id} 没有已标定灯道 {new_code}')
    if old_code == new_code:
        raise BadInput('一轮的两条灯道必须不同：一条为开轮接线旧灯，一条为换接新灯')
    if get_active_round_by_dial(connection, dial_id) is not None:
        raise Conflict(f'拨轮 {dial_id} 已有进行中的轮次，请办齐欠执并停拨结练后再开新一轮')
    start_levels = read_base_levels(connection, desk_id)
    seq_floor = _port_through()
    cursor = connection.execute('''
        INSERT INTO dial_rounds (
            desk_id, dial_id, seq_floor, old_channel, new_channel, old_role, new_role,
            old_cal, new_cal, start_levels
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    ''', (
        desk_id, dial_id, seq_floor, old_code, new_code, old.role, new.role,
        json.dumps({
            'low': encode_level(old.calibration.low),
            'high': encode_level(old.calibration.high),
            'baseline': encode_level(old.calibration.baseline),
        }, ensure_ascii=False),
        json.dumps({
            'low': encode_level(new.calibration.low),
            'high': encode_level(new.calibration.high),
            'baseline': encode_level(new.calibration.baseline),
        }, ensure_ascii=False),
        json.dumps({code: encode_level(level) for code, level in start_levels.items()},
                   ensure_ascii=False),
    ))
    return get_round(connection, cursor.lastrowid)


def assert_base_channel_unlocked(connection, desk_id, channel_code):
    """普通底灯入口在轮内改写两条练习灯道时返回 409。"""
    row = connection.execute(
        "SELECT round_id FROM dial_rounds WHERE desk_id = ? AND finish_state = 'open' "
        'AND (old_channel = ? OR new_channel = ?) ORDER BY round_id DESC LIMIT 1',
        (desk_id, channel_code, channel_code),
    ).fetchone()
    if row is not None:
        raise Conflict(
            f'拨轮练习轮 {row["round_id"]} 进行中：灯道 {channel_code} 由独立拨轮逐笔办理，'
            '普通底灯改写已锁定；请在拨轮页办齐欠执并停拨结练'
        )


def assert_desk_calibration_unlocked(connection, desk_id, desk_type, channels):
    """轮内更改该台面两条灯道的标定返回 409；相同内容保存与其他台面不受影响。"""
    desk_id = name(desk_id, '台面号')
    desk_type = name(desk_type, '台面类型')
    row = connection.execute(
        "SELECT round_id FROM dial_rounds WHERE desk_id = ? AND finish_state = 'open' "
        'ORDER BY round_id DESC LIMIT 1',
        (desk_id,),
    ).fetchone()
    if row is None:
        return
    current = get_desk_map(connection, desk_id)
    if current is None:
        return
    submitted = tuple(sorted(channels, key=lambda channel: channel.code))
    if (current.desk_type, current.channels) != (desk_type, submitted):
        raise Conflict(
            f'拨轮练习轮 {row["round_id"]} 进行中：台面 {desk_id} 的练习灯道标定已锁定，'
            '不能更改其标定；其他台面与整谱练习照常'
        )


def _clamp(level, calibration):
    if level < calibration.low:
        return calibration.low
    if level > calibration.high:
        return calibration.high
    return level


def _execute_event(connection, round_, event):
    calibration = round_.cal_for(event.channel)
    current_levels = read_base_levels(connection, round_.desk_id)
    current = current_levels[event.channel]
    target = _clamp(current + event.delta, calibration)
    set_base_level(
        connection, round_.desk_id, event.channel, encode_level(target),
    )
    next_order = connection.execute(
        'SELECT COALESCE(MAX(exec_order), 0) + 1 FROM dial_events WHERE round_id = ?',
        (round_.round_id,),
    ).fetchone()[0]
    connection.execute('''
        UPDATE dial_events
        SET state = ?, exec_order = ?, level_before = ?, level_after = ?, reason = NULL
        WHERE event_id = ?
    ''', (
        EVENT_EXECUTED, next_order, encode_level(current), encode_level(target), event.event_id,
    ))
    return get_event(connection, round_.round_id, event.event)


def settle_round(connection, round_id):
    """按灯、按采集顺序办理所有已满足前拨条件的投件，返回本次新实办的记录。"""
    round_ = get_round(connection, round_id)
    executed_now = []
    if round_.boundary_seq is not None:
        connection.execute('''
            UPDATE dial_events
            SET channel = CASE WHEN seq <= ? THEN ? ELSE ? END
            WHERE round_id = ? AND channel IS NULL
        ''', (round_.boundary_seq, round_.old_channel, round_.new_channel, round_id))

    while True:
        events = list_events(connection, round_id)
        by_seq = {event.seq: event for event in events}
        progressed = False
        ranges = []
        ranges.append((
            round_.old_channel, round_.seq_floor + 1, round_.boundary_seq,
        ))
        if round_.boundary_seq is not None:
            ranges.append((round_.new_channel, round_.boundary_seq + 1, None))

        for channel_code, range_start, range_end in ranges:
            lamp_events = sorted(
                (event for event in events if event.channel == channel_code),
                key=lambda event: event.seq,
            )
            for event in lamp_events:
                if event.state == EVENT_EXECUTED:
                    continue
                if range_end is not None and event.seq > range_end:
                    continue
                missing_seq = None
                for earlier in range(range_start, event.seq):
                    prior = by_seq.get(earlier)
                    if prior is None or prior.state != EVENT_EXECUTED:
                        missing_seq = earlier
                        break
                if missing_seq is not None:
                    prior = by_seq.get(missing_seq)
                    if prior is None:
                        reason = f'欠前拨 turn-{missing_seq} 未送到，同灯后拨暂不办理'
                    else:
                        reason = f'前拨 turn-{missing_seq} 尚未实办，同灯后拨暂不办理'
                    if event.reason != reason:
                        connection.execute(
                            'UPDATE dial_events SET reason = ? WHERE event_id = ?',
                            (reason, event.event_id),
                        )
                    continue
                updated = _execute_event(connection, round_, event)
                executed_now.append(updated)
                progressed = True
                break
            if progressed:
                break
        if not progressed:
            break
    return tuple(executed_now)


def receive_event(connection, fields):
    dial_id = name(fields.get('dial'), '拨轮号')
    event_name = name(fields.get('event'), '拨动原号')
    seq_raw = name(fields.get('seq'), '采集序号')
    if not seq_raw.isascii() or not seq_raw.isdecimal():
        raise BadInput('采集序号须为正整数')
    seq = int(seq_raw)
    if seq < 1:
        raise BadInput('采集序号须为正整数')
    delta = parse_delta(fields.get('delta'))

    round_ = get_active_round_by_dial(connection, dial_id)
    if round_ is None:
        # 轮次已结练后重投：已知拨号仍按“同号同内容复领原执/异内容 409”处理；
        # 全新拨件不再进入已结练的轮次。
        latest = get_latest_round_by_dial(connection, dial_id)
        if latest is None:
            raise NotFound(f'拨轮 {dial_id} 尚未开轮，请先在普通底灯页开拨轮练习')
        if get_event(connection, latest.round_id, event_name) is None:
            raise Conflict(f'拨轮 {dial_id} 最近轮次 {latest.round_id} 已停拨结练，不再接收新拨件')
        round_ = latest

    existing = get_event(connection, round_.round_id, event_name)
    replayed = False
    if existing is not None:
        if existing.seq != seq or existing.delta != delta or existing.dial_id != dial_id:
            raise Conflict(
                f'拨动原号 {event_name} 已按不同内容登记（原 seq={existing.seq}、'
                f'delta={existing.delta:+d}）；同号异内容返回 409，原记录保留'
            )
        replayed = True
    else:
        try:
            connection.execute('''
                INSERT INTO dial_events (round_id, dial_id, event, seq, delta)
                VALUES (?, ?, ?, ?, ?)
            ''', (round_.round_id, dial_id, event_name, seq, str(delta)))
        except sqlite3.IntegrityError as error:
            raise Conflict(f'拨动原号 {event_name} 重复登记') from error

    executed_now = settle_round(connection, round_.round_id)
    current = get_event(connection, round_.round_id, event_name)
    return EventIngest(
        round=get_round(connection, round_.round_id),
        event=current,
        replayed=replayed,
        executed_now=executed_now,
    )


def _apply_receipt(connection, round_, receipt):
    through = int(receipt['through'])
    paused = bool(receipt['paused'])
    connection.execute('''
        UPDATE dial_rounds
        SET switch_state = ?, boundary_seq = ?, boundary_paused = ?
        WHERE round_id = ?
    ''', (SW_VERIFIED, through, int(paused), round_.round_id))
    settle_round(connection, round_.round_id)
    return get_round(connection, round_.round_id)


def _boundary_message(round_):
    return (
        f'换接分界已核清：采集序号不超过 {round_.boundary_seq} 的拨件归旧灯 '
        f'{round_.old_channel}，其后归新灯 {round_.new_channel}。'
    )


def sync_round_view(connection, round_id):
    """页面查看时凭原换接号只读续核一次；绝不另开换接。"""
    round_ = get_round(connection, round_id)
    if round_.switch_op is not None and round_.switch_state == SW_REQUESTED:
        try:
            with open_dial() as dial:
                receipt = dial.receipt(round_.switch_op)
        except Exception:
            receipt = None
        if receipt is not None:
            round_ = _apply_receipt(connection, round_, receipt)
    settle_round(connection, round_id)
    return get_round(connection, round_id)


def apply_switch(connection, round_id, kind):
    round_ = get_round(connection, round_id)
    if round_.finished:
        raise Conflict(f'轮次 {round_id} 已停拨结练，不能再换接')
    if round_.switch_op is not None:
        raise Conflict(
            f'轮次 {round_id} 已凭换接号 {round_.switch_op} 申请过换接；'
            '请用原换接号续核，旧表单不能再次换接'
        )
    if kind not in ('mark', 'pause'):
        raise BadInput('换接控制动作须为 mark（标记分界）或 pause（暂停采集）')
    operation = f'switch-r{round_id}'
    connection.execute('''
        UPDATE dial_rounds SET switch_op = ?, switch_kind = ?, switch_state = ?
        WHERE round_id = ?
    ''', (operation, kind, SW_REQUESTED, round_id))

    try:
        with open_dial() as dial:
            receipt = dial.command(operation, kind)
    except LostReply:
        return SwitchOutcome(
            get_round(connection, round_id), 'lost',
            f'换接号 {operation} 的控制已在拨轮端办妥，但确认回包丢失；'
            '分界暂记“待核”，可凭原换接号续核，刷新或重开都不会另开换接。',
        )
    except LinkUnavailable:
        return SwitchOutcome(
            get_round(connection, round_id), 'offline',
            f'拨轮控制联络断开，换接申请已用原换接号 {operation} 登记；'
            '恢复联络后凭该号续核，不会另开换接。',
        )
    except DialConflict as error:
        raise Conflict(f'拨轮控制原执冲突：{error}') from error

    updated = _apply_receipt(connection, round_, receipt)
    return SwitchOutcome(updated, 'verified', _boundary_message(updated), receipt)


def recheck_switch(connection, round_id):
    round_ = get_round(connection, round_id)
    if round_.finished:
        raise Conflict(f'轮次 {round_id} 已停拨结练，不能再换接')
    if not round_.switch_op:
        raise Conflict(f'轮次 {round_id} 尚未申请换接')
    operation = round_.switch_op
    kind = round_.switch_kind or 'mark'
    try:
        with open_dial() as dial:
            try:
                receipt = dial.receipt(operation)
            except LinkUnavailable:
                return SwitchOutcome(
                    round_, 'offline',
                    f'拨轮控制联络仍断开，原换接号 {operation} 的原执暂不可查；恢复后再续核。',
                )
            if receipt is None:
                try:
                    receipt = dial.command(operation, kind)
                except LostReply:
                    return SwitchOutcome(
                        get_round(connection, round_id), 'lost',
                        f'换接号 {operation} 的控制已办妥但回包丢失；请再次续核或刷新页面查回原执。',
                    )
                except LinkUnavailable:
                    return SwitchOutcome(
                        get_round(connection, round_id), 'offline',
                        f'拨轮控制联络断开，原换接号 {operation} 的申请保留；恢复后再续核。',
                    )
                except DialConflict as error:
                    raise Conflict(f'拨轮控制原执冲突：{error}') from error
    except DialConflict as error:
        raise Conflict(f'拨轮控制原执冲突：{error}') from error

    updated = _apply_receipt(connection, round_, receipt)
    return SwitchOutcome(updated, 'verified', f'凭原换接号 {operation} 查回原执。{_boundary_message(updated)}', receipt)


def complete_switch(connection, round_id):
    round_ = get_round(connection, round_id)
    if round_.finished:
        return SwitchOutcome(round_, 'settled', f'轮次 {round_id} 已结练，换接早已办妥。')
    if round_.switch_state == SW_SETTLED:
        return SwitchOutcome(round_, 'settled', f'换接号 {round_.switch_op} 的换接已办妥。')
    if round_.switch_state != SW_VERIFIED:
        raise Conflict('换接分界尚未核清（待核），请先凭原换接号续核分界')

    if round_.switch_kind == 'pause' and round_.boundary_paused:
        operation = f'resume-r{round_id}'
        connection.execute('UPDATE dial_rounds SET resume_op = ? WHERE round_id = ?',
                           (operation, round_id))
        try:
            with open_dial() as dial:
                receipt = dial.command(operation, 'resume')
        except LostReply:
            return SwitchOutcome(
                get_round(connection, round_id), 'lost',
                f'恢复采集控制 {operation} 已办妥但回包丢失；刷新页面可查回原执，换接号不变。',
            )
        except LinkUnavailable:
            return SwitchOutcome(
                get_round(connection, round_id), 'offline',
                '拨轮控制联络断开，新灯采集尚未恢复；联络恢复且欠执补齐后可再点“办妥换接”。',
            )
        except DialConflict as error:
            raise Conflict(f'拨轮控制原执冲突：{error}') from error
        connection.execute(
            "UPDATE dial_rounds SET resume_state = 'done' WHERE round_id = ?", (round_id,),
        )
        message = f'已凭恢复控制 {operation} 恢复采集（原执 through={receipt["through"]}），换接办妥。'
    else:
        message = f'分界 {round_.boundary_seq} 已核清，拨轮未停采，新灯 {round_.new_channel} 可拨；换接办妥。'

    connection.execute(
        "UPDATE dial_rounds SET switch_state = ? WHERE round_id = ?",
        (SW_SETTLED, round_id),
    )
    return SwitchOutcome(get_round(connection, round_id), 'settled', message)


def finish_round(connection, round_id):
    round_ = get_round(connection, round_id)
    if round_.finished:
        return SwitchOutcome(round_, 'finished', f'轮次 {round_id} 已停拨结练。')
    events = list_events(connection, round_id)
    owed = [event for event in events if event.state != EVENT_EXECUTED]
    if owed:
        first = owed[0]
        detail = first.reason or '投件尚未实办'
        raise Conflict(
            f'轮次 {round_id} 尚有 {len(owed)} 笔欠执未办齐（例如 {first.event}：{detail}）；'
            '停拨前的欠执办齐后才能结练'
        )
    port = read_port_status()
    if port is not None:
        known_seqs = {event.seq for event in events}
        undelivered = [seq for seq in range(1, int(port['through']) + 1) if seq not in known_seqs]
        if undelivered:
            raise Conflict(
                f'拨轮端口已采到第 {port["through"]} 拨，但第 turn-{undelivered[0]} 等原件'
                '尚未投送到工作台；补送并办齐欠执后才能停拨结练'
            )

    connection.execute(
        "UPDATE dial_rounds SET finish_state = 'finished', finished_at = datetime('now') "
        'WHERE round_id = ?',
        (round_id,),
    )
    operation = f'finish-r{round_id}'
    note = ''
    try:
        with open_dial() as dial:
            dial.command(operation, 'pause')
        note = '拨轮端口已暂停采集。'
    except LostReply:
        note = '停拨控制已在端口办妥（确认回包丢失，不影响结练）。'
    except LinkUnavailable:
        note = '控制联络未达，工作台轮次已结练；端口状态可在恢复后核查。'
    except DialConflict as error:
        note = f'端口停拨控制未受理（{error}），工作台轮次已结练。'
    connection.execute('UPDATE dial_rounds SET finish_op = ? WHERE round_id = ?',
                       (operation, round_id))
    return SwitchOutcome(
        get_round(connection, round_id), 'finished',
        f'轮次 {round_id} 已停拨结练，普通底灯两灯的普通入口锁定已解除。{note}',
    )

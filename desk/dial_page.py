"""普通底灯页内的拨轮练习界面与表单处理。"""
from urllib.parse import urlencode

from desk.base_levels import read_base_levels
from desk.dial_practice import (
    DIAL_ID,
    EVENT_EXECUTED,
    SW_REQUESTED,
    SW_SETTLED,
    SW_VERIFIED,
    EventIngest,
    finish_round,
    get_active_round_for_desk,
    get_round,
    list_events,
    list_rounds,
    receive_event,
    recheck_switch,
    apply_switch,
    complete_switch,
    read_port_status,
    start_round,
    sync_round_view,
)
from desk.web import data_attrs, field, form, form_int, hidden, page, row, table, text
from patch.calibration import encode_level
from patch.channels import get_desk_map


def _select(key, label, options, selected):
    option_html = []
    for code, label_text in options:
        chosen = ' selected="selected"' if code == selected else ''
        option_html.append(
            f'<option value="{text(code)}"{chosen}>{text(label_text)}</option>'
        )
    return f'<label>{text(label)}<select name="{text(key)}">{"".join(option_html)}</select></label>'


def _round_lookup():
    return form('/dial', 'dial-lookup', field('round', '轮号', ''), '按轮号查回', method='get')


def _round_list(connection):
    rounds = list_rounds(connection)
    if not rounds:
        return '<p>还没有拨轮轮次。先到<a href="/base?desk=annex">普通底灯页</a>，为同一台面的两条已标定灯道开一轮。</p>'
    rows_html = []
    for item in rounds:
        state = '已结练' if item.finished else {
            'none': '已开轮',
            SW_REQUESTED: '换接待核',
            SW_VERIFIED: '分界已核清',
            SW_SETTLED: '换接已办妥',
        }.get(item.switch_state, item.switch_state)
        boundary = '' if item.boundary_seq is None else f'≤{item.boundary_seq} 归 {item.old_channel}'
        link = f'<a href="/dial?round={item.round_id}">轮 {item.round_id}</a>'
        rows_html.append(row(
            (link, item.desk_id, f'{item.old_channel}（{item.old_role}）',
             f'{item.new_channel}（{item.new_role}）',
             item.switch_op or '—', boundary or '待核', state),
            round=item.round_id, finished=int(item.finished),
        ))
    return table('拨轮轮次（按轮号查回每笔拨动）',
                 ('轮号', '台面', '开轮旧灯', '换接新灯', '原换接号', '分界', '状态'),
                 rows_html)


def render_dial_home(connection, message=''):
    body = (
        '<p>拨轮练习在普通底灯页开轮：一轮只用一台台面、一只独立拨轮 dial-1 和两条已标定灯道，'
        '全程只换接一次。投件按采集时接线归属，同灯按实拨顺序逐笔截到标定范围。</p>'
        + _round_lookup()
        + f'<section id="dial-round-list">{_round_list(connection)}</section>'
        + '<p>现场流程见 <code>DIAL.md</code>：先在 '
        '<a href="/base?desk=annex">annex 普通底灯</a> 调好旧灯确认亮度并开轮，'
        '再用 <code>dial_fixture.py turn/deliver</code> 采拨投件，从轮次页申请换接。</p>'
    )
    return page('拨轮练习', body, message)


def _channel_table(connection, round_):
    levels = read_base_levels(connection, round_.desk_id)
    rows_html = []
    for code, role, calibration in (
        (round_.old_channel, round_.old_role, round_.old_cal),
        (round_.new_channel, round_.new_role, round_.new_cal),
    ):
        current = levels.get(code, round_.start_levels.get(code, calibration.baseline))
        if code == round_.old_channel and round_.boundary_seq is not None:
            ownership = f'采集序号 ≤ {round_.boundary_seq}'
        elif code == round_.new_channel and round_.boundary_seq is not None:
            ownership = f'采集序号 &gt; {round_.boundary_seq}'
        elif round_.switch_state == SW_REQUESTED:
            ownership = '分界待核'
        else:
            ownership = '开轮接线灯' if code == round_.old_channel else '换接目标灯'
        rows_html.append(row(
            (code, role, f'{encode_level(calibration.low)}–{encode_level(calibration.high)}',
             encode_level(current), ownership),
            channel=code, role=role,
        ))
    return table('可拨灯道与确认亮度',
                 ('灯道', '角色', '标定范围', '当前确认亮度', '采集归属'), rows_html)


def _owed_table(events):
    owed = [event for event in events if event.state != EVENT_EXECUTED]
    if not owed:
        return '<p id="dial-owed-clear">欠执：0 笔，投件均已按序实办。</p>'
    rows_html = [
        row((event.event, event.seq, f'{event.delta:+d}',
             event.channel or '待核', event.reason or '待办理'),
            event=event.event, seq=event.seq, state='owed')
        for event in owed
    ]
    return (
        f'<p id="dial-owed-count">欠执：{len(owed)} 笔未实办。</p>'
        + table('欠执明细（前拨不齐时后拨不先记）',
                ('拨动号', '采集序号', '增减', '灯道', '欠执原因'), rows_html)
        + '<div id="dial-owed">' + ''.join(
            f'<p data-event="{text(event.event)}">{text(event.event)}：{text(event.reason or "待办理")}</p>'
            for event in owed
        ) + '</div>'
    )


def _event_ledger(events):
    rows_html = []
    for event in events:
        if event.state == EVENT_EXECUTED:
            status = '已实办'
            order = event.exec_order
            after = encode_level(event.level_after)
            before = encode_level(event.level_before)
        else:
            status = '欠执'
            order = ''
            after = ''
            before = ''
        rows_html.append(row(
            (event.event, event.seq, f'{event.delta:+d}', event.channel or '待核',
             '' if order is None else order, before, after, status,
             event.reason or ''),
            event=event.event, seq=event.seq, channel=event.channel or '',
            order='' if order is None else order, state=event.state,
            level_after=after,
        ))
    ledger = table(
        '每笔拨动查回（拨动号 · 灯道 · 实办次序 · 当时亮度）',
        ('拨动号', '采集序号', '增减', '灯道', '实办次序', '办前亮度',
         '当时亮度', '状态', '备注'), rows_html,
    )
    return f'<section id="dial-events-ledger">{ledger}</section>'


def _switch_block(round_):
    if round_.finished:
        return (
            f'<p id="dial-finished"{data_attrs(round=round_.round_id)}>本轮已停拨结练：'
            '停拨前欠执已办齐，普通底灯两灯入口的锁定已解除。</p>'
        )
    if round_.switch_op is None:
        options = [
            ('mark', 'mark 标记分界（保留采集状态，核清后即可先办新灯）'),
            ('pause', 'pause 暂停采集（等齐旧拨补送后再恢复新灯）'),
        ]
        controls = hidden('round', round_.round_id) + _select('kind', '换接控制动作', options, 'mark')
        return (
            '<p>一轮只换接一次。申请时会把原换接号登记为端口控制操作；'
            '失答、刷新或重开都凭该号续核，不会另开换接。</p>'
            + form('/dial/switch', 'dial-switch-form', controls, '申请换接并记录分界')
        )
    op = f'<code id="dial-switch-op" data-op="{text(round_.switch_op)}">{text(round_.switch_op)}</code>'
    if round_.switch_state == SW_REQUESTED:
        controls = hidden('round', round_.round_id) + hidden('switch_op', round_.switch_op)
        return (
            f'<p id="dial-switch-pending">换接号 {op} 已登记，换接分界<b>待核</b>'
            '（控制回包丢失或联络断开）。请恢复联络后凭原换接号续核；'
            '旧表单不能再次换接。</p>'
            + form('/dial/switch', 'dial-recheck-form', controls, '凭原换接号续核分界')
        )
    if round_.switch_state == SW_VERIFIED:
        controls = hidden('round', round_.round_id)
        resume_hint = ''
        if round_.switch_kind == 'pause' and round_.boundary_paused:
            resume_hint = '本次换接使用 pause，办妥时会以新的恢复控制号 resume-r' + str(round_.round_id) + ' 恢复采集。'
        return (
            f'<p id="dial-switch-verified">换接号 {op} 原执已核清：'
            f'分界 through={round_.boundary_seq}（paused={1 if round_.boundary_paused else 0}），'
            f'序号 ≤ {round_.boundary_seq} 归 {text(round_.old_channel)}，'
            f'其后归 {text(round_.new_channel)}。{resume_hint}</p>'
            + form('/dial/complete', 'dial-complete-form', controls, '办妥换接')
        )
    return (
        f'<p id="dial-switch-settled">换接号 {op} 已办妥'
        + (f'；恢复控制 {text(round_.resume_op)} 已受理' if round_.resume_op else '')
        + '。换接后可继续拨新灯，或办齐欠执后停拨结练。</p>'
    )


def _finish_block(round_, owed_count):
    if round_.finished:
        return ''
    controls = hidden('round', round_.round_id)
    warning = ''
    if owed_count:
        warning = (f'<p id="dial-finish-blocked">尚有 {owed_count} 笔欠执；'
                   '停拨前的欠执办齐后才能结练，现在提交会返回 409。</p>')
    return warning + form('/dial/finish', 'dial-finish-form', controls, '停拨结练')


def round_panel_html(connection, round_, message=''):
    events = list_events(connection, round_.round_id)
    owed_count = sum(1 for event in events if event.state != EVENT_EXECUTED)
    port = read_port_status()
    port_text = '端口状态不可查（联络断开或端口库未就绪）'
    if port is not None:
        port_text = (f"端口已采到第 {port['through']} 拨，"
                     f"采集{'已暂停' if port['paused'] else '进行中'}")
    markers = data_attrs(
        round=round_.round_id, desk=round_.desk_id, dial=round_.dial_id,
        old_channel=round_.old_channel, new_channel=round_.new_channel,
        switch_op=round_.switch_op or '', switch_state=round_.switch_state,
        boundary=round_.boundary_seq if round_.boundary_seq is not None else '',
        finished=int(round_.finished), owed=owed_count,
    )
    body = (
        f'<section id="dial-round-state"{markers}>'
        f'<p>轮号 <strong>{round_.round_id}</strong>，台面 {text(round_.desk_id)}，'
        f'独立拨轮 {text(round_.dial_id)}。'
        f'开轮旧灯 {text(round_.old_channel)}（{text(round_.old_role)}）→ '
        f'换接新灯 {text(round_.new_channel)}（{text(round_.new_role)}）。'
        f'<span id="dial-port-status">{text(port_text)}</span></p>'
        + _channel_table(connection, round_)
        + _switch_block(round_)
        + _finish_block(round_, owed_count)
        + _owed_table(events)
        + _event_ledger(events)
        + f'<p><a href="/base?{urlencode({"desk": round_.desk_id})}">返回普通底灯页</a> · '
        '<a href="/dial">拨轮轮次列表</a></p>'
        + '</section>'
    )
    return body, message


def render_round_page(connection, round_id, message='', *, sync=True):
    if sync:
        round_ = sync_round_view(connection, round_id)
    else:
        round_ = get_round(connection, round_id)
    body, _ = round_panel_html(connection, round_, message)
    return page(f'拨轮练习 · 轮次 {round_.round_id}', _round_lookup() + body, message)


def render_dial_panel_for_base(connection, desk_id, message=''):
    """嵌入普通底灯页的拨轮练习区：活动轮显示完整面板，否则显示开轮表单。"""
    desk = get_desk_map(connection, desk_id) if desk_id else None
    if desk is None:
        return ''
    active = get_active_round_for_desk(connection, desk_id)
    if active is not None:
        round_ = sync_round_view(connection, active.round_id)
        panel, _ = round_panel_html(connection, round_, message)
        return f'<section id="dial-practice">{panel}</section>'

    channels = [(channel.code, f'{channel.role}（{encode_level(channel.calibration.low)}–'
                              f'{encode_level(channel.calibration.high)}，基准 '
                              f'{encode_level(channel.calibration.baseline)}）')
                for channel in desk.channels]
    if len(channels) < 2:
        start = ('<p id="dial-start-unavailable">拨轮练习需要同一台面的两条已标定灯道；'
                 f'台面 {text(desk_id)} 目前只有 {len(channels)} 条灯道。</p>')
    else:
        old_options = channels
        new_options = channels
        controls = (
            hidden('desk', desk_id)
            + _select('old_channel', '开轮时拨轮所接旧灯（先办）', old_options, channels[0][0])
            + _select('new_channel', '换接目标新灯（只换接一次）', new_options, channels[1][0])
        )
        start = (
            '<p id="dial-start-hint">一轮只用一台、一只独立拨轮 dial-1 及两条已标定灯道，'
            '只换接一次。开轮前请先用上面的普通底灯表单把旧灯调到起点确认亮度'
            '（示例流程把 A 调为 95，B 沿用基准 25）。</p>'
            + form('/dial/start', 'dial-start-form', controls, '为两条灯道开拨轮轮')
        )
    recent = list_rounds(connection, desk_id=desk_id, limit=5)
    history_rows = ''.join(
        f'<li><a href="/dial?round={item.round_id}">轮 {item.round_id}</a>：'
        f'{text(item.old_channel)} → {text(item.new_channel)}，'
        f'{"已结练" if item.finished else item.switch_state}</li>'
        for item in recent
    )
    history = f'<ul id="dial-recent-rounds">{history_rows}</ul>' if history_rows else ''
    return f'<section id="dial-practice"><h2>拨轮练习</h2>{start}{history}</section>'


def render_event_result(ingest: EventIngest):
    event = ingest.event
    round_ = ingest.round
    if event.state == EVENT_EXECUTED:
        outcome = (
            f'拨件 {text(event.event)}（第 {event.seq} 采集拨，增减 {event.delta:+d}）'
            f'已按采集归属计入灯道 {text(event.channel)}，实办次序 {event.exec_order}，'
            f'确认亮度 {encode_level(event.level_before)} → {encode_level(event.level_after)}'
            '（逐笔截到标定范围）。'
        )
        state = 'executed'
        level = encode_level(event.level_after)
        order = event.exec_order
    else:
        outcome = (
            f'拨件 {text(event.event)}（第 {event.seq} 采集拨，增减 {event.delta:+d}）'
            f'已接收但尚未实办：{text(event.reason or "换接分界查清前显示待核")}。'
            '欠件期间的接收不等于实办。'
        )
        state = 'pending'
        level = ''
        order = ''
    replay = '同号同内容复领原执，未重复办理。' if ingest.replayed else ''
    chain = ''
    if ingest.executed_now:
        chain = '<p>本次补齐后连带动办：' + '；'.join(
            f'{text(item.event)}→{text(item.channel)} {encode_level(item.level_after)}'
            f'（次序 {item.exec_order}）'
            for item in ingest.executed_now
            if item.event != event.event
        ) + '。</p>'
    markers = data_attrs(
        event=event.event, round=round_.round_id, state=state,
        order='' if order is None else order, level_after=level, replayed=int(ingest.replayed),
    )
    body = (
        f'<section id="dial-event-result"{markers}><p>{outcome}</p>'
        f'<p>{text(replay)}</p>{chain}'
        f'<p><a href="/dial?round={round_.round_id}">查看轮次 {round_.round_id} 的拨轮台账</a></p>'
        '</section>'
    )
    return page('拨轮投件接收', body)


# ---- 表单提交入口（由 desk.application 路由调用）----

def submit_dial_start(connection, fields):
    round_ = start_round(
        connection,
        fields.get('desk'),
        fields.get('old_channel'),
        fields.get('new_channel'),
        DIAL_ID,
    )
    return render_round_page(
        connection, round_.round_id,
        f'已开拨轮轮次 {round_.round_id}：{round_.old_channel}（旧灯）→ '
        f'{round_.new_channel}（换接新灯），请开始采拨投件。',
        sync=False,
    )


def submit_dial_event(connection, fields):
    ingest = receive_event(connection, fields)
    return render_event_result(ingest)


def submit_dial_switch(connection, fields):
    round_id = form_int(fields, 'round', '轮号', minimum=1)
    current = get_round(connection, round_id)
    if current.switch_op is None:
        outcome = apply_switch(connection, round_id, (fields.get('kind') or 'mark').strip())
    else:
        outcome = recheck_switch(connection, round_id)
    return render_round_page(connection, round_id, outcome.message, sync=False)


def submit_dial_complete(connection, fields):
    round_id = form_int(fields, 'round', '轮号', minimum=1)
    outcome = complete_switch(connection, round_id)
    return render_round_page(connection, round_id, outcome.message, sync=False)


def submit_dial_finish(connection, fields):
    round_id = form_int(fields, 'round', '轮号', minimum=1)
    outcome = finish_round(connection, round_id)
    return render_round_page(connection, round_id, outcome.message, sync=False)

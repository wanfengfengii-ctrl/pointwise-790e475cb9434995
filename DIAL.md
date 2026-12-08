# 拨轮练习的模拟端

普通底灯、标定和整谱入口沿用 README。拨轮有自己的库，同台面库分开保存和重开。每次演练从空拨轮库开始，开轮后再拨动。拨轮只记录增减与采集先后。接线、可拨资格、灯值、欠执和结练由工作台办理。

## 投件

拨轮以表单 POST `/dial/event` 投件。`dial` 是 `dial-1`，`event` 是该拨原号，`seq` 是从 1 开始连续递增的采集序号，`delta` 是有符号整数增减量。投件与采集可分开办理。响应沿用原应用的 UTF-8 HTML。接收成功可显示已办或欠前件，欠件期间的接收不等于实办。已办同号同内容复领原执，异内容返回 409。

工作台从投件取得拨动数据。模拟端本地原件供现场拣件和补送，工作台可以查端口状态和控制原执。台面库与端口库各自提交。

## 控制端口

`dial_fixture.open_dial()` 打开 `POINTWISE_DIAL_DB` 指定的端口库，默认 `dial.sqlite3`。库先用下方命令初始化。`observe()` 返回当前 `paused` 和已采到的最大序号 `through`，尚未采集时为 0。

`command(operation, kind)` 受理有编号的 `pause`、`mark` 或 `resume`。控制动作与拨动有明确的采集先后。`pause` 停止新采集，先前原件仍可拣出投递。`mark` 只记录位置，保留当时的采集状态。`resume` 恢复采集。三种控制动作都不占拨动序号。控制原执包含 `operation`、`kind`、`through` 和 `paused`，后二者是该动作办妥时的值。相同操作号和动作复领原执，换动作抛出 `DialConflict`。`receipt(operation)` 查原执，在线且未办过时返回 `None`。

断联时控制和查执抛出 `LinkUnavailable`，拨轮若未停拨仍可在现场采集。可令下一笔新控制办妥后抛出 `LostReply`，原执可再查。端口状态和原件在重开后仍在。

## 一轮现场输入

按 README 初始化并打开工作台。初始化拨轮库后，在 annex 普通底灯把 A 调为 95，B 沿用示例基准 25，为 A 和 B 开一轮。下列命令采两拨，第二拨先投。

```sh
python3 -B dial_fixture.py init
python3 -B dial_fixture.py turn 10
python3 -B dial_fixture.py turn -10
python3 -B dial_fixture.py deliver 2
python3 -B dial_fixture.py drop-next
```

从网页申请换接。`drop-next` 让下一笔新控制办妥后丢确认。`offline` 和 `online` 可分别断开及恢复控制联络。`deliver 1` 补送先采原件。若现场暂停等齐，等新灯可拨后再采第 3 拨。若现场已核清分界并开放新灯，可在补送 1 号前采并投第 3 拨。第 3 拨用 `turn 10` 采集，再用 `deliver 3` 投件。`deliver` 默认走 8080 端口，可加 `--port`。照看网页上的确认亮度和欠执。A 的两拨原执应依次是 100、90，B 的新拨原执是 35。

## 运行清单

`.pointwise-runtime.json` 登记网页启动和就绪页。`setup` 依次准备两库，`start` 使用平台提供的环回地址和端口。`verify` 跑原业务及拨轮端口回归，失败时退出码非零。`demo` 展示正常整谱发行、实办及复盘。办理拨轮业务可从上述现场输入开始。

# 河湾社区剧场灯光练习台

制谱员把老师的换光表录入台面。老师核对精确到每拍的灯值，冻结整谱给学员。学员在相容台面逐拍确认，也可以单独核对普通底灯。排练结束或中途停下后，老师用练习号对照计划、实办和原动作。

## 开始使用

使用 Python 3.11 标准库。工程目录内运行以下命令，服务默认监听 `127.0.0.1:8080`。

```sh
python3 -B -m desk.application init --db classroom.sqlite3
python3 -B -m desk.application serve --db classroom.sqlite3
```

打开 `http://127.0.0.1:8080/`。示例源台为 `studio`，相容练习台为 `annex`，`solo` 缺少 B 灯。示例草稿为 `evening`。可随时对同一库再执行 `init`，已有台面、草稿修订、发行、练习和实办会保留。

1. 在标定页核灯道。每个灯道的 JSON 字段为 `channel`、`role`、`low`、`high`、`baseline`。台面类型为表单的 `kind`。保存相同的标定内容会保留版本。
2. 在校样页打开草稿。草稿号可以自选，新草稿从修订 0 开始。`base` 是覆盖该台每条灯道的 JSON 对象。`actions` 是带 `id`、`beat`、`channel`、`kind` 的 JSON 数组。`set` 需要 `target`，`fade` 需要 `target` 和正整数 `duration`，`release` 仅需公共字段。拍号从零起。灯值在 0 至 100 内且符合该灯范围，可以输入整数、十进制或分数，例如 `"1/3"`。
3. 保存草稿取得新校样。系统先计算旧渐变当拍已经达到的值，再执行该灯当拍动作。在拍 t 开始、持续 d 拍的渐变，于 t 保持起始值，于 t+d 到达目标。转为定值、交还或更换渐变会结束原轨迹。校样直到末个动作或仍生效的末个渐变结束。每灯的值沿用最近决定它的动作出处，初始固定基础允许无出处。
4. 从校样页核认发行。发行检查所见校样是否仍对应当前草稿与当前标定。空动作表可保存和继续编辑，无可办拍。发行号可以查回完整固定校样、动作、标定和固定基础。
5. 在领谱页选练习台和发行号。台面类型、所需灯道号、角色和标定区间须相符。台面基准和普通底灯不参与相容比较。领到新的练习号后从拍 0 办理，每次确认写入一拍的实际值和出处。所见拍过期时页面返回当前进度与最近一次实办。
6. 普通底灯页用台面、灯道、亮度调灯。首次使用标定基准，之后若最近的已调值仍适用于当前角色及范围，就显示该值。普通调灯独立保存。整谱内交还显示本发行固定基础。
7. 复盘页输入练习号。每拍列出计划值、实办值、差异和各自出处。欠拍仍可看计划，实办列为空。出处链接指向当时发行里的原动作。改稿和重开服务后，旧发行和练习号仍可直接查询。
8. 普通底灯页内嵌拨轮练习。一轮只用一台台面、一只独立拨轮 `dial-1`（端口库按 `DIAL.md` 经 `POINTWISE_DIAL_DB` 指定，默认 `dial.sqlite3`）和两条已标定灯道，只换接一次。先在普通底灯表单把开轮旧灯调到起点确认亮度（示例把 annex 的 A 调为 95，B 沿用基准 25），再在底灯页 `dial-start-form` 选旧灯 A 与换接新灯 B 开轮。拨轮按 `DIAL.md` 向 `POST /dial/event` 投件，可迟送、重投；工作台按换接控制原执的 `through` 定分界（`seq <= through` 归旧灯，其后归新灯），每灯按自身实拨顺序逐笔把亮度截到标定范围，同灯前拨未齐不记后拨，新灯无前拨可先办。换接从轮次页 `dial-switch-form` 申请（`kind=mark` 只记分界不停采，或 `kind=pause` 暂停等齐）；失答、断联、刷新或重开都凭原换接号 `switch-r<轮号>` 续核（`dial-recheck-form`），不另开换接，已结练轮次的旧表单再提交返回 409。分界核清后可 `dial-complete-form` 办妥换接（pause 路径以 `resume-r<轮号>` 恢复采集）；全部投件实办且端口原件投齐后，`dial-finish-form` 才能停拨结练，否则 409 并列出欠执。轮次页 `GET /dial?round=<轮号>` 与底灯页拨轮区显示可拨灯道、标定范围、确认亮度、欠执，以及每笔的拨动号、灯道、实办次序、办前/当时亮度。轮内普通底灯表单改写这两灯、或 `/setup` 更改该台面标定均返回 409；其他台面、第三灯道和整谱练习照常。同号同内容复领原执，同号异内容返回 409。

## HTTP 表单

提交用 `application/x-www-form-urlencoded`，响应为 UTF-8 HTML。校样、推进表单中所见字段由页面产生。

| 入口 | 方法 | 字段 |
| --- | --- | --- |
| `/setup` | GET / POST | `desk`，提交另带 `kind`、`channels` |
| `/preview` | GET / POST | `draft`，提交另带 `desk`、`revision`、`base`、`actions` |
| `/publish` | POST | `draft`、`seen` |
| `/release` | GET | `release` |
| `/load` | GET / POST | 提交带 `desk`、`release` |
| `/run` | GET | `run` |
| `/perform` | POST | `run`、`beat` |
| `/base` | GET / POST | `desk`，提交另带 `channel`、`level` |
| `/dial` | GET | `round`（轮号查回；不带则列轮次） |
| `/dial/start` | POST | `desk`、`old_channel`、`new_channel`（另接受 `dial`，默认 `dial-1`） |
| `/dial/event` | POST | `dial`、`event`、`seq`、`delta`（拨轮投件，见 `DIAL.md`） |
| `/dial/switch` | POST | `round`；首次另带 `kind=mark|pause`，已有换接号时同入口即凭原号续核 |
| `/dial/complete` | POST | `round`（办妥换接；pause 路径恢复采集） |
| `/dial/finish` | POST | `round`（欠执办齐后停拨结练） |
| `/history` | GET | `run` |

有效操作返回 200。无效输入返回 400，查不到的发行、练习或轮次返回 404，失效的所见、不可发行的校样、不相容的领谱、失效拍、轮内锁定改写/改标定、同号异内容投件、未齐欠执结练和对已结练轮次再换接返回 409，拒绝保留原业务状态。SQLite 库可在服务停止后用于同一应用重开。示例只模拟教室办灯和逐拍确认。

拨轮端口库与台面库分开提交：`dial_fixture.py init` 初始化端口库，`turn` 采集、`deliver <seq>` 投件、`pause/mark/resume` 控制由工作台在换接流程中经 `dial_fixture.open_dial()` 受理；现场也可用 `offline`/`online`/`drop-next` 制造断联与失答。完整现场输入见 `DIAL.md`。

## 回归及演示

```sh
python3 -B check_project.py
python3 -B -m desk.application demo
```

回归用隔离测试库和本机 HTTP 表单执行。演示先发行示例、在相容台办理整谱并调普通底灯，再重开库读实办和出处。示例 A 的固定基础为 5，从 5 经四拍向 85 变化，拍 2 为 45，拍 3 交还到 5。普通底灯调到 60 后继续保持 60。

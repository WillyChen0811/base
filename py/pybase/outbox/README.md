# pybase.outbox

脱敏审核：一份会话两边——云端的 **Claude**（claude CLI，只读给的代码目录）和本地的 **omlx**（本地代理，只读用户给的范围）。
用户每条话选好发给哪边，回复可以改了再转给另一边；发给 Claude 的每一条先过闸门。终端发起的会话可以把用户看过的话转回给发起方。
零第三方依赖；目录、代理命令、敏感串来源、Claude 能读的目录和附加提示词全由调用方给。

```python
from pybase.outbox import ClaudeAgent, Gate, OmlxAgent, Outbox, names_source, write_config

box = Outbox("<数据目录>",
             omlx=OmlxAgent(["<本地代理可执行文件>"], timeout=3600),
             claude=ClaudeAgent(["<claude 可执行文件>"], cwd="<工作目录>", add_dirs=["<另外能读的目录>"]),
             gate=Gate([names_source("<资料目录>", generic={"报告"}, code_patterns=[r"\d{6}[A-Z]\d{4}"])]),
             claude_prompt="<给 Claude 的附加提示词>", id_prefix="conv-", config_path="<配置文件>")
box.recover()                                    # 服务启动时：跑它的进程没了还标着在跑的轮标成出错
c = box.create("omlx", "要问的话", scope=["/abs/dir", "/abs/file.txt"])   # 新建并发给 omlx（也可以从 "claude" 开始）
box.get(c["id"])                                 # 轮询：rounds[-1].status 是 running 就过一会儿再看；steps 是每一步
box.send(c["id"], "claude", "omlx 说……", model="sonnet", force=False)    # 发给 Claude：有命中抛 GateHits(.hits)
box.stop(c["id"], "omlx")
write_config("<配置文件>", data_dir="<数据目录>", omlx=..., claude=..., enabled=True)   # 给命令行入口找到同一份库
```

- 一轮：`side`（`claude` / `omlx` / `requester` = 转回给发起方）、`model`、`prompt`、`reply`、`status`（`running` / `done` /
  `failed`）、`error`、`source`（`window` / `terminal`）+ `requester`、`steps`。两边可以同时跑，每边同时最多一轮。
- 接着聊：每边各存最近一轮跑完回的会话号，下一轮 `--resume` 它。
- 出错一律 `OutboxError` 子类（`code`：`bad_input`、`not_found`、`conflict`、`gate_hits`）；闸门查不了是 `GateUnavailable`，
  这时发给 Claude、转回发起方一律不做（带 `force` 也不做）。

## 终端请 omlx 协查

```
python -m pybase.outbox.ask [--title 标题] [--scope 路径]... [--model 模型] [--from 名字] [--wait] [--timeout 秒] 提示词文件|-
python -m pybase.outbox.ask --wait-reply 会话号 [--timeout 秒]
```

建一份「来自终端」的会话、直接发给 omlx（后台进程跑，命令退出了照跑）。不带 `--wait` 打印会话号和状态就退出；
`--wait` / `--wait-reply` 一直等到用户在窗口里转回，stdout 只有转回的那段话。omlx 的回复和过程拿不到。
库在哪、代理是哪个命令从配置文件来：`--config` > `PYBASE_OUTBOX_CONFIG` > `~/.config/pybase/outbox.json`（建 Outbox 的那边写，见 config.py）。

## omlx 一边：本地代理的调用契约

```
<命令…> --investigate --stream [--model 模型] [--scope 路径]... --system-file 文件 [--resume 会话号] -
<命令…> --list-models          # 一行一个模型名
<命令…> --default-model        # 一行：不给 --model 时用的模型
```

- `--scope`：可以看的目录或文件（绝对路径，可多次）；代理只读、只看这些（怎么限住由代理定）。
- `--system-file`：附加系统提示的文件（UTF-8，`{范围}` 已填好；用完由本库删掉）。
- `--resume`：接着这个会话问（上一轮回的 `session_id`）；第一轮不带。同一个号接着用、或每轮另起一个号都行，本库只认每轮回来的那个。
- 最后的 `-`：提示词从 stdin 读（UTF-8）。
- `--stream`：stdout 逐行打 claude CLI `--output-format stream-json` 的事件（本库据此逐条存「每一步」），**最后一行**是结果 JSON：
  形状同 claude 的 result 事件——`result`（回复文字）、`session_id`、`is_error`、`subtype`（其余字段照收不认；`omlx` 对象里的
  `denied`/`elapsed`/`model` 记进这一轮的附带信息）。
- 退出码 0 = 答完；非 0 且没有那行结果 = 没跑起来，原因在 stderr（本库取最后 20 行显示给用户）。

## Claude 一边

`claude -p --output-format stream-json --restricted --tools Read,Glob,Grep --strict-mcp-config --disable-slash-commands
--settings '{"disableAllHooks": true}' --permission-mode dontAsk --disallowedTools …`，提示词走 stdin，`--add-dir` 给的目录、
`--append-system-prompt`、`--model`、`--resume`；环境去掉 `ANTHROPIC_*` / `CLAUDECODE` / `CLAUDE_CODE_*`，
`CLAUDE_CODE_TMPDIR` 指到本库的空目录。system/init 事件里多出别的工具或带了 MCP 服务就马上停下、这一轮记出错。各项的理由见 claude.py。

子进程都自成进程组，停下 / 超时整组杀。

## 可还原占位（masking / review）

把要发给 Claude 的一段文字里的敏感值换成稳定标签（形如 `<OB:类别:16 位十六进制>`，尾部随机、每份会话各自分配），
用户逐字看过再追加给已有会话的 Claude 一边；回复里的标签只在本机、按轮还原给用户看。规则、名单、识别器都由调用方给。

- `masking.prepare(text, names=…, rules=…, known=…, detect=…) → Plan`：名单和规则先扫，已遮盖处换成临时标记交 `detect`
  补候选，合并区间后一次换成标签（`known` 里已有的原值用回原标签）。`Plan.masked` 是正文，`counts` 是各类替换次数。
- `masking.verify(masked, names=…, rules=…, forbidden=…)`：对最终正文复查（名单、标签外的规则命中、已知与当次原值），有残留就拒。
- `masking.restore(reply, allowed) → (文字, 未知数)`：按 标签 → 原值 单次精确替换，未授权的完整标签原样保留并计数。

```python
from pybase.outbox import Entity, Rule, restore_round, review_send

n = review_send(box, "<会话号>", "<要发的一段话>",
                rules=(Rule("编号", r"<编号正则>"),),           # 第一遍的格式规则
                detect=lambda t: (Entity("人名", "<候选>"),),      # 第二遍：收到的是已遮盖过的文字，回逐字候选
                confirm=lambda masked, counts: <给用户看完整正文和计数，回 True 才发>,
                recheck=lambda: <重查开关与配置，变了就抛>)
# n：新轮号（已入队，后台进程在跑）；None：用户取消。box 要配 Claude 一边、闸门（box.gate）和配置文件
text, unknown = restore_round(box, "<会话号>", n)            # 第 n 轮要是同会话已跑完的 Claude 轮
```

- 流程：一致快照（Claude 在跑就拒）→ 闸门清缓存再取名单 → prepare → verify → `confirm` → `recheck` → 闸门再清缓存、verify、
  原有的发送前检查（不许仍然发送）→ 一个写事务里重查会话（期间有新轮次、被删、Claude 会话号变了都拒）并插入这一轮和对照表
  → 提交后另起后台进程跑。
- **只有取消和提交前的失败不留记录**（没有轮次、没有对照表）。提交以后不再抛：起后台进程失败照样回轮号——确定没起进程的
  那一轮记出错，对照表留着（同值下次用回原标签）；进程起来以后的错（如记进程号失败）不标出错，交给后台进程和 `recover`，
  免得丢掉它随后回来的回复。拿到轮号就按轮号去看，**不自动重发**。
- 还原：授权的标签是同会话、第 n 轮及以前、已跑完的 Claude 轮在 `mask_use` 里记过的；之后的轮、出错或没跑完的轮、
  别的会话的、只在 `mask_value` 里没在这些轮用过的，以及伪造、改坏的标签都原样留着（格式完整的计入未知数）。
- `confirm` 只收正文和计数，回 `True` 才算（别的真值也是取消）；`recheck` 不通过就抛（可抛带码的 `MaskError`）。
- 出错一律 `MaskError`，`code` 是固定串，不带原文、命中、路径或底层异常：

| code | 什么时候 |
|---|---|
| `bad_input` | 会话号 / 轮号 / 正文不对，没有这份会话，要还原的不是已跑完的 Claude 轮 |
| `gate_unavailable` | 没配闸门、来源出错或取不到串，名单 / 规则不对 |
| `detector_failed` | 识别器出错，或给的候选不合规 |
| `residual` | 复查有残留、标签撞名单、闸门有命中 |
| `stale` | 确认期间会话变了、配置变了、写库冲突：重做 |
| `unavailable` | Claude 一边没配或在跑、没有配置文件、其余意外 |

- 对照表只在本机会话库：`mask_value`（一份会话里 完整标签 ↔ 原值，两头各自唯一）、`mask_use`（哪一轮用了哪些标签），
  随会话 / 轮级联删除；旧的 v2 库打开时补建这两张表，原表和数据不动。
- 隐私不变量：一轮只存遮盖后的正文，代理收到的就是用户看过的那份；原值和对照表不打印、不写日志，不进一轮的 info / steps、
  代理的命令行、环境或系统提示，也不进配置文件（配置里可选的 `gate_path` 只是闸门配置文件的路径）。还原只读、不改库，
  也不影响搜索、`rev`、接着聊和转回发起方。标签仍透露类别和重复关系，语义线索要用户自己看。

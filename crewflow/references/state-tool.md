# 状态工具手册

使用当前 Skill 的 `scripts/state.py`，仅依赖 Python 3 标准库。下例按默认安装路径，从目标项目根运行；自定义安装时替换为实际 Skill 路径。写命令须提供核对过的 revision；revision 不符或 `validate` 失败时停止并重新核对。

<a id="check"></a>
## 版本和任务责任检查

```sh
python3 ~/.codex/skills/crewflow/scripts/state.py --project-root . check --session "$CODEX_THREAD_ID"
python3 ~/.codex/skills/crewflow/scripts/state.py --project-root . check --session "$CODEX_THREAD_ID" --loaded-version "$LOADED_VERSION" --finish
```

使用当前会话真实 ID，环境变量缺失时用客户端可核验的值。启动、恢复和认领后使用第一条；已加载时附 `--loaded-version`。首次或上下文丢失时读取当前规则后在会话中记下完整版本（含 `+` 后的内容指纹），后续用这个实际值代替 `$LOADED_VERSION`。不要从别的会话沿用版本，不写入项目状态。检查本身不认领、不发消息、不更改 revision。

- `0`：状态可读，按提示处理首次加载或当前责任。版本指纹覆盖全局入口、角色、流程、消息模板与状态脚本。项目入口 API 和状态 schema 独立于普通规则版本。
- `3`：有待处理事项。版本变化或收尾时未提供版本，先重新读取规则再用新版本复查；仍持权或交接未决则按 [任务收尾](protocol.md#finish) 核实证据。不要反复重试命令，也不要把待认领当作漏发。
- `2`：入口、身份、状态或参数异常。旧入口按 [迁移](setup.md#upgrade) 处理，不兼容时暂停写入并请主业务确认迁移。无须为兼容的规则更新重建会话。

主业务的 `check` 还会显示最近的交接操作、持权方或待认领的消息。若显示执行角色持权，核对该角色是否仍在工作、遇到阻塞或已完成但未回报。待认领仅说明交接已冻结，实际投递须查客户端回执。恢复接手与收到回报分别处理。

## 同一项目的并发操作

`adopt`、`update`、`transfer`、`claim`、`recover` 共用 `.agents/state.lock`。脚本先取得独占锁，再读最新状态、核对 revision 与权限、处理交接记录并保存状态。同一 revision 的竞争操作最多一个成功。`validate` 只读当前已保存的快照，不创建锁文件，也不预留下一次写入权。

锁被占用时，当前命令立即退出。等另一操作结束后重新运行 `validate`，核对 revision、持权人、未决交接和实际送达情况。若对方已经认领，不再重发或恢复；只有原操作仍有必要且授权有效时才重新发起。不能自动换成新 revision 重试。系统不支持加锁或无权访问时，先解决环境问题。

命令结束或进程退出后系统释放锁，空的 `state.lock` 文件保留并由 Git 忽略。不要删除或替换锁文件来解除占用。锁只协调使用同一锁的脚本写命令；角色换绑、工作区文件和外部程序仍依赖单写入协议与变更检查。

## 校验与初始化

```sh
python3 ~/.codex/skills/crewflow/scripts/state.py --project-root . validate
```

在用户确认的接入清单内，先填 `.agents/sessions.json` 中三个席位的真实 ID；在 `.agents/state.json` 登记项目绝对路径、当前分支、主业务 ID、`idle` 状态。首次绑定完成后建立 revision 历史：

```sh
python3 ~/.codex/skills/crewflow/scripts/state.py --project-root . adopt \
  --expected-revision 0 --actor-session <主业务会话ID> --reason "完成首次绑定"
```

初次主业务规划任务开始时，由主业务登记明确的管理文档写入范围；开发和测试代码路径只能通过已批准的任务移交获得：

```sh
python3 ~/.codex/skills/crewflow/scripts/state.py --project-root . update \
  --actor-session <主业务会话ID> --expected-revision 1 \
  --reason "开始维护产品和计划文档" \
  --set 'allowed_paths=["docs/01-产品需求/","docs/02-项目管理/"]'
```

之后可用 `update --set 'phase="第一阶段"' --set 'batch="批次 01"' --set 'task="TASK-001"' --set 'baseline="PRD-v1"'` 更新任务元数据。`update` 每次递增 revision、保存理由和当前状态指纹。状态 JSON 不直接手改。

旧版项目出现 `sessions.yaml` / `state.yaml` 时，先由模型展示转换结果并等待用户确认；保留 YAML 原文件。无未决交接时将内容转为 JSON，再按已有 revision 执行 `adopt`。旧状态有 pending、记录对不上或无法复原时先处理异常，不迁移。

## 正式移交

先按 [交接协议](protocol.md) 核对方向、发送能力与工具授权。主业务外发逐条确认，其他角色直接回传。完整内容写到 `.agents/handoffs/.drafts/<消息ID>.json`。草稿必须包含：

```json
{
  "message_id": "MSG-001",
  "type": "development task",
  "sender_session": "<主业务会话ID>",
  "recipient_role": "developer",
  "recipient_session": "<开发会话ID>",
  "project_root": "/绝对/项目路径",
  "branch": "当前分支",
  "phase": "第一阶段",
  "batch": "批次 01",
  "task": "TASK-001",
  "baseline": "PRD-v1",
  "allowed_paths": ["src/feature/", "docs/03-开发文档/"],
  "target_status": "active",
  "logic_summary": "几句话说明目标、业务规则、边界和预期行为。",
  "instructions": "完整任务口令和完成条件。"
}
```

草稿里的分支、阶段、批次、任务和基线必须与已确认的状态一致。主业务批准本条后执行（旧脚本先看 `transfer --help` 是否支持审批参数）：

```sh
python3 ~/.codex/skills/crewflow/scripts/state.py --project-root . transfer --user-approved \
  --actor-session <主业务会话ID> --expected-revision <当前revision> \
  --draft .agents/handoffs/.drafts/MSG-001.json
```

回传使用实际持权会话 ID、当前 revision 和回传草稿，目标为 `product`，不加 `--user-approved`。主业务外发的标志仅防误操作，不能代替真实审批。`recover` 仍独立审批。

脚本验证绑定、方向、路径、revision 和消息 ID，生成正式交接记录并冻结写入权。此时尚未发送。核对输出的 `threadId` 和 `prompt`，按协议实际调用 `send_message_to_thread` 并核对回执。`validate` 只能检查本地状态，不能证明工具已发送。

可选 `roles.designer` 缺省或为 `null` 表示未绑定。设计任务使用 `recipient_role: designer` 和已绑定 ID，回传使用 `product`；脚本拒绝设计与其他角色直接移交。原型任务只授予指定设计路径，纯只读评审传 `allowed_paths: []`。脚本校验交接双方及路径合法性，设计文件与生产代码的边界由角色和任务按 L2 核对。

接收会话核实消息 ID、接收 ID、任务、基线和项目后认领：

```sh
python3 ~/.codex/skills/crewflow/scripts/state.py --project-root . claim \
  --session <当前会话ID> --message-id MSG-001 --expected-revision <交接revision>
```

认领只成功一次。重复或过期消息会报错，必须由主业务确认新的交接。

<a id="delivery"></a>
## 按验收项核对证据

主业务派测时，把验收编号及会影响其结果的项目内文件放进原草稿。选用已 Review 的代码、共享组件或配置等实际输入，同一编号复测时列齐依赖。验收标准、待测入口和版本仍写在原口令里。没有可核对的文件时沿用普通报告，主业务人工核对。

```json
{
  "test_scope": {
    "AC-01": ["src/menu.ts", "src/prompts.ts"],
    "AC-02": ["src/input.ts"]
  }
}
```

测试回传时，把下列字段加入原草稿。`test_request` 填本次认领的派测消息 ID。每项填写 `passed`、`failed` 或 `blocked`，在 `observation` 中说明实测现象或阻塞原因。可选 `artifact` 引用已有证据文件，简单任务直接写实测结果即可。上述路径均为项目内现存普通文件的相对路径。

```json
{
  "test_request": "MSG-TEST-01",
  "test_results": {
    "AC-01": {"status": "passed", "observation": "切换菜单后显示对应示例"},
    "AC-02": {"status": "failed", "observation": "切换后输入内容被覆盖", "artifact": "outputs/input.png"}
  }
}
```

主业务认领回报后和验收前运行以下只读检查。

```sh
python3 ~/.codex/skills/crewflow/scripts/state.py --project-root . delivery --session "$CODEX_THREAD_ID"
```

- `0` 表示已登记项均报告通过，派测、回报、被测文件及引用证据指纹一致。主业务仍需对照冻结清单确认有没有漏派、环境是否一致、实际证据是否支持结论，再走人工 Review 和验收。
- `3` 表示未交还、缺记录、结果缺失、失败、阻塞或文件变化。按编号核实差异，只补缺口。`2` 表示身份、状态或参数有误。
- 脚本在 `transfer` 时计算文件指纹，`claim` 后更新当前任务的 `test_checks`。同一编号新派测先清掉旧结果，回传缺项时保持缺口。只派测 `AC-02` 时保留 `AC-01` 并复核其文件。回传时已发现的版本差异即使后来还原也需核实。
- 切换项目根、分支、阶段、批次、任务或基线，恢复写入权，或认领未列 `test_scope` 的派测时，清空自动核对索引，历史交接文件保留。旧项目直接沿用原交接，缺结构化记录时人工核对，无需重做已验证的工作。

## 故障恢复

发送失败、超时、旧会话失联等先运行 `validate` 并按 [故障演练](drills.md) 核对现场。只在用户明确确认接手人、旧会话停止写入和授权路径后恢复：

```sh
python3 ~/.codex/skills/crewflow/scripts/state.py --project-root . recover \
  --expected-revision <当前revision> \
  --expected-old-session <旧会话ID> \
  --new-owner-session <已绑定的新会话ID> \
  --allowed-path docs/02-项目管理/ \
  --reason "用户确认旧会话失联，主业务接管" --user-approved
```

`--user-approved` 只是让脚本拒绝误触；实际执行前仍须在当前会话获得用户明确授权。脚本不代替人工审批、Code Review、Git 审批或会话消息确认。

<!-- crewflow:start -->
<!-- crewflow:api=1 -->
## CrewFlow 协作

本项目使用 `$crewflow`。每轮任务开始、恢复、认领后和结束前，按当前全局 Skill 执行 `scripts/state.py check`（收尾加 `--finish`），读取最新角色与项目补充规则。仅持权会话按授权写入。Skill 缺失、身份或版本异常时只读并报告。追加操作结束仍须核对原任务交付与回传。
<!-- crewflow:end -->

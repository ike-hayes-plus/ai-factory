# 工单规格：工厂最小闭环样例验证
- **工单编号**：TASK-001
- **所属批次**：BATCH-DEMO-001
- **依赖工单**：[]
- **允许修改路径（白名单）**：[.ai-factory/state/, backend/, frontend/, src/]
- **粒度**：按 `rules/workflow.md` 第 5 条

## 1. 固定输入材料
- 生效契约：`.ai-factory/contracts/CONTRACT-DEMO-001.md`
- 项目档案与基线：`.ai-factory/project-profile.yaml`（及 `.ai-factory/PROJECT_BASELINE.md`，若存在）
- 上游交付物：无
- 核心规则：`.ai-factory/rules/core.md`、`.ai-factory/rules/development.md`、`.ai-factory/rules/workflow.md`

## 2. 具体任务目标
- 验证工厂目录、门禁脚本、状态账本与主控循环可正常执行并完成流转。

## 3. 验收标准与测试用例
- `bash .ai-factory/scripts/gate.sh quick` 退出码为 `0` 且输出 `[GATE_PASS]`。
- `BACKLOG.yaml` 中 `TASK-001` 状态更新为 `done`，`TASK_STATE.md` 同步更新。

# AI 研发工厂入口宪法（V1.0）

## 一、核心规则导入（每次会话强制加载）
- @.ai-factory/rules/core.md
- @.ai-factory/rules/development.md
- @.ai-factory/rules/workflow.md
- @.ai-factory/project-profile.yaml

## 二、当前状态账本（单一事实源 SSOT）
- 工单队列与依赖：`.ai-factory/state/BACKLOG.yaml`
- 最新进度快照：`.ai-factory/state/TASK_STATE.md`
- 阻塞与熔断诊断：`.ai-factory/state/ERRORS_ACTIVE.md`
- 既有一览基线（existing 模式）：`.ai-factory/PROJECT_BASELINE.md`

## 三、随时换会话标准指令
- **换会话前落盘**：执行 `把当前进展、已确认结论、文件变更与下一步动作写入 .ai-factory/state/TASK_STATE.md 并原子更新 BACKLOG.yaml，确认落盘后再关闭会话。`
- **开新会话续接**：直接说 `读取 CLAUDE.md、TASK_STATE.md 与 BACKLOG.yaml，继续推进当前未完成工单。`

## 四、不可逾越的红线
1. **先确认再施工**：新需求先比对已有契约与 `BACKLOG.yaml`，发现重复或冲突必须暂停由人工确认；涉及架构/技术决策必须先给出“大厂常规 vs 大厂进阶及成本代价对比”。
2. **禁改锁死项**：严禁未经批准修改 `Frozen` 状态的契约，严禁删除或弱化已有测试断言以凑合过门禁。
3. **版本诚实原则**：未知的 JDK/Maven/MySQL/前端版本标为 `null` 或由环境探测填入，禁止猜测写死“最新稳定版”。

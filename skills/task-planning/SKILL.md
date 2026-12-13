---
name: task-planning
description: 分析工单依赖、执行冲突与资源预检、判定串行或按需 Worktree 隔离，并更新 BACKLOG.yaml。
---

# 任务规划与调度预检 SOP

1. **依赖排序**：确保上游 `depends_on` 全部为 `done` 后再派发下游工单。
2. **冲突与 Worktree 判定**：
   - V0.1/V0.2 默认单工单串行在当前工作区执行，不开多余 Worktree。
   - V0.3 多工单并行时，检查目标文件/模块与数据库写冲突；无交集且资源充足可并行，多进程并行各自使用独立 Worktree 隔离工作区与提交边界。
3. **原子落盘**：更新 `.ai-factory/state/BACKLOG.yaml` 与 `.ai-factory/state/TASK_STATE.md` 时使用临时文件校验后替换，防止写中断损坏账本。

### 工单边界与 out_of_scope
- 拆解工单时除 `depends_on`、`allowed_paths`、`acceptance` 外，必须明确 `out_of_scope`（本次不做的范围），减少实现阶段越界与过度设计。粒度、白名单要含受影响的旧测试、依赖要写全，按 `rules/workflow.md` 第 5 条。

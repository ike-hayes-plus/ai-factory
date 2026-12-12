---
name: requirement-contract
description: 梳理需求、检查重复与冲突、起草与冻结版本化契约（CONTRACT），并拆解为单工单 SPEC。
---

# 需求与契约 SOP

1. **先查重与冲突**：接收新需求时，先检索 `.ai-factory/contracts/` 与 `.ai-factory/state/BACKLOG.yaml`。若发现功能重复或与 `Frozen` 契约冲突，在状态/错误文件中输出差异对比并标记待确认，不擅自覆盖冻结契约。
2. **契约版本化**：按 `Draft → Approved → Frozen → Superseded` 管理契约。`Frozen` 后禁止原地改写；调整需生成新版本契约并标注受影响工单重验。
3. **拆解工单 `SPEC`**：基于 `templates/SPEC.template.md` 拆解工单，明确依赖、允许修改路径白名单、6 项固定输入材料与验收标准（编码时长约 15 分钟为软目标）。

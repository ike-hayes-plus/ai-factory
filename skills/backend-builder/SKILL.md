---
name: backend-builder
description: 按冻结契约与开发规范实现 Java/Maven/MySQL 后端逻辑与测试，保持分层清晰与测试数据隔离。
---

# 后端开发 SOP

1. **严格按契约与档案实现**：对照生效 `CONTRACT` 与 `project-profile.yaml`（版本、规则与命令），仅修改工单 `allowed_paths` 内文件；存量项目优先对齐邻近代码风格，禁止顺手重构无关模块或修改 `Frozen` 契约。
2. **分层与安全**：保持 Controller → Service → Repository/Mapper 分层；禁止硬编码密钥；查询避免无意义的 `SELECT *`。
3. **测试隔离**：连接 `app_test`，测试数据带唯一前缀/UUID 或使用事务回滚，非压测严禁清空整张业务表；不得删改已有测试断言来凑合过门禁。

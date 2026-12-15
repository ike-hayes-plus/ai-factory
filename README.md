# AI 研发工厂（V1.0 底座）

独立工厂源目录（~/code/ai-factory），用于向各项目同步规则、技能、钩子、门禁脚本与调度引擎，按项目目录隔离并保护各自状态与配置不被覆盖。

## 1. 接入项目标准三步
1. 同步底座：bash ~/code/ai-factory/sync.sh "$(pwd)"
2. 初始化画像：bash ~/code/ai-factory/init-profile.sh "$(pwd)"（绿田套模板；存量有规则则提取优化，无规则则套安全模板）
3. 填好 .ai-factory/state/BACKLOG.yaml 后启动：bash ~/code/ai-factory/run-factory.sh "$(pwd)"

## 2. 核心控制机制
- 门禁与护栏：PreToolUse / PostToolUse Hooks + env-check.sh / env-reset.sh / diff-guard.sh / gate.sh
- 熔断与阻塞：同根因修不过、执行者声明做不了、超时与中断续做，见 `rules/workflow.md` 第 3 条；工单粒度见第 5 条；门禁范围和不重复构建见第 6 条；操作工厂的会话见第 7 条
- 队列模式（自动驾驶）：`python3 .ai-factory/engine/autopilot.py [工作间]`，按 `.ai-factory/state/autopilot/QUEUE` 一批接一批地规划、跑工厂、评审、合入；项目专属内容写在画像的 `autopilot` 一节；进度看 `python3 .ai-factory/engine/autopilot.py --status [工作间]`（当前工单做了多久、超时预警）
- 待办页和看门狗：`python3 <ai-factory 目录>/engine/hub.py install` 在本机装一次后台服务，管所有跑队列模式的工作间。等用户定的事、异常、进度都在一个网页上（`hub.py open`），答完队列模式自动接着跑；没有网页时用 `hub.py answer` 在终端里答。崩溃和卡死由它主动提醒。用法见 `engine/hub.py` 文件头
- Git 策略：单工单门禁绿后仅提交本工单变更（不误提交用户原有未暂存改动）；受保护分支禁止自动推送
- 换会话续接：状态持久化在 .ai-factory/state/TASK_STATE.md 与 BACKLOG.yaml，随时可接续


## 补充：规则模板与初始化（init-profile.sh）
- 绿田或自动识别：bash ~/code/ai-factory/init-profile.sh "$(pwd)"（默认 Java/Spring + React 全栈模板并探测本机工具版本）
- 存量项目（existing）：无论是否已有规则文件，优先调用 Claude 只读扫描仓库并总结生成统一格式的 `.ai-factory/project-profile.yaml` 与 `.ai-factory/PROJECT_BASELINE.md`；无 `claude` CLI 时回退套用 `brownfield-safe.yaml` 安全模板


## 3. Claude 交互起手提示词模板
在目标项目同步并初始化后启动 `claude`，直接发送：

> 请先读取 `CLAUDE.md`、`.ai-factory/project-profile.yaml` 与 `.ai-factory/state/BACKLOG.yaml`（存量项目先只读扫描核心目录生成 `.ai-factory/PROJECT_BASELINE.md`）。需求：【贴需求】。先查重与冲突，起草契约写入 `.ai-factory/contracts/` 供确认冻结；确认后再拆工单写入 `.ai-factory/state/BACKLOG.yaml`（含 `depends_on`、`allowed_paths`、`out_of_scope`、`acceptance`），暂不直接改业务代码。

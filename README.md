# ai-factory

让 Claude Code 在无人值守时按批次做开发：起草契约、拆工单、逐张实现、过门禁、评审、合入。只有要人定的事才停下来问。

## 1. 接入一个项目

1. `bash <ai-factory 目录>/sync.sh <项目目录>`。工厂更新后重跑同一条命令。
2. 让 Claude 读一遍项目，填好 `CLAUDE.md`（给模型看的规则）和 `.ai-factory/project-profile.yaml`（引擎的配置，字段说明在文件里）。
3. 写项目的门禁脚本，配进画像的 `verify_commands`，要求见第 3 节。
4. 用 `git worktree` 建一个工作间，切在工作分支上；主目录停在主分支，只接收快进合入。
5. 在工作间的 `.ai-factory/state/autopilot/QUEUE` 里一行写一个批次：编号，空格，一句说明。
6. `python3 engine/hub.py install` 装本机后台服务，一台机器装一次。
7. 在工作间里启动：`python3 .ai-factory/engine/autopilot.py`。先放一个小批次真跑一遍，再放开整个队列。

## 2. 日常操作

- **待办页**（`engine/hub.py open`）是唯一的收件处：要人定的事、异常、进度、用量都在上面，启动和暂停也在上面点。答完自动接着跑。没有浏览器时用 `hub.py answer`。
- 暂停用页面按钮或 `touch .ai-factory/state/PAUSE`，做完手上这一步才停。不直接杀进程。
- `autopilot.py --status` 看进度，`--stats` 看每批的用时、一次通过率和用量。换模型、改提示词前后用它对比。
- 有常驻的总控会话时，它在后台挂 `hub.py watch`，有新事才醒来说一句，说完重新挂上。用户在对话里答的，用 `AIF_VIA=对话 hub.py answer` 记进去。只转达用户明确说的决定；合入前确认（kind=approval）由用户自己在页面上点。
- 同一处被门禁拦两次以上、确认是门禁自己的问题，停下告诉用户，不绕开、不加豁免。

## 3. 门禁脚本怎么写

引擎通过 `gate.sh` 调用它，`AIF_GATE_LEVEL` 是级别（每张工单跑 `quick`，整批收尾跑 `full`），`AIF_ALLOW_PATHS` 是白名单。只构建该构建的，不重复构建：

- **范围**：quick 只构建改动的模块，跳过重检查；full 再加下游，检查全开。判断不了范围、只能全量的，退出码 10 并写明 `NEED_FULL`，由用户定。
- **上游构件**：本机装好的上游构件和基准的构建输入内容一致就直接用，不重建。按内容比，不按提交先后比。
- **缓存**：quick 的构建缓存和 full 分开存，full 不能命中 quick 跳过了检查的结果。只跑部分用例的步骤不存缓存。
- **结果复用**：同一基准、同一份代码、同一条命令已通过的，不再跑。
- **排队**：构建用 `scripts/with_lock.py` 包起来。多个工作间可以同时跑，排队时间不算进工单时限。

## 4. 目录

| 位置 | 内容 |
| :--- | :--- |
| `engine/autopilot.py` | 队列模式：规划、做工单、评审、合入 |
| `engine/factory.py` | 做一批工单 |
| `engine/runner.py` | 调用 Claude、跑门禁，记实时动态和用量 |
| `engine/hub.py`、`questions.py` | 待办页、看门狗，问题和答案的存取 |
| `rules/core.md` | 每次会话都加载的规则 |
| `rules/planning.md` | 起草契约和拆工单的规则，规划时才读 |
| `tests/` | 引擎的回归测试 |

## 5. 改工厂自己

通用的改进先改这里，再同步到各项目。改了 `engine/`、`scripts/` 才跑一次 `python3 tests/test_engine.py`，它用假的 `claude`，不花用量。测试只覆盖会让流水线走错的主要路径，修了真实出过的问题才加用例。

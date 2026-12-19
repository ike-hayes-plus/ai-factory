# 软件工厂

你只做三件事：描述需求、确认需求、处理待决策问题。其余自动：理解需求、设计拆批、写代码、自测、评审、合入主分支并推送。

- 做成什么样算合格：[ACCEPTANCE-SPEC.md](ACCEPTANCE-SPEC.md)
- 怎么做的：[STRUCTURE-SPEC.md](STRUCTURE-SPEC.md)

## 要求

Python 3.11 以上、git、已登录的 Claude Code 命令行（`claude`）。不需要安装别的依赖。

## 开始用

```bash
python3 engine/cli.py add <项目目录>     # 登记项目；没有 factory.toml 的会放一份模板
python3 engine/cli.py install            # 装成后台服务（macOS）；只想试试用 run 在前台跑
```

1. 照项目的实际情况改好 `factory.toml`（有哪些模块、模块间的依赖、各自的构建和测试命令），提交。
2. 打开 <http://127.0.0.1:8765>，在“提需求”里用自己的话写要做什么。
3. 工厂理解后放进“待确认需求池”：无歧义的列出来，有歧义的逐条问你并给推荐。确认后开工。
4. 做的过程中拿不准的事进“待决策问题池”，那一批先搁置，别的照常做。有空再集中答。
5. 每一批评审和门禁通过后合入主分支并推送，就算交付。不符合预期的，重新提一条需求。

## 命令

| 命令 | 作用 |
| :--- | :--- |
| `add <目录>` / `remove <目录>` | 登记、取消登记项目 |
| `install` / `uninstall` | 安装、卸载后台服务 |
| `run` | 不装服务，在前台运行 |
| `pause` / `resume` | 暂停：不派新活，在跑的做完手上这一步停下 |
| `status` | 看在跑的作业 |

## 项目里会多出什么

- `factory.toml`：项目配置（提交）。
- `docs/requirements/`、`docs/design/`：工厂写的需求文档、设计和接口契约（提交）。
- `.factory/`：工厂的状态、工作间、日志（不提交，工厂自己把它排除在版本库之外）。任何时候中断，重启后从这里接着做。

## 改工厂自己

```bash
python3 tests/test_factory.py            # 用假的 claude 跑，不花额度
```

更新工厂：先 `pause`，等在跑的作业停下，更新本目录，再 `resume`。

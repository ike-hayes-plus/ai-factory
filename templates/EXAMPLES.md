# 各生态的配置例子

照抄进 `factory.toml` 再按项目改，键的含义见 `factory.toml` 模板里的注释。改好提交后运行 `factory verify` 把全部模块跑一遍：命令写错、缺依赖当场就看得到，不要等第一批需求做到一半才发现。

- 模块多的先写好 `discover`，用 `factory modules` 生成各模块的目录和依赖；各模块一样的命令写进 `[defaults]` 只写一遍。
- 命令写出的报告、产物、工作间自己的依赖目录都要进 `.gitignore`。
- 整套测试几分钟就跑完的不用配 `quick`；配的话宁可多挑不能漏挑，拿不准就跑全部。

**环境坏了用退出码 75**：命令发现是机器的问题（缺 JDK、连不上依赖仓库、数据库没起），不是代码的问题时 `exit 75`，工厂先隔一会儿自己重试 3 次，还不行才停下等你处理，不让开发去改代码。例如：

```bash
command -v mvn >/dev/null || { echo "这台机器上没有 mvn"; exit 75; }
```

## Maven 多模块

```toml
runtime = "java -version 2>&1; mvn -v | sed -n 1p"
# 每个工作间用自己的本地仓库，几个一起构建不会互相覆盖；第三方依赖仍从共用的 ~/.m2 读（要 Maven 3.9 以上）。.m2/ 加进 .gitignore
setup = 'export MAVEN_ARGS="-Dmaven.repo.local=$FACTORY_ROOT/.m2 -Dmaven.repo.local.tail=$HOME/.m2/repository"'
prebuild = true                 # 下游从本机仓库拿上游的构件：上游要先装好
interrupted = ["The forked VM terminated", "Communications link failure"]      # 测试进程被停掉、连库断了，mvn 都报成普通的没过

[together]                      # 几个模块一次 mvn，省掉每个模块各起一次
build = 'mvn -q install -DskipTests -T "$FACTORY_CPUS" -pl "$(echo $FACTORY_PATHS | tr " " ,)" $([ "$FACTORY_ROLE" = upstream ] && echo -Dspotbugs.skip -Dcheckstyle.skip)'

[defaults]                      # 各模块都一样的
build = 'mvn -q install -DskipTests $([ "$FACTORY_ROLE" = upstream ] && echo -Dspotbugs.skip -Dcheckstyle.skip)'
test = "mvn -q test"
reports = "target/surefire-reports/*.xml"
lint = "mvn -q checkstyle:check"

[modules.core]
path = "core"

[modules.web]
path = "web"
deps = ["core"]
```

## Gradle

```toml
runtime = "java -version 2>&1; ./gradlew -v | grep Gradle"

[together]
build = './gradlew -q $(for p in $FACTORY_MODULES; do echo ":$p:assemble"; done) --parallel'
test = './gradlew -q $(for p in $FACTORY_MODULES; do echo ":$p:test"; done) --continue'

[modules.app]
path = "app"
build = "../gradlew -q assemble"
test = "../gradlew -q test"
reports = "build/test-results/test/*.xml"
```

## pnpm 工作区

```toml
runtime = "node -v; pnpm -v"
ignore = [".github/"]
# 工作间是新拉出来的，没有 node_modules：每条命令前先装好（装过又没变的一两秒）。装不上的报错交给开发看：多半是依赖名或版本写错了
setup = '(cd "$FACTORY_ROOT" && pnpm install --prefer-offline --ignore-scripts --reporter=silent) || exit 1'

[together]
build = 'pnpm -r $(for p in $FACTORY_PATHS; do echo "--filter ./$p"; done) build'

[defaults]
build = "pnpm build"
test = "pnpm vitest run --reporter=default --reporter=junit --outputFile.junit=reports/junit.xml"
reports = "reports/*.xml"
lint = "pnpm eslint . && pnpm tsc --noEmit"
heavy_lint = true               # tsc 和构建一样重，排构建通道
sync = "pnpm eslint . --fix-type layout --fix; pnpm install --lockfile-only --ignore-scripts"
sync_files = ["pnpm-lock.yaml"]

[modules.ui]
path = "packages/ui"

[modules.web]
path = "apps/web"
deps = ["ui"]
```

## Python（uv）

```toml
runtime = "uv run python -V"
prebuild = false

[modules.service]
path = "."
test = "uv run pytest -q --junitxml=reports/junit.xml"
reports = "reports/*.xml"
lint = "uv run ruff check ."
sync = "uv run ruff format . && uv lock"
sync_files = ["uv.lock"]
```

单模块项目路径写 `.`：根目录的说明文档、许可证和 `factory/` 不进指纹。

## Go

```toml
runtime = "go version"
prebuild = false                # go 自己会编依赖的包
affected = "bash tools/affected.sh"   # 可选：按包算，比搜名字准。用 go list -deps 算出下游哪些要测

[modules.api]
path = "api"
test = "gotestsum --junitfile report.xml ./..."    # 没过的用例汇总在输出最后；report.xml 加进 .gitignore
reports = "report.xml"
build = "go build ./..."
lint = "go vet ./..."
sync = "gofmt -w . && go mod tidy"            # go.mod、go.sum 在模块目录里，不用列 sync_files
```

`tools/affected.sh`：模块里的包（含测试）依赖到改过的包的，输出模块名。

```bash
#!/bin/bash
python3 - <<'EOF'
import os, pathlib, subprocess, tomllib
root = pathlib.Path.cwd().resolve()
changed = {str((root / f).parent) for f in open(os.environ["FACTORY_CHANGED"]).read().splitlines()}
for name, m in tomllib.load(open("factory.toml", "rb"))["modules"].items():
    r = subprocess.run(["go", "list", "-deps", "-test", "-f", "{{.Dir}}", "./..."], cwd=root / m["path"], capture_output=True, text=True)
    if r.returncode:        # 说不清的按全部下游算
        print("all")
        break
    if changed & set(r.stdout.split("\n")):
        print(name)
EOF
```

## Rust（Cargo 工作区）

```toml
runtime = "rustc -V; cargo -V"
prebuild = false

[together]
test = 'cargo nextest run $(for p in $FACTORY_MODULES; do echo "-p $p"; done) --profile ci'

[modules.parser]
path = "crates/parser"
build = "cargo build -q"
test = "cargo nextest run --profile ci"   # nextest 的 JUnit 报告写在工作区的 target/ 下，要比用例的拷进模块目录再配 reports
lint = "cargo clippy -q -- -D warnings"
heavy_lint = true                          # clippy 要编译，排构建通道
sync = "cargo fmt && cargo update --workspace"      # 加了依赖，更新根目录的锁文件
sync_files = ["Cargo.lock"]
```

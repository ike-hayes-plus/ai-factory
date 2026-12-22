# 各生态的配置例子

照抄进 `factory.toml` 再按项目改。每段都有构建、快测、环境检查的写法；键的含义见 `factory.toml` 模板里的注释。

**环境坏了用退出码 75**：命令发现是机器的问题（缺 JDK、连不上依赖仓库、数据库没起），不是代码的问题时 `exit 75`，工厂全部停下等你处理，不让开发去改代码。例如：

```bash
command -v mvn >/dev/null || { echo "这台机器上没有 mvn"; exit 75; }
```

## Maven 多模块

```toml
runtime = "java -version 2>&1; mvn -v | head -1"
prebuild = true                 # 下游从本机仓库拿上游的构件：上游要先装好

[together]                      # 几个模块一次 mvn，省掉每个模块各起一次（每次启动 8～11 秒）
build = 'mvn -q install -DskipTests -T "$FACTORY_CPUS" -pl "$(echo $FACTORY_PATHS | tr " " ,)" $([ -n "$FACTORY_UPSTREAM" ] && echo -Dspotbugs.skip -Dcheckstyle.skip)'

[modules.core]
path = "core"
build = 'mvn -q install -DskipTests $([ "$FACTORY_ROLE" = upstream ] && echo -Dspotbugs.skip -Dcheckstyle.skip)'
test = "mvn -q test"
quick = "bash ../tools/quick.sh"     # 从 FACTORY_CHANGED 挑相关的测试类，拼成 -Dtest=...
reports = "target/surefire-reports/*.xml"
lint = "mvn -q checkstyle:check"
```

几个工作间同时构建：按 `FACTORY_WORKTREE` 给每个工作间配自己的本地仓库（`-Dmaven.repo.local=...`），免得互相覆盖。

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

[together]
build = 'pnpm -r $(for p in $FACTORY_PATHS; do echo "--filter ./$p"; done) build'

[modules.web]
path = "apps/web"
deps = ["ui"]
build = "pnpm build"
test = "pnpm vitest run --reporter=junit --outputFile=reports/junit.xml"
quick = 'pnpm vitest related --run $(sed "s#^apps/web/##" "$FACTORY_CHANGED")'
reports = "reports/*.xml"
lint = "pnpm eslint ."
sync = "pnpm install --lockfile-only --ignore-scripts"
sync_files = ["pnpm-lock.yaml"]

[modules.ui]
path = "packages/ui"
build = "pnpm build"
test = "pnpm vitest run"
heavy_lint = true
lint = "pnpm tsc --noEmit"
```

## Python（uv）

```toml
runtime = "uv run python -V"
prebuild = false

[modules.service]
path = "."
test = "uv run pytest -q --junitxml=reports/junit.xml"
quick = 'uv run pytest -q $(grep "^tests/.*\.py$" "$FACTORY_CHANGED" || echo tests)'
reports = "reports/*.xml"
lint = "uv run ruff check ."
sync = "uv lock"
sync_files = ["uv.lock"]
```

单模块项目路径写 `.`：根目录的说明文档、许可证和 `factory/` 不进指纹。

## Go

```toml
runtime = "go version"
prebuild = false                # go 自己会编依赖的包
affected = "bash tools/affected.sh"   # 按包引用，文件名搜不准：用 go list -deps 算出下游哪些要测

[modules.api]
path = "api"
test = "go test ./... 2>&1 | go-junit-report -set-exit-code > report.xml"
reports = "report.xml"
lint = "go vet ./..."
sync = "go mod tidy"            # go.mod、go.sum 在模块目录里，不用列 sync_files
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
```

# 发布证明与失败摘要核查

基线为 `c1341494a7357b1fc08b0d7beeaaf0772429ca48`。线上和离线检查现在都要求每条来源证明只绑定回执中的镜像和摘要，并核对 SLSA 谓词、签名工作流及运行身份。两种软件物料清单（SBOM）必须给出相同的架构与平台摘要对应关系，构建时还要与镜像索引解析结果一致。重复的相同证明仍然有效，历史空记录不提供覆盖。

`check-provenance`、SBOM 校验和 `diagnose-bundle` 支持 `--json`，每次输出一条脱敏结果。一致性检查不代替签名验证。失败日志的两种 JSON 输出都会标出截断、未知失败及 pytest 汇总中缺少对应记录的情况。测试用本地替身执行发布脚本和构建核对步骤，未签发或发布镜像。

## 本地复现

以下命令在工作树根目录运行。Linux 检查用独立快照装入暂存的源码和测试，并在执行前核对 Git 树。

```bash
export GOTOOLCHAIN=go1.27.2
base=c1341494a7357b1fc08b0d7beeaaf0772429ca48
mkdir -p .serena/cache/lane
python3 -m pip install --disable-pip-version-check --target .serena/cache/lane/quality -r requirements-quality.txt
python3 -m pytest -q
scripts/check-policy.sh ci
PYTHONPATH="$PWD/scripts/lib:$PWD/scripts" pyright --pythonpath "$(command -v python3)" scripts/{release_pr,verify-sbom-attestations,ci_check_failures}.py tests/test_{ci_check_failures,release_bundle,release_pr,sbom_attestation_policy}.py
PYTHONPATH="$PWD/.serena/cache/lane/quality" python3 scripts/complexity-ratchet.py . --base "$base"
snap=$(TMPDIR="$PWD/.serena/cache/lane" scripts/run-policy-docker.sh --prepare-only --keep-snapshot)
git diff --cached --binary HEAD | git -C "$snap" apply --index -
test "$(git write-tree)" = "$(git -C "$snap" write-tree)"
(cd "$snap" && scripts/run-policy-docker.sh --image yueto-policy-test:w7-ratchet ci)
git diff --cached --check
bash scripts/scan-yueto-ci-gitleaks.sh
```

## 结果

- Pyright 没有错误或警告。质量棘轮检查 233 个文件、3147 个函数，未超出基线。
- 本机作者门禁通过全部 124 个模块、参数清单、编译、Shell 语法、ShellCheck 和 actionlint。pytest 全量通过 1519 项和 3100 个子测试。macOS 跳过的两项仅限 Linux，所在的 `test_resume_binding` 和 `test_source_evidence` 模块在 Linux 上通过。
- Linux/amd64 只读回放首次通过 121/124 个模块。其余三个受只读写入限制、下载和 Go 冷编译超时影响。在同镜像内把快照复制到可写临时目录，预编译 Go 工具并通过 `GITLEAKS_BIN` 指定经仓库校验值核对的 8.30.1 二进制。以下补测全部通过，合计 17 项。Linux 编译和 lint 也通过。

```bash
go build -o /tmp/list-integration-tests scripts/list-integration-tests.go
python3 -m unittest discover -s tests -p test_policy_helper_failures.py
python3 -m unittest discover -s tests -p test_siblings_lock.py
python3 -m unittest discover -s tests -p test_gitleaks_current_tree.py
```

Gitleaks 工作树扫描通过。推送后由 Central policy CI 核对分支首次推送所选的验证镜像，本地额外执行的 `GITHUB_WORKSPACE="$PWD" BEFORE= bash scripts/verify-selected-toolchain.sh` 在提交前仍在拉取镜像。此分支推送不会自动触发 Gitleaks 或质量报告。

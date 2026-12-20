# Pytest 分片耗时规划

`python3 scripts/pytest-shards.py balance --plan plan.json --weights weights.json --json` 比较原计划和建议方案。也可用 `--timing events.jsonl` 或其目录替代权重文件。省略 `--json` 可查看文本摘要。

仅估算普通分片。默认将超过平均耗时 1.25 倍的分片标为失衡，可用 `--max-skew` 调整。缺测模块沿用已知耗时的下中位数。无可用数据时返回 `NO_TIMING`。按耗时从长到短分配整模块，只有预计最长耗时下降才建议调整。串行分片和输入计划保持原样。

## 验证

离线样例中最长普通分片由 16 秒降至 9 秒，失衡比由 1.778 降至 1。旧 `plan` 输出与原有测试夹具一致。独立审阅未发现阻塞问题。

本地 pytest 通过 26 个测试和 29 个子测试。作者门禁通过 5 个模块和 actionlint。Ruff、参数清单、编译、字面量棘轮、复杂度及死代码棘轮和工作树泄露检查通过。默认 Go 1.27.1 未通过仓库版本检查，已用本机缓存的 1.27.2 运行门禁。

```sh
env TZ=UTC python3 -m pytest -q tests/test_pytest_shard_balance.py tests/test_pytest_shard_cli.py tests/test_pytest_shard_evidence.py tests/test_ordinary_shard_weights.py tests/test_pytest_shards_literals.py
env GOTOOLCHAIN=go1.27.2 TZ=UTC scripts/check-policy.sh quick
ruff check scripts/pytest_shards/{cli,balance}.py tests/test_pytest_shard_balance.py
ruff format --check scripts/pytest_shards/balance.py tests/test_pytest_shard_balance.py
python3 -m compileall -q scripts/pytest_shards tests/test_pytest_shard*.py
python3 scripts/check_flag_manifest.py
env GOTOOLCHAIN=go1.27.2 uv run --offline --no-project --with-requirements requirements-quality.txt python scripts/complexity-ratchet.py . --base origin/master
bash scripts/scan-yueto-ci-gitleaks.sh
git diff --cached --check
```

Linux 容器断网运行仓库并行测试入口，8 个相关模块全部通过。

```sh
docker run --rm --pull=never --platform linux/amd64 --network none -e TZ=UTC -v "$PWD:/policy:ro" -w /policy yueto-policy-test:w7-ratchet python3 -c '
import runpy
from pathlib import Path
run = runpy.run_path("scripts/run-policy-tests.py")["run_policy_tests"]
names = sorted(p.stem for p in Path("tests").glob("test_pytest_shard*.py"))
names += ["test_ordinary_shard_weights", "test_ops_shard_workflow", "test_pytest_timing"]
raise SystemExit(run(Path("tests"), cwd=Path.cwd(), names=names))'
```

用 `git verify-commit HEAD` 核实了代码提交的 GPG 签名。末行标记指向该提交，报告另行签名提交。

LANE-DONE 2d75de75a72ecdf12818275d71d27e963c9ebf09

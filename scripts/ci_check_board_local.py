"""Board-only local adapter over the native planner and shared role executors."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import shlex
import subprocess
import sys

from ci_check_local import execute_container, image_from_workflow
from ci_check_failures import failure_ids
from ci_check_board_role import BOARD_ROLES, board_record

_CI_LIB = str(Path(__file__).resolve().parent / "lib")
if _CI_LIB not in sys.path:
    sys.path.insert(0, _CI_LIB)
from ci_constants import (
    BOARD_E2E_PUBLISHED_POSTGRES_PORT,
    GITHUB_ONESYUE_PREFIX,
    POSTGRES_PORT,
)

STEPS = {
    'postgres': 'Validate YueBoard PostgreSQL integration',
    'migration': 'Validate YueBoard PostgreSQL module and migration integration',
    'clean': 'Validate YueBoard clean PostgreSQL lifecycle',
    'e2e': 'Validate YueBoard end-to-end suite',
}


def planner_environment() -> dict:
    # Preparation may use clone credentials; no host planner inherits them.
    return {key: os.environ[key] for key in ('PATH', 'HOME', 'LANG', 'LC_ALL', 'TMPDIR') if key in os.environ} | {
        'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_NOSYSTEM': '1', 'TZ': 'UTC'}


def git(path: Path, *args: str) -> str:
    return subprocess.check_output(['git', '--no-replace-objects', '-C', str(path), *args], text=True, env=planner_environment()).strip()


def checkout(path: Path, repo: str, sha: str) -> None:
    if not re.fullmatch(r'[a-f0-9]{40}', sha):
        raise ValueError('exact checkout revision required')
    if path.is_symlink() or not (path / '.git').is_dir() or (path / '.git').is_symlink():
        raise ValueError('independent checkout required')
    if git(path, 'rev-parse', 'HEAD') != sha or git(path, 'status', '--porcelain'):
        raise ValueError('checkout identity or cleanliness differs')
    if git(path, 'config', '--local', '--get', 'remote.origin.url') != f'{GITHUB_ONESYUE_PREFIX}{repo}.git':
        raise ValueError('checkout origin differs')
    git(path, 'rev-parse', '--verify', 'refs/remotes/origin/master^{commit}')
    keys = git(path, 'config', '--local', '--name-only', '--list').splitlines()
    if any(k.lower().startswith(('credential.', 'include.', 'includeif.')) or k.lower().endswith('.extraheader') for k in keys):
        raise ValueError('checkout contains credential configuration')


def workflow_contract(policy: Path, *, workflow: dict | None = None) -> dict:
    # Metadata only: never evaluate workflow expressions or execute a run block.
    if workflow is None:
        from check_step_timeouts import load_workflow
        workflow = load_workflow(policy / '.github/workflows/build.yml')
    try:
        return board_contract(policy, workflow['jobs']['validate'])
    except (KeyError, TypeError) as exc:
        raise ValueError('看板工作流缺少必要字段或字段类型无效') from exc


def board_contract(policy: Path, job: dict) -> dict:
    steps = job['steps']
    if not isinstance(steps, list) or not all(isinstance(s, dict) for s in steps):
        raise ValueError('看板工作流步骤格式无效')

    def step(name: str) -> dict:
        selected = [s for s in steps if s.get('name') == name]
        if len(selected) != 1:
            raise ValueError('workflow step missing or duplicated: ' + name)
        return selected[0]

    def env_value(value: str, role: str) -> str:
        if not isinstance(value, str):
            raise ValueError('workflow environment must be strings')
        if value == '${{ github.workspace }}/test/fixtures':
            return value
        if '${{' not in value:
            return value
        match = re.fullmatch(r"\$\{\{ github.event_name == 'workflow_dispatch' && github.event.inputs.runner == 'yue-local-release' && '([^']+)' \|\| '([^']+)' \}\}", value)
        if match:
            service_prefix = f'postgres://postgres:ci@postgres:{POSTGRES_PORT}/'
            service_host = f'@postgres:{POSTGRES_PORT}/'
            loopback_host = f'@127.0.0.1:{POSTGRES_PORT}/'
            if match[1] == match[2] and match[1].startswith(service_prefix):
                return match[1].replace(service_host, loopback_host, 1)
            # Host e2e uses different published ports on hosted/manual runners.
            # Local replay owns port 5432; recognize only these literal pairs.
            container_port = f':{POSTGRES_PORT}/'
            published_port = f':{BOARD_E2E_PUBLISHED_POSTGRES_PORT}/'
            if role == 'e2e' and match[2] in {
                    f'postgres://postgres:ci@127.0.0.1:{POSTGRES_PORT}/postgres',
                    f'postgres://postgres:ci@127.0.0.1:{POSTGRES_PORT}/yueboard_e2e?sslmode=disable'}:
                if match[1] == match[2].replace(container_port, published_port, 1):
                    return match[2]
        raise ValueError('unsupported workflow environment expression')

    service = job['services']['postgres']
    if not re.fullmatch(r'mirror\.gcr\.io/library/postgres:18@sha256:[a-f0-9]{64}', service['image']):
        raise ValueError('immutable PostgreSQL 18 service required')
    if service['env'] != {'POSTGRES_PASSWORD': 'ci', 'POSTGRES_DB': 'yueboard_test'}:
        raise ValueError('unexpected disposable service identity')
    if not isinstance(service['options'], str) or not service['options'].strip():
        raise ValueError('数据库健康检查参数格式无效')
    health = shlex.split(service['options'])
    if len(health) != 8 or health[::2] != ['--health-cmd', '--health-interval', '--health-timeout', '--health-retries'] or health[1] != 'pg_isready -U postgres' or any(not re.fullmatch(r'[1-9][0-9]*s', v) for v in (health[3], health[5])) or not re.fullmatch(r'[1-9][0-9]*', health[7]):
        raise ValueError('unsupported PostgreSQL health contract')
    environments = {}
    for role, name in STEPS.items():
        raw = step(name)['env']
        if not isinstance(raw, dict) or not raw or any(
                not re.fullmatch(r'(?:YUEBOARD_[A-Z0-9_]+|CLEAN_PG_DSN)', key) for key in raw):
            raise ValueError('unexpected workflow phase environment key')
        environments[role] = {k: env_value(v, role) for k, v in raw.items()}
    go = step('Set up YueBoard Go')['with']['go-version']
    node_setup = step('Set up Node')['with']
    if (not isinstance(node_setup, dict) or 'node-version' in node_setup
            or node_setup.get('node-version-file') != '.ci-policy/.node-version'):
        raise ValueError('expected the central Node version file')
    version_file = policy / '.node-version'
    if version_file.is_symlink() or not version_file.is_file():
        raise ValueError('缺少有效的 Node 版本文件')
    node = version_file.read_text(encoding='utf-8').strip()
    buf = step('Set up Buf for YueBoard protocol compatibility')['with']
    if not re.fullmatch(r'\d+\.\d+\.\d+', go) or not re.fullmatch(r'24\.\d+\.\d+', node):
        raise ValueError('unsupported compiler version contract')
    if not re.fullmatch(r'\d+\.\d+\.\d+', buf['version']) or not re.fullmatch(r'[a-f0-9]{64}', buf['checksum']):
        raise ValueError('unsupported Buf identity')
    return {'postgres_image': service['image'], 'postgres_health': health, 'environments': environments,
            'go': go, 'node': node, 'buf': buf['version'], 'buf_sha256': buf['checksum']}


def plan(policy: Path, source_sha: str, output: Path) -> list[str]:
    native = subprocess.check_output(['bash', str(policy / 'scripts/plan-build-targets.sh'), 'yueboard', source_sha], text=True, env=planner_environment())
    authorized = subprocess.check_output(['bash', str(policy / 'scripts/authorize-yueboard-build-plan.sh'), '', source_sha, 'false'], input=native, text=True, env=planner_environment())
    value = board_record(authorized)
    rows = value.get('validation_matrix')
    if not isinstance(rows, list) or len(rows) != len(BOARD_ROLES) or any(
            not isinstance(row, dict) or row.get('repo') != 'onesyue/yueboard'
            or row.get('validation') != 'yueboard' or row.get('ref') != source_sha
            or row.get('board_role') not in BOARD_ROLES for row in rows):
        raise ValueError('native Board role matrix identity differs')
    roles = [row['board_role'] for row in rows]
    if len(set(roles)) != len(BOARD_ROLES):
        raise ValueError('native Board role matrix identity differs')
    # Local Board validation only executes the role matrix.
    value['matrix'] = []
    value['has_builds'] = False
    (output / 'targets.json').write_text(json.dumps(value, indent=2) + '\n')
    return roles


def validate_receipt(result: dict, role: str, status: int, source_sha: str, policy_sha: str) -> None:
    expected = {'role': role, 'source': source_sha, 'policy': policy_sha}
    if (not isinstance(result, dict) or any(result.get(k) != v for k, v in expected.items())
            or type(status) is not int or not 0 <= status <= 255
            or type(result.get('exit_code')) is not int or result['exit_code'] != status
            or type(result.get('complete')) is not bool):
        raise ValueError('role lifecycle receipt differs')
    if result['complete']:
        code = result.get('validation_exit_code', status)
        if status == 2 or type(code) is not int or code != status or result.get('infrastructure_errors'):
            raise ValueError('看板角色完成状态与退出码不符')


def run(source: Path, policy: Path, source_sha: str, policy_sha: str, output: Path) -> int:
    checkout(source, 'yueboard', source_sha)
    checkout(policy, 'yueto-ci', policy_sha)
    output.mkdir(parents=True, exist_ok=True)
    roles = plan(policy, source_sha, output)
    contract = workflow_contract(policy)
    registry_env = {key: os.environ[key] for key in ('GHCR_USER', 'GHCR_PASSWORD') if key in os.environ}
    contract['promoted_board_ref'] = subprocess.check_output(
        [sys.executable, str(policy / 'scripts/validate-native-node-contract.py'), 'resolve-yueboard-ref'],
        env=planner_environment() | registry_env, text=True,
    ).strip()
    image = image_from_workflow()
    summary = output / 'execution.json'
    statuses: dict[str, int] = {}
    summary.write_text(json.dumps({'complete': False, 'roles': roles, 'exit_codes': statuses}) + '\n')
    if subprocess.run(['docker', 'image', 'inspect', image], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode:
        subprocess.run(['docker', 'pull', '--platform', 'linux/amd64', image], check=True)
    owner = hashlib.sha256(str(output.resolve()).encode()).hexdigest()
    failures = []
    outcomes = {}
    minimum = int(os.environ.get('CI_CHECK_MIN_FREE_BYTES', '0'))
    if minimum < 0:
        raise ValueError('negative free space threshold')
    for role in roles:
        if shutil.disk_usage(output).free < minimum:
            raise ValueError('infrastructure: insufficient free space before ' + role)
        job = output / role
        job.mkdir()
        job.chmod(0o777)
        (job / 'contract.json').write_text(json.dumps(contract))
        env = {'CI_CHECK_SOURCE': str(source), 'CI_CHECK_POLICY': str(policy), 'CI_CHECK_JOB': str(job),
               'CI_CHECK_SOURCE_SHA': source_sha, 'CI_CHECK_POLICY_SHA': policy_sha, 'BOARD_ROLE': role}
        command = ['docker', 'create', '--platform', 'linux/amd64', '--privileged', '--user', 'runner',
                   '--label', f'ci-check.owner={owner}', '--cidfile', str(job / 'container.cid')]
        for path in (source, policy):
            command += ['-v', f'{path}:{path}:ro']
        command += ['-v', f'{job}:{job}:rw']
        for key, value in env.items():
            command += ['-e', f'{key}={value}']
        command += [image, 'bash', str(policy / 'scripts/ci-check-board-container.sh')]
        log = job / 'role.log'
        statuses[role] = execute_container(command, log, job / 'container.json')
        if not log.is_file() or not log.stat().st_size:
            raise ValueError('role log missing or empty: ' + role)
        result = board_record((job / 'role-result.json').read_text(encoding='utf-8'))
        validate_receipt(result, role, statuses[role], source_sha, policy_sha)
        outcomes[role] = result
        failures.extend(failure_ids(log.read_text(errors='replace'), 'yueboard'))
        summary.write_text(json.dumps({'complete': False, 'roles': roles, 'exit_codes': statuses}) + '\n')
    complete = len(outcomes) == len(roles) and all(row['complete'] for row in outcomes.values())
    unique_failures = list(dict.fromkeys(failures))
    summary.write_text(json.dumps({'complete': complete, 'roles': roles, 'exit_codes': statuses,
                                   'outcomes': outcomes, 'failure_count': len(unique_failures)}) + '\n')
    (output / 'failures.txt').write_text(''.join(s + '\n' for s in unique_failures))
    for diagnostic in unique_failures:
        print(diagnostic)
    return 2 if not complete else int(any(statuses.values()) or bool(failures))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('source', 'policy', 'output'):
        parser.add_argument('--' + name, type=Path, required=True)
    for name in ('source-sha', 'policy-sha'):
        parser.add_argument('--' + name, required=True)
    args = parser.parse_args()
    try:
        return run(args.source.resolve(), args.policy.resolve(), args.source_sha, args.policy_sha, args.output.resolve())
    except (OSError, ValueError, KeyError, ImportError, RecursionError, subprocess.SubprocessError):
        print('ci-check: 看板验证环境、工作流或执行回执无效', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())

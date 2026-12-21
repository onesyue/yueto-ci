"""Run every admitted role in disposable instances of the workflow's image."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from ci_check_failures import node_ids

_CI_LIB = str(Path(__file__).resolve().parent / "lib")
if _CI_LIB not in sys.path:
    sys.path.insert(0, _CI_LIB)
from ci_constants import DOCKER_LIFECYCLE_TIMEOUT_SECONDS, DOCKER_WAIT_TIMEOUT_SECONDS

ROOT = Path(__file__).resolve().parents[1]


def image_from_workflow() -> str:
    import yaml

    try:
        job = yaml.safe_load((ROOT / '.github/workflows/build.yml').read_text())['jobs']['validate']
        image = job['container']['image']
    except (yaml.YAMLError, KeyError, TypeError) as error:
        raise ValueError('workflow must declare one immutable validation toolchain image') from error
    digest = r"ghcr\.io/onesyue/yueops-ci-toolchain@sha256:[a-f0-9]{64}"
    if isinstance(image, str):
        if re.fullmatch(digest, image):
            return image
        match = re.fullmatch(
            r"\$\{\{ matrix.board_role != 'e2e' && '(" + digest + r")' \|\| '' \}\}", image)
        if match:
            return match[1]
    raise ValueError('workflow must declare one immutable validation toolchain image')



def execute_container(command: list[str], log: Path, receipt: Path) -> int:
    """Keep lifecycle calls separate; attaching before start can deadlock Desktop."""
    container = subprocess.check_output(command, text=True).strip()
    if not re.fullmatch(r'[a-f0-9]{64}', container):
        raise ValueError('Docker create returned no exact container identity')
    try:
        receipt.write_text(json.dumps({'container_id': container, 'command': command}, indent=2) + '\n')
        with log.open('w') as handle:
            try:
                subprocess.run(['docker', 'start', container], check=True, stdout=handle,
                               stderr=subprocess.STDOUT, timeout=DOCKER_LIFECYCLE_TIMEOUT_SECONDS)
                status = subprocess.check_output(['docker', 'wait', container], text=True,
                                                 stderr=handle, timeout=DOCKER_WAIT_TIMEOUT_SECONDS).strip()
                if not re.fullmatch(r'[0-9]{1,3}', status) or int(status) > 255:
                    raise ValueError('Docker wait returned an invalid exit code')
                return int(status)
            except subprocess.SubprocessError as error:
                handle.write(f'ci-check infrastructure failure: {error}\n')
                raise
            finally:
                subprocess.run(['docker', 'logs', container], stdout=handle,
                               stderr=subprocess.STDOUT, check=True, timeout=DOCKER_LIFECYCLE_TIMEOUT_SECONDS)
    finally:
        # This exact ID was created by this call, and is retained in its receipt.
        subprocess.run(['docker', 'rm', '--force', container], stdout=subprocess.DEVNULL,
                       check=True, timeout=DOCKER_LIFECYCLE_TIMEOUT_SECONDS)


def read_receipt(path: Path) -> dict:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f'{path.name} must be a regular file')
    try:
        value = json.loads(path.read_text())
    except RecursionError as error:
        raise ValueError('receipt nesting is too deep') from error
    if isinstance(value, dict):
        return value
    raise ValueError(f'{path.name} must be a JSON object')


def _matches(value: object, pattern: str) -> bool:
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def admitted_roles(value: dict) -> list[str]:
    """Keep the planner's role order and append the single controller-owned join."""
    if (value.get('validation_only') is True
            and value.get('mode') == 'none'
            and value.get('non_runtime_only') is True
            and value.get('validation_matrix') == []):
        return []
    if value.get('validation_only') is not True or value.get('mode') != 'sharded':
        raise ValueError('local replay requires the signed validation-only sharded plan')
    matrix = value.get('validation_matrix')
    if not isinstance(matrix, list) or any(
            not isinstance(row, dict) or not isinstance(row.get('validation'), str) for row in matrix):
        raise ValueError('invalid validation matrix')
    roles = [row.get('ops_role') for row in matrix if row['validation'] == 'yueops']
    if any(not _matches(role, r'[a-z0-9-]+') for role in roles):
        raise ValueError('invalid admitted role')
    if 'native' not in roles or 'join' in roles or len(roles) != len(set(roles)):
        raise ValueError('missing or duplicate admitted role')
    return [*roles, 'join']


def execution_status(output: Path) -> tuple[int, dict[str, int], bool]:
    """Read the replay root once per receipt, including partial executions."""
    expected = admitted_roles(read_receipt(output / 'admission.json'))
    summary = read_receipt(output / 'local/execution.json')
    codes = summary.get('exit_codes')
    if (summary.get('roles') != expected or type(summary.get('complete')) is not bool
            or not isinstance(codes, dict) or not codes.keys() <= set(expected)
            or any(type(code) is not int or not 0 <= code <= 255 for code in codes.values())):
        raise ValueError('invalid role execution receipt')
    return len(expected), codes, summary['complete'] and len(codes) == len(expected)


def diagnostic_summary(output: Path) -> dict:
    """Summarize local receipts without exposing role names, paths or log contents."""
    counts = {'expected': 0, 'recorded': 0, 'failed': 0}
    hints = []
    try:
        expected, codes, complete = execution_status(output)
    except (OSError, ValueError):
        hints.append('Check admission.json and local/execution.json for missing or invalid role evidence.')
    else:
        counts.update(expected=expected, recorded=len(codes), failed=sum(code != 0 for code in codes.values()))
        if not complete:
            hints.append('Finish every admitted role and the final join.')
        if counts['failed']:
            hints.append('Inspect the failed role logs.')
        failures = output / 'local/failures.txt'
        try:
            if failures.is_symlink() or not failures.is_file():
                hints.append('Restore local/failures.txt from the replay.')
            elif failures.stat().st_size:
                hints.append('Review failing tests in local/failures.txt.')
        except OSError:
            hints.append('Check permissions on local/failures.txt.')
    return {'check': 'local', 'ok': not hints, 'counts': counts, 'hints': sorted(hints)}


def run(source: Path, board: Path, policy: Path, admission: Path, output: Path, base: str) -> int:
    value = read_receipt(admission)
    expected_roles = admitted_roles(value)
    identity = value.get('identity')
    if (not isinstance(identity, dict)
            or not _matches(value.get('source_revision'), r'[0-9a-f]{40}')
            or not _matches(value.get('board_revision'), r'[0-9a-f]{40}')
            or not _matches(value.get('admission_sha256'), r'[0-9a-f]{64}')
            or not _matches(identity.get('policy_revision'), r'[0-9a-f]{40}')
            or not _matches(identity.get('run_id'), r'[1-9][0-9]*')
            or not _matches(identity.get('run_attempt'), r'[1-9][0-9]*')):
        raise ValueError('invalid admission identity')
    minimum_free = int(os.environ.get('CI_CHECK_MIN_FREE_BYTES', '0'))
    if minimum_free < 0:
        raise ValueError('minimum free disk space must not be negative')
    if not expected_roles:
        output.mkdir(parents=True, exist_ok=True)
        evidence = output / 'evidence'
        evidence.mkdir(exist_ok=True)
        join_env = os.environ | {
            'GITHUB_SHA': identity['policy_revision'],
            'GITHUB_RUN_ID': identity['run_id'],
            'GITHUB_RUN_ATTEMPT': identity['run_attempt'],
            'GITHUB_REPOSITORY': 'onesyue/yueto-ci',
            'RUNNER_OS': 'Linux',
            'RUNNER_ARCH': 'X64',
            'ImageVersion': 'yueops-ci-toolchain',
        }
        joined = subprocess.run(
            [
                sys.executable,
                str(policy / 'scripts/pytest-shards.py'),
                'join',
                '--admission', str(admission),
                '--source', str(source),
                '--evidence', str(evidence),
                '--validation-result', 'skipped',
                '--expected-sha', value['admission_sha256'],
            ],
            env=join_env,
            capture_output=True,
            text=True,
            check=False,
        )
        if joined.returncode != 0:
            raise ValueError(f'non-runtime evidence join failed: {joined.stderr.strip()}')
        (evidence / 'join.json').write_text(joined.stdout)
        (output / 'execution.json').write_text(
            json.dumps({'complete': True, 'roles': [], 'exit_codes': {}, 'non_runtime_only': True}) + '\n'
        )
        (output / 'failures.txt').write_text('')
        print('ci-check: non-runtime-only signed commit verified; 0 container roles needed',
              file=sys.stderr, flush=True)
        return 0
    image = image_from_workflow()
    available = subprocess.run(['docker', 'image', 'inspect', image], stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, check=False)
    if available.returncode:
        subprocess.run(['docker', 'pull', '--platform', 'linux/amd64', image], check=True)
    output.mkdir(parents=True, exist_ok=True)
    evidence = output / 'evidence'
    evidence.mkdir()
    evidence.chmod(0o777)
    common = {
        'CI_CHECK_SOURCE': str(source), 'CI_CHECK_BOARD': str(board), 'CI_CHECK_POLICY': str(policy),
        'CI_CHECK_ADMISSION': str(admission), 'CI_CHECK_SOURCE_SHA': value['source_revision'],
        'CI_CHECK_BOARD_SHA': value['board_revision'], 'CI_CHECK_EVIDENCE': str(evidence),
        'CI_CHECK_ADMISSION_SHA': value['admission_sha256'], 'MIGRATION_BASE': base,
        'GITHUB_SHA': identity['policy_revision'], 'GITHUB_RUN_ID': identity['run_id'],
        'GITHUB_RUN_ATTEMPT': identity['run_attempt'], 'GITHUB_REPOSITORY': 'onesyue/yueto-ci',
        'RUNNER_OS': 'Linux', 'RUNNER_ARCH': 'X64', 'ImageVersion': 'yueops-ci-toolchain',
    }
    failed = False
    failures = []
    statuses = {}
    owner = hashlib.sha256(str(output.resolve()).encode()).hexdigest()
    summary = output / 'execution.json'
    summary.write_text(json.dumps({'complete': False, 'roles': expected_roles, 'exit_codes': statuses}) + '\n')
    for role in expected_roles:
        free = shutil.disk_usage(output).free
        with (output / 'resources.jsonl').open('a') as handle:
            handle.write(json.dumps({'role': role, 'time': time.time(), 'free_bytes': free}) + '\n')
        if free < minimum_free:
            raise ValueError(f'infrastructure: free disk {free} below required {minimum_free} before {role}')
        job = output / role
        job.mkdir()
        job.chmod(0o777)
        env = common | {'OPS_ROLE': role, 'CI_CHECK_JOB': str(job),
                        'CI_CHECK_RESULT': 'failure' if failed else 'success'}
        command = ['docker', 'create', '--platform', 'linux/amd64',
                   '--privileged', '--user', 'runner', '--label', f'ci-check.owner={owner}',
                   '--cidfile', str(job / 'container.cid')]
        # The role has its own nested daemon. Never mount the shared host socket.
        # The same paths are visible to fixtures and their private Docker daemon.
        for path in (source, board, policy, admission):
            command += ['-v', f'{path}:{path}:ro']
        command += ['-v', f'{output}:{output}:rw']
        for key, val in env.items():
            command += ['-e', f'{key}={val}']
        command += [image, 'bash', str(policy / 'scripts/ci-check-container.sh')]
        print(f'ci-check: role {role}', file=sys.stderr, flush=True)
        log = job / 'role.log'
        status = execute_container(command, log, job / 'container.json')
        statuses[role] = status
        summary.write_text(json.dumps({'complete': False, 'roles': expected_roles, 'exit_codes': statuses}) + '\n')
        text = log.read_text(errors='replace')
        failures.extend(node_ids(text))
        if status:
            failed = True
            print(f'ci-check: {role} failed ({status}); {log}', file=sys.stderr)
            print('\n'.join(text.splitlines()[-12:]), file=sys.stderr)
    summary.write_text(json.dumps({'complete': True, 'roles': expected_roles, 'exit_codes': statuses}) + '\n')
    failures = list(dict.fromkeys(failures))
    (output / 'failures.txt').write_text(''.join(item + '\n' for item in failures))
    for item in failures:
        print(item)
    return 1 if failed or failures else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('source', 'board', 'policy', 'admission', 'output', 'base'):
        parser.add_argument('--' + name, required=True)
    args = parser.parse_args()
    try:
        return run(Path(args.source).resolve(), Path(args.board).resolve(), Path(args.policy).resolve(),
                   Path(args.admission).resolve(), Path(args.output).resolve(), args.base)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f'ci-check: {error}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())

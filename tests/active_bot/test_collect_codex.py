"""Exercise the collector's process supervision with synthetic inference."""
import fcntl
import json
import os
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager
from datetime import datetime
from pathlib import Path
from threading import Event

import pytest
import requests

from hanset_active.collect import CollectError, codex_exec, codex_profile, private_io, runtime, service
from hanset_active.collect.deepseek import DeepSeek, OUTPUT_TOKENS_PER_ITEM, Policy, QWEN_RESUMES_AT
from hanset_active.collect.scheduled import Scheduled
from hanset_active.collect.schedules import JOBS
from hanset_active.collect.service import run_ingest, run_web
from hanset_active.collect.store import connect_readonly, read_claims
from hanset_active.collect.ground import bounded_text
from hanset_active.collect.web_extraction import answer_batch, page_text
from hanset_active.db import connect as active_connect
from hanset_active.util.timeutil import FakeClock
from tests.active_bot.test_collect_deepseek import (
    HOURS, KEY, Response, Session, _envelope, _hours_value, _qwen_key_file, _state, healthy, usage,
)
from tests.active_bot.test_collect_ingest import _batch, _clock, _settings, _watch
from tests.active_bot.test_collect_rules_fallback import MATCHING_PAGE
from tests.active_bot.test_collect_web import WebModel, _fake_workset, _hours_answer

VALID = {'items': [{'index': 0, 'claims': [{'field': 'hours', 'quote': HOURS, 'value': _hours_value()}]}]}
LOG_MARKER = 'FIXTURE_RAW_TRACE'
AUTH_MARKER = 'fixture-local-auth'
PROCESS_TEST_TIMEOUT = 60


def _events(answer):
    return [
        {'type': 'item.completed', 'item': {'type': 'error', 'message': LOG_MARKER}},
        {'type': 'thread.started', 'thread_id': LOG_MARKER},
        {'type': 'turn.started'},
        {'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'intermediate'}},
        {'type': 'item.completed', 'item': {'type': 'reasoning', 'text': LOG_MARKER}},
        {'type': 'item.completed', 'item': {'type': 'agent_message', 'text': json.dumps(answer)}},
        {'type': 'item.completed', 'item': {'type': 'error', 'message': LOG_MARKER}},
        {'type': 'turn.completed', 'usage': {'input_tokens': 42, 'output_tokens': 12,
                                            'cached_input_tokens': 9, 'reasoning_output_tokens': 3,
                                            'unknown': LOG_MARKER}},
    ]


def _cli(path, body):
    path.write_text(f'#!{sys.executable}\nimport json, os, sys, time\nfrom pathlib import Path\n{body}\n')
    path.chmod(0o700)
    return path


def _print_events(answer):
    return f'for event in {_events(answer)!r}: print(json.dumps(event))'


@pytest.fixture
def fake(tmp_path, monkeypatch):
    monkeypatch.delenv('HANSET_COLLECT_DISABLE_CODEX')
    monkeypatch.delenv('CODEX_API_KEY', raising=False)
    monkeypatch.delenv('OPENAI_API_KEY', raising=False)
    auth = tmp_path / 'auth'
    auth.mkdir()
    (auth / 'auth.json').write_text(AUTH_MARKER)
    (auth / '.env').write_text(f'TMPDIR={auth}\nRUST_LOG=trace\n')
    monkeypatch.setenv('CODEX_HOME', str(auth))
    adapter_class = codex_exec.CodexExec

    def install(body='', *, answer=VALID, timeout=3, verify=False):
        prefix = '''
assert sys.argv[1] == 'exec' or sys.argv[1] == '--version'
assert 'DEEPSEEK_API_KEY' not in os.environ
assert 'HANSET_QWEN_KEY_FILE' not in os.environ
assert not list(Path.cwd().iterdir())
'''
        if '--version' not in body:
            prefix += f'''
codex_home = Path(os.environ['CODEX_HOME'])
assert codex_home != Path({str(auth)!r})
assert codex_home.stat().st_mode & 0o777 == 0o700
assert {{path.name for path in codex_home.iterdir()}} == {{'auth.json', 'auth.lock'}}
assert (codex_home / 'auth.json').samefile(Path({str(auth)!r}, 'auth.json'))
assert (codex_home / 'auth.lock').samefile(Path({str(auth)!r}, 'auth.lock'))
assert (codex_home / 'auth.json').read_text() == {AUTH_MARKER!r}
assert Path(os.environ['TMPDIR']) == codex_home.parent / 'tmp'
assert os.environ['RUST_LOG'] == 'off'
assert 'OPENAI_API_KEY' not in os.environ and 'CODEX_API_KEY' not in os.environ
assert sys.argv[sys.argv.index('--model') + 1] == 'gpt-6.2-sol'
assert 'model_reasoning_effort="high"' in sys.argv
assert sys.argv[-1] == '-'
prompt = sys.stdin.read()
assert '\\n\\n' in prompt
print({LOG_MARKER!r}, file=sys.stderr)
'''
        code = body + '\n' + _print_events(answer)
        executable = _cli(tmp_path / 'fake-codex', prefix + code)
        adapter = adapter_class(executable=executable, timeout=timeout, verify=verify)
        monkeypatch.setattr(codex_exec, 'CLI', executable)
        monkeypatch.setattr(codex_exec, 'CodexExec', lambda: adapter)
        return adapter

    return install


def _costs(active_dir):
    with closing(sqlite3.connect(active_dir / 'collect-runtime.sqlite3')) as db:
        assert _wait_for(lambda: db.execute(
            "SELECT 1 FROM model_usage WHERE exported=0 AND outcome!='dispatched' LIMIT 1"
        ).fetchone() is None)
    return [json.loads(line) for line in (active_dir / 'costs' / 'usage.jsonl').read_text().splitlines()]


def _clock_at(value):
    return FakeClock(datetime.fromisoformat(value))


def _wait_for(check, timeout=5):
    deadline = time.monotonic() + timeout
    while True:
        result = check()
        if result or time.monotonic() >= deadline:
            return result
        time.sleep(0.02)


def test_profile_disables_host_skill_and_mcp_controls(tmp_path):
    args = codex_profile.profile(codex_exec.CLI, tmp_path)
    settings = {value for flag, value in zip(args, args[1:]) if flag == '-c'}
    assert {'skills.include_instructions=false', 'cloud.skills.enabled=false',
            'orchestrator.mcp.enabled=false'} <= settings


def test_pinned_cli_isolation_against_loopback(tmp_path):
    _require_native_cli()
    root = private_io.directory(tmp_path / 'fixture')

    def run(command, cwd, env, prompt, timeout):
        codex_home = Path(env['CODEX_HOME'])
        assert (root / 'auth' / '.env').is_file()
        assert codex_home.parent == root and codex_home != root / 'auth'
        assert not (codex_home / '.env').exists()
        assert (codex_home / 'auth.json').samefile(root / 'auth' / 'auth.json')
        assert (codex_home / 'auth.lock').samefile(root / 'auth' / 'auth.lock')
        result = subprocess.run(command, cwd=cwd, env=env, input=prompt, timeout=timeout,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        return result.stdout, result.returncode

    assert codex_profile.verify(codex_exec.CLI, root, run, codex_exec.decode_events)


def _require_native_cli():
    if sys.platform != 'linux' or not codex_exec.CLI.is_file():
        pytest.skip('pinned collector CLI on Linux is required')
    try:
        installed = subprocess.run([str(codex_exec.CLI), '--version'], stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        installed = b''
    if installed != codex_profile.VERSION:
        pytest.skip('installed collector CLI version differs from the pinned version')


def _native_flock_waiter(process_group, info):
    for line in Path('/proc/locks').read_text().splitlines():
        fields = line.split()
        if fields[1:5] != ['->', 'FLOCK', 'ADVISORY', 'WRITE']:
            continue
        pid = int(fields[5])
        major, minor, inode = fields[6].split(':')
        if (int(major, 16), int(minor, 16), int(inode)) != (
                os.major(info.st_dev), os.minor(info.st_dev), info.st_ino):
            continue
        try:
            if (os.getpgid(pid) == process_group
                    and Path(os.readlink(f'/proc/{pid}/exe')).name == 'codex'):
                return pid
        except (FileNotFoundError, ProcessLookupError):
            pass
    return None


@pytest.mark.parametrize('existing', [False, True])
def test_pinned_cli_shares_operator_credential_lock(tmp_path, existing):
    _require_native_cli()
    operator = private_io.directory(tmp_path / 'operator')
    launch = private_io.directory(tmp_path / 'launch')
    auth = operator / 'auth.json'
    original = {'OPENAI_API_KEY': 'synthetic-original'}
    private_io.replace(auth, private_io.json_bytes(original))
    operator_lock = operator / 'auth.lock'
    if existing:
        private_io.replace(operator_lock, b'fixture lock contents')
        previous_inode = operator_lock.stat().st_ino

    codex_profile.profile(codex_exec.CLI, launch)
    env = codex_profile.environment(launch, operator, {})
    home = Path(env['CODEX_HOME'])
    private_lock = home / 'auth.lock'
    private_auth = home / 'auth.json'
    assert private_auth.is_symlink() and private_auth.samefile(auth)
    assert private_lock.is_symlink() and private_lock.samefile(operator_lock)
    info = operator_lock.stat()
    assert stat.S_IMODE(info.st_mode) == 0o600
    if existing:
        assert info.st_ino == previous_inode
        assert operator_lock.read_bytes() == b'fixture lock contents'

    version = subprocess.check_output([codex_exec.CLI, '--version'], env=env, cwd=launch / 'work', timeout=5)
    assert version.strip() == codex_profile.VERSION
    command = [codex_exec.CLI, '-c', 'cli_auth_credentials_store="file"', 'login', '--with-api-key']
    for direction, (held_lock, login_home) in enumerate(((operator_lock, home), (private_lock, operator))):
        new_value = f'synthetic-updated-{direction}'
        with held_lock.open('r+b') as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            login = subprocess.Popen(command, env={**env, 'CODEX_HOME': str(login_home)}, cwd=launch / 'work',
                                     stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, start_new_session=True)
            try:
                with login.stdin as stdin:
                    stdin.write(new_value.encode() + b'\n')
                assert _wait_for(lambda: _native_flock_waiter(login.pid, info)), 'native login never waited on auth.lock'
                assert json.loads(auth.read_bytes()) == original
                fcntl.flock(held, fcntl.LOCK_UN)
                assert login.wait(timeout=5) == 0
            finally:
                if login.poll() is None:
                    os.killpg(login.pid, signal.SIGKILL)
                    login.wait(timeout=5)
        original = json.loads(auth.read_bytes())
        assert original['OPENAI_API_KEY'] == new_value
        assert private_auth.is_symlink() and private_auth.samefile(auth)
        assert json.loads(private_auth.read_bytes()) == original
        assert private_lock.samefile(operator_lock) and operator_lock.stat().st_ino == info.st_ino


REROUTE = {'type': 'item.completed', 'item': {'type': 'error', 'message': 'model rerouted: sol -> other'}}


@pytest.mark.parametrize('event', [
    {'type': 'item.completed', 'item': {'type': 'command_execution'}},
    {'type': 'turn.failed', 'error': {'message': LOG_MARKER}},
    {'type': 'error', 'message': LOG_MARKER},
])
def test_decoder_rejects_unexpected_events_but_keeps_unique_usage(event):
    events = _events(VALID)
    events.insert(-1, event)
    text, usage, reason = codex_exec.decode_events(b''.join(private_io.json_bytes(item) for item in events))
    assert text is None and reason == 'model_transport'
    assert usage['prompt'] == 42 and usage['completion'] == 12


def test_decoder_discards_ambiguous_completion_usage():
    events = _events(VALID)
    events[-1:-1] = [REROUTE, {'type': 'turn.completed', 'usage': {'input_tokens': 1}}]
    assert codex_exec.decode_events(b''.join(private_io.json_bytes(item) for item in events)) == (
        None, {}, 'model_transport')


@pytest.mark.parametrize('explicit_ids', [False, True], ids=['ordered', 'explicit'])
def test_decoder_excludes_later_turn_usage_after_reroute(explicit_ids):
    first = {'turn_id': 'first'} if explicit_ids else {}
    second = {'turn_id': 'second'} if explicit_ids else {}
    events = [
        {'type': 'thread.started', 'thread_id': 'thread'},
        {'type': 'turn.started', **first},
        REROUTE,
        {'type': 'turn.failed', **first},
        {'type': 'turn.started', **second},
        {'type': 'turn.completed', 'usage': {'input_tokens': 42, 'output_tokens': 12,
                                             'cost': 0.05, 'currency': 'USD'}, **second},
    ]
    assert codex_exec.decode_events(b''.join(map(private_io.json_bytes, events))) == (None, {}, 'model_transport')


@pytest.mark.parametrize('explicit_start', [True, False], ids=['second-start', 'completion-only'])
@pytest.mark.parametrize('identity', ['turn_id', 'thread_id'])
def test_reroute_never_attributes_later_turn_usage(explicit_start, identity):
    events = [
        {'type': 'thread.started'},
        {'type': 'turn.started'},
        {**REROUTE, identity: 'first'},
        {'type': 'turn.failed'},
    ]
    if explicit_start:
        events.append({'type': 'turn.started', identity: 'second'})
    events.append({'type': 'turn.completed', identity: 'second',
                   'usage': {'input_tokens': 42, 'output_tokens': 12, 'cost': 0.05, 'currency': 'USD'}})
    assert codex_exec.decode_events(b''.join(map(private_io.json_bytes, events))) == (None, {}, 'model_transport')


@pytest.mark.parametrize('turn_id', ['first', 'second'])
def test_decoder_uses_failed_turn_identity_after_idless_start(turn_id):
    events = [
        {'type': 'thread.started'},
        {'type': 'turn.started'},
        REROUTE,
        {'type': 'turn.failed', 'turn_id': 'first'},
        {'type': 'turn.completed', 'turn_id': turn_id,
         'usage': {'input_tokens': 42, 'output_tokens': 12, 'cost': 0.05, 'currency': 'USD'}},
    ]
    text, usage, reason = codex_exec.decode_events(b''.join(map(private_io.json_bytes, events)))
    assert text is None and reason == 'model_transport'
    if turn_id == 'first':
        assert (usage['prompt'], usage['completion'], usage['cost'], usage['currency']) == (42, 12, 0.05, 'USD')
    else:
        assert usage == {}


@pytest.mark.parametrize('sanitize', [bounded_text, page_text])
def test_redacts_codex_environment_credentials(monkeypatch, sanitize):
    monkeypatch.setenv('CODEX_API_KEY', 'synthetic-codex-environment')
    monkeypatch.setenv('OPENAI_API_KEY', 'synthetic-openai-environment')
    assert sanitize('Hours synthetic-codex-environment synthetic-openai-environment') == 'Hours [token] [token]'


@pytest.mark.parametrize('case,outcome,reported,cost_fields', [
    ('accepted', 'ok', {'cost': 0.125, 'currency': 'USD'}, ('provider_reported', 0.125, 'USD')),
    ('invalid', 'model_invalid', {'currency': 'USD'}, ('unknown', None, None)),
    ('rerouted', 'model_transport', {'cost': 17, 'currency': 'KRW'}, ('provider_reported', 17, 'KRW')),
    ('nonzero', 'model_transport', {'cost': 0.25, 'currency': 'USD'}, ('provider_reported', 0.25, 'USD')),
    ('nonzero-invalid-cost', 'model_transport', {'cost': 1, 'currency': LOG_MARKER}, ('unknown', None, None)),
    ('timeout-closed', 'model_timeout', {'cost': 0.05, 'currency': 'USD'}, ('provider_reported', 0.05, 'USD')),
    ('timeout-truncated', 'model_timeout', {}, ('unknown', None, None)),
])
def test_completed_codex_turn_records_usage_on_either_outcome(
        tmp_path, monkeypatch, fake, caplog, capfd, case, outcome, reported, cost_fields):
    answer = {'items': [], 'extra': AUTH_MARKER} if case == 'invalid' else VALID
    if case == 'rerouted':
        answer = {'items': [{'index': 0, 'claims': []}]}
    events = _events(answer)
    events[-1]['usage'].update(reported, cache_write_input_tokens=2, unknown=AUTH_MARKER)
    if case == 'rerouted':
        events[-1:-1] = [REROUTE, {'type': 'item.completed', 'item': {'type': 'command_execution'}}]
        _qwen_key_file(tmp_path, monkeypatch, eligible=False)
    nonzero = case.startswith('nonzero')
    if nonzero:
        events[-1]['usage'].update(cached_input_tokens=2**63, reasoning_output_tokens=True)
        events.append({'type': 'error', 'message': LOG_MARKER})
    lines = [private_io.json_bytes(event).decode() for event in events]
    if case.startswith('timeout'):
        if case == 'timeout-truncated':
            lines.pop()
        lines.append('{"type":"turn.completed","usage":{"output_tokens":99')
        close_stdout = '\nos.close(sys.stdout.fileno())' if case == 'timeout-closed' else ''
        tail = f'sys.stdout.flush(){close_stdout}\ntime.sleep(20)'
    else:
        tail = f'sys.exit({9 if nonzero else 0})'
    fake(f'sys.stdout.write({"".join(lines)!r})\n{tail}', timeout=1 if case.startswith('timeout') else 3)
    state = _state(tmp_path, FakeClock(QWEN_RESUMES_AT))
    qwen = WebModel(lambda items, _: _hours_answer(items))
    with DeepSeek(state, qwen_session=qwen) as router:
        claims, _, reason = next(answer_batch(router, [{'text': HOURS, 'offset': 0}]))
    if case in ('accepted', 'rerouted'):
        claim, = claims
        assert claim['quote'] == HOURS and reason is None
    else:
        assert not claims and reason == outcome
    assert len(qwen.calls) == int(case == 'rerouted')
    expected_tokens = OUTPUT_TOKENS_PER_ITEM if case == 'timeout-truncated' else 12
    assert state.data['budgets']['output_tokens'] == expected_tokens + (20 if case == 'rerouted' else 0)

    costs = _costs(state.active_dir)
    assert [(row['provider'], row['outcome']) for row in costs] == (
        [('codex', outcome), ('qwen', 'ok')] if case == 'rerouted' else [('codex', outcome)])
    fields = ('provider', 'model', 'outcome', 'prompt_tokens', 'completion_tokens', 'cached_input_tokens',
              'cache_write_input_tokens', 'reasoning_output_tokens', 'cost_basis', 'cost_amount', 'cost_currency')
    cached, reasoning = (None, None) if nonzero else (9, 3)
    tokens = (None,) * 5 if case == 'timeout-truncated' else (42, 12, cached, 2, reasoning)
    expected = ('codex', 'sol62-high', outcome, *tokens, *cost_fields)
    assert tuple(costs[0][key] for key in fields) == expected
    with closing(runtime.connect(state.active_dir)) as db:
        assert db.execute(f'SELECT {",".join(fields)} FROM model_usage WHERE provider=?', ('codex',)).fetchall() == [
            expected]

    captured = caplog.text + ''.join(capfd.readouterr())
    costs_dir = state.active_dir / 'costs'
    for marker in (LOG_MARKER, AUTH_MARKER, 'model rerouted:'):
        assert marker not in captured
        for path in (costs_dir / 'usage.jsonl', state.active_dir / 'collect-runtime.sqlite3'):
            assert marker.encode() not in path.read_bytes()


def test_timeout_with_stdout_open_preserves_buffered_usage(tmp_path, fake, caplog, capfd):
    pid_file = tmp_path / 'cli-pid'
    events = _events(VALID)
    events[-1]['usage'].update(cost=0.05, currency='USD', unknown=AUTH_MARKER)
    cli = fake(f'''
for event in {events!r}:
    print(json.dumps(event), flush=True)
Path({str(pid_file)!r}).write_text(str(os.getpid()))
time.sleep(20)
''', timeout=1)
    state = _state(tmp_path)

    def validate(_):
        pytest.fail('A timed-out CLI answer must not reach validation')

    with pytest.raises(CollectError, match='^model_timeout$'):
        cli.complete(state, '[]', 'fixture', 20, validate)
    assert not Path('/proc', pid_file.read_text()).exists()

    fields = ('provider', 'model', 'outcome', 'prompt_tokens', 'completion_tokens', 'cost_amount', 'cost_currency')
    expected = ('codex', 'sol62-high', 'model_timeout', 42, 12, 0.05, 'USD')
    ledger = state.active_dir / 'collect-runtime.sqlite3'
    with closing(sqlite3.connect(ledger)) as db:
        assert db.execute(f'SELECT {",".join(fields)} FROM model_usage').fetchall() == [expected]
    row, = _costs(state.active_dir)
    assert tuple(row[key] for key in fields) == expected
    captured = caplog.text + ''.join(capfd.readouterr())
    exported = (state.active_dir / 'costs' / 'usage.jsonl').read_bytes()
    for marker in (AUTH_MARKER, LOG_MARKER):
        assert marker not in captured
        assert marker.encode() not in ledger.read_bytes()
        assert marker.encode() not in exported


@pytest.mark.parametrize('mode,hour', [('web', '04'), ('daily_collect', '04'), ('wide_collect', '05')])
def test_seeded_balance_hold_routes_web_to_codex_and_grounds(tmp_path, monkeypatch, fake, caplog, capsys,
                                                           mode, hour):
    fake()
    monkeypatch.setenv('DEEPSEEK_API_KEY', KEY)
    settings, path, *_ = _fake_workset(tmp_path, monkeypatch, 1, source=lambda _: HOURS + ' ' + MATCHING_PAGE)
    clock = _clock_at(f'2026-11-27T{hour}:15:00+09:00')
    with closing(runtime.connect(settings.active_dir)) as db:
        runtime.remember_health(db, 'deepseek', clock, 'insufficient_balance')
    deepseek = Session()
    if mode == 'web':
        result = run_web(settings, targets_path=path, clock=clock, session=deepseek, testing=True)
    else:
        active_connect(settings.active_dir / 'active.sqlite3').close()
        monkeypatch.delenv('HANSET_AUTO_PUBLISH', raising=False)
        monkeypatch.setattr(requests.Session, 'get', deepseek.get)
        monkeypatch.setattr(requests.Session, 'post', deepseek.post)
        job = Scheduled(tmp_path, settings, clock, testing=True)
        with ExitStack() as stack:
            paths = (job.stamps / f'{mode}.lock', *job.payload_paths(mode))
            fds = [stack.enter_context(private_io.lock(path)) for path in paths]
            assert job.payload(mode, JOBS[mode].latest(clock.now()), fds)
        result = json.loads(capsys.readouterr().out)
    assert result['success'] and result['collected']
    assert result['provider'] == {'codex': 1}
    assert result['deepseek_skipped'] == 'insufficient_balance'
    assert not deepseek.probes and not deepseek.calls
    with closing(connect_readonly(settings.data_dir)) as db:
        claim, = read_claims(db)
        assert claim['quote'] == (HOURS if mode == 'web' else '')
        assert claim['evidence_origin'] == 'web_verbatim'
        assert claim['value'] == _hours_value()
        assert db.execute('SELECT disposition FROM receipts').fetchone()[0] == 'applied'
    row, = _costs(settings.active_dir)
    assert row['dispatched_at'] == f'2026-11-27T{hour}:15:00+09:00'
    assert row['attempt_id'] == 1 and row['input_chars'] > 0
    assert row['max_output_tokens'] is None
    assert row['estimated_output_tokens'] == OUTPUT_TOKENS_PER_ITEM
    assert [row[key] for key in ('provider', 'model', 'outcome', 'prompt_tokens', 'completion_tokens',
                                 'cached_input_tokens', 'reasoning_output_tokens')] == [
        'codex', 'sol62-high', 'ok', 42, 12, 9, 3]
    assert row['cost_basis'] == 'unknown' and row['cost_amount'] is row['cost_currency'] is None
    assert LOG_MARKER not in caplog.text and AUTH_MARKER not in caplog.text
    for path in (settings.active_dir / 'costs' / 'usage.jsonl', settings.active_dir / 'collect-runtime.sqlite3'):
        assert LOG_MARKER.encode() not in path.read_bytes() and AUTH_MARKER.encode() not in path.read_bytes()


@pytest.mark.parametrize('legacy_health', [False, True])
@pytest.mark.parametrize('use_qwen', [False, True])
def test_malformed_probe_and_cached_hold_allow_extraction_fallback(tmp_path, monkeypatch, fake,
                                                                  legacy_health, use_qwen):
    fake('sys.exit(2)' if use_qwen else '')
    monkeypatch.setenv('DEEPSEEK_API_KEY', KEY)
    _qwen_key_file(tmp_path, monkeypatch, eligible=False)
    state = _state(tmp_path, FakeClock(QWEN_RESUMES_AT))
    if legacy_health:
        with closing(runtime.connect(state.active_dir)) as db:
            runtime.remember_health(db, 'deepseek', state.clock, 'invalid')
    session = Session(probe=Response(200, b'{"balance_infos":[]}'))
    qwen = Session(_envelope(VALID))
    with DeepSeek(state, session=session, qwen_session=qwen) as router:
        for _ in range(2):
            assert router.ask([{'text': HOURS}], policy=Policy.EXTRACTION) == VALID
    assert len(session.probes) == 1 and not session.calls
    assert len(qwen.calls) == (2 if use_qwen else 0)
    attempts = [('codex', 'model_transport'), ('qwen', 'ok')] if use_qwen else [('codex', 'ok')]
    assert [(row[0], row[3]) for row in usage(tmp_path)] == [('deepseek', 'unavailable')] + attempts * 2
    if use_qwen:
        qwen_cost = _costs(state.active_dir)[-1]
        assert qwen_cost['max_output_tokens'] == OUTPUT_TOKENS_PER_ITEM
        assert 'estimated_output_tokens' not in qwen_cost


@pytest.mark.parametrize('status,hold', [(402, 'insufficient_balance'), (401, 'auth')])
def test_completion_failure_records_health_and_reuses_hold(tmp_path, monkeypatch, fake, status, hold):
    fake()
    monkeypatch.setenv('DEEPSEEK_API_KEY', KEY)
    state = _state(tmp_path)
    session = Session(Response(status, b'{}'), probe=healthy())
    with DeepSeek(state, session=session) as router:
        for _ in range(2):
            assert router.ask([{'text': HOURS}], policy=Policy.EXTRACTION) == VALID
    assert len(session.probes) == len(session.calls) == 1
    assert [row[3] for row in usage(tmp_path)] == ['healthy', f'model_{hold}', 'ok', 'ok']
    with closing(runtime.connect(state.active_dir)) as db:
        assert runtime.health(db, 'deepseek', state.clock) == hold


class Sequenced(Session):
    def __init__(self, *, probes, completions):
        super().__init__()
        self.probe_results = iter(probes)
        self.completion_results = iter(completions)

    def get(self, *args, **kwargs):
        self.probe = next(self.probe_results)
        return super().get(*args, **kwargs)

    def post(self, *args, **kwargs):
        result = next(self.completion_results)
        self.error, self.response = (result, None) if isinstance(result, Exception) else (None, result)
        return super().post(*args, **kwargs)


@pytest.mark.parametrize('probe_failure,probe_outcome', [
    (requests.Timeout(), 'timeout'),
    (Response(429, b'{"error":{"code":"service_unavailable"}}'), 'rate_limited'),
])
def test_probe_and_completion_retry_recover_and_ignore_legacy_health(tmp_path, monkeypatch,
                                                                   probe_failure, probe_outcome):
    monkeypatch.setenv('DEEPSEEK_API_KEY', KEY)
    state = _state(tmp_path)
    with closing(runtime.connect(state.active_dir)) as db:
        runtime.remember_health(db, 'deepseek', state.clock, 'rate_limited')
    session = Sequenced(probes=[probe_failure, healthy()],
                        completions=[Response(429, b'{"error":{"code":"service_unavailable"}}'), _envelope(VALID)])
    with DeepSeek(state, session=session) as router:
        assert router.ask([{'text': HOURS}], policy=Policy.EXTRACTION) == VALID
    assert [row[3] for row in usage(tmp_path)] == [probe_outcome, 'healthy', 'model_rate_limited', 'ok']
    with closing(runtime.connect(state.active_dir)) as db:
        assert runtime.health(db, 'deepseek', state.clock) == 'healthy'


def test_second_transient_failure_wins_and_ranking_keeps_own_single_attempt(tmp_path, monkeypatch, fake):
    fake()
    monkeypatch.setenv('DEEPSEEK_API_KEY', KEY)
    state = _state(tmp_path)
    session = Sequenced(probes=[healthy()], completions=[requests.Timeout(), Response(429, b'{}'),
                                                        requests.ConnectionError()])
    with DeepSeek(state, session=session) as router:
        with pytest.raises(CollectError, match='^model_timeout$'):
            router.ask({'groups': []}, policy=Policy.RANKING)
        with closing(runtime.connect(state.active_dir)) as db:
            assert runtime.health(db, 'deepseek', state.clock) == 'healthy'
        for _ in range(2):
            assert router.ask([{'text': HOURS}], policy=Policy.EXTRACTION) == VALID
    assert len(session.probes) == 1 and len(session.calls) == 3
    assert [row[3] for row in usage(tmp_path)] == ['healthy', 'model_timeout', 'model_rate_limited',
                                                'model_transport', 'ok', 'ok']
    with closing(runtime.connect(state.active_dir)) as db:
        assert runtime.health(db, 'deepseek', state.clock) == 'confirmed_transport'


@pytest.mark.parametrize('policy', list(Policy))
def test_qwen_eligibility_exactly_at_kst_cutoff(tmp_path, monkeypatch, policy):
    _qwen_key_file(tmp_path, monkeypatch, eligible=False)
    state = _state(tmp_path, _clock_at('2026-12-11T23:59:59+09:00'))
    qwen = Session(_envelope(VALID))
    with DeepSeek(state, qwen_session=qwen) as router:
        with pytest.raises(CollectError, match='^missing_credentials$'):
            router.ask([{'text': HOURS}], policy=policy)
        assert not qwen.calls
        state.clock.sleep(1)
        assert state.clock.now() == QWEN_RESUMES_AT
        assert router.ask([{'text': HOURS}], policy=policy) == VALID
    assert len(qwen.calls) == 1


@pytest.mark.parametrize('held', [False, True])
@pytest.mark.parametrize('qwen_status,qwen_reason', [
    (None, None), (401, 'model_auth'), (503, 'model_transport'), (200, 'model_invalid'),
])
def test_mixed_failures_preserve_web_disposition(tmp_path, monkeypatch, fake, held, qwen_status, qwen_reason):
    fake('time.sleep(20)', timeout=0.15)
    _qwen_key_file(tmp_path, monkeypatch, eligible=False)
    monkeypatch.setenv('DEEPSEEK_API_KEY', KEY)
    settings, path, (url,), *_ = _fake_workset(tmp_path, monkeypatch, 1, source=lambda _: MATCHING_PAGE)
    clock = _clock_at('2026-11-27T04:15:00+09:00') if qwen_status is None else FakeClock(QWEN_RESUMES_AT)
    if held:
        with closing(runtime.connect(settings.active_dir)) as db:
            runtime.remember_health(db, 'deepseek', clock, 'insufficient_balance')
    # An HTTP 402 takes precedence over a conflicting error code in the body.
    deepseek = Session(Response(402, b'{"error":{"code":"invalid_api_key"}}'), probe=healthy())
    qwen = Session(_envelope({'items': []}) if qwen_status == 200 else Response(qwen_status or 401, b'{}'))
    result = run_web(settings, targets_path=path, clock=clock, testing=True, session=deepseek, qwen_session=qwen)

    assert len(deepseek.probes) == len(deepseek.calls) == int(not held)
    assert len(qwen.calls) == int(qwen_status is not None)
    attempts = [] if held else [('deepseek', 'probe', 'healthy'),
                                ('deepseek', 'completion', 'model_insufficient_balance')]
    attempts.append(('codex', 'completion', 'model_timeout'))
    if qwen_status is not None:
        attempts.append(('qwen', 'completion', qwen_reason))
    costs = _costs(settings.active_dir)
    assert [(row['provider'], row['kind'], row['outcome']) for row in costs] == attempts
    assert [row['model'] for row in costs if row['provider'] == 'codex'] == ['sol62-high']
    pending = (held and qwen_status is not None) or qwen_reason == 'model_invalid'
    reason = qwen_reason if pending else 'model_insufficient_balance'
    assert (result['state'], result['reason']) == ('partial', reason)
    assert result['counts']['pending'] == int(pending)
    assert result['counts']['rules_fallback'] == int(not pending)
    disposition = 'pending_extraction' if pending else 'rules_only'
    assert [page['disposition'] for page in result['pages'] if page['url'] == url] == [disposition]
    with closing(connect_readonly(settings.data_dir)) as db:
        assert [row[0] for row in db.execute('SELECT disposition FROM receipts')] == (
            [] if pending else ['rules_only'])
    with closing(runtime.connect(settings.active_dir)) as db:
        assert db.execute('SELECT reason FROM extraction_retries').fetchall() == [(reason,)]


@pytest.mark.parametrize('bad_half', [False, True])
def test_balance_hold_invalid_codex_indexes_split_web_batch_once(tmp_path, monkeypatch, fake, bad_half):
    batches = tmp_path / 'batch-sizes'
    invalid_events = {size: _events({'items': [{'index': 5 + index, 'claims': []} for index in range(size)]})
                      for size in (1, 2)}
    fake(fr'''
items = json.loads(prompt.split('\n\n', 1)[1])
with Path({str(batches)!r}).open('a') as log:
    log.write(str(len(items)) + '\n')
if len(items) == 2 or ({bad_half!r} and 'fixture page 1' in items[0]['text']):
    for event in {invalid_events!r}[len(items)]:
        print(json.dumps(event))
    sys.exit(0)
''')
    monkeypatch.setenv('DEEPSEEK_API_KEY', KEY)
    _qwen_key_file(tmp_path, monkeypatch, eligible=False)
    settings, path, urls, *_ = _fake_workset(
        tmp_path, monkeypatch, 2, source=lambda n: f'{HOURS}. {MATCHING_PAGE} fixture page {n}')
    clock = _clock_at('2026-11-27T04:15:00+09:00')
    with closing(runtime.connect(settings.active_dir)) as db:
        runtime.remember_health(db, 'deepseek', clock, 'insufficient_balance')
    deepseek, qwen = Session(), Session()
    result = run_web(settings, targets_path=path, clock=clock, testing=True, session=deepseek, qwen_session=qwen)

    assert batches.read_text().splitlines() == ['2', '1', '1']
    assert not deepseek.probes and not deepseek.calls and not qwen.calls
    assert result['provider'] == {'codex': 3}
    assert result['counts']['rules_fallback'] == 0
    assert result['counts']['pending'] == int(bad_half)
    assert result['counts']['committed'] == 2 - int(bad_half)
    assert result['budgets']['output_tokens'] == 36
    with closing(connect_readonly(settings.data_dir)) as db:
        assert [row[0] for row in db.execute('SELECT disposition FROM receipts')] == ['applied'] * (2 - int(bad_half))
        assert {claim['source_url']: claim['quote'] for claim in read_claims(db)} == {
            url: HOURS for url in urls[:2 - int(bad_half)]}
    with closing(runtime.connect(settings.active_dir)) as db:
        assert db.execute('SELECT requested_url,reason FROM extraction_retries').fetchall() == (
            [(urls[1], 'model_invalid')] if bad_half else [])
    assert [row['outcome'] for row in _costs(settings.active_dir)] == [
        'model_invalid', 'ok', 'model_invalid' if bad_half else 'ok']


def test_invalid_codex_indexes_reach_eligible_qwen(tmp_path, monkeypatch, fake):
    fake(answer={'items': [{'index': 0, 'claims': []}, {'index': 5, 'claims': []}]})
    _qwen_key_file(tmp_path, monkeypatch, eligible=False)
    state = _state(tmp_path, FakeClock(QWEN_RESUMES_AT))
    qwen = WebModel(lambda items, _: _hours_answer(items))
    documents = [{'text': HOURS, 'offset': 0}, {'text': HOURS, 'offset': 100}]
    with DeepSeek(state, qwen_session=qwen) as router:
        answers = list(answer_batch(router, documents))
    assert len(qwen.calls) == 1 and all(claims and reason is None for claims, _, reason in answers)
    assert [row[3] for row in usage(tmp_path)] == ['model_invalid', 'ok']


@pytest.mark.parametrize('valid', [False, True])
@pytest.mark.parametrize('held', [False, True])
def test_ingest_can_use_cli_authentication_and_retains_failed_batch(tmp_path, monkeypatch, fake, valid, held):
    fake(answer=VALID if valid else {'items': []})
    settings = _settings(tmp_path)
    _watch(settings)
    batch = _batch(settings)
    clock = _clock()
    if held:
        monkeypatch.setenv('DEEPSEEK_API_KEY', KEY)
        with closing(runtime.connect(settings.active_dir)) as db:
            runtime.remember_health(db, 'deepseek', clock, 'insufficient_balance')
    session = Session()
    result = run_ingest(settings, clock=clock, session=session)
    assert not session.probes and not session.calls
    if held:
        assert result['deepseek_skipped'] == 'insufficient_balance'
    assert result['provider'] == {'codex': 1}, result['reason']
    assert result['collected'] is valid
    assert batch.exists() is not valid
    row, = _costs(settings.active_dir)
    assert (row['provider'], row['model'], row['outcome']) == (
        'codex', 'sol62-high', 'ok' if valid else 'model_invalid')
    if not valid:
        assert result['reason'] == 'model_invalid'
    else:
        with closing(connect_readonly(settings.data_dir)) as db:
            claim, = read_claims(db)
            assert claim['quote'] == HOURS and claim['evidence_origin'] == 'operator_summary'


@pytest.mark.parametrize('body,reason', [
    ('sys.exit(9)', 'model_transport'),
    ('print("malformed event"); sys.exit(0)', 'model_transport'),
    ('print("x" * 256001, flush=True); time.sleep(20)', 'model_transport'),
    ('time.sleep(20)', 'model_timeout'),
])
def test_fixed_diagnostics_for_failed_cli(tmp_path, fake, capfd, body, reason):
    fake(body, timeout=0.4)
    with DeepSeek(_state(tmp_path)) as router:
        with pytest.raises(CollectError, match=rf'^{reason}$'):
            router.ask([{'text': HOURS}], policy=Policy.EXTRACTION)
    assert [row[3] for row in usage(tmp_path)] == [reason]
    assert LOG_MARKER not in ''.join(capfd.readouterr())
    assert all(row['prompt_tokens'] is None for row in _costs(tmp_path / 'active'))


@pytest.mark.parametrize('version', ['unsupported release', 'codex-cli 0.169.1'])
def test_unsupported_version_or_isolation_mismatch_never_dispatches(tmp_path, fake, version):
    adapter = fake(f'print({version!r}); sys.exit(0)  # --version', verify=True)
    with pytest.raises(CollectError, match='^model_unavailable$'):
        adapter.complete(_state(tmp_path), '[]', 'test', 10, json.loads)
    assert usage(tmp_path) == []


def test_missing_cli_never_dispatches(tmp_path, monkeypatch):
    monkeypatch.delenv('HANSET_COLLECT_DISABLE_CODEX')
    path = tmp_path / 'missing'
    adapter = codex_exec.CodexExec(executable=path)
    with pytest.raises(CollectError, match='^missing_credentials$'):
        adapter.complete(_state(tmp_path), '[]', 'test', 10, json.loads)
    assert not (tmp_path / 'active').exists()


_WORKER = '''
import json, signal, sys
from contextlib import closing
from pathlib import Path
from hanset_active.collect import CollectError, codex_exec, runtime
from hanset_active.collect.state import State
from hanset_active.util.timeutil import FakeClock
root, executable = Path(sys.argv[1]), Path(sys.argv[2])
lock_path, mode = Path(sys.argv[3]), sys.argv[4]
codex_exec._lock_path = lambda: lock_path
if mode == 'ignore-term':
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
if mode in ('_supervise', '_reaper'):
    launch = 'getattr(codex_exec, sys.argv[2])(*sys.argv[3:])'
    hook = f'export_root = {str(root)!r}; export_target = {mode!r}; exec({sys.argv[5]!r}); '
    codex_exec._LAUNCHER = codex_exec._LAUNCHER.replace(launch, hook + launch)
root.mkdir(exist_ok=True)
state = State(root, FakeClock(), active_dir=root / 'active')
try:
    codex_exec.CodexExec(executable=executable, verify=False).complete(state, '[]', 'fixture', 20, json.loads)
except CollectError as error:
    sys.exit(error.reason)
finally:
    if mode == 'export-usage':
        with closing(runtime.connect(state.active_dir)) as db:
            runtime.export_usage(state.active_dir, db)
'''


_DELAY_EXPORT = '''
import time
from pathlib import Path
from hanset_active.collect import private_io

entry = sys.argv[2]
root = Path(export_root)
if entry == '_reaper':
    # Pass the test hook through to the isolated supervisor interpreter.
    codex_exec._LAUNCHER = sys.orig_argv[sys.orig_argv.index('-c') + 1]
if entry == export_target:
    replace = private_io.replace

    def delayed_append(path, data):
        assert path.name == 'usage-append.json'
        if entry == 'recover':
            daemon_lock = root / 'ig' / 'daemon.lock'
            assert all(fd.resolve() != daemon_lock for fd in Path('/proc/self/fd').iterdir())
        (root / 'export-started').touch()
        deadline = time.monotonic() + 60
        while not (root / 'export-release').exists():
            assert time.monotonic() < deadline
            time.sleep(0.02)
        replace(path, data)

    private_io.replace = delayed_append

if entry in ('_supervise', '_reaper'):
    run_entry = getattr(codex_exec, entry)
    export = codex_exec.runtime.export_usage

    def tracked_export(directory, db, **kwargs):
        (root / 'export-entered').touch()
        export(directory, db, **kwargs)
        if db.execute('SELECT exported FROM model_usage').fetchall() == [(1,)]:
            (root / 'export-complete').touch()

    def tracked_entry(*args):
        try:
            run_entry(*args)
        finally:
            if entry == export_target and not (root / 'export-complete').exists():
                for stage in ('export-started', 'export-entered', 'hook-ready'):
                    if (root / stage).exists():
                        (root / ('failed-after-' + stage)).touch()
                        break
            if entry == '_reaper':
                # Include the final export pass before counting JSONL rows.
                (root / 'reaper-finished').touch()

    setattr(codex_exec, entry, tracked_entry)
    if entry == export_target:
        codex_exec.runtime.export_usage = tracked_export
        (root / 'hook-ready').touch()
'''


_DELAY_LEGACY_SCAN = '''
import sqlite3
from hanset_active.collect import runtime

started = root / 'scan-started'
release = root / 'scan-release'

def pause_scan():
    if not started.exists():
        started.touch()
        deadline = time.monotonic() + 60
        while not release.exists():
            assert time.monotonic() < deadline
            time.sleep(0.02)
    return 0

class RecoveryConnection(sqlite3.Connection):
    def execute(self, sql, parameters=()):
        if not started.exists() and sql.startswith((runtime._EXPORT_SELECT,
                                                    'CREATE INDEX IF NOT EXISTS model_usage_unexported')):
            self.set_progress_handler(pause_scan, 20)
            try:
                return super().execute(sql, parameters)
            finally:
                self.set_progress_handler(None, 0)
        return super().execute(sql, parameters)

connect = sqlite3.connect
sqlite3.connect = lambda *args, **kwargs: connect(*args, factory=RecoveryConnection, **kwargs)
'''


@pytest.mark.parametrize('escalate', [False, True])
def test_cron_timeout_reaps_process_tree_before_second_ledger_dispatch(tmp_path, monkeypatch, codex_lock, escalate):
    if not shutil.which('timeout'):
        pytest.skip('GNU timeout is required')
    monkeypatch.delenv('HANSET_COLLECT_DISABLE_CODEX')
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'unused'))
    for name in ('CODEX_API_KEY', 'OPENAI_API_KEY'):
        monkeypatch.delenv(name, raising=False)
    pids = tmp_path / 'pids'
    child_ready = tmp_path / 'child-ready'
    term_seen = tmp_path / 'term-seen'
    first = _cli(tmp_path / 'first-codex', f'''
import signal
def end(*_args):
    Path({str(term_seen)!r}).touch()
    sys.exit(0)
signal.signal(signal.SIGTERM, signal.SIG_IGN if {escalate!r} else end)
child = os.fork()
if not child:
    if {escalate!r}:
        os.setsid()
    Path({str(child_ready)!r}).touch()
    time.sleep(90)
    sys.exit(0)
while not Path({str(child_ready)!r}).exists():
    time.sleep(0.01)
pids = Path({str(pids)!r})
pending = pids.with_suffix('.tmp')
pending.write_text(json.dumps([os.getpid(), child]))
pending.replace(pids)
time.sleep(90)
''')
    second = _cli(tmp_path / 'second-codex', f'''
for pid in json.loads(Path({str(pids)!r}).read_text()):
    assert not Path(f'/proc/{{pid}}').exists(), 'previous process tree still present'
''' + _print_events(VALID))

    # GNU timeout terminates the cron group, including its collector. Each
    # worker uses its own ledger and shares the fixture inference lock.
    group = subprocess.Popen(['timeout', '-k', '0.3s', '15s', sys.executable, '-c', _WORKER,
                              str(tmp_path / 'first'), str(first), str(codex_lock),
                              'ignore-term' if escalate else 'default'])
    try:
        deadline = time.monotonic() + 10
        while not pids.exists() and time.monotonic() < deadline and group.poll() is None:
            time.sleep(0.02)
        assert pids.exists() and group.poll() is None
        with pytest.raises(private_io.Busy), private_io.lock(codex_lock):
            pytest.fail('Cron inference released its lock while the CLI tree was alive')
        # Trigger GNU timeout's expiry handler once inference has started.
        group.send_signal(signal.SIGALRM)
        assert group.wait(timeout=PROCESS_TEST_TIMEOUT) == (-9 if escalate else 124)
        first_ledger = tmp_path / 'first' / 'active'
        exported = first_ledger / 'costs' / 'usage.jsonl'
        assert _wait_for(exported.is_file, timeout=PROCESS_TEST_TIMEOUT)
        assert term_seen.exists() is not escalate
        done = subprocess.run([sys.executable, '-c', _WORKER, str(tmp_path / 'second'), str(second),
                               str(codex_lock), 'default'],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=PROCESS_TEST_TIMEOUT)
        assert done.returncode == 0
        codex_exec.recover(first_ledger)
        codex_exec.recover(first_ledger)
        assert [row['outcome'] for row in _costs(first_ledger)] == ['model_interrupted']
        with closing(runtime.connect(tmp_path / 'second' / 'active')) as db:
            assert db.execute('SELECT outcome FROM model_usage').fetchall() == [('ok',)]
    finally:
        if group.poll() is None:
            group.terminate()
            group.wait(timeout=5)


@contextmanager
def _worker(directory, cli, lock_path, mode='default'):
    command = [sys.executable, '-c', _WORKER, str(directory), str(cli), str(lock_path), mode]
    if mode in ('_supervise', '_reaper'):
        command.append(_DELAY_EXPORT)
    with subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE) as process:
        try:
            yield process
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)


@pytest.fixture
def process_tree(tmp_path, fake):
    pids = tmp_path / 'tree-pids.json'
    child_ready = tmp_path / 'escaped-ready'
    launch_log = tmp_path / 'first-launches'
    release = tmp_path / 'finish-inference'
    first = _cli(tmp_path / 'tree-codex', f'''
import signal
with Path({str(launch_log)!r}).open('a') as stream:
    stream.write('launched\\n')
child = os.fork()
if not child:
    os.setsid()
    os.closerange(0, 1024)
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    Path({str(child_ready)!r}).touch()
    time.sleep(30)
    sys.exit(0)
while not Path({str(child_ready)!r}).exists():
    time.sleep(0.01)
parent = os.getppid()
status = Path(f'/proc/{{parent}}/status').read_text().splitlines()
reaper = int(next(line.split()[1] for line in status if line.startswith('PPid:')))
pids = Path({str(pids)!r})
pending = pids.with_suffix('.tmp')
pending.write_text(json.dumps([reaper, parent, os.getpid(), child]))
pending.replace(pids)
while not Path({str(release)!r}).exists():
    time.sleep(0.01)
''' + _print_events(VALID))
    return first, pids, launch_log, release


def _second_cli(tmp_path, pids, ledger, outcome):
    marker = tmp_path / 'second-launch'
    cli = _cli(tmp_path / 'second-codex', f'''
import sqlite3
from contextlib import closing
Path({str(marker)!r}).touch()
_, _, launcher, escaped = json.loads(Path({str(pids)!r}).read_text())
assert not any(Path(f'/proc/{{pid}}').exists() for pid in (launcher, escaped))
with closing(sqlite3.connect({str(ledger / 'collect-runtime.sqlite3')!r})) as db:
    assert db.execute('SELECT provider,model,outcome FROM model_usage').fetchall() == [
        ('codex', 'sol62-high', {outcome!r})]
''' + _print_events(VALID))
    return cli, marker


def _assert_launch_denied(directory, cli, marker, lock_path):
    with pytest.raises(private_io.Busy), private_io.lock(lock_path):
        pytest.fail('The live CLI tree lost its inference lock')
    with _worker(directory, cli, lock_path) as worker:
        assert worker.wait(timeout=PROCESS_TEST_TIMEOUT) == 1
        assert worker.stderr.read().strip() in (b'model_unavailable', b'model_timeout')
    assert not marker.exists()
    assert not (directory / 'active' / 'collect-runtime.sqlite3').exists()


def test_supervisor_kill_keeps_lock_through_adoption_and_finalization(tmp_path, process_tree, codex_lock):
    first, pids, launches, _release = process_tree
    first_dir, second_dir = tmp_path / 'first', tmp_path / 'second'
    ledger = first_dir / 'active'
    second, second_marker = _second_cli(tmp_path, pids, ledger, 'model_interrupted')
    with ExitStack() as stack, _worker(first_dir, first, codex_lock, 'export-usage') as worker:
        assert _wait_for(pids.exists, timeout=PROCESS_TEST_TIMEOUT)
        reaper, supervisor, launcher, escaped = json.loads(pids.read_text())
        os.kill(reaper, signal.SIGSTOP)
        try:
            status = Path(f'/proc/{reaper}/status')
            assert _wait_for(lambda: any(line.startswith('State:\tT') for line in status.read_text().splitlines()))
            os.kill(supervisor, signal.SIGKILL)
            assert worker.wait(timeout=PROCESS_TEST_TIMEOUT) == 1
            assert worker.stderr.read().strip() == b'model_unavailable'
            codex_exec.recover(ledger)
            with closing(runtime.connect(ledger)) as db:
                assert db.execute('SELECT outcome FROM model_usage').fetchall() == [('dispatched',)]
            assert not (ledger / 'costs' / 'usage.jsonl').exists()
            assert all(Path(f'/proc/{pid}').exists() for pid in (launcher, escaped))
            _assert_launch_denied(second_dir, second, second_marker, codex_lock)
            contender = stack.enter_context(_worker(second_dir, second, codex_lock))
        finally:
            try:
                os.kill(reaper, signal.SIGCONT)
            except ProcessLookupError:
                pass
        assert contender.wait(timeout=PROCESS_TEST_TIMEOUT) == 0
    assert second_marker.exists()
    codex_exec.recover(ledger)
    codex_exec.recover(ledger)
    assert [row['outcome'] for row in _costs(ledger)] == ['model_interrupted']
    assert launches.read_text().splitlines() == ['launched']


def test_supervisor_death_during_validation_preserves_dispatched_usage(tmp_path, fake):
    launches = tmp_path / 'launches'
    events = _events(VALID)
    events[-1]['usage'].update(cost=0.05, currency='USD', unknown=AUTH_MARKER)
    cli = fake(f"""
with Path({str(launches)!r}).open('a') as stream:
    print(os.getppid(), file=stream)
for event in {events!r}:
    print(json.dumps(event))
sys.exit(0)
""")
    state = _state(tmp_path)
    ledger = state.active_dir
    validating, resume = Event(), Event()

    def validate(text):
        assert json.loads(text) == VALID
        validating.set()
        assert resume.wait(PROCESS_TEST_TIMEOUT)

    with ThreadPoolExecutor(max_workers=1) as executor:
        result = executor.submit(cli.complete, state, '[]', 'fixture', 20, validate)
        try:
            assert validating.wait(PROCESS_TEST_TIMEOUT)
            with closing(sqlite3.connect(ledger / 'collect-runtime.sqlite3')) as db:
                attempt, outcome, prompt, completion, cost, currency, exported = db.execute(
                    '''SELECT attempt_id,outcome,prompt_tokens,completion_tokens,cost_amount,cost_currency,exported
                       FROM model_usage WHERE provider='codex' AND model='sol62-high' ''').fetchone()
            assert (outcome, prompt, completion, cost, currency, exported) == ('dispatched', 42, 12, 0.05, 'USD', 0)
            assert not (ledger / 'costs' / 'usage.jsonl').exists()
            os.kill(int(launches.read_text().strip()), signal.SIGKILL)
            with closing(sqlite3.connect(ledger / 'collect-runtime.sqlite3')) as db:
                assert _wait_for(lambda: db.execute('SELECT outcome FROM model_usage WHERE attempt_id=?',
                                                    (attempt,)).fetchone() == ('model_interrupted',))
            row, = _costs(ledger)
            assert (row['attempt_id'], row['outcome'], row['prompt_tokens'], row['completion_tokens'],
                    row['cost_basis'], row['cost_amount'], row['cost_currency']) == (
                attempt, 'model_interrupted', 42, 12, 'provider_reported', 0.05, 'USD')
        finally:
            resume.set()
        with pytest.raises(CollectError, match='^model_unavailable$'):
            result.result(timeout=PROCESS_TEST_TIMEOUT)

    codex_exec.recover(ledger)
    codex_exec.recover(ledger)
    with closing(sqlite3.connect(ledger / 'collect-runtime.sqlite3')) as db:
        assert db.execute('''SELECT attempt_id,outcome,prompt_tokens,completion_tokens,cost_amount,cost_currency,exported
                             FROM model_usage''').fetchall() == [(attempt, 'model_interrupted', 42, 12, 0.05, 'USD', 1)]
    assert _costs(ledger) == [row]
    assert len(launches.read_text().splitlines()) == 1


def test_reaper_group_kill_leaves_supervisor_in_charge_of_cleanup_and_export(tmp_path, process_tree, codex_lock):
    first, pids, launches, release = process_tree
    first_dir, second_dir = tmp_path / 'first', tmp_path / 'second'
    ledger = first_dir / 'active'
    second, second_marker = _second_cli(tmp_path, pids, ledger, 'ok')
    with _worker(first_dir, first, codex_lock) as worker:
        assert _wait_for(pids.exists, timeout=PROCESS_TEST_TIMEOUT)
        reaper, supervisor, launcher, escaped = json.loads(pids.read_text())
        assert [os.getpgid(pid) for pid in (reaper, supervisor, launcher, escaped)] == [
            reaper, supervisor, launcher, escaped]
        os.killpg(reaper, signal.SIGKILL)
        _assert_launch_denied(second_dir, second, second_marker, codex_lock)
        assert worker.poll() is None
        release.touch()
        assert worker.wait(timeout=PROCESS_TEST_TIMEOUT) == 0
    assert all(not Path(f'/proc/{pid}').exists() for pid in (launcher, escaped))
    assert [row['outcome'] for row in _costs(ledger)] == ['ok']
    assert launches.read_text().splitlines() == ['launched']
    with _worker(second_dir, second, codex_lock) as contender:
        assert contender.wait(timeout=PROCESS_TEST_TIMEOUT) == 0
    assert second_marker.exists()


@pytest.mark.parametrize('exporter,outcome', [('_supervise', 'ok'), ('_reaper', 'model_interrupted')])
def test_slow_export_releases_inference_lock(tmp_path, process_tree, codex_lock, exporter, outcome):
    first, pids, _launches, release_inference = process_tree
    first_dir, second_dir = tmp_path / 'first', tmp_path / 'second'
    ledger = first_dir / 'active'
    second, second_marker = _second_cli(tmp_path, pids, ledger, outcome)
    export_release = first_dir / 'export-release'
    with _worker(first_dir, first, codex_lock, exporter) as worker:
        def wait_stage(marker):
            # The collector can exit normally while its detached exporter is blocked.
            def reached():
                failure = next(first_dir.glob('failed-after-*'), None)
                if failure:
                    pytest.fail(f'{exporter} {failure.name}')
                finished = (first_dir / 'reaper-finished').is_file()
                if marker.is_file():
                    return True
                if finished:
                    pytest.fail(f'reaper exited before {exporter} reached {marker.name}')
                if marker == pids and worker.poll() is not None:
                    pytest.fail(f'collector exited before inference ({worker.returncode})')
                return False

            assert _wait_for(reached, timeout=PROCESS_TEST_TIMEOUT), (
                exporter, marker.name, worker.poll())

        try:
            wait_stage(pids)
            wait_stage(first_dir / 'hook-ready')
            if exporter == '_reaper':
                _, supervisor, _, _ = json.loads(pids.read_text())
                os.kill(supervisor, signal.SIGKILL)
            else:
                release_inference.touch()
            wait_stage(first_dir / 'export-entered')
            wait_stage(first_dir / 'export-started')
            with pytest.raises(private_io.Busy), private_io.lock(ledger / 'costs' / 'usage.lock'):
                pytest.fail('The delayed exporter lost its usage lock')
            assert worker.wait(timeout=PROCESS_TEST_TIMEOUT) == int(exporter == '_reaper')
            with _worker(second_dir, second, codex_lock) as contender:
                assert contender.wait(timeout=PROCESS_TEST_TIMEOUT) == 0
            assert second_marker.exists()
            assert not (ledger / 'costs' / 'usage-append.json').exists()
            assert not (ledger / 'costs' / 'usage.jsonl').read_bytes()
        finally:
            release_inference.touch()
            export_release.touch()
        wait_stage(first_dir / 'export-complete')
        wait_stage(first_dir / 'reaper-finished')
    row, = _costs(ledger)
    assert (row['attempt_id'], row['outcome']) == (1, outcome)


def test_recovery_defers_busy_dispatch_and_never_replays_inference(tmp_path):
    first, second = tmp_path / 'one', tmp_path / 'two'
    for ledger in (first, second):
        with closing(runtime.connect(ledger)) as db:
            runtime.dispatched(db, 'codex', codex_exec.MODEL, 'completion', FakeClock(), 20,
                               estimated_output_tokens=10)
    with closing(runtime.connect(first)) as db:
        terminal = runtime.dispatched(db, 'deepseek', 'deepseek-flash', 'probe', FakeClock(), 0)
        runtime.finished(db, terminal, 'healthy')
    with private_io.lock(codex_exec._lock_path()):
        codex_exec.recover(first)
        with closing(runtime.connect(first)) as db:
            assert db.execute('SELECT outcome,exported FROM model_usage ORDER BY attempt_id').fetchall() == [
                ('dispatched', 0), ('healthy', 1)]
        row, = _costs(first)
        assert row['attempt_id'] == terminal

    for ledger in (first, second):
        codex_exec.recover(ledger)
        codex_exec.recover(ledger)
        interrupted = [row for row in _costs(ledger) if row['provider'] == 'codex']
        row, = interrupted
        assert (row['attempt_id'], row['outcome']) == (1, 'model_interrupted')
        assert row['estimated_output_tokens'] == 10 and row['max_output_tokens'] is None


def test_recovery_candidate_scan_allows_concurrent_codex_dispatch(tmp_path, monkeypatch, fake):
    state = _state(tmp_path)
    directory = state.active_dir
    with closing(runtime.connect(directory)) as db:
        db.execute('DROP INDEX model_usage_unexported')
        for _ in range(32):
            attempt = runtime.dispatched(db, 'deepseek', 'deepseek-flash', 'probe', state.clock, 0)
            runtime.finished(db, attempt, 'healthy')

    scanning, resume = Event(), Event()
    connect = runtime.connect

    def pause_candidate_scan(sql):
        if sql.startswith('SELECT attempt_id FROM model_usage') and "provider='codex'" in sql:
            scanning.set()
            resume.wait(PROCESS_TEST_TIMEOUT)

    def connect_for_recovery(path):
        db = connect(path)
        db.set_trace_callback(pause_candidate_scan)
        return db

    monkeypatch.setattr(runtime, 'connect', connect_for_recovery)
    adapter = fake()
    with ThreadPoolExecutor(max_workers=1) as executor:
        recovery = executor.submit(codex_exec.recover, directory)
        try:
            assert scanning.wait(PROCESS_TEST_TIMEOUT)
            assert adapter.complete(state, '[]', 'fixture', 20, json.loads) == VALID
        finally:
            resume.set()
        recovery.result(timeout=PROCESS_TEST_TIMEOUT)

    rows = _costs(directory)
    assert [row['attempt_id'] for row in rows] == list(range(1, 34))
    assert (rows[-1]['provider'], rows[-1]['outcome']) == ('codex', 'ok')


@pytest.mark.parametrize('legacy', [False, True])
def test_recovery_exports_terminal_usage_when_inference_lock_is_unavailable(
        tmp_path, monkeypatch, codex_lock, caplog, legacy):
    ledger = tmp_path / 'ledger'
    with closing(runtime.connect(ledger)) as db:
        abandoned = runtime.dispatched(db, 'codex', codex_exec.MODEL, 'completion', FakeClock(), 20)
        terminal = [runtime.dispatched(db, provider, 'fixture', 'completion', FakeClock(), 20)
                    for provider in ('deepseek', 'qwen')]
        for attempt in terminal:
            runtime.finished(db, attempt, 'ok', prompt=42, completion=12, cost=0.05, currency='USD')
        if legacy:
            db.execute('DROP INDEX model_usage_unexported')

    open_file = os.open

    def deny_inference_lock(path, *args, **kwargs):
        if path == codex_lock:
            raise PermissionError(AUTH_MARKER)
        return open_file(path, *args, **kwargs)

    monkeypatch.setattr(os, 'open', deny_inference_lock)
    codex_exec.recover(ledger)
    codex_exec.recover(ledger)
    with closing(sqlite3.connect(ledger / 'collect-runtime.sqlite3')) as db:
        assert db.execute('SELECT outcome,exported FROM model_usage WHERE attempt_id=?', (abandoned,)).fetchone() == (
            'dispatched', 0)
        assert runtime.usage_index_ready(db) is not legacy
    assert [(row['attempt_id'], row['provider'], row['completion_tokens'], row['cost_amount'])
            for row in _costs(ledger)] == [
        (terminal[0], 'deepseek', 12, 0.05), (terminal[1], 'qwen', 12, 0.05)]
    assert 'codex_dispatch_recovery_deferred' in caplog.text and AUTH_MARKER not in caplog.text


@pytest.mark.parametrize('channel', ['web', 'instagram'])
def test_collector_startup_detaches_legacy_usage_recovery(tmp_path, monkeypatch, channel):
    settings = _settings(tmp_path)
    _watch(settings)
    settings.active_dir.mkdir()
    path = settings.active_dir / 'collect-runtime.sqlite3'
    attempts = list(range(1, 14))
    with closing(sqlite3.connect(path)) as db:
        db.executescript(runtime._SCHEMA)
        with db:
            db.executemany("""INSERT INTO model_usage
                (attempt_id,provider,model,kind,dispatched_at,outcome,input_chars,max_output_tokens)
                VALUES (?,'deepseek','deepseek-flash','completion',?,'ok',20,10)""",
                           [(attempt, QWEN_RESUMES_AT.isoformat()) for attempt in attempts])
        assert not runtime.usage_index_ready(db)

    entry = 'getattr(codex_exec, sys.argv[2])(*sys.argv[3:])'
    hook = (f'export_root = {str(tmp_path)!r}; export_target = "recover"; '
            f'exec({_DELAY_EXPORT!r}); exec({_DELAY_LEGACY_SCAN!r}); ')
    monkeypatch.setattr(codex_exec, '_LAUNCHER', codex_exec._LAUNCHER.replace(entry, hook + entry))
    scan_started = tmp_path / 'scan-started'
    scan_release = tmp_path / 'scan-release'
    worker_started = tmp_path / 'export-started'
    worker_release = tmp_path / 'export-release'
    reached = Event()
    workers = []
    spawn = codex_exec._spawn

    def capture_worker(*args, **kwargs):
        worker = spawn(*args, **kwargs)
        workers.append(worker)
        return worker

    monkeypatch.setattr(codex_exec, '_spawn', capture_worker)
    name = 'assemble_targets' if channel == 'web' else '_run_ingest'
    original = getattr(service, name)

    def mark_entry(*args, **kwargs):
        reached.set()
        assert _wait_for(scan_started.is_file)
        return original(*args, **kwargs)

    monkeypatch.setattr(service, name, mark_entry)
    if channel == 'web':
        empty_targets = tmp_path / 'empty-targets.json'
        empty_targets.write_text('{"schema_version":1,"targets":[]}')
        collector, options = run_web, {'targets_path': empty_targets, 'testing': True}
    else:
        _batch(settings)
        _qwen_key_file(tmp_path, monkeypatch)
        collector, options = run_ingest, {'qwen_session': Session(_envelope(VALID))}
    with ThreadPoolExecutor(max_workers=1) as executor:
        try:
            with closing(sqlite3.connect(path)) as db:
                db.execute('BEGIN IMMEDIATE')
                result = executor.submit(collector, settings, clock=_clock(), **options)
                assert reached.wait(5)
                assert not scan_started.exists()
            assert _wait_for(scan_started.is_file)
            collected = result.result(timeout=5)
            assert collected['reason'] == ('no_targets' if channel == 'web' else 'below_target')
            if channel == 'instagram':
                assert collected['collected'] and collected['provider'] == {'qwen': 1}
                attempts.append(attempts[-1] + 1)
            assert not worker_started.exists()
            scan_release.touch()
            assert _wait_for(worker_started.is_file)
            assert workers[0].poll() is None
            with private_io.lock(settings.data_dir / 'daemon.lock'):
                pass
        finally:
            scan_release.touch()
            worker_release.touch()
    for worker in workers:
        assert worker.wait(timeout=5) == 0
    assert [row['attempt_id'] for row in _costs(settings.active_dir)] == attempts
    with closing(sqlite3.connect(path)) as db:
        assert not runtime.usage_index_ready(db)
    codex_exec.recover(settings.active_dir)
    assert [row['attempt_id'] for row in _costs(settings.active_dir)] == attempts


@pytest.mark.parametrize('channel', ['web', 'instagram'])
def test_historical_jsonl_export_does_not_block_collector_startup(tmp_path, monkeypatch, channel):
    settings = _settings(tmp_path)
    with closing(runtime.connect(settings.active_dir)) as db:
        attempts = []
        for _ in range(13):
            attempt = runtime.dispatched(db, 'deepseek', 'deepseek-flash', 'completion', _clock(), 20)
            runtime.finished(db, attempt, 'ok')
            attempts.append(attempt)

    entry = 'getattr(codex_exec, sys.argv[2])(*sys.argv[3:])'
    hook = f'export_root = {str(tmp_path)!r}; export_target = "recover"; exec({_DELAY_EXPORT!r}); '
    monkeypatch.setattr(codex_exec, '_LAUNCHER', codex_exec._LAUNCHER.replace(entry, hook + entry))
    started = tmp_path / 'export-started'
    release = tmp_path / 'export-release'
    workers = []
    spawn = codex_exec._spawn

    def capture_worker(*args, **kwargs):
        worker = spawn(*args, **kwargs)
        workers.append(worker)
        return worker

    monkeypatch.setattr(codex_exec, '_spawn', capture_worker)
    if channel == 'web':
        name, collector, reason = 'assemble_targets', run_web, 'no_targets'
        targets = tmp_path / 'empty-targets.json'
        targets.write_text('{"schema_version":1,"targets":[]}')
        options = {'targets_path': targets, 'testing': True}
    else:
        name, collector, reason = '_run_ingest', run_ingest, 'no_batch'
        _watch(settings)
        options = {}
    reached = Event()
    original = getattr(service, name)

    def mark_entry(*args, **kwargs):
        assert _wait_for(started.is_file)
        assert not release.exists()
        reached.set()
        return original(*args, **kwargs)

    monkeypatch.setattr(service, name, mark_entry)
    with ThreadPoolExecutor(max_workers=1) as executor:
        try:
            result = executor.submit(collector, settings, clock=_clock(), **options)
            assert reached.wait(5)
            assert result.result(timeout=5)['reason'] == reason
            worker, = workers
            assert worker.poll() is None
            assert (settings.active_dir / 'costs' / 'usage.jsonl').stat().st_size == 0
        finally:
            release.touch()
    assert worker.wait(timeout=5) == 0
    assert [row['attempt_id'] for row in _costs(settings.active_dir)] == attempts


@pytest.mark.parametrize('replay_journal', [False, True])
def test_ask_exports_at_most_eight_rows_including_journal_replay(tmp_path, monkeypatch, replay_journal):
    _qwen_key_file(tmp_path, monkeypatch, eligible=False)
    state = _state(tmp_path, FakeClock(QWEN_RESUMES_AT))
    directory = state.active_dir
    with closing(runtime.connect(directory)) as db:
        assert runtime.usage_index_ready(db)
        attempts = []
        for _ in range(12):
            attempt = runtime.dispatched(db, 'deepseek', 'deepseek-flash', 'probe', state.clock, 0)
            runtime.finished(db, attempt, 'healthy')
            attempts.append(attempt)
        if replay_journal:
            row = db.execute(runtime._EXPORT_SELECT + ' AND attempt_id=?', (attempts[0],)).fetchone()
            line = runtime._usage_line(row)
            costs_dir = directory / 'costs'
            journal = {'attempt_id': attempts[0], 'offset': 0, 'line': line.decode()}
            private_io.replace(costs_dir / 'usage-append.json', private_io.json_bytes(journal))
            private_io.replace(costs_dir / 'usage.jsonl', line[:37])
        with DeepSeek(state, qwen_session=Session(_envelope({'ok': True}))) as router:
            assert router.ask([{'text': 'fixture'}], policy=Policy.RANKING) == {'ok': True}
        completed = db.execute("SELECT attempt_id FROM model_usage WHERE provider='qwen'").fetchone()[0]
        attempts.append(completed)
        assert db.execute('SELECT attempt_id FROM model_usage WHERE exported=0 ORDER BY attempt_id').fetchall() == [
            (attempt,) for attempt in attempts[8:]]

    codex_exec.recover(directory)
    assert [row['attempt_id'] for row in _costs(directory)] == attempts


def test_router_shutdown_exports_later_legacy_batches(tmp_path, monkeypatch):
    monkeypatch.delenv('DEEPSEEK_API_KEY', raising=False)
    _qwen_key_file(tmp_path, monkeypatch)
    state = _state(tmp_path, FakeClock(QWEN_RESUMES_AT))
    directory = state.active_dir
    with closing(runtime.connect(directory)) as db:
        attempt = runtime.dispatched(db, 'deepseek', 'deepseek-flash', 'probe', state.clock, 0)
        runtime.finished(db, attempt, 'healthy')
        db.execute('DROP INDEX model_usage_unexported')

    workers = []
    spawn = codex_exec._spawn

    def capture_worker(*args, **kwargs):
        worker = spawn(*args, **kwargs)
        workers.append(worker)
        return worker

    monkeypatch.setattr(codex_exec, '_spawn', capture_worker)
    qwen = Session(_envelope({'ok': True}))
    lock = directory / 'costs' / 'usage.lock'
    with ExitStack() as held:
        with DeepSeek(state, qwen_session=qwen) as router:
            assert router.ask([{'text': 'first'}], policy=Policy.EXTRACTION) == {'ok': True}
            codex_exec.schedule_recovery(directory)
            for worker in workers:
                assert worker.wait(timeout=5) == 0
            assert [row['attempt_id'] for row in _costs(directory)] == [attempt, attempt + 1]
            held.enter_context(private_io.lock(lock))
            assert router.ask([{'text': 'second'}], policy=Policy.EXTRACTION) == {'ok': True}
        with pytest.raises(subprocess.TimeoutExpired):
            workers[-1].wait(timeout=0.5)

    for worker in workers:
        assert worker.wait(timeout=5) == 0
    rows = _costs(directory)
    assert [(row['attempt_id'], row['provider'], row['outcome'], row['completion_tokens']) for row in rows] == [
        (attempt, 'deepseek', 'healthy', None), (attempt + 1, 'qwen', 'ok', 20), (attempt + 2, 'qwen', 'ok', 20)]
    assert len(qwen.calls) == 2


def test_usage_lock_contention_defers_export_without_blocking_codex(tmp_path, fake):
    adapter = fake()
    state = _state(tmp_path)
    directory = state.active_dir
    with closing(runtime.connect(directory)) as db:
        with ThreadPoolExecutor(max_workers=1) as executor, private_io.lock(directory / 'costs' / 'usage.lock'):
            # An empty ledger takes the same startup path as one with deferred exports.
            executor.submit(codex_exec.recover, directory).result(timeout=5)
            assert adapter.complete(state, '[]', 'fixture', 20, json.loads) == VALID
            assert db.execute('SELECT outcome,prompt_tokens,completion_tokens,exported FROM model_usage').fetchall() == [
                ('ok', 42, 12, 0)]
            assert not (directory / 'costs' / 'usage.jsonl').exists()

    codex_exec.recover(directory)
    codex_exec.recover(directory)
    row, = _costs(directory)
    assert (row['attempt_id'], row['outcome'], row['prompt_tokens'], row['completion_tokens']) == (1, 'ok', 42, 12)


@pytest.mark.parametrize('interrupt', ['partial_line', 'before_ack'])
def test_usage_journal_recovers_append_without_duplication(tmp_path, monkeypatch, interrupt):
    directory = tmp_path / 'ledger'
    output = directory / 'costs' / 'usage.jsonl'
    journal = output.with_name('usage-append.json')
    with closing(runtime.connect(directory)) as db:
        first = runtime.dispatched(db, 'qwen', 'fixture', 'completion', FakeClock(), 10, 10)
        runtime.finished(db, first, 'ok')
        runtime.export_usage(directory, db)
        prefix = output.read_bytes()
        second = runtime.dispatched(db, 'codex', codex_exec.MODEL, 'completion', FakeClock(), 20,
                                    estimated_output_tokens=10)
        runtime.finished(db, second, 'model_invalid', prompt=50)
        with monkeypatch.context() as fault:
            if interrupt == 'partial_line':
                replace = private_io.replace

                def partial(path, data):
                    replace(path, data)
                    assert path == journal
                    with output.open('ab') as stream:
                        stream.write(json.loads(data)['line'].encode()[:37])
                    raise OSError

                fault.setattr(private_io, 'replace', partial)
            else:
                sync = private_io.sync_directory

                def before_ack(path):
                    if output.read_bytes() != prefix:
                        raise OSError
                    sync(path)

                fault.setattr(private_io, 'sync_directory', before_ack)
            runtime.export_usage(directory, db)
        assert journal.exists()
        assert db.execute('SELECT exported FROM model_usage ORDER BY attempt_id').fetchall() == [(1,), (0,)]

    codex_exec.recover(directory)
    codex_exec.recover(directory)
    rows = _costs(directory)
    assert [(row['attempt_id'], row['outcome']) for row in rows] == [(first, 'ok'), (second, 'model_invalid')]
    assert rows[1]['estimated_output_tokens'] == 10 and rows[1]['max_output_tokens'] is None
    assert rows[1]['prompt_tokens'] == 50 and not journal.exists()


@pytest.mark.parametrize('answer', [VALID, {'items': []}])
def test_healthy_deepseek_and_its_invalid_output_never_dispatch_codex(tmp_path, monkeypatch, fake, answer):
    fake()
    monkeypatch.setenv('DEEPSEEK_API_KEY', KEY)
    state = _state(tmp_path)
    session = Session(_envelope(answer), probe=healthy())
    with DeepSeek(state, session=session) as router:
        claims, _, reason = next(answer_batch(router, [{'text': HOURS, 'offset': 0}]))
    assert len(session.calls) == 1
    terminal = 'ok' if answer == VALID else 'model_invalid'
    assert (bool(claims), reason) == (answer == VALID, None if answer == VALID else terminal)
    assert [(row[0], row[3]) for row in usage(tmp_path)] == [('deepseek', 'healthy'), ('deepseek', terminal)]


def test_validation_holds_inference_lock_and_qwen_failure_preserves_invalid(tmp_path, monkeypatch, fake):
    fake()
    _qwen_key_file(tmp_path, monkeypatch, eligible=False)
    state = _state(tmp_path, FakeClock(QWEN_RESUMES_AT))
    qwen = Session(Response(401, b'{}'))

    def reject(_answer):
        with pytest.raises(private_io.Busy), private_io.lock(codex_exec._lock_path()):
            pytest.fail('Codex released the inference lock before validation')
        assert [row[3] for row in usage(tmp_path)] == ['dispatched']
        raise CollectError('model_invalid')

    with DeepSeek(state, qwen_session=qwen) as router:
        with pytest.raises(CollectError, match='^model_invalid$'):
            router.ask([{'text': HOURS}], policy=Policy.EXTRACTION, validate=reject)
    assert len(qwen.calls) == 1
    assert [row[3] for row in usage(tmp_path)] == ['model_invalid', 'model_auth']

"""Non-interactive Codex completions with detached Linux process supervision."""
import ctypes
import fcntl
import json
import logging
import os
import re
import select
import selectors
import shutil
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from functools import partial
from pathlib import Path

from ..config import REPO_ROOT
from ..util.timeutil import kst_now
from . import CollectError, ModelInvalid, codex_profile, private_io, runtime
from .config import outside

CLI = Path('/home/box/.local/bin/codex')
MODEL = codex_profile.LEGACY.model
ASTRA_SECONDS = 120
LOCK_SECONDS = 5
RUN_SECONDS = 90
TERM_SECONDS = 2
ACK_SECONDS = 5
STDOUT_LIMIT = 256_000
_FRAME_LIMIT = 2**20
_USAGE = {'input_tokens': 'prompt', 'output_tokens': 'completion',
          'cached_input_tokens': 'cached_input_tokens', 'cache_write_input_tokens': 'cache_write_input_tokens',
          'reasoning_output_tokens': 'reasoning_output_tokens'}
_OUTCOMES = frozenset({'model_invalid', 'model_timeout', 'model_transport', 'model_unavailable',
                      'model_interrupted'})
_LAUNCHER = (
    'import sys; sys.path.insert(0, sys.argv[1]); '
    'from hanset_active.collect import codex_exec; '
    'getattr(codex_exec, sys.argv[2])(*sys.argv[3:])'
)


def available(executable=None):
    path = CLI if executable is None else executable
    return (sys.platform == 'linux' and os.environ.get('HANSET_COLLECT_DISABLE_CODEX') != '1'
            and path.is_file() and os.access(path, os.X_OK))


def _lock_path():
    directory = private_io.directory(Path('/var/tmp') / f'hanset-collect-codex-{os.getuid()}')
    info = directory.stat()
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise OSError('codex_lock_directory_invalid')
    return directory / 'inference.lock'


def schedule_recovery(directory, *, wait_for_export=False):
    """Start ledger recovery without inheriting the collector's locks or environment."""
    directory = outside(directory)
    if not (directory / 'collect-runtime.sqlite3').exists():
        return
    try:
        _spawn('recover', directory, int(wait_for_export), env={}, close_fds=True, start_new_session=True)
    except OSError:
        logging.getLogger(__name__).warning('codex_usage_recovery_deferred')


def recover(directory, wait_for_export=0):
    """Finalize abandoned dispatches under the inference lock, then export terminal rows."""
    directory = outside(directory)
    if not (directory / 'collect-runtime.sqlite3').exists():
        return
    try:
        with closing(runtime.connect(directory)) as db:
            if sys.platform == 'linux':
                try:
                    # Discover candidates before locking. Each update rechecks
                    # the row when a concurrent supervisor may have finalized it.
                    attempts = runtime.dispatched_codex_attempts(db)
                    if attempts:
                        with private_io.lock(_lock_path()):
                            runtime.interrupt_codex(db, attempts)
                except private_io.Busy:
                    pass
                except (OSError, sqlite3.Error, ValueError):
                    logging.getLogger(__name__).warning('codex_dispatch_recovery_deferred')
            runtime.export_usage(directory, db, wait_for_lock=bool(int(wait_for_export)))
    except (OSError, sqlite3.Error, ValueError, CollectError):
        logging.getLogger(__name__).warning('codex_usage_recovery_deferred')


def _send(control, data):
    # This inherited local control channel is a Unix socketpair. Use
    # descriptor I/O like the receipt pipe, retaining a whole-frame deadline.
    frame = memoryview(private_io.json_bytes(data))
    timeout = control.gettimeout()
    deadline = time.monotonic() + (ACK_SECONDS if timeout is None else timeout)
    while frame:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not select.select([], [control], [], remaining)[1]:
            raise TimeoutError
        try:
            count = os.write(control.fileno(), frame)
        except BlockingIOError:
            continue
        if not count:
            raise BrokenPipeError
        frame = frame[count:]


def _receive(reader):
    line = reader.readline(_FRAME_LIMIT + 1)
    if not line or len(line) > _FRAME_LIMIT or not line.endswith(b'\n'):
        raise EOFError
    return json.loads(line)


def _limit_reason(event):
    """Classify CLI diagnostics only, never the model text or a source document."""
    kind = event.get('type')
    error = event.get('error') if kind == 'turn.failed' else event.get('item') if kind == 'item.completed' else event
    if not isinstance(error, dict) or (kind != 'turn.failed' and error.get('type') != 'error'):
        return None
    detail = ' '.join(str(error.get(key, '')) for key in ('code', 'type', 'status', 'message')).lower()
    detail = detail.replace('_', ' ').replace('-', ' ')
    if any(s in detail for s in ('quota', 'usage limit', 'usage exhausted', 'out of credits',
                                 'insufficient credits', 'insufficient balance', 'billing hard limit')):
        return 'model_insufficient_balance'
    if 'rate limit' in detail or 'too many requests' in detail or re.search(r'\b429\b', detail):
        return 'model_rate_limited'


def decode_events(data, status=0, *, astra=False):
    """Return eligible answer text, allowlisted usage, and the transport outcome."""
    phase = 'new'
    thread_id = turn_id = None
    text = None
    completed = None
    failure = 'model_timeout' if status is None else 'model_transport'
    rejected = status != 0
    for line in data.splitlines():
        try:
            event = json.loads(line)
            kind = event['type']
            if astra and (limit := _limit_reason(event)):
                failure = limit
                rejected = True
            # Keep tracking the original turn even when the answer is ineligible.
            if kind == 'thread.started':
                if phase != 'new':
                    phase = 'closed'
                    raise ValueError
                thread_id = event.get('thread_id')
                phase = 'thread'
                continue
            if kind == 'turn.started' and phase != 'thread':
                phase = 'closed'
                raise ValueError
            item_event = kind in ('item.started', 'item.updated', 'item.completed')
            terminal_event = kind in ('turn.completed', 'turn.failed')
            in_turn = phase in ('turn', 'complete')
            if terminal_event and not in_turn:
                raise ValueError
            if kind == 'turn.started' or terminal_event or (item_event and in_turn):
                event_thread, event_turn = event.get('thread_id'), event.get('turn_id')
                if ((thread_id is not None and event_thread not in (None, thread_id))
                        or (turn_id is not None and event_turn not in (None, turn_id))):
                    raise ValueError
                if thread_id is None:
                    thread_id = event_thread
                if turn_id is None:
                    turn_id = event_turn
            if kind == 'turn.started':
                phase = 'turn'
                continue
            if terminal_event:
                if kind == 'turn.failed':
                    rejected = True
                    continue
                if completed is not None:
                    return None, {}, failure
                completed = event
                phase = 'complete'
                continue
            if rejected:
                continue
            if kind == 'item.completed' and event['item']['type'] == 'error':
                # The CLI uses this item for both notices and model reroutes.
                message = event['item']['message']
                if not isinstance(message, str):
                    raise ValueError
                if astra:
                    notice = message.lower()
                    rejected = any(word in notice for word in ('rerout', 'model', 'effort', 'reasoning', 'gpt-'))
                else:
                    rejected = message.startswith('model rerouted:')
                continue
            if item_event and phase == 'turn':
                item = event['item']
                if item['type'] == 'agent_message' and kind == 'item.completed':
                    text = item['text']
                    if not isinstance(text, str):
                        raise ValueError
                elif item['type'] not in ('reasoning', 'agent_message'):
                    raise ValueError
            else:
                raise ValueError
        except (ValueError, TypeError, KeyError, RecursionError):
            rejected = True
    if completed is None:
        return None, {}, failure

    usage = {}
    reported = completed.get('usage')
    if isinstance(reported, dict):
        usage = {column: runtime.token_count(reported.get(key)) for key, column in _USAGE.items()}
        usage['cost'], usage['currency'] = runtime.provider_cost(reported.get('cost'), reported.get('currency'))
    if rejected or phase != 'complete' or text is None:
        return None, usage, failure
    return text, usage, None


def _spawn(entry, *args, **options):
    return subprocess.Popen(
        [sys.executable, '-I', '-c', _LAUNCHER, str(REPO_ROOT), entry, *map(str, args)],
        cwd='/', stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        **options)


def _become_subreaper():
    # PR_SET_CHILD_SUBREAPER adopts orphaned descendants across process groups and sessions.
    if ctypes.CDLL(None, use_errno=True).prctl(36, 1, 0, 0, 0) != 0:
        raise CollectError('model_unavailable')


def _reap(process):
    """Terminate and reap direct children as they are adopted, until there are none."""
    deadline = time.monotonic() + TERM_SECONDS
    children = Path(f'/proc/self/task/{os.getpid()}/children')
    term_sent = set()
    while True:
        process.poll()
        try:
            while (pid := os.waitpid(-1, os.WNOHANG)[0]):
                term_sent.discard(pid)
        except ChildProcessError:
            return
        sig = signal.SIGKILL if time.monotonic() >= deadline else signal.SIGTERM
        for child in children.read_text().split():
            pid = int(child)
            if sig == signal.SIGTERM and pid in term_sent:
                continue
            try:
                os.kill(pid, sig)
                term_sent.add(pid)
            except ProcessLookupError:
                pass
        time.sleep(0.02)


def _run(control, command, cwd, env, prompt, timeout):
    """Read bounded stdout, using a None exit status if the deadline expires."""
    deadline = time.monotonic() + timeout
    with tempfile.TemporaryFile(dir=env['TMPDIR']) as stdin:
        stdin.write(prompt)
        stdin.seek(0)
        try:
            process = subprocess.Popen(command, cwd=cwd, env=env, stdin=stdin, stdout=subprocess.PIPE,
                                       stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True)
        except OSError:
            raise CollectError('model_unavailable') from None
        try:
            with process.stdout, selectors.DefaultSelector() as events:
                events.register(control, selectors.EVENT_READ, 'control')
                events.register(process.stdout, selectors.EVENT_READ, 'stdout')
                data = bytearray()
                eof = False
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return bytes(data), None
                    for key, _ in events.select(min(remaining, 0.05) if eof else remaining):
                        if key.data == 'control':
                            # The collector sends nothing between launch and validation.
                            raise CollectError('model_interrupted')
                        chunk = os.read(key.fd, min(8192, STDOUT_LIMIT - len(data) + 1))
                        if chunk:
                            data.extend(chunk)
                            if len(data) > STDOUT_LIMIT:
                                raise CollectError('model_transport')
                        else:
                            events.unregister(key.fileobj)
                            eof = True
                    if eof and (status := process.poll()) is not None:
                        return bytes(data), status
        finally:
            _reap(process)


def _dispatch(control, reader, db, executable, verify, timeout, work_root, auth_home, auth, attempt_fd, pin):
    run = partial(_run, control)
    decode = partial(decode_events, astra=pin == codex_profile.ASTRA)
    if verify or pin == codex_profile.ASTRA:
        check = work_root / 'check'
        check.mkdir(mode=0o700)
        try:
            if not codex_profile.verify(executable, check, run, decode, pin):
                raise CollectError('model_unavailable')
        except CollectError:
            raise CollectError('model_unavailable') from None

    launch = work_root / 'launch'
    launch.mkdir(mode=0o700)
    command = codex_profile.profile(executable, launch, pin) + ['-']
    env = codex_profile.environment(launch, auth_home, auth, pin)
    _send(control, {'ready': True})
    request = _receive(reader)
    from . import source_metrics
    from ..source_revocations import directory
    source_metrics.validate_keys(directory(db), request.get('sources'))
    prompt = (request['instruction'] + '\n\n' + request['content']).encode()

    def notify_reaper(attempt):
        # Publish the ID before committing so the reaper can find the row
        # even if the supervisor dies immediately after commit.
        try:
            os.write(attempt_fd, str(attempt).encode())
        except BrokenPipeError:
            pass  # The supervisor still owns the inference lock.

    attempt = runtime.dispatched_at(db, 'codex', pin.model, 'completion', request['at'],
                                    request['chars'], estimated_output_tokens=request['estimated_output_tokens'],
                                    on_insert=notify_reaper)
    usage = {}
    ack = {}
    outcome = 'model_interrupted'
    try:
        _send(control, {'attempt': attempt})
        try:
            text, usage, reason = decode(*run(command, launch / 'work', env, prompt, timeout))
        except CollectError as error:
            reason = error.reason
        runtime.record_codex_usage(db, attempt, **usage)
        result = {'usage': usage}
        if reason:
            outcome = reason
            result['reason'] = reason
        else:
            result['text'] = text
        _send(control, result)
        control.settimeout(ACK_SECONDS)
        ack = _receive(reader)
        if reason is None and (ack['outcome'] == 'ok' or ack['outcome'] in _OUTCOMES):
            outcome = ack['outcome']
    finally:
        if pin == codex_profile.ASTRA:
            runtime.finished(db, attempt, outcome, **usage, channel=request['channel'],
                             split_child=request['split_child'], invalid_reason=ack.get('invalid_reason'),
                             isolated_items=ack.get('isolated_items', 0))
        else:
            runtime.finish_codex(db, attempt, outcome)


def _supervise(control_fd, lock_fd, attempt_fd, work_root, directory, executable, verify, timeout, model):
    lock_fd, attempt_fd = int(lock_fd), int(attempt_fd)
    auth_home = Path(os.environ['CODEX_HOME'])
    auth = {key: os.environ[key] for key in codex_profile.AUTH_ENV if key in os.environ}
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM, 0, fileno=int(control_fd)) as control, control.makefile('rb') as reader:
            control.settimeout(ACK_SECONDS)
            try:
                _become_subreaper()
                with closing(runtime.connect(directory)) as db:
                    pin = {p.model: p for p in (codex_profile.LEGACY, codex_profile.ASTRA)}[model]
                    _dispatch(control, reader, db, Path(executable), verify == '1',
                              float(timeout), Path(work_root), auth_home, auth, attempt_fd, pin)
                    # The CLI tree is gone and the outcome is durable. Unlock
                    # both copies of the shared descriptor before draining JSONL.
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                    try:
                        _send(control, {'finished': True})
                    finally:
                        runtime.export_usage(directory, db)
            except CollectError as error:
                _send_error(control, error.reason)
            except (OSError, EOFError, sqlite3.Error, ValueError, TypeError, KeyError):
                _send_error(control, 'model_unavailable')
    finally:
        try:
            # The reaper also owns this path if the supervisor is killed.
            shutil.rmtree(work_root)
        finally:
            os.close(attempt_fd)
            os.close(lock_fd)


def _reaper(control_fd, lock_path, directory, executable, verify, timeout, model):
    os.umask(0o077)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM, 0, fileno=int(control_fd)) as control:
        try:
            _become_subreaper()
            lock = Path(lock_path)
            deadline = time.monotonic() + LOCK_SECONDS
            while time.monotonic() < deadline:
                if select.select([control], [], [], 0)[0]:
                    return
                try:
                    with (private_io.lock(lock) as lock_fd,
                          tempfile.TemporaryDirectory(dir=lock.parent) as work_root):
                        read_fd, write_fd = os.pipe()
                        with os.fdopen(read_fd, 'rb') as receipt, os.fdopen(write_fd, 'wb') as notification:
                            # Both holders share the flock through process cleanup.
                            supervisor = _spawn('_supervise', control_fd, lock_fd, write_fd, work_root,
                                                directory, executable, verify, timeout, model,
                                                pass_fds=(control.fileno(), lock_fd, write_fd), process_group=0)
                            notification.close()
                            control.close()
                            try:
                                supervisor.wait()
                            finally:
                                _reap(supervisor)
                            attempt = receipt.read()
                        if (Path(directory) / 'collect-runtime.sqlite3').exists():
                            with closing(runtime.connect(directory)) as db:
                                # A completed supervisor can already have unlocked
                                # this descriptor and allowed another dispatch.
                                try:
                                    if attempt:
                                        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                                        runtime.finish_codex(db, int(attempt), 'model_interrupted')
                                except BlockingIOError:
                                    pass
                                finally:
                                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                                runtime.export_usage(directory, db)
                    return
                except private_io.Busy:
                    remaining = deadline - time.monotonic()
                    if remaining > 0:
                        select.select([control], [], [], min(0.05, remaining))
            raise CollectError('model_unavailable')
        except CollectError as error:
            _send_error(control, error.reason)
        except (OSError, EOFError, sqlite3.Error, ValueError, TypeError, KeyError):
            _send_error(control, 'model_unavailable')


def _send_error(control, reason):
    try:
        _send(control, {'reason': reason})
    except OSError:
        pass


class CodexExec:
    def __init__(self, *, executable=None, verify=True, timeout=RUN_SECONDS):
        self.executable = CLI if executable is None else Path(executable)
        self.verify = verify
        self.timeout = timeout

    def complete(self, state, content, instruction, estimated_output_tokens, validate, *,
                 astra=False, channel=None, split_child=False):
        if not available(self.executable):
            raise CollectError('missing_credentials')
        model = codex_profile.ASTRA.model if astra else MODEL
        timeout = ASTRA_SECONDS if astra else self.timeout
        verify = astra or self.verify
        chars = len(content) + len(instruction)
        reaper = None
        try:
            lock_path = _lock_path()
            # Keep the source auth location in the detached processes' environment.
            env = {key: os.environ[key] for key in codex_profile.AUTH_ENV if key in os.environ}
            auth_home = Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex')
            env['CODEX_HOME'] = str(auth_home.expanduser().resolve())
            control, child = socket.socketpair()
            with control, child, control.makefile('rb') as reader:
                reaper = _spawn('_reaper', child.fileno(), lock_path, state.active_dir, self.executable,
                                int(verify), timeout, model, env=env, pass_fds=(child.fileno(),),
                                start_new_session=True)
                child.close()
                control.settimeout(LOCK_SECONDS + (20 if verify else 2))
                ready = _receive(reader)
                if ready.get('ready') is not True:
                    raise CollectError(ready['reason'])
                from . import source_metrics
                _send(control, {'at': kst_now(state.clock).isoformat(), 'chars': chars,
                                'sources': source_metrics.checked_inputs(state.active_dir),
                                'estimated_output_tokens': estimated_output_tokens,
                                'content': content, 'instruction': instruction,
                                'channel': channel, 'split_child': split_child})
                control.settimeout(timeout + TERM_SECONDS + ACK_SECONDS)
                started = _receive(reader)
                if 'attempt' not in started:
                    raise CollectError(started['reason'])
                source_metrics.model_attempt(started['attempt'])
                state.reserve_model(chars, estimated_output_tokens)
                state.record_provider('codex')
                result = _receive(reader)
                state.reconcile_output(estimated_output_tokens, result['usage'].get('completion'))
                outcome = result.get('reason', 'ok')
                answer = None
                invalid = None
                metrics = {}
                if outcome == 'ok':
                    try:
                        answer = validate(result['text'])
                    except CollectError as error:
                        outcome = error.reason
                        if astra and isinstance(error, ModelInvalid):
                            invalid = error
                            metrics['invalid_reason'] = error.detail
                            if error.partial is not None:
                                metrics['isolated_items'] = error.partial.count(None)
                control.settimeout(ACK_SECONDS)
                _send(control, {'outcome': outcome, **metrics})
                if _receive(reader).get('finished') is not True:
                    raise CollectError('model_unavailable')
                if outcome != 'ok':
                    raise invalid or CollectError(outcome)
                return answer
        except TimeoutError:
            raise CollectError('model_timeout') from None
        except (OSError, EOFError, ValueError, TypeError, KeyError):
            raise CollectError('model_unavailable') from None
        finally:
            if reaper is not None:
                try:
                    reaper.wait(timeout=0.1)
                except subprocess.TimeoutExpired:
                    # The detached processes retain the lock through cleanup.
                    pass

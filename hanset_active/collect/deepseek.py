"""Collector model policies with shared DeepSeek health and usage accounting."""
import json
import os
import re
from contextlib import closing
from datetime import datetime
from enum import Enum

import requests

from ..fetcher import USER_AGENT
from ..locks import host_lock, hostname
from ..util.timeutil import KST, kst_now

from . import CollectError, ModelInvalid, codex_exec, runtime
from .config import ASTRA, DEFAULT_MODEL, GLM_MODEL, QWEN_MODEL, configured_model
from .credentials import qwen_key
from .ground import INSTRUCTION

ENDPOINT = 'https://api.deepseek.com/chat/completions'
BALANCE_ENDPOINT = 'https://api.deepseek.com/user/balance'
OUTPUT_TOKENS_PER_ITEM = 1200
MAX_BATCH_ITEMS = 6
INPUT_LIMIT = 24_000
BODY_LIMIT = 256_000
INSTRUCTION_ALLOWANCE = 2_000
DEEPSEEK_TIMEOUT = (5, 20)
DEEPSEEK_EXTRAS = {
    'response_format': {'type': 'json_object'},
    'thinking': {'type': 'disabled'},
}

GLM_ENDPOINT = 'https://api.z.ai/api/coding/paas/v4/chat/completions'
GLM_TIMEOUT = (5, 60)
GLM_EXTRAS = {
    'response_format': {'type': 'json_object'},
    'thinking': {'type': 'disabled'},
}

QWEN_ENDPOINT = 'https://token-plan.maas.qwencloudapi.com/compatible-mode/v1/chat/completions'
QWEN_TIMEOUT = (5, 60)
# Qwen thinking can consume the output cap without producing JSON content.
QWEN_EXTRAS = {'enable_thinking': False}

_HTTP_ERRORS = {
    400: 'model_invalid', 401: 'model_auth', 402: 'model_insufficient_balance',
    403: 'model_auth', 404: 'model_unavailable', 408: 'model_timeout', 429: 'model_rate_limited',
}
_API_ERRORS = {
    'insufficient_balance': 'model_insufficient_balance',
    'insufficient_quota': 'model_insufficient_balance',
    'quota_exceeded': 'model_insufficient_balance',
    'usage_exhausted': 'model_insufficient_balance',
    'billing_hard_limit_reached': 'model_insufficient_balance',
    'invalid_api_key': 'model_auth',
    'model_not_found': 'model_unavailable',
    'rate_limit_exceeded': 'model_rate_limited',
    'service_unavailable': 'model_unavailable',
    'provider_unavailable': 'model_unavailable',
}
QWEN_RESUMES_AT = datetime(2026, 12, 12, tzinfo=KST)
# 2026-12-16 준태님 (SideHustleProject 11:50 KST 전달): collection pipeline runs on DeepSeek.
# Default: ranking and extraction use DeepSeek only; on DeepSeek failure (429, insufficient
# balance, ...) the call stops with that reason and never falls back to Qwen or Codex.
# HANSET_COLLECT_MODEL_ONLY=qwen restores the 12/14 Qwen-only mode;
# HANSET_COLLECT_MODEL_ONLY='' (empty) restores the DeepSeek/Codex/Qwen chain.
MODEL_ONLY_ENV = 'HANSET_COLLECT_MODEL_ONLY'
# Serial admission leaves room for verification, a final turn and checkpointing
# before the 25-minute scheduler deadline. These counters never span runs.
ASTRA_MAX_CALLS = 24
ASTRA_DISPATCH_SECONDS = 18 * 60
# Strict scheduled-time provider verification. When set to a known provider,
# ask() holds model calls unless model_only() matches exactly. Unset/empty
# keeps the current silent fallback behavior (including the typo->deepseek path).
STRICT_PROVIDER_ENV = 'HANSET_COLLECT_STRICT_PROVIDER'


def model_only():
    raw = os.environ.get(MODEL_ONLY_ENV, 'deepseek')
    if raw == '':
        return ''  # explicit legacy opt-in only
    provider = raw.strip().lower()
    return provider if provider in ('qwen', 'glm', 'codex') else 'deepseek'


def strict_provider():
    raw = os.environ.get(STRICT_PROVIDER_ENV, '').strip().lower()
    return raw if raw in ('deepseek', 'qwen', 'glm', 'codex') else None


_TRANSIENT = frozenset({'rate_limited', 'timeout', 'transport'})
_CONFIRMED = 'confirmed_'
_GLM_HOLDS = frozenset({'insufficient_balance', 'auth', 'rate_limited'})


class Policy(Enum):
    EXTRACTION = 'extraction'
    RANKING = 'ranking'


AVAILABILITY_REASONS = frozenset({'model_rate_limited', 'model_insufficient_balance', 'model_unavailable',
                                  'model_budget_exhausted', 'model_provider_mismatch'})


def deepseek_key():
    key = os.environ.get('DEEPSEEK_API_KEY', '').strip()
    return key if '\n' not in key and '\x00' not in key and len(key) <= 300 else ''


def glm_key():
    key = os.environ.get('ZAI_CODING_PLAN_API_KEY')
    if key is None:
        key = os.environ.get('ZAI_API_KEY', '')
    key = key.strip()
    return key if 8 <= len(key) <= 300 and re.fullmatch(r'[A-Za-z0-9._~+/-]+=*', key) else ''


def eligible_qwen_key(clock):
    return qwen_key() if kst_now(clock) >= QWEN_RESUMES_AT else ''


def _selected_key(only, clock):
    if only == 'glm':
        return glm_key()
    if only == 'qwen':
        return eligible_qwen_key(clock)
    return deepseek_key()


def credentials_present(clock):
    only = model_only()
    if only == 'codex':
        return codex_exec.available()
    if only:
        return bool(_selected_key(only, clock))
    return bool(deepseek_key() or eligible_qwen_key(clock) or codex_exec.available())


def new_qwen_session():
    session = requests.Session()
    session.trust_env = False
    return session


def encode_payload(documents):
    return json.dumps(documents, ensure_ascii=False, separators=(',', ':'), allow_nan=False)


def fits(content, instruction):
    return len(content) + max(len(instruction), INSTRUCTION_ALLOWANCE) <= INPUT_LIMIT


def _usage(envelope):
    usage = envelope.get('usage')
    if not isinstance(usage, dict):
        return {}
    cost, currency = runtime.provider_cost(usage.get('cost'), usage.get('currency'))
    return {'prompt': runtime.token_count(usage.get('prompt_tokens')),
            'completion': runtime.token_count(usage.get('completion_tokens')), 'cost': cost, 'currency': currency}


def _response(request, endpoint, key, *, host_dir, timeout, attempt=None, **kwargs):
    with host_lock(host_dir, hostname(endpoint)):
        if attempt is not None:
            from . import source_metrics
            source_metrics.checked_inputs(host_dir)
            source_metrics.model_attempt(attempt)
        return _locked_response(request, endpoint, key, timeout=timeout, **kwargs)


def _locked_response(request, endpoint, key, *, timeout, **kwargs):
    response = None
    try:
        response = request(endpoint, headers={'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json',
                                              'User-Agent': USER_AGENT},
                           timeout=timeout, allow_redirects=False, stream=True, **kwargs)
        status = response.status_code
        http_error = _HTTP_ERRORS.get(status, 'model_transport') if status != 200 else None
        try:
            body = bytearray()
            for chunk in response.iter_content(8192):
                body.extend(chunk)
                if len(body) > BODY_LIMIT:
                    raise ModelInvalid('response_envelope')
            envelope = json.loads(body, object_pairs_hook=_pairs, parse_constant=_invalid_constant)
        except (CollectError, requests.RequestException, UnicodeError, ValueError, TypeError, RecursionError):
            if http_error == 'model_invalid':
                raise ModelInvalid('http_bad_request') from None
            if http_error:
                raise CollectError(http_error) from None
            raise
        error = envelope.get('error') if isinstance(envelope, dict) else None
        error_code = error.get('code') if isinstance(error, dict) else None
        reason = _API_ERRORS.get(error_code) if isinstance(error_code, str) else None
        if endpoint == GLM_ENDPOINT and error_code in (1113, '1113'):
            reason = 'model_insufficient_balance'
        if endpoint in (ENDPOINT, BALANCE_ENDPOINT, GLM_ENDPOINT):
            # HTTP 402 always sets the balance latch. Explicit balance and auth
            # codes can also take precedence over a retryable HTTP status.
            if status == 402 or (status in (401, 403, 408, 429)
                                 and reason not in ('model_insufficient_balance', 'model_auth')):
                reason = http_error
        if reason or http_error or error is not None:
            if not reason and http_error == 'model_invalid':
                raise ModelInvalid('http_bad_request')
            raise CollectError(reason or http_error or 'model_transport')
        if not isinstance(envelope, dict):
            raise ModelInvalid('response_envelope')
        return envelope
    except requests.Timeout:
        raise CollectError('model_timeout') from None
    except requests.RequestException:
        raise CollectError('model_transport') from None
    except (UnicodeError, ValueError, TypeError, RecursionError):
        raise ModelInvalid('response_envelope') from None
    finally:
        if response is not None:
            response.close()


def _pairs(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ModelInvalid('duplicate_key')
    return value


def _invalid_constant(_value):
    raise ModelInvalid('json_parse')


def _completion_json(envelope, provider, *, metrics=None):
    try:
        choices = envelope['choices']
        if not isinstance(choices, list) or len(choices) != 1:
            raise ModelInvalid('response_envelope')
        choice = choices[0]
        if choice.get('finish_reason') not in (None, 'stop'):
            raise ModelInvalid('finish_reason')
        content = choice['message']['content']
        if not isinstance(content, str):
            raise ModelInvalid('response_envelope')
    except (AttributeError, IndexError, KeyError, ValueError, TypeError, RecursionError):
        raise ModelInvalid('response_envelope') from None

    content = content.strip()
    if provider in ('deepseek', 'qwen', 'glm') and content.startswith('```'):
        fence = re.fullmatch(r'```json[ \t]*\r?\n(.*?)\r?\n```', content, re.DOTALL)
        if not fence or '```' in fence[1]:
            raise ModelInvalid('fence')
        parsed = decode_answer(fence[1])
        if metrics is not None:
            metrics['fence_recovered'] = True
        return parsed
    return decode_answer(content)


def decode_answer(content):
    try:
        parsed = json.loads(content, object_pairs_hook=_pairs, parse_constant=_invalid_constant)
    except (ValueError, TypeError, RecursionError):
        raise ModelInvalid('json_parse') from None
    if not isinstance(parsed, dict):
        raise ModelInvalid('batch_schema')
    return parsed


class DeepSeek:
    """A run-scoped router shared by ranking and extraction."""
    scheduled = False

    def __init__(self, state, *, model=DEFAULT_MODEL, session=None, qwen_session=None, codex=None, started=None,
                 deadline=None):
        self.state = state
        self.model = configured_model(model)
        self.session = session
        self.qwen_session = qwen_session
        self._owned = []
        self.codex = codex if codex is not None else codex_exec.CodexExec()
        self._started = state.clock.monotonic() if started is None else started
        self._astra_calls = 0
        self._astra_stop = None
        self.quota = {}
        self._balance_latched = False
        self._glm_balance_latched = False
        self._legacy_export_pending = False
        self.last_model = None
        self.last_attempt_id = None
        self.provider_mismatch = False
        self.deadline = deadline
        self.deadline_exhausted = False

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()

    def close(self):
        for session in self._owned:
            session.close()
        self._owned.clear()
        if self._legacy_export_pending:
            # Include the final batch even if another exporter holds usage.lock
            # and has already queried for its last row.
            codex_exec.schedule_recovery(self.state.active_dir, wait_for_export=True)
            self._legacy_export_pending = False

    def _session(self, provider):
        attr = 'qwen_session' if provider == 'qwen' else 'session'
        session = getattr(self, attr)
        if session is None:
            session = new_qwen_session()
            setattr(self, attr, session)
            self._owned.append(session)
        return session

    def _remember_health(self, db, outcome, *, confirmed=False):
        runtime.remember_health(db, 'deepseek', self.state.clock,
                                _CONFIRMED + outcome if confirmed else outcome)
        if outcome == 'insufficient_balance':
            self._latch_balance()

    def _latch_balance(self):
        self._balance_latched = True
        self.state.deepseek_skipped = 'insufficient_balance'

    def _probe(self, db, key):
        attempt = runtime.dispatched(db, 'deepseek', self.model, 'probe', self.state.clock, 0, 0)
        try:
            envelope = _response(self._session('deepseek').get, BALANCE_ENDPOINT, key,
                                 host_dir=self.state.active_dir, timeout=DEEPSEEK_TIMEOUT)
            available = envelope.get('is_available')
            if type(available) is not bool or not isinstance(envelope.get('balance_infos', []), list):
                raise ModelInvalid('response_envelope')
            outcome = 'healthy' if available else 'insufficient_balance'
        except CollectError as error:
            outcome = 'unavailable' if error.reason == 'model_invalid' else error.reason.removeprefix('model_')
        runtime.finished(db, attempt, outcome)
        return outcome

    def _deepseek_hold(self, db, key, *, single=False):
        if self._balance_latched:
            return 'model_insufficient_balance'
        health = runtime.health(db, 'deepseek', self.state.clock)
        if health == 'insufficient_balance':
            self._latch_balance()
        if health == 'invalid' or health in _TRANSIENT:
            # Recheck legacy malformed probes and unconfirmed transient failures.
            health = None
        if health is None and key:
            health = self._probe(db, key)
            if health in _TRANSIENT and not single and not (self.scheduled and health == 'rate_limited'):
                self.state.clock.sleep(1)
                health = self._probe(db, key)
            self._remember_health(db, health, confirmed=health in _TRANSIENT)
        if health and health != 'healthy':
            return 'model_' + health.removeprefix(_CONFIRMED)
        return None

    def _complete(self, db, provider, key, content, instruction, output, validate, *, retried=False):
        model, endpoint, timeout, extras = {
            'deepseek': (self.model, ENDPOINT, DEEPSEEK_TIMEOUT, DEEPSEEK_EXTRAS),
            'qwen': (QWEN_MODEL, QWEN_ENDPOINT, QWEN_TIMEOUT, QWEN_EXTRAS),
            'glm': (GLM_MODEL, GLM_ENDPOINT, GLM_TIMEOUT, GLM_EXTRAS),
        }[provider]
        # A scheduled run approaching its soft deadline holds only new long
        # completions. This gate is separate from dispatch_stop and never
        # touches fetch/search/extract or the ASTRA admission contract.
        if self.deadline is not None and self.state.clock.monotonic() + timeout[1] >= self.deadline:
            self.deadline_exhausted = True
            raise CollectError('model_budget_exhausted')
        payload = {'model': model, 'messages': [{'role': 'system', 'content': instruction},
                                               {'role': 'user', 'content': content}],
                   'temperature': 0, 'stream': False, 'max_tokens': output,
                   **extras}
        chars = len(content) + len(instruction)
        from . import source_metrics
        source_metrics.checked_inputs(self.state.active_dir)
        self.state.reserve_model(chars, output)
        attempt = runtime.dispatched(db, provider, model, 'completion', self.state.clock, chars, output)
        self.last_attempt_id = attempt
        self.state.record_provider(provider)
        usage, outcome, completion_received = {}, 'model_interrupted', False
        metrics = {'channel': self.channel, 'split_child': self.split_child}
        try:
            envelope = _response(self._session(provider).post, endpoint, key, attempt=attempt,
                                 host_dir=self.state.active_dir, timeout=timeout, json=payload)
            usage = _usage(envelope)
            completion_received = isinstance(envelope.get('choices'), list) and bool(envelope['choices'])
            result = validate(_completion_json(envelope, provider, metrics=metrics))
            outcome = 'ok'
        except CollectError as error:
            outcome = error.reason
            if outcome == 'model_invalid':
                metrics['invalid_reason'] = getattr(error, 'detail', 'unknown')
                if isinstance(error, ModelInvalid) and error.partial is not None:
                    metrics['isolated_items'] = error.partial.count(None)
            raise
        finally:
            runtime.finished(db, attempt, outcome, **usage, **metrics)
            self.state.reconcile_output(output, usage.get('completion'))
            if provider == 'deepseek':
                reason = outcome.removeprefix('model_')
                # A received completion establishes transport and balance health
                # even when the channel validator rejects its contents.
                if completion_received:
                    self._remember_health(db, 'healthy')
                elif reason in _TRANSIENT:
                    if retried:
                        self._remember_health(db, reason, confirmed=True)
                elif reason not in ('invalid', 'interrupted'):
                    self._remember_health(db, reason)
        self.last_model = model
        return result

    def _complete_deepseek(self, db, key, batch, policy):
        try:
            return self._complete(db, 'deepseek', key, *batch)
        except CollectError as error:
            if (policy is Policy.RANKING or error.reason.removeprefix('model_') not in _TRANSIENT
                    or (self.scheduled and error.reason == 'model_rate_limited')):
                raise
        self.state.clock.sleep(1)
        return self._complete(db, 'deepseek', key, *batch, retried=True)

    def _ask_glm(self, db, key, batch):
        if self._glm_balance_latched:
            raise CollectError('model_insufficient_balance')
        health = runtime.health(db, 'glm', self.state.clock)
        if health in _GLM_HOLDS:
            self._glm_balance_latched = health == 'insufficient_balance'
            raise CollectError('model_' + health)
        try:
            result = self._complete(db, 'glm', key, *batch)
        except CollectError as error:
            reason = error.reason.removeprefix('model_')
            if reason in _GLM_HOLDS:
                self._glm_balance_latched = reason == 'insufficient_balance'
                runtime.remember_health(db, 'glm', self.state.clock, reason)
            raise
        runtime.remember_health(db, 'glm', self.state.clock, 'healthy')
        return result

    def dispatch_stop(self, prior_failure=None, *, delay=0):
        """Check admission after any mandatory wait, preserving earlier failures."""
        if model_only() != 'codex':
            return None
        if self._astra_stop:
            return self._astra_stop
        if (self._astra_calls >= ASTRA_MAX_CALLS
                or self.state.clock.monotonic() - self._started + delay >= ASTRA_DISPATCH_SECONDS):
            return prior_failure or 'model_budget_exhausted'

    def _ask_astra(self, db, batch):
        if reason := self.dispatch_stop():
            raise CollectError(reason)
        health = runtime.health(db, 'codex', self.state.clock)
        if health in ('insufficient_balance', 'rate_limited'):
            self._astra_stop = 'model_' + health
            raise CollectError(self._astra_stop)
        content, instruction, output, validate = batch
        self._astra_calls += 1
        try:
            result = self.codex.complete(self.state, content, instruction, output,
                                         lambda answer: validate(decode_answer(answer)),
                                         astra=True, channel=self.channel, split_child=self.split_child)
        except CollectError as error:
            if error.reason != 'model_invalid':
                self._astra_stop = error.reason
            if error.reason in ('model_rate_limited', 'model_insufficient_balance'):
                runtime.remember_health(db, 'codex', self.state.clock, error.reason.removeprefix('model_'))
            raise
        runtime.remember_health(db, 'codex', self.state.clock, 'healthy')
        self.last_model = ASTRA.model
        return result

    def _ask_qwen(self, db, key, content, instruction, output, validate):
        if self.state.qwen_skipped is not None:
            raise CollectError('model_insufficient_balance')
        outcome, fresh = runtime.health_observation(db, 'qwen', self.state.clock)
        recovering = outcome == 'insufficient_balance'
        if recovering:
            # Keep the invocation on hold until a recovery response decodes.
            self.state.qwen_skipped = 'insufficient_balance'
            if fresh:
                raise CollectError('model_insufficient_balance')

        def on_decoded(answer):
            if recovering:
                runtime.remember_health(db, 'qwen', self.state.clock, 'healthy')
                self.state.qwen_skipped = None
            return validate(answer)

        try:
            return self._complete(db, 'qwen', key, content, instruction, output, on_decoded)
        except CollectError as error:
            if error.reason == 'model_insufficient_balance':
                self.state.qwen_skipped = 'insufficient_balance'
                runtime.remember_health(db, 'qwen', self.state.clock, 'insufficient_balance')
            raise

    def _rank(self, db, batch, qwen, deepseek):
        reason = None
        if qwen:
            try:
                return self._ask_qwen(db, qwen, *batch)
            except CollectError as error:
                if error.reason == 'model_invalid':
                    raise
                reason = error.reason
        hold = self._deepseek_hold(db, deepseek)
        if deepseek and not hold:
            return self._complete_deepseek(db, deepseek, batch, Policy.RANKING)
        raise CollectError(reason or hold or 'missing_credentials')

    def _extract(self, db, batch, qwen, deepseek):
        hold = self._deepseek_hold(db, deepseek)
        deepseek_reason = None
        if deepseek and not hold:
            try:
                return self._complete_deepseek(db, deepseek, batch, Policy.EXTRACTION)
            except CollectError as error:
                if error.reason == 'model_invalid':
                    raise
                deepseek_reason = error.reason

        content, instruction, output, validate = batch
        try:
            result = self.codex.complete(self.state, content, instruction, output,
                                         lambda answer: validate(decode_answer(answer)))
        except CollectError as error:
            codex_reason = error.reason
        else:
            self.last_model = codex_exec.MODEL
            return result

        qwen_reason = None
        if qwen:
            try:
                return self._ask_qwen(db, qwen, *batch)
            except CollectError as error:
                if error.reason == 'model_invalid':
                    raise
                qwen_reason = error.reason
        if codex_reason == 'model_invalid':
            raise CollectError(codex_reason)
        raise CollectError(deepseek_reason or qwen_reason or hold or codex_reason)

    def _reconfirm_once(self, db, provider, key, batch):
        """One completion at most, with no fallback or repeated health probe."""
        if provider == 'glm':
            return self._ask_glm(db, key, batch)
        if provider == 'qwen':
            # Qwen already makes one completion and maintains its balance latch.
            return self._ask_qwen(db, key, *batch)
        if provider != 'deepseek':
            raise CollectError('model_unavailable')
        hold = self._deepseek_hold(db, key, single=True)
        if hold:
            raise CollectError(hold)
        return self._complete(db, provider, key, *batch, retried=True)

    def ask(self, documents, *, policy, instruction=INSTRUCTION, validate=lambda answer: answer, split_child=False,
            reconfirm_provider=None):
        self.last_model = None
        self.last_attempt_id = None
        content = encode_payload(documents)
        count = len(documents) if isinstance(documents, list) else 1
        if not 1 <= count <= MAX_BATCH_ITEMS or not fits(content, instruction):
            raise CollectError('model_input_limit')
        batch = content, instruction, OUTPUT_TOKENS_PER_ITEM * count, validate
        self.channel, self.split_child = policy.value, split_child
        only = model_only()
        expected = strict_provider()
        if expected and only != expected:
            # Config hold only: no dispatch, no cost, no provider health write.
            self.provider_mismatch = True
            self.state.provider_mismatch = True
            raise CollectError('model_provider_mismatch')
        if (self.scheduled or only == 'codex') and only in self.quota:
            raise CollectError(self.quota[only])
        single = reconfirm_provider is not None
        if single and (not only or only != reconfirm_provider):
            raise CollectError('model_unavailable')
        with closing(runtime.connect(self.state.active_dir)) as db:
            try:
                if only == 'codex':
                    return self._ask_astra(db, batch)
                if only:
                    key = _selected_key(only, self.state.clock)
                    if not key:
                        raise CollectError('missing_credentials')
                    if single:
                        return self._reconfirm_once(db, only, key, batch)
                    if only == 'glm':
                        return self._ask_glm(db, key, batch)
                    if only == 'qwen':
                        return self._ask_qwen(db, key, *batch)
                    hold = self._deepseek_hold(db, key)
                    if hold:
                        raise CollectError(hold)
                    return self._complete_deepseek(db, key, batch, policy)
                qwen = eligible_qwen_key(self.state.clock)
                deepseek = deepseek_key()
                if policy is Policy.RANKING:
                    return self._rank(db, batch, qwen, deepseek)
                return self._extract(db, batch, qwen, deepseek)
            except CollectError as error:
                if ((self.scheduled or only == 'codex') and only
                        and error.reason in ('model_rate_limited', 'model_insufficient_balance')):
                    self.quota[only] = error.reason
                raise
            finally:
                if runtime.usage_index_ready(db):
                    runtime.export_usage(self.state.active_dir, db, limit=8)
                else:
                    self._legacy_export_pending = True

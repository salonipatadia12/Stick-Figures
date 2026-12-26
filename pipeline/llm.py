"""One way to ask a language model for text or JSON, whichever provider writes the scripts.

    generate(system, user, json_schema=None, max_tokens=8000)  -> str
    generate_batch([dict(system=..., user=..., ...), ...])      -> [str, ...]   (parallel, order kept)
    is_available()                                              -> bool
    unload()                                                    -> frees the model's memory (Ollama keep_alive=0)

SCRIPT_PROVIDER=ollama (the default): a local model through Ollama's HTTP API (OLLAMA_HOST, OLLAMA_MODEL). Structured
output is Ollama's JSON-schema `format`, which constrains decoding, so the answer always parses and enum fields
(recipes, verbs, sound names) can only take allowed values. Every call is free and is recorded in the episode's
ledger at $0.00 with provider 'ollama'; answers are cached by hash(system + user + model + schema + options).

SCRIPT_PROVIDER=claude-code (user 2026-11-17; the Mac worker's default since 2026-11-18): everything as with ollama, except that
the calls made inside `with claude_route():` (the script step: core answer, plan, outline, whole scripts, judge, fact
check) go to headless Claude Code on the subscription login (pipeline/claude_code.py), each call's time logged.

SCRIPT_PROVIDER=anthropic: the same call through the Anthropic API, budgeted in the ledger before it is sent (no
retries). research/story/script keep their own Anthropic requests; this branch is for callers of this module.

Memory (16 GB Macs run FLUX right after the script step): calls use a 4096-token context unless one needs more, at
most OLLAMA_PARALLEL (2) run at once, and a step ends with unload() so the model leaves memory.
"""
from __future__ import annotations

import concurrent.futures
import contextlib
import contextvars
import json
import threading
import time

from . import config

CHARS_PER_TOKEN = 3.8           # measured ~4.3 for these prompts on qwen2.5; a little high, to pick the context window
BIG_CTX = 8192
REQUEST_TIMEOUT_S = 900
_ledger_lock = threading.Lock()
# 2026-11-15 bench: another app on this Mac (a separate project's worker) called ibm/granite3.3-guardian on the same
# Ollama; the two models evicted each other every few seconds for 25 minutes and one 30-token judge call took 863 s.
# Before each call, a model of another app that is loaded is waited out (at most FOREIGN_WAIT_S), and the wait logged.
FOREIGN_WAIT_S, FOREIGN_POLL_S = 600, 15
CONTENTION = []                 # [{at, waited_s, others, model}] this process waited for another app's model


class LLMError(RuntimeError):
    pass


class ClaudeCodeDown(LLMError):
    """Claude Code cannot be used (no login, a usage limit): the route is down and the step falls back."""


class Route:
    """The calls of one script step sent to Claude Code: the model, why it went down ('' while it works), each call."""

    def __init__(self, model: str):
        self.model, self.down, self.calls = model, '', []
        self._lock = threading.Lock()

    def summary(self) -> dict:
        secs = [c['seconds'] for c in self.calls if c.get('seconds') is not None and not c.get('cached')]
        return dict(model=self.model, calls=len(self.calls), cached=sum(1 for c in self.calls if c.get('cached')),
                    seconds=round(sum(secs), 1), mean_s=round(sum(secs) / len(secs), 1) if secs else 0.0,
                    max_s=max(secs) if secs else 0.0, down=self.down,
                    api_equivalent_usd=round(sum(c.get('api_equivalent_usd') or 0 for c in self.calls), 4),
                    by_step={k: sum(1 for c in self.calls if c['step'] == k) for k in dict.fromkeys(c['step'] for c in self.calls)},
                    by_detail=self.by_detail())

    def by_detail(self) -> dict:
        """{what: calls} with the numbers taken out ("whole script 3" -> "whole script"), in the order first made."""
        import re
        out = {}
        for c in self.calls:
            what = re.sub(r'\s+', ' ', re.sub(r'\b[bq]?\d+\b', '', (c.get('detail') or c['step']).split(':')[0])).strip()
            out[what or c['step']] = out.get(what or c['step'], 0) + 1
        return out


_ROUTE: contextvars.ContextVar = contextvars.ContextVar('stick_llm_route', default=None)


@contextlib.contextmanager
def claude_route(model: str | None = None):
    """Inside: generate() goes to Claude Code (config.claude_code_model unless `model`). Yields the Route."""
    r = Route(model or config.claude_code_model())
    token = _ROUTE.set(r)
    try:
        yield r
    finally:
        _ROUTE.reset(token)


def active_route():
    """The Claude Code route of this call, None when calls go to Ollama."""
    return _ROUTE.get()


def run_parallel(fn, items: list, workers: int | None = None) -> list:
    """[fn(x) for x in items], in order; at once (config.claude_code_parallel) when calls go to Claude Code, one after
    another on Ollama (its server runs one at a time). An exception is returned in its slot."""
    def one(x):
        try:
            return fn(x)
        except Exception as exc:                     # noqa: BLE001 - the caller decides per slot
            return exc
    workers = workers or (config.claude_code_parallel() if active_route() is not None
                          else config.ollama_parallel() if config.free_llm() == 'mlx' else 1)
    if len(items) <= 1 or workers == 1:
        return [one(x) for x in items]
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:   # each task keeps the route (contextvars)
        futs = [pool.submit(contextvars.copy_context().run, one, x) for x in items]
        return [f.result() for f in futs]


def _requests():
    import requests
    return requests


def is_available(timeout: float = 2.0, host: str | None = None, model: str | None = None) -> bool:
    """Ollama answers at OLLAMA_HOST and OLLAMA_MODEL is pulled (anthropic: the key is set)."""
    if config.script_provider() == 'anthropic':
        return config.has_anthropic_key()
    host, model = host or config.ollama_host(), model or config.ollama_model()
    try:
        r = _requests().get(f'{host}/api/tags', timeout=timeout)
        r.raise_for_status()
        names = {m.get('name', '') for m in r.json().get('models', [])} | {m.get('model', '') for m in r.json().get('models', [])}
    except Exception:
        return False
    return model in names or f'{model}:latest' in names


def foreign_models(host: str, ours: set, timeout: float = 2.0) -> list:
    """The models loaded on the Ollama server that this pipeline did not ask for ([] when none, or on any error)."""
    try:
        r = _requests().get(f'{host}/api/ps', timeout=timeout)
        names = [m.get('name') or m.get('model') or '' for m in (r.json().get('models') or [])]
    except Exception:
        return []
    norm = lambda n: n if ':' in n else f'{n}:latest'
    mine = {norm(x) for x in ours if x}
    return [n for n in names if n and norm(n) not in mine]


def yield_to_others(model: str, sleep=time.sleep, clock=time.time) -> float:
    """Wait while another app's model is loaded on our Ollama (OLLAMA_YIELD=0 turns it off), at most FOREIGN_WAIT_S.
    Returns the seconds waited (logged in CONTENTION)."""
    if not config.ollama_yield():
        return 0.0
    host = config.ollama_host()
    ours = {model, config.ollama_model(), config.ollama_writer_model(), config.ollama_embed_model()}
    others = foreign_models(host, ours)
    if not others:
        return 0.0
    t0, seen = clock(), set(others)
    while others and clock() - t0 < FOREIGN_WAIT_S:
        sleep(FOREIGN_POLL_S)
        others = foreign_models(host, ours) or []
    waited = round(clock() - t0, 1)
    CONTENTION.append(dict(at=time.strftime('%Y-%m-%dT%H:%M:%S'), waited_s=waited, model=model, others=sorted(seen),
                           still_loaded=bool(others)))
    return waited


def context_for(system: str, user: str, max_tokens: int, base: int | None = None) -> int:
    """The smallest context window that holds the prompt and the answer: OLLAMA_NUM_CTX (4096), else 8192.
    (Ollama reloads the model when the window changes, so it changes only when a call really needs it.)"""
    base = base or config.ollama_num_ctx()
    need = int((len(system) + len(user)) / CHARS_PER_TOKEN) + max_tokens + 64
    return base if need <= base else max(BIG_CTX, base)


def _record(ledger, step, model, detail, usage, provider='ollama'):
    if ledger is None:
        return
    with _ledger_lock:
        ledger.record_free(step, provider, model, detail, usage)


def generate(system: str, user: str, json_schema: dict | None = None, max_tokens: int = 8000, *, temperature: float = 0.2,
             seed: int = 7, num_ctx: int | None = None, cache=None, ledger=None, step: str = 'llm', detail: str = '',
             keep_alive: str | None = None, client=None, refresh: bool = False, model: str | None = None) -> str:
    """The model's answer as text (JSON text when json_schema is given). refresh=True skips a cached answer (and
    caches the new one). model: an Ollama model other than OLLAMA_MODEL (the writer: config.ollama_writer_model)."""
    if config.script_provider(client) == 'anthropic':
        return _anthropic(system, user, json_schema, max_tokens, ledger=ledger, step=step, detail=detail, client=client)
    route = active_route()
    if route is not None:
        return _claude_code(route, system, user, json_schema, cache=cache, ledger=ledger, step=step, detail=detail,
                            temperature=temperature, seed=seed, refresh=refresh)
    model = model or config.ollama_model()
    if json_schema is not None:
        json_schema = short_why(json_schema)
    if config.free_llm() == 'mlx':
        return _mlx(system, user, json_schema, max_tokens, model=model, temperature=temperature, seed=seed,
                    cache=cache, ledger=ledger, step=step, detail=detail, refresh=refresh)
    ctx = num_ctx or context_for(system, user, max_tokens)
    options = dict(num_ctx=ctx, num_predict=max_tokens, temperature=temperature, seed=seed)
    key = None
    if cache is not None:
        from .cache import prompt_hash
        key = prompt_hash('ollama', model, system, user, json_schema, options)
        hit = None if refresh else cache.get_llm(key)
        if hit is not None:
            return hit['text']
    body = dict(model=model, stream=False, keep_alive=keep_alive or config.ollama_keep_alive(), options=options,
                messages=[{'role': 'system', 'content': system}, {'role': 'user', 'content': user}])
    if json_schema is not None:
        body['format'] = json_schema
    body['think'] = config.ollama_think()
    yield_to_others(model)          # thinking models (qwen3.5) answer directly unless OLLAMA_THINK=1
    host = config.ollama_host()
    t0 = time.time()
    try:
        r = _requests().post(f'{host}/api/chat', json=body, timeout=REQUEST_TIMEOUT_S)
    except Exception as exc:
        raise LLMError(f'Ollama is not reachable at {host} ({exc.__class__.__name__}). Start it with '
                       '`brew services start ollama` (or `ollama serve`).') from None
    if r.status_code == 404:
        raise LLMError(f'Ollama has no model {model}: run `ollama pull {model}` once.')
    if r.status_code != 200:
        raise LLMError(f'Ollama returned HTTP {r.status_code}: {r.text[:300]}')
    data = r.json()
    text = (data.get('message') or {}).get('content', '')
    seconds = round(time.time() - t0, 2)
    usage = dict(input=int(data.get('prompt_eval_count') or 0), output=int(data.get('eval_count') or 0),
                 seconds=seconds, num_ctx=ctx, done_reason=data.get('done_reason', ''))
    _record(ledger, step, model, detail, usage)
    if data.get('done_reason') == 'length':
        raise LLMError(f'The {step} answer hit the {max_tokens}-token limit before it finished.')
    if cache is not None and key:
        cache.put_llm(key, dict(text=text, model=model, step=step, usage=usage, created=time.strftime('%Y-%m-%dT%H:%M:%S')))
    return text


# ------------------------------------------------------------------ the MLX server (STICK_FREE_LLM=mlx)

MLX_START_S = 60
_mlx_start_lock = threading.Lock()
_mlx_seen = None                  # the host the MLX server answered at


def mlx_json_system(system: str, schema: dict) -> str:
    """The system prompt with the answer's shape: the MLX server has no grammar (Ollama's `format`), so the model is
    told the schema and its reply is checked (conforms) and tried once more when it does not fit."""
    return (system + '\n\nReply with ONE JSON object and nothing else (no prose, no code fence). It must match this '
            'JSON schema; keep every string within its maxLength:\n' + json.dumps(schema, separators=(',', ':')))


def parse_json(text: str):
    """The JSON object in a reply (a code fence or a word before it is ignored); None when there is none."""
    t = text.strip()
    a, b = t.find('{'), t.rfind('}')
    if a < 0 or b <= a:
        return None
    try:
        v = json.loads(t[a:b + 1])
    except ValueError:
        return None
    return v if isinstance(v, dict) else None


def conforms(value, schema, path='$') -> list:
    """What in value breaks schema (types, required, enum, maxItems; a string over maxLength is cut, not refused, as
    Ollama's grammar would have stopped it), [] when it fits. Only the keywords the pipeline's schemas use."""
    if not isinstance(schema, dict):
        return []
    if 'anyOf' in schema or 'oneOf' in schema:
        opts = schema.get('anyOf') or schema.get('oneOf')
        return [] if any(not conforms(value, o, path) for o in opts) else [f'{path}: fits none of its options']
    t = schema.get('type')
    types = t if isinstance(t, list) else [t] if t else []
    kinds = dict(object=dict, array=list, string=str, boolean=bool, integer=int, number=(int, float))
    if types and not any((k == 'null' and value is None) or (k in kinds and isinstance(value, kinds[k])
                         and not (k in ('integer', 'number') and isinstance(value, bool))) for k in types):
        return [f'{path}: expected {"/".join(types)}']
    if 'enum' in schema and value not in schema['enum']:
        return [f'{path}: {str(value)[:40]!r} is not one of {schema["enum"]}']
    errs = []
    if isinstance(value, dict):
        for k in schema.get('required', []):
            if k not in value:
                errs.append(f'{path}: missing "{k}"')
        for k, sub in (schema.get('properties') or {}).items():
            if k in value:
                if isinstance(sub, dict) and sub.get('type') == 'string' and isinstance(value[k], str) and sub.get('maxLength'):
                    value[k] = value[k][:int(sub['maxLength'])]
                errs += conforms(value[k], sub, f'{path}.{k}')
    if isinstance(value, list):
        if schema.get('maxItems') is not None and len(value) > int(schema['maxItems']):
            del value[int(schema['maxItems']):]
        if schema.get('minItems') is not None and len(value) < int(schema['minItems']):
            errs.append(f'{path}: fewer than {schema["minItems"]} items')
        for i, x in enumerate(value):
            errs += conforms(x, schema.get('items') or {}, f'{path}[{i}]')
    return errs


def _mlx_ensure():
    """Start the MLX server (pipeline/mlxserve.py in .venvs/mlxlm) when it is not running."""
    import subprocess
    global _mlx_seen
    host = config.mlx_host()
    if _mlx_seen == host:
        return                                     # up once: a busy server answers late, it is not down

    def up():
        import socket
        try:
            if _requests().get(f'{host}/health', timeout=15).status_code == 200:
                return True
        except Exception:
            pass
        try:                                       # listening but slow to answer (busy, or the Mac is swapping)
            hp = host.split('//', 1)[-1]
            socket.create_connection((hp.rsplit(':', 1)[0], int(hp.rsplit(':', 1)[1])), timeout=3).close()
            return True
        except OSError:
            return False
    with _mlx_start_lock:
        if _mlx_seen == host:
            return
        if up():
            _mlx_seen = host
            return
        py = config.ROOT / '.venvs/mlxlm/bin/python'
        if not py.exists():
            raise LLMError('STICK_FREE_LLM=mlx needs the MLX environment: python3 -m venv .venvs/mlxlm && '
                           '.venvs/mlxlm/bin/pip install mlx-lm')
        port = host.rsplit(':', 1)[-1]
        (config.ROOT / 'logs').mkdir(exist_ok=True)
        log = open(config.ROOT / 'logs' / 'mlxserve.log', 'a')
        subprocess.Popen([str(py), str(config.ROOT / 'pipeline/mlxserve.py'), '--port', port], stdout=log, stderr=log,
                         stdin=subprocess.DEVNULL, start_new_session=True)
        t0 = time.time()
        while time.time() - t0 < MLX_START_S:
            if up():
                _mlx_seen = host
                return
            time.sleep(0.5)
        raise LLMError(f'the MLX server did not start at {host} (see logs/mlxserve.log)')


def _mlx(system, user, json_schema, max_tokens, *, model, temperature, seed, cache, ledger, step, detail, refresh):
    repo = config.mlx_repo(model)
    sys_text = mlx_json_system(system, json_schema) if json_schema is not None else system
    key = None
    if cache is not None:
        from .cache import prompt_hash
        key = prompt_hash('mlx', repo, sys_text, user, json_schema, dict(max_tokens=max_tokens, temperature=temperature, seed=seed))
        hit = None if refresh else cache.get_llm(key)
        if hit is not None:
            return hit['text']
    _mlx_ensure()
    host = config.mlx_host()
    text, usage, problems = '', {}, []
    for attempt in range(2):
        item = dict(system=sys_text, user=user if attempt == 0 else user + '\n\n(Your last reply did not fit the schema: '
                    + '; '.join(problems[:3]) + '. Reply with the JSON object only.)', max_tokens=max_tokens,
                    temperature=temperature if attempt == 0 else max(0.3, temperature), seed=seed + attempt)
        t0 = time.time()
        try:
            r = _requests().post(f'{host}/generate', json=dict(model=repo, items=[item]), timeout=REQUEST_TIMEOUT_S)
        except Exception as exc:
            raise LLMError(f'the MLX server is not reachable at {host} ({exc.__class__.__name__})') from None
        if r.status_code != 200:
            raise LLMError(f'the MLX server returned HTTP {r.status_code}: {r.text[:300]}')
        got = r.json()['results'][0]
        usage = dict(input=got['input'], output=got['output'], seconds=round(time.time() - t0, 2), batch_seconds=got['seconds'],
                     done_reason=got['done_reason'])
        _record(ledger, step, model, detail, usage, provider='mlx')
        text = got['text']
        if json_schema is None:
            break
        obj = parse_json(text)
        problems = ['no JSON object'] if obj is None else conforms(obj, json_schema)
        if not problems:
            text = json.dumps(obj, ensure_ascii=False)
            break
    else:
        raise LLMError(f'The {step} answer did not fit its schema twice ({"; ".join(problems[:3])}).')
    if json_schema is None and usage.get('done_reason') == 'length':
        raise LLMError(f'The {step} answer hit the {max_tokens}-token limit before it finished.')
    if cache is not None and key:
        cache.put_llm(key, dict(text=text, model=repo, provider='mlx', step=step, usage=usage,
                                created=time.strftime('%Y-%m-%dT%H:%M:%S')))
    return text


WHY_CHARS = 160


def short_why(schema):
    """The schema with every "why" string capped at WHY_CHARS (Ollama enforces maxLength in its grammar). Every judge
    answers its verdict first and "why" last, so the cap leaves the verdict as it was and only stops the 9B writing a
    paragraph the code cuts to 200 characters anyway (2026-12-24: 171-200 tokens -> 76-96 per fact-check call, 10.7 s
    -> 5.4 s, the same verdicts; the judge's ~60 calls are half of the free script step)."""
    if isinstance(schema, list):
        return [short_why(x) for x in schema]
    if not isinstance(schema, dict):
        return schema
    out = {k: short_why(v) for k, v in schema.items()}
    props = out.get('properties')
    if isinstance(props, dict) and isinstance(props.get('why'), dict) and props['why'].get('type') == 'string':
        props['why'] = dict(props['why'], maxLength=min(int(props['why'].get('maxLength') or WHY_CHARS), WHY_CHARS))
    return out


def generate_json(system, user, json_schema, max_tokens=4000, **kw) -> dict:
    text = generate(system, user, json_schema, max_tokens, **kw)
    try:
        return json.loads(text)
    except ValueError as exc:
        raise LLMError(f'The {kw.get("step", "model")} answer was not JSON ({exc}).') from None


def generate_batch(prompts: list, workers: int | None = None, as_json: bool = False) -> list:
    """Run several generate() calls at once (OLLAMA_PARALLEL, default 2) and return the answers in order. A call that
    fails returns its LLMError in its slot instead of failing the others, so only that one is retried."""
    workers = workers or (config.claude_code_parallel() if active_route() is not None else config.ollama_parallel())
    fn = generate_json if as_json else generate

    def one(p):
        p = dict(p)
        try:
            return fn(p.pop('system'), p.pop('user'), p.pop('json_schema', None), p.pop('max_tokens', 8000), **p)
        except LLMError as exc:
            return exc
    if len(prompts) <= 1 or workers == 1:
        return [one(p) for p in prompts]
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:   # each task keeps the route (contextvars)
        futs = [pool.submit(contextvars.copy_context().run, one, p) for p in prompts]
        return [f.result() for f in futs]


def unload(model: str | None = None) -> bool:
    """Free the model's memory now (keep_alive=0), e.g. before FLUX paints. True when Ollama confirmed."""
    if config.script_provider() == 'anthropic':
        return False
    if config.free_llm() == 'mlx':
        try:
            return _requests().post(f'{config.mlx_host()}/unload', json={}, timeout=30).status_code == 200
        except Exception:
            return False
    try:
        r = _requests().post(f'{config.ollama_host()}/api/generate', json=dict(model=model or config.ollama_model(),
                                                                             keep_alive=0), timeout=30)
        return r.status_code == 200
    except Exception:
        return False


# ------------------------------------------------------------------ claude code (SCRIPT_PROVIDER=claude-code)

def _claude_code(route, system, user, json_schema, *, cache, ledger, step, detail, temperature, seed, refresh):
    """One call through headless Claude Code (cached like an Ollama call; the seed and temperature only tell the four
    drafts apart in the cache: the CLI has no such settings). Logged in the ledger at $0.00 with its seconds."""
    from . import claude_code
    key = None
    if cache is not None:
        from .cache import prompt_hash
        key = prompt_hash('claude-code', route.model, system, user, json_schema, dict(temperature=temperature, seed=seed))
        hit = None if refresh else cache.get_llm(key)
        if hit is not None:
            with route._lock:
                route.calls.append(dict(step=step, detail=detail, cached=True, seconds=0.0))
            return hit['text']
    if route.down:
        raise ClaudeCodeDown(f'Claude Code is not available: {route.down}')
    try:
        text, usage = claude_code.ask(system, user, json_schema, mdl=route.model)
    except claude_code.Unavailable as exc:
        with route._lock:
            route.down = route.down or ' '.join(str(exc).split())[:300]
        raise ClaudeCodeDown(f'Claude Code is not available: {route.down}') from None
    with route._lock:
        route.calls.append(dict(step=step, detail=detail, seconds=usage['seconds'], input=usage['input'],
                                output=usage['output'], api_equivalent_usd=usage.get('api_equivalent_usd')))
    if ledger is not None:
        with _ledger_lock:
            ledger.record_free(step, 'claude-code', route.model, detail, usage)
    if cache is not None and key:
        cache.put_llm(key, dict(text=text, model=route.model, provider='claude-code', step=step, usage=usage,
                                created=time.strftime('%Y-%m-%dT%H:%M:%S')))
    return text


# ------------------------------------------------------------------ anthropic (SCRIPT_PROVIDER=anthropic)

def _anthropic(system, user, json_schema, max_tokens, *, ledger, step, detail, client):
    """One budgeted Anthropic call (worst case reserved first, no retries), for callers of this module."""
    from .cost import token_cost
    if ledger is None:
        raise LLMError('A paid Anthropic call needs the episode ledger (every paid call is budgeted).')
    from .script import ScriptError, count_input_tokens, make_client, _send
    client = client or make_client()
    request = dict(model=config.SCRIPT_MODEL, max_tokens=max_tokens, system=system,
                   messages=[{'role': 'user', 'content': user}])
    if json_schema is not None:
        request['output_config'] = {'format': {'type': 'json_schema', 'schema': json_schema}}
    n, _ = count_input_tokens(client, request)
    try:
        response = _send(client, ledger, step, token_cost(config.SCRIPT_MODEL, input=n, output=max_tokens),
                         detail or step, request)
    except ScriptError as exc:
        raise LLMError(str(exc)) from None
    return next((b.text for b in response.content if getattr(b, 'type', None) == 'text'), '')

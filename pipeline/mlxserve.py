"""A small local MLX server for the free path: the same Qwen3.5 models as Ollama, run by mlx-lm, with requests that
arrive together answered together in one batch (user 2026-12-26: "get it under 5 minutes ... go out, look for the
right things").

Why not Ollama: Ollama runs one request at a time for qwen3.5 (its scheduler gives the qwen35 architecture one slot;
ollama issues 14510, 14638, 17280), so the ~80 fact-check questions of a script wait in line. mlx-lm's batch
generation runs them side by side: 20 real fact-check prompts took 56.6 s on Ollama, 20.7 s here with the 9B and
9.8 s with the 4B (M5, 16 GB, 2026-12-26). Each question keeps its own prompt (never merged into one long prompt,
which made the judge looser on 2026-12-24); only the arithmetic is shared.

Runs in its own environment (.venvs/mlxlm: mlx-lm, MIT; the models Apache-2.0) and needs only the standard library
besides mlx-lm, so it does not import the pipeline:

    .venvs/mlxlm/bin/python pipeline/mlxserve.py [--port 11436]

    POST /generate  {"model": "<hf repo>", "items": [{"system", "user", "max_tokens", "temperature", "seed"}]}
                 -> {"results": [{"text", "input", "output", "seconds", "done_reason"}]}
    POST /unload    frees the model's memory (before FLUX paints); the next request loads it again (~2 s)
    GET  /health

Requests that arrive within GATHER_S of each other go into one batch (the pipeline's threads each send one
question). The model is unloaded after IDLE_UNLOAD_S without a request, as Ollama's keep_alive does.
"""
from __future__ import annotations

import argparse
import json
import queue
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

GATHER_S = 0.05
MAX_BATCH = 24
IDLE_UNLOAD_S = 300

_state = dict(model=None, tok=None, repo=None, last=time.time())
_jobs: queue.Queue = queue.Queue()
_lock = threading.Lock()


def _load(repo):
    from mlx_lm import load
    if _state['repo'] != repo:
        _unload()
        _state['model'], _state['tok'] = load(repo)
        _state['repo'] = repo
    return _state['model'], _state['tok']


def _unload():
    if _state['model'] is not None:
        import gc

        import mlx.core as mx
        _state.update(model=None, tok=None, repo=None)
        gc.collect()
        mx.clear_cache()


def _prompt(tok, item):
    msgs = [dict(role='system', content=item['system']), dict(role='user', content=item['user'])]
    return tok.apply_chat_template(msgs, add_generation_prompt=True, enable_thinking=False)


def _run(repo, items):
    """Answer items (same model) in one batch_generate per temperature."""
    from mlx_lm import batch_generate
    from mlx_lm.sample_utils import make_sampler
    import mlx.core as mx
    model, tok = _load(repo)
    out = [None] * len(items)
    groups = {}
    for k, it in enumerate(items):
        groups.setdefault(round(float(it.get('temperature') or 0.0), 3), []).append(k)
    for temp, ks in groups.items():
        mx.random.seed(int(items[ks[0]].get('seed') or 7))
        ids = [_prompt(tok, items[k]) for k in ks]
        t0 = time.time()
        r = batch_generate(model, tok, ids, max_tokens=[int(items[k].get('max_tokens') or 1000) for k in ks],
                           sampler=make_sampler(temp=temp))
        secs = round(time.time() - t0, 2)
        for k, prompt, text in zip(ks, ids, r.texts):
            n = len(tok.encode(text))
            out[k] = dict(text=text, input=len(prompt), output=n, seconds=secs,
                          done_reason='length' if n >= int(items[k].get('max_tokens') or 1000) else 'stop')
    return out


def _worker():
    while True:
        first = _jobs.get()
        batch = [first]
        deadline = time.time() + GATHER_S
        while len(batch) < MAX_BATCH:
            try:
                batch.append(_jobs.get(timeout=max(0.0, deadline - time.time())))
            except queue.Empty:
                break
        by_repo = {}
        for job in batch:
            by_repo.setdefault(job['repo'], []).append(job)
        for repo, jobs in by_repo.items():
            items = [it for j in jobs for it in j['items']]
            try:
                with _lock:
                    res = _run(repo, items)
                k = 0
                for j in jobs:
                    j['result'] = res[k:k + len(j['items'])]
                    k += len(j['items'])
            except Exception as exc:              # every caller gets the error, the server keeps running
                for j in jobs:
                    j['error'] = f'{exc.__class__.__name__}: {exc}'
            for j in jobs:
                j['done'].set()
        _state['last'] = time.time()


def _idle():
    while True:
        time.sleep(15)
        if _state['model'] is not None and time.time() - _state['last'] > IDLE_UNLOAD_S and _jobs.empty():
            with _lock:
                _unload()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == '/health':
            return self._send(200, dict(ok=True, loaded=_state['repo']))
        self._send(404, dict(error='not found'))

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get('Content-Length') or 0)) or b'{}')
        if self.path == '/unload':
            with _lock:
                _unload()
            return self._send(200, dict(ok=True))
        if self.path != '/generate':
            return self._send(404, dict(error='not found'))
        items = body.get('items') or []
        if not items or not body.get('model'):
            return self._send(400, dict(error='give "model" and "items"'))
        job = dict(repo=body['model'], items=items, done=threading.Event())
        _state['last'] = time.time()
        _jobs.put(job)
        job['done'].wait()
        if job.get('error'):
            return self._send(500, dict(error=job['error']))
        self._send(200, dict(results=job['result']))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--host', default='127.0.0.1')
    ap.add_argument('--port', type=int, default=11436)
    a = ap.parse_args()
    threading.Thread(target=_worker, daemon=True).start()
    threading.Thread(target=_idle, daemon=True).start()
    ThreadingHTTPServer((a.host, a.port), Handler).serve_forever()


if __name__ == '__main__':
    main()

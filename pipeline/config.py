"""Paths and environment. Keys are read from the repository's .env, never from code."""
import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
EPISODES_DIR = Path(os.getenv('STICK_EPISODES_DIR', ROOT / 'episodes'))
STYLES_DIR = ROOT / 'styles'
SCHEMA_PATH = ROOT / 'schemas' / 'episode.schema.json'

DEFAULT_STYLE = 'cozy'
DEFAULT_LENGTH = 45
DEFAULT_ASPECT = '9:16'
DEFAULT_BUDGET_USD = 2.00
SCRIPT_MODEL = 'claude-sonnet-5-5'

# Research, storylines and the script (user 2026-11-10: the Anthropic credits ran out). `ollama` is free and local
# (research by DuckDuckGo, writing by a local model); `anthropic` is the earlier paid path, kept as it was.
SCRIPT_PROVIDERS = ('ollama', 'anthropic', 'claude-code')
DEFAULT_SCRIPT_PROVIDER = 'ollama'
# claude-code (user 2026-11-17, a comparison; not the default): the local pipeline as with `ollama` (research, facts,
# painting, voice, render), but the script step's model calls go to headless Claude Code on the subscription login
DEFAULT_CLAUDE_CODE_MODEL = 'claude-sonnet-5-5'
DEFAULT_OLLAMA_HOST = 'http://localhost:11434'
DEFAULT_OLLAMA_MODEL = 'qwen3.5:9b'     # Apache-2.0, 6.6 GB; picked over qwen2.5:14b on the sunsets test (user 2026-11-11)


def load_env():
    """Load ROOT/.env without overriding variables already set in the shell."""
    load_dotenv(ROOT / '.env', override=False)


def has_anthropic_key():
    return bool(os.getenv('ANTHROPIC_API_KEY', '').strip())


def _flag(name):
    return os.getenv(name, '').strip().lower() in ('1', 'true', 'yes', 'on')


def script_provider(client=None) -> str:
    """Which provider writes research, storylines and scripts.

    SCRIPT_PROVIDER decides when it is set. When it is not set: the web app's fake-Anthropic mode
    (STICK_FAKE_ANTHROPIC=1) and a caller that hands in its own Anthropic client mean `anthropic`; everything else is
    `ollama` (the default: free, local, no key)."""
    value = os.getenv('SCRIPT_PROVIDER', '').strip().lower()
    if value:
        if value not in SCRIPT_PROVIDERS:
            raise ValueError(f'SCRIPT_PROVIDER={value!r}: use one of {", ".join(SCRIPT_PROVIDERS)}')
        return 'ollama' if value == 'claude-code' else value   # claude-code is the local path; see script_writer()
    if _flag('STICK_FAKE_ANTHROPIC') or client is not None:
        return 'anthropic'
    return DEFAULT_SCRIPT_PROVIDER


def script_writer() -> str:
    """Who makes the script step's model calls: 'claude-code' when SCRIPT_PROVIDER=claude-code (headless `claude -p`
    on the subscription login; pipeline/claude_code.py), else 'ollama'. Everything else follows script_provider()."""
    return 'claude-code' if os.getenv('SCRIPT_PROVIDER', '').strip().lower() == 'claude-code' else 'ollama'


def claude_code_model() -> str:
    """The model Claude Code writes and judges with: CLAUDE_CODE_MODEL, else claude-sonnet-5-5."""
    return os.getenv('CLAUDE_CODE_MODEL', '').strip() or DEFAULT_CLAUDE_CODE_MODEL


def claude_code_parallel() -> int:
    """Claude Code calls at once where the step allows it (the four whole-script drafts, the beats' staging)."""
    return max(1, min(6, int(os.getenv('CLAUDE_CODE_PARALLEL', '4'))))


def ollama_host() -> str:
    return (os.getenv('OLLAMA_HOST', '').strip() or DEFAULT_OLLAMA_HOST).rstrip('/')


def ollama_model() -> str:
    return os.getenv('OLLAMA_MODEL', '').strip() or DEFAULT_OLLAMA_MODEL


def ollama_yield() -> bool:
    """Wait for another app's model to leave our Ollama before each call (OLLAMA_YIELD=0 turns it off)."""
    return os.getenv('OLLAMA_YIELD', '1').strip().lower() not in ('0', 'false', 'no', 'off')


def ollama_embed_model() -> str:
    """The local embedding model for repeats by meaning (user 2026-11-16: nomic-embed-text, Apache 2.0):
    OLLAMA_EMBED_MODEL, else nomic-embed-text. Without it the repeat check falls back to shared words."""
    return os.getenv('OLLAMA_EMBED_MODEL', '').strip() or 'nomic-embed-text'


def ollama_writer_model() -> str:
    """The model that writes (the fact plan's claims, the outline, the best-of-N lines and hooks); the judge and every
    small call stay on OLLAMA_MODEL. OLLAMA_WRITER_MODEL, else OLLAMA_MODEL (user 2026-11-15: a bigger writer is tried
    on the benchmark, bench/score.py, before it becomes the default)."""
    return os.getenv('OLLAMA_WRITER_MODEL', '').strip() or ollama_model()


def ollama_num_ctx() -> int:
    """Context window per call. 4096 keeps a 14B model fast and small next to FLUX on 16 GB; a call that needs more
    gets 8192 for that call only."""
    return int(os.getenv('OLLAMA_NUM_CTX', '4096'))


def ollama_parallel() -> int:
    """Concurrent model calls (per-beat details, fact extraction). Ollama queues what its server cannot run at once;
    the MLX server (free_llm() == 'mlx') answers calls that arrive together in one batch."""
    if free_llm() == 'mlx':
        return max(1, min(24, int(os.getenv('MLX_PARALLEL', '16'))))
    return max(1, min(4, int(os.getenv('OLLAMA_PARALLEL', '1'))))   # the Ollama server runs one at a time (user 2026-11-11)


# the free path's text models on the MLX server (pipeline/mlxserve.py): the same Qwen3.5 models as on Ollama, 4-bit
MLX_MODELS = {'qwen3.5:9b': 'mlx-community/Qwen3.5-9B-4bit', 'qwen3.5:4b': 'mlx-community/Qwen3.5-4B-MLX-4bit'}
DEFAULT_MLX_HOST = 'http://127.0.0.1:11436'


def free_llm() -> str:
    """Which local server answers the free path's text calls: 'ollama' or 'mlx' (STICK_FREE_LLM). Embeddings stay on
    Ollama either way."""
    return 'mlx' if os.getenv('STICK_FREE_LLM', 'ollama').strip().lower() == 'mlx' else 'ollama'


def mlx_host() -> str:
    return (os.getenv('MLX_HOST', '').strip() or DEFAULT_MLX_HOST).rstrip('/')


def mlx_repo(model: str) -> str:
    """The MLX build of an Ollama model name (an "org/name" is taken as it is)."""
    if '/' in model:
        return model
    if model not in MLX_MODELS:
        raise ValueError(f'no MLX build is known for {model}; add it to config.MLX_MODELS')
    return MLX_MODELS[model]


def ollama_think() -> bool:
    """Let a thinking model (qwen3.5) reason before answering. Off: slower, and the schema-bound answers don't need it."""
    return os.getenv('OLLAMA_THINK', '0').strip().lower() in ('1', 'true', 'yes', 'on')


def ollama_keep_alive() -> str:
    """How long the model stays loaded between calls of one step. The model is unloaded when the step ends (so FLUX
    gets the memory) unless OLLAMA_UNLOAD=0."""
    return os.getenv('OLLAMA_KEEP_ALIVE', '').strip() or '5m'


def ollama_unload_after_step() -> bool:
    return os.getenv('OLLAMA_UNLOAD', '1').strip().lower() not in ('0', 'false', 'no', 'off')


def has_ollama(timeout: float = 2.0) -> bool:
    """True when the Ollama server answers and has OLLAMA_MODEL pulled."""
    from . import llm
    return llm.is_available(timeout=timeout)


def shared_cache_dir() -> Path:
    """Cache shared by every episode (fetched pages): STICK_CACHE_DIR, else <repo>/cache."""
    return Path(os.getenv('STICK_CACHE_DIR', '').strip() or ROOT / 'cache')


def search_backends() -> list:
    """The keyless ddgs engines a search rotates over (pipeline/search.py engine_order)."""
    # 2026-11-15: after many runs most engines refused this machine while google, bing and yandex still answered
    raw = os.getenv('SEARCH_BACKENDS', '').strip() or 'duckduckgo,google,bing,yandex,brave,mojeek,yahoo,startpage'
    return [b.strip() for b in raw.split(',') if b.strip()]

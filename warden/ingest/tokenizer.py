"""BGE-M3's tokenizer, pinned and verified, for counting chunk tokens (P1.4).

Why this tokenizer: chunk sizes must be measured in the units the embedding model reads.
BGE-M3 (Phase 2) cuts its input at 8,192 of its own tokens, and characters or words are
only a rough proxy for those (a number like "1,234,567" or a ticker can be many tokens).

How: only `tokenizer.json` is used, through the `tokenizers` package (Rust, no torch, no
transformers). It is downloaded once from https://huggingface.co at the commit pinned in
config/tokenizer.toml, written atomically under data/models/, and its sha256 is checked on
EVERY load, so a changed or corrupted file is an error, never a silent change of ruler.
After the first download, nothing here touches the network.

SECURITY: the URL is built from the pinned config, never from data. One redirect is
followed, by hand, and only to https on huggingface.co or a *.hf.co CDN host; the bytes are
then verified against the pinned sha256 before they are written.
"""

from __future__ import annotations

import hashlib
import tomllib
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

REPO = Path(__file__).resolve().parents[2]
CONFIG_FILE = REPO / "config" / "tokenizer.toml"
MODELS_DIR = REPO / "data" / "models"
HUB = "https://huggingface.co"


class TokenizerError(Exception):
    """The pinned tokenizer is missing, cannot be fetched, or does not match its sha256."""


@dataclass(frozen=True)
class TokenizerPin:
    repo: str
    revision: str
    file: str
    sha256: str
    size: int
    model_max_tokens: int

    @property
    def url(self) -> str:
        return f"{HUB}/{self.repo}/resolve/{self.revision}/{self.file}"

    def path(self, models_dir: Path = MODELS_DIR) -> Path:
        return models_dir / self.repo.replace("/", "--") / self.revision / self.file


def load_pin(config_file: Path = CONFIG_FILE) -> TokenizerPin:
    data = tomllib.loads(config_file.read_text(encoding="utf-8"))["tokenizer"]
    return TokenizerPin(
        repo=data["repo"],
        revision=data["revision"],
        file=data["file"],
        sha256=data["sha256"],
        size=int(data["size"]),
        model_max_tokens=int(data["model_max_tokens"]),
    )


def allowed_download_url(url: str) -> bool:
    parts = urlsplit(url)
    host = parts.hostname or ""
    return (
        parts.scheme == "https"
        and parts.username is None
        and parts.password is None
        and parts.port in (None, 443)
        and (host == "huggingface.co" or host.endswith(".hf.co"))
    )


def sha256_bytes(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def download(pin: TokenizerPin, path: Path, timeout: float = 60.0) -> None:
    """Fetch the pinned file once, verify it, write it atomically."""
    import httpx

    url = pin.url
    with httpx.Client(follow_redirects=False, timeout=timeout) as client:
        for _ in range(2):  # the request, then at most one redirect
            if not allowed_download_url(url):
                raise TokenizerError(f"refused to fetch from {urlsplit(url).hostname}")
            response = client.get(url)
            if response.status_code in (301, 302, 303, 307, 308):
                url = response.headers.get("location", "")
                continue
            break
        else:
            raise TokenizerError("too many redirects fetching the tokenizer")
    if response.status_code != 200:
        raise TokenizerError(f"tokenizer download failed: HTTP {response.status_code}")
    body = response.content
    if len(body) != pin.size or sha256_bytes(body) != pin.sha256:
        raise TokenizerError(
            f"downloaded {pin.file} does not match the pinned sha256/size; not written"
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(path.name + ".part")
    part.write_bytes(body)
    part.replace(path)


def verified_bytes(pin: TokenizerPin, path: Path) -> bytes:
    """Read the tokenizer file and check its sha256 against the pin (on every load)."""
    if not path.exists():
        raise TokenizerError(f"{path} is missing; run `chunk` once online to download it")
    body = path.read_bytes()
    actual = sha256_bytes(body)
    if actual != pin.sha256:
        raise TokenizerError(
            f"{path} has sha256 {actual}, expected {pin.sha256} (revision {pin.revision}). "
            "Delete the file and run `chunk` again to download the pinned one."
        )
    return body


@dataclass
class Bge3Tokenizer:
    """Token counter with BGE-M3's tokenizer. Counts exclude the <s> and </s> markers."""

    pin: TokenizerPin
    path: Path

    @cached_property
    def _tok(self) -> Any:
        from tokenizers import Tokenizer

        # tokenizers 1.0: a Tokenizer is configured, then compiled for encoding.
        return Tokenizer.from_str(verified_bytes(self.pin, self.path).decode("utf-8")).compile()

    def count(self, text: str) -> int:
        # No truncation and no padding, explicitly: a cap stored in tokenizer.json must
        # never make a long text look short.
        encoding = self._tok.encode(text, add_special_tokens=False, padding=None, truncation=None)
        return len(encoding.ids)

    def count_many(self, texts: list[str]) -> list[int]:
        encodings = self._tok.encode_batch(
            texts, add_special_tokens=False, padding=None, truncation=None
        )
        return [len(e.ids) for e in encodings]


def get_tokenizer(
    *, allow_download: bool = False, config_file: Path = CONFIG_FILE, models_dir: Path = MODELS_DIR
) -> Bge3Tokenizer:
    """The pinned tokenizer, verified. Downloads it first only when allowed and missing."""
    pin = load_pin(config_file)
    path = pin.path(models_dir)
    if not path.exists() and allow_download:
        print(f"Downloading {pin.file} ({pin.size:,} bytes) for {pin.repo} @ {pin.revision[:12]}")
        download(pin, path)
    tokenizer = Bge3Tokenizer(pin, path)
    _ = tokenizer._tok  # load and verify now, so a bad file fails before any work
    return tokenizer

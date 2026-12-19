"""The pinned tokenizer (warden/ingest/tokenizer.py): sha256 checked on every load, counts with
no truncation, and only Hugging Face hosts allowed for the one download. No network."""

import hashlib
import json
from pathlib import Path

import pytest

from warden.ingest.tokenizer import (
    MODELS_DIR,
    TokenizerError,
    allowed_download_url,
    get_tokenizer,
    load_pin,
)

REVISION = "1" * 40


def tiny_tokenizer_json(truncate_at: int | None = None) -> bytes:
    """A real `tokenizers` WordLevel tokenizer: one token per word or punctuation mark."""
    from tokenizers import Tokenizer, models, pre_tokenizers

    tok = Tokenizer(models.WordLevel({"[UNK]": 0, "risk": 1, "factors": 2}, unk_token="[UNK]"))
    tok.pre_tokenizer = pre_tokenizers.Whitespace()
    data = json.loads(tok.to_str())
    if truncate_at is not None:  # a cap stored in the file, as some model repos ship
        data["truncation"] = {
            "direction": "Right",
            "max_length": truncate_at,
            "strategy": "LongestFirst",
            "stride": 0,
        }
    return json.dumps(data).encode("utf-8")


def pinned(tmp_path: Path, body: bytes, sha: str | None = None) -> tuple[Path, Path]:
    """Write a tokenizer file and a config pinning it; return (config_file, models_dir)."""
    models_dir = tmp_path / "models"
    path = models_dir / "test--tiny" / REVISION / "tokenizer.json"
    path.parent.mkdir(parents=True)
    path.write_bytes(body)
    config = tmp_path / "tokenizer.toml"
    config.write_text(
        "[tokenizer]\n"
        'repo = "test/tiny"\n'
        f'revision = "{REVISION}"\n'
        'file = "tokenizer.json"\n'
        f'sha256 = "{sha or hashlib.sha256(body).hexdigest()}"\n'
        f"size = {len(body)}\n"
        "model_max_tokens = 8192\n",
        encoding="utf-8",
    )
    return config, models_dir


def test_counts_match_the_tokenizer(tmp_path: Path) -> None:
    config, models_dir = pinned(tmp_path, tiny_tokenizer_json())
    tok = get_tokenizer(config_file=config, models_dir=models_dir)
    assert tok.count("risk factors, unknown") == 4  # risk | factors | , | unknown
    assert tok.count_many(["risk", "risk factors"]) == [1, 2]


def test_a_truncation_cap_in_the_file_never_shortens_a_count(tmp_path: Path) -> None:
    config, models_dir = pinned(tmp_path, tiny_tokenizer_json(truncate_at=3))
    tok = get_tokenizer(config_file=config, models_dir=models_dir)
    assert tok.count("risk factors , unknown one two three") == 7


def test_a_sha256_mismatch_fails(tmp_path: Path) -> None:
    config, models_dir = pinned(tmp_path, tiny_tokenizer_json(), sha="0" * 64)
    with pytest.raises(TokenizerError, match="expected 0{64}"):
        get_tokenizer(config_file=config, models_dir=models_dir)


def test_a_changed_file_fails_on_the_next_load(tmp_path: Path) -> None:
    config, models_dir = pinned(tmp_path, tiny_tokenizer_json())
    get_tokenizer(config_file=config, models_dir=models_dir)
    load_pin(config).path(models_dir).write_bytes(tiny_tokenizer_json(truncate_at=3))
    with pytest.raises(TokenizerError, match="sha256"):
        get_tokenizer(config_file=config, models_dir=models_dir)


def test_a_missing_file_is_not_downloaded_unless_allowed(tmp_path: Path) -> None:
    config, models_dir = pinned(tmp_path, tiny_tokenizer_json())
    load_pin(config).path(models_dir).unlink()
    with pytest.raises(TokenizerError, match="missing"):
        get_tokenizer(config_file=config, models_dir=models_dir)


@pytest.mark.parametrize(
    ("url", "ok"),
    [
        ("https://huggingface.co/BAAI/bge-m3/resolve/abc/tokenizer.json", True),
        ("https://us.aws.cdn.hf.co/xet-bridge-us/abc", True),
        ("http://huggingface.co/BAAI/bge-m3/resolve/abc/tokenizer.json", False),
        ("https://huggingface.co.evil.example/x", False),
        ("https://user:pw@huggingface.co/x", False),
        ("https://huggingface.co:8443/x", False),
        ("https://example.com/hf.co", False),
    ],
)
def test_only_hugging_face_https_hosts_are_allowed(url: str, ok: bool) -> None:
    assert allowed_download_url(url) is ok


def test_the_pin_names_bge_m3_at_a_commit() -> None:
    pin = load_pin()
    assert pin.repo == "BAAI/bge-m3"
    assert len(pin.revision) == 40 and len(pin.sha256) == 64
    assert pin.url == f"https://huggingface.co/BAAI/bge-m3/resolve/{pin.revision}/tokenizer.json"


@pytest.mark.skipif(
    not load_pin().path(MODELS_DIR).exists(), reason="BGE-M3 tokenizer not downloaded yet"
)
def test_real_bge_m3_counts() -> None:
    tok = get_tokenizer()
    assert tok.count("Item 1A. Risk Factors") == 7
    long = "Net sales increased. " * 3000  # far past 8,192: never truncated
    assert tok.count(long) > 8192

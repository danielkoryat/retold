"""Download the public model and Hebrew reference data for the local F5 trial."""
import os
from pathlib import Path

root = Path(__file__).resolve().parent / 'f5-data'
root.mkdir(parents=True, exist_ok=True)
os.environ['HF_HOME'] = str(root / 'hf-cache')
from huggingface_hub import hf_hub_download

for repo, filename, kind in [
    ('Yzamari/f5tts-hebrew-v2', 'model.safetensors', 'model'),
    ('Yzamari/f5tts-hebrew-v2', 'vocab.txt', 'model'),
    ('thewh1teagle/phonikud-onnx', 'phonikud-1.0.int8.onnx', 'model'),
    ('dicta-il/dictabert-large-char-menaked', 'tokenizer.json', 'model'),
    ('charactr/vocos-mel-24khz', 'config.yaml', 'model'),
    ('charactr/vocos-mel-24khz', 'pytorch_model.bin', 'model'),
    ('google/fleurs', 'data/he_il/dev.tsv', 'dataset'),
    ('google/fleurs', 'data/he_il/audio/dev.tar.gz', 'dataset'),
    ('google/fleurs', 'data/he_il/train.tsv', 'dataset'),
    ('google/fleurs', 'data/he_il/test.tsv', 'dataset'),
    ('google/fleurs', 'data/he_il/audio/train.tar.gz', 'dataset'),
]:
    print('Downloading', repo, filename, flush=True)
    print(hf_hub_download(repo, filename, repo_type=kind), flush=True)

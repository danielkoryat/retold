"""Generate comparable Hebrew speech samples locally using F5-TTS and FLEURS references."""
import csv
import importlib.resources as resources
import os
from pathlib import Path
import re
import sys
import tarfile

sys.stdout.reconfigure(encoding='utf-8', errors='replace')
sys.stderr.reconfigure(encoding='utf-8', errors='replace')
ROOT = Path(__file__).resolve().parent
DATA = ROOT / 'f5-data'
OUTPUT_NAME = 'f5-hebrew-local'
os.environ['HF_HOME'] = str(DATA / 'hf-cache')
os.environ['HF_HUB_OFFLINE'] = '1'

import numpy as np
import soundfile as sf
import torch
import torchaudio
from huggingface_hub import hf_hub_download
from omegaconf import OmegaConf
from phonikud_onnx import Phonikud
from f5_tts.model import DiT
from f5_tts.infer.utils_infer import load_model, load_vocoder, infer_process, preprocess_ref_audio_text

# Torchaudio's newer Windows decoder requires FFmpeg shared DLLs. The reference
# is a WAV, so use libsndfile to read it without the optional TorchCodec backend.
def load_wav(filename):
    audio, rate = sf.read(filename, dtype='float32', always_2d=True)
    return torch.from_numpy(audio.T.copy()), rate

torchaudio.load = load_wav

SENTENCES = [
    'בוקר אחד יצאתי לטייל ברחוב השקט, עוד לפני שהעיר התעוררה לגמרי.',
    'השמש עלתה לאט מעל הבתים, וריח של לחם טרי הגיע מן המאפייה שבפינה.',
    'בגן הקטן ישבו כמה אנשים על ספסל, שתו קפה ושוחחו על התוכניות שלהם להמשך היום.',
    'עצרתי לרגע, הקשבתי לציפורים והבטתי בילדים שרצו בין העצים וצחקו בקול.',
    'חשבתי על כך שלפעמים דווקא הרגעים הפשוטים ביותר נשארים איתנו זמן רב.',
    'המשכתי ללכת בדרך המוכרת, בסקרנות ובתקווה לקראת כל מה שהיום החדש יביא איתו.',
]
VOICES = [
    ('voice-3-original', 'dev', '12632262789732552882'),
    ('voice-female-a', 'train', '16854447347284607878'),
    ('voice-female-b', 'train', '14574877547087753516'),
]

def path(repo, name, kind='model'):
    return hf_hub_download(repo, name, repo_type=kind, local_files_only=True)

def ref(split, ident):
    dataset = 'google/fleurs'
    with open(path(dataset, f'data/he_il/{split}.tsv', 'dataset'), encoding='utf-8', newline='') as f:
        row = next(row for row in csv.reader(f, delimiter='\t') if len(row) > 6 and row[1] == ident + '.wav')
    target = DATA / 'references' / (ident + '.wav')
    target.parent.mkdir(exist_ok=True)
    if not target.exists():
        with tarfile.open(path(dataset, f'data/he_il/audio/{split}.tar.gz', 'dataset')) as archive:
            member = next(m for m in archive if m.name.endswith('/' + ident + '.wav'))
            target.write_bytes(archive.extractfile(member).read())
    return str(target), row[2]

def main():
    out = ROOT.parent / 'out' / OUTPUT_NAME
    out.mkdir(parents=True, exist_ok=True)
    (out / 'paragraph.txt').write_text(' '.join(SENTENCES) + '\n', encoding='utf-8')
    print('Loading Hebrew vocalizer and model...', flush=True)
    pk = Phonikud(path('thewh1teagle/phonikud-onnx', 'phonikud-1.0.int8.onnx'))
    voc = lambda text: pk.add_diacritics(text).replace('|', '')
    cfg = OmegaConf.load(str(resources.files('f5_tts').joinpath('configs/F5TTS_v1_Base.yaml'))).model.arch
    model = load_model(DiT, dict(cfg), path('Yzamari/f5tts-hebrew-v2', 'model.safetensors'),
                       mel_spec_type='vocos', vocab_file=path('Yzamari/f5tts-hebrew-v2', 'vocab.txt'),
                       device='cpu', use_ema=True)
    # Keep mel preprocessing in float32 but use half precision in the main
    # network, avoiding GPU memory pressure on 8 GB cards.
    model.transformer.half()
    model = model.to('cuda')
    vocoder = load_vocoder('vocos', device='cpu').to('cuda')
    for label, split, ident in VOICES:
        print('Generating', label, flush=True)
        audio, transcript = ref(split, ident)
        audio, transcript = preprocess_ref_audio_text(audio, voc(transcript))
        pieces = []
        for i, sentence in enumerate(SENTENCES):
            print(f'  sentence {i + 1}/{len(SENTENCES)}', flush=True)
            torch.manual_seed(0)
            wave, rate, _ = infer_process(audio, transcript, voc(sentence), model, vocoder,
                                          mel_spec_type='vocos', nfe_step=16, speed=1.0,
                                          cfg_strength=2.0, device='cuda', cross_fade_duration=0.15)
            pieces.extend([wave, np.zeros(int(rate * 0.3), dtype=np.float32)])
        sf.write(out / (label + '.wav'), np.concatenate(pieces), rate)
        print('Saved', out / (label + '.wav'), flush=True)

if __name__ == '__main__':
    main()

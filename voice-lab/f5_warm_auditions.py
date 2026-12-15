"""Compare voice references, delivery, and inference steps while timing each sample."""
from __future__ import annotations

import importlib.resources as resources
import json
from pathlib import Path
import time

from f5_sample import np, sf, torch, OmegaConf, Phonikud, DiT, path, ref, load_model, load_vocoder, infer_process, preprocess_ref_audio_text

OUT = Path(__file__).resolve().parent.parent / 'out' / 'f5-warm-voices'
TEXT = [
    'אתה מכיר את הרגע הזה שבו הכול נראה רגיל, ואז פתאום משהו קטן משנה את הסיפור?',
    'זה בדיוק מה שקרה באותו בוקר. השמש זרחה, הרחוב התמלא חיים, ואני הבנתי שההרפתקה רק מתחילה.',
    'אז בוא נצא לדרך יחד, ונגלה מה מסתתר מעבר לפינה הבאה.',
]
# Reference, sampling steps, speed, seed. B is the voice previously selected.
OPTIONS = [
    ('01-b-standard', 'train', '17355769841973090536', 16, 1.0, 0),
    ('02-b-detailed', 'train', '17355769841973090536', 32, 1.0, 0),
    ('03-b-fast', 'train', '17355769841973090536', 8, 1.0, 0),
    ('04-b-12-steps', 'train', '17355769841973090536', 12, 1.0, 0),
    ('05-b-new-take', 'train', '17355769841973090536', 16, 1.0, 42),
    ('06-b-quicker', 'train', '17355769841973090536', 16, 1.1, 0),
    ('07-male-a', 'train', '8106891343165387601', 16, 1.0, 0),
    ('08-male-d', 'train', '1287135298857903534', 16, 1.0, 0),
    ('09-male-new', 'dev', '2765856851071821351', 16, 1.0, 7),
    ('10-original-demo', 'dev', '12632262789732552882', 16, 1.05, 7),
]

def main():
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / 'paragraph.txt').write_text(' '.join(TEXT) + '\n', encoding='utf-8')
    vocalizer = Phonikud(path('thewh1teagle/phonikud-onnx', 'phonikud-1.0.int8.onnx'))
    vocal = lambda text: vocalizer.add_diacritics(text).replace('|', '')
    processed = [vocal(t) for t in TEXT]
    cfg = OmegaConf.load(str(resources.files('f5_tts').joinpath('configs/F5TTS_v1_Base.yaml'))).model.arch
    model = load_model(DiT, dict(cfg), path('Yzamari/f5tts-hebrew-v2', 'model.safetensors'),
                       mel_spec_type='vocos', vocab_file=path('Yzamari/f5tts-hebrew-v2', 'vocab.txt'),
                       device='cpu', use_ema=True)
    model.transformer.half()
    model = model.to('cuda')
    vocoder = load_vocoder('vocos', device='cpu').to('cuda')
    refs = {}
    results = []
    for label, split, ident, steps, speed, seed in OPTIONS:
        print('AUDITION', label, flush=True)
        if ident not in refs:
            audio, transcript = ref(split, ident)
            refs[ident] = preprocess_ref_audio_text(audio, vocal(transcript))
        audio, transcript = refs[ident]
        parts = []
        started = time.perf_counter()
        for sentence in processed:
            torch.manual_seed(seed)
            wave, rate, _ = infer_process(audio, transcript, sentence, model, vocoder, mel_spec_type='vocos',
                                          nfe_step=steps, speed=speed, cfg_strength=2.0, device='cuda')
            parts.extend([np.asarray(wave, dtype=np.float32), np.zeros(int(rate * 0.3), np.float32)])
        elapsed = time.perf_counter() - started
        data = np.concatenate(parts)
        peak = float(np.max(np.abs(data)))
        rms = float(np.sqrt(np.mean(data * data)))
        gain = min(0.08 / max(rms, 1e-9), 0.95 / max(peak, 1e-9))
        sf.write(OUT / f'{label}.wav', data * gain, rate)
        result = {'name': label, 'reference': ident, 'steps': steps, 'speed': speed, 'seed': seed,
                  'seconds': round(len(data) / rate, 2), 'generation_seconds': round(elapsed, 2),
                  'raw_peak': round(peak, 3), 'raw_rms': round(rms, 3)}
        results.append(result)
        print('RESULT', json.dumps(result), flush=True)
        (OUT / 'results.json').write_text(json.dumps(results, indent=2), encoding='utf-8')

if __name__ == '__main__':
    main()

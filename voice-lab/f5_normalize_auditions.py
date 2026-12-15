"""Level the viable dramatic auditions for easier listening comparisons."""
from pathlib import Path

import numpy as np
import soundfile as sf

root = Path(__file__).resolve().parent.parent / 'out' / 'f5-hebrew-dramatic'
for label in 'abcd':
    audio, rate = sf.read(root / f'male-{label}.wav', dtype='float32')
    rms = np.sqrt(np.mean(audio * audio))
    gain = min(0.06 / max(rms, 1e-9), 0.95 / max(np.max(np.abs(audio)), 1e-9))
    sf.write(root / f'male-{label}-normalized.wav', audio * gain, rate)

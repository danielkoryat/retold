"""Exercise the audiobook worker adapter against the actual local F5 model."""
from pathlib import Path
import soundfile as sf
from pdf2epub_voice.engines.f5 import F5Engine

engine = F5Engine()
try:
    for text in ["שלום, זהו מבחן לקול החדש של ספר השמע.", "זהו המשפט השני, שנקרא באותו קול."]:
        audio = engine.synthesize(text, 'he', 'male-b', 1.0, 'standard')
        print('Generated', len(audio) / 24000, 'seconds', flush=True)
    sf.write(Path('out/f5-hebrew-local/worker-smoke.wav'), audio, 24000)
finally:
    engine.close()

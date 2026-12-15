"""Build a small real F5 audiobook using the same Reader as the app."""
from pathlib import Path
import shutil
from pdf2epub_voice.engines.f5 import F5Engine
from pdf2epub_voice.reader import Reader

class Client:
    def script(self, job):
        return {'title': 'סיפור קצר', 'authors': [], 'language': 'he', 'chapters': [
            {'title': '', 'paragraphs': [{'text': 'הלילה ירד על העיר. הרוח נשאה עמה ריח של גשם.', 'lang': 'he', 'kind': 'p'}]}]}
    def progress(self, *args):
        return {'ok': True}
    def upload(self, job, path, seconds, chapters):
        shutil.copyfile(path, 'out/f5-hebrew-local/audiobook-test.m4b')
        print(f'Built {seconds:.1f} seconds, {chapters} chapter', flush=True)

class Engines:
    def __init__(self):
        self.engine = F5Engine()
    def get(self, name):
        return self.engine

engines = Engines()
try:
    Reader(Client(), engines, Path('out/f5-hebrew-local')).read({
        'id': 'smoke', 'options': {'engine': 'f5', 'voice': 'male-b', 'speed': 1.0, 'quality': 'standard'},
        'has_cover': False, 'attempts': 1})
finally:
    engines.engine.close()

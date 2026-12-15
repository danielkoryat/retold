"""Render more male FLEURS references using the same local comparison passage."""
import f5_sample

f5_sample.VOICES = [
    ('male-a', 'train', '8106891343165387601'),
    ('male-b', 'train', '17355769841973090536'),
    ('male-c', 'train', '7812808272041395855'),
    ('male-d', 'train', '1287135298857903534'),
    ('male-e', 'dev', '7231034118042719230'),
]

if __name__ == '__main__':
    f5_sample.main()

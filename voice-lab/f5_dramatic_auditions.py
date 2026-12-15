"""Render a dramatic passage with the five male reference clips."""
import f5_sample
import f5_male_auditions  # Select the same reference clips.

f5_sample.OUTPUT_NAME = 'f5-hebrew-dramatic'
f5_sample.SENTENCES = [
    'הלילה ירד על העיר, והרוח נשאה עמה ריח של גשם מתקרב.',
    'עמדתי מול הדלת הישנה וידעתי שמאחוריה מסתתר הסוד שחיפשתי כל חיי.',
    'לרגע היססתי. ואז נשמעה מאחורי לחישה: אל תפתח את הדלת.',
    'הסתובבתי בבת אחת, אבל הרחוב היה ריק. רק הפנס המרצד הטיל צללים על הקיר.',
    'הנחתי את ידי על הידית, נשמתי עמוק, ופתחתי.',
    'מה שראיתי שם שינה את חיי לעד.',
]
f5_sample.main()

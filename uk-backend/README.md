# vot-uk-edge-tts (прототип)

Мінімальний прототип для перевірки закадрового перекладу українською через **Edge TTS** (`uk-UA-OstapNeural` / `uk-UA-PolinaNeural`) та браузерний userscript.

## 1. Браузерний userscript (`vot-uk-poc.user.js`)

Повністю працює в браузері (Tampermonkey / Violentmonkey) на YouTube:
- Бере субтитри прямо зі сторінки (`ytInitialPlayerResponse` → `json3`)
- Склеює короткі фрагменти та перекладає на `uk` (Google Translate → автоматичний fallback на MyMemory)
- Визначає стать голосу в реальному часі через **Web Audio API** (оцінка F0 / pitch з гістерезисом `155–168 Гц`)
- Приглушує оригінал під час озвучки (ducking)
- Озвучує через **Web Speech API** (у Microsoft Edge голоси `Ostap` і `Polina` доступні нативно) або через опційний локальний `edge-tts` proxy (`http://127.0.0.1:8787/tts`)

### Встановлення
1. Встанови **Tampermonkey** або **Violentmonkey**.
2. Створи новий скрипт і встав вміст `vot-uk-poc.user.js` (збережи `Ctrl+S`).
3. Відкрий будь-яке YouTube-відео з субтитрами — справа внизу з'явиться кнопка **`▶ УК озвучка (PoC)`**.

## 2. Python CLI прототип (`dub_uk.py`)

Пайплайн: **субтитри YouTube → переклад (`uk`) → синтез мови (`edge-tts`) → вирівнювання по таймкодах (`ffmpeg`) → MP3**.

## Вимоги
- `ffmpeg` та `ffprobe` у `PATH`
- Python + `uv` (або `venv` + `pip`)

## Запуск

```bash
# 1. Тестові приклади обох голосів (Ostap і Polina)
.venv/bin/python dub_uk.py --demo --out demo_samples

# 2. Озвучити довільний текст
.venv/bin/python dub_uk.py --text "Привіт, це тест!" --voice polina --out test.mp3

# 3. Озвучити перші 60 секунд YouTube-відео
.venv/bin/python dub_uk.py \
  --url "https://www.youtube.com/watch?v=VIDEO_ID" \
  --voice ostap \
  --max-duration 60 \
  --save-json segments.json \
  --out output_uk.mp3
```

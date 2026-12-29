<!-- loaders links -->

[tampermonkey-link]: https://www.tampermonkey.net/index.php
[violentmonkey-opera]: https://chrome.google.com/webstore/detail/violent-monkey/jinjaccalgkegednnccohejagnlnfdag
[violentmonkey-link]: https://violentmonkey.github.io

<!-- FAQs / Upstream -->

[devmode-enable]: https://www.tampermonkey.net/faq.php#Q209
[opera-search-results-access]: https://help.opera.com/en/extensions/content-scripts/
[upstream-repo]: https://github.com/ilyhalight/voice-over-translation
[vot-supported-sites]: https://github.com/ilyhalight/voice-over-translation/wiki/%5BEN%5D-Supported-sites

<!-- Install / Build -->

[vot-dist]: https://raw.githubusercontent.com/maksdq/voice-over-translation-ukrainian/master/dist/vot.user.js
[vot-issues]: https://github.com/maksdq/voice-over-translation-ukrainian/issues
[vot-backend-dir]: ./uk-backend
[vot-deploy]: ./uk-backend/DEPLOY.md
[nodejs-link]: https://nodejs.org

<!-- Badges -->

[badge-uk]: https://img.shields.io/badge/%D0%BC%D0%BE%D0%B2%D0%B0-%D0%A3%D0%BA%D1%80%D0%B0%D1%97%D0%BD%D1%81%D1%8C%D0%BA%D0%B0%20%F0%9F%87%BA%F0%9F%87%A6-blue
[badge-license]: https://img.shields.io/badge/license-MIT-green
[badge-status]: https://img.shields.io/badge/backend-online-brightgreen

<!-- Content -->

<div align="center">
  <h1>voice-over-translation-ukrainian (<code>vot-uk</code>)</h1>
  <p>Дивіться відео іншою мовою із закадровим перекладом <b>українською</b> та субтитрами в будь-якому браузері</p>

[![uk][badge-uk]](#встановлення)
[![license][badge-license]](./LICENSE)
[![status][badge-status]](https://vot-uk.maksde.tech/health)

[Встановлення](#встановлення) ·
[Можливості](#можливості) ·
[Власний бекенд](#власний-бекенд-uk-backend) ·
[Збірка](#як-зібрати-скрипт) ·
[Підтримувані сайти][vot-supported-sites]

  <img src="./img/promo/vot-banner-uk.jpg" alt="VOT-UK — Закадровий переклад українською"/>
</div>

---

> Це форк оригінального проєкту [ilyhalight/voice-over-translation][upstream-repo] (ліцензія MIT), адаптований під **український закадровий переклад**. Усі права на оригінальний код належать його авторам.

## Встановлення

> [!WARNING]
> **Для користувачів Tampermonkey 5.2+ (MV3):**
> У браузерах на базі **Chromium** (Chrome, Edge, Brave, Vivaldi тощо):
> 1. Відкрийте сторінку розширень (`chrome://extensions`) та увімкніть **«Режим розробника»** (детальніше у [документації Tampermonkey][devmode-enable]).
> 2. У **Chromium 138+** відкрийте деталі розширення Tampermonkey та увімкніть **«Allow User Scripts»**.

> [!WARNING]
> **Для Opera:**
> Використовуйте **[Violentmonkey][violentmonkey-opera]** замість Tampermonkey і в налаштуваннях розширення увімкніть **«Allow access to search page results»** ([інструкція Opera][opera-search-results-access]).

1. Встановіть менеджер користувацьких скриптів: **[Tampermonkey][tampermonkey-link]** (або **[Violentmonkey][violentmonkey-link]**).
2. Натисніть сюди → **[Встановити `vot.user.js`][vot-dist]** (оновлення підтягуватимуться автоматично через `@updateURL`).
3. Відкрийте відео (наприклад, на YouTube, Twitch, X/Twitter, Vimeo тощо), оберіть мову перекладу **UK / Українська** і натисніть **Translate video**.

## Можливості

- **Українська озвучка (Edge TTS)** — природні голоси `uk-UA-OstapNeural` та `uk-UA-PolinaNeural`.
- **Автоматичне перемикання голосів за статтю** — у браузері через Web Audio API (F0 pitch) без ручного налаштування перемикає між чоловічим (`Ostap`) і жіночим (`Polina`) голосом.
- **Якісний переклад через DeepL API** — включно з **`ru → uk`**, `en → uk` та іншими мовами.
- **Швидкий старт + фонова догенерація** — перші **3 хвилини** відео готуються за ~10–20 с, поки повна доріжка догенеровується у фоні.
- **Спільний серверний кеш** — уже перекладені відео миттєво завантажуються для всіх користувачів без повторного перекладу й синтезу.
- **Підтримка всіх сайтів із `@match`:**
  - на YouTube субтитри забираються прямо в браузері (з авто-тригером CC та `&pot=`);
  - на інших сайтах використовуються субтитри плеєра / HTML5 `<track>`, а якщо субтитрів немає — серверний **Groq Whisper (`whisper-large-v3-turbo`)** із фільтром галюцинацій на тиші/музиці.
- **Чистий інтерфейс:** прибрано російську мову з цільового списку, логін в акаунт Яндекса та меню *Live voices* (працювало лише для російської).
- **Налаштування «Не перекладати з української»** (`uk` додано в `dontTranslateLanguages`).
- Мови **`en`** та **`kk`** продовжують працювати через стандартний API `voice-over-translation`.

## Власний бекенд (`uk-backend`)

Публічний бекенд форку працює за адресою `https://vot-uk.maksde.tech` (статус: [`/health`](https://vot-uk.maksde.tech/health)).

Вихідний код бекенду (`server.py`, `Dockerfile`, `docker-compose.yml`, `Caddyfile`) знаходиться в папці [`uk-backend`][vot-backend-dir]. Покрокова інструкція деплою (зокрема для Oracle Cloud Always Free 1 GB RAM з `LOW_RAM=1`) описана в [`uk-backend/DEPLOY.md`][vot-deploy].

## Як зібрати скрипт

Потрібен **[Node.js][nodejs-link]** (`>= 22.12.0`).

```bash
git clone https://github.com/maksdq/voice-over-translation-ukrainian.git
cd voice-over-translation-ukrainian
npm install
npm run build:gm:default
```

Готовий файл з'явиться у `dist/vot.user.js`.

## Подяки та ліцензія

- Оригінальний проєкт: **[ilyhalight/voice-over-translation][upstream-repo]**
- Повідомити про помилку або запропонувати покращення: **[Issues][vot-issues]**
- Ліцензія: **[MIT](./LICENSE)**

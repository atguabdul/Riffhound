# Riffhound

Identify songs from a clip, lyrics, an image, or a name, then find them on Spotify, YouTube Music, or SoundCloud.

![Riffhound](docs/screenshot.png)

## Features

- **Clips:** Recognizes songs from video or audio files, or from TikTok, Instagram, YouTube, and X links.
- **Lyrics:** Finds a song from a partial or misspelled excerpt.
- **Images:** Reads album covers, screenshots, and song lists.
- **Names:** Accepts song or album names, one per line.
- **Platforms:** Adds results to Spotify playlists directly, and provides links for YouTube Music and SoundCloud.
- **Accounts:** Requires sign-in. Administrators can ban users by IP address and device.
- **Languages:** Arabic and English.

## Installation (Windows)

1. Install [Python](https://www.python.org/downloads/) and select **Add Python to PATH**.
2. Download this repository (**Code** → **Download ZIP**) and extract it.
3. Run `install_windows.bat`. A Riffhound shortcut is added to the Desktop and the Start menu.

On macOS, run `start_mac.command`.

## Requirements

- **Spotify:** Adding to playlists requires a Spotify developer app whose owner has Premium. Without it, the app provides links only.
- **Images and lyrics:** Require a free Gemini API key or a local Ollama model, configured in Settings.

## License

Code: [MIT](LICENSE). The icon and background images belong to their respective owners.

---

<div dir="rtl">

# Riffhound

يتعرّف على الأغاني من مقطع أو كلمات أو صورة أو اسم، ثم يبحث عنها في Spotify أو YouTube Music أو SoundCloud.

## المزايا

- **المقاطع:** يتعرّف على الأغاني من ملفات الفيديو والصوت، أو من روابط TikTok وInstagram وYouTube وX.
- **الكلمات:** يحدد الأغنية من جزء من كلماتها، حتى لو كان ناقصًا أو فيه أخطاء.
- **الصور:** يقرأ أغلفة الألبومات ولقطات الشاشة وقوائم الأغاني.
- **الأسماء:** يقبل أسماء الأغاني أو الألبومات، كل اسم في سطر.
- **المنصات:** يضيف النتائج إلى قوائم Spotify مباشرة، ويوفر روابط YouTube Music وSoundCloud.
- **الحسابات:** يتطلب تسجيل الدخول، ويستطيع المشرف حظر المستخدمين حسب عنوان IP والجهاز.
- **اللغات:** العربية والإنجليزية.

## التثبيت (ويندوز)

1. ثبّت [Python](https://www.python.org/downloads/) وفعّل خيار **Add Python to PATH**.
2. نزّل المستودع (**Code** ← **Download ZIP**) وفك الضغط.
3. شغّل `install_windows.bat`، فيُضاف اختصار Riffhound إلى سطح المكتب وقائمة ابدأ.

على macOS، شغّل `start_mac.command`.

## المتطلبات

- **Spotify:** الإضافة إلى القوائم تتطلب تطبيق مطوّر في Spotify يملك صاحبه اشتراك Premium. وبدونه يعرض البرنامج الروابط فقط.
- **الصور والكلمات:** تتطلب مفتاح Gemini API مجانيًا أو نموذج Ollama محليًا، ويُضبط ذلك من الإعدادات.

## الترخيص

الكود: [MIT](LICENSE). الأيقونة وصور الخلفيات ملك لأصحابها.

</div>

# Accounts Server

A free Cloudflare Worker that manages sign-in and bans for Riffhound.

## Setup

1. Create a free account at [dash.cloudflare.com](https://dash.cloudflare.com).
2. **Storage & Databases** → **D1 SQL Database** → **Create**, named `sqa-auth`.
3. **Workers & Pages** → **Create** → **Start with Hello World**, named `sqa-auth` → **Deploy**.
4. **Edit code**, replace the content with `worker.js`, then **Deploy**.
5. **Settings** → **Bindings** → **Add** → **D1 database**: variable name `DB`, database `sqa-auth`.
6. Set the Worker URL in `riffhound.py`:
   ```python
   AUTH_SERVER = "https://sqa-auth.<your-subdomain>.workers.dev"
   ```
7. Open Riffhound and create the first account. It becomes the administrator.

## Notes

- IP addresses can change or be shared. Bans therefore also apply to the device.
- The client is open source and can be modified. For stronger protection, distribute a compiled build.

---

<div dir="rtl">

# سيرفر الحسابات

خادم مجاني على Cloudflare يدير تسجيل الدخول والحظر في Riffhound.

## الإعداد

1. أنشئ حسابًا مجانيًا في [dash.cloudflare.com](https://dash.cloudflare.com).
2. **Storage & Databases** ← **D1 SQL Database** ← **Create**، باسم `sqa-auth`.
3. **Workers & Pages** ← **Create** ← **Start with Hello World**، باسم `sqa-auth` ← **Deploy**.
4. **Edit code**، واستبدل المحتوى بملف `worker.js`، ثم **Deploy**.
5. **Settings** ← **Bindings** ← **Add** ← **D1 database**: اسم المتغير `DB`، وقاعدة البيانات `sqa-auth`.
6. ضع رابط الخادم في `riffhound.py`:
   ```python
   AUTH_SERVER = "https://sqa-auth.<your-subdomain>.workers.dev"
   ```
7. افتح Riffhound وأنشئ أول حساب، فيصبح هو المشرف.

## ملاحظات

- عنوان IP قد يتغير أو يُشارَك، لذلك يشمل الحظر الجهاز أيضًا.
- البرنامج مفتوح المصدر ويمكن تعديله. لحماية أقوى، وزّع نسخة مُجمّعة.

</div>

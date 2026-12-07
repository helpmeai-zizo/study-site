# دراسة AI — Study AI

موقع مذاكرة بالذكاء الاصطناعي، مشروع مدرسي.
AI-powered study site (school project).

## إيه اللي بيعمله / What it does

- **حساب ودخول**: تسجيل حساب جديد وتسجيل دخول بكلمة سر مشفّرة (PBKDF2-SHA256).
- **الصفحة الرئيسية**: تعريف بالموقع وملخص سريع لتقدمك.
- **صفحة المذاكرة**: موادك ودروسك، نسبة الإنجاز، واللي لسه وراك. تنظيم وقت المذاكرة بجلسات.
- **الصندوق (Box)**: ترفع PDF / Word / Excel / TXT، والـ AI يقرأ الملف ويعمل منه:
  فلاش كاردز + كويز تفاعلي + تلخيص.
- **وضع المذاكرة (Study Mode)**: تختار الدرس اللي خلصته، الـ AI يسألك سؤال. لو إجابتك صح
  يقولك كمّل والدرس يتسجل إنه خلص. لو غلط يشرحلك الجزء ده تاني.
- **البروفايل**: الإيميل، اسم المستخدم، إحصائياتك، والسيرتيفيكيشنز.

## التقنيات / Stack

- **Front end**: HTML + CSS + JavaScript مكتوبين بإيد (بدون frameworks)، تصميم متوافق مع الموبايل
  (mobile-first, RTL)، وتفاعل لحظي بالـ JavaScript: قلب الفلاش كاردز، تصحيح الكويز فورًا،
  وشاشة تحميل أثناء تحليل الملف.
- **Back end**: Python + Flask، وGunicorn في الإنتاج.
- **Database**: PostgreSQL على Render (SQLite محليًا للتطوير) — الجداول: users, subjects, lessons,
  certs, materials, plans, rounds.
- **AI**: Google Gemini API (مع Groq كخطة بديلة، ومُلخّص محلي لو الـ AI مش متاح).
- **استخراج النص**: pypdf, python-docx, openpyxl.

## التشغيل محليًا / Run locally

```bash
pip install -r requirements.txt
export GEMINI_API_KEY=...   # optional; the site still works without it
python3 -m flask --app app run --port 5000
```

## ملاحظات / Notes

- النسخة المجانية على Render بتنام بعد فترة خمول، فأول فتح ممكن ياخد 30-60 ثانية.
- ملفات المستخدمين محفوظة في قاعدة البيانات، والملف نفسه بيتقرأ مرة واحدة وقت الرفع.

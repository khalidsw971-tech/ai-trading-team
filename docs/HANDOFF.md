# ملف التسليم: مشروع ai-trading-team

هاد الملف بيلخّص كل شي صار بالمحادثة الأولى، عشان أي جلسة Claude جديدة تكمل من نفس المكان.
**لـ Claude بالجلسة الجديدة:** اقرأ هاد الملف كامل، وبعدين `README.md`، قبل ما تعمل أي إشي.

---

## 1. الهدف

فريق وكلاء ذكاء اصطناعي (Claude) بيتداول **كريبتو وفوركس** بشكل آلي، مع حماية صارمة من الخسارة.
المستخدم اختار: **تيم وكلاء AI**، سوق **كريبتو أو فوركس**، والهدف **تداول آلي حقيقي** (بس بعد تجربة طويلة).
آخر طلب: **التداول عن طريق وسيط CFI** (CFI Financial Group، عنده فرع بالأردن) على منصة **MetaTrader 5**.

- المستودع: https://github.com/khalidsw971-tech/ai-trading-team (عام، فرع `main`)
- اللغة: Python 3.10+ (انجرب على 3.13)
- الموديل: `claude-opus-5-5` عن طريق مكتبة `anthropic` الرسمية (2.x)

## 2. طريقة التعامل مع المستخدم

- بيكتب **بالعامية الأردنية**. الرد بالعربي بنفس الأسلوب، والكود والتعليقات بالإنجليزي، والـ README والتقارير بالعربي.
- الرفع على GitHub: **مباشرة على `main` بدون Pull Request** (المستخدم طلب هيك لأنه مستودع جديد).
- جهاز المستخدم **Windows**، وعنده Chrome وتطبيق Claude Desktop (Claude Duet).
- **قواعد أمان ثابتة:**
  - لا تطلب ولا تكتب كلمة سر CFI أو أي مفتاح. المستخدم بيكتبها بنفسه بملفات `.env*` (مستثناة من git).
  - لا تعمل أي عملية مالية (إيداع، سحب، صفقة حقيقية، تغيير إعدادات حساب) بدون موافقة صريحة.
  - ابدأ دايماً بـ `paper` وبعدين حساب Demo. وضع `live` مقفول بجملة تأكيد.
  - المستخدم طلب يدخل على لوحة تحكم CFI (clients.cfifinancial.com). رفضت أدخل بكلمة سره. الطريق الصح: هو بيفتح حساب Demo بنفسه وبيحط البيانات بملف `.env.cfi`.

## 3. شكل التيم

| الدور | النوع | الملف |
|---|---|---|
| المحلل الفني | Claude (effort medium) | `agents.py` `TechnicalAnalyst` |
| محلل الأخبار | Claude + web_search (effort low) | `agents.py` `NewsAnalyst` |
| مدير المحفظة | Claude (effort high) بيقرر LONG / SHORT / CLOSE / HOLD | `agents.py` `PortfolioManager` |
| المدقق | Claude مستقل (effort high) | `agents.py` `Auditor`، `audit.py` |
| مدير المخاطر | **كود ثابت**، إله الكلمة الأخيرة | `risk.py` |
| المنفّذ | كود | `brokers.py`، `oanda.py`، `mt5.py` |
| الحارس | كود، كل `GUARD_SECONDS` | `team.py` `Desk.guard` |

**مسار الدورة** (`team.py` `Desk.analyze`):
الشموع ← مؤشرات بالكود (`indicators.py`) ← المحلل الفني والأخبار بالتوازي ← مدير المحفظة ←
**المدقق** (بس لفتح صفقة: بيرفض أو بينزّل الثقة، ما بيرفعها؛ إذا ما رد = ما في صفقة) ←
**مدير المخاطر** ← التنفيذ ← السجل (`journal.py`، SQLite).
التسكير والانتظار ما بيستنوا المدقق أبداً.

**ليش الكود بيتحكم بالمخاطر مش الذكاء الاصطناعي:** الغلطة بتكلف فلوس حقيقية، فالحدود الصارمة بالكود.
التيم مبني كـ workflow بالكود مع طلبات Claude منظمة (structured outputs)، مش agent حر.

**تفاصيل الاتصال بـ Claude** (`llm.py`): `client.beta.messages.parse` مع `output_format=<Pydantic>`،
`output_config={"effort": ...}`، `betas=["server-side-fallback-2026-07-01"]`، `fallbacks="default"`،
`max_tokens=16000`، وأداة `web_search_20260318` لمحلل الأخبار. أي خطأ أو رفض أو `max_tokens` بيرجّع `None`، يعني ما في صفقة.

## 4. الوسطاء

| | كريبتو | فوركس OANDA | CFI (MT5) |
|---|---|---|---|
| الإعداد | `MARKET=crypto` | `MARKET=forex` `BROKER=oanda` | `MARKET=forex` `BROKER=mt5` |
| ملف المثال | `.env.example` | `.env.forex.example` | `.env.cfi.example` |
| الكود | `market.py` (ccxt)، `brokers.py` `CcxtBroker` | `oanda.py` | `mt5.py` |
| الاتجاه | شراء فقط (سبوت) | شراء وشورت | شراء وشورت |
| الوقف | الحارس بالبرنامج | عند OANDA مع الأمر | عند CFI مع الأمر (sl/tp) |
| الجهاز | أي جهاز | أي جهاز | **Windows فقط** مع برنامج MT5 مفتوح |

- الأوضاع: `paper` (محاكاة محلية على أسعار حقيقية، `PaperBroker`) ← `testnet` (حساب تجريبي) ← `live` (لازم `LIVE_CONFIRM=I_ACCEPT_REAL_MONEY_RISK`).
- **CFI:** وضع `testnet` بيرفض حساب حقيقي، و`live` بيرفض حساب Demo (من `account_info().trade_mode`).
  رقم خاص `MT5_MAGIC=20261217` بيميّز صفقات البوت، فما بيلمس الصفقات اليدوية. اللوتات حسب مواصفات كل رمز،
  والتحويل لعملة الحساب من `order_calc_profit`، وقوة الشراء من `order_calc_margin`. ما في تداول فوركس بالويكند.
  أسماء الرموز: `EUR/USD` بتصير `EURUSD` + `MT5_SYMBOL_SUFFIX`.
- ثوابت MT5 انأخذت من حزمة `MetaTrader5` 5.0.6231 الرسمية. ثوابت `SYMBOL_FILLING_FOK=1` و`IOC=2` مش موجودة بالحزمة، فانعرّفت بـ `mt5.py`.
- البحث أكّد إن CFI بتوفر MT5 (وكمان cTrader). ما لقينا API رسمي خاص بـ CFI، فاستعملنا MT5.
  ترخيص الأردن: أغلب المصادر بتقول فرعهم مرخص من هيئة الأوراق المالية، ومصدر واحد بيقول لأ. لازم المستخدم يتأكد بنفسه.

## 5. حدود المخاطر الافتراضية

| | كريبتو | فوركس / CFI |
|---|---|---|
| خسارة الصفقة (`RISK_PER_TRADE_PCT`) | 1% | 0.5% |
| أقصى صفقة / تعرض كلي | 10% / 40% | 100% / 200% (رافعة 2:1) |
| الوقف (`MIN/MAX_STOP_PCT`) | 0.5–8% | 0.15–2% |
| خسارة يومية توقف الصفقات الجديدة | 3% | 2% |
| صفقات باليوم / مفتوحة | 6 / 3 | 4 / 3 |
| أقل ثقة / أقل عائد للمخاطرة | 0.6 / 1.5 | 0.6 / 1.5 |

- حجم الصفقة = أصغر قيمة من: حجم المخاطرة، أقصى صفقة، اقتراح الموديل، المساحة تحت سقف التعرض، قوة الشراء عند الوسيط.
- مدير المحفظة بقدر يقرّب الوقف بس (`RiskManager.tighter_stop`).
- مفتاح الطوارئ: ملف `KILL`، واحد لكل الأسواق. الأوامر: `kill`، `kill --flatten`، `resume`.
- المدقق بيكتب تقرير يومي بالعربي بمجلد `reports/`. `AUDITOR_CAN_HALT=false` افتراضياً، يعني التوصية بالإيقاف بتنكتب بالتقرير بس.

## 6. الأوامر

```bash
pip install -r requirements.txt                       # على Windows بيثبّت MetaTrader5 كمان
python -m pytest -q                                   # 55 اختبار
python -m trading_team --env .env.cfi run --once      # دورة وحدة على CFI
python -m trading_team --env .env.cfi run             # تشغيل مستمر
python -m trading_team --env .env.cfi status
python -m trading_team --env .env.cfi audit [--day YYYY-MM-DD]
python -m trading_team kill [--flatten] | resume
```

## 7. شو انجرب وشو لأ

- ✅ 55 اختبار نجحوا (`tests/`): المخاطر، المحاكاة، الشورت، تحويل العملات (USD/JPY)، OANDA على سيرفر وهمي،
  MT5 على terminal وهمي (`tests/test_mt5.py` `FakeMT5`)، المدقق والتقرير.
- ✅ طلبات Claude انفحص شكلها على سيرفر وهمي (الموديل، effort، schema، fallbacks، web_search).
- ✅ مكتبة OANDA اتصلت بالسيرفر الحقيقي ورجعت 401 مفهوم بتوكن غلط.
- ❌ **ما انجرب مع Claude الحقيقي** (ما كان في مفتاح API بالجلسة الأولى).
- ❌ **ما انجرب على MT5 أو CFI حقيقي** (الجلسة الأولى كانت سيرفر Linux بعيد، وMT5 بده Windows).
- ❌ ما انجرب على بورصة كريبتو حقيقية (Binance كانت محجوبة من السيرفر).
- التكلفة التقديرية: حوالي 4–5 دولار باليوم لكل سوق (3 رموز كل 4 ساعات)، والمدقق أقل من دولار زيادة.

## 8. الخطوات الجاية (على جهاز المستخدم الـ Windows)

1. `git clone https://github.com/khalidsw971-tech/ai-trading-team.git` وادخل المجلد.
2. تأكد من Python 3.10+ (`python --version`). اعمل venv وثبّت `requirements.txt`، وشغّل الاختبارات.
3. المستخدم بيفتح **حساب MT5 Demo عند CFI** بنفسه، وبيسجّل دخول ببرنامج MT5،
   وبيفعّل Tools ← Options ← Expert Advisors ← **Allow algorithmic trading**.
4. انسخ `.env.cfi.example` لـ `.env.cfi`. **المستخدم بيكتب** `MT5_LOGIN` و`MT5_PASSWORD` و`MT5_SERVER` و`ANTHROPIC_API_KEY`
   (أو بيعمل `ant auth login`).
5. افحص الربط بسكربت صغير بيقرأ بس: `initialize`، `account_info().trade_mode` (لازم 0 = Demo)، `currency`،
   ووجود الرموز بـ Market Watch، وإذا في لاحقة لأسماء الرموز (مثل `.r`) حطها بـ `MT5_SYMBOL_SUFFIX`.
   اطّلع على `symbol_info` للذهب والأزواج (حجم العقد، أقل لوت، `filling_mode`، `trade_stops_level`).
6. أول تشغيل: `TRADING_MODE=paper`، دورة وحدة `run --once`. راجع القرارات بجدول `decisions` وتقرير `audit`.
7. بعد أيام على `paper` بنتائج منطقية: `TRADING_MODE=testnet` على الـ Demo، وراقب كل صفقة ببرنامج MT5.
8. `live` بس بعد أسابيع، وبقرار صريح من المستخدم، وبمبلغ صغير.

**نقاط لازم تنتبهلها أول تشغيل حقيقي على MT5:**
- `trade_stops_level`: إذا الوقف قريب كثير بترجع 10016 (Invalid stops). الكود بيسجّل الخطأ وما بيفتح.
- `res.order` مقابل رقم الصفقة (position ticket): الكود بيدوّر بالـ magic إذا ما تطابقوا. تأكد إنه بيسجّل الرقم الصح.
- `history_deals_get(position=...)`: الكود بيحسب الربح الصافي من كل الصفقات (profit + commission + swap + fee). تأكد إنه بيطابق MT5.
- أوقات الشموع جاية بتوقيت سيرفر الوسيط مش UTC. ما بتأثر على المؤشرات، بس انتبه إذا استعملتها لإشي ثاني.

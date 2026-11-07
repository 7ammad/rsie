# RSIE

RSIE helps people test whether a correction actually changes an AI assistant’s behavior. It records what went wrong, compares the original instructions with a proposed fix on fresh tasks, and keeps the evidence needed to accept, reopen or roll back a change.

## Try the offline demo

Use Python 3.11 or newer. From the repository directory, run:

```sh
python -B demonstrate.py --output rsie-demo
```

Choose a new output directory each time. The demo creates two synthetic agent workspaces, evaluates a proposed change, applies it to one workspace and rolls it back. Inspect `rsie-demo/commands.json` for the actions and results. The demo uses the Python standard library and requires no model account.

```sh
python -B -m unittest discover -s tests -q
```

## Using your own data

Start with `python -B onboard.py --help` to create a local agent workspace. The example starting methods live in `examples/methods.json`. Use `cli.py` for evidence and proposals, and `host.py` for manual delivery and capture. The optional capture service reads configured local chat sources. Model review and trial commands can send excerpts to a configured model service and use account credits. Keep personal data, generated workspaces and receipts outside your Git checkout when working with real chats.

## جرّب RSIE

هل سبق أن صححت خطأً لمساعد ذكاء اصطناعي ثم رأيته يكرره؟ يساعدك RSIE على اختبار التصحيح. سجّل ما حدث، ثم قارن أداء المساعد في مهام جديدة قبل إضافة التعليمات وبعدها. يمكنك الاحتفاظ بالتصحيح أو التراجع عنه بناءً على النتيجة.

ابدأ بالأمر الموجود أعلاه. يستخدم المثال بيانات افتراضية ويعمل محليًا دون حساب لنموذج ذكاء اصطناعي. ستجد خطوات التجربة ونتائجها في ملف `commands.json` داخل مجلد التجربة. نرحب بملاحظاتك بالعربية أو الإنجليزية في تبويب Issues. يكفي مثال افتراضي يعيد إنتاج المشكلة؛ احتفظ بمحادثاتك الخاصة على جهازك.

## Feedback

Try it on a recurring mistake and open an issue with a small synthetic example. Tell us what you expected, what happened, and whether the correction helped. Feedback in Arabic and English is welcome.

Released under the MIT License.

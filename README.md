# Harry Potter – Quiz (Cloud Run)

Ein eigenständiger Flask-Service für ein spielbares Harry-Potter-Quiz mit 7 Levels (Band 1–7), jeweils 30 Fragen inkl. Zaubern und Streak-/Score-System.

## Voraussetzungen

Lege diese Dateien ins Repo-Root (oder in `QUIZ_DIR`):
- `quiz-band-1.json` … `quiz-band-7.json`

## Lokal starten

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
source .venv/bin/activate

pip install -r requirements.txt
python main.py

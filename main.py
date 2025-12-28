#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
API:
- GET /api/health                      -> Überprüft den Zustand des Dienstes
- GET /api/levels                      -> Ruft die verfügbaren Quiz-Level ab
- POST /api/run/start                   -> Startet einen neuen Quiz-Durchlauf
- POST /api/run/resume                  -> Setzt einen unterbrochenen Quiz-Durchlauf fort
- POST /api/run/answer                  -> Übermittelt eine Antwort auf eine Frage
- POST /api/run/spell/remove-wrong      -> Wendet einen Zauber an, um eine falsche Antwort zu entfernen
- POST /api/run/spell/shake-correct     -> Wendet einen Zauber an, um die richtige Antwort anzuzeigen
"""

import hashlib
import json
import os
import random
import re
import time
import uuid
from typing import Any, Dict, List, Tuple

from flask import Flask, jsonify, render_template_string, request
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

# ------------------------------------------------------------
# 0) META / LINKS
# ------------------------------------------------------------

LANDING_URL = "https://data-tales.dev/"
COOKBOOK_URL = "https://data-tales.dev/cookbook/"
PLZ_URL = "https://plz.data-tales.dev/"
PAW_QUIZ_URL = "https://paw-quiz.data-tales.dev/"

SERVICE_META = {
    "service_name_slug": "hp-quiz",
    "page_title": "Quiz",
    "page_h1": "Fan Quizfragen zu den Harry-Potter-Bücher",
    "page_subtitle": "7 Levels (Band 1–7). 30 Fragen pro Level. Nutze Zauber, baue Streaks auf, knacke Highscores.",
}

# ------------------------------------------------------------
# 1) VALIDATION / HELPERS
# ------------------------------------------------------------

LEVEL_MIN = 1
LEVEL_MAX = 7
QUESTIONS_PER_LEVEL = 30
DIFFS = ("easy", "medium", "hard")

TOKEN_RE = re.compile(r"^[A-Za-z0-9._-]{20,6000}$")
CHOICE_RE = re.compile(r"^opt-[0-2]$")
QUIZ_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")

# IMPORTANT: Damit Runs wirklich "später" fortsetzbar sind, müssen Run-Tokens lange gültig sein.
# Default: 30 Tage (konfigurierbar via ENV)
RUN_TOKEN_MAX_AGE_S = int(os.getenv("RUN_TOKEN_MAX_AGE_S", str(30 * 24 * 60 * 60)))
# QID Tokens sind eher kurzlebig, aber für Resume via /api/run/resume nicht kritisch.
QID_TOKEN_MAX_AGE_S = int(os.getenv("QID_TOKEN_MAX_AGE_S", str(24 * 60 * 60)))


class QuizDataError(Exception):
    pass


def _json_error(message: str, status: int = 400):
    return jsonify({"ok": False, "error": message}), status


def _safe_int(v: Any, default: int = 0) -> int:
    try:
        return int(v)
    except Exception:
        return default


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _derive_secret_from_quiz_bytes(all_bytes: bytes) -> str:
    env_secret = (os.getenv("APP_SECRET") or "").strip()
    if env_secret:
        return env_secret
    return _sha256_bytes(all_bytes) or "hp-quiz-fallback-secret"


def _make_serializer(secret: str) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(secret_key=secret, salt="hp-quiz-v1")


def _token_dumps(s: URLSafeTimedSerializer, kind: str, payload: Dict[str, Any]) -> str:
    obj = {"k": kind, "p": payload}
    return s.dumps(obj)


def _token_loads(
    s: URLSafeTimedSerializer,
    token: str,
    kind: str,
    max_age_s: int,
) -> Dict[str, Any]:
    if not isinstance(token, str) or not TOKEN_RE.match(token):
        raise QuizDataError("Ungültiges Token-Format.")
    obj = s.loads(token, max_age=max_age_s)
    if not isinstance(obj, dict) or obj.get("k") != kind or not isinstance(obj.get("p"), dict):
        raise QuizDataError("Ungültiges Token.")
    return obj["p"]


def _validate_level(level: Any) -> int:
    lv = _safe_int(level, 0)
    if lv < LEVEL_MIN or lv > LEVEL_MAX:
        raise QuizDataError("Level muss zwischen 1 und 7 liegen.")
    return lv


def _shuffle_perm(n: int) -> List[int]:
    perm = list(range(n))
    random.shuffle(perm)
    return perm


# ------------------------------------------------------------
# 2) QUIZ DATA LOADING
# ------------------------------------------------------------

def _load_level_file(path: str, level: int) -> Tuple[Dict[str, Any], bytes]:
    try:
        raw = open(path, "rb").read()
    except FileNotFoundError as e:
        raise QuizDataError(f"Quiz-Datei fehlt: {os.path.basename(path)}") from e
    except Exception as e:
        raise QuizDataError(f"Quiz-Datei kann nicht gelesen werden: {os.path.basename(path)}") from e

    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception as e:
        raise QuizDataError(f"Quiz-Datei ist kein gültiges JSON: {os.path.basename(path)}") from e

    if not isinstance(data, dict):
        raise QuizDataError(f"Ungültiges Format in {os.path.basename(path)} (Root muss Objekt sein).")

    title = data.get("quiz_title")
    questions = data.get("questions")
    if not isinstance(title, str) or not title.strip():
        raise QuizDataError(f"quiz_title fehlt/ungültig in {os.path.basename(path)}.")
    if not isinstance(questions, list):
        raise QuizDataError(f"questions fehlt/ungültig in {os.path.basename(path)}.")
    if len(questions) != QUESTIONS_PER_LEVEL:
        raise QuizDataError(f"{os.path.basename(path)} muss genau 30 Fragen enthalten (hat {len(questions)}).")

    norm_qs: List[Dict[str, Any]] = []
    counts = {d: 0 for d in DIFFS}

    for idx, q in enumerate(questions):
        if not isinstance(q, dict):
            raise QuizDataError(f"Frage #{idx+1} in {os.path.basename(path)} ist kein Objekt.")
        qid = q.get("id")
        diff = q.get("difficulty")
        text = q.get("question")
        answers = q.get("answers")
        cidx = q.get("correct_index")

        if not isinstance(qid, str) or not qid.strip():
            raise QuizDataError(f"Frage #{idx+1} in {os.path.basename(path)}: id fehlt/ungültig.")
        if not QUIZ_ID_RE.match(qid.strip().replace("-", "_")):
            # tolerant: we keep it but do not trust it for security
            pass

        if diff not in DIFFS:
            raise QuizDataError(f"Frage {qid}: difficulty muss easy|medium|hard sein.")
        if not isinstance(text, str) or not text.strip():
            raise QuizDataError(f"Frage {qid}: question fehlt/ungültig.")
        if not isinstance(answers, list) or len(answers) != 3 or not all(isinstance(a, str) and a.strip() for a in answers):
            raise QuizDataError(f"Frage {qid}: answers muss Liste mit genau 3 Strings sein.")
        if not isinstance(cidx, int) or cidx < 0 or cidx > 2:
            raise QuizDataError(f"Frage {qid}: correct_index muss 0..2 sein.")

        counts[diff] += 1
        norm_qs.append(
            {
                "qid": qid.strip(),
                "difficulty": diff,
                "question": text.strip(),
                "answers": [a.strip() for a in answers],
                "correct_index": cidx,
            }
        )

    for d in DIFFS:
        if counts[d] != 10:
            raise QuizDataError(
                f"{os.path.basename(path)} muss je 10 Fragen pro Schwierigkeit enthalten "
                f"(easy={counts['easy']}, medium={counts['medium']}, hard={counts['hard']})."
            )

    return {"level": level, "title": title.strip(), "questions": norm_qs}, raw


def load_all_quizzes() -> Tuple[List[Dict[str, Any]], str]:
    quiz_dir = os.getenv("QUIZ_DIR") or os.path.dirname(os.path.abspath(__file__))
    all_levels: List[Dict[str, Any]] = []
    all_bytes = b""

    for lv in range(1, 8):
        path = os.path.join(quiz_dir, f"quiz-band-{lv}.json")
        level_data, raw = _load_level_file(path, lv)
        all_levels.append(level_data)
        all_bytes += raw + b"\n"

    secret = _derive_secret_from_quiz_bytes(all_bytes)
    return all_levels, secret


# ------------------------------------------------------------
# 3) APP
# ------------------------------------------------------------

app = Flask(__name__)

QUIZ_LEVELS: List[Dict[str, Any]] = []
QUIZ_ERROR: str = ""
SERIALIZER: URLSafeTimedSerializer = _make_serializer(os.getenv("APP_SECRET", "hp-quiz-init"))

try:
    QUIZ_LEVELS, _secret = load_all_quizzes()
    SERIALIZER = _make_serializer(_secret)
except Exception as e:
    QUIZ_ERROR = str(e).strip() or "Unbekannter Fehler beim Laden der Quizdaten."


def _state_from_run(runp: Dict[str, Any]) -> Dict[str, Any]:
    spells = runp.get("spells") or {}
    return {
        "level": runp.get("lvl"),
        "pos": runp.get("pos"),
        "total": QUESTIONS_PER_LEVEL,
        "score": runp.get("score"),
        "streak": runp.get("streak"),
        "best_streak": runp.get("best"),
        "spells": {
            "remove_wrong": spells.get("rw", 0),
            "shake_correct": spells.get("sc", 0),
        },
    }


def _make_question_payload(runp: Dict[str, Any]) -> Dict[str, Any]:
    lvl = runp["lvl"]
    pos = runp["pos"]
    order = runp["order"]
    q_idx = order[pos]
    q = QUIZ_LEVELS[lvl - 1]["questions"][q_idx]

    perm = _shuffle_perm(3)  # always shuffle answers (also on resume)
    options = [{"id": f"opt-{j}", "text": q["answers"][perm[j]]} for j in range(3)]
    qpayload = {
        "rid": runp["rid"],
        "lvl": lvl,
        "pos": pos,
        "q_idx": q_idx,
        "perm": perm,
        "cidx": q["correct_index"],
    }
    qid = _token_dumps(SERIALIZER, "qid", qpayload)
    return {
        "qid": qid,
        "idx": pos + 1,
        "difficulty": q["difficulty"],
        "text": q["question"],
        "options": options,
    }


def _compute_correct_id(qp: Dict[str, Any]) -> str:
    perm = qp["perm"]
    cidx = qp["cidx"]
    j = perm.index(cidx)
    return f"opt-{j}"


def _validate_run_and_qid(run_token: str, qid: str) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    try:
        runp = _token_loads(SERIALIZER, run_token, "run", max_age_s=RUN_TOKEN_MAX_AGE_S)
        qp = _token_loads(SERIALIZER, qid, "qid", max_age_s=QID_TOKEN_MAX_AGE_S)
    except SignatureExpired as e:
        raise QuizDataError("Token ist abgelaufen. Bitte starte das Level neu.") from e
    except BadSignature as e:
        raise QuizDataError("Token ist ungültig. Bitte starte das Level neu.") from e

    needed = ("rid", "lvl", "order", "pos", "score", "streak", "best", "spells", "correct_n", "t0", "cur")
    for k in needed:
        if k not in runp:
            raise QuizDataError("Run-Token ist unvollständig. Bitte starte das Level neu.")

    if not isinstance(runp["order"], list) or len(runp["order"]) != QUESTIONS_PER_LEVEL:
        raise QuizDataError("Run-Token ist ungültig (order).")
    if runp["pos"] < 0 or runp["pos"] > QUESTIONS_PER_LEVEL:
        raise QuizDataError("Run-Token ist ungültig (pos).")

    if qp.get("rid") != runp["rid"] or qp.get("lvl") != runp["lvl"] or qp.get("pos") != runp["pos"]:
        raise QuizDataError("Diese Frage passt nicht zum aktuellen Run.")

    expected_q_idx = runp["order"][runp["pos"]]
    if qp.get("q_idx") != expected_q_idx:
        raise QuizDataError("Diese Frage ist nicht die aktuelle Frage des Runs.")

    return runp, qp


def _update_run_token(runp: Dict[str, Any]) -> str:
    runp["pos"] = int(runp["pos"])
    runp["score"] = int(runp["score"])
    runp["streak"] = int(runp["streak"])
    runp["best"] = int(runp["best"])
    runp["correct_n"] = int(runp["correct_n"])
    return _token_dumps(SERIALIZER, "run", runp)


def _summary_from_run(runp: Dict[str, Any]) -> Dict[str, Any]:
    duration_s = max(0, int(time.time()) - int(runp.get("t0", int(time.time()))))
    accuracy = float(runp["correct_n"]) / float(QUESTIONS_PER_LEVEL)
    return {
        "level": runp["lvl"],
        "score": runp["score"],
        "accuracy": accuracy,
        "best_streak": runp["best"],
        "duration_s": duration_s,
    }


# ------------------------------------------------------------
# 4) ROUTES
# ------------------------------------------------------------

@app.get("/")
def index():
    html = r"""
<!doctype html>
<html lang="de">
<head>
  <meta charset="utf-8"/>
  <meta name="viewport" content="width=device-width, initial-scale=1"/>
  <meta name="theme-color" content="#0b0f19"/>
  <meta name="robots" content="noindex,nofollow"/>
  <title>{{ page_title }}</title>
  <style>
  :root{
    --bg: #0b0f19;
    --bg2:#0f172a;
    --card:#111a2e;
    --text:#e6eaf2;
    --muted:#a8b3cf;
    --border: rgba(255,255,255,.10);
    --shadow: 0 18px 60px rgba(0,0,0,.35);
    --primary:#6ea8fe;
    --primary2:#8bd4ff;
    --focus: rgba(110,168,254,.45);
    --radius: 18px;
    --container: 1100px;
    --gap: 18px;
    --font: ui-sans-serif, system-ui, -apple-system, Segoe UI, Roboto, Helvetica, Arial, "Apple Color Emoji","Segoe UI Emoji";
  }
  [data-theme="light"]{
    --bg:#f6f7fb;
    --bg2:#ffffff;
    --card:#ffffff;
    --text:#111827;
    --muted:#4b5563;
    --border: rgba(17,24,39,.12);
    --shadow: 0 18px 60px rgba(17,24,39,.10);
    --primary:#2563eb;
    --primary2:#0ea5e9;
    --focus: rgba(37,99,235,.25);
  }
  *{box-sizing:border-box}
  body{
    margin:0;
    font-family:var(--font);
    background: radial-gradient(1200px 800px at 20% -10%, rgba(110,168,254,.25), transparent 55%),
                radial-gradient(1000px 700px at 110% 10%, rgba(139,212,255,.20), transparent 55%),
                linear-gradient(180deg, var(--bg), var(--bg2));
    color:var(--text);
  }
  .container{max-width:var(--container); margin:0 auto; padding:0 18px;}
  .skip-link{
    position:absolute; left:-999px; top:10px;
    background:var(--card); color:var(--text);
    padding:10px 12px; border-radius:10px;
    border:1px solid var(--border);
  }
  .skip-link:focus{left:10px; outline:2px solid var(--focus)}
  .site-header{
    position:sticky; top:0; z-index:20;
    backdrop-filter: blur(10px);
    background: rgba(10, 14, 24, .55);
    border-bottom:1px solid var(--border);
  }
  [data-theme="light"] .site-header{ background: rgba(246,247,251,.75); }
  .header-inner{
    display:flex; align-items:center; justify-content:space-between;
    padding:14px 0; gap:14px;
  }
  .brand{display:flex; align-items:center; gap:10px; text-decoration:none; color:var(--text); font-weight:700}
  .brand-mark{
    width:14px; height:14px; border-radius:6px;
    background: linear-gradient(135deg, var(--primary), var(--primary2));
    box-shadow: 0 10px 25px rgba(110,168,254,.25);
  }

  /* Dropdown */
  .nav-dropdown{ position: relative; display: inline-flex; align-items: center; }
  .nav-dropbtn{
    background: none; border: none; padding: 0; margin: 0; font-family: inherit;
    color: var(--muted); text-decoration: none; font-weight: 600;
    display: inline-flex; align-items: center; gap: 8px;
    cursor: pointer; height: 100%;
  }
  .nav-dropbtn:hover{ color: var(--text); transform: none; }
  .nav-caret{ font-size: .9em; opacity: 1; }

  .nav-menu{
    position: absolute;
    top: calc(100% + 10px);
    left: 0;
    min-width: 240px;
    padding: 10px;
    z-index: 6000;
    backdrop-filter: blur(10px);
  }

  .nav-menu a{
    display: block;
    padding: 10px 10px;
    border-radius: 12px;
    text-decoration: none;
    color: var(--text);
    font-weight: 650;
  }
  .nav-menu a:hover{ background: rgba(110,168,254,.12); }

  /* --- Buttons / misc --- */
  .header-actions{display:flex; gap:10px; align-items:center}
  .header-note{
    display:flex; align-items:center; gap:8px;
    padding:8px 10px;
    border-radius:12px;
    border:1px solid var(--border);
    background: rgba(255,255,255,.04);
    color: var(--muted);
    font-weight: 750;
    font-size: 12px;
    line-height: 1;
    white-space: nowrap;
  }
  [data-theme="light"] .header-note{ background: rgba(17,24,39,.03); }
  .header-note__label{
    letter-spacing: .06em; text-transform: uppercase;
    font-weight: 900; color: var(--muted);
  }
  .header-note__mail{
    color: var(--text);
    text-decoration: none;
    font-weight: 850;
  }
  .header-note__mail:hover{ text-decoration: underline; }
  @media (max-width: 720px){ .header-note__label{ display:none; } }

 
  .header-inner{
    padding-left: 6px;   /* addiert sich zum container padding */
    padding-right: 6px;
  }

  .btn{
    display:inline-flex; align-items:center; justify-content:center;
    gap:8px; padding:5px 7px;
    border-radius:12px; border:1px solid transparent;
    text-decoration:none; font-weight:700;
    color:var(--text); background: transparent;
    cursor:pointer; user-select:none;
  }
  .btn:focus{outline:2px solid var(--focus); outline-offset:2px}
  .btn-primary{
    border-color: transparent;
    background: linear-gradient(135deg, var(--primary), var(--primary2));
    color: #0b0f19;
  }
  [data-theme="light"] .btn-primary{ color:#ffffff; }
  .btn-secondary{ background: rgba(255,255,255,.06); border-color: rgba(255,255,255,.02); }
  [data-theme="light"] .btn-secondary{ background: rgba(17,24,39,.04); border-color: rgba(17,24,39,.04); }
  .btn-ghost{ background: transparent; border-color: rgba(255,255,255,.10); }
  [data-theme="light"] .btn-ghost{ border-color: rgba(17,24,39,.12); }
  .btn:hover{transform: translateY(-1px)}
  .btn:active{transform:none}
  .sr-only{
    position:absolute; width:1px; height:1px; padding:0; margin:-1px;
    overflow:hidden; clip:rect(0,0,0,0); border:0;
  }

  /* --- Quiz --- */
  main{padding:28px 0 54px;}
  .hero{ padding: 10px 0 16px; }
  h1{margin:0 0 10px; font-size:38px; line-height:1.1}
  @media (max-width: 520px){ h1{font-size:32px} }
  .lead{margin:0; color:var(--muted); font-size:15px; line-height:1.6}

  .grid{
    display:grid;
    grid-template-columns: repeat(3, 1fr);
    gap: var(--gap);
    margin-top: 18px;
  }
  @media (max-width: 980px){ .grid{grid-template-columns: repeat(2, 1fr)} }
  @media (max-width: 640px){ .grid{grid-template-columns: 1fr} }

  .card{
    border:1px solid var(--border);
    border-radius: var(--radius);
    padding:16px;
    box-shadow: var(--shadow);
    transition: transform .12s ease, border-color .12s ease;
    background: rgba(255,255,255,.04);
  }
  [data-theme="light"] .card{ background: rgba(255,255,255,.92); }
  .card:hover{ transform: translateY(-2px); border-color: rgba(110,168,254,.35); }
  .card-title{font-weight:900; font-size:16px; margin:0 0 8px}
  .card-desc{color:var(--muted); margin:0 0 12px; line-height:1.55}

  /* Dropdown menu background fix */
  #servicesMenu.nav-menu{
    background: var(--card);
    backdrop-filter: none;
  }
  #servicesMenu{ color: var(--text); }
  #servicesMenu.nav-menu a:focus{
    outline: 2px solid var(--focus);
    outline-offset: 2px;
  }

  .level-card{ display:flex; flex-direction:column; gap:12px; }
  .level-meta{
    display:flex; justify-content:space-between; gap:10px; flex-wrap:wrap;
    color: var(--muted); font-weight: 750; font-size: 12px;
  }
  .pill{
    border:1px solid var(--border);
    background: rgba(255,255,255,.04);
    border-radius:999px;
    padding:5px 9px;
    font-weight:800;
    color: var(--muted);
    display:inline-flex;
    align-items:center;
    gap:6px;
  }
  [data-theme="light"] .pill{ background: rgba(17,24,39,.03); }
  .lock{ opacity:.9; font-weight:900; }
  @media (max-width: 640px){
    .pill{ padding: 4px 8px; font-size: 11px; }
    .pill-best{ display:none !important; }
  }
  .quiz-wrap{ display:none; margin-top: 18px; }
  .quiz-grid{ display:grid; grid-template-columns: 1fr; gap: var(--gap); }
  .quiz-card{ position:relative; overflow:hidden; }
  /* Antworten im Quiz größer/gewichtiger – ohne andere Buttons zu ändern */
  .quiz-card .option-btn{
    font-size: clamp(13px, 1.2vw, 16px);
    line-height: 1.25;
    padding: 12px 14px;
    min-height: 48px;           /* bessere Tap-Targets */
  }

  /* optional: etwas mehr Luft zwischen den Antworten */
  .quiz-card .options{
    gap: 12px;
  }
  @media (max-width: 640px){
    .quiz-card .option-btn{
      font-size: 14px;
      padding: 13px 14px;
      min-height: 52px;
    }
  }
  .row{ display:flex; align-items:center; justify-content:space-between; gap:12px; flex-wrap:wrap; }
  .stats{ display:flex; gap:10px; flex-wrap:wrap; align-items:center; }

  .badge{
    border:1px solid var(--border);
    border-radius:999px;
    padding:6px 10px;
    background: rgba(255,255,255,.03);
    color: var(--muted);
    font-weight: 850;
    font-size: 12px;
    text-transform: uppercase;
    letter-spacing: .06em;
  }
  [data-theme="light"] .badge{ background: rgba(17,24,39,.02); }
  /* semantische Tönung */
  .badge[data-diff="easy"]{
    border-color: rgba(34,197,94,.45);
    background: rgba(34,197,94,.12);
  }
  .badge[data-diff="medium"]{
    border-color: rgba(245,158,11,.45);
    background: rgba(245,158,11,.12);
  }
  .badge[data-diff="hard"]{
    border-color: rgba(168,85,247,.45);      /* violett */
    background: rgba(168,85,247,.12);
  }
  .progress{
    height: 12px;
    border-radius: 999px;
    border:1px solid var(--border);
    background: rgba(255,255,255,.03);
    overflow:hidden;
  }
  [data-theme="light"] .progress{ background: rgba(17,24,39,.02); }
  .progress > div{
    height:100%;
    width:0%;
    background: linear-gradient(135deg, var(--primary), var(--primary2));
  }

  .question{
    margin-top: 12px;
    font-weight: 900;
    font-size: 20px;
    line-height: 1.45;
  }

  .options{
    display:grid;
    grid-template-columns: 1fr;
    gap: 10px;
    margin-top: 12px;
  }
  .option-btn{
    width:100%;
    justify-content:flex-start;
    text-align:left;
    border-color: rgba(255,255,255,.10);
    background: rgba(255,255,255,.03);
    font-weight: 850;
    transition: opacity .22s ease, transform .22s ease;
  }
  [data-theme="light"] .option-btn{
    border-color: rgba(17,24,39,.12);
    background: rgba(17,24,39,.02);
  }
  .option-btn[disabled]{ cursor:not-allowed; transform:none; opacity:.75; }
  .option-btn.dim{ opacity:.45; }
  .option-btn.correct{
    border-color: rgba(34,197,94,.55);
    box-shadow: 0 0 0 3px rgba(34,197,94,.15);
  }
  .option-btn.wrong{
    border-color: rgba(239,68,68,.55);
    box-shadow: 0 0 0 3px rgba(239,68,68,.15);
  }
  .option-btn.fade-out{
    opacity:0;
    transform: translateY(6px) scale(.99);
  }

  .spellbar{
    display:flex; gap:10px; flex-wrap:wrap; align-items:center;
    margin-top: 12px;
  }
  .chip{
    padding:8px 10px;
    border-radius:999px;
    border:1px solid var(--border);
    background: rgba(255,255,255,.04);
    color: var(--muted);
    font-weight:850;
    cursor:pointer;
    user-select:none;
    display:inline-flex;
    align-items:center;
    gap:8px;
  }
  [data-theme="light"] .chip{ background: rgba(17,24,39,.03); }
  .chip[disabled]{ opacity:.5; cursor:not-allowed; }
  .chip strong{ color: var(--text); }

  .actions{ display:flex; gap:10px; flex-wrap:wrap; margin-top: 14px; }

  /* shake animation for correct option */
  @keyframes shake {
    0%{ transform: translateX(0) }
    15%{ transform: translateX(-6px) }
    30%{ transform: translateX(6px) }
    45%{ transform: translateX(-4px) }
    60%{ transform: translateX(4px) }
    75%{ transform: translateX(-2px) }
    100%{ transform: translateX(0) }
  }
  .shake{ animation: shake 700ms ease-in-out; }

  /* toast */
  .toast{
    position: fixed;
    right: 16px;
    bottom: 16px;
    max-width: min(420px, calc(100vw - 32px));
    z-index: 80;
    display:flex;
    flex-direction:column;
    gap:10px;
    pointer-events:none;
  }
  .toast .t{
    pointer-events:none;
    border:1px solid var(--border);
    border-radius: 14px;
    background: rgba(17, 26, 46, .92);
    backdrop-filter: blur(10px);
    color: var(--text);
    box-shadow: var(--shadow);
    padding: 12px 14px;
    font-weight: 850;
  }
  [data-theme="light"] .toast .t{ background: rgba(255,255,255,.96); }
  .toast .t small{
    display:block;
    margin-top:6px;
    color: var(--muted);
    font-weight: 750;
  }

  /* confetti (CSS-only overlay) */
  .confetti::before,
  .confetti::after{
    content:"";
    position:absolute;
    inset:-40px;
    background:
      radial-gradient(circle at 12% 18%, rgba(110,168,254,.9) 0 3px, transparent 4px),
      radial-gradient(circle at 25% 40%, rgba(139,212,255,.9) 0 3px, transparent 4px),
      radial-gradient(circle at 40% 22%, rgba(110,168,254,.9) 0 3px, transparent 4px),
      radial-gradient(circle at 62% 30%, rgba(139,212,255,.9) 0 3px, transparent 4px),
      radial-gradient(circle at 78% 18%, rgba(110,168,254,.9) 0 3px, transparent 4px),
      radial-gradient(circle at 88% 42%, rgba(139,212,255,.9) 0 3px, transparent 4px);
    opacity: 0;
    animation: confetti 900ms ease-out forwards;
    pointer-events:none;
  }
  @keyframes confetti{
    0%{ opacity: 0; transform: translateY(-10px) scale(1); }
    20%{ opacity: .85; }
    100%{ opacity: 0; transform: translateY(60px) scale(1.02); }
  }

  /* --- 3-2-1 / Verdict Overlay --- */
  .answer-overlay{
    position:fixed;
    inset:0;
    z-index:120;
    display:flex;
    align-items:center;
    justify-content:center;
    background: rgba(11, 15, 25, .72);
    backdrop-filter: blur(10px);
    opacity:0;
    pointer-events:none;
    transition: opacity .18s ease;
  }
  [data-theme="light"] .answer-overlay{ background: rgba(246,247,251,.72); }
  .answer-overlay.show{ opacity:1; pointer-events:auto; }
  .overlay-label{
    border:1px solid var(--border);
    border-radius: 24px;
    background: rgba(17, 26, 46, .78);
    box-shadow: var(--shadow);
    padding: 18px 22px;
    text-align:center;
    font-weight: 1000;
    letter-spacing: .08em;
    text-transform: uppercase;
    font-size: clamp(56px, 10vw, 120px);
    line-height: 1.0;
    color: var(--text);
  }
  [data-theme="light"] .overlay-label{ background: rgba(255,255,255,.90); }
  .overlay-label.ok{
    border-color: rgba(34,197,94,.50);
    box-shadow: 0 0 0 8px rgba(34,197,94,.10), var(--shadow);
  }
  .overlay-label.bad{
    border-color: rgba(239,68,68,.50);
    box-shadow: 0 0 0 8px rgba(239,68,68,.10), var(--shadow);
  }
  @keyframes pop {
    0%{ transform: scale(.92); opacity: .0; }
    50%{ transform: scale(1.05); opacity: 1; }
    100%{ transform: scale(1.00); opacity: 1; }
  }
  .overlay-label.pop{ animation: pop .48s ease; }

  .error-banner{ margin-top: 18px; }

  body.in-quiz .hero .lead{
    display:none;
  }
  body.in-quiz .hero h1{
    display:none;
  }
  .site-footer{
    margin-top: 32px;
    padding: 18px 0 26px;
    border-top: 1px solid var(--border);
    color: var(--muted);
    font-size: 12px;
    line-height: 1.6;
  }
  .site-footer a{ color: var(--text); text-decoration: none; }
  .site-footer a:hover{ text-decoration: underline; }

  .footer-title{
    font-weight: 900;
    letter-spacing: .06em;
    text-transform: uppercase;
    color: var(--muted);
    margin: 0 0 6px;
  }
  .footer-text{ margin: 0 0 8px; }
  .footer-text:last-child{ margin-bottom: 0; }

  </style>
</head>
<body>
  <a class="skip-link" href="#main">Zum Inhalt springen</a>

  <header class="site-header">
    <div class="container header-inner">
      <a class="brand" href="{{ landing_url }}" aria-label="Zur Landing Page">
        <span class="brand-mark" aria-hidden="true"></span>
        <span class="brand-text">data-tales.dev</span>
      </a>

      <div class="nav-dropdown" data-dropdown>
          <button class="btn btn-ghost nav-dropbtn"
                  type="button"
                  aria-haspopup="true"
                  aria-expanded="false"
                  aria-controls="servicesMenu">
            Dienste <span class="nav-caret" aria-hidden="true">▾</span>
          </button>

          <div id="servicesMenu" class="card nav-menu" role="menu" hidden>
            <a role="menuitem" href="https://flybi-demo.data-tales.dev/">Flybi Dashboard Demo</a>
            <a role="menuitem" href="https://wms-wfs-sources.data-tales.dev/">WMS/WFS Server Viewer</a>
            <a role="menuitem" href="https://tree-locator.data-tales.dev/">Tree Locator</a>
            <a role="menuitem" href="https://plz.data-tales.dev/">PLZ → Koordinaten</a>
            <a role="menuitem" href="https://paw-wiki.data-tales.dev/">Paw Wiki</a>
            <a role="menuitem" href="https://paw-quiz.data-tales.dev/">Paw Quiz</a>
            <a role="menuitem" href="https://wizard-quiz.data-tales.dev/">Wizard Quiz</a>
            <a role="menuitem" href="https://worm-attack-3000.data-tales.dev/">Wurm Attacke 3000</a>
          </div>
      </div>

      <div class="header-actions">
        <div class="header-note" aria-label="Feedback Kontakt">
          <span class="header-note__label">Änderung / Kritik:</span>
          <a class="header-note__mail" href="mailto:info@data-tales.dev">info@data-tales.dev</a>
        </div>

        <button class="btn btn-ghost" id="themeToggle" type="button" aria-label="Theme umschalten">
          <span aria-hidden="true" id="themeIcon">☾</span>
          <span class="sr-only">Theme umschalten</span>
        </button>
      </div>
    </div>
  </header>

  <main id="main">
    <section class="hero">
      <div class="container">
        <h1>{{ page_h1 }}</h1>
        <p class="lead">{{ page_subtitle }}</p>

        <div id="errorBanner" class="card error-banner" style="display:none;">
          <div class="card-title">Quiz nicht verfügbar</div>
          <div class="card-desc" id="errorText"></div>
        </div>

        <div id="levelWrap">
          <div class="grid" id="levelGrid"></div>
        </div>

        <div class="quiz-wrap" id="quizWrap">
          <div class="quiz-grid">
            <div class="card quiz-card" id="quizCard">
              <div class="row">
                <div class="stats">
                  <span class="pill">Band <strong id="uiLevel">1</strong></span>
                  <span class="pill">Score <strong id="uiScore">0</strong></span>
                  <span class="pill">Streak <strong id="uiStreak">0</strong></span>
                  <span class="pill pill-best">Best <strong id="uiBest">0</strong></span>
                </div>
                <div class="badge" id="uiDiff">easy</div>
              </div>

              <div style="margin-top:12px;">
                <div class="row" style="align-items:flex-end;">
                  <div style="color:var(--muted); font-weight:850;">Fortschritt: <span id="uiPos">1</span>/30</div>
                </div>
                <div class="progress" aria-label="Progress">
                  <div id="uiBar"></div>
                </div>
              </div>

              <div class="question" id="uiQuestion">...</div>
              <div class="options" id="uiOptions"></div>

              <div class="spellbar" aria-label="Zauber">
                <button class="chip" id="spellRemove" type="button">
                  Zauberstab <span aria-hidden="true">✦</span> <span>(</span><strong id="rwCount">3</strong><span>)</span>
                </button>
                <button class="chip" id="spellShake" type="button">
                  Wahrheitsflackern <span aria-hidden="true">〰</span> <span>(</span><strong id="scCount">2</strong><span>)</span>
                </button>
              </div>

              <div class="actions">
                <button class="btn btn-secondary" id="btnBack" type="button">Level wählen</button>
                <button class="btn btn-primary" id="btnNext" type="button" style="display:none;">Weiter</button>
              </div>
            </div>

            <div class="card" id="resultCard" style="display:none;">
              <div class="card-title">Run abgeschlossen</div>
              <p class="card-desc" id="resultText"></p>
              <div class="actions">
                <button class="btn btn-secondary" id="btnAgain" type="button">Nochmal (gleiches Level)</button>
                <button class="btn btn-primary" id="btnNextLevel" type="button">Nächstes Level</button>
                <button class="btn btn-ghost" id="btnResultBack" type="button">Zur Level-Auswahl</button>
              </div>
            </div>

          </div>
        </div>

      </div>
    </section>
  </main>

  <footer class="site-footer" role="contentinfo">
    <div class="container">
      <div class="footer-grid">
        <div class="footer-title">Hinweis</div>
        <p class="footer-text">
          Inoffizielles Fan-Projekt. Keine Verbindung zu Warner Bros. Discovery, Wizarding World Digital oder J.K. Rowling.
          Alle Marken- und Urheberrechte an genannten Begriffen/Elementen liegen bei den jeweiligen Rechteinhabern.
        </p>
        <p class="footer-text">
          Hinweise / Removal-Requests:
          <a href="mailto:info@data-tales.dev">info@data-tales.dev</a>
        </p>
      </div>
    </div>
  </footer>

  <div class="toast" id="toast"></div>

  <!-- 3-2-1 / Verdict overlay -->
  <div class="answer-overlay" id="answerOverlay" aria-hidden="true">
    <div class="overlay-label" id="overlayLabel">3</div>
  </div>



<script>

(function(){
  const dd = document.querySelector('[data-dropdown]');
  if(!dd) return;

  const btn = dd.querySelector('.nav-dropbtn');
  const menu = dd.querySelector('.nav-menu');

  function setOpen(isOpen){
    btn.setAttribute('aria-expanded', String(isOpen));
    if(isOpen){
      menu.hidden = false;
      dd.classList.add('open');
    }else{
      menu.hidden = true;
      dd.classList.remove('open');
    }
  }

  btn.addEventListener('click', (e) => {
    e.preventDefault();
    e.stopPropagation();
    const isOpen = btn.getAttribute('aria-expanded') === 'true';
    setOpen(!isOpen);
  });

  document.addEventListener('click', (e) => {
    if(!dd.contains(e.target)) setOpen(false);
  });

  document.addEventListener('keydown', (e) => {
    if(e.key === 'Escape') setOpen(false);
  });

  dd.addEventListener('focusout', () => {
    requestAnimationFrame(() => {
      if(!dd.contains(document.activeElement)) setOpen(false);
    });
  });

  setOpen(false);
})();

(() => {
  // --- Theme Toggle ---
  const themeKey = "theme";
  const root = document.documentElement;
  const themeToggle = document.getElementById("themeToggle");
  const themeIcon = document.getElementById("themeIcon");

  function setTheme(mode){
    if(mode === "light"){
      root.setAttribute("data-theme","light");
      themeIcon.textContent = "☀";
    }else{
      root.removeAttribute("data-theme");
      themeIcon.textContent = "☾";
    }
    localStorage.setItem(themeKey, mode);
  }
  const saved = localStorage.getItem(themeKey) || "dark";
  setTheme(saved);

  themeToggle.addEventListener("click", () => {
    const cur = localStorage.getItem(themeKey) || "dark";
    setTheme(cur === "light" ? "dark" : "light");
  });

  // --- UI refs ---
  const errorBanner = document.getElementById("errorBanner");
  const errorText = document.getElementById("errorText");
  const levelWrap = document.getElementById("levelWrap");
  const levelGrid = document.getElementById("levelGrid");
  const quizWrap = document.getElementById("quizWrap");
  const quizCard = document.getElementById("quizCard");
  const resultCard = document.getElementById("resultCard");

  const uiLevel = document.getElementById("uiLevel");
  const uiScore = document.getElementById("uiScore");
  const uiStreak = document.getElementById("uiStreak");
  const uiBest = document.getElementById("uiBest");
  const uiMul = document.getElementById("uiMul");
  const uiDiff = document.getElementById("uiDiff");
  const uiPos = document.getElementById("uiPos");
  const uiBar = document.getElementById("uiBar");
  const uiQuestion = document.getElementById("uiQuestion");
  const uiOptions = document.getElementById("uiOptions");

  const spellRemove = document.getElementById("spellRemove");
  const spellShake = document.getElementById("spellShake");
  const rwCount = document.getElementById("rwCount");
  const scCount = document.getElementById("scCount");

  const btnNext = document.getElementById("btnNext");
  const btnBack = document.getElementById("btnBack");
  const btnAgain = document.getElementById("btnAgain");
  const btnNextLevel = document.getElementById("btnNextLevel");
  const btnResultBack = document.getElementById("btnResultBack");
  const resultText = document.getElementById("resultText");
  const toast = document.getElementById("toast");

  const answerOverlay = document.getElementById("answerOverlay");
  const overlayLabel = document.getElementById("overlayLabel");

  // --- constants (JS side) ---
  const CHOICE_RE = /^opt-[0-2]$/;

  // --- local progress / stats (unlocked levels etc.) ---
  const PROG_KEY = "hpQuizProgress.v1";

  // --- NEW: Persist in-progress runs across page leave / back-to-levels ---
  const RUNS_KEY = "hpQuizRuns.v1";             // map { "<level>": { run: "<token>", ts: <ms> } }
  const LAST_RUN_LEVEL_KEY = "hpQuizLastRunLevel.v1";
  const UI_STATE_KEY = "hpQuizUiState.v1";      // "quiz" | "levels"

  function loadRuns(){
    try{
      const obj = JSON.parse(localStorage.getItem(RUNS_KEY) || "{}");
      const runs = (obj && typeof obj === "object" && obj.runs && typeof obj.runs === "object") ? obj.runs : {};
      return runs;
    }catch(_e){
      return {};
    }
  }
  function saveRuns(runs){
    localStorage.setItem(RUNS_KEY, JSON.stringify({runs}));
  }
  function getRun(level){
    const runs = loadRuns();
    const x = runs[String(level)];
    return x && typeof x.run === "string" ? x.run : null;
  }
  function setRun(level, runToken){
    const runs = loadRuns();
    runs[String(level)] = { run: runToken, ts: Date.now() };
    saveRuns(runs);
    localStorage.setItem(LAST_RUN_LEVEL_KEY, String(level));
  }
  function clearRun(level){
    const runs = loadRuns();
    delete runs[String(level)];
    saveRuns(runs);
  }
  function loadUIState(){
    return localStorage.getItem(UI_STATE_KEY) || "levels";
  }
  function saveUIState(s){
    localStorage.setItem(UI_STATE_KEY, s);
  }

  function loadProg(){
    try{
      const p = JSON.parse(localStorage.getItem(PROG_KEY) || "{}");
      return {
        unlockedMax: Math.max(1, Number(p.unlockedMax || 1)),
        stats: p.stats && typeof p.stats === "object" ? p.stats : {}
      };
    }catch(e){
      return { unlockedMax: 1, stats: {} };
    }
  }
  function saveProg(p){
    localStorage.setItem(PROG_KEY, JSON.stringify(p));
  }

  function getStat(level){
    const p = loadProg();
    const s = p.stats[String(level)] || {};
    return {
      highscore: Number(s.highscore || 0),
      bestStreak: Number(s.bestStreak || 0),
      bestAccuracy: Number(s.bestAccuracy || 0)
    };
  }

  function setStat(level, patch){
    const p = loadProg();
    const k = String(level);
    p.stats[k] = Object.assign({}, p.stats[k] || {}, patch);
    saveProg(p);
  }

  function toastMsg(title, detail=""){
    const el = document.createElement("div");
    el.className = "t";
    el.innerHTML = `${escapeHtml(title)}${detail ? `<small>${escapeHtml(detail)}</small>` : ""}`;
    toast.appendChild(el);
    setTimeout(() => { el.remove(); }, 2600);
  }

  function escapeHtml(s){
    return String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  }

  function sleep(ms){ return new Promise(r => setTimeout(r, ms)); }

  function overlaySet(text, variant){
    overlayLabel.textContent = String(text);
    overlayLabel.classList.remove("ok","bad","pop");
    if(variant === "ok") overlayLabel.classList.add("ok");
    if(variant === "bad") overlayLabel.classList.add("bad");
    void overlayLabel.offsetWidth;
    overlayLabel.classList.add("pop");
  }

  function nextFrame(){
    return new Promise(resolve => requestAnimationFrame(() => resolve()));
  }
  async function playCountdownAndVerdict(isCorrect, onStart){
    answerOverlay.classList.add("show");
    overlaySet("3", "");

    // wichtig: einen Frame warten, damit das Overlay wirklich gezeichnet ist,
    // erst dann UI (Haken/Kreuz) setzen
    await nextFrame();
    if (typeof onStart === "function") onStart();

    await sleep(650);
    overlaySet("2", "");
    await sleep(650);
    overlaySet("1", "");
    await sleep(650);

    overlaySet(isCorrect ? "RICHTIG" : "FALSCH", isCorrect ? "ok" : "bad");
    await sleep(900);

    answerOverlay.classList.remove("show");
  }

  function fadeOutAndHideWrong(correctId){
    const buttons = Array.from(uiOptions.querySelectorAll("button.option-btn"));
    for(const b of buttons){
      const id = b.dataset.id;
      if(id !== correctId){
        b.classList.add("fade-out");
        setTimeout(() => { b.style.display = "none"; }, 240);
      }else{
        b.style.display = "inline-flex";
      }
    }
  }

  // --- Game state (client) ---
  let levels = [];
  let currentLevel = 1;

  let runToken = null;
  let qidToken = null;
  let locked = false;
  let pendingNext = null;
  let lastCorrectId = null;
  let removedSet = new Set();

  function multiplierFromStreak(streak){
    if(streak >= 8) return 2.0;
    if(streak >= 5) return 1.5;
    if(streak >= 3) return 1.2;
    return 1.0;
  }

  function showError(msg){
    errorBanner.style.display = "block";
    errorText.textContent = msg;
  }

  async function api(method, url, body){
    const init = { method, headers: {"Content-Type":"application/json"} };
    if(body) init.body = JSON.stringify(body);
    const r = await fetch(url, init);
    const j = await r.json().catch(() => ({ok:false, error:"Antwort ist kein JSON."}));
    if(!r.ok || !j.ok){
      const err = j && j.error ? j.error : `HTTP ${r.status}`;
      throw new Error(err);
    }
    return j;
  }

  function resetQuizUI(){
    locked = false;
    pendingNext = null;
    lastCorrectId = null;
    removedSet = new Set();
    uiOptions.innerHTML = "";
    btnNext.style.display = "none";
    quizCard.classList.remove("confetti");
  }

  function showLevels(){
    document.body.classList.remove("in-quiz");
    levelWrap.style.display = "block";
    quizWrap.style.display = "none";
    resultCard.style.display = "none";
    saveUIState("levels");
  }

  function showQuiz(){
    document.body.classList.add("in-quiz");
    levelWrap.style.display = "none";
    quizWrap.style.display = "block";
    resultCard.style.display = "none";
    saveUIState("quiz");
  }

  function showResult(){
    resultCard.style.display = "block";
    saveUIState("levels"); // Ergebnis ist eher "Meta", kein laufender Screen
  }

  function updateHUD(state){
    uiLevel.textContent = state.level;
    uiScore.textContent = state.score;
    uiStreak.textContent = state.streak;
    uiBest.textContent = state.best_streak;
    rwCount.textContent = state.spells.remove_wrong;
    scCount.textContent = state.spells.shake_correct;

    const mul = multiplierFromStreak(state.streak);
    if (uiMul) uiMul.textContent = `x${mul.toFixed(1)}`;

    spellRemove.disabled = state.spells.remove_wrong <= 0 || locked;
    spellShake.disabled = state.spells.shake_correct <= 0 || locked;

    uiPos.textContent = Math.min(state.pos + 1, 30);
    const pct = Math.max(0, Math.min(100, (state.pos / 30) * 100));
    uiBar.style.width = `${pct}%`;
  }

  function renderQuestion(q){
    resetQuizUI();
    qidToken = q.qid;
    uiDiff.textContent = q.difficulty;
    uiDiff.dataset.diff = q.difficulty; // setzt data-diff="hard"

    uiQuestion.textContent = q.text;

    uiOptions.innerHTML = "";
    for(const opt of q.options){
      const b = document.createElement("button");
      b.className = "btn option-btn";
      b.type = "button";
      b.dataset.id = opt.id;
      b.textContent = opt.text;
      b.addEventListener("click", () => onChoose(opt.id));
      uiOptions.appendChild(b);
    }
  }

  function setOptionState({correctId, chosenId}){
    const buttons = Array.from(uiOptions.querySelectorAll("button.option-btn"));
    for(const b of buttons){
      b.disabled = true;
      const id = b.dataset.id;
      const base = b.textContent;
      if(id === correctId){
        b.classList.add("correct");
        b.classList.remove("wrong", "dim");
        b.textContent = `${base} ✓`;
      }else if(id === chosenId){
        b.classList.add("wrong");
        b.classList.remove("correct", "dim");
        b.textContent = `${base} ✕`;
      }else{
        b.classList.add("dim");
        b.classList.remove("correct", "wrong");
      }
    }
  }

  function disableOption(id){
    const b = uiOptions.querySelector(`button.option-btn[data-id="${CSS.escape(id)}"]`);
    if(b){
      b.disabled = true;
      b.classList.add("dim");
      b.style.display = "none";
    }
  }

  function shakeOption(id){
    const b = uiOptions.querySelector(`button.option-btn[data-id="${CSS.escape(id)}"]`);
    if(!b) return;
    b.classList.remove("shake");
    void b.offsetWidth;
    b.classList.add("shake");
    setTimeout(() => b.classList.remove("shake"), 820);
  }

  function persistCurrentRun(){
    if(runToken && currentLevel){
      setRun(currentLevel, runToken);
    }
  }

  // NEW: Resume existing run for a level (server validates + returns current question)
  async function resumeLevel(level){
    const saved = getRun(level);
    if(!saved){
      toastMsg("Kein gespeicherter Run", "Starte das Level neu.");
      return;
    }
    showQuiz();
    try{
      const res = await api("POST", "/api/run/resume", {run: saved});
      runToken = res.updated_run;
      currentLevel = res.state.level;
      setRun(currentLevel, runToken);

      updateHUD(res.state);

      if(res.done){
        finishRun(res.summary, res.state);
        return;
      }

      renderQuestion(res.question);
      toastMsg(`Fortgesetzt: Band ${currentLevel}`, `Frage ${res.state.pos + 1}/30`);
    }catch(e){
      clearRun(level);
      renderLevels();
      showLevels();
      toastMsg("Fortsetzen nicht möglich", e.message || "Run ungültig/abgelaufen. Bitte neu starten.");
    }
  }

  // NEW: Force new run (clears saved run for that level)
  async function startLevelNew(level){
    clearRun(level);
    currentLevel = level;
    showQuiz();
    try{
      const res = await api("POST", "/api/run/start", {level});
      runToken = res.run;
      setRun(level, runToken);

      updateHUD(res.state);
      renderQuestion(res.question);
      toastMsg(`Band ${level} gestartet`, "Fortschritt wird automatisch gespeichert.");
    }catch(e){
      showError(e.message || "Start fehlgeschlagen.");
      showLevels();
    }
  }

  function renderLevels(){
    const p = loadProg();
    levelGrid.innerHTML = "";

    for(const lv of levels){
      const activeRun = getRun(lv.level);
      // Wenn ein Run existiert, behandeln wir das Level als "zugänglich" (auch wenn unlockedMax lokal kaputt ist)
      const isLocked = !activeRun && (lv.level > p.unlockedMax);

      const st = getStat(lv.level);
      const card = document.createElement("div");
      card.className = "card level-card";

      const title = document.createElement("div");
      title.className = "card-title";
      title.textContent = `Band ${lv.level}`;

      const desc = document.createElement("p");
      desc.className = "card-desc";
      desc.textContent = lv.title;

      const meta = document.createElement("div");
      meta.className = "level-meta";

      const extra = activeRun ? `<span class="pill">Run gespeichert</span>` : ``;
      meta.innerHTML = `
        <span class="pill">Highscore <strong>${st.highscore}</strong></span>
        <span class="pill">Best-Streak <strong>${st.bestStreak}</strong></span>
        <span class="pill">Best-Acc <strong>${Math.round(st.bestAccuracy*100)}%</strong></span>
        ${extra}
      `;

      const actions = document.createElement("div");
      actions.style.display = "flex";
      actions.style.gap = "10px";
      actions.style.flexWrap = "wrap";

      const primary = document.createElement("button");
      primary.className = "btn btn-primary";
      primary.type = "button";

      if(isLocked){
        primary.disabled = true;
        primary.innerHTML = `<span class="lock">🔒 Gesperrt</span>`;
      }else{
        if(activeRun){
          primary.textContent = "Fortsetzen";
          primary.addEventListener("click", () => resumeLevel(lv.level));
        }else{
          primary.textContent = "Starten";
          primary.addEventListener("click", () => startLevelNew(lv.level));
        }
      }

      actions.appendChild(primary);

      if(activeRun && !isLocked){
        const restart = document.createElement("button");
        restart.className = "btn btn-secondary";
        restart.type = "button";
        restart.textContent = "Neu starten";
        restart.addEventListener("click", () => startLevelNew(lv.level));
        actions.appendChild(restart);
      }

      card.appendChild(title);
      card.appendChild(desc);
      card.appendChild(meta);
      card.appendChild(actions);
      levelGrid.appendChild(card);
    }
  }

  // NEW FLOW:
  // 1) answer click -> lock
  // 2) show big 3-2-1 + Richtig/Falsch overlay animation
  // 3) hide the two wrong answers
  // 4) keep correct answer visible for 4 seconds
  // 5) auto-advance (or show result)
  async function onChoose(choiceId){
    if(locked) return;
    if(!CHOICE_RE.test(choiceId)) return;

    locked = true;
    spellRemove.disabled = true;
    spellShake.disabled = true;
    btnNext.style.display = "none";

    try{
      const res = await api("POST", "/api/run/answer", {run: runToken, qid: qidToken, choice_id: choiceId});
      runToken = res.updated_run;
      setRun(currentLevel, runToken); // persist updated run immediately

      lastCorrectId = res.correct_id;

      await playCountdownAndVerdict(!!res.correct, () => {
        setOptionState({correctId: res.correct_id, chosenId: choiceId});
        updateHUD(res.state);
      });
      fadeOutAndHideWrong(res.correct_id);

      if(res.correct && (res.state.streak === 5 || res.state.streak === 10 || res.state.streak === 15 || res.state.streak === 20 || res.state.streak === 25)){
        quizCard.classList.add("confetti");
        setTimeout(() => quizCard.classList.remove("confetti"), 950);
      }

      if(res.done){
        setTimeout(() => {
          finishRun(res.summary, res.state);
        }, 4000);
        return;
      }

      pendingNext = res.next_question;

      setTimeout(() => {
        renderQuestion(pendingNext);
        locked = false;
        spellRemove.disabled = false;
        spellShake.disabled = false;
      }, 4000);

    }catch(e){
      locked = false;
      toastMsg("Fehler", e.message || "Antwort konnte nicht verarbeitet werden.");
      spellRemove.disabled = false;
      spellShake.disabled = false;
    }
  }

  function finishRun(summary, state){
    // persist stats + unlock (>= 70% accuracy)
    const acc = Number(summary.accuracy || 0);
    const sc = Number(summary.score || 0);
    const best = Number(summary.best_streak || 0);
    const st = getStat(state.level);

    const newHigh = Math.max(st.highscore, sc);
    const newBest = Math.max(st.bestStreak, best);
    const newAcc = Math.max(st.bestAccuracy, acc);
    setStat(state.level, {highscore: newHigh, bestStreak: newBest, bestAccuracy: newAcc});

    const p = loadProg();
    let unlockedNow = false;
    if(acc >= 0.70 && p.unlockedMax < Math.min(7, state.level + 1)){
      p.unlockedMax = state.level + 1;
      saveProg(p);
      unlockedNow = true;
    }

    // IMPORTANT: run is done -> remove persisted in-progress run
    clearRun(state.level);

    const secs = Number(summary.duration_s || 0);
    const mm = Math.floor(secs / 60);
    const ss = secs % 60;

    resultText.innerHTML = `
      <strong>Band ${state.level}</strong><br/>
      Score: <strong>${sc}</strong><br/>
      Trefferquote: <strong>${Math.round(acc*100)}%</strong><br/>
      Best-Streak: <strong>${best}</strong><br/>
      Zeit: <strong>${mm}:${String(ss).padStart(2,"0")}</strong>
    `;

    btnNext.style.display = "none";
    spellRemove.disabled = true;
    spellShake.disabled = true;

    btnNextLevel.style.display = (state.level < 7) ? "inline-flex" : "none";
    btnNextLevel.disabled = !(loadProg().unlockedMax >= state.level + 1);

    showResult();
    renderLevels();

    if(unlockedNow){
      toastMsg("Level freigeschaltet!", `Band ${state.level + 1} ist jetzt offen.`);
    }else{
      toastMsg("Run beendet", acc >= 0.70 ? "Stark gespielt." : "Für das nächste Band: mind. 70% Trefferquote.");
    }
  }

  btnNext.addEventListener("click", () => {
    // compatibility (auto-advance mode uses no manual next)
    if(!pendingNext) return;
    renderQuestion(pendingNext);
    locked = false;
    btnNext.style.display = "none";
    spellRemove.disabled = false;
    spellShake.disabled = false;
  });

  // CHANGED: Back-to-levels must NOT drop run; it should persist.
  btnBack.addEventListener("click", () => {
    persistCurrentRun();
    renderLevels();
    showLevels();
    toastMsg("Fortschritt gespeichert", "Du kannst jederzeit fortsetzen.");
  });

  // Nochmal: always start new run
  btnAgain.addEventListener("click", () => startLevelNew(currentLevel));

  btnResultBack.addEventListener("click", () => {
    renderLevels();
    showLevels();
  });

  btnNextLevel.addEventListener("click", () => {
    const next = Math.min(7, currentLevel + 1);
    const p = loadProg();
    if(next <= p.unlockedMax){
      startLevelNew(next);
    }else{
      toastMsg("Gesperrt", "Dieses Level ist noch nicht freigeschaltet.");
    }
  });

  spellRemove.addEventListener("click", async () => {
    if(locked) return;
    try{
      const res = await api("POST", "/api/run/spell/remove-wrong", {run: runToken, qid: qidToken});
      runToken = res.updated_run;
      setRun(currentLevel, runToken);

      updateHUD(res.state);
      if(res.remove_id && !removedSet.has(res.remove_id)){
        removedSet.add(res.remove_id);
        disableOption(res.remove_id);
      }
      toastMsg("Zauberstab", "Eine falsche Antwort verschwindet.");
    }catch(e){
      toastMsg("Zauber fehlgeschlagen", e.message || "Nicht möglich.");
    }
  });

  spellShake.addEventListener("click", async () => {
    if(locked) return;
    try{
      const res = await api("POST", "/api/run/spell/shake-correct", {run: runToken, qid: qidToken});
      runToken = res.updated_run;
      setRun(currentLevel, runToken);

      updateHUD(res.state);
      if(res.correct_id){
        shakeOption(res.correct_id);
      }
      toastMsg("Wahrheitsflackern", "Die richtige Antwort zuckt kurz.");
    }catch(e){
      toastMsg("Zauber fehlgeschlagen", e.message || "Nicht möglich.");
    }
  });

  // Persist run on leave / background (mobile-friendly)
  window.addEventListener("beforeunload", () => {
    try{ persistCurrentRun(); }catch(_e){}
  });
  document.addEventListener("visibilitychange", () => {
    if(document.visibilityState === "hidden"){
      try{ persistCurrentRun(); }catch(_e){}
    }
  });

  // --- init ---
  (async () => {
    try{
      const res = await api("GET", "/api/levels");
      levels = res.levels || [];
      if(!levels.length){
        throw new Error("Keine Levels verfügbar.");
      }
      renderLevels();

      // Default: show levels first
      showLevels();

      // If user was previously in quiz view, auto-resume last run
      const uiState = loadUIState();
      const lastLv = Number(localStorage.getItem(LAST_RUN_LEVEL_KEY) || "0");
      if(uiState === "quiz" && lastLv >= 1 && lastLv <= 7 && getRun(lastLv)){
        // auto resume
        await resumeLevel(lastLv);
      }else if(lastLv >= 1 && lastLv <= 7 && getRun(lastLv)){
        // not auto-resume, but hint
        toastMsg("Run gefunden", `Band ${lastLv} kann fortgesetzt werden.`);
      }

    }catch(e){
      showError(e.message || "Quizdaten konnten nicht geladen werden.");
      showLevels();
    }

    try{
      const h = await fetch("/api/health");
      const j = await h.json();
      if(!j.ok){
        showError(j.error || "Quiz nicht verfügbar.");
      }
    }catch(_e){
      // ignore
    }
  })();

})();
</script>
</body>
</html>
"""
    return render_template_string(
        html,
        page_title=SERVICE_META["page_title"],
        page_h1=SERVICE_META["page_h1"],
        page_subtitle=SERVICE_META["page_subtitle"],
        landing_url=LANDING_URL,
        cookbook_url=COOKBOOK_URL,
        plz_url=PLZ_URL,
        paw_quiz_url=PAW_QUIZ_URL,
    )


@app.get("/api/health")
def api_health():
    if QUIZ_ERROR:
        return jsonify({"ok": False, "error": QUIZ_ERROR}), 500
    return jsonify({"ok": True})


@app.get("/api/levels")
def api_levels():
    if QUIZ_ERROR:
        return jsonify({"ok": False, "error": QUIZ_ERROR}), 500
    levels = [{"level": lv["level"], "title": lv["title"], "questions": QUESTIONS_PER_LEVEL} for lv in QUIZ_LEVELS]
    return jsonify({"ok": True, "levels": levels})


# NEW: Resume endpoint to continue saved runs across page leave / back-to-levels
@app.post("/api/run/resume")
def api_run_resume():
    if QUIZ_ERROR:
        return _json_error(QUIZ_ERROR, 500)

    try:
        body = request.get_json(force=True, silent=False) or {}
    except Exception:
        return _json_error("Ungültiger Request Body (JSON erwartet).", 400)

    run_token = body.get("run")
    if not isinstance(run_token, str):
        return _json_error("run ist erforderlich.", 400)

    try:
        runp = _token_loads(SERIALIZER, run_token, "run", max_age_s=RUN_TOKEN_MAX_AGE_S)

        needed = ("rid", "lvl", "order", "pos", "score", "streak", "best", "spells", "correct_n", "t0", "cur")
        for k in needed:
            if k not in runp:
                raise QuizDataError("Run-Token ist unvollständig. Bitte starte das Level neu.")

        if not isinstance(runp["order"], list) or len(runp["order"]) != QUESTIONS_PER_LEVEL:
            raise QuizDataError("Run-Token ist ungültig (order).")
        if runp["pos"] < 0 or runp["pos"] > QUESTIONS_PER_LEVEL:
            raise QuizDataError("Run-Token ist ungültig (pos).")

        # Re-issue token to refresh timestamp (extends usability)
        updated_run = _update_run_token(runp)
        state = _state_from_run(runp)

        done = int(runp["pos"]) >= QUESTIONS_PER_LEVEL
        if done:
            return jsonify(
                {
                    "ok": True,
                    "done": True,
                    "updated_run": updated_run,
                    "state": state,
                    "summary": _summary_from_run(runp),
                }
            )

        q = _make_question_payload(runp)
        return jsonify(
            {
                "ok": True,
                "done": False,
                "updated_run": updated_run,
                "state": state,
                "question": q,
            }
        )

    except QuizDataError as e:
        return _json_error(str(e), 400)
    except SignatureExpired:
        return _json_error("Token ist abgelaufen. Bitte starte das Level neu.", 400)
    except BadSignature:
        return _json_error("Token ist ungültig. Bitte starte das Level neu.", 400)
    except Exception:
        return _json_error("Unerwarteter Fehler beim Fortsetzen des Runs.", 500)


@app.post("/api/run/start")
def api_run_start():
    if QUIZ_ERROR:
        return _json_error(QUIZ_ERROR, 500)

    try:
        body = request.get_json(force=True, silent=False) or {}
        level = _validate_level(body.get("level"))
    except QuizDataError as e:
        return _json_error(str(e), 400)
    except Exception:
        return _json_error("Ungültiger Request Body (JSON erwartet).", 400)

    rid = uuid.uuid4().hex
    order = list(range(QUESTIONS_PER_LEVEL))
    random.shuffle(order)

    runp = {
        "rid": rid,
        "lvl": level,
        "order": order,
        "pos": 0,
        "score": 0,
        "streak": 0,
        "best": 0,
        "correct_n": 0,
        "spells": {"rw": 3, "sc": 2},
        "cur": {"removed": [], "shaken": False},
        "t0": int(time.time()),
    }

    run_token = _update_run_token(runp)
    question = _make_question_payload(runp)

    return jsonify({"ok": True, "run": run_token, "state": _state_from_run(runp), "question": question})


@app.post("/api/run/answer")
def api_run_answer():
    if QUIZ_ERROR:
        return _json_error(QUIZ_ERROR, 500)

    try:
        body = request.get_json(force=True, silent=False) or {}
    except Exception:
        return _json_error("Ungültiger Request Body (JSON erwartet).", 400)

    run_token = body.get("run")
    qid = body.get("qid")
    choice_id = body.get("choice_id")

    if not isinstance(run_token, str) or not isinstance(qid, str) or not isinstance(choice_id, str):
        return _json_error("run, qid und choice_id sind erforderlich.", 400)
    if not CHOICE_RE.match(choice_id):
        return _json_error("choice_id ist ungültig.", 400)

    try:
        runp, qp = _validate_run_and_qid(run_token, qid)
        correct_id = _compute_correct_id(qp)
        correct = choice_id == correct_id

        if correct:
            runp["correct_n"] += 1
            runp["streak"] += 1
            runp["best"] = max(runp["best"], runp["streak"])

            streak = runp["streak"]
            mul = 1.0
            if streak >= 8:
                mul = 2.0
            elif streak >= 5:
                mul = 1.5
            elif streak >= 3:
                mul = 1.2
            runp["score"] += int(100 * mul)

            if streak > 0 and streak % 5 == 0:
                runp["spells"]["rw"] = min(5, int(runp["spells"].get("rw", 0)) + 1)
            if streak > 0 and streak % 8 == 0:
                runp["spells"]["sc"] = min(4, int(runp["spells"].get("sc", 0)) + 1)
        else:
            runp["streak"] = 0

        runp["pos"] += 1
        runp["cur"] = {"removed": [], "shaken": False}

        done = runp["pos"] >= QUESTIONS_PER_LEVEL
        updated_run = _update_run_token(runp)
        state = _state_from_run(runp)

        if done:
            return jsonify(
                {
                    "ok": True,
                    "correct": correct,
                    "correct_id": correct_id,
                    "updated_run": updated_run,
                    "state": state,
                    "done": True,
                    "summary": _summary_from_run(runp),
                }
            )

        next_q = _make_question_payload(runp)
        return jsonify(
            {
                "ok": True,
                "correct": correct,
                "correct_id": correct_id,
                "updated_run": updated_run,
                "state": state,
                "done": False,
                "next_question": next_q,
            }
        )

    except QuizDataError as e:
        return _json_error(str(e), 400)
    except SignatureExpired:
        return _json_error("Token ist abgelaufen. Bitte starte das Level neu.", 400)
    except BadSignature:
        return _json_error("Token ist ungültig. Bitte starte das Level neu.", 400)
    except Exception:
        return _json_error("Unerwarteter Fehler beim Verarbeiten der Antwort.", 500)


@app.post("/api/run/spell/remove-wrong")
def api_spell_remove_wrong():
    if QUIZ_ERROR:
        return _json_error(QUIZ_ERROR, 500)

    try:
        body = request.get_json(force=True, silent=False) or {}
    except Exception:
        return _json_error("Ungültiger Request Body (JSON erwartet).", 400)

    run_token = body.get("run")
    qid = body.get("qid")
    if not isinstance(run_token, str) or not isinstance(qid, str):
        return _json_error("run und qid sind erforderlich.", 400)

    try:
        runp, qp = _validate_run_and_qid(run_token, qid)
        spells = runp.get("spells") or {}
        rw = int(spells.get("rw", 0))
        if rw <= 0:
            raise QuizDataError("Keine Zauberstab-Ladungen mehr verfügbar.")

        correct_id = _compute_correct_id(qp)
        all_opts = ["opt-0", "opt-1", "opt-2"]
        wrong_opts = [o for o in all_opts if o != correct_id]

        cur = runp.get("cur") or {}
        removed = cur.get("removed") or []
        if not isinstance(removed, list):
            removed = []

        candidates = [o for o in wrong_opts if o not in removed]
        if not candidates:
            raise QuizDataError("Es gibt keine weitere falsche Antwort zum Entfernen.")

        remove_id = random.choice(candidates)
        removed.append(remove_id)

        runp["spells"]["rw"] = rw - 1
        runp["cur"] = {"removed": removed, "shaken": bool(cur.get("shaken", False))}
        updated_run = _update_run_token(runp)

        return jsonify({"ok": True, "remove_id": remove_id, "updated_run": updated_run, "state": _state_from_run(runp)})

    except QuizDataError as e:
        return _json_error(str(e), 400)
    except SignatureExpired:
        return _json_error("Token ist abgelaufen. Bitte starte das Level neu.", 400)
    except BadSignature:
        return _json_error("Token ist ungültig. Bitte starte das Level neu.", 400)
    except Exception:
        return _json_error("Unerwarteter Fehler beim Ausführen des Zaubers.", 500)


@app.post("/api/run/spell/shake-correct")
def api_spell_shake_correct():
    if QUIZ_ERROR:
        return _json_error(QUIZ_ERROR, 500)

    try:
        body = request.get_json(force=True, silent=False) or {}
    except Exception:
        return _json_error("Ungültiger Request Body (JSON erwartet).", 400)

    run_token = body.get("run")
    qid = body.get("qid")
    if not isinstance(run_token, str) or not isinstance(qid, str):
        return _json_error("run und qid sind erforderlich.", 400)

    try:
        runp, qp = _validate_run_and_qid(run_token, qid)
        spells = runp.get("spells") or {}
        sc = int(spells.get("sc", 0))
        if sc <= 0:
            raise QuizDataError("Keine Wahrheitsflackern-Ladungen mehr verfügbar.")

        cur = runp.get("cur") or {}
        if bool(cur.get("shaken", False)):
            raise QuizDataError("Wahrheitsflackern wurde für diese Frage bereits genutzt.")

        correct_id = _compute_correct_id(qp)
        runp["spells"]["sc"] = sc - 1
        runp["cur"] = {"removed": list(cur.get("removed") or []), "shaken": True}
        updated_run = _update_run_token(runp)

        return jsonify({"ok": True, "correct_id": correct_id, "updated_run": updated_run, "state": _state_from_run(runp)})

    except QuizDataError as e:
        return _json_error(str(e), 400)
    except SignatureExpired:
        return _json_error("Token ist abgelaufen. Bitte starte das Level neu.", 400)
    except BadSignature:
        return _json_error("Token ist ungültig. Bitte starte das Level neu.", 400)
    except Exception:
        return _json_error("Unerwarteter Fehler beim Ausführen des Zaubers.", 500)


if __name__ == "__main__":
    port = int(os.getenv("PORT", "8080"))
    app.run(host="0.0.0.0", port=port, debug=False)

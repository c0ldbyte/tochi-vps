"""Предобработка текста для TTS: английские термины -> русское произношение, числа словами, ссылки."""
import re
from num2words import num2words

TERMS = {
    "pull request": "пул реквест", "pr": "пи эр", "ci": "си ай", "cd": "си-ди", "deploy": "деплой", "staging": "стейджинг",
    "linear": "лайнир", "api": "эй-пи-ай", "bot": "бот", "tts": "ти-ти-эс", "cpu": "си-пи-ю", "gpu": "джи-пи-ю",
    "commit": "коммит", "push": "пуш", "merge": "мёрдж", "main": "мейн", "review": "ревью", "master": "мастер",
    "telegram": "телеграм", "silero": "силеро", "piper": "пайпер", "docker": "докер", "json": "джейсон",
    "ok": "окей", "url": "юэрэл", "sql": "эс-кью-эл", "vps": "ви-пи-эс", "ssh": "эс-эс-эйч", "github": "гитхаб",
    "gitlab": "гитлаб", "claude": "клод", "codex": "кодекс", "t3": "ти-три", "linear-cli": "лайнир-эс-эл-ай",
}
UNITS = {"мс": "миллисекунд", "кб": "килобайт", "мб": "мегабайт", "гб": "гигабайт"}


def num(match):
    text = match.group().replace(",", ".")
    return num2words(float(text) if "." in text else int(text), lang="ru")


def clock(match):  # 18:00 -> восемнадцать ноль-ноль
    h, m = int(match.group(1)), int(match.group(2))
    return num2words(h, lang="ru") + (" ноль-ноль" if m == 0 else " " + ("ноль " if m < 10 else "") + num2words(m, lang="ru"))


def normalize(text):
    text = re.sub(r"https?://\S+", " ссылка ", text)
    text = re.sub(r"\b([01]?\d|2[0-3]):([0-5]\d)\b", clock, text)
    for term in sorted(TERMS, key=len, reverse=True):
        text = re.sub(rf"(?<![\w-]){re.escape(term)}(?![\w-])", TERMS[term], text, flags=re.I)
    text = re.sub(r"\d+(?:[.,]\d+)?", num, text)
    text = re.sub(r"[*_`#>|\[\]{}<>~^\\]", " ", text)
    text = text.replace("—", ", ").replace("–", ", ")
    return re.sub(r"[ \t]+", " ", text).strip()

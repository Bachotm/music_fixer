"""Латиница -> кирилица (български) за търсене на изпълнители.

Обратната транслитерация е двусмислена (u -> у/ъ, a -> а/ъ, y -> й/ъ),
затова генерираме няколко кандидата и ги проверяваме срещу MusicBrainz/Deezer.
"""
import itertools
import re

CYR_RE = re.compile(r"[Ѐ-ӿ]")
LAT_RE = re.compile(r"[A-Za-z]")

# по-дългите поредици първо
_MULTI = [
    ("sht", ["щ"]), ("sch", ["щ"]),
    ("zh", ["ж"]), ("ts", ["ц"]), ("tz", ["ц"]), ("ch", ["ч"]), ("sh", ["ш"]),
    ("yu", ["ю"]), ("iu", ["ю"]), ("ju", ["ю", "жу"]),
    ("ya", ["я"]), ("ia", ["ия", "я"]), ("ja", ["я", "жа"]),
    ("yo", ["йо", "ьо"]), ("kh", ["х"]),
]
_SINGLE = {
    "a": ["а", "ъ"], "b": ["б"], "v": ["в"], "w": ["в"], "g": ["г"], "d": ["д"],
    "e": ["е"], "z": ["з"], "i": ["и"], "j": ["й", "ж"], "y": ["й", "и", "ъ"],
    "k": ["к"], "l": ["л"], "m": ["м"], "n": ["н"], "o": ["о"],
    "p": ["п"], "r": ["р"], "s": ["с"], "t": ["т"], "u": ["у", "ъ"], "f": ["ф"],
    "h": ["х"], "x": ["кс"], "c": ["ц", "к"],
    # шльокавица: q=я, w=в, 4=ч, 6=ш, 1=ю (рядко)
    "q": ["я", "к"], "4": ["ч"], "6": ["ш"],
}


def is_cyrillic(s):
    return bool(s) and bool(CYR_RE.search(s))


def is_latin(s):
    return bool(s) and bool(LAT_RE.search(s)) and not is_cyrillic(s)


VOW = set("aeiouy")


def _word_options(word):
    lw = word.lower()
    parts = []
    i = 0
    while i < len(lw):
        for lat, cyr in _MULTI:
            if lw.startswith(lat, i):
                parts.append(cyr)
                i += len(lat)
                break
        else:
            ch = lw[i]
            opts = _SINGLE.get(ch, [ch])
            # "sym", "pyt": y между съгласни почти винаги е ъ
            if ch == "i" and i > 0 and lw[i - 1] in VOW and (i == len(lw) - 1 or lw[i + 1] not in VOW):
                opts = ["й", "и"]   # "Razdavai", "Naiden" -> й
            if ch == "y" and 0 < i < len(lw) - 1 and lw[i - 1] not in VOW and lw[i + 1] not in VOW:
                opts = ["ъ", "и", "й"]
            parts.append(opts)
            i += 1
    return parts


def _cap_like(src, dst):
    if src[:1].isupper():
        return dst[:1].upper() + dst[1:]
    return dst


def candidates(text, limit=12):
    """Връща до `limit` кирилски варианта, най-вероятният е пръв."""
    tokens = re.split(r"(\W+)", text)
    per_token = []
    for tok in tokens:
        if not tok or not LAT_RE.search(tok):
            per_token.append([tok])
            continue
        if tok.isdigit():
            per_token.append([tok])
            continue
        opts = _word_options(tok)
        words = []
        for combo in itertools.product(*opts):
            words.append(_cap_like(tok, "".join(combo)))
            if len(words) >= limit:
                break
        per_token.append(words)
    out = []
    for combo in itertools.product(*per_token):
        out.append("".join(combo))
        if len(out) >= limit:
            break
    return out


def norm(s):
    """Нормализиране за сравнение (малки букви, без пунктуация)."""
    return re.sub(r"[\W_]+", " ", (s or "").lower()).strip()


# ---------------------------------------------------------------- речник
_WORDS = None
DICT_PATHS = ("/usr/share/dict/bulgarian", "/usr/share/hunspell/bg_BG.dic", "/usr/share/myspell/bg_BG.dic")


def words():
    global _WORDS
    if _WORDS is None:
        _WORDS = set()
        import os
        for p in DICT_PATHS:
            if os.path.exists(p):
                with open(p, encoding="utf-8", errors="ignore") as f:
                    for line in f:
                        w = line.split("/")[0].strip().lower()
                        if w and is_cyrillic(w):
                            _WORDS.add(w)
    return _WORDS


_EN = None
EN_PATHS = ("/usr/share/dict/american-english", "/usr/share/dict/british-english", "/usr/share/dict/words")


def en_words():
    global _EN
    if _EN is None:
        _EN = set()
        import os
        for p in EN_PATHS:
            if os.path.exists(p):
                with open(p, encoding="utf-8", errors="ignore") as f:
                    _EN.update(line.strip().lower().replace("'s", "") for line in f if line.strip())
                break
    return _EN


def _lat_tokens(text):
    return [t for t in re.findall(r"[A-Za-z']+", text or "") if len(t) > 1 or t.lower() in ("a", "i")]


def bg_ratio(text):
    """Дял от латинските думи, които (транслитерирани) са български думи."""
    toks = _lat_tokens(text)
    if not toks:
        return 0.0
    w = words()
    return sum(1 for t in toks if any(c.lower() in w for c in candidates(t, limit=256))) / len(toks)


_SR_DIA = re.compile(r"[čćšžđČĆŠŽĐ]")
_SR_CYR = re.compile(r"[ђјљњћџЂЈЉЊЋЏ]")
_SR_WORDS = {"ljubav", "ljubavi", "ljubavi", "srce", "srca", "srcu", "hocu", "necu", "kafana", "kafani", "kafanu",
             "devojka", "devojko", "devojke", "dodji", "dođi", "nisam", "uvek", "nikad", "nikada", "sve", "zivot",
             "život", "zivota", "moje", "tvoje", "tebi", "meni", "jos", "još", "kad", "gde", "šta", "sta", "neću",
             "hoću", "pesma", "pjesma", "voli", "volim", "voleo", "volela", "zbogom", "jedna", "jedan", "dobro",
             "lepa", "lijepa", "crnooka", "tugo", "dusa", "duša", "noci", "noći", "zena", "žena", "brate", "oci", "oči"}
_SR_SYLL_R = re.compile(r"\b[bcdfghjklmnpqstvwxz]*[bcdfghkmnpstvz]r[bcdfghjklmnpqstvwxz]", re.I)


def is_serbian(text):
    """Сръбска/хърватска латиница ("Tugo moja crnooka", "Podrži našu ljubav") или сръбска кирилица.
    Такива заглавия НЕ се превръщат в българска кирилица."""
    if not text:
        return False
    if _SR_DIA.search(text) or _SR_CYR.search(text):
        return True
    if not is_latin(text):
        return False
    toks = [t.lower() for t in re.findall(r"[A-Za-z]+", text)]
    if any(("lj" in t or "nj" in t) and len(t) > 3 for t in toks):
        return True
    if any(t in _SR_WORDS for t in toks):
        return True
    return bool(_SR_SYLL_R.search(text))


def is_english(text):
    """Заглавие на английски ("The King", "Best Video Selection 2"), а не шльокавица
    ("Razdavai se"). Английските думи трябва да са повече от българските."""
    if not text or not is_latin(text):
        return False
    toks = _lat_tokens(text)
    en = en_words()
    if not toks or not en:
        return False
    en_r = sum(1 for t in toks if t.lower().replace("'s", "") in en) / len(toks)
    return en_r >= 0.5 and en_r > bg_ratio(text)


def text_to_cyrillic(text):
    """Латинско заглавие -> кирилица, като за всяка дума избира варианта, който е в речника.
    Връща (текст, всички_думи_намерени)."""
    if not text or not is_latin(text):
        return text, True
    w = words()
    out, all_found = [], True
    for tok in re.split(r"(\W+)", text):
        if not tok or not LAT_RE.search(tok) or tok.isdigit():
            out.append(tok)
            continue
        cands = candidates(tok, limit=256)
        pick = next((c for c in cands if c.lower() in w), None)
        if pick is None:
            all_found = False
            pick = cands[0] if cands else tok
        out.append(pick)
    return "".join(out), all_found


_TO_LAT = dict(zip("абвгдежзийклмнопрстуфхцчшщъьюя",
                   ["a", "b", "v", "g", "d", "e", "zh", "z", "i", "y", "k", "l", "m", "n", "o", "p", "r",
                    "s", "t", "u", "f", "h", "ts", "ch", "sh", "sht", "a", "y", "yu", "ya"]))
_CHAT = [("sht", "sht"), ("q", "ya"), ("w", "v"), ("4", "ch"), ("6", "sh"), ("x", "h"),
         ("j", "zh"), ("ju", "yu"), ("ja", "ya"), ("iu", "yu"), ("ia", "ya"), ("tz", "ts"), ("c", "ts")]


def lat_key(s):
    """Общ ключ за сравнение на кирилица/латиница/шльокавица: 'Дъжд от рози' ~ 'Dujd ot rozi'."""
    s = (s or "").lower()
    s = "".join(_TO_LAT.get(ch, ch) for ch in s)
    for a, b in _CHAT:
        s = s.replace(a, b)
    s = s.replace("zhzh", "zh")
    return norm(s)


def same_title(a, b, ratio=0.8):
    import difflib
    ka, kb = lat_key(a), lat_key(b)
    if not ka or not kb:
        return False
    return ka == kb or difflib.SequenceMatcher(None, ka, kb).ratio() >= ratio

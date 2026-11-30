"""Deterministic model of pt-BR recognition errors."""

import random
import re
import unicodedata

# Observed in Whisper `small` output on Portuguese collection audio.
CONFUSIONS: dict[str, str] = {
    "boleto": "boleta",
    "juros": "jurus",
    "parcelar": "parcela",
    "parcelamento": "parcelamentos",
    "desconto": "descontos",
    "dívida": "divida",
    "débito": "devido",
    "vencimento": "vencimentos",
    "atraso": "atrás",
    "pagar": "pagá",
    "pagamento": "pagamentos",
    "acordo": "a corda",
    "entrada": "em trada",
    "negociar": "negociei",
    "quitar": "quitá",
    "fatura": "faturas",
    "cobrança": "cobrando",
    "segunda": "segundo",
    "cancelar": "cancelei",
    "comprovante": "comprovantes",
}

# Paired by acoustic similarity, not numeric distance.
NUMBER_CONFUSIONS: dict[str, str] = {
    "dois": "doze",
    "três": "treze",
    "quatro": "quatorze",
    "seis": "dez",
    "sete": "sessenta",
    "oito": "oitenta",
    "dez": "seis",
    "doze": "dois",
    "quinze": "cinquenta",
    "vinte": "trinta",
    "trinta": "quarenta",
    "cinquenta": "sessenta",
    "sessenta": "setenta",
    "cem": "sem",
    "mil": "meu",
    "duzentos": "trezentos",
}

FILLERS = ("é", "ahn", "tipo", "assim", "então")

DROPPABLE = frozenset({"a", "o", "as", "os", "de", "da", "do", "em", "um", "uma", "e", "que"})

WEIGHTS: dict[str, float] = {
    "unaccented": 0.40,
    "confusion": 0.25,
    "deletion": 0.15,
    "filler": 0.12,
    "numeral": 0.08,
}

_DIGITS = re.compile(r"\d")
_WORD = re.compile(r"\w+", re.UNICODE)


def strip_accents(word: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", word) if unicodedata.category(c) != "Mn")


def _corrupt_numeral(word: str, rng: random.Random) -> str:
    lowered = word.lower()
    if lowered in NUMBER_CONFUSIONS:
        return NUMBER_CONFUSIONS[lowered]
    digits = [match.start() for match in _DIGITS.finditer(word)]
    if not digits:
        return word
    position = rng.choice(digits)
    replacement = str((int(word[position]) + rng.choice([-1, 1])) % 10)
    return word[:position] + replacement + word[position + 1 :]


# Unstressed-vowel reduction in Portuguese.
_VOWEL_SHIFTS = {"a": "á", "e": "i", "i": "e", "o": "u", "u": "o", "á": "a", "ê": "e"}


def _mishear(word: str, rng: random.Random) -> str:
    letters = list(word)
    positions = [i for i, letter in enumerate(letters) if letter.lower() in _VOWEL_SHIFTS]
    if positions:
        position = rng.choice(positions)
        letters[position] = _VOWEL_SHIFTS[letters[position].lower()]
        return "".join(letters)
    if len(letters) > 3:
        del letters[rng.randrange(len(letters))]
    return "".join(letters)


def _is_numeral(word: str) -> bool:
    return bool(_DIGITS.search(word)) or word.lower() in NUMBER_CONFUSIONS


def degrade(text: str, rate: float, rng: random.Random | None = None) -> str:
    """Corrupt each word with probability `rate`; deterministic for a given `rng`."""
    if rate <= 0:
        return text
    rng = rng or random.Random(0)  # noqa: S311  seeded on purpose: reproducible, not secret

    families = list(WEIGHTS)
    weights = [WEIGHTS[family] for family in families]
    out: list[str] = []
    for word in text.split():
        if rng.random() >= rate:
            out.append(word)
            continue

        family = rng.choices(families, weights=weights, k=1)[0]
        if _is_numeral(word) and family in {"confusion", "unaccented"}:
            family = "numeral"

        if family == "unaccented":
            out.append(strip_accents(word))
        elif family == "confusion":
            bare = _WORD.search(word)
            key = bare.group(0).lower() if bare else ""
            out.append(CONFUSIONS[key] if key in CONFUSIONS else _mishear(word, rng))
        elif family == "numeral":
            out.append(_corrupt_numeral(word, rng))
        elif family == "deletion":
            if word.lower().strip(".,?!") not in DROPPABLE:
                out.append(word)
        elif family == "filler":
            out.append(rng.choice(FILLERS))
            out.append(word)
    return " ".join(out)

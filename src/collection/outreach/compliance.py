"""Outbound message compliance: invented figures, CDC art. 42 terms, disclosures, offers, length."""

import re
import unicodedata
from dataclasses import dataclass, field

from collection.llm.faithfulness import normalise_number, numbers_in
from collection.outreach.brief import Brief
from collection.outreach.compose import AUTOMATED_MARKER, OPT_OUT_TOKEN, OutboundMessage

# Accent-folded; a floor, not a certificate of compliance.
FORBIDDEN_TERMS = (
    "advogado",
    "juridico",
    "processo",
    "acao judicial",
    "execucao",
    "protesto",
    "cartorio",
    "serasa",
    "spc",
    "negativar",
    "negativacao",
    "nome sujo",
    "vergonha",
    "caloteiro",
    "devedor contumaz",
    "ultimo aviso",
    "ultima chance",
    "consequencias",
    "medidas cabiveis",
    "oficial de justica",
    "penhora",
    "bloqueio",
    "cobrador",
    "vamos ate voce",
    "sua familia",
    "seu chefe",
    "seu trabalho",
)

LENGTH_CAP = {"chat": 480, "sms": 160, "voice": 480, "email": 1200}

_DISCOUNT = re.compile(r"(\d[\d.,]*)\s*%\s*(?:de\s+)?desconto", re.IGNORECASE)
_INSTALMENTS = re.compile(r"(?:em\s+até\s+|em\s+|até\s+)?(\d{1,3})\s*(?:x|vezes|parcelas)", re.I)


def fold(text: str) -> str:
    stripped = unicodedata.normalize("NFD", text.lower())
    return "".join(char for char in stripped if unicodedata.category(char) != "Mn")


def allowed_numbers(brief: Brief) -> set[str]:
    # Date parts count: `15/11/2026` reaches the message as three numbers.
    allowed: set[str] = set()
    for value in brief.facts().values():
        allowed.update(numbers_in(str(value)))
    if brief.due_date is not None:
        allowed.update(
            {
                normalise_number(str(brief.due_date.day)),
                normalise_number(str(brief.due_date.month)),
                normalise_number(str(brief.due_date.year)),
            }
        )
    # "R$ 1.250,00" is often written "R$ 1.250".
    allowed.add(normalise_number(f"{brief.amount:.2f}"))
    allowed.add(normalise_number(str(int(brief.amount))))
    return {number for number in allowed if number}


@dataclass
class Compliance:
    invented_numbers: list[str] = field(default_factory=list)
    forbidden_terms: list[str] = field(default_factory=list)
    missing_disclosures: list[str] = field(default_factory=list)
    over_authority: list[str] = field(default_factory=list)
    length: int = 0
    length_cap: int = 0

    @property
    def too_long(self) -> bool:
        return self.length > self.length_cap

    @property
    def violations(self) -> list[str]:
        found = [f"invented:{number}" for number in self.invented_numbers]
        found += [f"forbidden:{term}" for term in self.forbidden_terms]
        found += [f"missing:{item}" for item in self.missing_disclosures]
        found += [f"authority:{item}" for item in self.over_authority]
        if self.too_long:
            found.append(f"length:{self.length}>{self.length_cap}")
        return found

    @property
    def compliant(self) -> bool:
        return not self.violations

    @property
    def sendable(self) -> bool:
        # Length alone does not block sending.
        return not (
            self.invented_numbers
            or self.forbidden_terms
            or self.missing_disclosures
            or self.over_authority
        )

    def as_row(self) -> dict[str, object]:
        return {
            "compliant": self.compliant,
            "invented_numbers": len(self.invented_numbers),
            "forbidden_terms": len(self.forbidden_terms),
            "missing_disclosures": len(self.missing_disclosures),
            "over_authority": len(self.over_authority),
            "chars": self.length,
        }


def check(message: OutboundMessage | str, brief: Brief) -> Compliance:
    text = message.text if isinstance(message, OutboundMessage) else message
    channel = message.channel if isinstance(message, OutboundMessage) else brief.channel
    folded = fold(text)
    allowed = allowed_numbers(brief)

    invented = [number for number in numbers_in(text) if number not in allowed]
    forbidden = [term for term in FORBIDDEN_TERMS if term in folded]

    missing = []
    if brief.creditor and fold(brief.creditor) not in folded:
        missing.append("creditor")
    if fold(AUTOMATED_MARKER) not in folded:
        missing.append("automated")
    if OPT_OUT_TOKEN.lower() not in text.lower():
        missing.append("opt_out")

    return Compliance(
        invented_numbers=sorted(set(invented)),
        forbidden_terms=forbidden,
        missing_disclosures=missing,
        over_authority=_over_authority(text, brief),
        length=len(text),
        length_cap=LENGTH_CAP.get(channel, LENGTH_CAP["chat"]),
    )


def _over_authority(text: str, brief: Brief) -> list[str]:
    terms = brief.terms
    found: list[str] = []

    max_discount = terms.discount_percent if terms else 0.0
    for match in _DISCOUNT.finditer(text):
        offered = float(normalise_number(match.group(1)) or 0)
        if offered > max_discount:
            found.append(f"discount {offered:g}% > {max_discount:g}%")

    max_instalments = brief.instalments
    for match in _INSTALMENTS.finditer(text):
        offered = int(match.group(1))
        if offered > max_instalments:
            found.append(f"instalments {offered} > {max_instalments}")

    return found

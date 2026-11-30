"""The delivery ladder's vocabulary, apart from the code that moves messages along it."""

from enum import StrEnum


class DeliveryStatus(StrEnum):
    """The ladder, lowest rung first. Names are the schedule's vocabulary, in Portuguese."""

    ENVIADA = "enviada"
    ENTREGUE = "entregue"
    LIDA = "lida"
    RESPONDIDA = "respondida"

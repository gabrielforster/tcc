"""The intents a customer message can be classified as."""

from enum import StrEnum


class Intent(StrEnum):
    DEBT_INQUIRY = "debt_inquiry"
    SECOND_COPY = "second_copy"
    NEGOTIATION = "negotiation"
    DISPUTE = "dispute"
    PAYMENT_CLAIM = "payment_claim"
    OPT_OUT = "opt_out"
    #: Not in the schedule; without it "bom dia, tudo bem?" matched negotiation on "tudo".
    SMALL_TALK = "small_talk"
    UNKNOWN = "unknown"

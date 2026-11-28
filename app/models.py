"""Pydantic request/response schemas.

Amounts are positive integers in the smallest unit of the currency, at most
10^12 per contract per currency.
"""

from __future__ import annotations

from datetime import date
from typing import Optional

from pydantic import BaseModel, Field, field_validator, model_validator

CCY_PATTERN = r"^[A-Z]{3}$"
ID_PATTERN = r"^[A-Za-z0-9_-]{1,64}$"
MAX_AMOUNT = 10**12


class BatchCreate(BaseModel):
    """A batch: one delivery date, one currency pair, one base currency."""

    batch_id: Optional[str] = Field(
        default=None,
        pattern=ID_PATTERN,
        description="Optional client-chosen id; generated when omitted.",
        examples=["B-DEMO-0001"],
    )
    delivery_date: date = Field(examples=["2026-12-01"])
    ccy1: str = Field(pattern=CCY_PATTERN, examples=["USD"])
    ccy2: str = Field(pattern=CCY_PATTERN, examples=["CNY"])
    base_ccy: str = Field(pattern=CCY_PATTERN, examples=["USD"])

    @model_validator(mode="after")
    def check_pair(self) -> "BatchCreate":
        if self.ccy1 == self.ccy2:
            raise ValueError("ccy1 and ccy2 must be different currencies")
        if self.base_ccy not in (self.ccy1, self.ccy2):
            raise ValueError("base_ccy must be one of the currency pair")
        return self


class ContractCreate(BaseModel):
    """One contract: both parties and the currency/amount each party pays."""

    contract_no: str = Field(pattern=ID_PATTERN, examples=["FXD-0001"])
    party_a: str = Field(min_length=1, max_length=64, examples=["ALPHA"])
    party_b: str = Field(min_length=1, max_length=64, examples=["BETA"])
    pay_ccy_a: str = Field(pattern=CCY_PATTERN, examples=["USD"])
    pay_amt_a: int = Field(gt=0, le=MAX_AMOUNT, examples=[1_000_000])
    pay_ccy_b: str = Field(pattern=CCY_PATTERN, examples=["CNY"])
    pay_amt_b: int = Field(gt=0, le=MAX_AMOUNT, examples=[7_100_000])

    @field_validator("party_a", "party_b")
    @classmethod
    def strip_party(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("party name must be non-empty")
        return v

    @model_validator(mode="after")
    def check_contract(self) -> "ContractCreate":
        if self.party_a == self.party_b:
            raise ValueError("party_a and party_b must be different institutions")
        if self.pay_ccy_a == self.pay_ccy_b:
            raise ValueError("the two legs must be in different currencies")
        return self


class LegOut(BaseModel):
    party: str
    currency: str
    amount: int


class ContractOut(BaseModel):
    contract_no: str
    batch_id: str
    party_a: str
    party_b: str
    legs: list[LegOut]
    state: str
    created_at: str
    updated_at: str
    created_by_transfer: Optional[str] = None


class BatchOut(BaseModel):
    batch_id: str
    delivery_date: str
    ccy1: str
    ccy2: str
    base_ccy: str
    created_at: str
    contract_count: int = 0
    contracts: list[ContractOut] = []


class TrialOut(BaseModel):
    trial_id: str
    batch_id: str
    status: str
    base_ccy: str
    quote_ccy: str
    base_reduction: int
    quote_reduction: int
    contract_nos: list[str]
    reject_reason: Optional[str] = None
    created_at: str
    decided_at: Optional[str] = None


class ReceiptOut(BaseModel):
    receipt_id: str
    trial_id: str
    batch_id: str
    status: str = "TERMINATED"
    base_ccy: str
    quote_ccy: str
    base_reduction: int
    quote_reduction: int
    contract_nos: list[str]
    terminated_at: str


class TransferCreate(BaseModel):
    """Register a share transfer from the transferor to a third institution.

    ``from_party`` must be one of the original contract's two parties and
    ``to_party`` a different institution; ``base_amount`` is the share of the
    original contract's base-currency leg to move, in smallest units.
    """

    transfer_no: str = Field(pattern=ID_PATTERN, examples=["XFER-0001"])
    contract_no: str = Field(pattern=ID_PATTERN, examples=["FXD-0001"])
    from_party: str = Field(min_length=1, max_length=64, examples=["ALPHA"])
    to_party: str = Field(min_length=1, max_length=64, examples=["ZETA"])
    base_amount: int = Field(gt=0, le=MAX_AMOUNT, examples=[250_000])

    @field_validator("from_party", "to_party")
    @classmethod
    def strip_transfer_party(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("party name must be non-empty")
        return v

    @model_validator(mode="after")
    def check_transfer(self) -> "TransferCreate":
        if self.from_party == self.to_party:
            raise ValueError("from_party and to_party must be different institutions")
        return self


class TransferContractOut(BaseModel):
    """One of the two contracts produced by a transfer (new share / residual)."""

    contract_no: str
    base_ccy: str
    base_amount: int
    quote_ccy: str
    quote_amount: int


class TransferReceiptOut(BaseModel):
    transfer_id: str
    transfer_no: str
    batch_id: str
    contract_no: str
    from_party: str
    to_party: str
    base_ccy: str
    quote_ccy: str
    base_amount: int
    quote_amount: int
    contracts: list[TransferContractOut]
    created_at: str


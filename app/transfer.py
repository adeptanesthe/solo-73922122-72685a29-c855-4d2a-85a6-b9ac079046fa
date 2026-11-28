"""Pure arithmetic for transferring a share of an FX forward.

A transfer novates part of one existing contract to a third institution.  The
caller supplies the base-currency amount to move; the other-currency leg is
derived from the original contract's initial two-currency ratio, on a
cumulative basis::

    cumulative_quote = floor((already_moved_base + requested_base)
                             * original_quote / original_base)
    this_quote       = cumulative_quote - already_moved_quote

Cumulative rounding keeps the sum of all transferred shares in line with the
original contract, so repeated transfers of the residual never drift.

No database access here; the API layer loads the row and applies the result
inside one transaction.
"""

from __future__ import annotations


class TransferAmountError(ValueError):
    """A transfer split that would leave a non-positive leg."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def transfer_amounts(
    orig_base: int,
    orig_quote: int,
    moved_base: int,
    moved_quote: int,
    requested_base: int,
) -> tuple[int, int]:
    """Return ``(base_share, quote_share)`` for this transfer.

    ``orig_*`` are the contract's initial amounts, ``moved_*`` the cumulative
    amounts already transferred from it.  Both the new contract and the
    residual must keep strictly positive legs, hence the strict checks.
    """

    if orig_base <= 0 or orig_quote <= 0:
        raise TransferAmountError(
            "CONTRACT_TERMS_INVALID",
            "original contract amounts must be positive",
        )
    if requested_base <= 0:
        raise TransferAmountError(
            "TRANSFER_AMOUNT_INVALID",
            "base_amount must be a positive integer",
        )

    current_base = orig_base - moved_base
    current_quote = orig_quote - moved_quote
    if current_base <= 0 or current_quote <= 0:
        raise TransferAmountError(
            "CONTRACT_TERMS_INVALID",
            "contract has no positive residual share left to transfer",
        )
    if requested_base >= current_base:
        raise TransferAmountError(
            "TRANSFER_EXCEEDS_CONTRACT",
            "the residual base-currency leg would not stay positive",
        )

    cumulative_base = moved_base + requested_base
    cumulative_quote = cumulative_base * orig_quote // orig_base
    quote_share = cumulative_quote - moved_quote

    if quote_share <= 0:
        raise TransferAmountError(
            "TRANSFER_LEG_NOT_POSITIVE",
            "the transferred quote-currency leg would round down to zero",
        )
    if quote_share >= current_quote:
        raise TransferAmountError(
            "TRANSFER_EXCEEDS_CONTRACT",
            "the residual quote-currency leg would not stay positive",
        )
    return requested_base, quote_share

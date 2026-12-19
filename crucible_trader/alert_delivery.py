"""The outcome of one ops-alert publish (alpha-engine-config-I16368).

Its own module, with no imports beyond the standard library, so a caller can
name an outcome without importing a sender: :mod:`crucible_trader.ib_desupport`
sits on the order and kill-switch import path, and
:mod:`crucible_trader.box.notify` pulls in krepis.
"""

from __future__ import annotations

import enum


class Delivery(enum.Enum):
    """The outcome of one :func:`crucible_trader.box.notify.send_ops_alert` publish."""

    #: A channel confirmed this publish.
    DELIVERED = "delivered"
    #: Not sent because the dedup window or an operator mute held it: an earlier
    #: publish of the same key was delivered, or the operator silenced it.
    HELD = "held"
    #: Sent nowhere: every channel failed, or the publish raised. Retry it.
    FAILED = "failed"

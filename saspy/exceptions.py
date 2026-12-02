"""Exceptions for the SAS host client.

The legacy implementation (see legacy/sas.py, not mirrored) signaled
failure with a mix of
``None``, ``False`` and ``''`` return values that were never actually checked
correctly by any caller (see the review notes in the repo history). This
module makes failure modes explicit types instead, so callers cannot
accidentally treat a failure as data.
"""

from __future__ import annotations


class SASError(Exception):
    """Base class for all SAS protocol/transport errors."""


class SASTimeoutError(SASError):
    """No response was received from the gaming machine within the timeout."""


class SASChecksumError(SASError):
    """The response's CRC-16/Kermit did not match its payload."""

    def __init__(self, expected: int, actual: int):
        super().__init__(
            f"CRC mismatch: frame claims 0x{expected:04X}, computed 0x{actual:04X}"
        )
        self.expected = expected
        self.actual = actual


class SASAddressMismatchError(SASError):
    """The response's address byte did not match the address we polled."""

    def __init__(self, expected: int, actual: int):
        super().__init__(
            f"Address mismatch: polled 0x{expected:02X}, response claims 0x{actual:02X}"
        )
        self.expected = expected
        self.actual = actual


class SASEncodingError(SASError):
    """A value could not be encoded into the wire format requested.

    Raised instead of the legacy behavior of silently truncating a value
    that doesn't fit in the requested number of BCD bytes.
    """


class SASCommandNackedError(SASError):
    """The gaming machine explicitly rejected a type S/M/G command (Table
    7.4b's NACK: the address byte it returns is the polled address ORed
    with 0x80) rather than failing to respond at all. The spec doesn't
    say why beyond "the message CRC and data" being invalid -- an ACK
    here only means the command was accepted, not that whatever it asked
    for (e.g. a shutdown) has actually finished happening yet.
    """

    def __init__(self, address: int):
        super().__init__(f"gaming machine at address 0x{address:02X} NACKed the command")
        self.address = address


class SASLoopbackError(SASError):
    """What came back is the frame we SENT, not a reply.

    MEASURED 2026-11-30 on a gateway whose RS-485 pair had no signal-ground
    reference. A 31-byte Table C-7 request came back as 27-28 bytes, twice
    carrying OUR OWN CRC in the last two positions:

        TX 31  01 6f 1a 00 00 00 ... 00 0b 00 3b bf
        RX 28  01 6f 1a 00 80 00 ... 00 0b 00 3b bf
                                           ^^^^^ our CRC

    A real response computes its own CRC over its own meter data, so
    matching ours is one chance in 65,536 -- and it happened on two of
    three attempts. The middle was corrupted (our 0x00 bytes returned as
    0x80, 0xC0, 0xFC: bits pushed toward mark) and bytes were dropped,
    which is a receiver sampling its own transmitter through degraded
    edges rather than hearing the machine.

    WHY THIS NEEDS ITS OWN TYPE. For eight hours this looked like a
    timeout, a short reply, a CRC fault and a cabinet in a lockup, because
    that is what every other error type could say about it. Worse, a
    one-byte general poll on address 1 returns 0x81 under loopback -- which
    is the host's own poll byte, the NACK for address 1, AND an assigned
    Table A-1 code ("hopper level low detected"). It was filed as a real
    hopper fault seventeen times against a ticket-only cabinet and drained
    to the CMS.

    A loopback is a LINK FAULT: nothing read on it means anything, and in
    particular a general poll answering proves nothing about the cabinet
    being there at all.
    """

    def __init__(self, sent: bytes, received: bytes, why: str):
        super().__init__(
            f"the link returned our own frame, not a reply ({why}). "
            f"Sent {len(sent)} byte(s): {sent.hex(' ')}. "
            f"Read {len(received)} byte(s): {received.hex(' ')}. "
            "Nothing read on this link can be trusted -- not meters, not "
            "identity, and not a general poll. Check the wire: an RS-485 "
            "pair with no signal-ground reference lets the receiver hear "
            "its own transmitter. examples/raw_frame_echo.py prints both "
            "sides for comparison."
        )
        self.sent = bytes(sent)
        self.received = bytes(received)
        self.why = why


class SASPortCapabilityError(SASError):
    """The underlying serial port/driver rejected something the wakeup-bit
    scheme needs (typically setting mark/space parity).

    Not every USB-serial adapter reliably supports mark/space parity, and
    virtual ttys (ptys) never do — there's no physical UART framing for a
    parity bit to exist on. Raised instead of letting the underlying
    termios/pyserial exception crash the caller uncaught.
    """


class SASPreempted(SASTimeoutError):
    """A long poll was NACKed by §12.3 events more times than the budget allows.

    NOT THE SAME THING AS A TIMEOUT, and conflating them is what made a
    healthy cabinet look faulty.

    §12.3 lets a machine answer any long poll with a queued event instead of
    the reply, and §12.4 says the host then "considers the long poll NACKed
    and reinserts the long poll into its transmit queue". Every reissue that
    is pre-empted again has therefore COLLECTED A REAL EVENT: the exchange
    did useful work, the queue is one shorter, and nothing was lost. A
    timeout is the opposite -- silence, nothing learned, probably a cable.

    Until 2026-11-06 both raised SASTimeoutError, so:

      * the error census could not tell "the customer is mashing the cash
        out button" from "the link is dying", and both read as a fault;
      * 1,025 rows of the first kind sat in poll_errors looking like the
        second, and the §12.3 diagnosis took a week.

    Subclasses SASTimeoutError so existing `except SASTimeoutError` handlers
    keep working. Catch this first where the difference matters.
    """

    def __init__(self, message: str, *, events_collected: int = 0,
                 elapsed: float = 0.0):
        super().__init__(message)
        self.events_collected = events_collected
        self.elapsed = elapsed

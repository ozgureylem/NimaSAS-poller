"""Serial transport for the SAS wire protocol.

Two things the legacy implementation got wrong that this module exists to
fix:

1. **No wakeup-bit handling at all.** SAS 6.02 Section 1.2.1: the physical
   frame is 1 start bit, 8 data bits, a 9th "wakeup" bit, 1 stop bit. The
   host sets the wakeup bit on the first byte of every message and clears
   it on the rest; the gaming machine uses this to know where a new
   message starts. Section 1.2.1's own note says the parity bit can stand
   in for the wakeup bit on UARTs that don't support it directly (which is
   effectively all commodity UART hardware) — so this transport toggles
   parity per byte: MARK (forces the parity/9th bit to 1) for the first
   byte of a poll, SPACE (forces it to 0) for the rest, and for reading
   responses (the gaming machine clears the bit on every response byte
   except the loop-break edge case, which this client does not yet handle).
   legacy/sas.py (not mirrored) opened the port with default parity and
never touched it,
   which means every poll it ever sent was almost certainly missing the
   frame-start marker a real gaming machine relies on.

   This has NOT been validated against real hardware — that validation is
   exactly the "one gateway against one live EGM for a gaming day" gate the
   project's own rollout plan calls for before this goes near a floor.

2. **No atomicity guarantee.** The project's own scheduler rule (see the
   dev-team brief) is that an in-flight poll must never be interrupted —
   a naive bypass "reintroduces the mid-poll gap this project exists to
   remove". This transport enforces that with a lock around each full
   send-then-receive exchange, so two callers (e.g. a routine meter poll
   and an on-demand cashout check) can never interleave their bytes on the
   wire; the second simply waits for the first exchange to finish.

3. **No principled frame-complete detection.** legacy/sas.py (not
   mirrored) read one byte
   at a time and re-checked the CRC after each one, which means "frame
   complete" was decided by CRC accident rather than by knowing how many
   bytes to expect. This transport reads exactly the number of bytes the
   caller specifies (fixed, or length-byte-driven), and only then runs CRC
   validation.
"""

from __future__ import annotations

import threading
import time
from typing import Protocol

from .constants import RTE_EVENT_IDENTIFIER
from .exceptions import (SASLoopbackError, SASPreempted, SASPortCapabilityError,
                         SASTimeoutError)


class SerialLike(Protocol):
    """The subset of pyserial's Serial interface this module needs.

    Kept as a narrow protocol so tests can supply a fake without pyserial
    (or real hardware) being involved at all.
    """

    parity: str

    def write(self, data: bytes) -> int: ...
    def read(self, size: int = 1) -> bytes: ...
    def reset_input_buffer(self) -> None: ...

    # Optional: block until everything written is physically out of the
    # UART (POSIX tcdrain). write_with_wakeup() needs it to change parity
    # safely; a fake that omits it still works, it just cannot exhibit the
    # race the drain exists to prevent.
    def flush(self) -> None: ...


PARITY_MARK = "M"
PARITY_SPACE = "S"


class SASTransport:
    """One serial connection to one SAS address bus, with wakeup-bit framing
    and single-flight (ACK-atomic) send/receive exchanges.
    """

    def __init__(
        self,
        serial_port: SerialLike,
        *,
        byte_timeout: float = 1.0,
        wake_byte: int | None = 0x80,
        wake_gap: float = 0.005,
        wake_after_idle: float = 0.0,
        min_poll_interval: float = 0.2,
    ):
        """``wake_byte`` is a throwaway byte sent before a message when the
        line has been idle, to absorb the loss of the first byte after idle.

        Measured on an EGT machine: a general poll sent after ~500ms of
        idle was answered 0/20, and the identical poll preceded by 0x80 and
        5ms was answered 20/20 -- with the preamble's own reply discarded,
        so the reply provably belonged to the real poll. 0x80 is a general
        poll to the broadcast address, which that machine does not answer
        (0/20 sent alone), making it a safe byte to throw away.

        This is an empirical workaround, not a SAS requirement -- the spec
        asks for nothing of the kind, and the real cause is more likely the
        receiving end of the link needing the line driven before it reads
        reliably. Set ``wake_byte=None`` to switch it off on a link that
        does not need it.

        ``min_poll_interval`` is §2.3.3's floor, enforced here because here
        is the only place every message to the machine passes through:

            "The host may not issue general polls or long polls to any
            single gaming machine at a rate faster than once per 200 ms."

        Both kinds, counted together, against one machine -- so a sweep that
        interleaves heartbeat general polls between its long polls pays for
        both out of the same budget. A 22-exchange sweep with a heartbeat
        after every exchange measured 0.616 s on the lab EGT: 44 messages at
        14 ms apart, fourteen times faster than the floor.

        §12.2 relaxes it, and only this far: "the polling rate can be
        increased to 40 ms in order to better approximate real time
        reporting." Permission, not obligation, and 14 ms breaches that too.

        There is no reason to use the relaxation. §12.3 delivers at most one
        event per poll, so 200 ms is a ceiling of five events per second
        against a measured play rate of about 0.85 -- roughly six times the
        headroom. Polling faster cannot raise the event rate above what the
        machine generates; it only spends gateway CPU. Set it to 0.04 if a
        jurisdiction or a genuinely faster machine ever requires it, and 0
        to disable pacing entirely (tests, replay, a simulated port).

        Measured from the START of one message to the start of the next,
        which is what §2.3.3 means: "The polling rate does not include the
        gaming machine response time or the inter-byte delay time." An
        exchange whose response already took 150 ms therefore waits only
        50 ms more, not another full interval.

        ``wake_after_idle`` is how long the line must have been quiet
        before the wake byte is sent again. The default of 0.0 sends it
        before every message, which is the configuration actually measured
        at 20/20; raise it to skip the byte on back-to-back exchanges once
        examples/preamble_probe.py (not mirrored) has established the real
threshold for
        a given machine.
        """
        self._serial = serial_port
        self._byte_timeout = byte_timeout
        self._wake_byte = wake_byte
        self._wake_gap = wake_gap
        self._wake_after_idle = wake_after_idle
        self._last_tx: float | None = None
        self._min_poll_interval = min_poll_interval
        self._last_poll_start: float | None = None
        self._lock = threading.Lock()
        self._wake_echo_streak = 0

    #: Consecutive messages whose wake byte came straight back before the
    #: link is called looped back. See _wake_line() for why it is not one.
    _WAKE_ECHOES_BEFORE_LOOPBACK = 2

    def _pace(self) -> None:
        """Hold off until §2.3.3's interval has passed since the last message.

        The wake byte is deliberately not paced: it is a general poll to the
        broadcast address 0, which is not "any single gaming machine", and
        the machine does not answer it (0/20 measured). It is part of the
        message that follows, not a poll of its own.
        """
        if self._min_poll_interval <= 0 or self._last_poll_start is None:
            return
        wait = self._min_poll_interval - (time.monotonic() - self._last_poll_start)
        if wait > 0:
            time.sleep(wait)

    def _wake_line(self) -> None:
        """Send the throwaway byte if the line has been idle long enough.

        Any reply it draws is discarded: the callers above flush input
        before calling in, so a reply arriving after that flush would
        otherwise be read back as the answer to the real message.

        AND IT IS ALSO A FREE LOOPBACK TEST, which is why the discarded
        bytes are now looked at first.

        The wake byte is 0x80: a general poll to the BROADCAST address,
        which a gaming machine does not answer (0/20 measured on the lab
        EGT, which is why it was chosen as a safe byte to throw away). So
        0x80 arriving back cannot be a reply. It can only be our own
        transmission returning.

        WHY THIS MATTERS MORE THAN THE CRC GUARD. The operator's own
        summary of 2026-11-30: "every general poll in the bench was our
        own 0x81 returning. This is something that we should watch in
        future, so we don't mistake as machine replies general polls but
        fails long polls." A one-byte general poll cannot be checked
        against a CRC -- it has none -- and on address 1 the byte we send
        (0x81) is simultaneously the NACK for address 1 and a real Table
        A-1 code ("hopper level low detected"). Nothing in that byte can
        be appealed to. But the wake byte that PRECEDES it can, and it
        precedes every message, general polls included.

        TWO CONSECUTIVE MESSAGES, not one. A stray late byte from the
        previous exchange could be a genuine 0x80 ("hopper full
        detected"), and a false link-down on a working floor link halts
        ticket-in, which is expensive. Our own byte comes back on every
        single message, so requiring two costs a loopback nothing and
        makes a coincidence survivable.
        """
        if self._wake_byte is None:
            return
        now = time.monotonic()
        if self._last_tx is not None and (now - self._last_tx) < self._wake_after_idle:
            return
        self._serial.parity = PARITY_MARK
        self._serial.write(bytes([self._wake_byte]))
        self._drain()
        if self._wake_gap:
            time.sleep(self._wake_gap)
        # The port is opened with timeout=0, so this returns whatever is
        # already buffered and costs no wall-clock time.
        drawn = self._serial.read(4) or b""
        self._serial.reset_input_buffer()
        if drawn[:1] == bytes([self._wake_byte]):
            self._wake_echo_streak += 1
            if self._wake_echo_streak >= self._WAKE_ECHOES_BEFORE_LOOPBACK:
                streak = self._wake_echo_streak
                self._wake_echo_streak = 0
                raise SASLoopbackError(
                    bytes([self._wake_byte]), drawn,
                    f"the broadcast wake byte "
                    f"0x{self._wake_byte:02X} came back on {streak} "
                    "consecutive messages, and a gaming machine does not "
                    "answer a broadcast general poll")
        else:
            self._wake_echo_streak = 0

    def _drain(self) -> None:
        """Block until bytes already written are physically on the wire.

        This is what makes the parity changes around it safe; see
        write_with_wakeup(). A fake serial object need not provide
        flush(), so its absence is not an error.
        """
        flush = getattr(self._serial, "flush", None)
        if flush is not None:
            flush()

    def write_with_wakeup(self, frame: bytes) -> None:
        """Write ``frame``, setting the wakeup bit only on the first byte.

        The drains are load-bearing, not hygiene. ``write()`` returns once
        the kernel has accepted the bytes, not once the UART has shifted
        them out, and pyserial applies a parity change with ``TCSANOW`` --
        immediately, without waiting for the transmit buffer to empty. So
        setting parity straight after writing the first byte races that
        byte: at 19200 baud it occupies the wire for ~573us, while the
        write and the parity change together return in microseconds. Lose
        that race and the first byte of the frame goes out with SPACE
        parity -- the wakeup bit silently cleared.

        That breaks every multi-byte frame, which means every long poll:
        the machine sees the command byte as a mid-message continuation,
        never registers a message start, and ignores the poll. The symptom
        is a timeout indistinguishable from a machine that does not
        implement the command (section 4.4), while single-byte general
        polls -- which change parity only before the byte, never after --
        keep working perfectly. Draining first makes the ordering explicit
        instead of leaving it to the scheduler.

        Deliberately scoped to multi-byte frames only. A single-byte
        general poll leaves parity at MARK, so the next one issues no
        tcsetattr before its write at all -- and that exact path is what
        real machines have already answered. Restoring SPACE after every
        frame is tidier and was tried; it puts a port reconfiguration
        immediately before every general poll, on the one path that was
        known good. See examples/wakeup_probe.py (not mirrored), which measures
whether
        a tcsetattr before a write costs this machine the byte.

        Note this cannot be caught by a fake serial port (an attribute
        assignment has no timing) nor by a pty (which accepts parity and
        ignores it). It needs either a drain or real hardware with a
        second listener.
        """
        if not frame:
            return
        self._pace()
        self._last_poll_start = time.monotonic()
        try:
            self._wake_line()
            self._serial.parity = PARITY_MARK
            self._serial.write(frame[:1])
            if len(frame) > 1:
                # The ONLY place the race lives. Draining here keeps the
                # single-byte path (every general poll) byte-for-byte
                # identical to what real machines have already answered
                # 60/60 -- in steady state parity is already MARK, so
                # pyserial issues no tcsetattr at all before the write.
                self._drain()
                self._serial.parity = PARITY_SPACE
                self._serial.write(frame[1:])
                # Drain the tail so the NEXT frame raising parity to MARK
                # cannot catch these bytes still queued and stamp a
                # spurious message start on them.
                self._drain()
            self._last_tx = time.monotonic()
        except SASLoopbackError:
            # MUST NOT be reworded. _wake_line() runs inside this try, and
            # the blanket handler below turned a proven loopback into "port
            # does not support the wakeup-bit parity scheme" -- which sends
            # the reader to buy a different adapter for a broken cable. A
            # masked diagnosis is how 2026-11-30 lasted eight hours; this
            # one is already named, so it passes through untouched.
            raise
        except Exception as e:
            # Not every USB-serial adapter honors mark/space parity, and a
            # virtual pty never does (see the module docstring) — surface
            # this as a typed, catchable failure rather than letting a raw
            # termios/pyserial exception crash the caller.
            raise SASPortCapabilityError(
                f"port does not support the wakeup-bit parity scheme: {e}"
            ) from e

    #: Shortest frame that can carry a CRC: address, command, CRC lo, CRC hi.
    #: Below this there is no CRC to recognise, and a two-byte frame's own
    #: bytes are what EVERY legitimate reply opens with, so comparing them
    #: would call every good response a loopback.
    _MIN_CRC_FRAME = 4

    def _check_not_our_own_frame(self, sent: bytes, received: bytes) -> None:
        """Raise if ``received`` is the frame we just sent coming back.

        THE ONLY RELIABLE WITNESS IS THE CRC WE COMPUTED. A real response
        opens with the address and the command byte, byte-for-byte the
        first two bytes of our own frame, so a prefix comparison cannot
        tell an echo from a reply -- and a loopback with bit errors (which
        is what a link without a ground reference produces) breaks a
        whole-frame comparison too. But the machine computes its CRC over
        ITS data, so our own CRC arriving back is one chance in 65,536.

        Measured 2026-11-30: two of three Table C-7 chunks came back
        carrying 3b bf, the CRC this host had just computed, with the
        middle of the frame corrupted and bytes dropped.

        Checked on the TAIL, not the whole frame, precisely because the
        corruption is in the middle. A length-prefixed read can also stop
        short of the full echo, so a received frame that merely ENDS where
        ours does is not enough on its own -- the two CRC bytes are.

        TWO POLLS CANNOT BE PROTECTED BY THIS, AND IT IS THE SPEC'S DOING.
        Callers pass allow_echo_response=True where a byte-for-byte echo is
        a LEGITIMATE response shape:

          * LP 0x71's status-query form (redeem_ticket_status). §15.12b
            sends `01 71 01 FF cc cc` and the "no previous redemption
            cycle" answer is those same bytes back. A looped-back link
            therefore reads as a successful status query reporting no
            previous cycle, and nothing in the bytes can say otherwise.
          * LP 0x4C's query form (set_secure_enhanced_validation_id with
            machine_id=0), whose read-back of zeros is the request.

        That is a real hazard, not a formality: on a loopback a ticket's
        completion status reads clean. The defence has to come from the
        link being known-good, which is what every OTHER poll in a cycle
        now establishes -- a loopback cannot hide from a meter read.
        """
        if len(sent) < self._MIN_CRC_FRAME or len(received) < 2:
            return
        if received[-2:] != sent[-2:]:
            return
        raise SASLoopbackError(
            sent, received,
            f"the last two bytes are the CRC this host computed "
            f"({sent[-2:].hex(' ')})")

    def _read_exact(self, count: int, deadline: float) -> bytes:
        buf = bytearray()
        while len(buf) < count:
            if time.monotonic() >= deadline:
                raise SASTimeoutError(
                    f"got {len(buf)}/{count} bytes before timeout"
                )
            chunk = self._serial.read(count - len(buf))
            if chunk:
                buf.extend(chunk)
        return bytes(buf)

    def exchange_fixed(self, frame: bytes, response_length: int, *, timeout: float,
                       allow_echo_response: bool = False) -> bytes:
        """Send ``frame`` and read back exactly ``response_length`` bytes.

        The whole exchange (write + read) holds the transport lock, so it
        can never be interleaved with another poll on the same connection.
        """
        with self._lock:
            self._serial.reset_input_buffer()
            self.write_with_wakeup(frame)
            deadline = time.monotonic() + timeout
            got = self._read_exact(response_length, deadline)
            if not allow_echo_response:
                self._check_not_our_own_frame(frame, got)
            return got

    def exchange_length_prefixed(
        self, frame: bytes, *, header_length: int = 3, crc_length: int = 2, timeout: float,
        allow_echo_response: bool = False
    ) -> bytes:
        """Send ``frame`` and read a response shaped address, command, length,
        data[length bytes], CRC — i.e. the length byte is the last byte of
        ``header_length`` (default 3: address, command, length).
        """
        with self._lock:
            self._serial.reset_input_buffer()
            self.write_with_wakeup(frame)
            deadline = time.monotonic() + timeout
            header = self._read_exact(header_length, deadline)
            data_length = header[-1]
            rest = self._read_exact(data_length + crc_length, deadline)
            got = header + rest
            if not allow_echo_response:
                self._check_not_our_own_frame(frame, got)
            return got

    #: Set by a caller around OPTIONAL polls: a zero-argument callable
    #: returning True when the reissue loop should stop early. None means
    #: "use the whole budget", which is right for every mandatory poll.
    give_up_requeue = None

    def exchange_rte_aware(
        self,
        frame: bytes,
        *,
        timeout: float,
        data_len_for,
        on_event,
        response_length: int | None = None,
        header_length: int = 3,
        crc_length: int = 2,
        max_requeue: int = 24,
        max_requeue_seconds: float = 15.0,
        allow_echo_response: bool = False,
    ) -> bytes:
        """A long poll that survives being pre-empted by a real time event.

        Section 12.3: "Event reporting takes priority over long poll
        responses. If a gaming machine has any outstanding events to report
        when it receives a long poll, it reports the event." Section 12.4:
        "When the host receives an event response to a long poll, it
        considers the long poll NACKed and reinserts the long poll into its
        transmit queue."

        So while RTE is on, any long poll may come back as an event instead
        of its own answer, and the host has to notice and ask again. Without
        this a meter read under RTE silently decodes an event as meter data.

        The event is handed to ``on_event`` rather than discarded. Dropping
        it would reintroduce exactly the exception loss RTE is being used to
        avoid -- it is a real event, it simply arrived in the wrong slot.

        Telling the two apart is unambiguous: an event's second byte is the
        FF identifier (Table 12.5) and no long poll command is FF, so a
        response whose second byte is FF is an event. Section 12.7's ROM
        signature response deliberately omits the identifier for the same
        reason, so it is not confused with one either.

        Pass ``response_length`` for a fixed-length reply, or leave it None
        for the length-prefixed shape.

        EACH REISSUE GETS ITS OWN FULL TIMEOUT, and getting that wrong cost
        this project a week. ``timeout`` used to be a single deadline for the
        whole sequence, so the number of reissues that fitted depended on how
        fast they could be sent -- which §2.3.3's pacing governs. The two
        parameters silently multiplied:

            14 ms pacing, 1.0 s budget  ->  ~24 reissues  ->  worked
            300 ms pacing, 1.0 s budget ->  ~3 reissues   ->  ~94 timeouts/hour
            300 ms pacing, 3.0 s budget ->  ~9 reissues   ->  zero

        Nothing about link health had changed; the host had simply been given
        a smaller allowance for draining a backlog, by a setting that was
        supposed to be about politeness on the wire.

        They are different questions and now have different parameters.
        ``timeout`` is "how long may ONE response take", which is link health
        and belongs near a second. ``max_requeue`` is "how deep a backlog will
        I drain before giving up", which is about the machine's queue and has
        nothing to do with pacing. A dead link still fails in one ``timeout``:
        silence raises rather than reissuing, so only a genuine §12.3
        pre-emption costs another attempt -- and each one of those carries a
        real event away with it.

        ``max_requeue_seconds`` is the backstop. A cabinet that pre-empts
        every single attempt would otherwise hold the port for
        ``max_requeue`` x ``timeout``, which on a busy floor is one machine
        starving the rest of a sweep.
        """
        with self._lock:
            started = time.monotonic()
            preempted = 0
            for _ in range(max_requeue):
                # ABANDON AN OPTIONAL POLL THE MOMENT SOMETHING ELSE NEEDS
                # THE SLOTS.
                #
                # Operator, 2026-11-13, watching a button burst: "first move
                # arrived almost 20 seconds after the button burst... drain
                # priority should interrupt meter sweep and first focus on
                # ticket out then RTE then if there's room c7."
                #
                # His log:
                #   meters poll failed after 19.829s
                #   (send_extended_meters_alternate(chunk 10/13)): SASPreempted
                #
                # Nineteen seconds inside ONE Table C-7 chunk. The sweep's
                # own give_up_optional() probe is checked BETWEEN chunks, so
                # once chunk 10 was in flight nothing could stop its 24
                # reissues -- and drain priority only engaged when that poll
                # finally failed. A game start was lost in the window
                # (40 credits, reported as a stream gap).
                #
                # Each reissue does carry an event away, so the time is not
                # wasted; it is spent on the wrong thing. A C-7 meter is
                # cumulative and the next sweep reads it in full. A cashout
                # waiting on a validation number is not.
                #
                # Set by the poller around OPTIONAL polls only, so a ticket,
                # handpay or validation poll still gets its whole budget.
                if preempted and self.give_up_requeue is not None \
                        and self.give_up_requeue():
                    raise SASPreempted(
                        f"optional long poll abandoned after {preempted} "
                        f"pre-emption(s) in "
                        f"{time.monotonic() - started:.2f}s because the "
                        f"cabinet is bursting and the slots are wanted for "
                        f"draining. NOT a fault and NOT a lost read: every "
                        f"reissue carried a real event away, the meter is "
                        f"cumulative and the next sweep reads it in full. "
                        f"\u00a712.4: reinsert and send it again later.",
                        events_collected=preempted,
                        elapsed=time.monotonic() - started,
                    )
                # §12.4 reinserts the poll into the transmit queue; it does
                # not give the queue a shorter deadline each time round. The
                # wall-clock guard below is the only thing bounding total
                # time, and it is deliberately generous -- every attempt that
                # ends here collected an event, so the time bought something.
                if preempted and (time.monotonic() - started) >= max_requeue_seconds:
                    raise SASPreempted(
                        f"long poll pre-empted by a real time event "
                        f"{preempted} time(s) over {max_requeue_seconds:.0f}s "
                        f"(section 12.3). Each reissue collected a real event, "
                        f"so this is a backlog being drained rather than a "
                        f"fault -- but one machine may not hold the port "
                        f"indefinitely. The events are not lost; collect them "
                        f"with drain_rte_events(). §12.4: reinsert this poll "
                        f"into the transmit queue and send it again later, "
                        f"rather than treating it as failed.",
                        events_collected=preempted,
                        elapsed=time.monotonic() - started,
                    )
                deadline = time.monotonic() + timeout
                self._serial.reset_input_buffer()
                self.write_with_wakeup(frame)

                if response_length == 1:
                    # A Table 7.4b ACK is a single byte with no CRC, and an RTE
                    # event also begins with the address byte -- so the two are
                    # indistinguishable until the NEXT byte arrives, or fails
                    # to. Reading two bytes unconditionally hangs on a genuine
                    # ACK, which is how disabling RTE came to fail with
                    # "got 1/2 bytes": the machine had acked correctly and the
                    # read was waiting for a byte that was never coming, so the
                    # machine could not be taken out of RTE mode at all.
                    first = self._read_exact(1, deadline)
                    try:
                        # At 19200 baud a following byte is under a millisecond
                        # behind, so a short wait settles it either way.
                        second = self._read_exact(1, time.monotonic() + 0.03)
                    except SASTimeoutError:
                        return first  # nothing followed: it was the ACK
                    if second[0] == RTE_EVENT_IDENTIFIER:
                        code = self._read_exact(1, deadline)[0]
                        body = self._read_exact(data_len_for(code) + crc_length, deadline)
                        on_event(first + second + bytes([code]) + body)
                        preempted += 1
                        continue
                    return first + second

                head = self._read_exact(2, deadline)
                if head[1] == RTE_EVENT_IDENTIFIER:
                    code = self._read_exact(1, deadline)[0]
                    body = self._read_exact(data_len_for(code) + crc_length, deadline)
                    on_event(head + bytes([code]) + body)
                    preempted += 1
                    continue  # 12.4: treat as a NACK and reissue
                if response_length is not None:
                    got = head + self._read_exact(response_length - 2, deadline)
                    if not allow_echo_response:
                        self._check_not_our_own_frame(frame, got)
                    return got
                header = head + self._read_exact(header_length - 2, deadline)
                got = header + self._read_exact(header[-1] + crc_length, deadline)
                if not allow_echo_response:
                    self._check_not_our_own_frame(frame, got)
                return got
            raise SASPreempted(
                f"long poll pre-empted by a real time event {max_requeue} times "
                f"in a row (section 12.3). Each reissue collected a real event, so "
                f"this is a backlog being drained rather than a fault -- the "
                f"machine simply had more queued than max_requeue={max_requeue} "
                f"allows for. The exchange timeout is not the lever, because "
                f"each reissue already gets its own. §12.4: reinsert this poll "
                f"into the transmit queue and send it again later. The events "
                f"are not lost; collect them with drain_rte_events().",
                events_collected=max_requeue,
                elapsed=time.monotonic() - started,
            )

    def general_poll_rte(
        self, address: int, *, timeout: float, data_len_for
    ) -> bytes:
        """General poll while the machine is in real time event mode.

        Returns b"" for no activity, which under RTE is silence rather than
        a 0x00 byte: section 12.6 removes exception codes 00 and 1F from the
        response set entirely and says "no activity on the gaming machine is
        implied when the gaming machine does not send a real time event".
        So a timeout here is the normal idle case, not a fault -- which is
        the opposite of what it means in the default polling mode, and the
        reason this is a separate method rather than a flag on general_poll.

        Table 12.5 has no length field, so the frame cannot be read in one
        go: the first three bytes give address, the FF identifier and the
        exception code, and only then is the remaining length known.
        ``data_len_for`` supplies it per code, keeping the table in
        constants rather than in the transport.

        A response whose second byte is not FF is returned as-is after those
        three bytes. Section 12.7: a ROM signature response may also arrive
        in reply to a poll and deliberately omits the identifier, "which
        distinguishes a ROM signature response from a coin in tilt exception
        response" -- so the caller, not the transport, decides what it is.
        """
        with self._lock:
            self._serial.reset_input_buffer()
            self.write_with_wakeup(bytes([address | 0x80]))
            deadline = time.monotonic() + timeout
            try:
                head = self._read_exact(3, deadline)
            except SASTimeoutError:
                return b""
            if head[1] != RTE_EVENT_IDENTIFIER:
                return head
            return head + self._read_exact(data_len_for(head[2]) + 2, deadline)

    def general_poll(self, address: int, *, timeout: float) -> bytes:
        """Send a general poll (address ORed with 0x80) and read the single
        exception byte response.
        """
        with self._lock:
            self._serial.reset_input_buffer()
            self.write_with_wakeup(bytes([address | 0x80]))
            deadline = time.monotonic() + timeout
            return self._read_exact(1, deadline)

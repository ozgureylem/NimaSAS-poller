"""SASClient: per-instance, spec-checked implementation of the long polls
carried over from legacy/sas.py's "core" coverage (not mirrored;
meters, machine ID,
enabled features, AFT register/lock/transfer, ticket validation/redemption).

Every method here cites the SAS 6.02 table it was built from. Where the
legacy implementation had a verified bug (see the repo's bug-review
history), the fix is called out in a comment at the point it applies —
this is meant to make each parsing decision auditable against the spec
again in the future, not just trusted because it's here.

State is per-instance (``self``), not module-level, so multiple SASClient
objects (one per gaming machine, per the project's 1:1 micro-PC-per-EGM
topology) never share or clobber each other's data.
"""

from __future__ import annotations

from . import models
from .bcd import decode_bcd, encode_bcd
from .binary import decode_binary_le, encode_binary_le
from .constants import (
    LONG_POLL_TYPES,
    METER_CODE_SIZES_BCD,
    RTE_EVENT_IDENTIFIER,
    SIMPLE_METER_WIDTH_BCD,
    LongPoll,
    PollType,
    denomination_cents,
    describe_denomination,
    describe_exception,
    rte_data_length,
)
from .exceptions import (SASAddressMismatchError, SASCommandNackedError,
                         SASEncodingError, SASError, SASLoopbackError)
from datetime import datetime, timezone

from .framing import build_command, parse_response
from .transport import SASTransport

DEFAULT_TIMEOUT = 1.0


def decode_rte_event_fields(code: int, data: bytes) -> dict:
    """Decode an RTE event's data per Tables 12.5.1-12.5.8.

    Returns {} for exceptions with no 12.5.x layout -- those still arrive
    under RTE, just as the bare code with no data.

    The field worth noticing is game start's total_coin_in. Section 12.5.3
    says it is the coin in meter *after* the wager, so the event carries the
    meter it affected, and a session's wager can be reconciled from its
    boundary events without separate meter reads.
    """
    try:
        if code == 0x7E and len(data) >= 8:  # 12.5.3 game start
            wager_type = data[6]
            denom_code = wager_type & 0b00111111
            credits = decode_bcd(data[0:2])
            cents = denomination_cents(denom_code)
            fields = {
                "credits_wagered": credits,
                "total_coin_in": decode_bcd(data[2:6]),
                "denomination_code": denom_code,
                "denomination": describe_denomination(denom_code),
                "multi_denom": bool(wager_type & 0b01000000),
                "max_bet_wagered": bool(wager_type & 0b10000000),
                "progressive_group": data[7],
            }
            # The field that actually reconciles against the meters. 12.5.3's
            # credits wagered is in game credits, "independent of any
            # denomination", while total coin in beside it is in accounting
            # units -- so on a multi-denom machine the two disagree by a
            # factor that changes per game. Computed here so a caller cannot
            # forget: verified on an EGT Premier across six games at four
            # denominations, where the coin-in delta equalled this every time.
            if cents is not None:
                fields["wager_cents"] = credits * cents
            return fields
        if code == 0x7F and len(data) >= 4:  # 12.5.4 game end
            return {"game_win": decode_bcd(data[0:4])}
        if code == 0x4F and len(data) >= 6:  # 12.5.1 bill accepted
            return {
                "country_code": decode_bcd(data[0:1]),
                "denomination_code": decode_bcd(data[1:2]),
                "bills_of_this_type": decode_bcd(data[2:6]),
            }
        if code == 0x88 and len(data) >= 2:  # 12.5.5 reel N stopped
            return {"reel_number": data[0], "physical_stop": data[1]}
        if code == 0x8B and len(data) >= 1:  # 12.5.7 card held/not held
            return {"card_number": data[0] & 0x7F, "held": bool(data[0] & 0x80)}
        if code == 0x8C and len(data) >= 2:  # 12.5.8 game selected
            return {"game_number": decode_bcd(data[0:2])}
        if code == 0x8A and len(data) >= 4:  # 12.5.6 game recall displayed
            return {"game_number": decode_bcd(data[0:2]), "recall_index": decode_bcd(data[2:4])}
        if code == 0x7C and len(data) >= 10:  # 12.5.2 legacy bonus awarded
            multiplier = data[0]
            return {
                "multiplier": multiplier & 0x7F,
                "non_deductible": bool(multiplier & 0x80),
                "multiplied_win": decode_bcd(data[1:5]),
                "tax_status": data[5],
                "bonus_amount": decode_bcd(data[6:10]),
            }
    except SASEncodingError:
        # A machine sending non-BCD where the table says BCD is a finding,
        # not a reason to lose the event: the raw bytes stay on the model.
        return {"decode_error": data.hex(" ").upper()}
    return {}


class SASClient:
    """Talks SAS 6.02 to a single gaming machine at ``address`` over ``transport``."""

    def __init__(self, transport: SASTransport, address: int, *, timeout: float = DEFAULT_TIMEOUT):
        self.transport = transport
        self.address = address
        self.timeout = timeout
        # Real time event mode changes how EVERY response is framed, so the
        # client has to know whether it is on -- see enable_real_time_events().
        self._rte_active = False
        self._pending_rte_events: list = []

    # -- General poll ------------------------------------------------------

    def general_poll(self) -> int:
        """Send a general poll and return the raw exception code (0x00 = none).

        Raises SASLoopbackError when the byte read back is the byte we sent.

        WHY A BYTE THAT LOOKS LIKE A REAL CODE IS REFUSED. The general poll
        for address N is `N | 0x80`, and for every address this project will
        ever use that value is ALSO an assigned Table A-1 exception code:

            addr 1 -> 0x81  hopper level low detected
            addr 2 -> 0x82  display meters or attendant menu entered
            addr 6 -> 0x86  gaming machine is out of service (by attendant)

        and it is simultaneously Table 7.4b's NACK for that address. One
        byte cannot distinguish the three, so returning it as an exception
        code is a guess dressed as a reading -- and on 2026-11-30 that guess
        filed `0x81 hopper level low` SEVENTEEN TIMES against a ticket-only
        cabinet with no hopper, over a link that was returning our own
        transmission and had never carried a reply. Those rows drain to the
        CMS.

        Address 6 is the one that would have been worse than wrong data:
        0x86 sets a STICKY out-of-service flag that suppresses the play
        lockout for the rest of the run, so a single echoed byte would
        silently disable the C-7 verdict gate.

        The cost of refusing it is losing a genuine hopper-level or
        attendant-menu event on the one cabinet whose address collides with
        it. That is the right trade: the event is advisory, and the
        alternative is a gateway that cannot tell a dead link from a
        working one. A real code is still readable the moment it arrives on
        a cabinet at any other address, and the link's health is
        established by long polls, which carry CRCs and cannot be faked
        this way.
        """
        response = self.transport.general_poll(self.address, timeout=self.timeout)
        code = response[0]
        if code == (self.address | 0x80):
            raise SASLoopbackError(
                bytes([self.address | 0x80]), response,
                f"a general poll to address {self.address} returned "
                f"0x{code:02X}, which is the byte this host just sent, the "
                f"NACK for address {self.address}, and an assigned Table "
                f"A-1 code -- one byte cannot say which")
        return code

    # -- Enable/disable (Table 7.4a/7.4b) -----------------------------------
    # Only the two commands this project actually wants to send remotely
    # (see MANUAL.md) -- every other §7.4 enable/disable long poll (sound,
    # bill acceptor, maintenance mode, ...) is deliberately not implemented,
    # not an oversight; _check_enable_disable_ack() below is written to be
    # reusable if that scope ever changes, but nothing else calls it yet.

    # -- long poll plumbing -------------------------------------------------
    # Every long poll goes through these two, so that real time event mode is
    # handled in one place rather than 40. See enable_real_time_events().

    def _exchange_fixed(self, frame: bytes, response_length: int, *, timeout: float,
                        allow_echo_response: bool = False) -> bytes:
        """``allow_echo_response`` turns OFF the transport's loopback guard,
        for the two polls whose legitimate answer is the request echoed
        back. See SASTransport._check_not_our_own_frame() for which, and
        for why they cannot be protected.
        """
        if not self._rte_active:
            return self.transport.exchange_fixed(
                frame, response_length, timeout=timeout,
                allow_echo_response=allow_echo_response)
        return self.transport.exchange_rte_aware(
            frame,
            timeout=timeout,
            data_len_for=rte_data_length,
            on_event=self._capture_rte_event,
            response_length=response_length,
            allow_echo_response=allow_echo_response,
        )

    def _exchange_length_prefixed(self, frame: bytes, *, timeout: float, **kwargs) -> bytes:
        """``allow_echo_response=True`` in kwargs turns OFF the transport's
        loopback guard; see SASTransport._check_not_our_own_frame().
        """
        if not self._rte_active:
            return self.transport.exchange_length_prefixed(frame, timeout=timeout, **kwargs)
        return self.transport.exchange_rte_aware(
            frame,
            timeout=timeout,
            data_len_for=rte_data_length,
            on_event=self._capture_rte_event,
            **kwargs,
        )

    def _capture_rte_event(self, raw: bytes) -> None:
        """Keep an event that arrived in a long poll's place (12.3).

        Discarding it would reintroduce the exception loss RTE exists to
        avoid. Callers collect these with drain_rte_events().
        """
        payload = self._strip(raw)
        code = payload[1]
        self._pending_rte_events.append(
            models.RealTimeEvent(
                code=code,
                description=describe_exception(code),
                data=bytes(payload[2:]),
                fields=decode_rte_event_fields(code, bytes(payload[2:])),
                # Stamped HERE, where the bytes came off the wire. The
                # caller drains these at the end of its cycle, which on a
                # full Table C-7 sweep is up to a minute later and identical
                # for every event in the batch.
                arrived_at=datetime.now(timezone.utc).isoformat(),
            )
        )

    def drain_rte_events(self) -> list:
        """Events that pre-empted a long poll since the last call.

        A poll loop must drain these or they accumulate: they are real
        exceptions that happened to arrive while a long poll was in flight,
        and they will not be delivered again.
        """
        events, self._pending_rte_events = self._pending_rte_events, []
        return events

    def enable_real_time_events(self, enable: bool = True) -> None:
        """LP 0x0E (Table 12.1) -- turn real time event reporting on or off.

        This is a real state change, and a wide one. Section 12.5: once RTE
        is on, "gaming machines no longer report exceptions as single byte
        codes" -- every exception arrives as address, FF, code, data, CRC.
        So after enabling, poll with general_poll_rte(); general_poll() reads
        exactly one byte and will mis-frame everything. Section 12.3 also
        lets a pending event pre-empt a long poll's own response, and 12.4
        requires the host to treat that as a NACK and re-queue the poll --
        which this client does not yet do, so expect long polls to need
        retrying while RTE is on and events are flowing.

        Recovery if it is enabled by accident: call this with enable=False,
        or power cycle. Section 12 opens by requiring machines to "default
        to the polling and response structure detailed in Sections 2 and 3
        on initial power up".

        What RTE buys, concretely: the four exceptions that are only ever
        sent in this mode (reel stops, cards held, draw-card requests,
        coin/credit wagered), a poll rate that may rise to 40ms (12.2), and
        -- the one that usually decides it -- data attached to the events
        themselves. Game start carries the total coin in meter *after* the
        wager (12.5.3), so a session's wager can be reconciled from the
        boundary events alone rather than from separate meter reads.

        Returning normally means the machine ACKed per Table 7.4b; it raises
        SASCommandNackedError on a NACK.
        """
        poll = LongPoll.ENABLE_DISABLE_REAL_TIME_EVENTS
        command_and_data = bytes([poll, 0x01 if enable else 0x00])
        frame = build_command(self.address, command_and_data, crc_required=self._crc_required(poll))
        raw = self._exchange_fixed(frame, response_length=1, timeout=self.timeout)
        self._check_enable_disable_ack(raw)
        # Only after the machine has ACKed: until then its response format has
        # not changed, and flipping early would mis-frame the very next poll.
        self._rte_active = enable

    def general_poll_rte(self) -> models.RealTimeEvent | None:
        """General poll while the machine is in RTE mode (see
        enable_real_time_events). Returns None for no activity.

        None is the idle case, not an error: section 12.6 says a machine in
        this mode does not report codes 00 or 1F at all, and that "no
        activity is implied when the gaming machine does not send a real
        time event".
        """
        raw = self.transport.general_poll_rte(
            self.address, timeout=self.timeout, data_len_for=rte_data_length
        )
        if not raw:
            return None
        if len(raw) == 3 and raw[1] != RTE_EVENT_IDENTIFIER:
            # Section 12.7: a ROM signature response omits the FF identifier.
            raise SASError(
                f"expected a real time event (identifier 0xFF) but got "
                f"{raw.hex(' ').upper()} -- per section 12.7 this is how a ROM "
                f"signature response is distinguished from an event"
            )
        payload = self._strip(raw)
        code = payload[1]
        data = bytes(payload[2:])
        return models.RealTimeEvent(
            code=code,
            description=describe_exception(code),
            data=data,
            fields=decode_rte_event_fields(code, data),
        )

    def send_shutdown(self) -> None:
        """LP 0x01 (§7.4.1) -- makes the gaming machine unplayable ("lock
        out play"). Not necessarily immediate on an active machine: per
        §7.4.1 it first finishes the current game cycle (including any
        double-up and pending bonus/handpay), then disables itself; an
        idle machine disables immediately except for cash-out and
        change/attendant. Returning normally only means the machine
        *accepted* the command (Table 7.4b's ACK) -- not that it has
        finished disabling itself yet. Raises SASCommandNackedError if
        the machine rejects the command outright (bad CRC/data).
        """
        poll = LongPoll.SHUTDOWN
        frame = build_command(self.address, bytes([poll]), crc_required=self._crc_required(poll))
        raw = self._exchange_fixed(frame, response_length=1, timeout=self.timeout)
        self._check_enable_disable_ack(raw)

    def send_startup(self) -> None:
        """LP 0x02 (Table 7.4a/7.4b) -- re-enables a machine previously
        disabled (by send_shutdown() or any other means). See
        send_shutdown()'s docstring for the ACK/NACK semantics.
        """
        poll = LongPoll.STARTUP
        frame = build_command(self.address, bytes([poll]), crc_required=self._crc_required(poll))
        raw = self._exchange_fixed(frame, response_length=1, timeout=self.timeout)
        self._check_enable_disable_ack(raw)

    def _check_enable_disable_ack(self, raw: bytes) -> None:
        """Table 7.4b's response shape, shared by every §7.4 enable/disable
        long poll: a bare single address byte, no command echo and no CRC
        -- the polled address itself for ACK, or that same address ORed
        with 0x80 for NACK. Distinct from a plain address mismatch (an
        entirely different address responding, e.g. a bus/wiring fault),
        which still raises SASAddressMismatchError.
        """
        responder = raw[0] & 0x7F
        if responder != self.address:
            raise SASAddressMismatchError(expected=self.address, actual=raw[0])
        if raw[0] & 0x80:
            raise SASCommandNackedError(self.address)

    # -- Single-meter reads (Table 7.1 / Appendix B) -------------------------

    def send_meter(self, poll: LongPoll) -> int:
        """Read one meter with a Table-7.1-style single-meter long poll —
        a bare address+command request, response is just the BCD value
        (see constants.SIMPLE_METER_WIDTH_BCD for the covered codes and
        their widths). Individually redundant with send_meters_10_through_15()
        for the six meters it overlaps, but each of these is a real,
        addressable code in its own right.
        """
        width = SIMPLE_METER_WIDTH_BCD.get(poll)
        if width is None:
            raise SASError(f"{poll!r} is not a simple single-meter poll — see SIMPLE_METER_WIDTH_BCD")
        frame = build_command(self.address, bytes([poll]), crc_required=self._crc_required(poll))
        raw = self._exchange_fixed(frame, response_length=1 + 1 + width + 2, timeout=self.timeout)
        payload = self._strip(raw)
        return decode_bcd(payload[1:1 + width])

    def send_games_since_power_up_and_door_closure(self) -> models.GamesSincePowerUpAndDoorClosure:
        poll = LongPoll.SEND_GAMES_SINCE_POWER_UP_AND_DOOR_CLOSURE
        frame = build_command(self.address, bytes([poll]), crc_required=self._crc_required(poll))
        raw = self._exchange_fixed(frame, response_length=8, timeout=self.timeout)
        payload = self._strip(raw)
        return models.GamesSincePowerUpAndDoorClosure(
            games_since_power_up=decode_bcd(payload[1:3]),
            games_since_door_closure=decode_bcd(payload[3:5]),
        )

    def send_meters_11_through_15(self) -> models.Meters11Through15:
        """Long poll 0x19 (Table 7.2b) — the real "meters 11 through 15".
        Strictly a subset of send_meters_10_through_15()'s response (same
        five fields minus cancelled credits); kept because 0x19 is a real,
        independently addressable code, not because it adds information.
        """
        poll = LongPoll.SEND_METERS_11_THROUGH_15
        frame = build_command(self.address, bytes([poll]), crc_required=self._crc_required(poll))
        raw = self._exchange_fixed(frame, response_length=24, timeout=self.timeout)
        payload = self._strip(raw)
        return models.Meters11Through15(
            total_coin_in=decode_bcd(payload[1:5]),
            total_coin_out=decode_bcd(payload[5:9]),
            total_drop=decode_bcd(payload[9:13]),
            total_jackpot=decode_bcd(payload[13:17]),
            games_played=decode_bcd(payload[17:21]),
        )

    def send_handpay_information(self) -> models.HandpayInformation:
        poll = LongPoll.HANDPAY_INFORMATION
        frame = build_command(self.address, bytes([poll]), crc_required=self._crc_required(poll))
        raw = self._exchange_fixed(frame, response_length=24, timeout=self.timeout)
        payload = self._strip(raw)
        return models.HandpayInformation(
            progressive_group=payload[1],
            level=payload[2],
            amount=decode_bcd(payload[3:8]),
            partial_pay=decode_bcd(payload[8:10]),
            reset_id=payload[10],
        )

    def send_total_bill_meters(self) -> models.BillMeters:
        poll = LongPoll.TOTAL_BILL_METERS
        frame = build_command(self.address, bytes([poll]), crc_required=self._crc_required(poll))
        raw = self._exchange_fixed(frame, response_length=28, timeout=self.timeout)
        payload = self._strip(raw)
        return models.BillMeters(
            bills_1=decode_bcd(payload[1:5]),
            bills_5=decode_bcd(payload[5:9]),
            bills_10=decode_bcd(payload[9:13]),
            bills_20=decode_bcd(payload[13:17]),
            bills_50=decode_bcd(payload[17:21]),
            bills_100=decode_bcd(payload[21:25]),
        )

    def send_total_hand_paid_cancelled_credits(self, game_number: int = 0) -> int:
        poll = LongPoll.SEND_TOTAL_HAND_PAID_CANCELLED_CREDITS
        command_and_data = bytes([poll]) + encode_bcd(game_number, 2)
        frame = build_command(self.address, command_and_data, crc_required=self._crc_required(poll))
        raw = self._exchange_fixed(frame, response_length=10, timeout=self.timeout)
        payload = self._strip(raw)
        return decode_bcd(payload[3:7])

    def send_cash_out_ticket_information(self) -> models.CashOutTicketInfo:
        poll = LongPoll.SEND_CASH_OUT_TICKET_INFORMATION
        frame = build_command(self.address, bytes([poll]), crc_required=self._crc_required(poll))
        raw = self._exchange_fixed(frame, response_length=13, timeout=self.timeout)
        payload = self._strip(raw)
        # THIS FIELD IS THE VALIDATION NUMBER, NOT THE PRINTED TICKET NUMBER.
        #
        # Table 15.5 names it "Validation number -- Standard validation
        # number (calculated by the gaming machine)", 4 BCD. It is NOT the
        # 0001-9999 sequence printed on the ticket, which lives in LP 0x4D
        # (Table 15.13b) and is a different quantity entirely. This model
        # called it ticket_number until 2026-11-17; a host joining the two
        # on name would have joined a machine-calculated validation number
        # to a print sequence that rolls over every 9999 tickets.
        return models.CashOutTicketInfo(
            validation_number=decode_bcd(payload[1:5]),
            amount_cents=decode_bcd(payload[5:10]),
        )

    def send_current_hopper_status(self) -> models.HopperStatus:
        poll = LongPoll.SEND_CURRENT_HOPPER_STATUS
        frame = build_command(self.address, bytes([poll]), crc_required=self._crc_required(poll))
        raw = self._exchange_length_prefixed(frame, timeout=self.timeout)
        payload = self._strip(raw)
        length = payload[1]
        level = decode_bcd(payload[4:8]) if length == 6 else None
        return models.HopperStatus(status=payload[2], percent_full=payload[3], level=level)

    def send_last_accepted_bill_information(self) -> models.LastAcceptedBillInfo:
        """LP 0x48 (§7.11). Reports only the single most-recently-accepted
        bill -- the machine keeps no history, so poll promptly after a bill
        exception if you need every bill, not just the latest. All fields
        are zero if the machine has never accepted a bill. Some older
        machines that don't send exception 0x4F may not support this poll
        at all; the spec leaves detecting that to the host (a SASError from
        this call, e.g. a timeout, is the signal).
        """
        poll = LongPoll.SEND_LAST_ACCEPTED_BILL_INFORMATION
        frame = build_command(self.address, bytes([poll]), crc_required=self._crc_required(poll))
        raw = self._exchange_fixed(frame, response_length=10, timeout=self.timeout)
        payload = self._strip(raw)
        return models.LastAcceptedBillInfo(
            country_code=decode_bcd(payload[1:2]),
            denomination_code=decode_bcd(payload[2:3]),
            bill_meter=decode_bcd(payload[3:7]),
        )

    def send_validation_meters(self, validation_type: int) -> models.ValidationMeters:
        """LP 0x50 (§15.13), for one validation type at a time -- see
        constants.ValidationType for the 12 known codes (Table 15.13c).
        Explicitly redundant with MeterCode 0x80+ in Table C-7 per the
        spec's own note; polling both independently is a deliberate
        cross-check, not waste (see sql_poll_logger.py's module docstring).
        """
        poll = LongPoll.SEND_VALIDATION_METERS
        command_and_data = bytes([poll, validation_type])
        frame = build_command(self.address, command_and_data, crc_required=self._crc_required(poll))
        raw = self._exchange_fixed(frame, response_length=14, timeout=self.timeout)
        payload = self._strip(raw)
        return models.ValidationMeters(
            validation_type=payload[1],
            total_validations=decode_bcd(payload[2:6]),
            cumulative_amount_cents=decode_bcd(payload[6:11]),
        )

    def send_game_n_meters(self, game_number: int = 0) -> models.GameNMeters:
        poll = LongPoll.SEND_GAME_N_METERS
        command_and_data = bytes([poll]) + encode_bcd(game_number, 2)
        frame = build_command(self.address, command_and_data, crc_required=self._crc_required(poll))
        raw = self._exchange_fixed(frame, response_length=22, timeout=self.timeout)
        payload = self._strip(raw)
        return models.GameNMeters(
            game_number=decode_bcd(payload[1:3]),
            total_coin_in=decode_bcd(payload[3:7]),
            total_coin_out=decode_bcd(payload[7:11]),
            total_jackpot=decode_bcd(payload[11:15]),
            games_played=decode_bcd(payload[15:19]),
        )

    def send_game_n_configuration(self, game_number: int = 0) -> models.GameNConfiguration:
        poll = LongPoll.SEND_GAME_N_CONFIGURATION
        command_and_data = bytes([poll]) + encode_bcd(game_number, 2)
        frame = build_command(self.address, command_and_data, crc_required=self._crc_required(poll))
        raw = self._exchange_fixed(frame, response_length=26, timeout=self.timeout)
        payload = self._strip(raw)
        return models.GameNConfiguration(
            game_number=decode_bcd(payload[1:3]),
            game_id=payload[3:5].decode("ascii"),
            additional_id=payload[5:8].decode("ascii"),
            denomination=payload[8],
            max_bet=payload[9],
            progressive_group=payload[10],
            game_options=decode_binary_le(payload[11:13]),
            paytable_id=payload[13:19].decode("ascii"),
            base_percentage=payload[19:23].decode("ascii"),
        )

    def send_selected_game_number(self) -> int:
        return self.send_meter(LongPoll.SEND_SELECTED_GAME_NUMBER)

    def send_enabled_game_numbers(self) -> list[int]:
        poll = LongPoll.SEND_ENABLED_GAME_NUMBERS
        frame = build_command(self.address, bytes([poll]), crc_required=self._crc_required(poll))
        raw = self._exchange_length_prefixed(frame, timeout=self.timeout)
        payload = self._strip(raw)
        length = payload[1]
        data = payload[2:2 + length]
        num_games = data[0]
        games = []
        idx = 1
        for _ in range(num_games):
            games.append(decode_bcd(data[idx:idx + 2]))
            idx += 2
        return games

    def send_current_date_and_time(self) -> models.CurrentDateTime:
        poll = LongPoll.SEND_CURRENT_DATE_AND_TIME
        frame = build_command(self.address, bytes([poll]), crc_required=self._crc_required(poll))
        raw = self._exchange_fixed(frame, response_length=11, timeout=self.timeout)
        payload = self._strip(raw)
        return models.CurrentDateTime(
            date=f"{decode_bcd(payload[1:5]):08d}",
            time=f"{decode_bcd(payload[5:8]):06d}",
        )

    def send_physical_reel_stop_information(self) -> bytes:
        poll = LongPoll.SEND_PHYSICAL_REEL_STOP_INFORMATION
        frame = build_command(self.address, bytes([poll]), crc_required=self._crc_required(poll))
        raw = self._exchange_fixed(frame, response_length=13, timeout=self.timeout)
        payload = self._strip(raw)
        return bytes(payload[1:10])

    def send_token_denomination(self) -> int:
        poll = LongPoll.SEND_TOKEN_DENOMINATION
        frame = build_command(self.address, bytes([poll]), crc_required=self._crc_required(poll))
        raw = self._exchange_fixed(frame, response_length=5, timeout=self.timeout)
        payload = self._strip(raw)
        return payload[1]

    def send_wager_category_information(self, game_number: int = 0, wager_category: int = 0) -> models.WagerCategoryInfo:
        poll = LongPoll.SEND_WAGER_CATEGORY_INFORMATION
        command_and_data = bytes([poll]) + encode_bcd(game_number, 2) + encode_bcd(wager_category, 2)
        frame = build_command(self.address, command_and_data, crc_required=self._crc_required(poll))
        raw = self._exchange_length_prefixed(frame, timeout=self.timeout)
        payload = self._strip(raw)
        data = payload[2:2 + payload[1]]
        payback_percentage = data[4:8].decode("ascii")
        coin_in_size = data[8]
        coin_in_meter = decode_bcd(data[9:9 + coin_in_size]) if coin_in_size else 0
        return models.WagerCategoryInfo(
            payback_percentage=payback_percentage,
            coin_in_meter=coin_in_meter,
            coin_in_meter_size=coin_in_size,
        )

    def send_extended_game_n_information(self, game_number: int = 0) -> models.ExtendedGameNInfo:
        poll = LongPoll.SEND_EXTENDED_GAME_N_INFORMATION
        command_and_data = bytes([poll]) + encode_bcd(game_number, 2)
        frame = build_command(self.address, command_and_data, crc_required=self._crc_required(poll))
        raw = self._exchange_length_prefixed(frame, timeout=self.timeout)
        payload = self._strip(raw)
        data = payload[2:2 + payload[1]]
        resp_game_number = decode_bcd(data[0:2])
        max_bet = decode_bcd(data[2:4])
        progressive_group = data[4]
        progressive_levels = decode_binary_le(data[5:9])
        idx = 9
        name_len = data[idx]
        idx += 1
        game_name = data[idx:idx + name_len].decode("ascii")
        idx += name_len
        paytable_len = data[idx]
        idx += 1
        paytable_name = data[idx:idx + paytable_len].decode("ascii")
        idx += paytable_len
        wager_categories = decode_bcd(data[idx:idx + 2])
        return models.ExtendedGameNInfo(
            game_number=resp_game_number,
            max_bet=max_bet,
            progressive_group=progressive_group,
            progressive_levels=progressive_levels,
            game_name=game_name,
            paytable_name=paytable_name,
            wager_categories=wager_categories,
        )

    # -- Meters (0x0F / 0x1C, Table 7.2a / 7.2c) ----------------------------

    def send_meters_10_through_15(self) -> models.BasicMeters:
        poll = LongPoll.SEND_METERS_10_THROUGH_15
        frame = build_command(self.address, bytes([poll]), crc_required=self._crc_required(poll))
        raw = self._exchange_fixed(frame, response_length=28, timeout=self.timeout)
        payload = self._strip(raw)
        return models.BasicMeters(
            total_cancelled_credits=decode_bcd(payload[1:5]),
            total_coin_in=decode_bcd(payload[5:9]),
            total_coin_out=decode_bcd(payload[9:13]),
            total_drop=decode_bcd(payload[13:17]),
            total_jackpot=decode_bcd(payload[17:21]),
            games_played=decode_bcd(payload[21:25]),
        )

    def send_extended_meters_group(self) -> models.ExtendedMeters:
        """Long poll 0x1C (Table 7.2c, "Send meters") — NOT the same as
        Table 7.2b's actual "Send meters 11 through 15" (0x19, a smaller,
        5-field response — see send_meters_11_through_15() below). This
        method used to be misnamed after that other table; the wire code
        and parsing were always correct, only the name was borrowed from
        the wrong one.
        """
        poll = LongPoll.SEND_METERS_EXTENDED_GROUP
        frame = build_command(self.address, bytes([poll]), crc_required=self._crc_required(poll))
        raw = self._exchange_fixed(frame, response_length=36, timeout=self.timeout)
        payload = self._strip(raw)
        return models.ExtendedMeters(
            total_coin_in=decode_bcd(payload[1:5]),
            total_coin_out=decode_bcd(payload[5:9]),
            total_drop=decode_bcd(payload[9:13]),
            total_jackpot=decode_bcd(payload[13:17]),
            games_played=decode_bcd(payload[17:21]),
            games_won=decode_bcd(payload[21:25]),
            slot_door_opened=decode_bcd(payload[25:29]),
            power_reset=decode_bcd(payload[29:33]),
        )

    # -- Selected meters (0x2F, Table 7.3a/7.3b) -----------------------------

    def send_selected_meters(self, meter_codes: list[int], *, game_number: int = 0) -> models.SelectedMeters:
        """Read up to 10 meters by code in one poll. Unlike LP 6F, LP 2F's
        response has no per-meter size byte (§7.3), so every code in
        ``meter_codes`` must be one this client knows the size of — see
        ``constants.METER_CODE_SIZES_BCD`` / ``constants.MeterCode``. This is
        the only way to reach ticket meters (e.g. Cashable Tickets In,
        MeterCode.CASHABLE_TICKET_IN_CENTS/_QUANTITY) — LP 0x0F/0x1C cannot
        report them at all (Table 7.2a/7.2c only cover the six core meters).
        """
        if not 1 <= len(meter_codes) <= 10:
            raise SASError(f"send_selected_meters takes 1-10 meter codes, got {len(meter_codes)}")
        unknown = [c for c in meter_codes if c not in METER_CODE_SIZES_BCD]
        if unknown:
            raise SASEncodingError(
                f"unknown meter code(s) {[hex(c) for c in unknown]} — "
                "add their Table C-7 size to METER_CODE_SIZES_BCD before requesting them"
            )

        poll = LongPoll.SEND_SELECTED_METERS
        body = encode_bcd(game_number, 2) + bytes(meter_codes)
        command_and_data = bytes([poll]) + bytes([len(body)]) + body
        frame = build_command(self.address, command_and_data, crc_required=self._crc_required(poll))
        raw = self._exchange_length_prefixed(frame, timeout=self.timeout)
        payload = self._strip(raw)

        length = payload[1]
        data = payload[2:2 + length]
        resp_game_number = decode_bcd(data[0:2])
        meters: dict[int, int] = {}
        idx = 2
        while idx < len(data):
            code = data[idx]
            idx += 1
            size = METER_CODE_SIZES_BCD.get(code)
            if size is None:
                # A code we didn't ask for, or whose size we don't know —
                # can't tell where the next code/value pair starts either.
                raise SASEncodingError(f"response contains unrecognised meter code 0x{code:02X}")
            meters[code] = decode_bcd(data[idx:idx + size])
            idx += size
        return models.SelectedMeters(game_number=resp_game_number, meters=meters)

    # -- Extended meters (0x6F, Table 7.21a/7.21b) ---------------------------

    def send_extended_meters(self, meter_codes: list[int], *, game_number: int = 0) -> models.SelectedMeters:
        """Read up to 12 meters by code in one poll. Unlike LP 2F, each meter
        in the response carries its own size byte (§7.21), so — unlike
        send_selected_meters() — any meter code from Table C-7 works here,
        not just ones this client has a size table for.
        """
        return self._send_extended_meters(LongPoll.SEND_EXTENDED_METERS, meter_codes, game_number=game_number)

    def send_extended_meters_alternate(self, meter_codes: list[int], *, game_number: int = 0) -> models.SelectedMeters:
        """Identical wire shape to send_extended_meters() (0x6F) but sent as
        0xAF instead — the spec provides two codes for the same data purely
        so consecutive polls can each get their own implied ACK (§7.21:
        "Two different long poll codes can be used to access the exact same
        meter data... to allow a host to perform consecutive meter polls
        and still provide a proper implied acknowledgement").
        """
        return self._send_extended_meters(
            LongPoll.SEND_EXTENDED_METERS_ALTERNATE, meter_codes, game_number=game_number
        )

    def _send_extended_meters(
        self, poll: LongPoll, meter_codes: list[int], *, game_number: int = 0
    ) -> models.SelectedMeters:
        if not 1 <= len(meter_codes) <= 12:
            raise SASError(f"send_extended_meters takes 1-12 meter codes, got {len(meter_codes)}")

        body = encode_bcd(game_number, 2)
        for code in meter_codes:
            body += encode_binary_le(code, 2)
        command_and_data = bytes([poll]) + bytes([len(body)]) + body
        frame = build_command(self.address, command_and_data, crc_required=self._crc_required(poll))
        raw = self._exchange_length_prefixed(frame, timeout=self.timeout)
        payload = self._strip(raw)

        length = payload[1]
        data = payload[2:2 + length]
        resp_game_number = decode_bcd(data[0:2])
        meters: dict[int, int] = {}
        # THE SIZE BYTE IS THE METER'S CAPACITY, AND IT WAS BEING DISCARDED.
        #
        # §7.21: the size "implies the maximum number of digits in the meter,
        # i.e. meter rollover ... A meter that rolls over at 99,999,999 ...
        # would therefore always have a size byte of 04 ... A meter with a
        # maximum capacity of 12 digits would always have a size byte of 06."
        #
        # So the rollover modulus is 10 ** (2 * size), per meter, declared by
        # the machine -- not the constant 100,000,000 a host might assume. It
        # was parsed to decode the value and then dropped, so nothing
        # downstream could know the width, and a rollover correction applied
        # at eight digits to a wider meter is wrong by orders of magnitude.
        sizes: dict[int, int] = {}
        idx = 2
        while idx < len(data):
            code = decode_binary_le(data[idx:idx + 2])
            idx += 2
            size = data[idx]
            idx += 1
            if size == 0:
                continue  # unsupported meter: code + size=0, no value bytes (§7.21)
            meters[code] = decode_bcd(data[idx:idx + size])
            sizes[code] = size
            idx += size
        return models.SelectedMeters(game_number=resp_game_number, meters=meters,
                                     sizes=sizes)

    # -- Secure enhanced validation ID (0x4C, Table 15.6a/15.6b) -------------

    def set_secure_enhanced_validation_id(
        self, machine_id: int = 0, sequence_number: int = 0
    ) -> models.EnhancedValidationId:
        """Set (or, with machine_id=0, read back) the machine's secure
        enhanced validation ID and starting sequence number. Commissioning
        only — see §15.6.
        """
        poll = LongPoll.SET_SECURE_ENHANCED_VALIDATION_ID
        command_and_data = bytes([poll]) + encode_binary_le(machine_id, 3) + encode_binary_le(sequence_number, 3)
        frame = build_command(self.address, command_and_data, crc_required=self._crc_required(poll))
        # The read-back form (machine_id=0) answers with the request's own
        # bytes, so the loopback guard cannot run here. See
        # SASTransport._check_not_our_own_frame().
        raw = self._exchange_fixed(frame, response_length=10, timeout=self.timeout,
                                   allow_echo_response=True)
        payload = self._strip(raw)
        return models.EnhancedValidationId(
            machine_id=decode_binary_le(payload[1:4]),
            sequence_number=decode_binary_le(payload[4:7]),
        )

    # -- Enhanced validation information / ticket-out history (0x4D, Table 15.10a/15.10b) --

    def send_enhanced_validation_information(self, function_code: int = 0xFF) -> models.EnhancedValidationInfo:
        """Read one ticket-out record from the machine's own buffer —
        function_code 0x00 returns the next unread record and marks it read,
        0x01-0x1F reads buffer index n directly, 0xFF (the default here)
        peeks at the next unread record without marking it read. This is the
        multi-record buffer walk boot reconciliation depends on (§5.6): walk
        indices 0x01-0x1F to read the whole buffer without disturbing the
        unread/read state (see Appendix A — LP 7B does NOT do this; it's a
        status/config poll, not a history read).
        """
        poll = LongPoll.SEND_ENHANCED_VALIDATION_INFORMATION
        command_and_data = bytes([poll, function_code])
        frame = build_command(self.address, command_and_data, crc_required=self._crc_required(poll))
        raw = self._exchange_fixed(frame, response_length=35, timeout=self.timeout)
        payload = self._strip(raw)
        return models.EnhancedValidationInfo(
            validation_type=payload[1],
            index_number=payload[2],
            date=f"{decode_bcd(payload[3:7]):08d}",
            time=f"{decode_bcd(payload[7:10]):06d}",
            validation_number=decode_bcd(payload[10:18]),
            amount_cents=decode_bcd(payload[18:23]),
            # FFFF IS "NO TICKET", NOT TICKET 65535 (Table 15.13b).
            #
            # The spec: "The sequential number printed on the ticket, starts
            # at 0001, rolls over from 9999 to 0000 (FFFF for validations
            # with no ticket)". A handpay or a jackpot receipt validated
            # without printing carries FFFF, and decoding it as an integer
            # stored a ticket number of 65535 against a record that never had
            # a ticket -- a value a host could neither look up nor recognise
            # as absent. None says absent, which is what the field means.
            ticket_number=(None if decode_binary_le(payload[23:25]) == 0xFFFF
                           else decode_binary_le(payload[23:25])),
            validation_system_id=decode_bcd(payload[25:26]),
            expiration=f"{decode_bcd(payload[26:30]):08d}",
            pool_id=decode_binary_le(payload[30:32]),
        )

    # -- Extended validation status (0x7B, Table 15.2a/15.2b) ----------------

    def extended_validation_status(
        self,
        *,
        control_mask: int = 0x0000,
        status_bit_control_states: int = 0x0000,
        cashable_ticket_expiration_days: int = 0,
        restricted_ticket_expiration_days: int = 0,
    ) -> models.ExtendedValidationStatus:
        """Inquire (all-defaults call) or set validation/ticket-printing
        parameters. A 0 control_mask bit leaves that function's current
        state untouched (§15.2) — the all-defaults call is a pure status
        read. Not a history read: this cannot walk the ticket-out buffer —
        see send_enhanced_validation_information() (LP 4D) for that.
        """
        poll = LongPoll.EXTENDED_VALIDATION_STATUS
        body = encode_binary_le(control_mask, 2)
        body += encode_binary_le(status_bit_control_states, 2)
        body += encode_bcd(cashable_ticket_expiration_days, 2)
        body += encode_bcd(restricted_ticket_expiration_days, 2)
        command_and_data = bytes([poll]) + bytes([len(body)]) + body
        frame = build_command(self.address, command_and_data, crc_required=self._crc_required(poll))
        raw = self._exchange_length_prefixed(frame, timeout=self.timeout)
        payload = self._strip(raw)
        return models.ExtendedValidationStatus(
            asset_number=decode_binary_le(payload[2:6]),
            status_bits=decode_binary_le(payload[6:8]),
            cashable_ticket_expiration_days=decode_bcd(payload[8:10]),
            restricted_ticket_expiration_days=decode_bcd(payload[10:12]),
        )

    # -- Gaming machine ID (0x1F, Table 7.10) -------------------------------

    def send_gaming_machine_id(self) -> models.GamingMachineInfo:
        poll = LongPoll.SEND_GAMING_MACHINE_ID
        frame = build_command(self.address, bytes([poll]), crc_required=self._crc_required(poll))
        raw = self._exchange_fixed(frame, response_length=24, timeout=self.timeout)
        payload = self._strip(raw)
        return models.GamingMachineInfo(
            game_id=payload[1:3].decode("ascii"),
            additional_id=payload[3:6].decode("ascii"),
            # BUG FIX vs legacy: denomination is a single scalar byte. Legacy did
            # bytearray(data[6]), and bytearray(int) allocates a zero-filled
            # buffer of that many bytes rather than wrapping the byte's value.
            denomination=payload[6],
            max_bet=payload[7],
            progressive_group=payload[8],
            # BUG FIX vs legacy: "game options" is a multi-byte *binary* field.
            # Section 2.2.3: binary fields are transmitted LSB-first, unlike
            # BCD/ASCII (MSB-first). Legacy hexlified this without reordering.
            game_options=decode_binary_le(payload[9:11]),
            paytable_id=payload[11:17].decode("ascii"),
            base_percentage=payload[17:21].decode("ascii"),
        )

    # -- SAS version and serial number (0x54, Table 7.15) --------------------

    def send_sas_version_and_serial(self) -> models.SASVersionInfo:
        """The closest thing SAS has to an actual "what version are you"
        query — useful for commissioning against a fleet that isn't all on
        the same SAS revision (see the commissioning tool in this repo).
        """
        poll = LongPoll.SEND_SAS_VERSION_AND_SERIAL
        frame = build_command(self.address, bytes([poll]), crc_required=self._crc_required(poll))
        raw = self._exchange_length_prefixed(frame, timeout=self.timeout)
        payload = self._strip(raw)
        length = payload[1]
        return models.SASVersionInfo(
            sas_version=payload[2:5].decode("ascii"),
            serial_number=payload[5:2 + length].decode("ascii"),
        )

    # -- Enabled features (0xA0, Table 7.14a-e) -----------------------------

    def send_enabled_features(self, game_number: int = 0) -> models.EnabledFeatures:
        poll = LongPoll.SEND_ENABLED_FEATURES
        command_and_data = bytes([poll]) + encode_bcd(game_number, 2)
        frame = build_command(self.address, command_and_data, crc_required=self._crc_required(poll))
        raw = self._exchange_fixed(frame, response_length=12, timeout=self.timeout)
        payload = self._strip(raw)
        features1 = payload[3]
        features2 = payload[4]
        features3 = payload[5]
        return models.EnabledFeatures(
            game_number=decode_bcd(payload[1:3]),
            jackpot_multiplier=bool(features1 & 0b00000001),
            aft_bonus_awards=bool(features1 & 0b00000010),
            legacy_bonus_awards=bool(features1 & 0b00000100),
            tournament=bool(features1 & 0b00001000),
            validation_extensions=bool(features1 & 0b00010000),
            # BUG FIX vs legacy: `data[3]&0b01100000>>5` is parsed by Python as
            # `data[3] & (0b01100000 >> 5)` because `>>` binds tighter than `&`,
            # which reads the wrong two bits entirely. Needs explicit grouping.
            validation_style=(features1 & 0b01100000) >> 5,
            ticket_redemption=bool(features1 & 0b10000000),
            # Table 7.14d
            meter_model=features2 & 0b00000011,
            tickets_in_total_drop=bool(features2 & 0b00000100),
            extended_meters=bool(features2 & 0b00001000),
            component_authentication=bool(features2 & 0b00010000),
            advanced_funds_transfer=bool(features2 & 0b01000000),
            multi_denom_extensions=bool(features2 & 0b10000000),
            # Table 7.14e
            max_polling_rate_40ms=bool(features3 & 0b00000001),
            multiple_sas_progressive_win_reporting=bool(features3 & 0b00000010),
        )

    # -- AFT register gaming machine (0x73, Table 8.1a/8.1b) ----------------

    def aft_register_gaming_machine(
        self,
        registration_code: int = 0xFF,
        asset_number: int = 0,
        registration_key: bytes = bytes(20),
        pos_id: int = 0,
    ) -> models.AftRegistrationStatus:
        poll = LongPoll.AFT_REGISTER_GAMING_MACHINE
        if registration_code in (0xFF, 0x80):
            command_and_data = bytes([poll, 0x01, registration_code])
        else:
            if len(registration_key) != 20:
                raise SASError("registration_key must be exactly 20 bytes")
            command_and_data = (
                bytes([poll, 0x1D, registration_code])
                + encode_binary_le(asset_number, 4)
                + registration_key
                + encode_binary_le(pos_id, 4)
            )
        frame = build_command(self.address, command_and_data, crc_required=self._crc_required(poll))
        raw = self._exchange_length_prefixed(frame, timeout=self.timeout)
        payload = self._strip(raw)
        return models.AftRegistrationStatus(
            registration_status=payload[2],
            asset_number=decode_binary_le(payload[3:7]),
            registration_key=bytes(payload[7:27]),
            pos_id=decode_binary_le(payload[27:31]),
        )

    # -- AFT game lock and status request (0x74, Table 8.2a/8.2b) -----------

    def aft_game_lock_and_status_request(
        self, lock_code: int = 0xFF, transfer_condition: int = 0x00, lock_timeout: int = 0
    ) -> models.AftLockStatus:
        poll = LongPoll.AFT_GAME_LOCK_AND_STATUS
        command_and_data = bytes([poll, lock_code, transfer_condition])
        command_and_data += encode_bcd(lock_timeout, 2)
        frame = build_command(self.address, command_and_data, crc_required=self._crc_required(poll))
        raw = self._exchange_length_prefixed(frame, timeout=self.timeout)
        payload = self._strip(raw)
        return models.AftLockStatus(
            asset_number=decode_binary_le(payload[2:6]),
            game_lock_status=payload[6],
            available_transfers=payload[7],
            host_cashout_status=payload[8],
            aft_status=payload[9],
            max_buffer_index=payload[10],
            current_cashable_amount=decode_bcd(payload[11:16]),
            current_restricted_amount=decode_bcd(payload[16:21]),
            current_non_restricted_amount=decode_bcd(payload[21:26]),
            # BUG FIX vs legacy: this 5-byte field was missing entirely, which
            # shifted every field after it — restricted_expiration and
            # restricted_pool_id in legacy actually read *these* bytes, and the
            # real trailing fields were silently dropped.
            gaming_machine_transfer_limit=decode_bcd(payload[26:31]),
            restricted_expiration=decode_bcd(payload[31:35]),
            restricted_pool_id=decode_binary_le(payload[35:37]),
        )

    # -- AFT transfer funds (0x72, Table 8.3a/8.3c) -------------------------

    def aft_transfer_funds(
        self,
        transfer_code: int = 0x00,
        transaction_index: int = 0x00,
        transfer_type: int = 0x00,
        cashable_amount: int = 0,
        restricted_amount: int = 0,
        nonrestricted_amount: int = 0,
        transfer_flags: int = 0x00,
        asset_number: int = 0,
        registration_key: bytes = bytes(20),
        transaction_id: str = "",
        expiration: int = 0,
        pool_id: int = 0,
        receipt_data: bytes = b"",
    ) -> models.AftTransferResult:
        if len(registration_key) != 20:
            raise SASError("registration_key must be exactly 20 bytes")
        transaction_id_bytes = transaction_id.encode("ascii")

        poll = LongPoll.AFT_TRANSFER_FUNDS
        command_and_data = bytes([poll])
        # CORRECTION to an earlier note here, which claimed long poll 0x72 has
        # no lock_timeout field and that legacy's two extra bytes had no place
        # in Table 8.3a. The table does list one, as its final field before the
        # CRC: "Lock timeout 2 BCD ... Only used for Lock After Transfer
        # request." It belongs to transfer flags bit 4 and Section 8.9 (new in
        # 6.02), not to long poll 0x74. This method does not request Lock After
        # Transfer, so it correctly omits the field -- Table 8.3a's length is
        # variable (01-nn) and trailing fields may be left off -- but the
        # omission is a consequence of not using the feature, not of the field
        # not existing. Implementing Lock After Transfer means appending it.
        #
        # The other half of the original note stands: legacy's length byte
        # double-counted transaction_id instead of counting receipt_data, which
        # desyncs framing on a real machine.
        body = bytes([transfer_code, transaction_index, transfer_type])
        body += encode_bcd(cashable_amount, 5)
        body += encode_bcd(restricted_amount, 5)
        body += encode_bcd(nonrestricted_amount, 5)
        body += bytes([transfer_flags])
        body += encode_binary_le(asset_number, 4)
        body += registration_key
        body += bytes([len(transaction_id_bytes)]) + transaction_id_bytes
        body += encode_bcd(expiration, 4)
        body += encode_binary_le(pool_id, 2)
        body += bytes([len(receipt_data)]) + receipt_data

        command_and_data += bytes([len(body)]) + body
        frame = build_command(self.address, command_and_data, crc_required=self._crc_required(poll))
        raw = self._exchange_length_prefixed(frame, timeout=self.timeout)
        return self._parse_aft_transfer_response(raw)

    def aft_interrogate_transfer(
        self, transaction_index: int = 0x00, *, acknowledge: bool = True
    ) -> models.AftTransferResult:
        """LP 0x72 interrogation form (Table 8.3b) -- length 02, no body.

        This is what stops a machine nagging. Section 8.8: when a transfer
        that was answered with pending status 40 completes, the machine
        issues exception 69, AFT transfer complete, and "if the host does not
        respond with a proper interrogation poll, the gaming machine must
        reissue exception 69 every 15 seconds until the host polls for and
        acknowledges the completion status". Measured on an EGT Premier:
        15.2 seconds, indefinitely, until this poll is sent.

        That makes this mandatory rather than optional for any host that
        transfers funds -- an unacknowledged completion is a permanent
        15-second beat in the exception stream, and exception 69 is a
        priority exception, so it is delivered ahead of anything queued.

        ``acknowledge=False`` sends transfer code FE instead of FF, which
        Table 8.3b defines as identical "except a response to an FE
        interrogation does not in any way affect the current transfer cycle".
        Use it to read status without acknowledging -- and note it does NOT
        stop the reissue, and that machines without FE support answer with
        transfer status C1, unsupported transfer code.

        ``transaction_index``: 00 is the current or most recent transaction,
        01-7F an absolute history buffer position, 81-FF a relative index.
        """
        poll = LongPoll.AFT_TRANSFER_FUNDS
        command_and_data = bytes([poll, 0x02, 0xFF if acknowledge else 0xFE, transaction_index])
        frame = build_command(self.address, command_and_data, crc_required=self._crc_required(poll))
        raw = self._exchange_length_prefixed(frame, timeout=self.timeout)
        return self._parse_aft_transfer_response(raw)

    def _parse_aft_transfer_response(self, raw: bytes) -> models.AftTransferResult:
        """Table 8.3c, shared by the initiating poll and the interrogation."""
        payload = self._strip(raw)

        # A TRUNCATED RESPONSE IS NOT A CRASH.
        #
        # 2026-11-14T18:49:11, on the operator's live rig, one second
        # after a §8.7 decline went out:
        #
        #   exception 0x6A drained: AFT request for host cashout
        #   Polling stopped: IndexError: index out of range
        #
        # Every field below was read as payload[idx] with no bounds check,
        # so a response shorter than the full Table 8.3c layout took the
        # whole poller down -- and the handler then reported it as "the
        # serial port failed mid-run... the adapter disconnecting", which
        # sent the operator after a cable.
        #
        # §8.3's response is variable length: the trailing meter fields
        # carry their own size bytes and a machine answering a declined or
        # unavailable transfer may stop early. The one field that always
        # matters is transfer_status, at offset 3 -- the reason the
        # transfer did not happen. Crashing before reading it threw away
        # the answer to the question being asked.
        #
        # So every read is bounded and anything past the end stays 0 / "".
        # A short answer now decodes to as much as it carried.
        def u8(i: int) -> int:
            return payload[i] if 0 <= i < len(payload) else 0

        def slice_at(i: int, n: int) -> bytes:
            return payload[i:i + n] if i < len(payload) else b""

        def bcd(i: int, n: int) -> int:
            chunk = slice_at(i, n)
            return decode_bcd(chunk) if len(chunk) == n else 0

        def le(i: int, n: int) -> int:
            chunk = slice_at(i, n)
            return decode_binary_le(chunk) if len(chunk) == n else 0

        idx = 2  # skip command + length
        transaction_buffer_position = u8(idx); idx += 1
        transfer_status = u8(idx); idx += 1
        receipt_status = u8(idx); idx += 1
        transfer_type_resp = u8(idx); idx += 1
        cashable = bcd(idx, 5); idx += 5
        restricted = bcd(idx, 5); idx += 5
        nonrestricted = bcd(idx, 5); idx += 5
        flags = u8(idx); idx += 1
        asset = le(idx, 4); idx += 4
        tid_len = u8(idx); idx += 1
        tid = slice_at(idx, tid_len).decode("ascii", "replace"); idx += tid_len
        tx_date = bcd(idx, 4); idx += 4
        tx_time = bcd(idx, 3); idx += 3
        expiration_val = bcd(idx, 4); idx += 4
        pool = le(idx, 2); idx += 2

        cashable_meter_size = u8(idx); idx += 1
        cashable_meter = bcd(idx, cashable_meter_size); idx += cashable_meter_size
        restricted_meter_size = u8(idx); idx += 1
        restricted_meter = bcd(idx, restricted_meter_size); idx += restricted_meter_size
        nonrestricted_meter_size = u8(idx); idx += 1
        nonrestricted_meter = bcd(idx, nonrestricted_meter_size); idx += nonrestricted_meter_size

        return models.AftTransferResult(
            transaction_buffer_position=transaction_buffer_position,
            transfer_status=transfer_status,
            receipt_status=receipt_status,
            transfer_type=transfer_type_resp,
            cashable_amount=cashable,
            restricted_amount=restricted,
            nonrestricted_amount=nonrestricted,
            transfer_flags=flags,
            asset_number=asset,
            transaction_id=tid,
            transaction_date=f"{tx_date:08d}",
            transaction_time=f"{tx_time:06d}",
            expiration=f"{expiration_val:08d}",
            pool_id=pool,
            cumulative_cashable_meter=cashable_meter,
            cumulative_restricted_meter=restricted_meter,
            cumulative_nonrestricted_meter=nonrestricted_meter,
        )

    # -- Pending cashout information (0x57, Table 15.7a/15.7b) --------------

    def send_pending_cashout_info(self) -> models.PendingCashoutInfo:
        """Read after exception 0x57 (system validation request) — the
        machine is waiting to be told what validation number to print on
        a cashout ticket. Answer with send_validation_number() (LP 58).
        """
        poll = LongPoll.SEND_PENDING_CASHOUT_INFO
        frame = build_command(self.address, bytes([poll]), crc_required=self._crc_required(poll))
        raw = self._exchange_fixed(frame, response_length=10, timeout=self.timeout)
        payload = self._strip(raw)
        return models.PendingCashoutInfo(
            cashout_type=payload[1],
            amount_cents=decode_bcd(payload[2:7]),
        )

    # -- Ticket validation data (0x70, Table 15.11a) ------------------------

    def send_ticket_validation_data(self) -> models.TicketValidationData:
        poll = LongPoll.SEND_TICKET_VALIDATION_DATA
        frame = build_command(self.address, bytes([poll]), crc_required=self._crc_required(poll))
        raw = self._exchange_length_prefixed(frame, timeout=self.timeout)
        payload = self._strip(raw)
        status = payload[2]
        if status == 0xFF:
            return models.TicketValidationData(
                ticket_in_escrow=False, amount_cents=0, parsing_code=0, validation_data=b""
            )
        return models.TicketValidationData(
            ticket_in_escrow=True,
            amount_cents=decode_bcd(payload[3:8]),
            parsing_code=payload[8],
            validation_data=bytes(payload[9:]),
        )

    # -- Redeem ticket (0x71, Table 15.12a/15.12b) ---------------------------

    def redeem_ticket(
        self,
        transfer_code: int,
        transfer_amount_cents: int,
        validation_number: int,
        restricted_expiration: int = 0,
        pool_id: int = 0,
        parsing_code: int = 0x00,
    ) -> models.RedeemTicketResult:
        """``validation_number`` is the full 18-digit decimal value (2-digit
        system ID + 16-digit number), per Table 15.11b — encoded as 9 BCD
        bytes. Legacy encoded only the trailing 16 digits as 8 bytes, silently
        dropping the mandatory system-ID prefix and under-counting the
        command length by one byte to match.
        """
        poll = LongPoll.REDEEM_TICKET
        command_and_data = bytes([poll])
        body = bytes([transfer_code])
        body += encode_bcd(transfer_amount_cents, 5)
        body += bytes([parsing_code])
        body += encode_bcd(validation_number, 9)  # BUG FIX vs legacy: was 8 bytes
        body += encode_bcd(restricted_expiration, 4)
        body += encode_binary_le(pool_id, 2)

        command_and_data += bytes([len(body)]) + body
        frame = build_command(self.address, command_and_data, crc_required=self._crc_required(poll))
        raw = self._exchange_length_prefixed(frame, timeout=self.timeout)
        payload = self._strip(raw)
        return self._parse_redeem_ticket_response(payload)

    def redeem_ticket_status(self) -> models.RedeemTicketResult:
        """Safe, read-only status query for the current ticket redemption
        cycle: transfer code FF, all other fields omitted (§15.12b — "the
        host may use long poll 71 to request the current ticket status at
        any time by setting the transfer code to FF and omitting the
        transfer amount, parsing code and validation data fields"). This is
        the exchange reading a ticket's completion status safely depends on
        (Appendix D Step 7: `2A 71 01 FF cc cc`, a 1-byte body) — sending a
        full redeem_ticket() call instead risks the machine reading it as a
        new redemption attempt rather than a status read.

        machine_status FF means there has been no previous redemption cycle
        on this machine since it was last polled.
        """
        poll = LongPoll.REDEEM_TICKET
        command_and_data = bytes([poll, 0x01, 0xFF])  # length=1, body=transfer_code FF only
        frame = build_command(self.address, command_and_data, crc_required=self._crc_required(poll))
        # THE LOOPBACK GUARD CANNOT RUN ON THIS POLL, and it matters here
        # more than anywhere else. §15.12b's "no previous redemption cycle"
        # answer IS these same bytes back, so on a link that returns our own
        # transmission this reads as a clean status query reporting no
        # previous cycle. A ticket's completion status therefore cannot be
        # trusted on a link that has not proved itself on some OTHER poll
        # first -- a meter read, which a loopback cannot fake.
        raw = self._exchange_length_prefixed(frame, timeout=self.timeout,
                                             allow_echo_response=True)
        payload = self._strip(raw)
        return self._parse_redeem_ticket_response(payload)

    def _parse_redeem_ticket_response(self, payload: bytes) -> models.RedeemTicketResult:
        """Shared by redeem_ticket() and redeem_ticket_status() — both get
        the same response shape (Table 15.12b).
        """
        status = payload[2]
        length = payload[1]
        if length <= 1:
            return models.RedeemTicketResult(
                machine_status=status, amount_cents=0, parsing_code=0, validation_data=b""
            )
        return models.RedeemTicketResult(
            machine_status=status,
            amount_cents=decode_bcd(payload[3:8]),
            parsing_code=payload[8],
            validation_data=bytes(payload[9:]),
        )

    # -- Validation number (0x58, Table 15.9b/15.9c) -------------------------

    def send_validation_number(self, validation_system_id: int, validation_number: int) -> int:
        """Returns the gaming machine's status byte (0x00 = acknowledged)."""
        poll = LongPoll.SEND_VALIDATION_NUMBER
        command_and_data = bytes([poll])
        command_and_data += encode_bcd(validation_system_id, 1)
        command_and_data += encode_bcd(validation_number, 8)
        frame = build_command(self.address, command_and_data, crc_required=self._crc_required(poll))
        raw = self._exchange_fixed(frame, response_length=5, timeout=self.timeout)
        payload = self._strip(raw)
        return payload[1]

    # -- helpers -------------------------------------------------------------

    def _crc_required(self, poll: LongPoll) -> bool:
        """Type R commands carry no CRC; S/M/G do (spec 2.2.2)."""
        return LONG_POLL_TYPES[poll] != PollType.R

    # -- Remote handpay reset (0x94, Table 7.9a/7.9b) -----------------------

    def reset_handpay(self) -> int:
        """LP 0x94 (Table 7.9a/7.9b) — clear a pending handpay remotely.

        Returns the Table 7.9b reset code: 0x00 handpay was reset, 0x01
        unable to reset the handpay, 0x02 not currently in a handpay
        condition. Only 0x00 changed anything; see HANDPAY_RESET_CODES.

        Two cautions, both from §7.9.

        A machine that is not configured for remote handpay reset "must
        ignore long poll 94". Ignoring means no response at all, so the
        honest outcome there is a timeout — raised as SASError, not
        reported as a failed reset. The two are worth telling apart: a
        timeout says the feature is off, 0x01 says the feature is on and
        the machine declined.

        Where the W2-G Reset To Credit Meter function has been enabled with
        long poll 0xA8, §7.9's note says 0x94 "will reset the handpay to
        the credit meter" — the money goes back onto the machine as
        credits rather than being paid out. That is a different financial
        outcome from a plain reset, decided by a long poll this client does
        not send, so a caller that cares must read the machine's
        configuration rather than infer it from the reset code, which is
        0x00 either way.
        """
        poll = LongPoll.RESET_HANDPAY
        frame = build_command(self.address, bytes([poll]), crc_required=self._crc_required(poll))
        # address + command + reset code + CRC
        raw = self._exchange_fixed(frame, response_length=5, timeout=self.timeout)
        payload = self._strip(raw)
        return payload[1]

    def _strip(self, raw: bytes) -> bytes:
        """Validate address+CRC and return the command-onward payload."""
        return parse_response(raw, self.address).payload

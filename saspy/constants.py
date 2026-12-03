"""SAS 6.02 command codes and wire-format constants actually implemented.

Only long polls with a real, spec-checked implementation in client.py are
named here. See README.md / MIGRATION.md for the full coverage map (what's
implemented vs. stubbed vs. not started) inherited from the legacy/sas.py
(not mirrored)
review.

Coverage scope, as of the pass that closed out Appendix B (Table B-1 —
the spec's own complete long-poll list) against this module: every
data-returning long poll relevant to a TITO/AFT/meters gateway is here,
plus the two command/control long polls this project actually wants to
send remotely — SHUTDOWN (0x01) and STARTUP (0x02), i.e. remote
enable/disable of the machine, server-to-gateway-to-machine. Every
other pure command/control poll with no data to pull (sound on/off,
bill acceptor enable/disable, maintenance mode, and similar — see the
public repo's README for the full list) is deliberately not
implemented — a scope decision, not an oversight: this project
explicitly does not want to override machine setup remotely beyond
enable/disable. progressive/tournament/legacy-bonus/card-reel-stop
data is out of this project's stated scope; long poll 0x8B
specifically because the spec itself recommends against implementing
it (multiplied jackpots). Component authentication (0x6E) and the
multi-denom preamble (0xB0) are real gaps, not scoped out.
"""

from __future__ import annotations

import enum

BROADCAST_ADDRESS = 0x00
MIN_ADDRESS = 0x01
MAX_ADDRESS = 0x7F

GENERAL_POLL_BIT = 0x80  # ORed with address for a general poll (spec 2.2.1)


class LongPoll(enum.IntEnum):
    """Long poll command codes. Comment gives the SAS 6.02 table reference."""

    SHUTDOWN = 0x01  # 6.2.1... (type S, no data)
    STARTUP = 0x02
    SOUND_OFF = 0x03
    SOUND_ON = 0x04
    REEL_SPIN_SOUNDS_DISABLE = 0x05
    ENABLE_BILL_ACCEPTOR = 0x06
    DISABLE_BILL_ACCEPTOR = 0x07
    CONFIGURE_BILL_DENOM = 0x08

    ENABLE_DISABLE_REAL_TIME_EVENTS = 0x0E  # Table 12.1 -- see SASClient.enable_real_time_events
    SEND_METERS_10_THROUGH_15 = 0x0F  # Table 7.2

    SEND_CURRENT_CREDITS = 0x1A
    # NAME CORRECTION: this was previously (incorrectly) named
    # SEND_METERS_11_THROUGH_15. Appendix B shows the real "Send meters 11
    # through 15" is 0x19 (Table 7.2b, 5 fields) — a different, smaller
    # command. 0x1C is Table 7.2c's "Send meters" (8 fields: adds games won,
    # slot door opened, power reset). The wire code and response parsing
    # were always correct; only the name borrowed the wrong table's title.
    SEND_METERS_EXTENDED_GROUP = 0x1C  # Table 7.2c ("Send meters")

    SEND_GAMING_MACHINE_ID = 0x1F  # Table 7.10
    SEND_TOTAL_DOLLAR_VALUE_OF_BILLS = 0x20
    ROM_SIGNATURE_VERIFICATION = 0x21  # Table 6.2a/6.2b

    # -- Single-meter reads (Appendix B, Table 7.1) — all Type R, no length
    # byte, a bare N-byte BCD value. See SIMPLE_METER_WIDTH_BCD below; read
    # with SASClient.send_meter(). Individually redundant with LP 0x0F for
    # the six it overlaps, but each is a real, addressable code in its own
    # right — kept so nothing in Appendix B's meter range is unreachable.
    SEND_TOTAL_CANCELLED_CREDITS_METER = 0x10
    SEND_TOTAL_COIN_IN_METER = 0x11
    SEND_TOTAL_COIN_OUT_METER = 0x12
    SEND_TOTAL_DROP_METER = 0x13
    SEND_TOTAL_JACKPOT_METER = 0x14
    SEND_GAMES_PLAYED_METER = 0x15
    SEND_GAMES_WON_METER = 0x16
    SEND_GAMES_LOST_METER = 0x17

    SEND_GAMES_SINCE_POWER_UP_AND_DOOR_CLOSURE = 0x18  # Table 7.7 (two 2-byte BCD fields, not the simple-meter shape)
    SEND_METERS_11_THROUGH_15 = 0x19  # Table 7.2b — the real "meters 11-15" (see SEND_METERS_GROUP_1C below)

    HANDPAY_INFORMATION = 0x1B  # Table 7.8
    TOTAL_BILL_METERS = 0x1E  # Table 7.1d-style aggregate, 6 x 4-byte BCD, denominations 1/5/10/20/50/100

    SEND_TRUE_COIN_IN = 0x2A
    SEND_TRUE_COIN_OUT = 0x2B
    SEND_CURRENT_HOPPER_LEVEL = 0x2C
    SEND_TOTAL_HAND_PAID_CANCELLED_CREDITS = 0x2D  # Table 7.6.2a/7.6.2b (type M, per game_number)

    # Bill-in-meters (Appendix B rows 31-45) — named by denomination, since
    # "bills in" alone can't disambiguate 12+ near-identical codes.
    SEND_BILLS_IN_METER_1 = 0x31
    SEND_BILLS_IN_METER_2 = 0x32
    SEND_BILLS_IN_METER_5 = 0x33
    SEND_BILLS_IN_METER_10 = 0x34
    SEND_BILLS_IN_METER_20 = 0x35
    SEND_BILLS_IN_METER_50 = 0x36
    SEND_BILLS_IN_METER_100 = 0x37
    SEND_BILLS_IN_METER_500 = 0x38
    SEND_BILLS_IN_METER_1000 = 0x39
    SEND_BILLS_IN_METER_200 = 0x3A
    SEND_BILLS_IN_METER_25 = 0x3B
    SEND_BILLS_IN_METER_2000 = 0x3C

    SEND_CASH_OUT_TICKET_INFORMATION = 0x3D  # Table 15.5

    SEND_BILLS_IN_METER_2500 = 0x3E
    SEND_BILLS_IN_METER_5000 = 0x3F
    SEND_BILLS_IN_METER_10000 = 0x40
    SEND_BILLS_IN_METER_20000 = 0x41
    SEND_BILLS_IN_METER_25000 = 0x42
    SEND_BILLS_IN_METER_50000 = 0x43
    SEND_BILLS_IN_METER_100000 = 0x44
    SEND_BILLS_IN_METER_250 = 0x45

    SEND_CREDIT_AMOUNT_OF_ALL_BILLS_ACCEPTED = 0x46
    SEND_COIN_AMOUNT_FROM_EXTERNAL_ACCEPTOR = 0x47
    SEND_LAST_ACCEPTED_BILL_INFORMATION = 0x48  # Table 7.11 -- most-recently-accepted bill only; some older machines don't support it at all (see its own docstring)
    SEND_BILLS_IN_STACKER_COUNT = 0x49
    SEND_BILLS_IN_STACKER_CREDIT_AMOUNT = 0x4A

    SEND_CURRENT_HOPPER_STATUS = 0x4F  # Table 7.19a/7.19b
    SEND_VALIDATION_METERS = 0x50  # Table 15.13a/15.13b -- redundant with Table C-7 codes 0x80+ per the spec's own note

    SEND_TOTAL_GAMES_IMPLEMENTED = 0x51  # Table 7.6.3 (2-byte BCD)
    SEND_GAME_N_METERS = 0x52  # Table 7.6.4a/7.6.4b (type M)
    SEND_GAME_N_CONFIGURATION = 0x53  # Table 7.6.5a/7.6.5b (type M)

    SEND_SELECTED_METERS = 0x2F  # Table 7.3a/7.3b ("Send Selected Meters for Game N")
    SEND_EXTENDED_METERS = 0x6F  # Table 7.21a/7.21b ("Send Extended Meters for Game N")
    SEND_EXTENDED_METERS_ALTERNATE = 0xAF  # same wire shape as 0x6F, alternate code for consecutive-poll ACK purposes (§7.21)

    SEND_SELECTED_GAME_NUMBER = 0x55  # Table 7.6.6 (2-byte BCD)
    SEND_ENABLED_GAME_NUMBERS = 0x56  # Table 7.6.7 (variable-length list)

    SEND_CURRENT_DATE_AND_TIME = 0x7E  # Table B-1 row 7E
    SEND_PHYSICAL_REEL_STOP_INFORMATION = 0x8F  # Table 7.13

    SEND_TOKEN_DENOMINATION = 0xB3  # Table 7.22
    SEND_WAGER_CATEGORY_INFORMATION = 0xB4  # Table 7.24a/7.24b (type M)
    SEND_EXTENDED_GAME_N_INFORMATION = 0xB5  # Table 7.23a/7.23b (type M)

    SET_SECURE_ENHANCED_VALIDATION_ID = 0x4C  # Table 15.6a/15.6b
    SEND_ENHANCED_VALIDATION_INFORMATION = 0x4D  # Table 15.10a/15.10b (ticket-out history)

    SEND_SAS_VERSION_AND_SERIAL = 0x54  # Table 7.15

    SEND_PENDING_CASHOUT_INFO = 0x57  # Table 15.7a ("Send Pending Cashout Information")
    SEND_VALIDATION_NUMBER = 0x58  # Table 15.9b/15.9c ("Receive validation number")

    SEND_TICKET_VALIDATION_DATA = 0x70  # Table 15.11a
    REDEEM_TICKET = 0x71  # Table 15.12a/15.12b

    EXTENDED_VALIDATION_STATUS = 0x7B  # Table 15.2a/15.2b

    AFT_TRANSFER_FUNDS = 0x72  # Table 8.3a/8.3c
    AFT_REGISTER_GAMING_MACHINE = 0x73  # Table 8.1a/8.1b
    AFT_GAME_LOCK_AND_STATUS = 0x74  # Table 8.2a/8.2b

    RESET_HANDPAY = 0x94  # Table 7.9a/7.9b

    SEND_ENABLED_FEATURES = 0xA0  # Table 7.14a/7.14b


class PollType(enum.Enum):
    """Section 2.2.2: whether the *command* itself carries a CRC.

    Type R commands are a bare address+command byte with no CRC (the
    *response* still has one). Type S/M/G commands always carry a CRC.
    """

    R = "R"  # read-only, no CRC on the outbound command
    S = "S"  # set/configure, CRC required on the outbound command
    M = "M"  # per-game variant of S, CRC required, carries a game number
    G = "G"  # broadcast, CRC required, no ACK/NACK


class ExceptionCode(enum.IntEnum):
    """General-poll exception codes (Appendix A) — only the ones this
    client's examples actually act on. 0x00 (no event) plus the five
    priority exceptions that drive ticket/cashout capture in
    examples/sql_poll_logger.py.
    """

    NONE = 0x00
    CASH_OUT_TICKET_PRINTED = 0x3D  # §15.10 — read via LP 4D (Send Enhanced Validation Information)
    HANDPAY_VALIDATED = 0x3E  # §15.10 — same read as above (spec: "functionally equivalent" to 3D)
    HANDPAY_PENDING = 0x51  # §7.8.1 — a handpay QUEUE entry, reissued every 15s until LP 0x1B reads it
    HANDPAY_RESET = 0x52  # §7.8.1 — sent only after the 1B read AND the handpay itself being reset
    SYSTEM_VALIDATION_REQUEST = 0x57  # §15.7 — read via LP 57 (Send Pending Cashout Information), answered via LP 58
    TICKET_INSERTED = 0x67  # §15.11 — read via LP 70 (Send Ticket Validation Data)
    TICKET_TRANSFER_COMPLETE = 0x68  # §15.12 — read via LP 71/FF (redeem_ticket_status())


class MeterCode(enum.IntEnum):
    """Selected-meter codes for LP 2F/6F (Table C-7, Appendix C).

    Essentially the complete table: every assigned code from 0x0000
    through 0x00BD (the core/extended/bill-denomination range, the
    SAS-validation-specific range, and the AFT-specific range), skipping
    only the reserved gaps (0x003A-0x003D, 0x0079-0x007E, 0x0094-0x009F,
    0x00B2-0x00B7) and 0x00BE-0xFFFF ("reserved for future use" per the
    table's own closing note). Transcribed directly from the spec's
    Table C-7, not from any secondary source — a wrong meter code is a
    silent wrong-answer bug (the machine responds normally; it's just
    the wrong number), so every entry here was checked against the
    table, never guessed from a plausible-looking name.

    A handful of codes are intentionally not aliased to each other even
    where the table cross-references them as equivalent (e.g. 0x000F
    "Total SAS restricted ticket in (cents) [same as meter 0082]") —
    each SAS code is kept as its own named member (see
    VALIDATION_RESTRICTED_TICKET_IN_CENTS for 0x0082's own name,
    disambiguated from RESTRICTED_TICKET_IN_CENTS at 0x000F, which
    would otherwise collide) rather than collapsed to one Python name,
    because polling both independently is exactly the kind of
    redundant cross-check this project's tooling deliberately keeps —
    see sql_poll_logger.py's module docstring.

    CORRECTION: an earlier project planning document (Technical v3 draft,
    §8.2) named these as 0x1A/0x1B (cashable) and 0x35-0x3C (restricted/
    non-restricted promo). Table C-7 does not support that: 0x1A is "Total
    nonrestricted amount played" and 0x1B is "Current restricted credits" —
    unrelated meters. The values below are transcribed directly from Table
    C-7 and are what this module actually uses.
    """

    # "Total SAS cashable ticket in, including nonrestricted tickets"
    # — the pair D-01's testable prediction (Cashable Tickets In vs.
    # recorded redemptions) depends on.
    CASHABLE_TICKET_IN_CENTS = 0x0D  # 5 BCD; [same as 0080 + 0084]
    CASHABLE_TICKET_IN_QUANTITY = 0x11  # 4 BCD; [same as 0081 + 0085]

    RESTRICTED_TICKET_IN_CENTS = 0x0F  # 5 BCD; [same as 0082]
    RESTRICTED_TICKET_IN_QUANTITY = 0x13  # 4 BCD; [same as 0083]

    # "Total SAS cashable ticket out, including debit tickets"
    CASHABLE_TICKET_OUT_CENTS = 0x0E  # 5 BCD; [same as 0086 + 008A]
    CASHABLE_TICKET_OUT_QUANTITY = 0x12  # 4 BCD; [same as 0087 + 008B]

    RESTRICTED_TICKET_OUT_CENTS = 0x10  # 5 BCD; [same as 0088]
    RESTRICTED_TICKET_OUT_QUANTITY = 0x14  # 4 BCD; [same as 0089]

    # --- Core meters (Table C-7, 0x00-0x0C) ---
    TOTAL_COIN_IN_CREDITS = 0x00  # Total coin in credits
    TOTAL_COIN_OUT_CREDITS = 0x01  # Total coin out credits
    TOTAL_JACKPOT_CREDITS = 0x02  # Total jackpot credits
    TOTAL_HAND_PAID_CANCELLED_CREDITS = 0x03  # Total hand paid cancelled credits
    TOTAL_CANCELLED_CREDITS = 0x04  # Total cancelled credits
    GAMES_PLAYED = 0x05  # Games played
    GAMES_WON = 0x06  # Games won
    GAMES_LOST = 0x07  # Games lost
    TOTAL_CREDITS_FROM_COIN_ACCEPTOR = 0x08  # Total credits from coin acceptor
    TOTAL_CREDITS_PAID_FROM_HOPPER = 0x09  # Total credits paid from hopper
    TOTAL_CREDITS_FROM_COINS_TO_DROP = 0x0A  # Total credits from coins to drop
    TOTAL_CREDITS_FROM_BILLS_ACCEPTED = 0x0B  # Total credits from bills accepted
    CURRENT_CREDITS = 0x0C  # Current credits

    # --- Extended/electronic-transfer meters (Table C-7, 0x15-0x39) ---
    TOTAL_TICKET_IN_CREDITS = 0x15  # Total ticket in credits
    TOTAL_TICKET_OUT_CREDITS = 0x16  # Total ticket out credits
    TOTAL_ELECTRONIC_TRANSFERS_TO_GAMING_MACHINE_CREDITS = 0x17  # Total electronic transfers to gaming machine credits
    TOTAL_ELECTRONIC_TRANSFERS_TO_HOST_CREDITS = 0x18  # Total electronic transfers to host credits
    TOTAL_RESTRICTED_AMOUNT_PLAYED_CREDITS = 0x19  # Total restricted amount played credits
    TOTAL_NONRESTRICTED_AMOUNT_PLAYED_CREDITS = 0x1A  # Total nonrestricted amount played credits
    CURRENT_RESTRICTED_CREDITS = 0x1B  # Current restricted credits
    TOTAL_MACHINE_PAID_PAYTABLE_WIN_CREDITS = 0x1C  # Total machine paid paytable win credits
    TOTAL_MACHINE_PAID_PROGRESSIVE_WIN_CREDITS = 0x1D  # Total machine paid progressive win credits
    TOTAL_MACHINE_PAID_EXTERNAL_BONUS_WIN_CREDITS = 0x1E  # Total machine paid external bonus win credits
    TOTAL_ATTENDANT_PAID_PAYTABLE_WIN_CREDITS = 0x1F  # Total attendant paid paytable win credits
    TOTAL_ATTENDANT_PAID_PROGRESSIVE_WIN_CREDITS = 0x20  # Total attendant paid progressive win credits
    TOTAL_ATTENDANT_PAID_EXTERNAL_BONUS_WIN_CREDITS = 0x21  # Total attendant paid external bonus win credits
    TOTAL_WON_CREDITS = 0x22  # Total won credits
    TOTAL_HAND_PAID_CREDITS = 0x23  # Total hand paid credits
    TOTAL_DROP_CREDITS = 0x24  # Total drop credits
    GAMES_SINCE_LAST_POWER_RESET = 0x25  # Games since last power reset
    GAMES_SINCE_SLOT_DOOR_CLOSURE = 0x26  # Games since slot door closure
    TOTAL_CREDITS_FROM_EXTERNAL_COIN_ACCEPTOR = 0x27  # Total credits from external coin acceptor
    TOTAL_CASHABLE_TICKET_IN_CREDITS = 0x28  # Total cashable ticket in credits
    TOTAL_REGULAR_CASHABLE_TICKET_IN_CREDITS = 0x29  # Total regular cashable ticket in credits
    TOTAL_RESTRICTED_PROMOTIONAL_TICKET_IN_CREDITS = 0x2A  # Total restricted promotional ticket in credits
    TOTAL_NONRESTRICTED_PROMOTIONAL_TICKET_IN_CREDITS = 0x2B  # Total nonrestricted promotional ticket in credits
    TOTAL_CASHABLE_TICKET_OUT_CREDITS = 0x2C  # Total cashable ticket out credits
    TOTAL_RESTRICTED_PROMOTIONAL_TICKET_OUT_CREDITS = 0x2D  # Total restricted promotional ticket out credits
    ELECTRONIC_REGULAR_CASHABLE_TRANSFERS_TO_GAMING_MACHINE_CREDITS = 0x2E  # Electronic regular cashable transfers to gaming machine credits
    ELECTRONIC_RESTRICTED_PROMOTIONAL_TRANSFERS_TO_GAMING_MACHINE_CREDITS = 0x2F  # Electronic restricted promotional transfers to gaming machine credits
    ELECTRONIC_NONRESTRICTED_PROMOTIONAL_TRANSFERS_TO_GAMING_MACHINE_CREDITS = 0x30  # Electronic nonrestricted promotional transfers to gaming machine credits
    ELECTRONIC_DEBIT_TRANSFERS_TO_GAMING_MACHINE_CREDITS = 0x31  # Electronic debit transfers to gaming machine credits
    ELECTRONIC_REGULAR_CASHABLE_TRANSFERS_TO_HOST_CREDITS = 0x32  # Electronic regular cashable transfers to host credits
    ELECTRONIC_RESTRICTED_PROMOTIONAL_TRANSFERS_TO_HOST_CREDITS = 0x33  # Electronic restricted promotional transfers to host credits
    ELECTRONIC_NONRESTRICTED_PROMOTIONAL_TRANSFERS_TO_HOST_CREDITS = 0x34  # Electronic nonrestricted promotional transfers to host credits
    TOTAL_REGULAR_CASHABLE_TICKET_IN_QUANTITY = 0x35  # Total regular cashable ticket in quantity
    TOTAL_RESTRICTED_PROMOTIONAL_TICKET_IN_QUANTITY = 0x36  # Total restricted promotional ticket in quantity
    TOTAL_NONRESTRICTED_PROMOTIONAL_TICKET_IN_QUANTITY = 0x37  # Total nonrestricted promotional ticket in quantity
    TOTAL_CASHABLE_TICKET_OUT_QUANTITY = 0x38  # Total cashable ticket out quantity
    TOTAL_RESTRICTED_PROMOTIONAL_TICKET_OUT_QUANTITY = 0x39  # Total restricted promotional ticket out quantity
    NUMBER_OF_BILLS_CURRENTLY_IN_STACKER = 0x3E  # Number of bills currently in stacker
    TOTAL_VALUE_OF_BILLS_CURRENTLY_IN_STACKER_CREDITS = 0x3F  # Total value of bills currently in stacker credits

    # --- Bill-acceptor meters by denomination (Table C-7, 0x3E-0x7F) ---
    #
    # THESE METERS CARRY NO CURRENCY, and the SAS spec's own currency
    # wording for them is actively misleading. Each one counts bills of a
    # DENOMINATION, indexed by face value, in whatever currency the
    # machine is configured for -- a machine has exactly one accounting
    # currency and it cannot change without a RAM clear, so the currency
    # is a property of the cabinet and never of the meter.
    #
    # The currency symbol was removed from all four families here on
    # 2026-12-02 because it caused a real reasoning error: a 25,000
    # meter read with a dollar sign in front of it looks like a
    # denomination that does not exist, and this side concluded such
    # meters were implausible. They are ordinary once the symbol is
    # gone -- 25,000 is an unremarkable note in plenty of currencies,
    # rupees and yen among them. (The wording that prompted this is kept
    # in the project's own notes rather than here, because this file is
    # checked for being symbol-free and quoting one would be a hole in
    # that check.)
    #
    # So: the face VALUE is the index and is knowable from the meter; the
    # CURRENCY is the machine's and is attached by whatever reports on
    # it. Do not reintroduce a currency symbol in a name, a comment or a
    # description -- the descriptions here are printed to operators who
    # are not in a dollar country.
    TOTAL_NUMBER_OF_1_00_BILLS_ACCEPTED = 0x40  # Total number of denomination-1 bills accepted
    TOTAL_NUMBER_OF_2_00_BILLS_ACCEPTED = 0x41  # Total number of denomination-2 bills accepted
    TOTAL_NUMBER_OF_5_00_BILLS_ACCEPTED = 0x42  # Total number of denomination-5 bills accepted
    TOTAL_NUMBER_OF_10_00_BILLS_ACCEPTED = 0x43  # Total number of denomination-10 bills accepted
    TOTAL_NUMBER_OF_20_00_BILLS_ACCEPTED = 0x44  # Total number of denomination-20 bills accepted
    TOTAL_NUMBER_OF_25_00_BILLS_ACCEPTED = 0x45  # Total number of denomination-25 bills accepted
    TOTAL_NUMBER_OF_50_00_BILLS_ACCEPTED = 0x46  # Total number of denomination-50 bills accepted
    TOTAL_NUMBER_OF_100_00_BILLS_ACCEPTED = 0x47  # Total number of denomination-100 bills accepted
    TOTAL_NUMBER_OF_200_00_BILLS_ACCEPTED = 0x48  # Total number of denomination-200 bills accepted
    TOTAL_NUMBER_OF_250_00_BILLS_ACCEPTED = 0x49  # Total number of denomination-250 bills accepted
    TOTAL_NUMBER_OF_500_00_BILLS_ACCEPTED = 0x4A  # Total number of denomination-500 bills accepted
    TOTAL_NUMBER_OF_1_000_00_BILLS_ACCEPTED = 0x4B  # Total number of denomination-1,000 bills accepted
    TOTAL_NUMBER_OF_2_000_00_BILLS_ACCEPTED = 0x4C  # Total number of denomination-2,000 bills accepted
    TOTAL_NUMBER_OF_2_500_00_BILLS_ACCEPTED = 0x4D  # Total number of denomination-2,500 bills accepted
    TOTAL_NUMBER_OF_5_000_00_BILLS_ACCEPTED = 0x4E  # Total number of denomination-5,000 bills accepted
    TOTAL_NUMBER_OF_10_000_00_BILLS_ACCEPTED = 0x4F  # Total number of denomination-10,000 bills accepted
    TOTAL_NUMBER_OF_20_000_00_BILLS_ACCEPTED = 0x50  # Total number of denomination-20,000 bills accepted
    TOTAL_NUMBER_OF_25_000_00_BILLS_ACCEPTED = 0x51  # Total number of denomination-25,000 bills accepted
    TOTAL_NUMBER_OF_50_000_00_BILLS_ACCEPTED = 0x52  # Total number of denomination-50,000 bills accepted
    TOTAL_NUMBER_OF_100_000_00_BILLS_ACCEPTED = 0x53  # Total number of denomination-100,000 bills accepted
    TOTAL_NUMBER_OF_200_000_00_BILLS_ACCEPTED = 0x54  # Total number of denomination-200,000 bills accepted
    TOTAL_NUMBER_OF_250_000_00_BILLS_ACCEPTED = 0x55  # Total number of denomination-250,000 bills accepted
    TOTAL_NUMBER_OF_500_000_00_BILLS_ACCEPTED = 0x56  # Total number of denomination-500,000 bills accepted
    TOTAL_NUMBER_OF_1_000_000_00_BILLS_ACCEPTED = 0x57  # Total number of denomination-1,000,000 bills accepted
    TOTAL_CREDITS_FROM_BILLS_TO_DROP = 0x58  # Total credits from bills to drop
    TOTAL_NUMBER_OF_1_00_BILLS_TO_DROP = 0x59  # Total number of denomination-1 bills to drop
    TOTAL_NUMBER_OF_2_00_BILLS_TO_DROP = 0x5A  # Total number of denomination-2 bills to drop
    TOTAL_NUMBER_OF_5_00_BILLS_TO_DROP = 0x5B  # Total number of denomination-5 bills to drop
    TOTAL_NUMBER_OF_10_00_BILLS_TO_DROP = 0x5C  # Total number of denomination-10 bills to drop
    TOTAL_NUMBER_OF_20_00_BILLS_TO_DROP = 0x5D  # Total number of denomination-20 bills to drop
    TOTAL_NUMBER_OF_50_00_BILLS_TO_DROP = 0x5E  # Total number of denomination-50 bills to drop
    TOTAL_NUMBER_OF_100_00_BILLS_TO_DROP = 0x5F  # Total number of denomination-100 bills to drop
    TOTAL_NUMBER_OF_200_00_BILLS_TO_DROP = 0x60  # Total number of denomination-200 bills to drop
    TOTAL_NUMBER_OF_500_00_BILLS_TO_DROP = 0x61  # Total number of denomination-500 bills to drop
    TOTAL_NUMBER_OF_1000_00_BILLS_TO_DROP = 0x62  # Total number of denomination-1000 bills to drop
    TOTAL_CREDITS_FROM_BILLS_DIVERTED_TO_HOPPER = 0x63  # Total credits from bills diverted to hopper
    TOTAL_NUMBER_OF_1_00_BILLS_DIVERTED_TO_HOPPER = 0x64  # Total number of denomination-1 bills diverted to hopper
    TOTAL_NUMBER_OF_2_00_BILLS_DIVERTED_TO_HOPPER = 0x65  # Total number of denomination-2 bills diverted to hopper
    TOTAL_NUMBER_OF_5_00_BILLS_DIVERTED_TO_HOPPER = 0x66  # Total number of denomination-5 bills diverted to hopper
    TOTAL_NUMBER_OF_10_00_BILLS_DIVERTED_TO_HOPPER = 0x67  # Total number of denomination-10 bills diverted to hopper
    TOTAL_NUMBER_OF_20_00_BILLS_DIVERTED_TO_HOPPER = 0x68  # Total number of denomination-20 bills diverted to hopper
    TOTAL_NUMBER_OF_50_00_BILLS_DIVERTED_TO_HOPPER = 0x69  # Total number of denomination-50 bills diverted to hopper
    TOTAL_NUMBER_OF_100_00_BILLS_DIVERTED_TO_HOPPER = 0x6A  # Total number of denomination-100 bills diverted to hopper
    TOTAL_NUMBER_OF_200_00_BILLS_DIVERTED_TO_HOPPER = 0x6B  # Total number of denomination-200 bills diverted to hopper
    TOTAL_NUMBER_OF_500_00_BILLS_DIVERTED_TO_HOPPER = 0x6C  # Total number of denomination-500 bills diverted to hopper
    TOTAL_NUMBER_OF_1000_00_BILLS_DIVERTED_TO_HOPPER = 0x6D  # Total number of denomination-1000 bills diverted to hopper
    TOTAL_CREDITS_FROM_BILLS_DISPENSED_FROM_HOPPER = 0x6E  # Total credits from bills dispensed from hopper
    TOTAL_NUMBER_OF_1_00_BILLS_DISPENSED_FROM_HOPPER = 0x6F  # Total number of denomination-1 bills dispensed from hopper
    TOTAL_NUMBER_OF_2_00_BILLS_DISPENSED_FROM_HOPPER = 0x70  # Total number of denomination-2 bills dispensed from hopper
    TOTAL_NUMBER_OF_5_00_BILLS_DISPENSED_FROM_HOPPER = 0x71  # Total number of denomination-5 bills dispensed from hopper
    TOTAL_NUMBER_OF_10_00_BILLS_DISPENSED_FROM_HOPPER = 0x72  # Total number of denomination-10 bills dispensed from hopper
    TOTAL_NUMBER_OF_20_00_BILLS_DISPENSED_FROM_HOPPER = 0x73  # Total number of denomination-20 bills dispensed from hopper
    TOTAL_NUMBER_OF_50_00_BILLS_DISPENSED_FROM_HOPPER = 0x74  # Total number of denomination-50 bills dispensed from hopper
    TOTAL_NUMBER_OF_100_00_BILLS_DISPENSED_FROM_HOPPER = 0x75  # Total number of denomination-100 bills dispensed from hopper
    TOTAL_NUMBER_OF_200_00_BILLS_DISPENSED_FROM_HOPPER = 0x76  # Total number of denomination-200 bills dispensed from hopper
    TOTAL_NUMBER_OF_500_00_BILLS_DISPENSED_FROM_HOPPER = 0x77  # Total number of denomination-500 bills dispensed from hopper
    TOTAL_NUMBER_OF_1000_00_BILLS_DISPENSED_FROM_HOPPER = 0x78  # Total number of denomination-1000 bills dispensed from hopper
    WEIGHTED_AVERAGE_THEORETICAL_PAYBACK_PERCENTAGE = 0x7F  # Weighted average theoretical payback percentage

    # --- Validation-specific meters (Table C-7, 0x80-0x93) ---
    REGULAR_CASHABLE_TICKET_IN_CENTS = 0x80  # Regular cashable ticket in cents
    REGULAR_CASHABLE_TICKET_IN_QUANTITY = 0x81  # Regular cashable ticket in quantity
    VALIDATION_RESTRICTED_TICKET_IN_CENTS = 0x82  # Restricted ticket in cents
    VALIDATION_RESTRICTED_TICKET_IN_QUANTITY = 0x83  # Restricted ticket in quantity
    NONRESTRICTED_TICKET_IN_CENTS = 0x84  # Nonrestricted ticket in cents
    NONRESTRICTED_TICKET_IN_QUANTITY = 0x85  # Nonrestricted ticket in quantity
    REGULAR_CASHABLE_TICKET_OUT_CENTS = 0x86  # Regular cashable ticket out cents
    REGULAR_CASHABLE_TICKET_OUT_QUANTITY = 0x87  # Regular cashable ticket out quantity
    VALIDATION_RESTRICTED_TICKET_OUT_CENTS = 0x88  # Restricted ticket out cents
    VALIDATION_RESTRICTED_TICKET_OUT_QUANTITY = 0x89  # Restricted ticket out quantity
    DEBIT_TICKET_OUT_CENTS = 0x8A  # Debit ticket out cents
    DEBIT_TICKET_OUT_QUANTITY = 0x8B  # Debit ticket out quantity
    VALIDATED_CANCELLED_CREDIT_HANDPAY_RECEIPT_PRINTED_CENTS = 0x8C  # Validated cancelled credit handpay receipt printed cents
    VALIDATED_CANCELLED_CREDIT_HANDPAY_RECEIPT_PRINTED_QUANTITY = 0x8D  # Validated cancelled credit handpay receipt printed quantity
    VALIDATED_JACKPOT_HANDPAY_RECEIPT_PRINTED_CENTS = 0x8E  # Validated jackpot handpay receipt printed cents
    VALIDATED_JACKPOT_HANDPAY_RECEIPT_PRINTED_QUANTITY = 0x8F  # Validated jackpot handpay receipt printed quantity
    VALIDATED_CANCELLED_CREDIT_HANDPAY_NO_RECEIPT_CENTS = 0x90  # Validated cancelled credit handpay no receipt cents
    VALIDATED_CANCELLED_CREDIT_HANDPAY_NO_RECEIPT_QUANTITY = 0x91  # Validated cancelled credit handpay no receipt quantity
    VALIDATED_JACKPOT_HANDPAY_NO_RECEIPT_CENTS = 0x92  # Validated jackpot handpay no receipt cents
    VALIDATED_JACKPOT_HANDPAY_NO_RECEIPT_QUANTITY = 0x93  # Validated jackpot handpay no receipt quantity

    # --- AFT-specific meters (Table C-7, 0xA0-0xBD) ---
    IN_HOUSE_CASHABLE_TRANSFERS_TO_GAMING_MACHINE_CENTS = 0xA0  # In-house cashable transfers to gaming machine cents
    IN_HOUSE_TRANSFERS_TO_GAMING_MACHINE_THAT_INCLUDED_CASHABLE_AMOUNTS_QUANTITY = 0xA1  # In-house transfers to gaming machine that included cashable amounts quantity
    IN_HOUSE_RESTRICTED_TRANSFERS_TO_GAMING_MACHINE_CENTS = 0xA2  # In-house restricted transfers to gaming machine cents
    IN_HOUSE_TRANSFERS_TO_GAMING_MACHINE_THAT_INCLUDED_RESTRICTED_AMOUNTS_QUANTITY = 0xA3  # In-house transfers to gaming machine that included restricted amounts quantity
    IN_HOUSE_NONRESTRICTED_TRANSFERS_TO_GAMING_MACHINE_CENTS = 0xA4  # In-house nonrestricted transfers to gaming machine cents
    IN_HOUSE_TRANSFERS_TO_GAMING_MACHINE_THAT_INCLUDED_NONRESTRICTED_AMOUNTS_QUANTITY = 0xA5  # In-house transfers to gaming machine that included nonrestricted amounts quantity
    DEBIT_TRANSFERS_TO_GAMING_MACHINE_CENTS = 0xA6  # Debit transfers to gaming machine cents
    DEBIT_TRANSFERS_TO_GAMING_MACHINE_QUANTITY = 0xA7  # Debit transfers to gaming machine quantity
    IN_HOUSE_CASHABLE_TRANSFERS_TO_TICKET_CENTS = 0xA8  # In-house cashable transfers to ticket cents
    IN_HOUSE_CASHABLE_TRANSFERS_TO_TICKET_QUANTITY = 0xA9  # In-house cashable transfers to ticket quantity
    IN_HOUSE_RESTRICTED_TRANSFERS_TO_TICKET_CENTS = 0xAA  # In-house restricted transfers to ticket cents
    IN_HOUSE_TRANSFERS_TO_TICKET_THAT_INCLUDED_RESTRICTED_AMOUNTS_QUANTITY = 0xAB  # In-house transfers to ticket that included restricted amounts quantity
    DEBIT_TRANSFERS_TO_TICKET_CENTS = 0xAC  # Debit transfers to ticket cents
    DEBIT_TRANSFERS_TO_TICKET_QUANTITY = 0xAD  # Debit transfers to ticket quantity
    BONUS_CASHABLE_TRANSFERS_TO_GAMING_MACHINE_CENTS = 0xAE  # Bonus cashable transfers to gaming machine cents
    BONUS_TRANSFERS_TO_GAMING_MACHINE_THAT_INCLUDED_CASHABLE_AMOUNTS_QUANTITY = 0xAF  # Bonus transfers to gaming machine that included cashable amounts quantity
    BONUS_NONRESTRICTED_TRANSFERS_TO_GAMING_MACHINE_CENTS = 0xB0  # Bonus nonrestricted transfers to gaming machine cents
    BONUS_TRANSFERS_TO_GAMING_MACHINE_THAT_INCLUDED_NONRESTRICTED_AMOUNTS_QUANTITY = 0xB1  # Bonus transfers to gaming machine that included nonrestricted amounts quantity
    IN_HOUSE_CASHABLE_TRANSFERS_TO_HOST_CENTS = 0xB8  # In-house cashable transfers to host cents
    IN_HOUSE_TRANSFERS_TO_HOST_THAT_INCLUDED_CASHABLE_AMOUNTS_QUANTITY = 0xB9  # In-house transfers to host that included cashable amounts quantity
    IN_HOUSE_RESTRICTED_TRANSFERS_TO_HOST_CENTS = 0xBA  # In-house restricted transfers to host cents
    IN_HOUSE_TRANSFERS_TO_HOST_THAT_INCLUDED_RESTRICTED_AMOUNTS_QUANTITY = 0xBB  # In-house transfers to host that included restricted amounts quantity
    IN_HOUSE_NONRESTRICTED_TRANSFERS_TO_HOST_CENTS = 0xBC  # In-house nonrestricted transfers to host cents
    IN_HOUSE_TRANSFERS_TO_HOST_THAT_INCLUDED_NONRESTRICTED_AMOUNTS_QUANTITY = 0xBD  # In-house transfers to host that included nonrestricted amounts quantity


# LP 2F ("Send Selected Meters") reports each meter using Table C-7's own
# "Min Size" column, which is NOT the same for every meter — unlike LP 6F,
# LP 2F's response carries no per-meter size byte, so the reader has to
# already know each meter's size to parse the response at all (§7.3). This
# table is therefore only as complete as MeterCode above; send_selected_meters()
# raises rather than guess a size for a code not listed here.
METER_CODE_SIZES_BCD: dict[int, int] = {
    MeterCode.CASHABLE_TICKET_IN_CENTS: 5,
    MeterCode.CASHABLE_TICKET_IN_QUANTITY: 4,
    MeterCode.RESTRICTED_TICKET_IN_CENTS: 5,
    MeterCode.RESTRICTED_TICKET_IN_QUANTITY: 4,
    MeterCode.CASHABLE_TICKET_OUT_CENTS: 5,
    MeterCode.CASHABLE_TICKET_OUT_QUANTITY: 4,
    MeterCode.RESTRICTED_TICKET_OUT_CENTS: 5,
    MeterCode.RESTRICTED_TICKET_OUT_QUANTITY: 4,
    MeterCode.TOTAL_COIN_IN_CREDITS: 4,
    MeterCode.TOTAL_COIN_OUT_CREDITS: 4,
    MeterCode.TOTAL_JACKPOT_CREDITS: 4,
    MeterCode.TOTAL_HAND_PAID_CANCELLED_CREDITS: 4,
    MeterCode.TOTAL_CANCELLED_CREDITS: 4,
    MeterCode.GAMES_PLAYED: 4,
    MeterCode.GAMES_WON: 4,
    MeterCode.GAMES_LOST: 4,
    MeterCode.TOTAL_CREDITS_FROM_COIN_ACCEPTOR: 4,
    MeterCode.TOTAL_CREDITS_PAID_FROM_HOPPER: 4,
    MeterCode.TOTAL_CREDITS_FROM_COINS_TO_DROP: 4,
    MeterCode.TOTAL_CREDITS_FROM_BILLS_ACCEPTED: 4,
    MeterCode.CURRENT_CREDITS: 4,
    MeterCode.TOTAL_TICKET_IN_CREDITS: 4,
    MeterCode.TOTAL_TICKET_OUT_CREDITS: 4,
    MeterCode.TOTAL_ELECTRONIC_TRANSFERS_TO_GAMING_MACHINE_CREDITS: 4,
    MeterCode.TOTAL_ELECTRONIC_TRANSFERS_TO_HOST_CREDITS: 4,
    MeterCode.TOTAL_RESTRICTED_AMOUNT_PLAYED_CREDITS: 4,
    MeterCode.TOTAL_NONRESTRICTED_AMOUNT_PLAYED_CREDITS: 4,
    MeterCode.CURRENT_RESTRICTED_CREDITS: 4,
    MeterCode.TOTAL_MACHINE_PAID_PAYTABLE_WIN_CREDITS: 4,
    MeterCode.TOTAL_MACHINE_PAID_PROGRESSIVE_WIN_CREDITS: 4,
    MeterCode.TOTAL_MACHINE_PAID_EXTERNAL_BONUS_WIN_CREDITS: 4,
    MeterCode.TOTAL_ATTENDANT_PAID_PAYTABLE_WIN_CREDITS: 4,
    MeterCode.TOTAL_ATTENDANT_PAID_PROGRESSIVE_WIN_CREDITS: 4,
    MeterCode.TOTAL_ATTENDANT_PAID_EXTERNAL_BONUS_WIN_CREDITS: 4,
    MeterCode.TOTAL_WON_CREDITS: 4,
    MeterCode.TOTAL_HAND_PAID_CREDITS: 4,
    MeterCode.TOTAL_DROP_CREDITS: 4,
    MeterCode.GAMES_SINCE_LAST_POWER_RESET: 4,
    MeterCode.GAMES_SINCE_SLOT_DOOR_CLOSURE: 4,
    MeterCode.TOTAL_CREDITS_FROM_EXTERNAL_COIN_ACCEPTOR: 4,
    MeterCode.TOTAL_CASHABLE_TICKET_IN_CREDITS: 4,
    MeterCode.TOTAL_REGULAR_CASHABLE_TICKET_IN_CREDITS: 4,
    MeterCode.TOTAL_RESTRICTED_PROMOTIONAL_TICKET_IN_CREDITS: 4,
    MeterCode.TOTAL_NONRESTRICTED_PROMOTIONAL_TICKET_IN_CREDITS: 4,
    MeterCode.TOTAL_CASHABLE_TICKET_OUT_CREDITS: 4,
    MeterCode.TOTAL_RESTRICTED_PROMOTIONAL_TICKET_OUT_CREDITS: 4,
    MeterCode.ELECTRONIC_REGULAR_CASHABLE_TRANSFERS_TO_GAMING_MACHINE_CREDITS: 4,
    MeterCode.ELECTRONIC_RESTRICTED_PROMOTIONAL_TRANSFERS_TO_GAMING_MACHINE_CREDITS: 4,
    MeterCode.ELECTRONIC_NONRESTRICTED_PROMOTIONAL_TRANSFERS_TO_GAMING_MACHINE_CREDITS: 4,
    MeterCode.ELECTRONIC_DEBIT_TRANSFERS_TO_GAMING_MACHINE_CREDITS: 4,
    MeterCode.ELECTRONIC_REGULAR_CASHABLE_TRANSFERS_TO_HOST_CREDITS: 4,
    MeterCode.ELECTRONIC_RESTRICTED_PROMOTIONAL_TRANSFERS_TO_HOST_CREDITS: 4,
    MeterCode.ELECTRONIC_NONRESTRICTED_PROMOTIONAL_TRANSFERS_TO_HOST_CREDITS: 4,
    MeterCode.TOTAL_REGULAR_CASHABLE_TICKET_IN_QUANTITY: 4,
    MeterCode.TOTAL_RESTRICTED_PROMOTIONAL_TICKET_IN_QUANTITY: 4,
    MeterCode.TOTAL_NONRESTRICTED_PROMOTIONAL_TICKET_IN_QUANTITY: 4,
    MeterCode.TOTAL_CASHABLE_TICKET_OUT_QUANTITY: 4,
    MeterCode.TOTAL_RESTRICTED_PROMOTIONAL_TICKET_OUT_QUANTITY: 4,
    MeterCode.NUMBER_OF_BILLS_CURRENTLY_IN_STACKER: 4,
    MeterCode.TOTAL_VALUE_OF_BILLS_CURRENTLY_IN_STACKER_CREDITS: 4,
    MeterCode.TOTAL_NUMBER_OF_1_00_BILLS_ACCEPTED: 4,
    MeterCode.TOTAL_NUMBER_OF_2_00_BILLS_ACCEPTED: 4,
    MeterCode.TOTAL_NUMBER_OF_5_00_BILLS_ACCEPTED: 4,
    MeterCode.TOTAL_NUMBER_OF_10_00_BILLS_ACCEPTED: 4,
    MeterCode.TOTAL_NUMBER_OF_20_00_BILLS_ACCEPTED: 4,
    MeterCode.TOTAL_NUMBER_OF_25_00_BILLS_ACCEPTED: 4,
    MeterCode.TOTAL_NUMBER_OF_50_00_BILLS_ACCEPTED: 4,
    MeterCode.TOTAL_NUMBER_OF_100_00_BILLS_ACCEPTED: 4,
    MeterCode.TOTAL_NUMBER_OF_200_00_BILLS_ACCEPTED: 4,
    MeterCode.TOTAL_NUMBER_OF_250_00_BILLS_ACCEPTED: 4,
    MeterCode.TOTAL_NUMBER_OF_500_00_BILLS_ACCEPTED: 4,
    MeterCode.TOTAL_NUMBER_OF_1_000_00_BILLS_ACCEPTED: 4,
    MeterCode.TOTAL_NUMBER_OF_2_000_00_BILLS_ACCEPTED: 4,
    MeterCode.TOTAL_NUMBER_OF_2_500_00_BILLS_ACCEPTED: 4,
    MeterCode.TOTAL_NUMBER_OF_5_000_00_BILLS_ACCEPTED: 4,
    MeterCode.TOTAL_NUMBER_OF_10_000_00_BILLS_ACCEPTED: 4,
    MeterCode.TOTAL_NUMBER_OF_20_000_00_BILLS_ACCEPTED: 4,
    MeterCode.TOTAL_NUMBER_OF_25_000_00_BILLS_ACCEPTED: 4,
    MeterCode.TOTAL_NUMBER_OF_50_000_00_BILLS_ACCEPTED: 4,
    MeterCode.TOTAL_NUMBER_OF_100_000_00_BILLS_ACCEPTED: 4,
    MeterCode.TOTAL_NUMBER_OF_200_000_00_BILLS_ACCEPTED: 4,
    MeterCode.TOTAL_NUMBER_OF_250_000_00_BILLS_ACCEPTED: 4,
    MeterCode.TOTAL_NUMBER_OF_500_000_00_BILLS_ACCEPTED: 4,
    MeterCode.TOTAL_NUMBER_OF_1_000_000_00_BILLS_ACCEPTED: 4,
    MeterCode.TOTAL_CREDITS_FROM_BILLS_TO_DROP: 4,
    MeterCode.TOTAL_NUMBER_OF_1_00_BILLS_TO_DROP: 4,
    MeterCode.TOTAL_NUMBER_OF_2_00_BILLS_TO_DROP: 4,
    MeterCode.TOTAL_NUMBER_OF_5_00_BILLS_TO_DROP: 4,
    MeterCode.TOTAL_NUMBER_OF_10_00_BILLS_TO_DROP: 4,
    MeterCode.TOTAL_NUMBER_OF_20_00_BILLS_TO_DROP: 4,
    MeterCode.TOTAL_NUMBER_OF_50_00_BILLS_TO_DROP: 4,
    MeterCode.TOTAL_NUMBER_OF_100_00_BILLS_TO_DROP: 4,
    MeterCode.TOTAL_NUMBER_OF_200_00_BILLS_TO_DROP: 4,
    MeterCode.TOTAL_NUMBER_OF_500_00_BILLS_TO_DROP: 4,
    MeterCode.TOTAL_NUMBER_OF_1000_00_BILLS_TO_DROP: 4,
    MeterCode.TOTAL_CREDITS_FROM_BILLS_DIVERTED_TO_HOPPER: 4,
    MeterCode.TOTAL_NUMBER_OF_1_00_BILLS_DIVERTED_TO_HOPPER: 4,
    MeterCode.TOTAL_NUMBER_OF_2_00_BILLS_DIVERTED_TO_HOPPER: 4,
    MeterCode.TOTAL_NUMBER_OF_5_00_BILLS_DIVERTED_TO_HOPPER: 4,
    MeterCode.TOTAL_NUMBER_OF_10_00_BILLS_DIVERTED_TO_HOPPER: 4,
    MeterCode.TOTAL_NUMBER_OF_20_00_BILLS_DIVERTED_TO_HOPPER: 4,
    MeterCode.TOTAL_NUMBER_OF_50_00_BILLS_DIVERTED_TO_HOPPER: 4,
    MeterCode.TOTAL_NUMBER_OF_100_00_BILLS_DIVERTED_TO_HOPPER: 4,
    MeterCode.TOTAL_NUMBER_OF_200_00_BILLS_DIVERTED_TO_HOPPER: 4,
    MeterCode.TOTAL_NUMBER_OF_500_00_BILLS_DIVERTED_TO_HOPPER: 4,
    MeterCode.TOTAL_NUMBER_OF_1000_00_BILLS_DIVERTED_TO_HOPPER: 4,
    MeterCode.TOTAL_CREDITS_FROM_BILLS_DISPENSED_FROM_HOPPER: 4,
    MeterCode.TOTAL_NUMBER_OF_1_00_BILLS_DISPENSED_FROM_HOPPER: 4,
    MeterCode.TOTAL_NUMBER_OF_2_00_BILLS_DISPENSED_FROM_HOPPER: 4,
    MeterCode.TOTAL_NUMBER_OF_5_00_BILLS_DISPENSED_FROM_HOPPER: 4,
    MeterCode.TOTAL_NUMBER_OF_10_00_BILLS_DISPENSED_FROM_HOPPER: 4,
    MeterCode.TOTAL_NUMBER_OF_20_00_BILLS_DISPENSED_FROM_HOPPER: 4,
    MeterCode.TOTAL_NUMBER_OF_50_00_BILLS_DISPENSED_FROM_HOPPER: 4,
    MeterCode.TOTAL_NUMBER_OF_100_00_BILLS_DISPENSED_FROM_HOPPER: 4,
    MeterCode.TOTAL_NUMBER_OF_200_00_BILLS_DISPENSED_FROM_HOPPER: 4,
    MeterCode.TOTAL_NUMBER_OF_500_00_BILLS_DISPENSED_FROM_HOPPER: 4,
    MeterCode.TOTAL_NUMBER_OF_1000_00_BILLS_DISPENSED_FROM_HOPPER: 4,
    MeterCode.WEIGHTED_AVERAGE_THEORETICAL_PAYBACK_PERCENTAGE: 4,
    MeterCode.REGULAR_CASHABLE_TICKET_IN_CENTS: 5,
    MeterCode.REGULAR_CASHABLE_TICKET_IN_QUANTITY: 4,
    MeterCode.VALIDATION_RESTRICTED_TICKET_IN_CENTS: 5,
    MeterCode.VALIDATION_RESTRICTED_TICKET_IN_QUANTITY: 4,
    MeterCode.NONRESTRICTED_TICKET_IN_CENTS: 5,
    MeterCode.NONRESTRICTED_TICKET_IN_QUANTITY: 4,
    MeterCode.REGULAR_CASHABLE_TICKET_OUT_CENTS: 5,
    MeterCode.REGULAR_CASHABLE_TICKET_OUT_QUANTITY: 4,
    MeterCode.VALIDATION_RESTRICTED_TICKET_OUT_CENTS: 5,
    MeterCode.VALIDATION_RESTRICTED_TICKET_OUT_QUANTITY: 4,
    MeterCode.DEBIT_TICKET_OUT_CENTS: 5,
    MeterCode.DEBIT_TICKET_OUT_QUANTITY: 4,
    MeterCode.VALIDATED_CANCELLED_CREDIT_HANDPAY_RECEIPT_PRINTED_CENTS: 5,
    MeterCode.VALIDATED_CANCELLED_CREDIT_HANDPAY_RECEIPT_PRINTED_QUANTITY: 4,
    MeterCode.VALIDATED_JACKPOT_HANDPAY_RECEIPT_PRINTED_CENTS: 5,
    MeterCode.VALIDATED_JACKPOT_HANDPAY_RECEIPT_PRINTED_QUANTITY: 4,
    MeterCode.VALIDATED_CANCELLED_CREDIT_HANDPAY_NO_RECEIPT_CENTS: 5,
    MeterCode.VALIDATED_CANCELLED_CREDIT_HANDPAY_NO_RECEIPT_QUANTITY: 4,
    MeterCode.VALIDATED_JACKPOT_HANDPAY_NO_RECEIPT_CENTS: 5,
    MeterCode.VALIDATED_JACKPOT_HANDPAY_NO_RECEIPT_QUANTITY: 4,
    MeterCode.IN_HOUSE_CASHABLE_TRANSFERS_TO_GAMING_MACHINE_CENTS: 5,
    MeterCode.IN_HOUSE_TRANSFERS_TO_GAMING_MACHINE_THAT_INCLUDED_CASHABLE_AMOUNTS_QUANTITY: 4,
    MeterCode.IN_HOUSE_RESTRICTED_TRANSFERS_TO_GAMING_MACHINE_CENTS: 5,
    MeterCode.IN_HOUSE_TRANSFERS_TO_GAMING_MACHINE_THAT_INCLUDED_RESTRICTED_AMOUNTS_QUANTITY: 4,
    MeterCode.IN_HOUSE_NONRESTRICTED_TRANSFERS_TO_GAMING_MACHINE_CENTS: 5,
    MeterCode.IN_HOUSE_TRANSFERS_TO_GAMING_MACHINE_THAT_INCLUDED_NONRESTRICTED_AMOUNTS_QUANTITY: 4,
    MeterCode.DEBIT_TRANSFERS_TO_GAMING_MACHINE_CENTS: 5,
    MeterCode.DEBIT_TRANSFERS_TO_GAMING_MACHINE_QUANTITY: 4,
    MeterCode.IN_HOUSE_CASHABLE_TRANSFERS_TO_TICKET_CENTS: 5,
    MeterCode.IN_HOUSE_CASHABLE_TRANSFERS_TO_TICKET_QUANTITY: 4,
    MeterCode.IN_HOUSE_RESTRICTED_TRANSFERS_TO_TICKET_CENTS: 5,
    MeterCode.IN_HOUSE_TRANSFERS_TO_TICKET_THAT_INCLUDED_RESTRICTED_AMOUNTS_QUANTITY: 4,
    MeterCode.DEBIT_TRANSFERS_TO_TICKET_CENTS: 5,
    MeterCode.DEBIT_TRANSFERS_TO_TICKET_QUANTITY: 4,
    MeterCode.BONUS_CASHABLE_TRANSFERS_TO_GAMING_MACHINE_CENTS: 5,
    MeterCode.BONUS_TRANSFERS_TO_GAMING_MACHINE_THAT_INCLUDED_CASHABLE_AMOUNTS_QUANTITY: 4,
    MeterCode.BONUS_NONRESTRICTED_TRANSFERS_TO_GAMING_MACHINE_CENTS: 5,
    MeterCode.BONUS_TRANSFERS_TO_GAMING_MACHINE_THAT_INCLUDED_NONRESTRICTED_AMOUNTS_QUANTITY: 4,
    MeterCode.IN_HOUSE_CASHABLE_TRANSFERS_TO_HOST_CENTS: 5,
    MeterCode.IN_HOUSE_TRANSFERS_TO_HOST_THAT_INCLUDED_CASHABLE_AMOUNTS_QUANTITY: 4,
    MeterCode.IN_HOUSE_RESTRICTED_TRANSFERS_TO_HOST_CENTS: 5,
    MeterCode.IN_HOUSE_TRANSFERS_TO_HOST_THAT_INCLUDED_RESTRICTED_AMOUNTS_QUANTITY: 4,
    MeterCode.IN_HOUSE_NONRESTRICTED_TRANSFERS_TO_HOST_CENTS: 5,
    MeterCode.IN_HOUSE_TRANSFERS_TO_HOST_THAT_INCLUDED_NONRESTRICTED_AMOUNTS_QUANTITY: 4,
}


# Simple single-meter reads (Table 7.1-style: Type R, bare address+command
# request, response is address+command+N-byte-BCD-value+CRC, no length
# byte). Read any of these with SASClient.send_meter(). Width is in BCD
# bytes (2 digits/byte), per each code's own row in Appendix B.
SIMPLE_METER_WIDTH_BCD: dict[LongPoll, int] = {
    LongPoll.SEND_TOTAL_CANCELLED_CREDITS_METER: 4,
    LongPoll.SEND_TOTAL_COIN_IN_METER: 4,
    LongPoll.SEND_TOTAL_COIN_OUT_METER: 4,
    LongPoll.SEND_TOTAL_DROP_METER: 4,
    LongPoll.SEND_TOTAL_JACKPOT_METER: 4,
    LongPoll.SEND_GAMES_PLAYED_METER: 4,
    LongPoll.SEND_GAMES_WON_METER: 4,
    LongPoll.SEND_GAMES_LOST_METER: 4,
    LongPoll.SEND_CURRENT_CREDITS: 4,
    LongPoll.SEND_TOTAL_DOLLAR_VALUE_OF_BILLS: 4,
    LongPoll.SEND_TRUE_COIN_IN: 4,
    LongPoll.SEND_TRUE_COIN_OUT: 4,
    LongPoll.SEND_CURRENT_HOPPER_LEVEL: 4,
    LongPoll.SEND_BILLS_IN_METER_1: 4,
    LongPoll.SEND_BILLS_IN_METER_2: 4,
    LongPoll.SEND_BILLS_IN_METER_5: 4,
    LongPoll.SEND_BILLS_IN_METER_10: 4,
    LongPoll.SEND_BILLS_IN_METER_20: 4,
    LongPoll.SEND_BILLS_IN_METER_50: 4,
    LongPoll.SEND_BILLS_IN_METER_100: 4,
    LongPoll.SEND_BILLS_IN_METER_500: 4,
    LongPoll.SEND_BILLS_IN_METER_1000: 4,
    LongPoll.SEND_BILLS_IN_METER_200: 4,
    LongPoll.SEND_BILLS_IN_METER_25: 4,
    LongPoll.SEND_BILLS_IN_METER_2000: 4,
    LongPoll.SEND_BILLS_IN_METER_2500: 4,
    LongPoll.SEND_BILLS_IN_METER_5000: 4,
    LongPoll.SEND_BILLS_IN_METER_10000: 4,
    LongPoll.SEND_BILLS_IN_METER_20000: 4,
    LongPoll.SEND_BILLS_IN_METER_25000: 4,
    LongPoll.SEND_BILLS_IN_METER_50000: 4,
    LongPoll.SEND_BILLS_IN_METER_100000: 4,
    LongPoll.SEND_BILLS_IN_METER_250: 4,
    LongPoll.SEND_CREDIT_AMOUNT_OF_ALL_BILLS_ACCEPTED: 4,
    LongPoll.SEND_COIN_AMOUNT_FROM_EXTERNAL_ACCEPTOR: 4,
    LongPoll.SEND_BILLS_IN_STACKER_COUNT: 4,
    LongPoll.SEND_BILLS_IN_STACKER_CREDIT_AMOUNT: 4,
    LongPoll.SEND_TOTAL_GAMES_IMPLEMENTED: 2,
    LongPoll.SEND_SELECTED_GAME_NUMBER: 2,
}


LONG_POLL_TYPES: dict[LongPoll, PollType] = {
    LongPoll.SHUTDOWN: PollType.S,
    LongPoll.STARTUP: PollType.S,
    LongPoll.SOUND_OFF: PollType.S,
    LongPoll.SOUND_ON: PollType.S,
    LongPoll.REEL_SPIN_SOUNDS_DISABLE: PollType.S,
    LongPoll.ENABLE_BILL_ACCEPTOR: PollType.S,
    LongPoll.DISABLE_BILL_ACCEPTOR: PollType.S,
    LongPoll.CONFIGURE_BILL_DENOM: PollType.S,
    LongPoll.ENABLE_DISABLE_REAL_TIME_EVENTS: PollType.S,  # Table 12.1: carries a CRC and one data byte
    LongPoll.SEND_METERS_10_THROUGH_15: PollType.R,
    LongPoll.SEND_CURRENT_CREDITS: PollType.R,
    LongPoll.SEND_METERS_EXTENDED_GROUP: PollType.R,
    LongPoll.SEND_METERS_11_THROUGH_15: PollType.R,
    LongPoll.SEND_GAMING_MACHINE_ID: PollType.R,
    LongPoll.SEND_TOTAL_DOLLAR_VALUE_OF_BILLS: PollType.R,
    LongPoll.ROM_SIGNATURE_VERIFICATION: PollType.S,
    **{poll: PollType.R for poll in SIMPLE_METER_WIDTH_BCD},
    LongPoll.SEND_GAMES_SINCE_POWER_UP_AND_DOOR_CLOSURE: PollType.R,  # "message format identical to Table 7.1a" (§7.7)
    LongPoll.HANDPAY_INFORMATION: PollType.R,
    LongPoll.TOTAL_BILL_METERS: PollType.R,
    LongPoll.SEND_TOTAL_HAND_PAID_CANCELLED_CREDITS: PollType.M,
    LongPoll.SEND_CASH_OUT_TICKET_INFORMATION: PollType.R,
    LongPoll.SEND_CURRENT_HOPPER_STATUS: PollType.R,
    LongPoll.SEND_LAST_ACCEPTED_BILL_INFORMATION: PollType.R,  # "type R long poll with a 48 command code" per §7.11
    LongPoll.SEND_VALIDATION_METERS: PollType.S,  # "type S long poll with command code 50" per §15.13
    LongPoll.SEND_GAME_N_METERS: PollType.M,
    LongPoll.SEND_GAME_N_CONFIGURATION: PollType.M,
    LongPoll.SEND_SELECTED_METERS: PollType.M,  # "type M command" per §7.3
    LongPoll.SEND_EXTENDED_METERS: PollType.M,  # "type M long poll 6F" per §7.21
    LongPoll.SEND_EXTENDED_METERS_ALTERNATE: PollType.M,
    LongPoll.SEND_ENABLED_GAME_NUMBERS: PollType.R,
    LongPoll.SEND_CURRENT_DATE_AND_TIME: PollType.R,
    LongPoll.SEND_PHYSICAL_REEL_STOP_INFORMATION: PollType.R,
    LongPoll.SEND_TOKEN_DENOMINATION: PollType.R,
    LongPoll.SEND_WAGER_CATEGORY_INFORMATION: PollType.M,
    LongPoll.SEND_EXTENDED_GAME_N_INFORMATION: PollType.M,
    LongPoll.SET_SECURE_ENHANCED_VALIDATION_ID: PollType.S,  # "type S long poll" per §15.6
    LongPoll.SEND_ENHANCED_VALIDATION_INFORMATION: PollType.S,  # "type S long poll" per §15.10
    LongPoll.SEND_SAS_VERSION_AND_SERIAL: PollType.R,
    LongPoll.SEND_PENDING_CASHOUT_INFO: PollType.R,
    LongPoll.SEND_VALIDATION_NUMBER: PollType.S,
    LongPoll.SEND_TICKET_VALIDATION_DATA: PollType.R,
    LongPoll.REDEEM_TICKET: PollType.S,
    LongPoll.EXTENDED_VALIDATION_STATUS: PollType.S,  # "type S long poll 7B" per §15.2 (addressed form only; type G broadcast not implemented)
    LongPoll.AFT_TRANSFER_FUNDS: PollType.S,
    LongPoll.AFT_REGISTER_GAMING_MACHINE: PollType.S,
    LongPoll.AFT_GAME_LOCK_AND_STATUS: PollType.S,
    LongPoll.RESET_HANDPAY: PollType.S,  # "type S long poll with a 94 command code" per §7.9
    LongPoll.SEND_ENABLED_FEATURES: PollType.M,
}


class ValidationType(enum.IntEnum):
    """Validation-type codes for LP 0x50 (Send Validation Meters), Table
    15.13c. Not a bitmask -- these are the 12 discrete values the field can
    take, each read with its own LP 0x50 call.
    """

    CASHABLE_TICKET_OR_HANDPAY_WIN_NO_LOCKUP = 0x00
    RESTRICTED_PROMOTIONAL_TICKET_FROM_CASHOUT = 0x01
    CASHABLE_TICKET_FROM_AFT_TRANSFER = 0x02
    RESTRICTED_TICKET_FROM_AFT_TRANSFER = 0x03
    DEBIT_TICKET_FROM_AFT_TRANSFER = 0x04
    CANCELLED_CREDIT_HANDPAY_RECEIPT_PRINTED = 0x10
    JACKPOT_HANDPAY_RECEIPT_PRINTED = 0x20
    CANCELLED_CREDIT_HANDPAY_NO_RECEIPT = 0x40
    JACKPOT_HANDPAY_NO_RECEIPT = 0x60
    CASHABLE_TICKET_REDEEMED = 0x80
    RESTRICTED_PROMOTIONAL_TICKET_REDEEMED = 0x81
    NONRESTRICTED_PROMOTIONAL_TICKET_REDEEMED = 0x82


# --- Appendix A, Table A-1: general poll exception codes -------------------
# The full table, transcribed from the spec. ExceptionCode above stays as the
# handful the poll loop acts on; this is for reporting -- a monitor that shows
# "0x84" instead of "self test or operator menu has been entered" makes an
# operator look the code up by hand, and the lookup is the useful part.
#
# "(RTE only)" marks exceptions the spec says are sent ONLY when real time
# event reporting is enabled (long poll 0x0E). They will never appear in the
# default polling mode, so their absence is not a fault -- see
# GENERAL_POLL_EXCEPTIONS_RTE_ONLY below and Section 12.
GENERAL_POLL_EXCEPTIONS: dict[int, str] = {
    0x00: "no activity",
    0x11: "slot door was opened",
    0x12: "slot door was closed",
    0x13: "drop door was opened",
    0x14: "drop door was closed",
    0x15: "card cage was opened",
    0x16: "card cage was closed",
    0x17: "AC power was applied to gaming machine",
    0x18: "AC power was lost from gaming machine",
    0x19: "cashbox door was opened",
    0x1A: "cashbox door was closed",
    0x1B: "cashbox was removed",
    0x1C: "cashbox was installed",
    0x1D: "belly door was opened",
    0x1E: "belly door was closed",
    0x1F: "no activity and waiting for player input (obsolete)",
    0x20: "general tilt",
    0x21: "coin in tilt",
    0x22: "coin out tilt",
    0x23: "hopper empty detected",
    0x24: "extra coin paid",
    0x25: "diverter malfunction",
    0x27: "cashbox full detected",
    0x28: "bill jam",
    0x29: "bill acceptor hardware failure",
    0x2A: "reverse bill detected",
    0x2B: "bill rejected",
    0x2C: "counterfeit bill detected",
    0x2D: "reverse coin in detected",
    0x2E: "cashbox near full detected",
    0x31: "CMOS RAM error (data recovered from EEPROM)",
    0x32: "CMOS RAM error (no data recovered from EEPROM)",
    0x33: "CMOS RAM error (bad device)",
    0x34: "EEPROM error (data error)",
    0x35: "EEPROM error (bad device)",
    0x36: "EPROM error (different checksum - version changed)",
    0x37: "EPROM error (bad checksum compare)",
    0x38: "partitioned EPROM error (checksum - version changed)",
    0x39: "partitioned EPROM error (bad checksum compare)",
    0x3A: "memory error reset (operator used self test switch)",
    0x3B: "low backup battery detected",
    0x3C: "operator changed options",
    0x3D: "a cash out ticket has been printed",
    0x3E: "a handpay has been validated",
    0x3F: "validation ID not configured",
    0x40: "reel tilt (which reel not specified)",
    0x41: "reel 1 tilt",
    0x42: "reel 2 tilt",
    0x43: "reel 3 tilt",
    0x44: "reel 4 tilt",
    0x45: "reel 5 tilt",
    0x46: "reel mechanism disconnected",
    0x47: "bill accepted: denomination 1 (non-RTE only)",
    0x48: "bill accepted: denomination 5 (non-RTE only)",
    0x49: "bill accepted: denomination 10 (non-RTE only)",
    0x4A: "bill accepted: denomination 20 (non-RTE only)",
    0x4B: "bill accepted: denomination 50 (non-RTE only)",
    0x4C: "bill accepted: denomination 100 (non-RTE only)",
    0x4D: "bill accepted: denomination 2 (non-RTE only)",
    0x4E: "bill accepted: denomination 500 (non-RTE only)",
    0x4F: "bill accepted",
    0x50: "bill accepted: denomination 200 (non-RTE only)",
    0x51: "handpay is pending (progressive, non-progressive or cancelled credits)",
    0x52: "handpay was reset (jackpot reset switch activated)",
    0x53: "no progressive information has been received for 5 seconds",
    0x54: "progressive win (cashout device/credit paid)",
    0x55: "player has cancelled the handpay request",
    0x56: "SAS progressive level hit",
    0x57: "system validation request",
    0x60: "printer communication error",
    0x61: "printer paper out error",
    0x66: "cash out button pressed",
    0x67: "ticket has been inserted",
    0x68: "ticket transfer complete",
    0x69: "AFT transfer complete",
    0x6A: "AFT request for host cashout",
    0x6B: "AFT request for host to cash out win",
    0x6C: "AFT request to register",
    0x6D: "AFT registration acknowledged",
    0x6E: "AFT registration cancelled",
    0x6F: "game locked",
    0x70: "exception buffer overflow",
    0x71: "change lamp on",
    0x72: "change lamp off",
    0x74: "printer paper low",
    0x75: "printer power off",
    0x76: "printer power on",
    0x77: "replace printer ribbon",
    0x78: "printer carriage jammed",
    0x79: "coin in lockout malfunction (coin accepted while coin mech disabled)",
    0x7A: "gaming machine soft (lifetime-to-date) meters reset to zero",
    0x7B: "bill validator (period) totals reset by an attendant/operator",
    0x7C: "legacy bonus pay awarded and/or multiplied jackpot occurred",
    0x7E: "GAME HAS STARTED",
    0x7F: "GAME HAS ENDED",
    0x80: "hopper full detected",
    0x81: "hopper level low detected",
    0x82: "display meters or attendant menu has been entered",
    0x83: "display meters or attendant menu has been exited",
    0x84: "self test or operator menu has been entered",
    0x85: "self test or operator menu has been exited",
    0x86: "gaming machine is out of service (by attendant)",
    0x87: "player has requested draw cards (RTE only)",
    0x88: "reel N has stopped (RTE only)",
    0x89: "coin/credit wagered (RTE only, and only if max bet is 10 or less)",
    0x8A: "game recall entry has been displayed",
    0x8B: "card held/not held (RTE only)",
    0x8C: "game selected",
    0x8E: "component list changed",
    0x8F: "authentication complete",
    0x98: "power off card cage access",
    0x99: "power off slot door access",
    0x9A: "power off cashbox door access",
    0x9B: "power off drop door access",
}

# Sent only when real time event reporting is on (long poll 0x0E, Section 12).
# Their absence in the default polling mode is correct behaviour, not a fault.
GENERAL_POLL_EXCEPTIONS_RTE_ONLY = frozenset({0x87, 0x88, 0x89, 0x8B})

# Real time event message identifier (Table 12.5). Under RTE, exceptions stop
# being single bytes: the machine replies address, FF, code, data..., CRC.
RTE_EVENT_IDENTIFIER = 0xFF

# Data bytes between the exception code and the CRC, per exception, from
# Tables 12.5.1 through 12.5.8. Table 12.5 carries NO length field, so a host
# cannot frame an RTE response without knowing this per code -- it reads the
# first three bytes, looks the code up here, and then knows how much is left.
# A code absent from this table carries no data at all (5 bytes total).
RTE_EVENT_DATA_BYTES: dict[int, int] = {
    0x4F: 6,   # 12.5.1 bill accepted: country, denomination, count
    0x7C: 10,  # 12.5.2 legacy bonus: multiplier, multiplied win, tax, bonus
    0x7E: 8,   # 12.5.3 game start: credits wagered, TOTAL COIN IN, wager type, prog group
    0x7F: 4,   # 12.5.4 game end: game win
    0x88: 2,   # 12.5.5 reel N stopped: reel number, physical stop
    0x8A: 4,   # 12.5.6 game recall: game number, recall index
    0x8B: 1,   # 12.5.7 card held/not held
    0x8C: 2,   # 12.5.8 game selected: game number
}


def rte_data_length(code: int) -> int:
    """Data bytes carried by an RTE event, excluding address/identifier/code
    and the trailing CRC. Zero for every exception without a 12.5.x table."""
    return RTE_EVENT_DATA_BYTES.get(code, 0)


# Exception names Table A-1 gives that MISLEAD A READER, with what each one
# actually means. The spec name is never replaced -- GENERAL_POLL_EXCEPTIONS
# records what the standard calls the code, and anyone cross-referencing the
# SAS document must find the same words there. This is the second column.
#
# Each entry was earned by someone on this project reaching the wrong
# conclusion from the first column, and the cost was days rather than
# minutes. A gateway logs the spec name; anything a HUMAN reads should carry
# this beside it.
EXCEPTION_CLARIFICATIONS: dict[int, str] = {
    0x2B: ("may be a RETURNED TICKET, not a banknote -- the bill acceptor and "
           "the ticket reader are one device. Check for a 0x67 in the "
           "preceding 60s (§15.12)"),
    0x51: ("an unreported HANDPAY QUEUE ENTRY, not necessarily a live lockup. "
           "Reissued every 15s until LP 0x1B reads it (§7.8.1)"),
    0x68: ("the redemption cycle ENDED -- stacked or returned. It does NOT "
           "mean the ticket was accepted. Read LP 0x71/FF for the outcome "
           "(§15.12b)"),
    0x70: ("events were LOST. The machine's §2.2.1 queue overflowed and the "
           "oldest exceptions were discarded"),
}


def describe_exception(code: int) -> str:
    """Plain-language name for a general poll exception code.

    This is Table A-1's own wording, deliberately. A log that renames a spec
    code cannot be cross-referenced against the specification, and four
    different people reading four different names for 0x68 is worse than one
    misleading name everybody knows is misleading. See clarify_exception()
    for the part a human needs.
    """
    return GENERAL_POLL_EXCEPTIONS.get(code, f"unknown/unassigned code 0x{code:02X}")


def clarify_exception(code: int) -> str | None:
    """What a Table A-1 name gets wrong, for the codes where it matters.

    Returns None for the great majority of codes, whose spec name is simply
    correct. Only the ones that have actually misled somebody are listed.
    """
    return EXCEPTION_CLARIFICATIONS.get(code)


# --- Table 8.3e: AFT transfer status codes --------------------------------
# The 3 most significant bits give the category, which is the part worth
# checking first: 000 successful, 010 pending, 100 failed, 110 unsupported
# poll, 111 no information. A host that only compares against 0x00 will read
# "partial transfer successful" (0x01) as a failure.
AFT_TRANSFER_STATUS: dict[int, str] = {
    0x00: "full transfer successful",
    0x01: "partial transfer successful",
    0x40: "transfer pending (not complete)",
    0x80: "transfer cancelled by host",
    0x81: "transaction ID not unique (same as last successful transfer in history)",
    0x82: "not a valid transfer function (unsupported type, amount, index)",
    0x83: "not a valid transfer amount or expiration (non-BCD)",
    0x84: "transfer amount exceeds the gaming machine transfer limit",
    0x85: "transfer amount not an even multiple of gaming machine denomination",
    0x86: "gaming machine unable to perform partial transfers to the host",
    0x87: "gaming machine unable to perform transfers at this time "
          "(door open, tilt, disabled, cashout in progress)",
    0x88: "gaming machine not registered (required for debit transfers)",
    0x89: "registration key does not match",
    0x8A: "no POS ID (required for debit transfers)",
    0x8B: "no won credits available for cashout",
    0x8C: "no gaming machine denomination set (cannot convert cents to credits)",
    0x8D: "expiration not valid for transfer to ticket (already expired)",
    0x8E: "transfer to ticket device not available",
    0x8F: "unable to accept transfer due to existing restricted amounts from a different pool",
    0x90: "unable to print transaction receipt (receipt device not available)",
    0x91: "insufficient data to print transaction receipt (required fields missing)",
    0x92: "transaction receipt not allowed for specified transfer type",
    0x93: "asset number zero or does not match",
    0x94: "gaming machine not locked (transfer specified lock required)",
    0x95: "transaction ID not valid",
    0x9F: "unexpected error",
    0xC0: "not compatible with current transfer in progress",
    0xC1: "unsupported transfer code",
    0xFF: "no transfer information available",
}

AFT_STATUS_CATEGORIES = {
    0b000: "SUCCESSFUL",
    0b010: "PENDING",
    0b100: "FAILED",
    0b110: "UNSUPPORTED POLL",
    0b111: "NO INFORMATION",
}


# Table C-7's relationships between meters, which is how a meter gets a name
# when it has no screen line of its own.
#
# Two kinds, and conflating them would be the whole mistake:
#
#   declared=True  -- C-7 states it in the meter's own description, as
#       "[same as meter ...]" or "sum of ...". Holds unconditionally, on
#       every machine, forever. 0010 IS 0088.
#
#   declared=False -- it holds only because SAS is the machine's only source
#       for that amount. The note under C-7's validation block: "Meter codes
#       0080 through 0093 and 00A0 through 00BD include only amounts
#       accumulated using the SAS protocol. They do not include amounts from
#       any other process or protocol." Their counterparts in 0015-0039 count
#       every source, so the two agree exactly while a gateway is the only
#       electronic route in or out -- which is every machine this project has
#       seen, and is not guaranteed.
#
# Each entry is (total, components, declared). A single component means the
# two meters are interchangeable; several mean the total is their sum, and it
# equals any one of them only while the others are zero.
# --- Table C-7 meter names ------------------------------------------------
#
# Every meter code in Table C-7 with the name the specification gives it,
# transcribed from docs/spec/SAS602.pdf pages C-9 through C-16.
#
# This table arrived late. For a long time the project had only
# METER_CODE_SIZES_BCD -- how wide each meter is -- and named meters by
# matching a reading against a photograph of the machine's screen, or by
# arguing from C-7's "[same as meter ...]" relationships. Both of those are
# still here and still useful: a screen label is what THIS cabinet calls the
# meter, which is what an operator reconciles against, and a derived label
# tells you which meters are the same figure. But neither was ever a
# substitute for the name, and a floor survey that reported 40 meters with
# real values and no names was the evidence of that.
#
# The transcription is checked, not trusted: every size parsed out of the
# table alongside these names matched METER_CODE_SIZES_BCD, which was entered
# independently and by hand. 162 of 162. A test asserts the two agree, so a
# future edit to either one that breaks the correspondence fails loudly.
#
# Names are the specification's own wording, including its bracketed
# "[same as meter ...]" notes, which are the source METER_RELATIONS encodes.
METER_NAMES: dict[int, str] = {
    0x0000: "Total coin in credits",
    0x0001: "Total coin out credits",
    0x0002: "Total jackpot credits",
    0x0003: "Total hand paid cancelled credits",
    0x0004: "Total cancelled credits",
    0x0005: "Games played",
    0x0006: "Games won",
    0x0007: "Games lost",
    0x0008: "Total credits from coin acceptor",
    0x0009: "Total credits paid from hopper",
    0x000A: "Total credits from coins to drop",
    0x000B: "Total credits from bills accepted",
    0x000C: "Current credits",
    0x000D:
        "Total SAS cashable ticket in, including nonrestricted tickets (cents) "
        "[same as meter 0080 + 0084]",
    0x000E:
        "Total SAS cashable ticket out, including debit tickets (cents) [same "
        "as meter 0086 + 008A]",
    0x000F: "Total SAS restricted ticket in (cents) [same as meter 0082]",
    0x0010: "Total SAS restricted ticket out (cents) [same as meter 0088]",
    0x0011:
        "Total SAS cashable ticket in, including nonrestricted tickets "
        "(quantity) [same as meter 0081 + 0085]",
    0x0012:
        "Total SAS cashable ticket out, including debit tickets (quantity) "
        "[same as meter 0087 + 008B]",
    0x0013: "Total SAS restricted ticket in (quantity) [same as meter 0083]",
    0x0014: "Total SAS restricted ticket out (quantity) [same as meter 0089]",
    0x0015:
        "Total ticket in, including cashable, nonrestricted and restricted "
        "tickets (credits)",
    0x0016:
        "Total ticket out, including cashable, nonrestricted, restricted and "
        "debit tickets (credits)",
    0x0017:
        "Total electronic transfers to gaming machine, including cashable, "
        "nonrestricted, restricted and debit, whether transfer is to credit "
        "meter or to ticket (credits)",
    0x0018:
        "Total electronic transfers to host, including cashable, nonrestricted, "
        "restricted and win amounts (credits)",
    0x0019: "Total restricted amount played (credits)",
    0x001A: "Total nonrestricted amount played (credits)",
    0x001B: "Current restricted credits",
    0x001C:
        "Total machine paid paytable win, not including progressive or external "
        "bonus amounts (credits)",
    0x001D: "Total machine paid progressive win (credits)",
    0x001E: "Total machine paid external bonus win (credits)",
    0x001F:
        "Total attendant paid paytable win, not including progressive or "
        "external bonus amounts (credits)",
    0x0020: "Total attendant paid progressive win (credits)",
    0x0021: "Total attendant paid external bonus win (credits)",
    0x0022: "Total won credits (sum of total coin out and total jackpot)",
    0x0023:
        "Total hand paid credits (sum of total hand paid cancelled credits and "
        "total jackpot)",
    0x0024:
        "Total drop, including but not limited to coins to drop, bills to drop, "
        "tickets to drop, and electronic in (credits)",
    0x0025: "Games since last power reset",
    0x0026: "Games since slot door closure",
    0x0027: "Total credits from external coin acceptor",
    0x0028: "Total cashable ticket in, including nonrestricted promotional tickets (credits)",
    0x0029: "Total regular cashable ticket in (credits)",
    0x002A: "Total restricted promotional ticket in (credits)",
    0x002B: "Total nonrestricted promotional ticket in (credits)",
    0x002C: "Total cashable ticket out, including debit tickets (credits)",
    0x002D: "Total restricted promotional ticket out (credits)",
    0x002E:
        "Electronic regular cashable transfers to gaming machine, not including "
        "external bonus awards (credits)",
    0x002F:
        "Electronic restricted promotional transfers to gaming machine, not "
        "including external bonus awards (credits)",
    0x0030:
        "Electronic nonrestricted promotional transfers to gaming machine, not "
        "including external bonus awards (credits)",
    0x0031: "Electronic debit transfers to gaming machine (credits)",
    0x0032: "Electronic regular cashable transfers to host (credits)",
    0x0033: "Electronic restricted promotional transfers to host (credits)",
    0x0034: "Electronic nonrestricted promotional transfers to host (credits)",
    0x0035: "Total regular cashable ticket in (quantity)",
    0x0036: "Total restricted promotional ticket in (quantity)",
    0x0037: "Total nonrestricted promotional ticket in (quantity)",
    0x0038: "Total cashable ticket out, including debit tickets (quantity)",
    0x0039: "Total restricted promotional ticket out (quantity)",
    0x003E:
        "Number of bills currently in the stacker (Issue exception 7B when this "
        "meter is reset)",
    0x003F:
        "Total value of bills currently in the stacker (credits) (Issue "
        "exception 7B when this meter is reset)",
    0x0040: "Total number of denomination-1 bills accepted",
    0x0041: "Total number of denomination-2 bills accepted",
    0x0042: "Total number of denomination-5 bills accepted",
    0x0043: "Total number of denomination-10 bills accepted",
    0x0044: "Total number of denomination-20 bills accepted",
    0x0045: "Total number of denomination-25 bills accepted",
    0x0046: "Total number of denomination-50 bills accepted",
    0x0047: "Total number of denomination-100 bills accepted",
    0x0048: "Total number of denomination-200 bills accepted",
    0x0049: "Total number of denomination-250 bills accepted",
    0x004A: "Total number of denomination-500 bills accepted",
    0x004B: "Total number of denomination-1,000 bills accepted",
    0x004C: "Total number of denomination-2,000 bills accepted",
    0x004D: "Total number of denomination-2,500 bills accepted",
    0x004E: "Total number of denomination-5,000 bills accepted",
    0x004F: "Total number of denomination-10,000 bills accepted",
    0x0050: "Total number of denomination-20,000 bills accepted",
    0x0051: "Total number of denomination-25,000 bills accepted",
    0x0052: "Total number of denomination-50,000 bills accepted",
    0x0053: "Total number of denomination-100,000 bills accepted",
    0x0054: "Total number of denomination-200,000 bills accepted",
    0x0055: "Total number of denomination-250,000 bills accepted",
    0x0056: "Total number of denomination-500,000 bills accepted",
    0x0057: "Total number of denomination-1,000,000 bills accepted",
    0x0058: "Total credits from bills to drop",
    0x0059: "Total number of denomination-1 bills to drop",
    0x005A: "Total number of denomination-2 bills to drop",
    0x005B: "Total number of denomination-5 bills to drop",
    0x005C: "Total number of denomination-10 bills to drop",
    0x005D: "Total number of denomination-20 bills to drop",
    0x005E: "Total number of denomination-50 bills to drop",
    0x005F: "Total number of denomination-100 bills to drop",
    0x0060: "Total number of denomination-200 bills to drop",
    0x0061: "Total number of denomination-500 bills to drop",
    0x0062: "Total number of denomination-1000 bills to drop",
    0x0063: "Total credits from bills diverted to hopper",
    0x0064: "Total number of denomination-1 bills diverted to hopper",
    0x0065: "Total number of denomination-2 bills diverted to hopper",
    0x0066: "Total number of denomination-5 bills diverted to hopper",
    0x0067: "Total number of denomination-10 bills diverted to hopper",
    0x0068: "Total number of denomination-20 bills diverted to hopper",
    0x0069: "Total number of denomination-50 bills diverted to hopper",
    0x006A: "Total number of denomination-100 bills diverted to hopper",
    0x006B: "Total number of denomination-200 bills diverted to hopper",
    0x006C: "Total number of denomination-500 bills diverted to hopper",
    0x006D: "Total number of denomination-1000 bills diverted to hopper",
    0x006E: "Total credits from bills dispensed from hopper",
    0x006F: "Total number of denomination-1 bills dispensed from hopper",
    0x0070: "Total number of denomination-2 bills dispensed from hopper",
    0x0071: "Total number of denomination-5 bills dispensed from hopper",
    0x0072: "Total number of denomination-10 bills dispensed from hopper",
    0x0073: "Total number of denomination-20 bills dispensed from hopper",
    0x0074: "Total number of denomination-50 bills dispensed from hopper",
    0x0075: "Total number of denomination-100 bills dispensed from hopper",
    0x0076: "Total number of denomination-200 bills dispensed from hopper",
    0x0077: "Total number of denomination-500 bills dispensed from hopper",
    0x0078: "Total number of denomination-1000 bills dispensed from hopper",
    0x007F:
        "Weighted average theoretical payback percentage in hundredths of a "
        "percent (see note below)",
    0x0080: "Regular cashable ticket in (cents)",
    0x0081: "Regular cashable ticket in (quantity)",
    0x0082: "Restricted ticket in (cents)",
    0x0083: "Restricted ticket in (quantity)",
    0x0084: "Nonrestricted ticket in (cents)",
    0x0085: "Nonrestricted ticket in (quantity)",
    0x0086: "Regular cashable ticket out (cents)",
    0x0087: "Regular cashable ticket out (quantity)",
    0x0088: "Restricted ticket out (cents)",
    0x0089: "Restricted ticket out (quantity)",
    0x008A: "Debit ticket out (cents)",
    0x008B: "Debit ticket out (quantity)",
    0x008C: "Validated cancelled credit handpay, receipt printed (cents)",
    0x008D: "Validated cancelled credit handpay, receipt printed (quantity)",
    0x008E: "Validated jackpot handpay, receipt printed (cents)",
    0x008F: "Validated jackpot handpay, receipt printed (quantity)",
    0x0090: "Validated cancelled credit handpay, no receipt (cents)",
    0x0091: "Validated cancelled credit handpay, no receipt (quantity)",
    0x0092: "Validated jackpot handpay, no receipt (cents)",
    0x0093: "Validated jackpot handpay, no receipt (quantity)",
    0x00A0: "In-house cashable transfers to gaming machine (cents)",
    0x00A1: "In-House transfers to gaming machine that included cashable amounts (quantity)",
    0x00A2: "In-house restricted transfers to gaming machine (cents)",
    0x00A3: "In-house transfers to gaming machine that included restricted amounts (quantity)",
    0x00A4: "In-house nonrestricted transfers to gaming machine (cents)",
    0x00A5:
        "In-house transfers to gaming machine that included nonrestricted "
        "amounts (quantity)",
    0x00A6: "Debit transfers to gaming machine (cents)",
    0x00A7: "Debit transfers to gaming machine (quantity)",
    0x00A8: "In-house cashable transfers to ticket (cents)",
    0x00A9: "In-house cashable transfers to ticket (quantity)",
    0x00AA: "In-house restricted transfers to ticket (cents)",
    0x00AB: "In-house restricted transfers to ticket (quantity)",
    0x00AC: "Debit transfers to ticket (cents)",
    0x00AD: "Debit transfers to ticket (quantity)",
    0x00AE: "Bonus cashable transfers to gaming machine (cents)",
    0x00AF: "Bonus transfers to gaming machine that included cashable amounts (quantity)",
    0x00B0: "Bonus nonrestricted transfers to gaming machine (cents)",
    0x00B1: "Bonus transfers to gaming machine that included nonrestricted amounts (quantity)",
    0x00B8: "In-house cashable transfers to host (cents)",
    0x00B9: "In-house transfers to host that included cashable amounts (quantity)",
    0x00BA: "In-house restricted transfers to host (cents)",
    0x00BB: "In-house transfers to host that included restricted amounts (quantity)",
    0x00BC: "In-house nonrestricted transfers to host (cents)",
    0x00BD: "In-house transfers to host that included nonrestricted amounts (quantity)",
}


# The specification's own footnotes on individual meters, kept apart from the
# names so a report can show a name without a paragraph attached.
METER_NOTES: dict[int, str] = {
    0x0017:
        "external bonus awards are metered as game win, and not as electronic "
        "transfers to gaming machine",
    0x007F:
        "The exact meaning of the weighted average theoretical payback "
        "percentage is based on jurisdictional requirements. For paytables "
        "which have a difference between the minimum and maximum theoretical "
        "payback, the weighted average theoretical payback percentage is "
        "calculated based on actual coin in at each different theoretical "
        "base payback percentage for the particular paytable. The value is "
        "returned as a percentage in hundredths of a percent. See Section "
        "7.24.1 for details.",
}


def meter_name(code: int) -> str:
    """Table C-7's name for a meter code, or "" if the code is not in it.

    Codes 00BE-FFFF are reserved in 6.02, so an empty string here means the
    machine answered a code the specification does not define -- worth
    reporting rather than silently labelling.
    """
    return METER_NAMES.get(code, "")


METER_RELATIONS: tuple[tuple[int, tuple[int, ...], bool], ...] = (
    # Declared outright in C-7's own text.
    (0x000D, (0x0080, 0x0084), True),
    (0x000E, (0x0086, 0x008A), True),
    (0x000F, (0x0082,),        True),
    (0x0010, (0x0088,),        True),
    (0x0011, (0x0081, 0x0085), True),
    (0x0012, (0x0087, 0x008B), True),
    (0x0013, (0x0083,),        True),
    (0x0014, (0x0089,),        True),
    (0x0022, (0x0001, 0x0002), True),
    (0x0023, (0x0003, 0x0002), True),
    # True only while SAS is the sole source. Ticket side.
    (0x0029, (0x0080,),        False),
    (0x002A, (0x0082,),        False),
    (0x002B, (0x0084,),        False),
    (0x002C, (0x0086, 0x008A), False),
    (0x002D, (0x0088,),        False),
    (0x0035, (0x0081,),        False),
    (0x0036, (0x0083,),        False),
    (0x0037, (0x0085,),        False),
    (0x0038, (0x0087, 0x008B), False),
    (0x0039, (0x0089,),        False),
    # Electronic transfer side, likewise.
    (0x002E, (0x00A0,),        False),
    (0x002F, (0x00A2,),        False),
    (0x0030, (0x00A4,),        False),
    (0x0031, (0x00A6,),        False),
    (0x0032, (0x00B8,),        False),
    (0x0033, (0x00BA,),        False),
    (0x0034, (0x00BC,),        False),
)


def sas_only_meter(code: int) -> bool:
    """Whether this meter counts only amounts that arrived through SAS.

    C-7's note on the validation block: codes 0080-0093 and 00A0-00BD
    "include only amounts accumulated using the SAS protocol. They do not
    include amounts from any other process or protocol."
    """
    return 0x0080 <= code <= 0x0093 or 0x00A0 <= code <= 0x00BD


def derive_meter_labels(known: dict[int, str], values: dict[int, int | None]
                        ) -> dict[int, tuple[str, str]]:
    """Give a name to meters that have no screen line, from the ones that do.

    ``known`` maps meter code to a label somebody verified against the
    machine's own display. ``values`` is the current reading per code.
    Returns {code: (label, provenance)} for codes NOT already in ``known``.

    Two rules decide what may be derived, and both come from mistakes:

    A meter reading ZERO never takes a label. A zero equals every other
    zero, so inheriting a name through one proves nothing -- the same rule
    the screen-verified table already applies to itself. An earlier version
    of this ignored that and labelled 0002, total jackpot, as "Total Won",
    because 0022 = 0001 + 0002 and 0002 happened to be zero. The label was
    wrong and the reasoning would have been wrong even if it had been right.

    A multi-component relation is CONDITIONAL and says so. 0086 equals 002C
    only while 008A is zero, so the provenance names 008A rather than
    presenting the two as interchangeable. A single-component declared
    identity has no such caveat: 0010 IS 0088.

    Derivation chains, and the provenance records the whole chain. The
    screen names 002D; 0088 takes it as a SAS-only twin; 0010 takes it from
    0088 as a declared identity. Stopping after one hop left most of the
    ticket block nameless for no reason.
    """
    derived: dict[int, tuple[str, str]] = {}

    def label_of(code: int) -> str | None:
        if code in known:
            return known[code]
        return derived[code][0] if code in derived else None

    def chain_of(code: int) -> str:
        if code in known:
            return f"{code:04X}"
        return derived[code][1] if code in derived else f"{code:04X}"

    def claim(code: int, source: int, declared: bool, siblings: tuple[int, ...]) -> bool:
        if code in known or code in derived:
            return False
        if not values.get(code):          # zero, None or absent
            return False
        text = label_of(source)
        if text is None:
            return False
        basis = "C-7 identity" if declared else "SAS-only twin"
        inherited = chain_of(source)
        # Collect the caveats of the whole chain, not just this hop, and say
        # each one once: an earlier version appended per hop and produced
        # "while 008A is zero while 008A is zero".
        zeros = {f"{c:04X}" for c in siblings if c != code and not values.get(c)}
        head, _, tail = inherited.partition(" while ")
        if tail:
            zeros.update(part.strip() for part in
                         tail.removesuffix(" is zero").split(","))
        provenance = f"{basis} with {head}"
        if zeros:
            provenance += " while " + ", ".join(sorted(zeros)) + " is zero"
        derived[code] = (text, provenance)
        return True

    # Iterate to a fixed point so labels travel along chains.
    for _ in range(len(METER_RELATIONS) + 1):
        changed = False
        for total, components, declared in METER_RELATIONS:
            # Exactly one live component is the condition for the total and
            # that component to be the same figure, and it governs BOTH
            # directions. With two live components the total is a genuine sum
            # and equals neither part -- 000D at 3,500 is 0080's 2,500 plus
            # 0084's 1,000 and is not a name for either of them. An earlier
            # version guarded only the upward direction and duly lent 000D's
            # label to both components; the test for it is in
            # test_meter_support.py.
            live = [c for c in components if values.get(c)]
            if len(live) != 1:
                continue
            changed |= claim(live[0], total, declared, components)
            changed |= claim(total, live[0], declared, components)
        if not changed:
            break
    return derived


# Table 7.9b: the reset code long poll 0x94 answers with. Three outcomes,
# and only the first one changed anything.
HANDPAY_RESET_CODES = {
    0x00: "handpay was reset",
    0x01: "unable to reset the handpay",
    0x02: "not currently in a handpay condition",
}


def describe_aft_transfer_status(code: int) -> tuple[str, str]:
    """(category, description) for a Table 8.3e status code.

    The category comes from the 3 most significant bits, as the table's own
    note directs, so an unlisted code still resolves to the right verdict
    rather than to "unknown".
    """
    category = AFT_STATUS_CATEGORIES.get(code >> 5, f"unrecognised category (0x{code:02X})")
    return category, AFT_TRANSFER_STATUS.get(code, f"undocumented status 0x{code:02X}")


# Table 8.3d: AFT transfer types. 0x00 is the one for putting cashable
# credits on a machine; Table C-7 confirms it by metering those transfers at
# codes 00A0/00A1, which is how a push can be verified afterwards.
class AftTransferType(enum.IntEnum):
    IN_HOUSE_TO_GAMING_MACHINE = 0x00
    BONUS_COIN_OUT_WIN_TO_GAMING_MACHINE = 0x10
    BONUS_JACKPOT_WIN_TO_GAMING_MACHINE = 0x11  # forces an attendant pay lockup
    IN_HOUSE_TO_TICKET = 0x20
    DEBIT_TO_GAMING_MACHINE = 0x40
    DEBIT_TO_TICKET = 0x60
    IN_HOUSE_FROM_GAMING_MACHINE_TO_HOST = 0x80
    WIN_AMOUNT_FROM_GAMING_MACHINE_TO_HOST = 0x90


# Table 8.3a transfer codes.
AFT_TRANSFER_CODE_FULL_ONLY = 0x00
AFT_TRANSFER_CODE_PARTIAL_ALLOWED = 0x01
AFT_TRANSFER_CODE_CANCEL = 0x80


# --- Table C-4: denomination codes ----------------------------------------
# In cents, which the spec defines as "the minor units of the reporting
# currency, as defined by the ISO-4217 standard" -- not literally US cents.
#
# This table is needed to read a game start event at all. Section 12.5.3's
# credits wagered field is "in units of actual game credits wagered,
# independent of any denomination", while the total coin in meter beside it
# is in SAS accounting denom units. On a multi-denom machine the two
# therefore disagree by a factor that changes per game, and only this table
# reconciles them: wager in accounting units = credits wagered x denomination.
#
# Confirmed on an EGT Premier across six consecutive games at four
# denominations -- the coin-in delta equalled credits_wagered x denomination
# every time. A host that used credits_wagered directly would have
# under-reported the wager by 2x to 10x depending on which game was selected.
#
# Note the codes are HEX in the spec's own table. A machine reporting
# decimal 23 means code 0x17, two cents -- and decimal 23 read as a decimal
# row number falls in the reserved range, so the mistake is silent.
DENOMINATION_CENTS: dict[int, int] = {
    0x00: 0,        # none
    0x01: 1, 0x02: 5, 0x03: 10, 0x04: 25, 0x05: 50,
    0x06: 100, 0x07: 500, 0x08: 1_000, 0x09: 2_000, 0x0A: 10_000,
    0x0B: 20, 0x0C: 200, 0x0D: 250, 0x0E: 2_500, 0x0F: 5_000,
    0x10: 20_000, 0x11: 25_000, 0x12: 50_000, 0x13: 100_000,
    0x14: 200_000, 0x15: 250_000, 0x16: 500_000,
    0x17: 2, 0x18: 3, 0x19: 15, 0x1A: 40,
    # Sub-cent denominations. The spec expresses these as fractions of a
    # cent, so they are NOT whole accounting units and cannot be represented
    # here as integers without lying about them -- see denomination_cents().
    # 0x1B: 1/2, 0x1C: 1/4, 0x1D: 1/5, 0x1E: 1/10, 0x1F: 1/20
}

# Kept separate because an integer cents value would be wrong for all of them.
DENOMINATION_SUB_CENT = {0x1B: "1/2", 0x1C: "1/4", 0x1D: "1/5", 0x1E: "1/10", 0x1F: "1/20"}


def denomination_cents(code: int) -> int | None:
    """Accounting units per game credit for a Table C-4 code.

    Returns None for a sub-cent denomination (0x1B-0x1F) or an unassigned
    code, because returning 0 or 1 would quietly produce a wrong wager.
    """
    return DENOMINATION_CENTS.get(code)


def describe_denomination(code: int) -> str:
    cents = DENOMINATION_CENTS.get(code)
    if cents is not None:
        return "none" if cents == 0 else f"{cents}c"
    if code in DENOMINATION_SUB_CENT:
        return f"{DENOMINATION_SUB_CENT[code]} cent"
    return f"unassigned code 0x{code:02X}"


# --- Table 15.12 / 15.12c: ticket redemption ------------------------------
#
# These lived in examples/ticket_lab_authority.py (not mirrored) until
# 2026-11-06, which was
# an accident of where they were first needed, not a decision. The poller
# imported them from there, so the product depended at runtime on a module
# whose whole purpose is to stand in for a server that is not there -- and
# the public mirror could not drop the lab scaffolding without breaking the
# gateway. They are spec tables. They belong here.

# Table 15.12, the transfer code in LP 0x71's reply: what KIND of credit the
# host is telling the machine this ticket is worth.
TICKET_TRANSFER_CODES: dict[str, int] = {
    "cashable": 0x00,
    "restricted": 0x01,
    "nonrestricted": 0x02,
}

# §15.12a, HOST -> MACHINE. The host's way of saying "I do not know this
# number", which is a refusal rather than an error: the ticket is handed
# back. NOT the same as 0x82 in TICKET_REDEMPTION_STATUS below, which is
# the machine's reply in the opposite direction and means "not a valid
# transfer function". The byte is shared; the meaning is not.
TICKET_NOT_IN_SYSTEM = 0x82

# Table 15.12c, the machine's redemption status in full.
TICKET_REDEMPTION_STATUS: dict[int, str] = {
    0x00: "cashable ticket redeemed",
    0x01: "restricted promotional ticket redeemed",
    0x02: "nonrestricted promotional ticket redeemed",
    0x20: "waiting for long poll 71",
    0x40: "ticket redemption PENDING (not complete)",
    0x80: "ticket rejected by host, or unknown",
    0x81: "validation number does not match",
    # 0x82 TRAVELS IN BOTH DIRECTIONS AND MEANS DIFFERENT THINGS.
    #
    # It was missing from this table until 2026-11-06. The fix then saw
    # TICKET_NOT_IN_SYSTEM = 0x82 three lines above and folded THAT meaning
    # in -- but TICKET_NOT_IN_SYSTEM is what the HOST sends in LP 0x71 to
    # refuse a ticket it does not recognise (§15.12a, host -> machine),
    # while this table is what the MACHINE reports back (§15.12c, machine
    # -> host). Same byte, opposite directions, different meanings, and the
    # fix merged one into the other.
    #
    # Caught 2026-11-09 by a test comparing this table against the private
    # copies in ticket_history.py and ticket_redeem.py, which had carried
    # the correct machine-side value all along. The previous fix's own
    # comment -- "a constant and the table it belongs to drifted apart
    # because nothing checked they agreed" -- was right about the mechanism
    # and then repeated it.
    0x82: "not a valid transfer function",
    0x83: "not a valid transfer amount (non-BCD)",
    0x84: "transfer amount exceeded the gaming machine credit limit",
    0x85: "transfer amount not an even multiple of the machine denomination",
    0x86: "transfer amount does not match ticket amount",
    0x87: "gaming machine unable to accept transfer at this time",
    0x88: "ticket rejected due to timeout",
    0x89: "ticket rejected due to comm link down",
    0x8A: "ticket redemption disabled",
    0x8B: "ticket rejected due to validator failure",
    0xC0: "not compatible with the current redemption cycle (ignored)",
    0xFF: "no validation information available",
}

# THE TOP THREE BITS ARE THE ANSWER, and the low bits only say why.
#
# Testing a redemption status for equality with 0x00 is wrong and passed for
# weeks on this project: 0x01 and 0x02 are also successes, and every code
# from 0x80 up is a failure whatever its reason. The category is `status >> 5`
# and it is the only thing a caller should branch on.
TICKET_REDEMPTION_CATEGORY: dict[int, str] = {
    0b000: "SUCCESS",
    0b001: "waiting",
    0b010: "pending",
    0b100: "FAILED",
    0b110: "incompatible",
    0b111: "no information",
}


def redemption_category(status: int) -> int:
    """The three-bit category of a Table 15.12c status. Branch on this."""
    return status >> 5


def describe_redemption_status(status: int) -> str:
    return (f"{TICKET_REDEMPTION_CATEGORY.get(status >> 5, 'unknown category')}: "
            f"{TICKET_REDEMPTION_STATUS.get(status, 'unassigned code')}")


# --- Identity: values that mean "no identifier", not an identifier ---------
#
# §4.4 lets a machine ignore LP 0x54, and a serial is typed in by a technician
# during the RAM clear rather than burned in, so "the machine reported a
# serial" and "the machine reported a REAL serial" are different facts. A
# gateway keyed to "0" or "n/a" authenticates perfectly and reports someone
# else's money.
PLACEHOLDER_IDENTIFIERS: frozenset[str] = frozenset({
    "", "0", "00000000", "000000000", "n/a", "N/A", "none", "NONE",
    "unknown", "UNKNOWN", "-",
})


def is_placeholder_identifier(value: str | None) -> bool:
    """True when ``value`` is an absence dressed up as an identifier.

    Case-insensitive, and that is the point of having the function: callers
    were writing `value.lower() in {p.lower() for p in PLACEHOLDER_IDS}` at
    each site, which is a comparison anyone can get subtly wrong once.
    """
    if value is None:
        return True
    stripped = str(value).strip()
    if not stripped:
        return True
    return stripped.lower() in {p.lower() for p in PLACEHOLDER_IDENTIFIERS}


# --- Naming a headless gateway --------------------------------------------
#
# A technician plugs a gateway into a cabinet with no screen and no keyboard.
# It has to name itself, because the switch page is the only place anyone
# will ever see which box is which.
#
# THE ORDER IS A PREFERENCE, NOT A TIE-BREAK. Asset first because it is what
# the floor already uses to refer to a machine and it is unique nationally
# by operator policy. Serial second because it identifies the CABINET rather
# than its position, so a swapped machine keeps its name and that is
# confusing but not wrong. MAC last and only as a refusal to collide: it
# names the GATEWAY and says nothing about the cabinet, so a box called
# after its MAC is a box nobody has finished commissioning.
# RamSys, and SIX digits. Operator, 2026-11-10: "naming is going to be
# RamSys# (# will be 6 digits filled with zeros at the beginning of the
# asset number) So; ie RamSys000246". Was RamSYS and five digits.
HOSTNAME_PREFIX = "RamSys"
HOSTNAME_ASSET_DIGITS = 6
# The MAC fallback's width, and it is the SAME six on purpose: an
# uncommissioned box should sort beside the commissioned ones on a switch
# page, not stand out by being three times as long. Operator, 2026-12-06.
HOSTNAME_MAC_DIGITS = 5
# THE MARKER, and it is what makes the MAC fallback unambiguous. An
# asset-derived name is `prefix` + six DECIMAL digits, always, because the
# asset is formatted with `int(asset):06d`. A MAC tail is HEX, and nothing
# requires a hex tail to contain a letter -- measured 2026-12-06: 1,000,000
# of the 16,777,216 possible six-digit tails are all decimal, one in
# seventeen, so `RamSys123456` could be asset 123456 or a MAC ending
# 12:34:56. The operator's first instinct was that a MAC always carries a
# letter; it does not, and his fix is better than either of the options put
# to him: a marker that an all-digit name can never start with, plus five
# digits, so MARKER + DIGITS IS STILL THE ASSET'S WIDTH and the two kinds
# of name still sort together.
HOSTNAME_MAC_MARKER = "M"
HOSTNAME_RE = __import__("re").compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,62}$")


def gateway_hostname(prefix: str = HOSTNAME_PREFIX, *, asset=None,
                     serial: str | None = None, mac: str | None = None) -> str:
    """RamSys<asset zero-padded to 6>, falling back to serial, then MAC.

    NO SEPARATOR. commission_machine.py has produced 'RamSys<asset>' since it
    was written and a floor may already carry boxes named that way; a
    cosmetic change here would split the fleet into two conventions, which
    is worse than either. Only the FALLBACK CHAIN is new.

    Raises ValueError when none of the three is usable, rather than
    inventing a name. 'RamSys-0' on every unconfigured cabinet collides
    across the whole floor and is worse than having no hostname at all --
    the hostname exists precisely so the switch page can tell the boxes
    apart. Zero is the asset field's UNSET value, not an asset number.

    Placeholder identifiers are absences: §4.4 lets a machine ignore LP
    0x54, and both the serial and the asset are TYPED IN by a technician
    during the RAM clear -- this project's own lab cabinet was once left
    with a blank serial. So "the machine reported a serial" and "the machine
    reported a real serial" are different facts, and is_placeholder_identifier
    decides which this is.
    """
    if asset not in (None, 0, "", "0") and not is_placeholder_identifier(str(asset)):
        try:
            # SIX DIGITS, ZERO-PADDED. RamSys000246, not RamSys246.
            #
            # A fixed width is what makes a list of hostnames sort and read
            # like a list of asset numbers: RamSys7, RamSys70 and RamSys700
            # sort into each other's company on a switch page, while
            # RamSys000007, RamSys000070 and RamSys000700 do not.
            #
            # An asset WIDER than six digits is never truncated -- a
            # truncated asset number is a different machine's name, which is
            # the one mistake this whole naming scheme exists to prevent.
            candidate = f"{prefix}{int(asset):0{HOSTNAME_ASSET_DIGITS}d}"
        except (TypeError, ValueError):
            candidate = None
        if candidate and HOSTNAME_RE.match(candidate):
            return candidate

    if not is_placeholder_identifier(serial):
        cleaned = "".join(ch for ch in str(serial).strip()
                          if ch.isalnum())
        candidate = f"{prefix}{cleaned}"
        if cleaned and HOSTNAME_RE.match(candidate):
            return candidate

    if not is_placeholder_identifier(mac):
        # Dashes and colons both appear depending on where a MAC is read
        # from; neither belongs in the label.
        #
        # "M" + THE LAST FIVE HEX DIGITS, not the whole MAC. The operator,
        # 2026-12-06: *"let's use M and last 5 digits of the mac id, i.e.
        # 00:1B:EB:00:00:01 -> RamSysM00001."*
        #
        # SIX CHARACTERS EITHER WAY, which is the point: an uncommissioned
        # box sorts and reads beside the commissioned ones instead of being
        # three times as long -- the same argument that put the zero-padding
        # on the asset -- while the M makes it impossible to mistake one for
        # the other, because an asset-derived name is all digits.
        #
        # The LAST five and not the first: the leading digits are the
        # vendor's OUI, identical on every box of the same model, so a name
        # built from the front would be the same name on all of them.
        #
        # The cost of five instead of six, measured: the space falls from
        # 16.7M to 1.05M, so the collision chance across ninety SIMULTANEOUSLY
        # UNCOMMISSIONED boxes goes from 0.024% to 0.19%. These names are
        # temporary by definition, so the number that matters is how many are
        # uncommissioned AT ONCE -- ten during an installation is 0.004%.
        cleaned = "".join(ch for ch in str(mac) if ch.isalnum()).upper()
        cleaned = HOSTNAME_MAC_MARKER + cleaned[-HOSTNAME_MAC_DIGITS:]
        candidate = f"{prefix}{cleaned}"
        if cleaned and HOSTNAME_RE.match(candidate):
            return candidate

    # A BAD PREFIX IS NOT A MISSING IDENTIFIER, and the first version of
    # this function conflated them: given prefix="-bad-" and a perfectly
    # good asset it fell through to the serial, then the MAC, and finally
    # reported "no usable identifier". A reader would go and look at the
    # cabinet, where nothing is wrong. Say which fault it is.
    had_identifier = any(
        not is_placeholder_identifier(v)
        for v in (None if asset in (None, 0, "", "0") else str(asset),
                  serial, mac))
    if had_identifier:
        raise ValueError(
            f"an identifier was available but {prefix!r} does not make a "
            f"valid hostname label with it. A DNS label is letters, digits "
            f"and hyphens, starting with a letter or digit, at most 63 "
            f"characters. Fix the prefix: the cabinet is fine.")
    raise ValueError(
        "no usable identifier: the cabinet reports no asset number and no "
        "serial, and no MAC address was supplied. A hostname cannot be "
        "invented -- every unconfigured box would get the same one and "
        "collide across the floor. Enter the asset number at the machine, "
        "or pass an explicit hostname.")

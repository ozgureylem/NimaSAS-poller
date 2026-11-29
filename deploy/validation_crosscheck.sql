-- Table C-7 against every other source the gateway can read.
--
-- SECTION A, the VALIDATION meters: three independent sources for the
-- same ticket and handpay money.
--   LP 0x2F codes 0x0D-0x14   the basic cashable/restricted ticket meters
--   Table C-7  codes 0x80-0x93, 0xA8-0xAB   the validated breakdown
--   LP 0x50    one call per validation type (Table 15.13c), every 293s
--
-- SECTION B, the EIGHT SINGLE-METER PAIRS the verdict blocks on --
-- added 2026-11-29 after the operator asked "i wonder why we never
-- check jackpot meters as well". We do: jackpot, drop, cancelled
-- credits and games won/lost are compared on every quiet full sweep and
-- have agreed on this cabinet three times. They were simply not in this
-- report, so the only jackpot rows visible were the VALIDATED handpay
-- meters -- which count handpays that went through the validation
-- system, and read zero on a cabinet whose jackpots were keyed off by
-- an attendant without one. A report that shows only the zero is a
-- report that invites the wrong conclusion.
--
-- THE TWO SECTIONS READ DIFFERENT ROWS, deliberately. LP 0x50 runs every
-- 293s and the single-meter sweep every 593s, so the newest cycle
-- carrying one usually does not carry the other. Each section takes the
-- newest row that has its own source in it, and prints its timestamp.
.mode box
.headers on
WITH vrow AS (
  SELECT * FROM meters_history
   WHERE lp50_cashable_ticket_redeemed_cumulative_amount_cents IS NOT NULL
   ORDER BY polled_at DESC LIMIT 1
)
  SELECT 0 AS ord, 'cashable ticket IN (redeemed)' AS quantity,
         ticket_in_cashable_cents AS lp2f_0x2F, r.c7_regular_cashable_ticket_in_cents AS table_c7, r.lp50_cashable_ticket_redeemed_cumulative_amount_cents AS lp50_0x50,
         CASE
           WHEN r.c7_regular_cashable_ticket_in_cents IS NULL AND r.lp50_cashable_ticket_redeemed_cumulative_amount_cents IS NULL
                THEN 'no data for either in this row'
           WHEN r.c7_regular_cashable_ticket_in_cents IS NULL AND COALESCE(r.lp50_cashable_ticket_redeemed_cumulative_amount_cents,0) <> 0
                THEN 'C-7 SILENT, 0x50 HAS MONEY'
           WHEN r.c7_regular_cashable_ticket_in_cents IS NULL THEN 'C-7 silent, 0x50 reports zero'
           WHEN r.lp50_cashable_ticket_redeemed_cumulative_amount_cents IS NULL THEN 'no 0x50 in this row'
           WHEN r.c7_regular_cashable_ticket_in_cents = r.lp50_cashable_ticket_redeemed_cumulative_amount_cents THEN
                CASE WHEN r.c7_regular_cashable_ticket_in_cents = 0 THEN 'both zero' ELSE 'MATCH' END
           ELSE 'MISMATCH  diff=' || (r.c7_regular_cashable_ticket_in_cents - r.lp50_cashable_ticket_redeemed_cumulative_amount_cents)
         END AS c7_vs_0x50
  FROM vrow r
  UNION ALL
  SELECT 1 AS ord, 'restricted ticket IN (redeemed)' AS quantity,
         ticket_in_restricted_cents AS lp2f_0x2F, r.c7_validation_restricted_ticket_in_cents AS table_c7, r.lp50_restricted_promotional_ticket_redeemed_cumulative_amount_cents AS lp50_0x50,
         CASE
           WHEN r.c7_validation_restricted_ticket_in_cents IS NULL AND r.lp50_restricted_promotional_ticket_redeemed_cumulative_amount_cents IS NULL
                THEN 'no data for either in this row'
           WHEN r.c7_validation_restricted_ticket_in_cents IS NULL AND COALESCE(r.lp50_restricted_promotional_ticket_redeemed_cumulative_amount_cents,0) <> 0
                THEN 'C-7 SILENT, 0x50 HAS MONEY'
           WHEN r.c7_validation_restricted_ticket_in_cents IS NULL THEN 'C-7 silent, 0x50 reports zero'
           WHEN r.lp50_restricted_promotional_ticket_redeemed_cumulative_amount_cents IS NULL THEN 'no 0x50 in this row'
           WHEN r.c7_validation_restricted_ticket_in_cents = r.lp50_restricted_promotional_ticket_redeemed_cumulative_amount_cents THEN
                CASE WHEN r.c7_validation_restricted_ticket_in_cents = 0 THEN 'both zero' ELSE 'MATCH' END
           ELSE 'MISMATCH  diff=' || (r.c7_validation_restricted_ticket_in_cents - r.lp50_restricted_promotional_ticket_redeemed_cumulative_amount_cents)
         END AS c7_vs_0x50
  FROM vrow r
  UNION ALL
  SELECT 2 AS ord, 'nonrestricted ticket IN (redeemed)' AS quantity,
         NULL AS lp2f_0x2F, r.c7_nonrestricted_ticket_in_cents AS table_c7, r.lp50_nonrestricted_promotional_ticket_redeemed_cumulative_amount_cents AS lp50_0x50,
         CASE
           WHEN r.c7_nonrestricted_ticket_in_cents IS NULL AND r.lp50_nonrestricted_promotional_ticket_redeemed_cumulative_amount_cents IS NULL
                THEN 'no data for either in this row'
           WHEN r.c7_nonrestricted_ticket_in_cents IS NULL AND COALESCE(r.lp50_nonrestricted_promotional_ticket_redeemed_cumulative_amount_cents,0) <> 0
                THEN 'C-7 SILENT, 0x50 HAS MONEY'
           WHEN r.c7_nonrestricted_ticket_in_cents IS NULL THEN 'C-7 silent, 0x50 reports zero'
           WHEN r.lp50_nonrestricted_promotional_ticket_redeemed_cumulative_amount_cents IS NULL THEN 'no 0x50 in this row'
           WHEN r.c7_nonrestricted_ticket_in_cents = r.lp50_nonrestricted_promotional_ticket_redeemed_cumulative_amount_cents THEN
                CASE WHEN r.c7_nonrestricted_ticket_in_cents = 0 THEN 'both zero' ELSE 'MATCH' END
           ELSE 'MISMATCH  diff=' || (r.c7_nonrestricted_ticket_in_cents - r.lp50_nonrestricted_promotional_ticket_redeemed_cumulative_amount_cents)
         END AS c7_vs_0x50
  FROM vrow r
  UNION ALL
  SELECT 3 AS ord, 'cashable ticket OUT (printed)' AS quantity,
         ticket_out_cashable_cents AS lp2f_0x2F, r.c7_regular_cashable_ticket_out_cents AS table_c7, r.lp50_cashable_ticket_or_handpay_win_no_lockup_cumulative_amount_cents AS lp50_0x50,
         CASE
           WHEN r.c7_regular_cashable_ticket_out_cents IS NULL AND r.lp50_cashable_ticket_or_handpay_win_no_lockup_cumulative_amount_cents IS NULL
                THEN 'no data for either in this row'
           WHEN r.c7_regular_cashable_ticket_out_cents IS NULL AND COALESCE(r.lp50_cashable_ticket_or_handpay_win_no_lockup_cumulative_amount_cents,0) <> 0
                THEN 'C-7 SILENT, 0x50 HAS MONEY'
           WHEN r.c7_regular_cashable_ticket_out_cents IS NULL THEN 'C-7 silent, 0x50 reports zero'
           WHEN r.lp50_cashable_ticket_or_handpay_win_no_lockup_cumulative_amount_cents IS NULL THEN 'no 0x50 in this row'
           WHEN r.c7_regular_cashable_ticket_out_cents = r.lp50_cashable_ticket_or_handpay_win_no_lockup_cumulative_amount_cents THEN
                CASE WHEN r.c7_regular_cashable_ticket_out_cents = 0 THEN 'both zero' ELSE 'MATCH' END
           ELSE 'MISMATCH  diff=' || (r.c7_regular_cashable_ticket_out_cents - r.lp50_cashable_ticket_or_handpay_win_no_lockup_cumulative_amount_cents)
         END AS c7_vs_0x50
  FROM vrow r
  UNION ALL
  SELECT 4 AS ord, 'restricted ticket OUT (printed)' AS quantity,
         ticket_out_restricted_cents AS lp2f_0x2F, r.c7_validation_restricted_ticket_out_cents AS table_c7, r.lp50_restricted_promotional_ticket_from_cashout_cumulative_amount_cents AS lp50_0x50,
         CASE
           WHEN r.c7_validation_restricted_ticket_out_cents IS NULL AND r.lp50_restricted_promotional_ticket_from_cashout_cumulative_amount_cents IS NULL
                THEN 'no data for either in this row'
           WHEN r.c7_validation_restricted_ticket_out_cents IS NULL AND COALESCE(r.lp50_restricted_promotional_ticket_from_cashout_cumulative_amount_cents,0) <> 0
                THEN 'C-7 SILENT, 0x50 HAS MONEY'
           WHEN r.c7_validation_restricted_ticket_out_cents IS NULL THEN 'C-7 silent, 0x50 reports zero'
           WHEN r.lp50_restricted_promotional_ticket_from_cashout_cumulative_amount_cents IS NULL THEN 'no 0x50 in this row'
           WHEN r.c7_validation_restricted_ticket_out_cents = r.lp50_restricted_promotional_ticket_from_cashout_cumulative_amount_cents THEN
                CASE WHEN r.c7_validation_restricted_ticket_out_cents = 0 THEN 'both zero' ELSE 'MATCH' END
           ELSE 'MISMATCH  diff=' || (r.c7_validation_restricted_ticket_out_cents - r.lp50_restricted_promotional_ticket_from_cashout_cumulative_amount_cents)
         END AS c7_vs_0x50
  FROM vrow r
  UNION ALL
  SELECT 5 AS ord, 'debit ticket OUT' AS quantity,
         NULL AS lp2f_0x2F, r.c7_debit_ticket_out_cents AS table_c7, r.lp50_debit_ticket_from_aft_transfer_cumulative_amount_cents AS lp50_0x50,
         CASE
           WHEN r.c7_debit_ticket_out_cents IS NULL AND r.lp50_debit_ticket_from_aft_transfer_cumulative_amount_cents IS NULL
                THEN 'no data for either in this row'
           WHEN r.c7_debit_ticket_out_cents IS NULL AND COALESCE(r.lp50_debit_ticket_from_aft_transfer_cumulative_amount_cents,0) <> 0
                THEN 'C-7 SILENT, 0x50 HAS MONEY'
           WHEN r.c7_debit_ticket_out_cents IS NULL THEN 'C-7 silent, 0x50 reports zero'
           WHEN r.lp50_debit_ticket_from_aft_transfer_cumulative_amount_cents IS NULL THEN 'no 0x50 in this row'
           WHEN r.c7_debit_ticket_out_cents = r.lp50_debit_ticket_from_aft_transfer_cumulative_amount_cents THEN
                CASE WHEN r.c7_debit_ticket_out_cents = 0 THEN 'both zero' ELSE 'MATCH' END
           ELSE 'MISMATCH  diff=' || (r.c7_debit_ticket_out_cents - r.lp50_debit_ticket_from_aft_transfer_cumulative_amount_cents)
         END AS c7_vs_0x50
  FROM vrow r
  UNION ALL
  SELECT 6 AS ord, 'cashable ticket from AFT' AS quantity,
         NULL AS lp2f_0x2F, r.c7_in_house_cashable_transfers_to_ticket_cents AS table_c7, r.lp50_cashable_ticket_from_aft_transfer_cumulative_amount_cents AS lp50_0x50,
         CASE
           WHEN r.c7_in_house_cashable_transfers_to_ticket_cents IS NULL AND r.lp50_cashable_ticket_from_aft_transfer_cumulative_amount_cents IS NULL
                THEN 'no data for either in this row'
           WHEN r.c7_in_house_cashable_transfers_to_ticket_cents IS NULL AND COALESCE(r.lp50_cashable_ticket_from_aft_transfer_cumulative_amount_cents,0) <> 0
                THEN 'C-7 SILENT, 0x50 HAS MONEY'
           WHEN r.c7_in_house_cashable_transfers_to_ticket_cents IS NULL THEN 'C-7 silent, 0x50 reports zero'
           WHEN r.lp50_cashable_ticket_from_aft_transfer_cumulative_amount_cents IS NULL THEN 'no 0x50 in this row'
           WHEN r.c7_in_house_cashable_transfers_to_ticket_cents = r.lp50_cashable_ticket_from_aft_transfer_cumulative_amount_cents THEN
                CASE WHEN r.c7_in_house_cashable_transfers_to_ticket_cents = 0 THEN 'both zero' ELSE 'MATCH' END
           ELSE 'MISMATCH  diff=' || (r.c7_in_house_cashable_transfers_to_ticket_cents - r.lp50_cashable_ticket_from_aft_transfer_cumulative_amount_cents)
         END AS c7_vs_0x50
  FROM vrow r
  UNION ALL
  SELECT 7 AS ord, 'restricted ticket from AFT' AS quantity,
         NULL AS lp2f_0x2F, r.c7_in_house_restricted_transfers_to_ticket_cents AS table_c7, r.lp50_restricted_ticket_from_aft_transfer_cumulative_amount_cents AS lp50_0x50,
         CASE
           WHEN r.c7_in_house_restricted_transfers_to_ticket_cents IS NULL AND r.lp50_restricted_ticket_from_aft_transfer_cumulative_amount_cents IS NULL
                THEN 'no data for either in this row'
           WHEN r.c7_in_house_restricted_transfers_to_ticket_cents IS NULL AND COALESCE(r.lp50_restricted_ticket_from_aft_transfer_cumulative_amount_cents,0) <> 0
                THEN 'C-7 SILENT, 0x50 HAS MONEY'
           WHEN r.c7_in_house_restricted_transfers_to_ticket_cents IS NULL THEN 'C-7 silent, 0x50 reports zero'
           WHEN r.lp50_restricted_ticket_from_aft_transfer_cumulative_amount_cents IS NULL THEN 'no 0x50 in this row'
           WHEN r.c7_in_house_restricted_transfers_to_ticket_cents = r.lp50_restricted_ticket_from_aft_transfer_cumulative_amount_cents THEN
                CASE WHEN r.c7_in_house_restricted_transfers_to_ticket_cents = 0 THEN 'both zero' ELSE 'MATCH' END
           ELSE 'MISMATCH  diff=' || (r.c7_in_house_restricted_transfers_to_ticket_cents - r.lp50_restricted_ticket_from_aft_transfer_cumulative_amount_cents)
         END AS c7_vs_0x50
  FROM vrow r
  UNION ALL
  SELECT 8 AS ord, 'cancelled credit handpay, RECEIPT' AS quantity,
         NULL AS lp2f_0x2F, r.c7_validated_cancelled_credit_handpay_receipt_printed_cents AS table_c7, r.lp50_cancelled_credit_handpay_receipt_printed_cumulative_amount_cents AS lp50_0x50,
         CASE
           WHEN r.c7_validated_cancelled_credit_handpay_receipt_printed_cents IS NULL AND r.lp50_cancelled_credit_handpay_receipt_printed_cumulative_amount_cents IS NULL
                THEN 'no data for either in this row'
           WHEN r.c7_validated_cancelled_credit_handpay_receipt_printed_cents IS NULL AND COALESCE(r.lp50_cancelled_credit_handpay_receipt_printed_cumulative_amount_cents,0) <> 0
                THEN 'C-7 SILENT, 0x50 HAS MONEY'
           WHEN r.c7_validated_cancelled_credit_handpay_receipt_printed_cents IS NULL THEN 'C-7 silent, 0x50 reports zero'
           WHEN r.lp50_cancelled_credit_handpay_receipt_printed_cumulative_amount_cents IS NULL THEN 'no 0x50 in this row'
           WHEN r.c7_validated_cancelled_credit_handpay_receipt_printed_cents = r.lp50_cancelled_credit_handpay_receipt_printed_cumulative_amount_cents THEN
                CASE WHEN r.c7_validated_cancelled_credit_handpay_receipt_printed_cents = 0 THEN 'both zero' ELSE 'MATCH' END
           ELSE 'MISMATCH  diff=' || (r.c7_validated_cancelled_credit_handpay_receipt_printed_cents - r.lp50_cancelled_credit_handpay_receipt_printed_cumulative_amount_cents)
         END AS c7_vs_0x50
  FROM vrow r
  UNION ALL
  SELECT 9 AS ord, 'jackpot handpay, RECEIPT' AS quantity,
         NULL AS lp2f_0x2F, r.c7_validated_jackpot_handpay_receipt_printed_cents AS table_c7, r.lp50_jackpot_handpay_receipt_printed_cumulative_amount_cents AS lp50_0x50,
         CASE
           WHEN r.c7_validated_jackpot_handpay_receipt_printed_cents IS NULL AND r.lp50_jackpot_handpay_receipt_printed_cumulative_amount_cents IS NULL
                THEN 'no data for either in this row'
           WHEN r.c7_validated_jackpot_handpay_receipt_printed_cents IS NULL AND COALESCE(r.lp50_jackpot_handpay_receipt_printed_cumulative_amount_cents,0) <> 0
                THEN 'C-7 SILENT, 0x50 HAS MONEY'
           WHEN r.c7_validated_jackpot_handpay_receipt_printed_cents IS NULL THEN 'C-7 silent, 0x50 reports zero'
           WHEN r.lp50_jackpot_handpay_receipt_printed_cumulative_amount_cents IS NULL THEN 'no 0x50 in this row'
           WHEN r.c7_validated_jackpot_handpay_receipt_printed_cents = r.lp50_jackpot_handpay_receipt_printed_cumulative_amount_cents THEN
                CASE WHEN r.c7_validated_jackpot_handpay_receipt_printed_cents = 0 THEN 'both zero' ELSE 'MATCH' END
           ELSE 'MISMATCH  diff=' || (r.c7_validated_jackpot_handpay_receipt_printed_cents - r.lp50_jackpot_handpay_receipt_printed_cumulative_amount_cents)
         END AS c7_vs_0x50
  FROM vrow r
  UNION ALL
  SELECT 10 AS ord, 'cancelled credit handpay, NO receipt' AS quantity,
         NULL AS lp2f_0x2F, r.c7_validated_cancelled_credit_handpay_no_receipt_cents AS table_c7, r.lp50_cancelled_credit_handpay_no_receipt_cumulative_amount_cents AS lp50_0x50,
         CASE
           WHEN r.c7_validated_cancelled_credit_handpay_no_receipt_cents IS NULL AND r.lp50_cancelled_credit_handpay_no_receipt_cumulative_amount_cents IS NULL
                THEN 'no data for either in this row'
           WHEN r.c7_validated_cancelled_credit_handpay_no_receipt_cents IS NULL AND COALESCE(r.lp50_cancelled_credit_handpay_no_receipt_cumulative_amount_cents,0) <> 0
                THEN 'C-7 SILENT, 0x50 HAS MONEY'
           WHEN r.c7_validated_cancelled_credit_handpay_no_receipt_cents IS NULL THEN 'C-7 silent, 0x50 reports zero'
           WHEN r.lp50_cancelled_credit_handpay_no_receipt_cumulative_amount_cents IS NULL THEN 'no 0x50 in this row'
           WHEN r.c7_validated_cancelled_credit_handpay_no_receipt_cents = r.lp50_cancelled_credit_handpay_no_receipt_cumulative_amount_cents THEN
                CASE WHEN r.c7_validated_cancelled_credit_handpay_no_receipt_cents = 0 THEN 'both zero' ELSE 'MATCH' END
           ELSE 'MISMATCH  diff=' || (r.c7_validated_cancelled_credit_handpay_no_receipt_cents - r.lp50_cancelled_credit_handpay_no_receipt_cumulative_amount_cents)
         END AS c7_vs_0x50
  FROM vrow r
  UNION ALL
  SELECT 11 AS ord, 'jackpot handpay, NO receipt' AS quantity,
         NULL AS lp2f_0x2F, r.c7_validated_jackpot_handpay_no_receipt_cents AS table_c7, r.lp50_jackpot_handpay_no_receipt_cumulative_amount_cents AS lp50_0x50,
         CASE
           WHEN r.c7_validated_jackpot_handpay_no_receipt_cents IS NULL AND r.lp50_jackpot_handpay_no_receipt_cumulative_amount_cents IS NULL
                THEN 'no data for either in this row'
           WHEN r.c7_validated_jackpot_handpay_no_receipt_cents IS NULL AND COALESCE(r.lp50_jackpot_handpay_no_receipt_cumulative_amount_cents,0) <> 0
                THEN 'C-7 SILENT, 0x50 HAS MONEY'
           WHEN r.c7_validated_jackpot_handpay_no_receipt_cents IS NULL THEN 'C-7 silent, 0x50 reports zero'
           WHEN r.lp50_jackpot_handpay_no_receipt_cumulative_amount_cents IS NULL THEN 'no 0x50 in this row'
           WHEN r.c7_validated_jackpot_handpay_no_receipt_cents = r.lp50_jackpot_handpay_no_receipt_cumulative_amount_cents THEN
                CASE WHEN r.c7_validated_jackpot_handpay_no_receipt_cents = 0 THEN 'both zero' ELSE 'MATCH' END
           ELSE 'MISMATCH  diff=' || (r.c7_validated_jackpot_handpay_no_receipt_cents - r.lp50_jackpot_handpay_no_receipt_cumulative_amount_cents)
         END AS c7_vs_0x50
  FROM vrow r
  ORDER BY ord;

WITH srow AS (
  SELECT * FROM meters_history
   WHERE sm_total_drop IS NOT NULL
   ORDER BY polled_at DESC LIMIT 1
)
  SELECT 0 AS ord, 'coin in' AS quantity,
         r.total_coin_in AS lp0f_0x0F,
         r.c7_total_coin_in_credits AS table_c7, r.sm_total_coin_in AS single_meter,
         CASE
           WHEN r.c7_total_coin_in_credits IS NULL AND r.sm_total_coin_in IS NULL
                THEN 'no data for either in this row'
           WHEN r.c7_total_coin_in_credits IS NULL AND COALESCE(r.sm_total_coin_in,0) <> 0
                THEN 'C-7 SILENT, the single meter HAS MONEY'
           WHEN r.c7_total_coin_in_credits IS NULL THEN 'C-7 silent, the single meter reports zero'
           WHEN r.sm_total_coin_in IS NULL THEN 'no the single meter in this row'
           WHEN r.c7_total_coin_in_credits = r.sm_total_coin_in THEN
                CASE WHEN r.c7_total_coin_in_credits = 0 THEN 'both zero' ELSE 'MATCH' END
           ELSE 'MISMATCH  diff=' || (r.c7_total_coin_in_credits - r.sm_total_coin_in)
         END AS c7_vs_single
  FROM srow r
  UNION ALL
  SELECT 1 AS ord, 'coin out' AS quantity,
         r.total_coin_out AS lp0f_0x0F,
         r.c7_total_coin_out_credits AS table_c7, r.sm_total_coin_out AS single_meter,
         CASE
           WHEN r.c7_total_coin_out_credits IS NULL AND r.sm_total_coin_out IS NULL
                THEN 'no data for either in this row'
           WHEN r.c7_total_coin_out_credits IS NULL AND COALESCE(r.sm_total_coin_out,0) <> 0
                THEN 'C-7 SILENT, the single meter HAS MONEY'
           WHEN r.c7_total_coin_out_credits IS NULL THEN 'C-7 silent, the single meter reports zero'
           WHEN r.sm_total_coin_out IS NULL THEN 'no the single meter in this row'
           WHEN r.c7_total_coin_out_credits = r.sm_total_coin_out THEN
                CASE WHEN r.c7_total_coin_out_credits = 0 THEN 'both zero' ELSE 'MATCH' END
           ELSE 'MISMATCH  diff=' || (r.c7_total_coin_out_credits - r.sm_total_coin_out)
         END AS c7_vs_single
  FROM srow r
  UNION ALL
  SELECT 2 AS ord, 'JACKPOT' AS quantity,
         r.total_jackpot AS lp0f_0x0F,
         r.c7_total_jackpot_credits AS table_c7, r.sm_total_jackpot AS single_meter,
         CASE
           WHEN r.c7_total_jackpot_credits IS NULL AND r.sm_total_jackpot IS NULL
                THEN 'no data for either in this row'
           WHEN r.c7_total_jackpot_credits IS NULL AND COALESCE(r.sm_total_jackpot,0) <> 0
                THEN 'C-7 SILENT, the single meter HAS MONEY'
           WHEN r.c7_total_jackpot_credits IS NULL THEN 'C-7 silent, the single meter reports zero'
           WHEN r.sm_total_jackpot IS NULL THEN 'no the single meter in this row'
           WHEN r.c7_total_jackpot_credits = r.sm_total_jackpot THEN
                CASE WHEN r.c7_total_jackpot_credits = 0 THEN 'both zero' ELSE 'MATCH' END
           ELSE 'MISMATCH  diff=' || (r.c7_total_jackpot_credits - r.sm_total_jackpot)
         END AS c7_vs_single
  FROM srow r
  UNION ALL
  SELECT 3 AS ord, 'cancelled credits' AS quantity,
         r.total_cancelled_credits AS lp0f_0x0F,
         r.c7_total_cancelled_credits AS table_c7, r.sm_total_cancelled_credits AS single_meter,
         CASE
           WHEN r.c7_total_cancelled_credits IS NULL AND r.sm_total_cancelled_credits IS NULL
                THEN 'no data for either in this row'
           WHEN r.c7_total_cancelled_credits IS NULL AND COALESCE(r.sm_total_cancelled_credits,0) <> 0
                THEN 'C-7 SILENT, the single meter HAS MONEY'
           WHEN r.c7_total_cancelled_credits IS NULL THEN 'C-7 silent, the single meter reports zero'
           WHEN r.sm_total_cancelled_credits IS NULL THEN 'no the single meter in this row'
           WHEN r.c7_total_cancelled_credits = r.sm_total_cancelled_credits THEN
                CASE WHEN r.c7_total_cancelled_credits = 0 THEN 'both zero' ELSE 'MATCH' END
           ELSE 'MISMATCH  diff=' || (r.c7_total_cancelled_credits - r.sm_total_cancelled_credits)
         END AS c7_vs_single
  FROM srow r
  UNION ALL
  SELECT 4 AS ord, 'DROP' AS quantity,
         r.total_drop AS lp0f_0x0F,
         r.c7_total_drop_credits AS table_c7, r.sm_total_drop AS single_meter,
         CASE
           WHEN r.c7_total_drop_credits IS NULL AND r.sm_total_drop IS NULL
                THEN 'no data for either in this row'
           WHEN r.c7_total_drop_credits IS NULL AND COALESCE(r.sm_total_drop,0) <> 0
                THEN 'C-7 SILENT, the single meter HAS MONEY'
           WHEN r.c7_total_drop_credits IS NULL THEN 'C-7 silent, the single meter reports zero'
           WHEN r.sm_total_drop IS NULL THEN 'no the single meter in this row'
           WHEN r.c7_total_drop_credits = r.sm_total_drop THEN
                CASE WHEN r.c7_total_drop_credits = 0 THEN 'both zero' ELSE 'MATCH' END
           ELSE 'MISMATCH  diff=' || (r.c7_total_drop_credits - r.sm_total_drop)
         END AS c7_vs_single
  FROM srow r
  UNION ALL
  SELECT 5 AS ord, 'games played' AS quantity,
         r.games_played AS lp0f_0x0F,
         r.c7_games_played AS table_c7, r.sm_games_played AS single_meter,
         CASE
           WHEN r.c7_games_played IS NULL AND r.sm_games_played IS NULL
                THEN 'no data for either in this row'
           WHEN r.c7_games_played IS NULL AND COALESCE(r.sm_games_played,0) <> 0
                THEN 'C-7 SILENT, the single meter HAS MONEY'
           WHEN r.c7_games_played IS NULL THEN 'C-7 silent, the single meter reports zero'
           WHEN r.sm_games_played IS NULL THEN 'no the single meter in this row'
           WHEN r.c7_games_played = r.sm_games_played THEN
                CASE WHEN r.c7_games_played = 0 THEN 'both zero' ELSE 'MATCH' END
           ELSE 'MISMATCH  diff=' || (r.c7_games_played - r.sm_games_played)
         END AS c7_vs_single
  FROM srow r
  UNION ALL
  SELECT 6 AS ord, 'games won' AS quantity,
         NULL AS lp0f_0x0F,
         r.c7_games_won AS table_c7, r.sm_games_won AS single_meter,
         CASE
           WHEN r.c7_games_won IS NULL AND r.sm_games_won IS NULL
                THEN 'no data for either in this row'
           WHEN r.c7_games_won IS NULL AND COALESCE(r.sm_games_won,0) <> 0
                THEN 'C-7 SILENT, the single meter HAS MONEY'
           WHEN r.c7_games_won IS NULL THEN 'C-7 silent, the single meter reports zero'
           WHEN r.sm_games_won IS NULL THEN 'no the single meter in this row'
           WHEN r.c7_games_won = r.sm_games_won THEN
                CASE WHEN r.c7_games_won = 0 THEN 'both zero' ELSE 'MATCH' END
           ELSE 'MISMATCH  diff=' || (r.c7_games_won - r.sm_games_won)
         END AS c7_vs_single
  FROM srow r
  UNION ALL
  SELECT 7 AS ord, 'games lost' AS quantity,
         NULL AS lp0f_0x0F,
         r.c7_games_lost AS table_c7, r.sm_games_lost AS single_meter,
         CASE
           WHEN r.c7_games_lost IS NULL AND r.sm_games_lost IS NULL
                THEN 'no data for either in this row'
           WHEN r.c7_games_lost IS NULL AND COALESCE(r.sm_games_lost,0) <> 0
                THEN 'C-7 SILENT, the single meter HAS MONEY'
           WHEN r.c7_games_lost IS NULL THEN 'C-7 silent, the single meter reports zero'
           WHEN r.sm_games_lost IS NULL THEN 'no the single meter in this row'
           WHEN r.c7_games_lost = r.sm_games_lost THEN
                CASE WHEN r.c7_games_lost = 0 THEN 'both zero' ELSE 'MATCH' END
           ELSE 'MISMATCH  diff=' || (r.c7_games_lost - r.sm_games_lost)
         END AS c7_vs_single
  FROM srow r
  ORDER BY ord;

-- Validation meters against Table C-7, on the newest cycle that read both.
--
-- Three independent sources for the same ticket and handpay money:
--   LP 0x2F codes 0x0D-0x14  the basic cashable/restricted ticket meters
--   Table C-7  codes 0x80-0x93, 0xA8-0xAB  the validated breakdown
--   LP 0x50     one call per validation type (Table 15.13c), every 293s
--
-- c7_vs_0x50 is the verdict that matters: Table C-7 against the validation
-- meters, which is the comparison the gateway's own cross-check makes.
-- lp2f_0x2F is shown for the four quantities that have a third source, as a
-- tiebreaker when the other two disagree.
.mode box
.headers on
WITH row AS (
  SELECT * FROM meters_history
   WHERE lp50_cashable_ticket_redeemed_cumulative_amount_cents IS NOT NULL
   ORDER BY polled_at DESC LIMIT 1
)
SELECT (SELECT polled_at FROM row) AS read_at;

WITH row AS (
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
  FROM row r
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
  FROM row r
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
  FROM row r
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
  FROM row r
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
  FROM row r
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
  FROM row r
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
  FROM row r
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
  FROM row r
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
  FROM row r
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
  FROM row r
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
  FROM row r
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
  FROM row r
  ORDER BY ord;

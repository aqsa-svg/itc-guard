# Synthetic GSTR-2B and purchase register fixtures

**These files are fabricated. They are not real GST portal exports,
and no real business, GSTIN or invoice is represented here.**

Every file is prefixed `synthetic_` and every JSON carries a top-level
`"_synthetic": true` marker. Do not remove either. Nothing in this
repository should present these as genuine filings.

Regenerate with: `python tools/generate_synthetic_gstr2b.py --seed 42`

Output is deterministic for a given seed.

## Files

| File | Contents |
| --- | --- |
| `synthetic_gstr2b_<MMYYYY>.json` | One GSTR-2B export per return period |
| `synthetic_purchase_register.xlsx` | The matching purchase register |
| `synthetic_ims_actions.json` | Recipient IMS accept/reject/pending actions |
| `synthetic_ground_truth.json` | Answer key: expected category and tier per document |

## Provisional field names

The `b2b` shape is confirmed. `cdnr` uses `nt[]` with `ntnum`/`ntdt`
and `typ` of C or D; `b2ba` carries `oinum`/`oidt`. Both follow the
documented 2B schema but have not been checked against a real export.
Verify before trusting the parser against portal data.

The IMS action file is modelled as a **separate input**, since it is
not confirmed whether GSTR-2B embeds the recipient's action inline.
The parser should tolerate an inline field appearing later.

## Suppliers

| GSTIN | Trade name | Behaviour |
| --- | --- | --- |
| `29AABCS1429B1ZQ` | Sharma Traders Pvt Ltd | monthly, on time; name variants and INV/2026/001 style numbers |
| `27AACCM9910H1ZD` | Mehta Industries Limited | monthly but chronically late; invoices surface a period late |
| `33AAECR2233F1ZV` | Ravi Enterprises | QRMP, never uses IFF; Jul and Aug invoices surface in Sep 2B |
| `06AAGCN7788K1ZP` | Nova Components LLP | QRMP using IFF in month 1 only; cadence reads as ambiguous |
| `29AAFCP5566L1ZQ` | Patel & Sons | switches QRMP to monthly from Oct 2026; ampersand in name |
| `24AAHCG3344M1ZH` | Gupta Steel Co | stops filing Aug-Oct 2026; the headline ITC-at-risk supplier |
| `29AAJCV1122N1Z0` | Verma Logistics Pvt Ltd | issues credit notes; exercises cdnr and sign inversion |
| `27AAKCD9988P1ZB` | Deshmukh Auto Parts | amends invoices; exercises b2ba supersession |

## Planted cases in this generation

| Case | Count |
| --- | --- |
| `amendment_supersedes_original` | 9 |
| `anomaly__ambiguous_chain_order` | 3 |
| `anomaly__amendment_filing_date_missing` | 3 |
| `in_2b_not_in_books` | 1 |
| `in_books_not_in_2b__cannot_distinguish` | 4 |
| `in_books_not_in_2b__excluded_by_ims_pending` | 2 |
| `in_books_not_in_2b__excluded_by_ims_rejected` | 3 |
| `in_books_not_in_2b__supplier_not_filed` | 44 |
| `matched` | 186 |
| `matched_tax_mismatch` | 8 |
| `orphan_amendment` | 3 |
| `planted:ambiguous_chain_order` | 2 |
| `planted:amended_twice` | 1 |
| `planted:amendment` | 13 |
| `planted:amendment_filing_date_missing` | 2 |
| `planted:amendment_final` | 1 |
| `planted:amount_rounding_drift` | 30 |
| `planted:credit_note` | 9 |
| `planted:credit_note_against_invoice` | 9 |
| `planted:credit_note_amendment` | 2 |
| `planted:cross_period_amendment` | 9 |
| `planted:duplicate_number_across_suppliers` | 2 |
| `planted:duplicate_number_same_supplier` | 2 |
| `planted:excluded_by_ims_pending` | 2 |
| `planted:excluded_by_ims_rejected` | 3 |
| `planted:filed_beyond_horizon` | 5 |
| `planted:gstin_absent_or_wrong` | 19 |
| `planted:ineligible_itc` | 7 |
| `planted:invoice_number_reformatted` | 46 |
| `planted:missing_from_books` | 1 |
| `planted:orphan_amendment` | 3 |
| `planted:orphan_missing_reference` | 1 |
| `planted:orphan_original_outside_window` | 1 |
| `planted:orphan_unresolvable_reference` | 1 |
| `planted:reverse_charge` | 10 |
| `planted:split_across_rows` | 33 |
| `planted:superseded_by_amendment` | 8 |
| `planted:supfildt_withheld` | 1 |
| `planted:supplier_did_not_file` | 44 |
| `planted:supplier_name_variant` | 68 |
| `planted:surfaced_in_later_period` | 45 |
| `planted:tax_amount_mismatch` | 15 |
| `planted:tied_a` | 1 |
| `planted:tied_amendment_original` | 1 |
| `planted:tied_b` | 1 |
| `planted:undated_chain_original` | 1 |
| `superseded` | 8 |

## Amendment semantics

`b2ba` and `cdnra` records **supersede** the document they name; they
are not additional documents. Matching one alongside its original
double-counts the purchase and overstates ITC.

The fixtures contain, deliberately:

- amendments landing in a **later** period than the original, for both
  `b2ba` (invoices) and `cdnra` (credit notes), so supersession has to
  work across periods rather than within one file;
- one invoice **amended twice**, so chain resolution has to pick the
  latest by filing date rather than the first or last one seen;
- one **orphan amendment** whose original is dated six months before
  the first loaded period. It must surface as an explicit orphan state:
  the tax is real so it cannot be dropped, and no original may be
  invented for it.

Credit notes carry `sign: -1` in the answer key and **reduce** ITC.
An amended credit note keeps that sign.

## Cross-period surfacing

GSTR-2B for period P is generated on the 14th of P+1. A supplier who
files late, or a QRMP filer whose month 1 and 2 invoices roll into the
quarterly return, therefore has invoices surface in a **later** 2B than
the invoice date. Documents tagged `surfaced_in_later_period` are
correct matches, not mismatches. A single-period reconciliation would
report every one of them as ITC at risk.

# Classification guide

How to pick a category on the review page. These are the rules the cloud
agent used to follow; a person reviewing the worklist applies the same ones.
The calc engine (`assessor/compute_summary.py`) computes every total; a
classification only labels what a payment is.

The category list is the closed enum in `schemas/classification.schema.json`;
`schemas/taxonomy.md` explains each category.

## Rules

Map every transaction to exactly one `category`:

Living expenses: `transport`, `utilities`, `insurance`, `food_grocery_clothing_personal_care`, `recreation_entertainment`, `monthly_subscriptions`, `education`, `kiwisaver_savings_investments`, `childcare_child_support`, `donations_tithings`, `rent_board_paid`, `medical`, `extracurricular`, `other`, `one_off`.

Exclusions: `internal_transfer`, `credit_card_repayment`, `loan_repayment`, `mortgage_repayment`, `interest_charge`, `redraw`, `income_credit`, `reimbursement`.

Income labels (not living expenses): `salary_wages`, `benefit`, `child_support_received`, `rental_income`, `investment_income`, `other_income`.

Other: `underwriter_manual` (council rates), `unclear` (confidence < 0.6).

**Every worklist `transaction_id` must be classified.** Dropping an id is a join-miss (engine unclear with no model reason). Prefer `unclear` plus a reason over omitting the row.

**Side business vs salary.** Repeated small inflows from many personal names — especially bun / pork bun / egg / food-sale notes — are **gross side-business receipts**, not wages and **not assessable income**. Classify: `business_receipts`, include false, `is_business` yes, reason `side-business gross receipts, not net profit`. Never `unclear` — that means the file could not tell, and this is a row you identified. Never `salary_wages` or `other_income` — the engine would add each payer to Part 1.4 Income and over-monthlyise. Still classify every id (omit = join-miss). Do not treat the total as net profit or put it in recommended living. The turnover figure belongs in an evidence gap / underwriter note, not in income.

Person-name **outflows** in that same food-trade pattern are business COGS/payouts: `is_business` yes, include false, not household grocery.

Wholesale / catering suppliers (trade wholesaler / Foodstuffs catering channel) → `is_business` yes, include false, `business_reason` `wholesale stock / COGS`. If bun/egg sales also appear in the binder, do not leave these as `review`.

Workspace lease (IWG/Regus-type), advertising (Google Ads-type), trade payment-processor fees (GoCardless-type), and professional/trade software → `is_business` yes, include false — not household subscriptions. A fixed amount repeating monthly from a processor is a trade subscription; do not leave it `unclear` because the payee is a processor rather than a shop.

**Cash out is living expense, not unknown spend.** `ATM W/D` and merchant-less `POS W/D` → `food_grocery_clothing_personal_care` (or `other`), include **true**, reason `cash withdrawal - purpose not printed, counted as living expense`. Leaving it `unclear` drops it from every total and makes the applicant look cheaper to run than they are; a lender reads unexplained cash as spending until shown otherwise.

A descriptor that genuinely names nothing stays `unclear`, with a reason saying what is missing — a truncated shop name, a bare PayPal reference, a company whose trade you cannot tell.

**A conversion-rate line IS a purchase — classify it by its merchant.** Akahu may include the merchant in a description such as `... conversion rate OPENAI OPENAI.COM CA`; use it when present and treat it as you would the same merchant in NZD. Never fall back to `unclear` because the text contains an exchange rate. Only a conversion line with no merchant name at all stays `unclear`, include false, reason `foreign currency conversion line item, merchant not printed`.

If `category` is `insurance`, set `insurance_type`. If `utilities`, set `utility_type`.

`include_in_living_expenses` is true only for recurring living-expense categories excluding `one_off`.

Set `is_business` (`yes` | `no` | `review`) from the nature of the spend, not from a merchant list. The calc engine excludes from recommended living only when the field is `yes`.

- `yes`: premises/workspace lease, advertising, trade or professional software, wholesale stock/materials, freight for goods, trade-specific equipment, invoiced contractor costs.
- `review`: a wholesale/supplier merchant with no other business signal in the binder. Do not decide alone.
- `no`: household rent, groceries, personal transport, personal subscriptions, medical, school, childcare.

`business_reason` is a short criterion. No brand list. No arithmetic.

Recreation excludes major/international travel — those are `one_off`.


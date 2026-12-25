# Order clean-up report

**Summary:** 185 rows read, 184 orders kept, 1 rejected, 242 fixes made, 31 orders need a person to check them.

## Fixed

- Phone numbers written in one standard form: 134
- Dates written in one standard form: 107
- Totals with a wrong minus sign: 1
  - aurora ORD-1005: -13600 changed to 13600 BDT

## Rejected

- aurora ORD-1010 (line 182 of the file): exact duplicate row. The first row for this order was kept.

## Could not decide

- aurora ORD-1005: may be the same purchase as ORD-1044 (same phone, item, quantity and date)
- aurora ORD-1010: the file does not say what stage the order has reached
- aurora ORD-1012: the file does not say what stage the order has reached
- aurora ORD-1023: the file does not say what stage the order has reached
- aurora ORD-1032: the file does not say what stage the order has reached
- aurora ORD-1034: the file does not say what stage the order has reached
- aurora ORD-1044: may be the same purchase as ORD-1005 (same phone, item, quantity and date)
- aurora ORD-1045: the file does not say what stage the order has reached
- aurora ORD-1046: the file does not say what stage the order has reached
- aurora ORD-1048: the file does not say what stage the order has reached
- aurora ORD-1056: the file does not say what stage the order has reached
- bytekart ORD-1010: the order date "31/11/2026" is not a real date
- bytekart ORD-1014: the file does not say what stage the order has reached; may be the same purchase as ORD-1015 (same phone, item, quantity and date)
- bytekart ORD-1015: the file does not say what stage the order has reached; may be the same purchase as ORD-1014 (same phone, item, quantity and date)
- bytekart ORD-1020: the file does not say what stage the order has reached
- bytekart ORD-1021: the file does not say what stage the order has reached
- bytekart ORD-1032: the file does not say what stage the order has reached
- bytekart ORD-1034: the file does not say what stage the order has reached
- bytekart ORD-1036: the file does not say what stage the order has reached
- bytekart ORD-1047: the file does not say what stage the order has reached
- bytekart ORD-1049: the file does not say what stage the order has reached
- bytekart ORD-1050: may be the same purchase as ORD-1056 (same phone, item, quantity and date)
- bytekart ORD-1056: may be the same purchase as ORD-1050 (same phone, item, quantity and date)
- greenleaf ORD-1008: the file does not say what stage the order has reached
- greenleaf ORD-1015: the file does not say what stage the order has reached
- greenleaf ORD-1016: the file does not say what stage the order has reached
- greenleaf ORD-1030: the file does not say what stage the order has reached
- greenleaf ORD-1040: the file does not say what stage the order has reached
- greenleaf ORD-1042: the file does not say what stage the order has reached
- greenleaf ORD-1044: the file does not say what stage the order has reached
- greenleaf ORD-1052: the file does not say what stage the order has reached

## What happens to the orders we could not decide

Orders that need checking are still shown to the customer who owns them. Any request to cancel one, change its address or refund it goes to a person.

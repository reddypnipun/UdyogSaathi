# Screen sketches (Y1.1), in demo order

Low-fi layouts for review with Nipun. Rules: big numbers, plain words, light = colour + icon + word,
walk-away price only ever labelled "Owner only", no maths in the browser.

## 1. Agent activity (projector main screen)
```
+--------+-------------------+------------------------------------+------------------+
| NAV    | RUNS              | WHAT THE AGENT DID (run_7)         | OWNER'S PHONE    |
|        | [run_7  11:01]    |  (*) Agent thinks                  | +--------------+ |
| Agent  |  Waiting approval |  (/) Read the enquiry              | | agent chat   | |
| activ. | [run_5  10:40]    |  (v) Read the enquiry: done        | | [bubble]     | |
| Approv |  Blocked          |  (/) Costed the order              | | [bubble]     | |
| Rates  | [run_3  10:14]    |  [!! Blocked by G1: reason !!] red | | [bubble]     | |
| Enq.   |  Done             |  (hand) Waiting for owner   amber  | +--------------+ |
| Sett.  |                   |  (flag) Finished                   |                  |
+--------+-------------------+------------------------------------+------------------+
```
Newest run auto-selected; new steps slide in; polls every 2 s.

## 2. Approvals inbox
```
| [Send quote]  from run_7 · 8 Dec 11:02                     |
| > To Pune Auto Components                                  |
| Exactly what will be sent:                                 |
|        [ green WhatsApp bubble with the preview text ]     |
| [ note (optional)                                        ] |
| [v Approve and send]  [x Reject]                           |
```
After a decision: banner "Sent to Pune Auto Components" or the API error.

## 3. Rate book (Day 2)
```
| Supplier | City | Material | Rs/kg ex GST | Basis | Landed Rs/kg | Valid till | Status            | Reliability |
| Sharma   | Ldh  | MS angle | 84.20        | deliv | 84.20 [Best] | 12 Dec     | (v) Confirmed     | 96          |
| Navkar   | Khn  | MS angle | 83.00        | ex-w  | 85.10        | 12 Dec     | (?) Awaiting OK [Confirm] | new, no data |
| Gupta    | Ldh  | MS angle | 86.00        | deliv | 86.00        | 27 Nov     | (!) Stale  amber  | 90          |
```
Sorted by landed cost.

## 4. Enquiry costing (Day 3)
```
| [ BIG LIGHT CARD:  (!) AMBER  "Go with care"  at Rs 120 / piece ]           |
| Expected cost 99.36 / pc      Worst case 101.38 / pc                        |
| [====steel 67.36====][==conversion 32.00==][freight 0]   (stacked bar)      |
| Chips: [Floor 119.27  OWNER ONLY] [Suggested 126.73 green] [Stretch 135.17] |
| Slider: floor-10% ---------o------------- stretch+10%  -> light, profit, margin from API |
| Why: ...            What would fix it: ...        (!) Gupta rate expired     |
```

## 5. Settings (Day 3)
```
| Floor margin  [ 15 ] %      Cushion [ 2 ] points      [Save]   (422 message shown inline) |
```

## Simulate box (Day 4, hidden, keyboard shortcut)
```
| Simulate  [Sharma voice note] [Buyer enquiry] [Injection attempt] [Owner: quote 110] |
| From: [phone v]  Text: [______________________]  [Send]                             |
| [Confirm rate]  [Approve]                                                           |
```

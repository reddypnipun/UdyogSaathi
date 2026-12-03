# Contract change request

Copy this into the group chat (or a GitHub issue labelled `contract`). One request per field. Deadline Day 1, 12:30.

```
CONTRACT REQUEST
From:        <your name>
Model/route: <e.g. Rate, EnquiryDraft, GET /runs>
Change:      <add field `name: type = default` / new route / new mock field>
Needed by:   <task id, e.g. P2.3>  (Day 1-3 tasks only)
Why:         <what breaks or can't be done without it>
Existing field checked: <which existing field you looked at and why it doesn't cover this>
```

Rules: never rename or remove an existing field. Unknown values stay `None` (law 3). Money and weights are `Decimal`.
Nipun answers each request with approve, reject (and which existing field to use) or defer to Day 4.

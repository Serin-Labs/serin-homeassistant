# Contract

| File | What it is |
|---|---|
| [`common-api-v1.md`](common-api-v1.md) | The Common API, version 1: what every Serin firmware serves to integrations, and what a client may rely on. Normative |
| [`schema/common.schema.json`](schema/common.schema.json) | `GET /api/v1/common` |
| [`schema/device.schema.json`](schema/device.schema.json) | `GET /api/v1/device`, the optional read of the controller's health |
| [`schema/stream.schema.json`](schema/stream.schema.json) | one stream message, every kind |
| [`schema/command.schema.json`](schema/command.schema.json) | the answer to a zone command and its read-back |
| [`schema/unit-command.schema.json`](schema/unit-command.schema.json) | the answer to a unit command (the filter reset) and its read-back |
| [`schema/problem.schema.json`](schema/problem.schema.json) | an error answer (`application/problem+json`) |
| [`schema/txt.schema.json`](schema/txt.schema.json) | the mDNS TXT record, as key to text |

The schemas are JSON Schema 2020-12. They check members and their types; the
rules between members (constraint ranges on the step grid, replay order, `n`
without a gap, and so on) are in the text and in
`src/serin_conformance/checks.py`. Where a schema and the text disagree, the
text wins.

Points the text settles that were open in the design are listed in its
Appendix A, numbered S1 to S35. The owner's rulings of 2026-12-19 and
2026-12-20 are in Appendix C (R1 to R9), and the questions not ruled yet in
Appendix D.

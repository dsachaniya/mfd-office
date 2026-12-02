# Getting an investor's portfolio automatically

Researched 30 Nov 2026. Rules and vendor offers change; check each source again before signing anything.

## Short answer

| Route | Can an MFD (ARN holder) use it? | Approval | Status today |
|---|---|---|---|
| **Account Aggregator** (Setu, Finvu, OneMoney, CAMS Finserv…) | **No.** Only entities regulated by RBI, SEBI, IRDAI or PFRDA can be an FIU. Sahamati's FAQ says an MF distributor is not eligible. | A regulator licence, Sahamati UAT and certification; the FIU must also join as a data provider | Live, but closed to MFDs. Possible through a regulated partner (an RIA or PMS) whose licence covers the use. |
| **MF Central CAS API** (PAN + OTP → JSON) | Was yes, under an agreement | Paid agreement with MF Central / CAMS | **Suspended for third parties since Sept 2025** (AMFI's instruction). A consent-based relaunch was talked about; none confirmed by Nov 2026. |
| **RTA mailback** (MyCAMS, KFintech distributor portal) | Yes | ARN + OTP registration | Live, free. Covers only folios under **your own ARN**, not money held elsewhere. |
| **CAS by email** | Yes | The investor's consent (DPDP) | Live. Request a CAMS + KFintech CAS for the investor; it goes to **their** email; they forward or upload it; we parse it. |
| **CAS-parser services** (e.g. CASParser) | Yes, as a customer | None formal | Live. Parsing, CAS generation, inbox import. Its CDSL OTP fetch drives the CDSL website and solves its captcha, with no agreement found with CDSL: a legal and terms risk. Avoid that part. |

## What this app does

- **PDF upload** (CAMS, KFintech, MF Central detailed CAS): built and checked against a real MF Central statement.
- **Fetch with OTP**: the whole investor flow is built behind one adapter, `api/app/integrations/portfolio_fetch.py`, running on a practice provider (`FETCH_MODE=mock`, code 123456, sample funds). When a lawful provider is available (MF Central relaunch, or an AA partner), one adapter class plugs in and nothing else changes.

## The OTP flow, step by step

```
Investor / agent            Our web app              Our API                       Provider
      |  PAN on file,             |                       |                              |
      |  enters mobile/email ---> |  POST /wealth/sync -> |  start(pan, contact) ------> |  sends OTP by SMS/email
      |                           |  <- sync id, masked   |  row: otp_sent, expires 5 min|
      |  types 6-digit OTP -----> |  POST /sync/{id}/verify -> verify(ref, otp) -------> |  checks OTP
      |                           |                       |  <- statement (JSON)  <------|
      |                           |                       |  import_cas(): folios, txns,
      |                           |                       |  duplicates skipped
      |  <- "Portfolio fetched" --|  <- counts            |  row: done, last fetched
```

Safeguards built in: the OTP is passed through and never stored; at most 5 wrong codes per request; at most 5 requests per investor an hour; the code expires; contact details are masked on screen; a repeat fetch adds nothing twice.

## Account Aggregator flow (for a future regulated partner)

1. FIU sends `POST /Consent` to the AA (purpose, FI types such as MUTUAL_FUNDS / EQUITIES, date range, frequency, data life, the investor's AA handle). Gets a **consent handle**.
2. Investor opens the AA app or web view, signs in with an OTP, finds and links folios or demat accounts (each link confirmed by an OTP from CAMS, KFintech, CDSL or NSDL), and approves.
3. AA notifies the FIU; FIU fetches the signed **consent artefact**, checks the signature, keeps it as evidence.
4. FIU makes a fresh Curve25519 key pair and nonce, sends `POST /FI/request` → **session id**.
5. The provider encrypts the data (ECDH + HKDF, AES-GCM); the AA only passes ciphertext along.
6. FIU calls `/FI/fetch`, decrypts, gets holdings and transactions in the ReBIT schema (folio, ISIN, AMFI code, units, NAV, cost value, plan Direct/Regular, transactions).
7. Periodic consents fetch again on schedule; on revoke or expiry, stop and delete.

Every call is signed (detached JWS). Typical build time quoted by vendors: months; fees per consent and fetch are not published.

## Legal checklist before going live

- **DPDP Act 2023 / Rules 2025**: the app operator is the data fiduciary. A plain, itemised notice (what is read, why, who to contact, how to withdraw); separate consent that can be withdrawn; reasonable security; breach reporting; delete when the purpose ends. Most obligations apply from about May 2027 (check the Gazette for exact dates).
- **AMFI Code of Conduct for MFDs**: IT and cyber-security for client data; AMFI's data-sharing principles. Any vendor is a processor under a written contract.
- Show investors their own data only, and never use a held-elsewhere view to push switching to regular plans for commission.

## Sources

- Sahamati FAQ: https://sahamati.org.in/faq/
- Setu licence list: https://docs.setu.co/data/account-aggregator/licenses-and-go-live/licenses
- FIPs live on AA: https://sahamati.org.in/fi-types-activated-by-non-banking-fips-on-aa/
- ReBIT mutual fund schema: https://specifications.rebit.org.in/api_schema/account_aggregator/documentation/mutual_funds.html
- AMFI asks MF Central to stop third-party sharing: https://www.business-standard.com/markets/mutual-fund/amfi-asks-mf-central-to-stop-sharing-investor-data-with-third-party-apps-125091801057_1.html
- MF Central to tighten access: https://www.business-standard.com/markets/mutual-fund/mf-central-to-tighten-third-party-data-access-says-cams-md-anuj-kumar-125111401771_1.html
- CASParser docs and pricing: https://casparser.in
- AMFI revised Code of Conduct for MFDs: https://www.amfiindia.com/Themes/Theme1/downloads/circulars/ARNCircular22a-RevisedCodeofConductforMFDs2022.pdf
- DPDP Rules 2025: https://static.pib.gov.in/WriteReadData/specificdocs/documents/2025/nov/doc20251117695301.pdf

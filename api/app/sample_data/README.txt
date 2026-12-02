SYNTHETIC registrar files. Every investor, PAN, folio, scheme code, ISIN, ARN and transaction in
this folder is invented; none of it comes from a real CAMS or KFintech file. Investor and scheme
names in the rows say SYNTHETIC, so a row copied out of these files still says what it is.

cams_wbr2_layout.csv          the CAMS WBR2 transaction feed's columns (USRTRXNO, TRNSERIALNO, FOLIO_NO,
                              PRODCODE, SCHEME_CODE, TRADDATE, TRXNTYPE, TRXNMODE, UNITS, AMOUNT, NAV …),
                              comma separated. Line 2 is a purchase; lines 3 and 4 are a purchase and its
                              rejection (PR, mode R, the same USRTRXNO); lines 5 and 6 a SIP instalment and
                              a redemption on a second folio. The transaction importer's tests read these
                              lines by number (tests/fixtures/rta_txn/build.py), so keep the header on line 1
                              and the rows in this order.
kfintech_mfsd201_layout.txt   the KFintech MFSD201 transaction feed's columns (INWARDNUM0, TD_TRNO, TD_PTRNO,
                              TD_ACNO, FMCODE, TD_PURRED, TD_TRTYPE, TRNMODE, TD_UNITS, TD_AMT, TD_NAV …),
                              pipe separated; a purchase, then a switch out and its switch in.

The header is the first line of each file, as in a registrar's own file. The column names follow the
feed signatures in app/services/rta/detect.py (taken from code written against real files); ISIN and
EMAIL / MOBILE are added so the rows can match schemes and investors. Product codes (OLD, LIQ, Y01RG …)
are the test resolver's, not a fund house's.
Real mailback files usually come as DBF inside a password-protected zip; the importer reads those
too (see app/services/rta/readers.py).

These two files use invented ISINs, so they do not import into the demo firm. For a file that does,
download one from RTA files → Sample files (GET /api/rta/sample/cams or /kfintech): it is built in
the same layouts from the demo firm's own folios, and its name says SYNTHETIC.

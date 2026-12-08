# Rettelser

Rettelser af data, der allerede har været offentliggjort her, og kendte afvigelser i kilden. Nyeste øverst.

## 2026-12-08: DKK-priser regnet om med den rigtige valutakurs

DKK-priserne kommer fra Energinet. Vores målinger viser, at de svarer til EUR-prisen ganget med ECB's referencekurs for den seneste danske bankdag, og at et døgn først får en foreløbig kurs, som senere bliver erstattet. I de tilfælde, der står herunder, nåede den endelige kurs aldrig frem til df-data, så rækkerne stod med den foreløbige. De er nu hentet igen. Kun DKK-kolonnerne er ændret; EUR-priser, mængder, tidsstempler og antal rækker er uændrede.

| Datasæt | Zone | Rækker (UTC) | Antal rækker | Gammel kurs | Ny kurs |
|---|---|---|---|---|---|
| imbalance | DK1, DK2 | 2026-11-20 00:00 til 2026-11-22 03:30 | 207 pr. zone | 7,4742 | 7,4746 |
| mfrr_cap | DK1, DK2 | 2026-10-27 23:00 til 2026-10-28 03:00 | 5 pr. zone | 7,4742 | 7,4741 |
| mfrr_cap | DK1, DK2 | 2026-11-19 23:00 til 2026-11-22 03:00 | 53 pr. zone | 7,4742 | 7,4746 |
| afrr | DK1 | 2026-08-02 22:00 til 2026-08-03 02:00 | 5 | 7,4752 | 7,4749 |
| afrr | DK1 | 2026-09-01 22:00 til 2026-09-02 02:00 | 5 | 7,4748 | 7,4750 |
| afrr | DK1 | 2026-11-19 23:00 til 2026-11-22 22:00 | 72 | 7,4742 | 7,4746 |
| afrr | DK1 | 2026-11-22 23:00 til 2026-11-23 03:00 | 5 | 7,4742 | 7,4746 |

Største ændring i en DKK-værdi: imbalance 0,40 kr./MWh, mfrr_cap 0,072 kr./MW, afrr 0,002 kr./MW. I imbalance er alle fem DKK-kolonner regnet om, ikke kun ubalanceprisen. I alt 617 rækker.

Har du hentet filerne før 2026-12-08 og bruger DKK-kolonnerne, bør du hente `imbalance/DK1_2026.csv`, `imbalance/DK2_2026.csv`, `mfrr_cap/DK1_2026.csv`, `mfrr_cap/DK2_2026.csv` og `afrr/DK1_2026.csv` igen. Bruger du kun EUR-kolonnerne, er intet ændret.

### Kendte afvigelser i kilden, som ikke er rettet

I spot har Energinets egne data en forældet kurs i disse rækker. df-data afspejler Energinet her og retter ikke selv:

| Datasæt | Zone | Rækker (UTC) | Kurs i data | ECB's referencekurs | Største forskel |
|---|---|---|---|---|---|
| spot | DK1, DK2 | 2026-01-05 23:00 til 23:45 (første danske time 6/1) | 7,4695 | 7,4727 | 0,37 kr./MWh |
| spot | DK1, DK2 | 2026-11-19 23:00 til 2026-11-22 23:45 (danske døgn 20.–22/11 og første time 23/11) | 7,4742 | 7,4746 | 0,10 kr./MWh |

EUR-priserne er rigtige. Regner du selv DKK af EUR med ECB's kurs, får du en forskel på højst det viste.

### Fremover

- Kontrollen før hver opdatering sammenligner nu DKK-priserne med ECB's referencekurs (seneste danske bankdag) og advarer, hvis en kursdato ikke stemmer.
- Det natlige vindue, hvor kilden hentes igen, er udvidet fra 3 til 7 døgn, så sene omregninger hos Energinet kommer med.

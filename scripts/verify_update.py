#!/usr/bin/env python3
"""
verify_update.py — kontrol der skal bestaas foer en automatisk commit.

Under manuel drift er `git diff` reviewfladen. Under cron er der ingen der
laeser den, saa kontrollen skal ligge i koden i stedet. Scriptet er skrevet
til at kunne blive roedt: hver kontrol har en kendt maade at fejle paa, og
--selftest fremkalder dem.

Exit 0 = commit forsvarligt. Exit 1 = stop, et menneske skal se paa det.

Kørsel:
    python scripts/verify_update.py --repo .
    python scripts/verify_update.py --repo . --selftest
"""
from __future__ import annotations
import argparse
import subprocess
import sys
from datetime import timedelta
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP
from pathlib import Path

import pandas as pd

DATA_DIRS = ["spot", "afrr", "mfrr_cap", "mfrr_act", "imbalance", "dmi"]
TCOL = {"spot": "hour_utc", "dmi": "hour_utc"}


class Result:
    def __init__(self) -> None:
        self.fails: list[str] = []
        self.notes: list[str] = []
        self.advarsler: list[str] = []

    def fail(self, msg: str) -> None:
        self.fails.append(msg)
        print(f"  FEJL   {msg}")

    def ok(self, msg: str) -> None:
        print(f"  ok     {msg}")

    def note(self, msg: str) -> None:
        self.notes.append(msg)
        print(f"  note   {msg}")

    def advarsel(self, msg: str) -> None:
        """Skal ses af et menneske, men stopper ikke en commit (exit-koden roeres ikke)."""
        self.advarsler.append(msg)
        print(f"  advarsel {msg}")


def tcol_for(folder: str) -> str:
    return TCOL.get(folder, "TimeUTC")


# Datasaet hvor kilden reviderer allerede publicerede raekker, og hvor aendrede
# linjer derfor ikke i sig selv er en fejl. Se check_no_deletions.
REVISION_DATASETS = {"mfrr_act"}
REVISION_MAX = 1000          # ~2,5 doegn i kvarter; rummer --lookback=2

# Genhentning i tilbageblikket (session 29, maalt 2026-09-14): sysapp
# genstempler updated_at/id og regner DKK-priser om med en lidt anden kurs.
# Spot: 288 raekker nyt updated_at, 104 med |Δ DKK| <= 0,055 kr./MWh.
# aFRR: 26 raekker med |Δ DKK| <= 0,007 kr./MW/t. EUR-priserne var uaendrede.
# Det er tilladt, men KUN saadan:
#   * ingen tabte noegler, ingen dubletter, samme kolonner
#   * kun raekker inde i tilbageblikket er aendret
#   * kun metadata-kolonner, eller DKK-kolonner med |Δ| <= DKK_TOL
# Alt andet — EUR, maengder, talformat, raekkefoelge — er stadig roedt.
META_COLS = {"id", "created_at", "updated_at"}
DKK_TOL = 0.1

# Balancedata revideres sent. Sysapp har maalt EDS publicere over 58 og over 72
# timer efter driftstimen (svar 2026-09-29), og cron koerer UGENTLIGT. Et
# tilbageblik skal derfor daekke cron-intervallet PLUS forsinkelsen, ellers bliver
# en foreloebig raekke aldrig hentet igen: 7 + 3 + margen = 14 doegn. Det er
# naesten gratis i diffen, fordi de fire balancefiler ikke har id/updated_at, saa
# en uaendret raekke giver ingen linje. Spot har dem, og et 14-doegns vindue der
# ville give ~2.700 genstemplede linjer pr. zone pr. uge uden informationsvaerdi.
BALANCE_DIRS = {"afrr", "mfrr_cap", "mfrr_act", "imbalance"}
LOOKBACK_BALANCE_DAYS = 14   # skal matche cron_update.sh
LOOKBACK_DAYS = 2            # skal matche update_data.py --lookback (spot, dmi)
WINDOW_SLACK_DAYS = 1

# EDS' nyeste kvarterer er foreloebige: priskolonner tomme, aFRR-maengder 0,00.
# Bekraeftet af sysapp 2026-09-29 som kildens normaltilstand, ikke en fejl — den
# forsvinder naar raekken hentes igen. Kontroller derfor kun aeldre raekker, og
# lad et hul i den friske ende vaere en note indtil det er gammelt nok til at
# vaere en fejl. GRACE_DAYS skal vaere mindre end genhentningsvinduet, ellers
# kan et noteret hul aldrig blive hentet igen.
PROVISIONAL_DAYS = 4
GRACE_DAYS = 4

# Kontrollen for tomme raekker. Spot er ikke med: en spotpris paa praecis 0 er en
# rigtig markedspris, og der er 1.359 af dem i historikken.
TOMME_DIRS = {"afrr", "mfrr_cap", "mfrr_act", "imbalance", "dmi"}
NOEGLE_COLS = {"TimeUTC", "TimeDK", "PriceArea", "hour_utc", "hour_dk",
               "price_area", "area", "unixtime", "id", "created_at", "updated_at"}
# Bekraeftede undtagelser, alle i fortiden, saa de kan ikke skjule en fremtidig
# fejl paa samme dato.
#   afrr/DK1: sysapp har verificeret de 19 raekker mod EDS — identiske, aegte
#             nul-efterspoergsel i et marked under opbygning.
#   dmi/fyn:  to timer uden observationer fra stationen, 2023-04-22.
TOMME_UNDTAGELSER = {
    ("afrr", "DK1"): {"2024-10-01", "2024-10-02", "2025-03-26", "2025-03-27"},
    ("dmi", "fyn"): {"2023-04-22"},
}

# Serier pipelinen vedligeholder. spot/DE, NO2, SE3, SE4 og SYSTEM er rester fra
# en engangsanalyse; de stopper 2025-09-30, og PRICE_ZONES i update_data.py
# indeholder kun DK1 og DK2. En aargraensekontrol paa dem ville vaere permanent
# roed.
VEDLIGEHOLDTE = {
    "spot": {"DK1", "DK2"}, "afrr": {"DK1"}, "mfrr_cap": {"DK1", "DK2"},
    "mfrr_act": {"DK1", "DK2"}, "imbalance": {"DK1", "DK2"},
    "dmi": {"fyn", "vestkyst", "karup", "ringsted"},
}

# Kursrevision (maalt 2026-09-21): DKK-kolonnen kan ogsaa aendre sig mere end
# DKK_TOL, naar kilden har regnet et dansk leveringsdoegn om med en revideret
# EUR/DKK-kurs. Spot 14/9 00:00-01:45 DK: 7,4748 -> 7,4753, EUR uaendret,
# |Δ| op til 0,111 kr./MWh ved ~220 EUR. Det sker ved doegngraensen, fordi
# filerne klippes ved UTC-midnat mens kursen gaelder pr. dansk doegn, og det vil
# komme igen. Den absolutte graense er den forkerte maalestok ved priser paa
# 1.500 kr./MWh; en kursrevision genkendes i stedet paa sin form:
#   * EUR-parret (X_dkk/X_eur, XDKK/XEUR) er uaendret i de samme raekker
#   * pr. dansk doegn: EN gammel og EN ny kurs forklarer alle aendrede raekker
#     (restafvigelse |DKK - EUR*kurs| <= KURS_RES_TOL)
#   * begge kurser ligger i ERM II-baandet, og springet er <= KURS_REL_TOL
# Alt andet — EUR aendret, flere kurser samme doegn, spring > 0,1 % — er roedt.
KURS_RES_TOL = 0.006         # halv enhed ved 2 decimaler (imbalance) + margen
KURS_REL_TOL = 1e-3          # maalte spring: 2,7e-5 og 6,7e-5
KURS_BAAND = (7.2925, 7.6282)  # ERM II: 7,46038 +/- 2,25 %
KURS_MIN_EUR = 1.0           # kurs fittes kun paa raekker med |EUR| >= 1


# Kurskontrol pr. kursdato (2026-12-07, maalt i K0/K0b — se REPORT.md i
# scratchpad/dfdata_kurskontrol). Kilden (Energinet/EDS; sysapp gemmer feltet
# uaendret) regner DKK = EUR * kurs med en kurs paa 4 decimaler:
#   imbalance  kursen foelger UTC-doegnet, DKK har 2 decimaler, og en praecis
#              halv oere rundes begge veje (613 op, 443 ned af 1.056). Testen er
#              derfor |DKK - EUR*kurs| <= 0,005, lukket, i eksakt decimalregning.
#   mfrr_cap,  kursen foelger det danske doegn, DKK har 6 decimaler:
#   afrr       DKK == EUR*kurs, eksakt.
#   spot       dansk doegn, men IKKE eksakt siden september 2026 (afvigelse op
#              til 2,2e-4, aarsag ukendt). Beholder median-metoden nedenfor.
# Loerdag og soendag har fredagens kurs (0 afvigelser i 2026), saa fredag-soendag
# er EN kursgruppe. Ingen median og ingen margen i de eksakte tests.
#
# Den 30. november 2026 fik soendag 22/11 mandagens kurs paa en del af raekkerne
# (EUR uaendret, een gammel og een ny kurs), og det blev godkendt i haanden. Det
# var forkert: kursdatoen var endelig. Derfor to regler ud over selve kursen:
#   * hele kursgruppen i den NYE fil skal have een kurs, ikke kun de aendrede
#     raekker — og |Δ| er ligegyldig (mfrr_cap gled igennem med |Δ| 0,005)
#   * en kursrevision maa kun ramme en FORELOEBIG kursgruppe (78 af 78 legitime
#     revisioner i historikken; de 4 forkerte ramte en endelig)
# FORELOEBIG = gruppen ligger paa eller efter datafronten L minus 1 doegn, og er
# blandt de to nyeste kursgrupper i filen paa HEAD. L er _frontier (nyeste doegn
# i spot og dmi, UTC-dato) og sammenlignes som ren dato med kursgruppen, uanset
# om gruppen er et UTC-doegn (imbalance) eller et dansk doegn (de oevrige).
# Er L mere end FRONT_SLACK_DOEGN aeldre end filens egen front, er spot eller dmi
# gaaet i staa, og "foreloebig" ville brede sig bagud: saa er svaret FEJL.
KURSMETODE = {"imbalance": "interval", "mfrr_cap": "lig", "afrr": "lig",
              "spot": "median"}
KURSDATO_UTC = {"imbalance"}         # resten: dato i Europe/Copenhagen
HALV_ENHED = Decimal("0.005")        # halv oere; kun metoden "interval"
KURS_TRIN = Decimal("0.0001")
FORELOEBIG_DOEGN = 1
NYESTE_GRUPPER = 2
FRONT_SLACK_DOEGN = 1
KURS_MAX_KANDIDATER = 4000           # stoerre spaend klippes til baandet

# Helfilsscanningen (check_kursgrupper) lister kursgrupper med mere end een kurs.
# De opstaar ogsaa naar en revision ALDRIG kommer (en foreloebig raekke der ikke
# blev regnet om), og dem kan kontrollen af aendrede raekker ikke se. Scanningen
# er en advarsel indtil de kendte tilfaelde er repareret; SCAN_BLOKERER saettes
# foerst efter saerskilt beslutning.
SCAN_AAR = 2                         # indevaerende og forrige aarsfil
SCAN_BLOKERER = False


_USAT = object()      # "endnu ikke beregnet", til forskel fra "findes ikke"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, capture_output=True,
                          text=True, check=True).stdout


def _head_csv(repo: Path, path: str) -> pd.DataFrame:
    import io
    return pd.read_csv(io.StringIO(_git(repo, "show", f"HEAD:{path}")),
                       dtype=str, keep_default_na=False)


def _frontier(repo: Path) -> pd.Timestamp | None:
    """Seneste doegn i spot og dmi paa HEAD — udgangspunkt for vinduet."""
    seneste = []
    for folder in ("spot", "dmi"):
        m = None
        for path in _git(repo, "ls-tree", "--name-only", "HEAD",
                         f"{folder}/").split():
            if not path.endswith(".csv"):
                continue
            t = pd.to_datetime(_head_csv(repo, path)[tcol_for(folder)],
                               errors="coerce").max()
            if pd.notna(t) and (m is None or t > m):
                m = t
        if m is not None:
            seneste.append(m.normalize())
    if not seneste:
        return None
    return min(seneste)


def _window_start(base: pd.Timestamp | None, folder: str) -> pd.Timestamp | None:
    """
    Hvor langt tilbage maa en aendring ligge for denne mappe.

    Balancedata genhentes i et langt vindue, fordi kilden reviderer sent; spot og
    dmi kun i det korte. Vinduet foelger derfor mappen og ikke koerslen — ellers
    skulle graensen saettes efter det loseste datasaet, og vaernet mod en --force
    der ramte for bredt ville blive tilsvarende slapt for spot.
    """
    if base is None:
        return None
    dage = LOOKBACK_BALANCE_DAYS if folder in BALANCE_DIRS else LOOKBACK_DAYS
    return base - pd.Timedelta(days=dage + WINDOW_SLACK_DAYS)


def _is_dkk(col: str) -> bool:
    return col.endswith("DKK") or col.endswith("_dkk")


def _eur_col(c: str, cols) -> str | None:
    """EUR-parret til en DKK-kolonne, hvis det findes."""
    e = (c[:-4] + "_eur") if c.endswith("_dkk") else (c[:-3] + "EUR")
    return e if e in cols else None


def _kursrevision(x: pd.Series, y: pd.Series, eur: pd.Series,
                  t: pd.Series, ud: list | None = None) -> tuple[str | None, str]:
    """
    Forklarer (x -> y) sig som EN kursrevision pr. dansk doegn?
    Returnerer (beskrivelse, "") hvis ja, ellers (None, grund).

    Median-metoden: bruges kun for datasaet uden eksakt kurs (spot). `ud` faar
    en raekke pr. dansk doegn: (dato, gammel kurs, ny kurs, max |Δ|, antal);
    kurserne er None naar doegnet ikke har raekker at fitte paa.
    """
    dag = (pd.to_datetime(t).dt.tz_localize("UTC")
           .dt.tz_convert("Europe/Copenhagen").dt.date)
    dele = []
    for d, idx in dag.groupby(dag).groups.items():
        xo, yn, e = x.loc[idx], y.loc[idx], eur.loc[idx]
        stor = e.abs() >= KURS_MIN_EUR
        if not stor.any():
            if (yn - xo).abs().max() <= DKK_TOL:
                if ud is not None:
                    ud.append((d, None, None, float((yn - xo).abs().max()), len(idx)))
                continue
            return None, f"{d}: ingen raekker med |EUR| >= {KURS_MIN_EUR} at fitte kursen paa"
        ko = float((xo[stor] / e[stor]).median())
        kn = float((yn[stor] / e[stor]).median())
        rest = max(float((xo - e * ko).abs().max()), float((yn - e * kn).abs().max()))
        if rest > KURS_RES_TOL:
            return None, f"{d}: ikke en ensartet kurs (restafvigelse {rest:.3g})"
        lo, hi = KURS_BAAND
        if not (lo <= ko <= hi and lo <= kn <= hi):
            return None, f"{d}: kurs {ko:.4f} -> {kn:.4f} uden for ERM II-baandet"
        if abs(kn / ko - 1) > KURS_REL_TOL:
            return None, f"{d}: kursspring {ko:.4f} -> {kn:.4f} > {KURS_REL_TOL:.1%}"
        dele.append(f"{d} {ko:.4f}->{kn:.4f}")
        if ud is not None:
            ud.append((d, ko, kn, float((yn - xo).abs().max()), len(idx)))
    return ("kurs " + ", ".join(dele) if dele else "kurs uaendret"), ""


def _kalenderdato(t: pd.Series, folder: str) -> pd.Series:
    """Kursdato som kalenderdato: UTC for imbalance, dansk tid for de oevrige."""
    t = pd.to_datetime(t)
    if folder in KURSDATO_UTC:
        return t.dt.date
    return t.dt.tz_localize("UTC").dt.tz_convert("Europe/Copenhagen").dt.date


def _kursgruppe(d):
    """Loerdag og soendag hoerer til fredagens kurs."""
    wd = d.weekday()
    return d - timedelta(days=wd - 4) if wd >= 5 else d


def _stak(df: pd.DataFrame, folder: str) -> pd.DataFrame:
    """
    Alle (EUR, DKK)-par i filen under hinanden, som strenge, med kursdato og
    kursgruppe. Raekker hvor EUR eller DKK er tom indgaar ikke (kildens
    foreloebige kvarterer).
    """
    t = pd.to_datetime(df[tcol_for(folder)], errors="coerce")
    ok = t.notna()
    kd = pd.Series(index=df.index, dtype=object)
    if ok.any():
        kd[ok] = _kalenderdato(t[ok], folder)
    dele = []
    for c in df.columns:
        e = _eur_col(c, df.columns) if _is_dkk(c) else None
        if e is None:
            continue
        m = ok & (df[c] != "") & (df[e] != "")
        dele.append(pd.DataFrame({"t": t[m], "kd": kd[m], "E": df.loc[m, e],
                                  "D": df.loc[m, c], "kol": c}))
    if not dele:
        return pd.DataFrame(columns=["t", "kd", "E", "D", "kol", "grp"])
    s = pd.concat(dele, ignore_index=True)
    s["grp"] = s.kd.map(_kursgruppe)
    return s


def _nyeste_grupper(df: pd.DataFrame, folder: str) -> list:
    """De NYESTE_GRUPPER nyeste kursgrupper der findes i filen."""
    t = pd.to_datetime(df[tcol_for(folder)], errors="coerce").dropna()
    if t.empty:
        return []
    return sorted(set(_kalenderdato(t, folder).map(_kursgruppe)))[-NYESTE_GRUPPER:]


def _kandidater(g: pd.DataFrame, metode: str) -> tuple[list | None, str, float]:
    """
    De 4-decimalers kurser der forklarer ALLE raekker i g, i eksakt decimalregning.

    Returnerer (kurser, info, max |EUR|). kurser er None naar gruppen ikke kan
    testes (ingen raekke med EUR != 0), og tom naar ingen kurs passer.
    Kandidaterne kommer fra raekken med stoerst |EUR|: metoden "lig" giver een
    (DKK/EUR), "interval" giver alle kurser i [(|DKK|-h)/|EUR|, (|DKK|+h)/|EUR|].
    Hver kandidat proeves mod samtlige raekker. Ingen median, ingen margen.
    """
    try:
        par = [(Decimal(e), Decimal(d)) for e, d in zip(g.E, g.D)]
    except InvalidOperation:
        return [], "ikke-numerisk vaerdi", 0.0
    if any(not (e.is_finite() and d.is_finite()) for e, d in par):
        return [], "ikke-numerisk vaerdi", 0.0
    if any(e == 0 and d != 0 for e, d in par):
        return [], "EUR = 0 med DKK != 0", 0.0
    par = [(e, d) for e, d in par if e != 0]
    if not par:
        return None, "ingen raekker med EUR != 0", 0.0
    e0, d0 = max(par, key=lambda p: abs(p[0]))
    if metode == "lig":
        kand = [(d0 / e0).quantize(KURS_TRIN, rounding=ROUND_HALF_UP)]
        ok = [k for k in kand if all(d == e * k for e, d in par)]
    else:
        lo = int(((abs(d0) - HALV_ENHED) / abs(e0) / KURS_TRIN)
                 .to_integral_value(rounding=ROUND_CEILING))
        hi = int(((abs(d0) + HALV_ENHED) / abs(e0) / KURS_TRIN)
                 .to_integral_value(rounding=ROUND_FLOOR))
        lo = max(lo, 1)
        if hi - lo + 1 > KURS_MAX_KANDIDATER:
            lo = max(lo, int(Decimal(str(KURS_BAAND[0])) / KURS_TRIN))
            hi = min(hi, int(Decimal(str(KURS_BAAND[1])) / KURS_TRIN))
        kand = [v * KURS_TRIN for v in range(lo, hi + 1)]
        ok = [k for k in kand if all(abs(d - e * k) <= HALV_ENHED for e, d in par)]
    return ok, "", float(abs(e0))


def _raekkekurs(e: Decimal, d: Decimal, metode: str):
    """Den ene 4-decimalers kurs raekken bestemmer; None = flere, "x" = ingen."""
    if metode == "lig":
        k = (d / e).quantize(KURS_TRIN, rounding=ROUND_HALF_UP)
        return k if e * k == d else "x"
    if (d > 0) != (e > 0):
        return "x" if abs(d) > HALV_ENHED else None
    lo = ((abs(d) - HALV_ENHED) / abs(e) / KURS_TRIN).to_integral_value(rounding=ROUND_CEILING)
    hi = ((abs(d) + HALV_ENHED) / abs(e) / KURS_TRIN).to_integral_value(rounding=ROUND_FLOOR)
    if lo > hi:
        return "x"
    return lo * KURS_TRIN if lo == hi else None


def _segmenttekst(raekker: list) -> str:
    """
    [(tid, kurs | None | "x")] -> "2 kurser — 7.4742 fra..til UTC (n raekker); ...".
    Raekker der ikke bestemmer kursen (None) springes over; "x" taelles saerskilt.
    """
    raekker = sorted(raekker, key=lambda r: r[0])
    seg, uden = [], [t for t, k in raekker if isinstance(k, str)]
    for t, k in raekker:
        if k is None or isinstance(k, str):
            continue
        if seg and seg[-1][0] == k:
            seg[-1][2] = t
            seg[-1][3].add(t)
        else:
            seg.append([k, t, t, {t}])
    if not seg and not uden:
        return "ingen faelles kurs, og ingen raekke bestemmer kursen entydigt"
    n = len({k for k, *_ in seg})
    tekst = [f"{k:.4f} {a:%Y-%m-%d %H:%M}..{b:%Y-%m-%d %H:%M} UTC ({len(ts)} raekker)"
             for k, a, b, ts in seg[:6]]
    if len(seg) > 6:
        tekst.append(f"... og {len(seg) - 6} stykker til")
    if uden:
        tekst.append(f"{len(uden)} vaerdier uden nogen 4-decimalers kurs "
                     f"(foerste {uden[0]:%Y-%m-%d %H:%M} UTC)")
    hoved = f"{n} kurser" if n != 1 else "ingen faelles kurs"
    return f"{hoved} — " + "; ".join(tekst)


def _segmenter(g: pd.DataFrame, metode: str) -> str:
    """Beskriv en kursgruppe uden faelles kurs: hvilke kurser, i hvilke tidsrum."""
    r = []
    for t, e, d in zip(g.t, g.E, g.D):
        try:
            e, d = Decimal(e), Decimal(d)
        except InvalidOperation:
            r.append((t, "x"))
            continue
        if e == 0:
            if d != 0:
                r.append((t, "x"))
            continue
        r.append((t, _raekkekurs(e, d, metode)))
    return _segmenttekst(r)


def _segmenter_median(t: pd.Series, e: pd.Series, d: pd.Series) -> str:
    """Som _segmenter, for median-metoden: raekkens kurs er round(DKK/EUR, 4)."""
    stor = e.abs() >= KURS_MIN_EUR
    k = (d[stor] / e[stor]).round(4)
    return _segmenttekst([(tt, Decimal(f"{kk:.4f}")) for tt, kk in zip(t[stor], k)])


def _i_baand(k) -> bool:
    return KURS_BAAND[0] <= float(k) <= KURS_BAAND[1]


def _kurstekst(k: list | None) -> str:
    if k is None:
        return "?"
    if not k:
        return "flere"
    return f"{k[0]:.4f}" if len(k) == 1 else f"{min(k):.4f}–{max(k):.4f}"


def _foreloebig(gruppe, base: pd.Timestamp | None, nyeste: list) -> bool:
    """Maa kursen for denne kursgruppe endnu blive revideret? Se KURSMETODE."""
    if base is None:
        return False
    return (pd.Timestamp(gruppe) >= base - pd.Timedelta(days=FORELOEBIG_DOEGN)
            and gruppe in nyeste)


def _front_foraeldet(base: pd.Timestamp | None, filfront: pd.Timestamp) -> bool:
    """Datafronten (spot/dmi) er mere end FRONT_SLACK_DOEGN aeldre end filens egen."""
    return base is None or base < filfront - pd.Timedelta(days=FRONT_SLACK_DOEGN)


def _kurs_eksakt(path: str, folder: str, metode: str, old: pd.DataFrame,
                 new: pd.DataFrame, kurskol: dict, base, nyeste: list,
                 foraeldet: bool, front_txt: str, dkk_max: float,
                 stat: dict) -> tuple[list[str], list[str], float]:
    """
    Kurstesten for datasaet med eksakt kurs (imbalance, mfrr_cap, afrr).
    Pr. kursgruppe med mindst een aendret DKK-vaerdi — alle filens DKK-kolonner
    under eet, og alle raekker i gruppen i den nye fil, ikke kun de aendrede.
    Returnerer (fejl, notedele, dkk_max).
    """
    fejl, dele = [], []
    aendr: dict = {}
    for c, (m, x, y, e, d, _eur) in kurskol.items():
        tt = pd.to_datetime(pd.Series(x.index.get_level_values(0), index=x.index))
        kd = _kalenderdato(tt, folder)
        for i in x.index:
            g = aendr.setdefault(_kursgruppe(kd[i]), {"kol": [], "t": set(),
                                                      "kd": set(), "d": 0.0})
            if c not in g["kol"]:
                g["kol"].append(c)
            g["t"].add(tt[i])
            g["kd"].add(kd[i])
            g["d"] = max(g["d"], abs(float(y[i] - x[i])))
    so, sn = _stak(old, folder), _stak(new, folder)
    for G in sorted(aendr):
        g = aendr[G]
        stat["testet"] += 1
        hvor = "kursdato " + ", ".join(str(v) for v in sorted(g["kd"]))
        if g["kd"] != {G}:
            hvor += f" (kursgruppe {G})"
        hvad = (f"{', '.join(g['kol'])} {len(g['t'])} raekker "
                f"{min(g['t']):%Y-%m-%d %H:%M}..{max(g['t']):%Y-%m-%d %H:%M} UTC")
        gn = sn[sn.grp == G]
        kn, info, emax = _kandidater(gn, metode)
        if kn is not None and not kn:
            fejl.append(f"{path}: {hvor}: {_segmenter(gn, metode)}"
                        + (f" [{info}]" if info else ""))
            continue
        if kn is None:
            # Intet at teste kursen paa. DKK skal vaere 0 naar EUR er 0, saa en
            # aegte aendring kan ikke lande her; graensen gaelder for en sikkerheds skyld.
            stat["kan_ikke_testes"] += 1
            if g["d"] > DKK_TOL:
                fejl.append(f"{path}: {hvor}: max |Δ| {g['d']:.4g} > {DKK_TOL}, {info}")
            else:
                dkk_max = max(dkk_max, g["d"])
                dele.append(f"{hvor}: {info}; kurs kan ikke testes")
            continue
        inde = [k for k in kn if _i_baand(k)]
        if not inde:
            fejl.append(f"{path}: {hvor}: kurs {_kurstekst(kn)} uden for ERM II-baandet")
            continue
        kn = inde
        entydig = len(kn) == 1
        if not entydig:
            stat["ikke_entydige"] += 1
        tvivl = "" if entydig else f" (ikke entydig, max |EUR| {emax:.2f})"
        ko, _, _ = _kandidater(so[so.grp == G], metode)
        if ko and set(ko) & set(kn):
            # Ingen paaviselig kursaendring (fx en halv oere rundet den anden vej).
            if g["d"] > DKK_TOL:
                fejl.append(f"{path}: {hvor}: {hvad}, max |Δ| {g['d']:.4g} > {DKK_TOL} "
                            f"med uaendret kurs {_kurstekst(kn)}")
                continue
            dkk_max = max(dkk_max, g["d"])
            if not entydig:
                dele.append(f"{hvor}: kurs ikke entydig: kandidater {_kurstekst(kn)}, "
                            f"max |EUR| {emax:.2f}; kan ikke skelne gammel og ny kurs")
            continue
        skift = f"kurs {_kurstekst(ko)} -> {_kurstekst(kn)}{tvivl}"
        if ko and len(ko) == 1 and entydig and abs(float(kn[0] / ko[0]) - 1) > KURS_REL_TOL:
            fejl.append(f"{path}: {hvor}: kursspring {ko[0]:.4f} -> {kn[0]:.4f} "
                        f"> {KURS_REL_TOL:.1%}")
            continue
        if foraeldet:
            fejl.append(f"{path}: {hvor}: {front_txt}; {skift} kan ikke vurderes")
            continue
        if not _foreloebig(G, base, nyeste):
            fejl.append(f"{path}: {hvor}: {skift}, men kursdatoen var endelig ved "
                        f"forrige commit (datafront {base:%Y-%m-%d})")
            continue
        dkk_max = max(dkk_max, g["d"])
        dele.append(f"{hvor}: {hvad}, {skift}, max |Δ| {g['d']:.3g}")
    return fejl, dele, dkk_max


def _kurs_median(path: str, kurskol: dict, base, nyeste: list, foraeldet: bool,
                 front_txt: str, dkk_max: float,
                 stat: dict) -> tuple[list[str], list[str], float]:
    """
    Kurstesten for datasaet uden eksakt kurs (spot): den hidtidige median-metode
    paa de aendrede raekker, nu uanset |Δ|, plus kravet om foreloebig kursdato.
    """
    fejl, dele = [], []
    for c, (m, x, y, e, d, eur) in kurskol.items():
        tt = pd.Series(x.index.get_level_values(0), index=x.index)
        ud: list = []
        rev, hvorfor = _kursrevision(x, y, eur, tt, ud)
        if rev is None:
            grund = f"max |Δ| {d:.4g}" + (f" > {DKK_TOL}" if d > DKK_TOL else "")
            fejl.append(f"{path}: {c} aendret i {int(m.sum())} raekker, {grund}, "
                        f"ikke kursrevision: {hvorfor}")
            continue
        for dag, ko, kn, dmax, n in ud:
            stat["testet"] += 1
            hvor = f"kursdato {dag}"
            if ko is None:
                stat["kan_ikke_testes"] += 1
                dkk_max = max(dkk_max, dmax)
                dele.append(f"{hvor}: {c} {n} raekker, ingen raekker med |EUR| >= "
                            f"{KURS_MIN_EUR}; kurs kan ikke testes")
                continue
            if f"{ko:.4f}" == f"{kn:.4f}":
                if dmax > DKK_TOL:
                    fejl.append(f"{path}: {hvor}: {c} {n} raekker, max |Δ| {dmax:.4g} > "
                                f"{DKK_TOL} med uaendret kurs {kn:.4f}")
                else:
                    dkk_max = max(dkk_max, dmax)
                continue
            skift = f"kurs {ko:.4f} -> {kn:.4f}"
            if foraeldet:
                fejl.append(f"{path}: {hvor}: {front_txt}; {skift} kan ikke vurderes")
                continue
            if not _foreloebig(_kursgruppe(dag), base, nyeste):
                fejl.append(f"{path}: {hvor}: {skift}, men kursdatoen var endelig ved "
                            f"forrige commit (datafront {base:%Y-%m-%d})")
                continue
            dkk_max = max(dkk_max, dmax)
            dele.append(f"{hvor}: {c} {n} raekker, {skift}, max |Δ| {dmax:.3g}")
    return fejl, dele, dkk_max


def _classify(repo: Path, path: str, base: pd.Timestamp | None,
              stat: dict | None = None) -> tuple[list[str], str]:
    """
    Returnerer (fejl, note) for en fil med fjernede linjer.

    DKK-aendringer med uaendret EUR skal bestaa kurstesten uanset stoerrelse:
    hele kursgruppen i den nye fil har EN kurs, og er kursen en anden end foer,
    skal gruppen vaere foreloebig. DKK_TOL gaelder kun aendringer der ikke
    skyldes kursen (EUR ogsaa aendret, intet EUR-par, eller uaendret kurs).
    `stat` taeller testede grupper, ikke-entydige (flere kurser passer) og dem
    der ikke kan testes (ingen raekke at bestemme kursen paa), hver for sig.
    """
    if stat is None:
        stat = {}
    stat.setdefault("testet", 0)
    stat.setdefault("ikke_entydige", 0)
    stat.setdefault("kan_ikke_testes", 0)
    folder = path.split("/")[0]
    start = _window_start(base, folder)
    old = _head_csv(repo, path)
    new = pd.read_csv(repo / path, dtype=str, keep_default_na=False)
    fejl = []
    if list(old.columns) != list(new.columns):
        return [f"{path}: kolonner aendret"], ""
    keys = [tcol_for(folder)] + [c for c in ("price_area", "PriceArea")
                                 if c in old.columns]
    if new.duplicated(keys).any():
        fejl.append(f"{path}: {int(new.duplicated(keys).sum())} dublerede noegler")
    o = old.drop_duplicates(keys).set_index(keys)
    n = new.drop_duplicates(keys).set_index(keys)
    tabt = o.index.difference(n.index)
    if len(tabt):
        fejl.append(f"{path}: {len(tabt)} tabte raekker (foerste {tabt[0]})")
    fael = o.index.intersection(n.index)
    a, b = o.loc[fael], n.loc[fael]
    diff = a.ne(b)
    aendret = diff.any(axis=1)
    if not aendret.any():
        if not fejl:
            fejl.append(f"{path}: linjer fjernet uden aendrede raekker "
                        "(raekkefoelge eller format)")
        return fejl, ""
    t = pd.to_datetime(pd.Index(a.index[aendret].get_level_values(0)))
    if start is None or t.min() < start:
        fejl.append(f"{path}: aendringer foer tilbageblikket "
                    f"({t.min()} < {start})")
    dkk_max = 0.0
    dele: list[str] = []        # en del pr. revideret kursgruppe, til noten
    kurskol: dict[str, tuple] = {}
    for c in a.columns:
        m = diff[c]
        if not m.any() or c in META_COLS:
            continue
        x = pd.to_numeric(a.loc[m, c], errors="coerce")
        y = pd.to_numeric(b.loc[m, c], errors="coerce")
        if _is_dkk(c) and x.notna().all() and y.notna().all():
            d = float((y - x).abs().max())
            e = _eur_col(c, a.columns)
            if e is None:
                ikke_kurs = "intet EUR-par"
            elif diff.loc[m, e].any():
                ikke_kurs = f"{e} ogsaa aendret"
            elif pd.to_numeric(a.loc[m, e], errors="coerce").isna().any():
                ikke_kurs = f"{e} ikke numerisk"
            else:
                kurskol[c] = (m, x, y, e, d,
                              pd.to_numeric(a.loc[m, e], errors="coerce"))
                continue
            # Ikke en kursrevision: den absolutte graense gaelder som hidtil.
            if d <= DKK_TOL:
                dkk_max = max(dkk_max, d)
            else:
                fejl.append(f"{path}: {c} aendret i {int(m.sum())} raekker, "
                            f"max |Δ| {d:.4g} > {DKK_TOL}, {ikke_kurs}")
        else:
            fejl.append(f"{path}: {c} aendret i {int(m.sum())} raekker "
                        f"(fx {a.loc[m, c].iloc[0]!r} -> {b.loc[m, c].iloc[0]!r})")

    if kurskol:
        metode = KURSMETODE.get(folder, "median")
        filfront = pd.to_datetime(old[tcol_for(folder)], errors="coerce").max().normalize()
        nyeste = _nyeste_grupper(old, folder)
        foraeldet = _front_foraeldet(base, filfront)
        front_txt = (f"datafront foraeldet (L={base:%Y-%m-%d}, filens front="
                     f"{filfront:%Y-%m-%d})" if base is not None
                     else f"datafront ukendt (filens front={filfront:%Y-%m-%d})")
        if metode == "median":
            f2, d2, dkk_max = _kurs_median(path, kurskol, base, nyeste, foraeldet,
                                           front_txt, dkk_max, stat)
        else:
            f2, d2, dkk_max = _kurs_eksakt(path, folder, metode, old, new, kurskol,
                                           base, nyeste, foraeldet, front_txt,
                                           dkk_max, stat)
        fejl.extend(f2)
        dele.extend(d2)
    note = (f"{path}: {int(aendret.sum())} raekker genhentet "
            f"({t.min():%Y-%m-%d} til {t.max():%Y-%m-%d}), kun metadata og "
            f"DKK-omregning (max |Δ| {dkk_max:.3g})"
            + (f"; {'; '.join(dele)}" if dele else ""))
    return fejl, note


def check_no_deletions(repo: Path, r: Result) -> None:
    """
    Ingen slettede linjer i datafilerne — med to navngivne undtagelser.

    En opdatering tilfoejer. Sletter den, er det enten formatdrift eller en
    --force der har ramt bredere end vinduet — begge dele ser ud som gyldige
    filer bagefter. Undtagelserne: kildens revisioner i mfrr_act, og
    genstempling/DKK-omregning af raekker i tilbageblikket, herunder
    kursrevisioner af en foreloebig kursdato (se KURSMETODE).
    """
    out = subprocess.run(["git", "diff", "--numstat", "--"] + DATA_DIRS,
                         cwd=repo, capture_output=True, text=True).stdout
    stat = {"testet": 0, "ikke_entydige": 0, "kan_ikke_testes": 0}

    def taelling() -> None:
        # Skrives ALTID, ogsaa naar tallene er 0: en kurstest der ikke kunne
        # bestemme kursen maa ikke kunne bestaa uden at sige det.
        tekst = (f"kurstest: {stat['testet']} grupper testet, "
                 f"{stat['ikke_entydige']} ikke entydige, "
                 f"{stat['kan_ikke_testes']} kan ikke testes")
        (r.note if stat["ikke_entydige"] or stat["kan_ikke_testes"] else r.ok)(tekst)

    if not out.strip():
        r.note("ingen aendringer i datafilerne")
        taelling()
        return
    bad, noter = [], []
    base = _USAT
    for line in out.strip().splitlines():
        add, rem, path = line.split("\t")
        if rem == "0" or rem == "-":
            continue
        # sysapp reviderer mfrr_activation efter publicering: maalt 2026-09-09
        # aendrede TotalmFRRDownMW og mFRRLocalUpMW sig ved genhentning af et
        # doegn to maaneder gammelt. Ingen af dem bruges af modellen, men
        # aendringen er aegte og ville ellers stoppe cron hver eneste nat.
        # Graensen binder tolerancen til --lookback: en normal koersel henter
        # kun faa doegn om igen, saa flere aendrede raekker end det betyder
        # noget andet end en revision, og skal stadig vaere roedt.
        if path.split("/")[0] in REVISION_DATASETS and int(rem) <= REVISION_MAX:
            noter.append(f"{path}: {rem} raekker revideret af kilden")
            continue
        if base is _USAT:
            base = _frontier(repo)
        fejl, note = _classify(repo, path, base, stat)
        if fejl:
            bad.extend(fejl)
        else:
            noter.append(note)
    for note in noter:
        r.note(note)
    if bad:
        # Ingen afkortning. Blev listen klippet, kunne kontrollen svare paa
        # noget den ikke havde vist — praecis den tavshed den skal fjerne.
        for b in bad:
            r.fail(b)
    else:
        n = len(out.strip().splitlines())
        r.ok(f"{n} filer aendret, kun tilfoejelser og tilladte genhentninger")
    taelling()


def check_gaps(repo: Path, r: Result) -> None:
    """Intet hul stoerre end datasaettets eget skridt, bortset fra kendte."""
    kendte = {
        # Energinet mangler selv hele auktionsdoegnet 23. juni 2023 dansk tid
        # (2023-06-22 21:00 -> 2023-06-23 22:00 UTC). Verificeret fravaerende
        # hos EDS 2026-09-29, saa hullet kan ikke fyldes fra nogen kilde.
        # Serien begynder 21. juni, og doegnene omkring hullet har alle 24
        # raekker, saa det er et manglende doegn INDE i serien og ikke en
        # seriestart. Undtagelsen er permanent og ufarlig: datoen ligger i
        # fortiden, saa ingen fremtidige raekker lander der. Den stod
        # oprindeligt kun paa DK1, saa DK2 var permanent roed.
        # NB: doegnet har 23 timer. Bygger nogen en case i 2023, skal det
        # haandteres; ingen kontrol raaber op om det.
        ("mfrr_cap", "DK1"): ["2023-06-22"],
        ("mfrr_cap", "DK2"): ["2023-06-22"],

        # Undtagelserne for afrr/DK1 2026-09-04 og for DMI 2026-02-28 og
        # 2026-09-07 er fjernet 2026-09-29: sysapp har fyldt dem, og en
        # undtagelse skjuler ogsaa et fremtidigt hul paa samme dato.
        # Tilbage staar kun det doegn sysapp ikke har meldt fyldt.
    }
    for folder in DATA_DIRS:
        d = repo / folder
        if not d.exists():
            continue
        tc = tcol_for(folder)
        for f in sorted(d.glob("*.csv")):
            key = f.stem.rsplit("_", 1)[0]
            t = pd.to_datetime(pd.read_csv(f, usecols=[tc])[tc], errors="coerce")
            t = t.dropna().sort_values().drop_duplicates()
            if len(t) < 10:
                continue
            g = t.diff()
            step = g.mode().iloc[0]
            bad = g[g > max(step, pd.Timedelta("1h"))]
            nyeste = t.max()
            for i in bad.index:
                hul_start = t.loc[:i].iloc[-2]
                if str(hul_start)[:10] in kendte.get((folder, key), []):
                    continue
                besked = f"{folder}/{f.name}: hul {hul_start} -> {t.loc[i]}"
                # Et hul i den friske ende er formentlig kildens forsinkelse og
                # bliver fyldt af naeste genhentning. Det er en note, ikke en
                # fejl — men kun indtil det er aeldre end naadeperioden, saa
                # bliver det roedt af sig selv. Uden den graense stopper cron
                # hver gang afregningsdata er sent; uden eskaleringen bliver et
                # aegte hul aldrig roedt.
                if nyeste - hul_start <= pd.Timedelta(days=GRACE_DAYS):
                    r.note(besked + f" (inden for {GRACE_DAYS} doegn af "
                                    "seneste raekke — kontrolleres igen naeste koersel)")
                    continue
                r.fail(besked)


def check_mfrr_auction(repo: Path, r: Result) -> None:
    """
    24 raekker pr. doegn pr. zone i mfrr_cap.

    Faerre betyder at auction=extra er dukket op: da CSV-kontrakten ikke har
    en auction-kolonne, er (TimeUTC, PriceArea) saa ikke laengere entydig, og
    dedup kaster tavst den ene af to gyldige raekker vaek. Det er den fejl der
    ikke melder sig selv.
    """
    d = repo / "mfrr_cap"
    if not d.exists():
        return
    for f in sorted(d.glob("*.csv")):
        x = pd.read_csv(f, usecols=["TimeUTC"])
        t = pd.to_datetime(x["TimeUTC"], errors="coerce").dropna()
        pr = t.dt.date.value_counts().sort_index()
        # foerste og sidste doegn kan vaere delvise; det manglende
        # auktionsdoegn 23. juni 2023 er en kildefejl hos Energinet og ikke en
        # auction-kollision
        full = pr.iloc[1:-1] if len(pr) > 2 else pr
        full = full[[str(d) not in ("2023-06-22", "2023-06-23") for d in full.index]]
        afvig = full[full != 24]
        if len(afvig):
            r.fail(f"mfrr_cap/{f.name}: {len(afvig)} doegn uden 24 raekker "
                   f"(foerste: {afvig.index[0]} = {afvig.iloc[0]})")
        else:
            r.ok(f"mfrr_cap/{f.name}: 24 raekker/doegn")


def check_dmi_axis(repo: Path, r: Result) -> None:
    """hour_utc skal stemme med unixtime — kilden har fejlet her to gange."""
    d = repo / "dmi"
    if not d.exists():
        return
    for f in sorted(d.glob("*.csv")):
        x = pd.read_csv(f, usecols=["unixtime", "hour_utc"])
        exp = pd.to_datetime(x.unixtime, unit="s")
        got = pd.to_datetime(x.hour_utc, errors="coerce")
        n = int((exp != got).sum())
        if n:
            r.fail(f"dmi/{f.name}: {n} raekker hvor hour_utc != unixtime")
    if not r.fails:
        r.ok("dmi: hour_utc stemmer med unixtime overalt")



def _vaerdikolonner(df: pd.DataFrame) -> list[str]:
    return [c for c in df.columns if c not in NOEGLE_COLS]


def check_tomme_raekker(repo: Path, r: Result) -> None:
    """
    Ingen raekke hvor ALLE vaerdikolonner er NaN eller 0.

    Det er den fejl ingen anden kontrol kan se. Den 25. september 2026 stod et
    enkelt kvarter tomt i alle fire kvartersserier, uden hul ved siden af:
    noeglen findes, saa check_gaps er tilfreds, og det er en tilfoejelse, saa
    check_no_deletions er tilfreds. Den blev kun fundet, fordi hele ugen bagefter
    blev sammenlignet mod EDS kolonne for kolonne. I modellen ser en aFRR-pris
    paa 0 ud som en billig mulighed, ikke som manglende data, og en tom
    ubalancepris bryder den nul-NaN-kontrakt forbrugersiden er verificeret paa.

    Maalt paa historikken: ingen fortilfaelde i imbalance (0 af 110.112),
    mfrr_act (0 af 110.216) eller mfrr_cap (0 af 57.364). De to serier der HAR
    fortilfaelde staar i TOMME_UNDTAGELSER, begge verificerede.

    Raekker inden for PROVISIONAL_DAYS af filens nyeste raekke kontrolleres ikke:
    dér er tomme priskolonner kildens egen foreloebige tilstand.
    """
    fundet = False
    for folder in sorted(TOMME_DIRS):
        d = repo / folder
        if not d.exists():
            continue
        tc = tcol_for(folder)
        for f in sorted(d.glob("*.csv")):
            key = f.stem.rsplit("_", 1)[0]
            x = pd.read_csv(f, low_memory=False)
            cols = _vaerdikolonner(x)
            if not cols or tc not in x.columns:
                continue
            t = pd.to_datetime(x[tc], errors="coerce")
            v = x[cols].apply(pd.to_numeric, errors="coerce")
            tom = (v.isna() | (v == 0)).all(axis=1) & t.notna()
            if t.notna().any():
                tom &= t <= t.max() - pd.Timedelta(days=PROVISIONAL_DAYS)
            undt = TOMME_UNDTAGELSER.get((folder, key), set())
            if undt:
                tom &= ~t.dt.strftime("%Y-%m-%d").isin(undt)
            if tom.any():
                fundet = True
                r.fail(f"{folder}/{f.name}: {int(tom.sum())} raekker uden vaerdier "
                       f"(foerste: {t[tom].iloc[0]})")
    if not fundet:
        r.ok(f"ingen tomme raekker i {', '.join(sorted(TOMME_DIRS))} "
             f"(uden for de seneste {PROVISIONAL_DAYS} doegn)")


def check_aargraenser(repo: Path, r: Result) -> None:
    """
    Aarsfilerne skal haenge sammen hen over aarsskiftet.

    check_gaps maaler spring INDE i en fil. En fil der starter for sent har ingen
    spring, saa et hul paa aarsgraensen er usynligt — og en aegte seriestart og
    manglende foerste timer ser fuldstaendig ens ud. Sysapp fandt paa den maade
    2026-01-01 00:00-01:00 i fyn og vestkyst, som vores egen kortlaegning ikke
    saa, netop fordi den maalte pr. fil.

    Kun aar der foelger umiddelbart paa hinanden sammenlignes, saa en serie der
    begynder midt i et aar (mfrr_cap juni 2023, afrr oktober 2024, mfrr_act og
    imbalance marts 2025) ikke rapporteres som et hul.
    """
    import re
    for folder, noegler in sorted(VEDLIGEHOLDTE.items()):
        d = repo / folder
        if not d.exists():
            continue
        tc = tcol_for(folder)
        grupper: dict[str, dict[int, Path]] = {}
        for f in sorted(d.glob("*.csv")):
            m = re.match(r"(.+)_(\d{4})$", f.stem)
            if m and m.group(1) in noegler:
                grupper.setdefault(m.group(1), {})[int(m.group(2))] = f
        for key, aar in sorted(grupper.items()):
            ys = sorted(aar)
            for y0, y1 in zip(ys, ys[1:]):
                if y1 != y0 + 1:
                    r.fail(f"{folder}/{key}: aarsfil mangler mellem {y0} og {y1}")
                    continue
                t0 = pd.to_datetime(pd.read_csv(aar[y0], usecols=[tc])[tc],
                                    errors="coerce").dropna()
                t1 = pd.to_datetime(pd.read_csv(aar[y1], usecols=[tc])[tc],
                                    errors="coerce").dropna().sort_values()
                if t0.empty or t1.empty:
                    continue
                step = t1.drop_duplicates().diff().mode()
                step = step.iloc[0] if len(step) else pd.Timedelta("1h")
                spring = t1.min() - t0.max()
                if spring > max(step, pd.Timedelta("1h")):
                    r.fail(f"{folder}/{key}: hul paa aarsgraensen "
                           f"{t0.max()} -> {t1.min()} (spring {spring})")
                else:
                    r.ok(f"{folder}/{key} {y0}->{y1}: aarsgraensen haenger sammen")

def check_kursgrupper(repo: Path, r: Result, alle_aar: bool = False) -> dict:
    """
    Helfilsscanning: enhver kursgruppe skal have EN kurs. Blokerer ikke.

    Kontrollen af aendrede raekker ser kun det der bliver aendret. De kendte
    dobbeltkurser (fx afrr 2026-11-23) opstod, fordi en foreloebig raekke ALDRIG
    blev regnet om — der var ingen aendring at kontrollere. Den type kan kun ses
    ved at laese hele filen. Indtil de kendte tilfaelde er repareret, er fundene
    advarsler (SCAN_BLOKERER); exit-koden roeres ikke.

    Spot scannes med median-metoden pr. dansk doegn (ikke eksakt). Ældre aarsfiler
    end SCAN_AAR laeses ikke, medmindre alle_aar er sat.
    """
    import re
    meld = r.fail if SCAN_BLOKERER else r.advarsel
    tal = {"testet": 0, "flere_kurser": 0, "ikke_entydige": 0}
    pr_fil: dict[str, int] = {}
    for folder in sorted(KURSMETODE):
        d = repo / folder
        if not d.exists():
            continue
        metode = KURSMETODE[folder]
        serier: dict[str, dict[int, Path]] = {}
        for f in sorted(d.glob("*.csv")):
            mm = re.match(r"(.+)_(\d{4})$", f.stem)
            if mm and mm.group(1) in VEDLIGEHOLDTE.get(folder, set()):
                serier.setdefault(mm.group(1), {})[int(mm.group(2))] = f
        for key, aar in sorted(serier.items()):
            valgte = sorted(aar) if alle_aar else sorted(aar)[-SCAN_AAR:]
            for y in valgte:
                f = aar[y]
                navn = f"{folder}/{f.name}"
                x = pd.read_csv(f, dtype=str, keep_default_na=False)
                s = _stak(x, folder)
                if s.empty:
                    continue
                foer = tal["flere_kurser"]
                if metode == "median":
                    s = s.assign(Ef=pd.to_numeric(s.E, errors="coerce"),
                                 Df=pd.to_numeric(s.D, errors="coerce")).dropna(subset=["Ef", "Df"])
                    for dag, g in s.groupby("kd"):
                        tal["testet"] += 1
                        stor = g.Ef.abs() >= KURS_MIN_EUR
                        if not stor.any():
                            tal["ikke_entydige"] += 1
                            meld(f"{navn}: kursdato {dag}: ingen raekker med |EUR| >= "
                                 f"{KURS_MIN_EUR}; kurs kan ikke testes")
                            continue
                        k = float((g.Df[stor] / g.Ef[stor]).median())
                        rest = float((g.Df - g.Ef * k).abs().max())
                        if rest > KURS_RES_TOL:
                            tal["flere_kurser"] += 1
                            meld(f"{navn}: kursdato {dag}: "
                                 f"{_segmenter_median(g.t, g.Ef, g.Df)} "
                                 f"[median-metoden, restafvigelse {rest:.3g}]")
                else:
                    for G, g in s.groupby("grp"):
                        tal["testet"] += 1
                        sidste = max(g.kd)
                        hvor = f"kursdato {G}" + (f"..{sidste}" if sidste != G else "")
                        kn, info, emax = _kandidater(g, metode)
                        if kn is None:
                            tal["ikke_entydige"] += 1
                            meld(f"{navn}: {hvor}: {info}; kurs kan ikke testes")
                        elif not kn:
                            tal["flere_kurser"] += 1
                            meld(f"{navn}: {hvor}: {_segmenter(g, metode)}"
                                 + (f" [{info}]" if info else ""))
                        elif not any(_i_baand(k) for k in kn):
                            tal["flere_kurser"] += 1
                            meld(f"{navn}: {hvor}: kurs {_kurstekst(kn)} uden for "
                                 f"ERM II-baandet")
                        elif len(kn) > 1:
                            tal["ikke_entydige"] += 1
                            meld(f"{navn}: {hvor}: kurs ikke entydig: kandidater "
                                 f"{_kurstekst(kn)}, max |EUR| {emax:.2f}")
                pr_fil[navn] = tal["flere_kurser"] - foer
    tekst = (f"kursgrupper (hele filer): {tal['testet']} testet, "
             f"{tal['flere_kurser']} uden faelles kurs, {tal['ikke_entydige']} ikke entydige")
    (r.note if tal["flere_kurser"] or tal["ikke_entydige"] else r.ok)(tekst)
    tal["pr_fil"] = pr_fil
    return tal


# Spot-praecisionen kontrolleres IKKE. Sysapp gemte spot afrundet til to
# decimaler frem til et sted mellem 12. august og 6. september 2026 og har ikke
# backfillet, saa en kontrol af hele serien ville vaere permanent roed. Maalt
# paa Spor A marts-juni 2026 er forskellen mellem to og seks decimaler 1,11 DKK
# af 5,2 mio — 2e-7. Kontrollen blev derfor foerst gjort til en note, men saa
# kunne den ikke laengere blive roed, og selftesten afviste den med rette: en
# note er dokumentation, ikke bevogtning. Den er fjernet frem for at staa som
# en kontrol der ikke maaler noget.
#
# Skal den tilbage en dag, er den rigtige form ikke "findes der gamle maaneder
# uden praecision" men "mangler de seneste 30 doegn praecision" — dvs. opdag at
# kilden begynder at afrunde NYE data igen. Det er den fejl der betyder noget,
# og den kan blive roed.
CHECKS = [
    ("ingen slettede linjer", check_no_deletions),
    ("ingen uventede huller", check_gaps),
    ("ingen tomme raekker", check_tomme_raekker),
    ("aargraenser", check_aargraenser),
    ("mfrr_cap auction", check_mfrr_auction),
    ("dmi-akse", check_dmi_axis),
    ("kursgrupper", check_kursgrupper),
]


def selftest(repo: Path) -> int:
    """
    Fremkald hver kontrol som roed. En groen kontrol er ikke et bevis foer
    man har set den kunne blive roed.
    """
    import contextlib
    import io as _io
    import shutil
    import tempfile
    print("=== selftest: hver kontrol skal kunne fejle ===")
    alle_ok = True

    def _kopi(base: Path) -> Path:
        tmp = Path(tempfile.mkdtemp()) / "repo"
        shutil.copytree(base, tmp, ignore=shutil.ignore_patterns(".git"))
        return tmp

    def _koer(fn, sti: Path) -> set[str]:
        r = Result()
        with contextlib.redirect_stdout(_io.StringIO()):
            fn(sti, r)
        return set(r.fails)

    def drop_midt(x, tc):
        return x.drop(x.index[len(x) // 2])

    def drop_frisk(x, tc):
        # hul 20-30 raekker fra enden: inden for GRACE_DAYS, skal vaere en note
        return x.drop(x.index[-30:-20])

    def skift_tid(x, tc):
        x[tc] = (pd.to_datetime(x[tc]) + pd.Timedelta("1h")
                 ).dt.strftime("%Y-%m-%d %H:%M:%S")
        return x

    def tom_gammel(x, tc):
        for c in _vaerdikolonner(x):
            x.loc[x.index[len(x) // 2], c] = "0"
        return x

    def tom_frisk(x, tc):
        # samme sabotage paa den nyeste raekke: kildens foreloebige tilstand,
        # skal IKKE vaere en fejl
        for c in _vaerdikolonner(x):
            x.loc[x.index[-1], c] = "0"
        return x

    def klip_aarsstart(x, tc):
        return x.drop(x.index[:3])

    # (kontrol, fil, sabotage, skal tilfoeje en fejl)
    sabotager = [
        ("ingen uventede huller", "dmi/karup_2026.csv", drop_midt, True),
        ("ingen uventede huller", "dmi/karup_2026.csv", drop_frisk, False),
        ("ingen tomme raekker", "imbalance/DK1_2026.csv", tom_gammel, True),
        ("ingen tomme raekker", "imbalance/DK1_2026.csv", tom_frisk, False),
        ("aargraenser", "dmi/karup_2026.csv", klip_aarsstart, True),
        ("ingen uventede huller", "dmi/ringsted_2026.csv", drop_midt, True),
        ("aargraenser",           "dmi/ringsted_2026.csv", klip_aarsstart, True),
        ("mfrr_cap auction", "mfrr_cap/DK1_2026.csv", drop_midt, True),
        ("dmi-akse", "dmi/fyn_2026.csv", skift_tid, True),
    ]
    for navn, fil, sabotage, skal_fejle in sabotager:
        fn = dict(CHECKS)[navn]
        tmp = _kopi(repo)
        # Maal DELTA mod en ren kopi. Nogle kontroller er roede paa rigtige data
        # (et endnu ikke fyldt hul), og en test der bare spoerger "er der fejl?"
        # ville da bestaa uden at sabotagen gjorde noget som helst.
        foer = _koer(fn, tmp)
        sti = tmp / fil
        x = pd.read_csv(sti, dtype=str, keep_default_na=False)
        x = sabotage(x, tcol_for(fil.split("/")[0]))
        x.to_csv(sti, index=False)
        nye = _koer(fn, tmp) - foer
        godt = bool(nye) == skal_fejle
        forventet = "NY FEJL" if skal_fejle else "uaendret"
        print(f"  {navn:24s} {sabotage.__name__:14s} "
              f"{'ny fejl' if nye else 'uaendret':9s} "
              f"({'godt' if godt else 'FORKERT, forventet ' + forventet})")
        if not godt:
            for x_ in nye:
                print(f"      {x_}")
        alle_ok &= godt
        shutil.rmtree(tmp.parent, ignore_errors=True)
    alle_ok &= _selftest_deletions(repo)
    return 0 if alle_ok else 1


def _selftest_deletions(repo: Path) -> bool:
    """
    check_no_deletions laeser git, saa den testes i et lille git-repo med spot,
    DMI, aFRR, mFRR-kapacitet og imbalance for DK1.

    Grundlaget klippes, saa datafronten L er en ONSDAG (W). Saa findes der
    foreloebige kursgrupper i alle datasaet uanset hvilken ugedag selvtesten
    koeres: imbalance W og W-1 (UTC), de oevrige det danske doegn W+1 (kun de
    sidste timer af W) og W. Alt aeldre er endeligt.
    """
    import contextlib
    import io as _io
    import shutil
    import tempfile

    MAPPER = {"spot": "spot/DK1", "dmi": "dmi/fyn", "afrr": "afrr/DK1",
              "mfrr_cap": "mfrr_cap/DK1", "imbalance": "imbalance/DK1"}
    DAG = pd.Timedelta(days=1)

    # nyeste aarsfil med mindst 28 doegn — i januar er aarets fil for kort
    aar = None
    for f in sorted((repo / "spot").glob("DK1_*.csv"), reverse=True):
        tt = pd.to_datetime(pd.read_csv(f, usecols=["hour_utc"]).hour_utc, errors="coerce")
        if (tt.max() - tt.min()) >= pd.Timedelta(days=28):
            aar, slut = f.stem.rsplit("_", 1)[1], tt.max().normalize()
            break
    assert aar, "selftest: ingen spotfil med 28 doegn"
    W = slut - DAG                       # sidste hele doegn foer filens sidste
    while W.weekday() != 2:
        W -= DAG
    grund = {k: pd.read_csv(repo / f"{v}_{aar}.csv", dtype=str, keep_default_na=False)
             for k, v in MAPPER.items()}
    for k, x in grund.items():           # smaa filer: 45 doegn rigeligt til alle tilfaelde
        t = pd.to_datetime(x[tcol_for(k)])
        grund[k] = x[t >= W - 45 * DAG].reset_index(drop=True)

    def tid(x, k):
        return pd.to_datetime(x[tcol_for(k)])

    def klip(d, front):
        """Behold raekker til og med doegnet front[k] (UTC)."""
        for k in d:
            d[k] = d[k][tid(d[k], k) < front.get(k, W) + DAG].reset_index(drop=True)

    def maske(d, k, dato=None, gruppe=None):
        kd = _kalenderdato(tid(d[k], k), k)
        return (kd == dato) if dato is not None else (kd.map(_kursgruppe) == gruppe)

    def fmt(v: Decimal, nd: int) -> str:
        t = f"{v.quantize(Decimal(1).scaleb(-nd), rounding=ROUND_HALF_UP):f}".rstrip("0")
        return t + "0" if t.endswith(".") else t

    def kurs(d, k, m):
        kn, _, _ = _kandidater(_stak(d[k][m], k), KURSMETODE[k])
        assert kn and len(kn) == 1, f"selftest: {k} har ikke een kurs i de valgte raekker"
        return kn[0]

    def saet_kurs(d, k, m, ny):
        """Regn alle DKK-kolonner om med kursen `ny` i raekkerne m. Returnerer antal aendrede."""
        x, n = d[k], 0
        nd = 2 if KURSMETODE[k] == "interval" else 6
        for c in x.columns:
            e = _eur_col(c, x.columns) if _is_dkk(c) else None
            if e is None:
                continue
            for i in x.index[m & (x[c] != "") & (x[e] != "")]:
                v = fmt(Decimal(x.at[i, e]) * ny, nd)
                n += v != x.at[i, c]
                x.at[i, c] = v
        return n

    def flyt_kurs(d, k, m, delta="0.0004"):
        n = saet_kurs(d, k, m, kurs(d, k, m) + Decimal(delta))
        assert n, f"selftest: {k} kursskift aendrede ingen raekker"

    def spot_rk(d, dato, n=8):
        sp = d["spot"]
        m = maske(d, "spot", dato=dato)
        eur = pd.to_numeric(sp.spot_price_eur, errors="coerce").abs()
        i = eur[m].sort_values(ascending=False).index[:n]
        assert len(i) >= 4 and eur[i].min() >= 5, "selftest: for faa spotraekker med |EUR| >= 5"
        return i, pd.to_numeric(sp.loc[i, "spot_price_eur"]), pd.to_numeric(sp.loc[i, "spot_price_dkk"])

    def spot_kurs(d, dato, delta, fortegn=None):
        i, eur, dkk = spot_rk(d, dato)
        f = 1 if fortegn is None else pd.Series(fortegn(len(i)), index=i)
        d["spot"].loc[i, "spot_price_dkk"] = (eur * (dkk / eur + delta * f)).map(lambda v: f"{v:.6f}")

    w, w1 = W.date(), (W + DAG).date()
    man, soen = (W - 2 * DAG).date(), (W - 3 * DAG).date()

    # --- groenne tilfaelde -------------------------------------------------
    def genhentning(d):
        # genstempling af tre doegn + den ugentlige omregning af det foreloebige
        # danske doegn i spot og aFRR (formen fra 2026-09-14)
        sp = d["spot"]
        sp.loc[sp.index[-288:], "updated_at"] = "2026-09-10 14:05:02"
        spot_kurs(d, w1, 0.0004)
        flyt_kurs(d, "afrr", maske(d, "afrr", dato=w1))

    def rev_spot(d):
        spot_kurs(d, w, 0.002)

    def rev_mfrr_cap(d):
        flyt_kurs(d, "mfrr_cap", maske(d, "mfrr_cap", dato=w1))

    def rev_imbalance(d):
        flyt_kurs(d, "imbalance", maske(d, "imbalance", dato=w))

    def halv_oere(d):
        # en praecis halv oere rundet den anden vej: kursen er den samme
        x = d["imbalance"]
        for G in sorted(set(_kalenderdato(tid(x, "imbalance"), "imbalance").map(_kursgruppe)), reverse=True):
            if G < (W - 12 * DAG).date():
                break                     # skal ligge inde i tilbageblikket
            m = maske(d, "imbalance", gruppe=G)
            kn, _, _ = _kandidater(_stak(x[m], "imbalance"), "interval")
            if not kn or len(kn) != 1:
                continue
            for i in x.index[m]:
                e, v = x.at[i, "ImbalancePriceEUR"], x.at[i, "ImbalancePriceDKK"]
                if e == "" or v == "":
                    continue
                p = Decimal(e) * kn[0]
                if abs(Decimal(v) - p) == HALV_ENHED:
                    x.at[i, "ImbalancePriceDKK"] = fmt(2 * p - Decimal(v), 2)
                    return
        raise AssertionError("selftest: ingen praecis halv oere i de seneste 12 doegn")

    def smaa_eur_foer(d):
        # imbalance-doegnet W med |EUR| <= 1: nabokurser kan ikke skelnes
        x, m = d["imbalance"], maske(d, "imbalance", dato=w)
        for c in x.columns:
            e = _eur_col(c, x.columns) if _is_dkk(c) else None
            if e is not None:
                x.loc[m, e], x.loc[m, c] = "1.0", "7.47"
        i = x.index[m][0]
        x.at[i, "ImbalancePriceEUR"], x.at[i, "ImbalancePriceDKK"] = "0.5", "3.74"

    def smaa_eur(d):
        x = d["imbalance"]
        x.at[x.index[maske(d, "imbalance", dato=w)][0], "ImbalancePriceDKK"] = "3.73"

    # --- roede tilfaelde ---------------------------------------------------
    def kurs_uensartet(d):
        spot_kurs(d, w, 0.002, lambda n: [1, -1] * (n // 2) + [1] * (n % 2))

    def kursspring(d):
        i, eur, dkk = spot_rk(d, w)
        d["spot"].loc[i, "spot_price_dkk"] = (dkk * 1.002).map(lambda v: f"{v:.6f}")

    def spot_endelig(d):
        spot_kurs(d, man, 0.002)

    def tabt_raekke(d):
        d["spot"].drop(d["spot"].index[-50], inplace=True)

    def dkk_over_tol(d):
        sp = d["spot"]
        i = sp.index[-10:]
        sp.loc[i, "spot_price_dkk"] = (pd.to_numeric(sp.loc[i, "spot_price_dkk"]) + 5.0).map(lambda v: f"{v:.6f}")

    def eur_aendret(d):
        sp = d["spot"]
        i = sp.index[-10:]
        sp.loc[i, "spot_price_eur"] = (pd.to_numeric(sp.loc[i, "spot_price_eur"]) + 0.01).map(lambda v: f"{v:.6f}")

    def gammel_raekke(d):
        d["spot"].loc[d["spot"].index[-96 * 30], "updated_at"] = "2026-09-10 14:05:02"

    def talformat(d):
        af = d["afrr"]
        j = af.index[-5:]
        af.loc[j, "UpDemandMW"] = af.loc[j, "UpDemandMW"].str.replace(r"\.0$", "", regex=True)

    def maengde(d):
        d["afrr"].loc[d["afrr"].index[-5:], "UpProcuredMW"] = "1.0"

    def byttet_om(d):
        sp = d["spot"]
        p, q = sp.index[-3], sp.index[-2]
        rp, rq = sp.loc[p].copy(), sp.loc[q].copy()
        sp.loc[p], sp.loc[q] = rq, rp

    def imb_eur_aendret(d):
        # EUR og DKK aendret sammen med samme kurs: en datarevision, ikke en kursrevision
        x, m = d["imbalance"], maske(d, "imbalance", dato=w)
        k = kurs(d, "imbalance", m)
        i = x.index[m & (x.ImbalancePriceEUR != "")][0]
        ny = Decimal(x.at[i, "ImbalancePriceEUR"]) + 25
        x.at[i, "ImbalancePriceEUR"], x.at[i, "ImbalancePriceDKK"] = fmt(ny, 2), fmt(ny * k, 2)

    def imb_to_nye(d):
        x, m = d["imbalance"], maske(d, "imbalance", dato=w)
        k, foer = kurs(d, "imbalance", m), tid(x, "imbalance").dt.hour < 12
        assert saet_kurs(d, "imbalance", m & foer, k + Decimal("0.0004"))
        assert saet_kurs(d, "imbalance", m & ~foer, k + Decimal("0.0008"))

    def imb_ikke_dkk(d):
        x = d["imbalance"]
        x.at[x.index[maske(d, "imbalance", dato=w)][0], "SatisfiedDemand"] = "12345.0"

    def cap_uden_for_baand(d):
        m = maske(d, "mfrr_cap", dato=w1)
        assert saet_kurs(d, "mfrr_cap", m, Decimal("7.7000"))

    def imb_enkelt_raekke(d):
        x, m = d["imbalance"], maske(d, "imbalance", dato=w)
        i = x.index[m & (x.ImbalancePriceDKK != "")][0]
        x.at[i, "ImbalancePriceDKK"] = fmt(Decimal(x.at[i, "ImbalancePriceDKK"]) + Decimal("0.5"), 2)

    def imb_soendag(d):
        # soendag faar en anden kurs end fredag: to kurser i samme kursgruppe
        flyt_kurs(d, "imbalance", maske(d, "imbalance", dato=soen))

    def imb_endelig(d):
        flyt_kurs(d, "imbalance", maske(d, "imbalance", dato=man))

    def cap_endelig(d):
        flyt_kurs(d, "mfrr_cap", maske(d, "mfrr_cap", dato=man))

    def cap_lille_del(d):
        # formen fra 2026-11-22 i mfrr_cap: |Δ| under 0,1, en del af et endeligt doegn
        x, m = d["mfrr_cap"], maske(d, "mfrr_cap", dato=soen)
        sent = tid(x, "mfrr_cap").dt.hour.between(4, 22)
        k = kurs(d, "mfrr_cap", m)
        assert saet_kurs(d, "mfrr_cap", m & sent, k + Decimal("0.0004"))

    def cap_tredje_nyeste(d):
        # W-1 opfylder G >= L-1, men er ikke blandt filens to nyeste kursgrupper
        flyt_kurs(d, "mfrr_cap", maske(d, "mfrr_cap", dato=(W - DAG).date()))

    foraeldet = {"spot": W - 3 * DAG, "dmi": W - 3 * DAG}

    # (navn, sabotage, skal fejle, tekst der skal staa i fejl/note, klargoering, front)
    tilfaelde = [
        ("genhentning med ugentlig omregning (groen)", genhentning, False, "kurs ", None, {}),
        ("kursrevision spot, foreloebig (groen)", rev_spot, False, "kurs ", None, {}),
        ("kursrevision mfrr_cap, hel foreloebig kursdato (groen)", rev_mfrr_cap, False, "kurs ", None, {}),
        ("kursrevision imbalance, hel foreloebig kursdato (groen)", rev_imbalance, False, "kurs ", None, {}),
        ("halv oere rundet den anden vej (groen)", halv_oere, False, None, None, {}),
        ("imbalance |EUR| <= 1: kurs ikke entydig (groen, med note)", smaa_eur, False,
         "kurs ikke entydig", smaa_eur_foer, {}),
        ("kurs ikke ensartet i doegnet (spot)", kurs_uensartet, True, "ikke kursrevision", None, {}),
        ("kursspring > 0,1 % (spot)", kursspring, True, "kursspring", None, {}),
        ("spot: revision af endelig kursdato", spot_endelig, True, "endelig", None, {}),
        ("tabt raekke", tabt_raekke, True, "tabte raekker", None, {}),
        ("DKK over tolerance", dkk_over_tol, True, None, None, {}),
        ("EUR aendret (spot)", eur_aendret, True, "spot_price_eur", None, {}),
        ("aendring foer tilbageblik", gammel_raekke, True, "tilbageblikket", None, {}),
        ("talformat aendret", talformat, True, "UpDemandMW", None, {}),
        ("maengde aendret", maengde, True, "UpProcuredMW", None, {}),
        ("raekker byttet om", byttet_om, True, None, None, {}),
        ("K1.5-1 EUR aendret (imbalance)", imb_eur_aendret, True, "ImbalancePriceEUR", None, {}),
        ("K1.5-2 to nye kurser i samme kursgruppe", imb_to_nye, True, "2 kurser", None, {}),
        ("K1.5-3 ikke-DKK-kolonne aendret", imb_ikke_dkk, True, "SatisfiedDemand", None, {}),
        ("K1.5-4 kurs uden for baandet", cap_uden_for_baand, True, "ERM II", None, {}),
        ("K1.5-5 een raekke |Δ| > 0,1 uden kursforklaring", imb_enkelt_raekke, True, "kurs", None, {}),
        ("K1.5-6 soendag med anden kurs end fredag", imb_soendag, True, "2 kurser", None, {}),
        ("K1.5-7 revision af endelig kursdato (imbalance)", imb_endelig, True, "endelig", None, {}),
        ("K1.5-7 revision af endelig kursdato (mfrr_cap)", cap_endelig, True, "endelig", None, {}),
        ("K1.5-8 lille revision af del af endeligt doegn (mfrr_cap)", cap_lille_del, True, "2 kurser", None, {}),
        ("T1 tredje nyeste kursgruppe er ikke foreloebig", cap_tredje_nyeste, True, "endelig", None, {}),
        ("T1 foraeldet datafront: revision af nyeste kursdato", rev_mfrr_cap, True,
         "datafront foraeldet", None, foraeldet),
    ]
    ok = True
    g = ["git", "-c", "user.name=selftest", "-c", "user.email=s@t"]
    for navn, fn, skal_fejle, tekst, foer, front in tilfaelde:
        base = Path(tempfile.mkdtemp())
        try:
            d = {k: x.copy() for k, x in grund.items()}
            klip(d, front)
            if foer:
                foer(d)
            for k, x in d.items():
                (base / MAPPER[k]).parent.mkdir(parents=True, exist_ok=True)
                x.to_csv(base / f"{MAPPER[k]}_{aar}.csv", index=False)
            subprocess.run(g + ["init", "-q"], cwd=base, check=True)
            subprocess.run(g + ["add", "."], cwd=base, check=True)
            subprocess.run(g + ["commit", "-q", "-m", "base"], cwd=base, check=True)
            fn(d)
            for k, x in d.items():
                x.to_csv(base / f"{MAPPER[k]}_{aar}.csv", index=False)
            r = Result()
            with contextlib.redirect_stdout(_io.StringIO()):
                check_no_deletions(base, r)
        finally:
            shutil.rmtree(base, ignore_errors=True)
        roed = bool(r.fails)
        linjer = r.fails if roed else r.notes
        fundet = tekst is None or any(tekst in x for x in linjer)
        godt = roed == skal_fejle and fundet
        forventet = "ROED" if skal_fejle else "GROEN"
        hvorfor = ("godt" if godt else
                   f"FORKERT, forventet {forventet}" if roed != skal_fejle else
                   f"FORKERT, mangler teksten {tekst!r}")
        print(f"  {'ingen slettede linjer':24s} {navn}: {'ROED' if roed else 'GROEN'} ({hvorfor})")
        if not godt or roed:
            for x in r.fails:
                print(f"      {x}")
        if not godt and not roed:
            for x in r.notes:
                print(f"      note: {x}")
        ok &= godt

    # Helfilsscanningen: en advarsel der ikke kan fremkaldes, bevogter ingenting.
    base = Path(tempfile.mkdtemp())
    try:
        d = {k: x.copy() for k, x in grund.items()}
        klip(d, {})

        def scan() -> tuple[set[str], int]:
            for k, x in d.items():
                (base / MAPPER[k]).parent.mkdir(parents=True, exist_ok=True)
                x.to_csv(base / f"{MAPPER[k]}_{aar}.csv", index=False)
            r = Result()
            with contextlib.redirect_stdout(_io.StringIO()):
                check_kursgrupper(base, r)
            return set(r.advarsler), len(r.fails)

        foer_adv, _ = scan()
        cap_lille_del(d)
        imb_soendag(d)
        spot_kurs(d, man, 0.002, lambda n: [1] * (n // 2) + [0] * (n - n // 2))
        efter_adv, n_fejl = scan()
    finally:
        shutil.rmtree(base, ignore_errors=True)
    nye = efter_adv - foer_adv
    ramt = {k for k in ("mfrr_cap/", "imbalance/", "spot/") if any(x.startswith(k) for x in nye)}
    godt = len(ramt) == 3 and (n_fejl == 0) == (not SCAN_BLOKERER)
    print(f"  {'kursgrupper':24s} to kurser i tre datasaet: {len(nye)} nye advarsler, "
          f"{n_fejl} fejl ({'godt' if godt else 'FORKERT, forventet advarsel i mfrr_cap, imbalance og spot uden fejl'})")
    if not godt:
        for x in sorted(nye):
            print(f"      {x}")
    return ok and godt


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--repo", default=".")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--rebuild", action="store_true",
                    help="Bevidst genhentning: slettede linjer er forventede "
                         "og kontrolleres ikke. De oevrige kontroller koerer.")
    a = ap.parse_args()
    repo = Path(a.repo).resolve()

    if a.selftest:
        return selftest(repo)

    print(f"=== verify_update: {repo} ===")
    r = Result()
    for navn, fn in CHECKS:
        if a.rebuild and fn is check_no_deletions:
            r.note("--rebuild: slettede linjer kontrolleres ikke")
            continue
        fn(repo, r)
    print()
    adv = f" ({len(r.advarsler)} advarsler)" if r.advarsler else ""
    if r.fails:
        print(f"{len(r.fails)} fejl — COMMIT IKKE. Et menneske skal se paa det.{adv}")
        return 1
    print(f"Alle kontroller bestaaet — commit forsvarligt.{adv}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

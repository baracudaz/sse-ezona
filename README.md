# Integrácia SSE eZóna pre Home Assistant

*English: a Home Assistant integration for SSE eZóna (ezona.sse.sk), the customer portal of Stredoslovenská energetika, providing tariff prices and billing data. User documentation is in Slovak; developer documentation is in English in [DEVELOPMENT.md](DEVELOPMENT.md).*

> **Vo vývoji**

Integrácia pre zákaznícky portál Stredoslovenskej energetiky [SSE eZóna](https://ezona.sse.sk). Je určená pre zákazníkov SSE odoberajúcich elektrinu v ktorejkoľvek distribučnej oblasti (SSD, ZSD alebo VSD).

## Funkcie

Každé vybrané odberné miesto elektriny je v Home Assistante samostatné zariadenie s týmito snímačmi:

- **Koncová cena VT a NT** (EUR/kWh vrátane DPH), pri jednotarifnej sadzbe **Koncová cena JT**. Atribút `valid_from` hovorí, odkedy cena platí; kým integrácia nezaznamená prvú zmenu ceny, je prázdny.
- **Mesačná platba**: pevná mesačná platba za odberné miesto vrátane DPH
- **Na úhradu**: aktuálna dlžná suma
- **Výška zálohy**: atribút `frequency` hovorí, ako často sa platí
- **Sadzba** (napr. `DD5`)
- **Posledná faktúra**: celková suma s DPH, nedoplatok/preplatok (preplatok je záporný) a dátum splatnosti
- **Fakturovaná spotreba VT a NT** (kWh), pri jednotarifnej sadzbe **Fakturovaná spotreba JT**: spotreba za posledné zúčtovacie obdobie; atribúty `period_from` a `period_to` udávajú obdobie. Slúži na porovnanie s odpočtami elektromera, napríklad zo [SSD IMS](https://github.com/baracudaz/ssd-ims). Nejde o meranie, preto sa nezobrazuje v paneli **Energie**.

Údaje sa načítavajú raz denne. Ak je zapnutý import spotreby a údaje za včerajšok v eZóne ešte nie sú, integrácia ich skúsi načítať znova každé 3 hodiny, aj po polnoci, keď začne chýbať nový deň, spolu najviac štyrikrát za deň.

Po reštarte Home Assistantu sa použijú naposledy načítané údaje, takže integrácia nespomaľuje štart a do eZóny sa zbytočne neprihlasuje. Ak sú staršie ako 24 hodín, nové sa načítajú krátko po štarte. Ak chcete údaje načítať hneď, zvoľte v ponuke pri vašom účte **Znova načítať**.

### Import spotreby (voliteľný)

Ak eZóna pri odbernom mieste poskytuje 15-minútové profilové údaje (v eZóne **Spotreba** → **Profilové merania**), integrácia ich môže importovať do hodinových štatistík pre panel **Energie**. Import je predvolene vypnutý.

![Hodinová spotreba a náklady v paneli Energie](artifacts/screenshots/energy-day.png)

- Zapína sa pre každé odberné miesto zvlášť po kliknutí na **Konfigurovať** pri vašom účte, v kroku **Import spotreby**. Krok sa zobrazí len vtedy, keď eZóna profilové údaje aspoň pri jednom vybranom odbernom mieste poskytuje.
- Štatistika sa volá `sse_ezona:<eic>_consumption` (EIC malými písmenami). V paneli Energie ju pridáte v časti **Nastavenia** → **Energie** → **Elektrická sieť** → **Pridať sieťové pripojenie** ako **Energia dovážaná zo siete**. Pri **Typ merania výkonu** nechajte **Žiadny snímač výkonu**.
- Náklady sú v štatistike `sse_ezona:<eic>_cost` (EUR). V tom istom dialógu zvoľte pri **Sledovanie nákladov** možnosť **Použiť entitu sledujúcu celkové náklady** a vyberte ju. Možnosti s aktuálnou alebo fixnou cenou Home Assistant pri importovanej štatistike neponúka.
- Každá hodina sa oceňuje koncovou cenou platnou v tej hodine (z histórie snímačov **Koncová cena**). eZóna nevie, kedy platí vysoká tarifa, preto pri dvojtarifnej sadzbe:
  - ak v kroku **Časy vysokej tarify** zadáte časy VT (napr. `00:00-02:00, 10:00-11:00, 15:00-16:00`), hodiny v nich sa ocenia cenou VT a ostatné cenou NT. Časy vám poskytne distribútor;
  - ak časy nezadáte, integrácia použije štandardné časy distribučnej sadzby, ak ich pozná. Sadzbu a typ merania zistí z eZóny. Zatiaľ pozná len sadzbu D5 v oblasti SSD pri inteligentnom meracom systéme (IMS), ktorý neriadi HDO: VT 00:00–02:00, 10:00–11:00 a 15:00–16:00 každý deň (podľa SSD). Tieto časy sú v kroku predvyplnené;
  - inak sa každá hodina ocení zmiešanou cenou podľa pomeru VT/NT vo fakturovanej spotrebe zúčtovacieho obdobia, do ktorého patrí (rovnako ako v SSD IMS). Súčet za obdobie potom zodpovedá, hodinové náklady sú len približné.
- Údaje prichádzajú s oneskorením jeden deň alebo viac. Kým údaje za včerajšok chýbajú, integrácia sa ich pokúsi načítať každé 3 hodiny od polnoci aj po dennom načítaní, spolu najviac štyrikrát za deň. Najprv prídu predbežné údaje (OKTE). Keď eZóna poskytne konečné údaje, integrácia nimi predbežné nahradí a hodinové hodnoty prepíše.
- Pri prvom zapnutí sa načíta až rok dozadu, ak eZóna také staré údaje má.
- **Ak spotrebu toho istého odberného miesta už importujete od distribútora**, napríklad cez [SSD IMS](https://github.com/baracudaz/ssd-ims), import nezapínajte — v paneli Energie by sa spotreba započítala dvakrát. Import je určený najmä pre odberné miesta mimo oblasti SSD.

<img src="artifacts/screenshots/options-import.png" alt="Krok Import spotreby" width="450"> <img src="artifacts/screenshots/options-vt-hours.png" alt="Krok Časy vysokej tarify" width="450">

<img src="artifacts/screenshots/energy-grid.png" alt="Sieťové pripojenie so štatistikou spotreby a nákladov" width="400">

### Ako sa počíta koncová cena

eZóna priamo neuvádza aktuálnu koncovú cenu. Integrácia ju skladá z dvoch častí:

- **zmluvná cena silovej elektriny** z detailu odberného miesta — je vždy aktuálna,
- **regulovaná časť** (distribúcia, straty, systémové poplatky, odvod do Národného jadrového fondu) z koncových cien na poslednej vyúčtovacej faktúre.

Zmena ceny silovej elektriny sa tak prejaví nasledujúci deň; zmena regulovanej časti až s ďalšou faktúrou.

### Adresná energopomoc

Ceny v eZóne nezahŕňajú adresnú energopomoc. Ak na ňu odberné miesto má nárok, integrácia ju od ceny silovej elektriny odpočíta, takže koncová cena zodpovedá skutočne fakturovanej cene. V roku 2026 je energopomoc 31,24 €/MWh bez DPH pre všetky sadzby (zákon č. 260/2025 Z. z.).

- Nárok sa predvolene preberá z údaja „Nárok na adresnú energopomoc“ v eZóne. Po kliknutí na **Konfigurovať** pri vašom účte ho môžete pre každé odberné miesto nastaviť ručne (*Automaticky*, *Uplatniť*, *Neuplatniť*).
- Výšku energopomoci eZóna neuvádza, integrácia ju má zabudovanú pre každý rok. Ak sa zmení skôr, ako vyjde nová verzia integrácie, zadajte ju v časti **Rozšírené** toho istého dialógu.
- Pre rok, ktorého výšku integrácia nepozná, sa energopomoc neodpočíta a v logu sa objaví upozornenie.
- Atribúty cenových snímačov ukazujú, čo sa odpočítalo: `energy_aid` (€/MWh bez DPH), `price_without_aid` (cena bez energopomoci), `energy_aid_eligible` (nárok podľa eZóny) a `energy_aid_classified_on` (dátum zaradenia).

Ceny môžu slúžiť na výpočet nákladov v [integrácii SSD IMS](https://github.com/baracudaz/ssd-ims) (pozri baracudaz/ssd-ims#33) alebo kdekoľvek inde v Home Assistante.

## Obmedzenia

- Podporované sú len účty s prihlásením používateľským menom (e-mailom) a heslom. Prihlásenie cez Google, Facebook alebo Apple a účty s jednorazovým kódom (SMS/QR) podporované nie sú.
- Portál povoľuje na jeden účet len jedno prihlásenie naraz, takže prihlásenie z Home Assistantu vás môže odhlásiť z eZóny v prehliadači.

## Prečo táto integrácia

Pre SSE už existujú dve komunitné integrácie (pozri [Podobné projekty](#podobné-projekty)). Obe sa sústreďujú na spotrebu z eZóny. Táto integrácia dopĺňa to, čo vie len dodávateľ:

- **Koncová cena, nie len cena silovej elektriny**: koncová cena VT/NT (alebo JT) vrátane distribúcie, regulovaných poplatkov a DPH, po odpočítaní adresnej energopomoci, ak na ňu máte nárok.
- **Ceny ako zdroj pre výpočet nákladov**: cenové senzory sú určené na výpočet hodinových nákladov v [integrácii SSD IMS](https://github.com/baracudaz/ssd-ims) alebo kdekoľvek inde v Home Assistante; Home Assistant si uchováva ich históriu, takže zmena ceny platí od hodiny, keď nastala.
- **Všetky odberné miesta účtu** v jednom nastavení.
- **Spotrebu neduplikuje**: priebeh spotreby predvolene pochádza od distribútora (pre oblasť SSD integrácia SSD IMS). Funguje teda aj vtedy, keď eZóna profilové údaje nesprístupňuje. Kde ich eZóna poskytuje, môžete [import spotreby](#import-spotreby-voliteľný) zapnúť pre jednotlivé odberné miesta.
- **Plánované rozšírenia**: [samoodpočty z údajov SSD IMS](https://github.com/baracudaz/sse-ezona/issues/14), [odhad vyúčtovania](https://github.com/baracudaz/sse-ezona/issues/15), [kontrola faktúr](https://github.com/baracudaz/sse-ezona/issues/16) a [plánované odstávky](https://github.com/baracudaz/sse-ezona/issues/17).

## Podobné projekty

| Projekt | Čo poskytuje |
|---------|--------------|
| [stullko/hacs-sse-energy](https://github.com/stullko/hacs-sse-energy) (`sse_energy`) | Spotreba VT/NT a náklady z 15-minútového profilu eZóny pre panel Energie, ceny VT/NT (zmluvná cena silovej elektriny × DPH, distribúcia odhadnutá z ročných nákladov), saldo, zálohy, posledné vyúčtovanie a údaje zo zmluvy. Jedno odberné miesto na jedno nastavenie. |
| [Isiala/ha-sse-ezona](https://github.com/Isiala/ha-sse-ezona) (`sse_ezona`) | Hodinové štatistiky spotreby z exportu 15-minútového profilu eZóny pre panel Energie. Bez cien a fakturačných údajov. Jedno odberné miesto na jedno nastavenie. |

Majte na pamäti:

- **Spotreba v oboch projektoch aj v tejto integrácii závisí od profilových údajov v eZóne**, ktoré SSE nesprístupňuje pre všetky odberné miesta. Ak v eZóne v časti **Spotreba** nemáte k odbernému miestu profilové (15-minútové) údaje, spotrebu z eZóny nezískate — použite údaje od distribútora.
- Táto integrácia a Isiala/ha-sse-ezona používajú rovnakú doménu `sse_ezona`, preto ich nemožno mať nainštalované súčasne. Obe nazývajú štatistiku spotreby `sse_ezona:<eic>_consumption`; po prechode z Isiala/ha-sse-ezona by mal import spotreby nadviazať na existujúcu štatistiku.

## Inštalácia

Integrácia vyžaduje Home Assistant 2026.11 alebo novší.

### Spôsob 1: Marketplace (odporúčané)

Od verzie 2026.11 je HACS súčasťou Home Assistantu ako **Marketplace**. Integrácia je v jeho predvolenom katalógu:

1. Otvorte **Nastavenia** → **Marketplace** (pri prvom otvorení potvrďte upozornenie)
2. Vyhľadajte „SSE eZóna“ a otvorte integráciu „Stredoslovenská energetika (SSE eZóna)“
3. Zvoľte **Inštalovať**, skontrolujte verziu a znova zvoľte **Inštalovať**
4. Hneď sa otvorí nastavenie integrácie; ak Home Assistant potrebuje najprv reštart, ponúkne ho v časti **Opravy**

Ak integráciu v katalógu nenájdete, zvoľte **Pridať z odkazu** a zadajte `https://github.com/baracudaz/sse-ezona` (vyžaduje pripojenie k GitHubu).

Ak ste integráciu nainštalovali cez HACS pred verziou 2026.11, nemusíte nič robiť: Marketplace prevezme správu od HACS a aktualizácie nájdete v časti **Nastavenia** → **Aktualizácie**.

### Spôsob 2: Ručná inštalácia

1. Stiahnite tento repozitár
2. Skopírujte priečinok `custom_components/sse_ezona` do priečinka `config/custom_components/` vo vašom Home Assistante
3. Reštartujte Home Assistant
4. Pridajte integráciu (pozri [Nastavenie](#nastavenie))

## Nastavenie

1. Otvorte **Nastavenia** → **Zariadenia a služby**
2. Zvoľte **Pridať integráciu**
3. Vyhľadajte „Stredoslovenská energetika (SSE eZóna)“
4. Zadajte používateľské meno (e-mail) a heslo k účtu SSE eZóna
5. Vyberte odberné miesta, ktoré chcete pridať (ak má účet len jedno, tento krok sa preskočí)

Výber odberných miest, nárok na energopomoc a import spotreby môžete neskôr zmeniť tlačidlom **Konfigurovať** pri položke vášho účtu v integrácii.

Ak eZóna neskôr heslo odmietne (napríklad po jeho zmene), Home Assistant vás vyzve na opätovné prihlásenie.

## Riešenie problémov

### Podrobné protokolovanie

Pri riešení problémov zapnite podrobné protokolovanie:

```yaml
# configuration.yaml
logger:
  default: info
  logs:
    custom_components.sse_ezona: debug
```

## Autori

Spravuje [baracudaz](https://github.com/baracudaz).

## Licencia

Projekt je licencovaný pod AGPLv3 — podrobnosti v súbore [LICENSE](LICENSE).

## Prispievanie

Vývoj, testy a postup pri prispievaní sú popísané (v angličtine) v [DEVELOPMENT.md](DEVELOPMENT.md).

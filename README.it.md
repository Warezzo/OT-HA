<img src="custom_components/otgateway_thermostat/brand/icon.png" alt="" width="96" align="right">

# OTGateway Smart Thermostat

*[Read in English](README.md)*

Termostato ambiente per **Home Assistant** che impara da solo e compensa con la temperatura esterna. Pilota una caldaia OpenTherm tramite **[OTGateway](https://github.com/Laxilef/OTGateway)** (firmware Laxilef) via MQTT.

OTGateway resta il trasporto OpenTherm. Tutto il resto gira in Home Assistant e si configura da interfaccia, senza YAML:

- una curva climatica che impara la casa;
- una mandata che segue la temperatura della stanza;
- cicli lunghi e regolari quando la casa chiede meno della potenza minima della caldaia;
- fasce orarie con partenza ottimizzata;
- presenza, con preriscaldamento per l'arrivo.

Ogni funzione ha il suo interruttore e tutti i valori sono modificabili.

> **Stato:** la versione attuale è nel [changelog](CHANGELOG.md). In uso su una Riello Residence HM 25 KIS. Simulata e coperta da test (vedi [Sviluppo](#sviluppo)). Sono benvenuti riscontri da altre caldaie.

## Funzioni

**Controllo della caldaia**

| Funzione | Cosa fa | Disattivabile |
|---|---|---|
| Curva climatica | Curva fisica per radiatori `mandata = target + offset + pendenza·(target − esterna)^(1/n)`, con n = 1,3 per i radiatori e 1,1 per il pavimento | — |
| Autotaratura della curva | Sposta la correzione di lungo periodo su pendenza e offset quando la stanza è stabile, oppure da finestre di 2 ore quando la stanza oscilla attorno al target, così la curva impara la casa durante la stagione | ✓ |
| Mandata dinamica predittiva | Calcola l'andamento della stanza (°C/h) e la temperatura prevista. La mandata scende in anticipo se la stanza sta già salendo e sale in anticipo se scende | orizzonte configurabile |
| Riscaldamento rapido | Fino a +20 °C sulla curva quando la stanza è lontana dal target; vicino al target la spinta cala gradualmente in circa due ore (si azzera subito al target), così la caldaia non si spegne e riaccende mentre i muri sono ancora freddi | spinta = 0 |
| Protezione dalla sovratemperatura | Ferma il riscaldamento a target + 0,4 °C, oppure quando si prevede di arrivarci | — |
| Cicli a basso carico | Sotto la mandata minima della caldaia fa cicli lunghi a tempo, con il duty calcolato dalla legge di emissione dei radiatori, invece di lasciare che la caldaia si accenda e spenga da sola | ✓ |
| Bassa potenza adattiva | Impara dalla fiamma. Se la caldaia continua a spegnersi da sola mentre modula (potenza minima sopra il carico), passa ai cicli di bassa potenza con una sola accensione per ciclo, avviata quando la stanza lo chiede. La mandata dei cicli segue la durata dei cicli e il picco della stanza | — |
| Tempi minimi di accensione e pausa | Configurabili. Ogni fase parte quando la caldaia commuta davvero | ✓ (valori) |
| Scritture limitate sulla flash | Setpoint intero e filtrato contro il rumore del sensore; cambia al massimo ogni 5 minuti (subito solo dopo un cambio di target) e i duplicati non vengono inviati | — |

**Pianificazione**

| Funzione | Cosa fa | Disattivabile |
|---|---|---|
| Fasce orarie | Comfort dentro le fasce di un helper **Pianificazione** di Home Assistant, eco fuori | ✓ |
| Preriscaldamento (partenza ottimizzata) | Accende prima della fascia comfort, così la stanza è calda all'orario. L'anticipo si basa sulla velocità di riscaldamento reale della casa, appresa per fasce di temperatura esterna, e su quanto più a lungo dura un recupero da un'attenuazione profonda rispetto a una leggera | ✓ |
| Modifica temporanea | In modalità auto una temperatura o un preset scelti a mano valgono fino al prossimo cambio di fascia, oppure per un numero di ore impostabile | ✓ |
| Presenza | Temperatura "fuori casa" quando non c'è nessuno da un certo tempo. Opzionale anche in modalità manuale | ✓ |
| Riscaldamento per l'arrivo (geofencing) | Riaccende quando qualcuno **sta tornando** e il tempo di arrivo stimato è inferiore al tempo che serve alla casa per scaldarsi. Chi è fermo o si muove lentamente vicino a casa non lo attiva | ✓ |

**Monitoraggio**

Sensori di motivo del target, target effettivo, mandata richiesta e inviata, andamento e temperatura prevista della stanza, duty cycle, potenza stimata in kW, accensioni nell'ultima ora, ΔT mandata-ritorno e parametri appresi. C'è anche un file di diagnostica scaricabile, senza persone, presenza e credenziali (rileggilo comunque prima di allegarlo a una segnalazione pubblica). Quando Home Assistant si arresta in modo ordinato, la scheda resta accesa sul valore della curva.

Il funzionamento interno è descritto in [docs/architecture.md](docs/architecture.md) (in inglese).

## Requisiti

- Home Assistant **2025.3** o successivo, con l'integrazione **MQTT** configurata.
- **OTGateway** (firmware Laxilef) con MQTT attivo sullo stesso broker.
- Un sensore della temperatura ambiente e una temperatura esterna (sensore oppure entità `weather.*`).
- Facoltativi: un helper **Pianificazione** ed entità `person.*`. Per l'arrivo servono le coordinate GPS, ad esempio dall'app Companion.

## Installazione

- **HACS:** ⋮ → Repository personalizzati → `https://github.com/Warezzo/OT-HA`, categoria *Integration*. Poi installa e riavvia.
- **Manuale:** copia `custom_components/otgateway_thermostat` in `config/custom_components/` e riavvia.

Poi vai in **Impostazioni → Dispositivi e servizi → Aggiungi integrazione → OTGateway Smart Thermostat** e inserisci:
- il prefisso dispositivo della scheda (lo trovi nelle impostazioni MQTT della pagina web di OTGateway);
- il sensore della stanza;
- la temperatura esterna;
- il tipo di impianto (radiatori o pavimento);
- nella seconda pagina, la temperatura esterna e quella dell'acqua nei giorni più freddi (il punto di progetto della curva), ad esempio per Roma 0 °C esterni e 55 °C di mandata con radiatori, 35 °C col pavimento. È solo il punto di partenza: la curva poi viene appresa;
- la temperatura massima dell'acqua, che è un limite rigido: vengono proposti 65 °C per i radiatori e 45 °C per il pavimento. Verifica quanto ammette il tuo pavimento.

Ogni campo ha una descrizione breve e un **❓** che ne apre una più lunga. Se non conosci i valori della seconda pagina, lascia quelli proposti.

## Opzioni

Dal pulsante **Configura** trovi cinque sezioni:

0. **Stato apprendimento:**
   - cosa sta facendo l'apprendimento adesso, o cosa sta aspettando;
   - l'affidabilità in percentuale;
   - le ore apprese e le temperature esterne viste;
   - pendenza, offset e correzione residua;
   - la mandata che la curva dà da −5 a 15 °C esterni;
   - le velocità di riscaldamento apprese;
   - la costante di tempo della casa (raffreddamento), per fascia esterna.

   Da qui puoi attivare o disattivare l'autotaratura e azzerare separatamente la curva, le velocità di riscaldamento e raffreddamento e l'adattamento alla caldaia (soglia, mandata minima e sovratemperatura di bassa potenza, ad esempio dopo aver sostituito la caldaia).
1. **Caldaia e regolazione:**
   - temperatura minima dell'acqua (0 = letta dalla caldaia) e massima (limite rigido, anche se la caldaia comunica un minimo più alto; solo il minimo impostato in OTGateway può superarlo);
   - cicli a basso carico, con periodo, accensione minima e pausa minima;
   - guadagno e tempo integrale della correzione ambiente;
   - spinta massima in riscaldamento rapido (0 la disattiva, la correzione ambiente resta) e orizzonte di previsione;
   - nome del sensore di modulazione, potenza minima e massima della caldaia.
2. **Temperature:** comfort 21, eco 19, notte 18, fuori casa 16 °C.
3. **Fasce orarie e preriscaldamento:**
   - interruttore e entità di pianificazione (se manca per più di 5 minuti vale la temperatura eco e compare un avviso in Riparazioni);
   - durata delle modifiche manuali (fino al prossimo cambio di fascia, oppure per N ore);
   - interruttore del preriscaldamento, anticipo massimo (180 min), margine (10 min) e velocità di riscaldamento iniziale (1 °C/h).
4. **Presenza e arrivo:**
   - interruttore, persone, ritardo prima di passare a "fuori casa" (15 min) e uso anche in modalità manuale;
   - interruttore dell'arrivo, distanza massima (30 km), velocità minima di avvicinamento (10 km/h) e margine (10 min).

Le descrizioni complete con tutti i valori predefiniti sono nel [README in inglese](README.md#configuration).

## Cosa impara, in quanto tempo, dove lo salva

- **Curva climatica.** Impara quando la stanza è stabile vicino al target (entro 0,3 °C da almeno 1 ora), oppure da finestre di 2 ore in cui la stanza oscilla attorno al target (in media entro 0,3 °C, senza derivare, soprattutto in modulazione). Mai nelle 4 ore dopo un cambio di target. È in gran parte appresa dopo **15–30 ore stabili** (2–4 giorni di uso normale). Pendenza e offset si affinano in **1–3 settimane** man mano che cambia la temperatura esterna, e la curva continua ad adattarsi durante la stagione. Nella simulazione a circuito chiuso (sette profili di casa e caldaia, vedi `tests/simulation.py`) un punto di progetto sbagliato di 10 °C viene corretto entro 3 °C in 12 giorni con radiatori e caldaia che modula, e con il pavimento radiante. Una curva troppo alta di 10 °C viene corretta, grazie alle finestre di 2 ore, anche con valvole termostatiche, una casa molto leggera (in legno) o una caldaia con potenza minima elevata. Due casi imparano ancora poco: una curva troppo bassa con valvole termostatiche (l'offset viene appreso, la pendenza resta sbagliata di circa 4 °C a 3 °C) e una caldaia con potenza minima sopra il carico, dove la bassa potenza nasconde l'errore della curva: in questi casi conviene impostare con cura il punto di progetto.
- **Correzione dei cicli a basso carico.** Con il clima mite la casa si scalda quasi sempre con cicli acceso/spento sotto il minimo della caldaia. Nelle finestre di 2 ore passate soprattutto a basso carico, con la stanza stabile vicino al target, la correzione ambiente media passa in questa correzione dei cicli. La curva non viene piegata dal basso carico: impara quando la caldaia modula, cioè nelle giornate più fredde. La pagina "Stato apprendimento" mostra anche in che percentuale del tempo recente l'apprendimento è stato in ciascuno stato, così si capisce cosa lo blocca.
- **Velocità di riscaldamento** (usata da preriscaldamento e arrivo). Si aggiorna a ogni riscaldamento di almeno 1 °C, per fascia di temperatura esterna. Si stabilizza dopo **3–5 riscaldamenti**.
- **Costante di tempo della casa** (solo osservazione). Si misura nelle notti e nelle assenze a riscaldamento spento: da 1 ora dopo l'ultimo riscaldamento (4 ore col pavimento radiante), col sole tramontato, con la stanza almeno 5 °C sopra l'esterno, per almeno 2 ore. Un valore per notte. Per ora non regola nulla: dice quanto velocemente si raffredda la casa, in vista di uno spegnimento anticipato.
- **Mandata minima stabile.** Si regola in pochi cicli.

Il sensore **Apprendimento curva** mostra lo stato attuale e ha tutto il riepilogo negli attributi. **Affidabilità curva appresa** riassume in percentuale: 50 % ore apprese, 30 % ampiezza delle temperature esterne viste, 20 % correzione residua.

**Dove sono i dati**
- **Dati appresi:** `/config/.storage/otgateway_thermostat.ID_VOCE`, un file JSON di Home Assistant. Contiene curva, rialzo della mandata minima, integrale, velocità di riscaldamento, costante di tempo della casa, ultima lettura della stanza e da quando la casa è vuota. Viene scritto al massimo ogni 10 minuti, allo spegnimento e subito prima di ogni backup di Home Assistant, così il backup contiene sempre i valori più recenti.
- **Stato del termostato:** modalità, target manuale ed eventuale modifica temporanea vengono ripristinati dallo stato dell'entità climate.
- **Impostazioni:** nella voce di configurazione dell'integrazione.
- **Rimozione:** rimuovendo l'integrazione vengono cancellati anche i dati appresi.
- **Aggiornamenti:** Home Assistant carica il codice di un'integrazione solo all'avvio, quindi una nuova versione richiede un riavvio (non esiste un modo supportato per evitarlo). Cambiare le opzioni invece no: l'integrazione si ricarica da sola. Durante il riavvio il gateway continua a scaldare sulla curva e nulla di appreso va perso.

## Modalità e priorità

Il termostato ha le modalità **heat** (manuale), **off** e, se attivi le fasce o la presenza, **auto**.

Priorità del target, dalla più alta alla più bassa:
1. spento;
2. modifica temporanea (una modifica fatta mentre eri in casa decade quando la casa si svuota; una fatta da fuori, per esempio dal telefono mentre rientri, resta valida);
3. fuori casa;
4. in arrivo;
5. fascia (comfort o eco);
6. preriscaldamento;
7. manuale.

Il preset **none** in modalità auto annulla la modifica temporanea. Una presenza sconosciuta conta come "in casa", anche se gli altri sono fuori, così non ti ritrovi la casa fredda per errore.

## Automazioni esistenti

L'integrazione disattiva curva, PID e turbo di OTGateway e da quel momento gestisce lei `heating.enabled` e `heating.target`.

- Le automazioni che accendono o spengono la scheda o ne cambiano il target vanno spostate sull'entità climate.
- Quelle di presenza che impostano temperature vanno sostituite con le opzioni di presenza e arrivo.
- Le automazioni che leggono i sensori della scheda o le inviano le temperature non creano conflitti.
- Se la scheda ha il sensore manuale "Indoor temp", tieni attiva l'automazione di OTGateway [Report temp to OpenTherm Gateway](https://github.com/Laxilef/OTGateway/blob/master/assets/ha/report_temp_to_otgateway.yaml): è l'unica che lo scrive. Se nessuno lo aggiorna segna 0 °C, anche dopo uno stacco di corrente, e l'antigelo della scheda accende il riscaldamento ogni 10 minuti. L'integrazione non lo scrive mai, e avvisa in **Impostazioni → Riparazioni** se segna 0 °C o è fermo da un giorno.

## Note sulle caldaie

**Riello Residence HM:**
- la mandata minima in alta temperatura è 40 °C (P417);
- la caldaia ignora la modulazione massima (ID 14) e non comunica l'ID 15, quindi imposta 2,5 / 20 kW nelle opzioni (25 KIS);
- il circolatore (P405) e l'antiriciclo (P410) si impostano sulla caldaia.

## Limiti

- Se Home Assistant si blocca all'improvviso, la scheda mantiene l'ultimo comando ricevuto: valuta un watchdog esterno.
- Gestisce una sola zona.
- Per l'arrivo serve il GPS del telefono.
- Non è un dispositivo di sicurezza: le protezioni restano nella caldaia e in OTGateway.

## Sviluppo

```bash
pip install -r requirements_test.txt   # Python 3.14
pytest                                 # test unitari, di integrazione e a circuito chiuso
python tests/simulation.py             # tutti i profili di casa e caldaia
```

Vedi [CONTRIBUTING.md](CONTRIBUTING.md).

## Riconoscimenti

Questa integrazione esiste grazie a **[OTGateway](https://github.com/Laxilef/OTGateway)** di **[Laxilef](https://github.com/Laxilef)**, il firmware per ESP8266/ESP32 che comunica con la caldaia in OpenTherm e pubblica tutto via MQTT. OTGateway gestisce la comunicazione OpenTherm; questo progetto aggiunge solo la logica di regolazione lato Home Assistant.

- OTGateway è un progetto separato, con licenza GPL-3.0. Questo repository non contiene codice di OTGateway: usa soltanto la sua interfaccia MQTT documentata (`state`, `settings`, `settings/set`, `sensors`).
- Se trovi utile questa integrazione, considera di mettere una stella e sostenere anche [OTGateway](https://github.com/Laxilef/OTGateway).
- Grazie anche ai progetti della community OpenTherm che hanno ispirato alcune idee, in particolare [SAT – Smart Autotune Thermostat](https://github.com/Alexwijn/SAT) per il controllo a basso carico.

## Licenza

MIT. Progetto indipendente, non affiliato né approvato da Laxilef/OTGateway, dall'OpenTherm Association o da produttori di caldaie. I marchi appartengono ai rispettivi proprietari.

# OTGateway Smart Thermostat

Termostato intelligente per Home Assistant che pilota una caldaia OpenTherm tramite **[OTGateway](https://github.com/Laxilef/OTGateway) (firmware Laxilef)** via MQTT.

OTGateway resta il "trasporto" OpenTherm. Tutta la logica (curva climatica, correzione ambiente, autotaratura, gestione del basso carico) gira in Home Assistant e si configura da interfaccia, senza YAML.

## Cosa fa

- **Curva climatica fisica per radiatori o pavimento.** Mandata = ambiente + offset + pendenza × (ambiente − esterno)^(1/n), con n = 1,3 per i radiatori e 1,1 per il pavimento.
- **Mandata dinamica predittiva.** Il componente calcola l'andamento della temperatura ambiente (°C/h, sugli ultimi 30 minuti) e prevede la temperatura tra 30 minuti (90 per il pavimento). La correzione agisce sulla temperatura *prevista*: se la stanza sta già salendo verso il target, la mandata scende in anticipo; se scende, sale prima che la stanza si raffreddi.
- **Riscaldamento rapido verso il target.** Quando la stanza è lontana dal target (ad esempio al rientro dalla riduzione notturna), sulla curva viene aggiunta una spinta fino a +20 °C, che si riduce gradualmente man mano che la temperatura prevista si avvicina al target. Così la stanza si scalda in fretta e non supera il target.
- **Integrale condizionato.** L'integrale lavora solo vicino al target e solo quando l'andamento della stanza non sta già chiudendo la differenza. Non si accumula durante il riscaldamento e non causa sovraelongazioni. Viene salvato tra un riavvio e l'altro.
- **Protezione dalla sovratemperatura anche predittiva.** Il riscaldamento si ferma se la stanza è a target + 0,4 °C o se si prevede che ci arriverà, e riparte vicino al target.
- **Autotaratura della curva.** Quando la stanza è stabile, la correzione integrale viene trasferita gradualmente su pendenza e offset (LMS normalizzato). Nel corso della stagione la curva impara la casa e l'integrale torna verso zero. I parametri appresi vengono salvati.
- **Gestione del basso carico.** Se la mandata richiesta è sotto il minimo della caldaia (es. 40 °C), invece di lasciare che la caldaia si accenda e si spenga da sola, il componente fa cicli lunghi a tempo alla mandata minima. Il duty cycle è calcolato con la legge di emissione dei radiatori; i tempi minimi di accensione e pausa sono configurabili. Ogni fase dura quanto pianificato a partire dal momento in cui la caldaia commuta davvero.
- **Mandata minima adattiva.** Se durante un ciclo la fiamma si spegne da sola (la caldaia va in isteresi), la mandata minima usata viene alzata di 1 °C; dopo più cicli puliti viene riabbassata.
- **Meno scritture sulla flash.** Ogni modifica accettata da OTGateway viene scritta sulla sua flash. Il setpoint è intero e filtrato contro il rumore del sensore; cambia al massimo ogni 5 minuti (subito solo dopo un cambio di target) e i duplicati non vengono inviati. In simulazione sono 2–4 scritture all'ora.
- **Sensore ambiente fermo.** Se il sensore della stanza non aggiorna da più di 3 ore, il controllo passa alla sola curva finché il sensore non torna.
- **Stato sicuro in uscita.** Allo stop di Home Assistant o al riavvio dell'integrazione, la scheda viene lasciata con il riscaldamento acceso sul valore di curva, così la casa non resta senza caldo.
- **Entità:** un termostato `climate` (modalità heat/off e preset comfort/eco/notte/fuori casa) e i sensori di modalità (incluso *riscaldamento rapido*), mandata richiesta e inviata, andamento e temperatura prevista della stanza, mandata minima stabile, duty cycle, potenza stimata in kW, accensioni nell'ultima ora, ΔT mandata-ritorno e parametri appresi. C'è anche un pulsante per azzerare l'apprendimento e un file di diagnostica scaricabile.

## Requisiti

- Home Assistant 2025.2 o successivo, con l'integrazione **MQTT** configurata.
- OTGateway con MQTT attivo sullo stesso broker.
- Un sensore di temperatura ambiente e una temperatura esterna (sensore oppure entità `weather.*`).

## Installazione (HACS)

1. HACS → menu ⋮ → **Repository personalizzati** → aggiungi `https://github.com/Warezzo/OT-HA` con categoria **Integration**.
2. Installa **OTGateway Smart Thermostat** e riavvia Home Assistant.
3. Impostazioni → Dispositivi e servizi → **Aggiungi integrazione** → *OTGateway Smart Thermostat*.

Durante la configurazione ti vengono chiesti:

| Campo | Note |
|---|---|
| Prefisso MQTT | Il campo *Prefisso* della pagina MQTT di OTGateway (di default `otgateway_<chipid>`). |
| Sensore ambiente | La stanza di riferimento. |
| Temperatura esterna | Un sensore oppure `weather.forecast_home`. |
| Terminali | Radiatori o pavimento. |
| Esterna di progetto / mandata di progetto | È solo il punto di partenza della curva (Roma: circa 0 °C / 55–60 °C). Poi la curva viene appresa. |

Al primo avvio l'integrazione **disattiva curva (equitherm), PID e turbo di OTGateway**: da quel momento il "target" della scheda è il setpoint di mandata deciso da Home Assistant.

## Automazioni esistenti

Le automazioni che accendono o spengono direttamente lo switch del riscaldamento di OTGateway o ne cambiano il target vanno **spostate sull'entità climate** (`climate.turn_on`/`turn_off`, `climate.set_temperature`, `climate.set_preset_mode`). Altrimenti l'integrazione ripristina i propri valori entro circa 2 minuti.

Le automazioni che leggono i sensori della scheda o che le inviano la temperatura interna/esterna non creano conflitti.

## Opzioni (Configura)

Mandata minima (0 = letta dalla caldaia) e massima, cicli a basso carico (periodo, accensione minima, pausa minima), autotaratura on/off, guadagno e tempo integrale della correzione ambiente, spinta massima in riscaldamento rapido, orizzonte di previsione, nome del sensore di modulazione (`modulation_level`), potenza minima e massima della caldaia per la stima in kW, temperature dei preset.

## Note per Riello Residence HM

- Con i parametri di fabbrica la mandata minima in alta temperatura è 40 °C (P417): è il minimo che l'integrazione legge dalla caldaia. Abbassando P417 (es. 30 °C) il controllo può scendere di più prima di passare ai cicli a basso carico.
- La caldaia ignora la modulazione massima (ID 14) e non comunica potenza e modulazione minima (ID 15): per questo nelle opzioni ci sono i campi potenza minima e massima (2,5 / 20 kW per il 25 KIS).
- Il circolatore (P405) e l'antiriciclo (P410) restano parametri da impostare sulla caldaia.

## Limiti

- Se Home Assistant si blocca senza un arresto ordinato, OTGateway mantiene l'ultimo comando ricevuto (che può essere la pausa di un ciclo a basso carico). Conviene quindi un'automazione o un watchdog che segnali Home Assistant non raggiungibile.
- Una sola zona (una stanza di riferimento).

## Sviluppo

```bash
pip install pytest-homeassistant-custom-component
pytest                       # test unitari e d'integrazione (MQTT simulato)
python tests/simulation.py   # simulazione casa + radiatori + caldaia
```

Licenza MIT.

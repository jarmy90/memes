# FASE 1 — Monitor perfecto en tu laptop (3+ dias)

Objetivo: ver TODAS las coins que pasan tus filtros Trenches
(MC>=5K, Vol5m>=5K, Liq>=5K) y saber que pasa hasta su caida,
sin el fallo de Gemini (PF 5.73 falso por sesgo supervivencia).

## Por que fallo antes
1. research.db solo guarda MC futuro si la moneda sigue visible.
   mc_15m 19.6%, mc_30m 0%. Las muertas se cortan en -14%
   cuando on-chain caen -57%.
2. Stop simulado al nivel exacto. En real el fill cae mucho mas
   por latencia + hueco + slippage.
3. Umbrales con 2 dias / 2700 monedas, sin walk-forward.

## Que cambia ahora
- Padre (CDP :9222) = solo para FILTROS y 50 wallets. Guarda todo.
- DexScreener = para DESENLACE. Cada mint visto se pide 60 min
  aunque salga de Trenches. Si no hay dato -> UNKNOWN, se excluye.
  Nunca se imputa.
- Analisis con costes reales + costes x2 + walk-forward + IC95%.

## Como correr (cada dia, hora USA 20:00-05:00 Madrid)
1. Abre Chrome con CDP y tu pestaña Trenches con tus filtros 5K/5K/5K.
2. Arranca:
```
python -m bot.dashboard --live --port 8765
```
Esto ya hace:
- research.db (ticks Padre + trayectoria 10s)
- independent_outcomes.db (ticks DexScreener cada 25s, batch 30)
3. Deja el portatil 3+ dias. No operes en real. Solo mira radar.
4. Cada noche:
```
py -3 scripts/audit_data.py
py -3 -m bot.outcome_tracker --stats
py -3 -m bot.analyze_edge --self-test
py -3 -m bot.analyze_edge --independent
```

- `audit_data.py` dice si estas cogiendo TODAS las monedas y si las que
  se mueren siguen teniendo datos.
- `--independent` es el analisis bueno: usa el seguimiento DexScreener
  de 60 min, no la trayectoria de Padre.

## Veredicto (no negociar)
Solo hay edge si a la vez:
- N>=100, IC95% media > 0, PF>=1.3
- positivo en 60% antiguo Y en 40% reciente
- positivo con costes x2
- cobertura independiente mc_30m >= 60% (si no, sigue captando)
- cruce con los 4 bloques >= 90% de las monedas con desenlace

"Sin edge" o "muestra insuficiente" son resultados validos.

## Archivos nuevos
- bot/outcome_tracker.py : desenlace independiente DexScreener
- bot/analyze_edge.py : simulacion con hueco + walk-forward + bootstrap
- data/independent_outcomes.db : se crea solo en live

## Cambios de regla (10 dic 2026)

### `VETO_FRESH_BUYS` retirado

La regla anterior vetaba cuando `fresh_buys / holders > 45%`. No está en el
dossier y mezcla dos unidades: compras (transacciones) contra holders (personas).
En monedas de 2-3 horas daba 388% y 425%, así que vetaba todas las monedas
establecidas siempre.

Regla actual, tomada del dossier F2: **rechazar si `Fresh Holding > 20%`**
(el dossier marca el límite en 15-20%; se usa el 20% para no vetar de más).
La compra suelta de wallets fresh queda como aviso suave, tal como dice el
dossier: pesa en el Bloque 3, no bloquea sola.

Los datos ya guardados mantienen `fresh_pct_0` y `fresh_buys_0`, así que el
análisis puede recalcular las dos versiones y comparar.

### `FUERA_HORARIO_PRIME`
Solo bloquea entradas. No bloquea la captura ni la auditoría, para poder medir
las franjas de fuera de hora USA.

### Edad no verificada
Mensaje separado: `Edad aun no verificada (se resuelve en ~1 min)`.
Medido: 13-14 de 18 monedas nuevas la verifican en 50 segundos.

## Bloque 3 fuera de Padre (10 dic 2026)

Padre no publica la lista de 50 wallets en todas las monedas. Medido: en unas
llega a los 4-9 s y en otras no llega nunca, ni con clic ni con scroll. Esas
monedas se quedaban sin Bloque 3.

Solucion: `bot/onchain_holders.py` lee el informe publico de RugCheck
(`api.rugcheck.xyz`, sin clave) y guarda, por moneda:

- total de holders
- los 20 mayores, con wallet y % del suministro
- top 10 % y top 20 % juntos
- cuantos holders estan marcados como insider
- % del creador
- cuantas de esas wallets son exchange, locker o AMM (etiquetas conocidas)
- avisos de riesgo del explorador

Se guarda en `data/onchain.db`, tabla `onchain_audits`, con la hora de cada
consulta. El radar lo muestra debajo de los holders como `OC: 213h · T10 68%`.

Medido: 29 de 29 consultas buenas, 27 de 30 monedas del radar con dato.
No sustituye al Bloque 3 de Padre: lo complementa cuando Padre no manda nada.

### Arreglo de las auditorias vacias (10 dic 2026, tarde)

Causa medida: en muchas fichas la lista de 50 wallets llega a los 5-9 s, pero
a veces llega a medias (campos vacios) y ya no se completa. La pagina se queda
en ese estado.

Arreglo: si a los 12 s no hay lista valida, se recarga la ficha una vez
(`Page.reload`) y se espera hasta 26 s. Los clics se hacen a los 7 s y a los 17 s.

Medido antes: 1 de 4 monedas con datos. Medido despues: 4 de 4.
Panel completo, 150 s: 26 buenas de 30 intentos (87%), 0 vacias, 4 pestanas.

El audit externo (RugCheck) queda APAGADO por defecto. Solo se activa con
`ONCHAIN_FALLBACK=1`. La fuente principal es Padre, como en el curso.

### Pestanas de fondo frenadas por Chrome (10 dic 2026, noche)

Sintoma en el portatil: 17 completadas de 36 (47%) y 15 vacias. El ultimo
mensaje decia `sin holders en GxMbJSGU url desconocida`: la pestana existia,
pero no respondia. Eso es una pestana de fondo congelada por Chrome.

Causa: Chrome frena las pestanas que no estan a la vista. Congela sus
temporizadores y la ficha no termina de cargar. El monitor abre las pestanas
en segundo plano a proposito, para no quitar el foco al usuario.

Arreglo, sin robar el foco:

1. `Emulation.setFocusEmulationEnabled` en cada pestana: la pagina cree que
   esta en primer plano y sus temporizadores corren a velocidad normal.
2. `Page.setWebLifecycleState` con `active`: impide que Chrome la congele.
3. Reintento automatico una vez si la pestana muere, no navega o no recibe
   ningun mensaje. Antes ese caso se perdia.
4. Motivo de cada vacia guardado y contado: `nav_fail`, `no_frames`,
   `tab_dead`, `no_entries`, `no_tab_ws`, `no_target`.
   `scripts/audit_live.py` lo muestra como `Motivos de vacias: ...`.

Con esto se puede saber si una vacia es culpa de la red, de la pestana o de
Padre, en vez de adivinar.

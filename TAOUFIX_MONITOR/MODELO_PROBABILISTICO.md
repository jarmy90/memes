# Modelo Probabilístico del Método Taoufik (4 Bloques + Zonas de Liquidez)

> [!IMPORTANT]
> **Cambio de paradigma:** El método del coach **no es una lista rígida de reglas `si X -> entra`**. Funciona como **probabilidad condicionada** sobre 4 bloques de información que se refuerzan o se anulan entre sí. Solo existen vetos duros cuando una moneda es físicamente inoperable o un scam evidente.

---

## 1. Arquitectura de Probabilidad Condicionada (Log-Odds)

En lugar de cortar por un umbral arbitrario, el bot parte de una **probabilidad base (prior)** y suma o resta **evidencia (`Δ log-odds`)** según lo que muestran los 4 bloques en conjunto:

$$\text{LogOdds}(\text{Buena Entrada}) = \text{Prior} + \Delta B_1(\text{Flujo}) + \Delta B_2(\text{Estructura}) + \Delta B_3(\text{50 Wallets}) + \Delta B_4(\text{Timing / Zona}) + \Delta \text{Sinergias}$$

$$P(\text{Buena Entrada}) = \frac{1}{1 + e^{-\text{LogOdds}}}$$

* **Sin muros artificiales:** una coin con algo menos de volumen que MC no muere automáticamente si la auditoría de las 50 wallets (Bloque 3) y la zona de liquidez (Bloque 4) son sobresalientes.
* **Interacción cruzada (sinergia bayesiana):** si el panel de seguridad dice `Bundles H. = 0%` (Bloque 2), pero al abrir las 50 wallets aparecen clusters compartidos, compras clonadas o wallets con `Bought = 0` y `U. PnL > 0` (Bloque 3), el modelo aplica una penalización extra por **manipulación oculta**.
* **Vetos físicos únicos:** liquidez mínima inoperable (`< $2,500`), `Mint Auth` / `Freeze Auth` activados, o marca suplantada obvia (`Tesla`, `Apple`, `Google`, `Elon Musk`, `SpaceX`, `TikTok`, `Nvidia`, `Claude`, etc.).

---

## 2. Los 4 Bloques de Decisión

### Bloque 1 — Flujo y Operabilidad (`Volumen`, `MC`, `Liquidez`, `Net Vol`)
* **Relación `Vol / MC`:** mejora la probabilidad de forma continua cuando `Volumen >= MC` (y cae progresivamente si `MC >> Volumen` sin flujo nuevo).
* **Liquidez disponible:** mide si puedes entrar y salir sin que el slippage te destroce; crece suavemente a partir de `$5K–$10K+`.
* **Presión neta (`Net Vol = Buys - Sells`):** distingue volumen real comprador de volumen bajista de ventas. Si hay historial `t-1 -> t`, premia aceleración de `Vol_5m`.

### Bloque 2 — Estructura de Riesgo (Desde fuera y dentro)
* **Desde fuera (`Trenches`):** pre-filtro rápido en milisegundos usando `V`, `MC`, `Holders`, `Viewers`, `DS` (Dev Sold), `Top 10 %`, `Snipers`, `Insiders` y `Bundlers/Fresh %`.
* **Confirmación desde dentro (`Token Data & Security`):**
  * **Regla Snipers vs. Bundlers:** penaliza más cuando **`Snipers % > Bundlers %`** (demasiados bots automáticos de sniping empeoran la estructura).
  * **`Dev holding`:** óptimo en `0%`; penalización progresiva si retiene supply.
  * **`Fresh buys` y `Fresh holding %`:** señal de alerta suave que cobra peso real cuando se cruza con el Bloque 3.
  * **`Top 10 H.`, `Burned Liq.` y `Pro Vol. 1h`:** modulan la estabilidad de la pool.

### Bloque 3 — Auditoría de las 50 Wallets y Dinámica de Holders *(Mayor Peso)*
Aquí es donde el método decide de verdad. El bot audita las **50 filas** (excluyendo la pool como `PUMPFUN POOL`):
* **Evidencia positiva (cuentas reales):**
  * Wallets financiadas desde **CEX reales** (`Binance`, `Coinbase`, `Kraken`, `Bitget`, `OKX`, `Bybit`, `KuCoin`) o con antigüedad y saldo real de `SOL` (`>= 5 SOL`).
  * Wallets con nombres/etiquetas reales e **importes orgánicos variados** comprados en distintos `Avg MC`.
  * Retención alta en los primeros puestos (`Remaining > 0` y `U. PnL` abierto esperando volumen).
* **Evidencia negativa (bots, clusters y trampas ocultas):**
  * **`Bought = $0` con `U. PnL > 0`:** tokens recibidos por transferencia/preventa del developer sin compra en mercado abierto.
  * **Clusters en `Funded By`:** badge amarillo de cluster (`>= 2` wallets) o varias wallets financiadas por la misma dirección privada.
  * **Compras clonadas:** 2+ wallets con el mismo importe (`±1.5%`) al mismo `Avg MC` (`±3%`) y mismo origen/antigüedad.
  * **Granja de `Fresh Wallets`:** alta proporción de hojas verdes recientes.
* **Dinámica temporal (`ΔHolders` vs `ΔLiq`):**
  * Holders subiendo + liquidez estable/subiendo → suma probabilidad.
  * Caen muchos holders pequeños pero la liquidez apenas baja (`<10%`) → sacudida minorista sana.
  * Caen holders y liquidez a la vez → alerta de salida / muerte.

---

## 3. Bloque 4 — Timing, Precio y Zonas de Liquidez (Modos 4A y 4B)

El Bloque 4 responde a **"¿Es buen momento para entrar o estamos demasiado altos?"** evaluando dos caminos ganadores:

### Modo 4A — Entrada Temprana (`ENTRAR_TEMPRANO`)
* **Cuándo aplica:** la moneda pasa los Bloques 1–3, el volumen y los holders están acelerando y el precio sigue pegado a la base real de entrada.
* **Métrica clave:** `Ratio de Extensión = MC_actual / Mediana(Avg MC de holders activos)`.
* **Zona óptima:** `1.0x – 1.75x` respecto al `Avg MC` de los holders activos que sostienen `Remaining > 0`. Entras prácticamente al mismo coste que la base orgánica.

### Modo 4B — Zona de Liquidez / Rectángulo Morado (`ESPERAR_ZONA_LIQUIDEZ` → `ENTRAR_ZONA_LIQUIDEZ`)
* **Qué es la Zona de Liquidez (rectángulo morado en gráfica):** es la banda horizontal de demanda creada por una **base de consolidación con múltiples mechas inferiores** antes del impulso vertical (generalmente justo tras `DB`/`DS`) y respaldada por el **cluster de `Avg MC` donde compraron los holders fuertes**.
* **Por qué funciona:** si la vela ya subió lejos de la base (`Ratio de Extensión > 1.75x`), entrar arriba tiene mala probabilidad (alto riesgo de ser liquidez de salida). Sin embargo, si los Bloques 1–3 siguen sanos y el precio retrocede hasta esa **zona morada**, la probabilidad condicional de que entren compradores fuertes y nuevo volumen es **muy alta**.
* **Flujo del bot en Bloque 4:**
  1. Detecta la zona `[mc_low, mc_high]` combinando toques de mechas inferiores pre-impulso + densidad de `Avg MC` de holders activos.
  2. Si `P(B1..B3)` es alta pero el precio está extendido arriba → devuelve **`ESPERAR_ZONA_LIQUIDEZ`** con el rango exacto `[mc_low, mc_high]`.
  3. Cuando el precio toca/entra en `[mc_low * 0.95, mc_high * 1.08]` manteniendo holders y liquidez → devuelve **`ENTRAR_ZONA_LIQUIDEZ`**.

---

## 4. Preset `P3` de Referencia del Coach (Ejecución)

Extraído directamente de la captura operativa de la terminal:

| Parámetro | Buy (`P3`) | Sell % (`P3`) |
| :--- | :--- | :--- |
| **Botones rápidos** | `0.1 SOL` · `0.2 SOL` · `0.5 SOL` | `3%` · `10%` · `25%` |
| **Priority Fee** | `0.003` | `0.003` |
| **Tip (Jito/Bribe)** | `0.03` | `0.03` |
| **Slippage máx.** | `20%` | `40%` |
| **Protección MEV** | `On` | `On` |

---

## 5. Calibración Empírica (Bucle de Mejora)

Cada evaluación del bot guarda en `data/evaluations.jsonl`:
1. Las métricas crudas de los 4 bloques y el detalle de las 50 wallets.
2. El score `0–100` de cada bloque, la probabilidad estimada y la zona de liquidez detectada.
3. Un esquema preparado para registrar el desenlace a `+2 min`, `+5 min` y `+15 min` (MC máximo/mínimo alcanzado y si respetó la zona morada), permitiendo recalibrar los pesos con **probabilidad condicionada empírica real** sobre tu propio historial.

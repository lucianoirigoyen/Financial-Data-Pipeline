# 📋 ANÁLISIS COMPLETO OCR - Problemas de Extracción de Campos

## 📊 Resumen Ejecutivo - 131 PDFs Analizados

| Campo | Patrón Principal | Éxito Estimado | Problema Principal |
|-------|-----------------|---------------|-------------------|
| **Administradora** | Tabular (77.1%) | ~45% | Nombre fragmentado en 2-3 líneas |
| **Tiempo Rescate** | "días directo" (4.6%) | ~50% | Texto fragmentado en múltiples líneas |
| **Horizonte** | "Largo Plazo" (45%) | ~85% | Texto extra después del valor |

---

## 🏢 PROBLEMA #1: ADMINISTRADORA

### 📊 Distribución de Formatos (131 PDFs)

| Formato | Cantidad | Porcentaje |
|---------|----------|------------|
| **Tabular (header con RUN/Moneda)** | 101 | 77.1% |
| Sin dos puntos | 16 | 12.2% |
| Con dos puntos (:) | 14 | 10.7% |

### 📊 Fragmentación del Nombre (muestra de 30 PDFs)

| Fragmentación | Cantidad | Porcentaje |
|--------------|----------|------------|
| ✅ En 1 línea | 13 | 43.3% |
| ⚠️ En 2 líneas | 12 | 40.0% |
| ❌ En 3+ líneas | 3 | 10.0% |

### 🔍 Ejemplos Reales de Fragmentación

#### Caso 1: BICE INVERSIONES (2 líneas)
```
L3: Administradora RUN Moneda Patrimonio Serie Monto Mínimo
L4: BICE INVERSIONES ADMINISTRADORA 10049 CLP $6.168.890.010 NA
L5: GENERAL DE FONDOS S.A.
```
**Nombre completo**: `BICE INVERSIONES ADMINISTRADORA GENERAL DE FONDOS S.A.`
**Problema**: El nombre está partido entre L4 y L5, separado por el RUN y otros campos.

#### Caso 2: BANCHILE (2 líneas con texto extra)
```
L3: Administradora RUN Moneda Patrimonio Serie Monto Mínimo
L4: BANCHILE ADMINISTRADORA GENERAL 10152 USD Aportantes cuyo participe sea cualquier
L5: DE FONDOS S.A. otro fondo administrado por la
L6: Administradora.
```
**Nombre completo**: `BANCHILE ADMINISTRADORA GENERAL DE FONDOS S.A.`
**Problema**: El nombre está en L4 y L5, pero L5 tiene **TEXTO EXTRA** después de "S.A."

#### Caso 3: COMPASS GROUP (3 líneas)
```
L3: Administradora RUN Moneda Patrimonio Serie Monto Mínimo Clasificación de
L4: Riesgo
L5: COMPASS GROUP CHILE S.A. 10235 CLP $5.545.056.746 No hay mínimo No tiene
L6: ADMINISTRADORA GENERAL DE
L7: FONDOS S.A.
```
**Nombre completo**: `COMPASS GROUP CHILE S.A. ADMINISTRADORA GENERAL DE FONDOS S.A.`
**Problema**: Nombre en 3 partes (L5, L6, L7) con texto intercalado.

#### Caso 4: TEXTO CORRUPTO OCR (letras repetidas)
```
L4: AAAAddddmmmmiiiinnnniiiissssttttrrrraaaaddddoooorrrraaaa::::Scotia Administradora General De Fondos S.A.
```
**Problema**: OCR corrupto con cada letra repetida 4 veces.

### ❌ Por qué falla el código actual

El código actual en [fondos_mutuos.py:1774-1852](sprint1/fondos_mutuos.py#L1774-L1852) usa patterns que:

1. **Pattern `label_exact`**: Busca `Administradora:` pero el 77% de PDFs usan formato **tabular sin dos puntos**
2. **Pattern `multiline_after_label`**: Captura solo 1 línea después, pero el 40% tiene nombre en **2 líneas**
3. **Pattern `agf_full`**: Busca texto continuo, pero hay **saltos de línea** en medio del nombre
4. **Validación**: Requiere que el texto termine en `S.A.` o `AGF`, pero está en línea separada

### ✅ SOLUCIÓN PROPUESTA

```python
def _extract_administradora_v3(self, full_text: str, sections: Dict) -> Optional[str]:
    """
    Extracción de Administradora con soporte para:
    1. Formato tabular (77% de casos)
    2. Nombres fragmentados en 2-3 líneas
    3. Texto corrupto OCR
    """
    lines = full_text.split('\n')

    # ESTRATEGIA 1: Formato Tabular (más común - 77%)
    # Detectar header "Administradora RUN Moneda"
    for i, line in enumerate(lines[:30]):
        if re.search(r'Administradora\s+RUN\s+Moneda', line, re.IGNORECASE):
            # El nombre está en las siguientes 1-3 líneas
            # Buscar hasta encontrar "S.A." o "AGF"
            nombre_parts = []
            for j in range(i+1, min(i+5, len(lines))):
                linea = lines[j]
                nombre_parts.append(linea)
                if re.search(r'S\.A\.|AGF', linea):
                    break

            # Concatenar y limpiar
            nombre_raw = ' '.join(nombre_parts)

            # Extraer nombre hasta "S.A." usando regex
            match = re.search(
                r'^(.+?(?:S\.A\.|AGF))',
                nombre_raw,
                re.IGNORECASE
            )
            if match:
                nombre = match.group(1).strip()
                # Limpiar: remover RUN, moneda, patrimonio
                nombre = re.sub(r'\b\d{4,6}\b', '', nombre)  # Remover RUN
                nombre = re.sub(r'\b(CLP|USD|UF|PESOS?|DÓLARES?)\b', '', nombre, flags=re.IGNORECASE)
                nombre = re.sub(r'\$[\d\.,]+', '', nombre)  # Remover patrimonio
                nombre = re.sub(r'\s+', ' ', nombre).strip()

                if len(nombre) > 15 and ('ADMINISTRADORA' in nombre.upper() or 'FONDOS' in nombre.upper()):
                    return nombre

    # ESTRATEGIA 2: Formato con dos puntos
    match = re.search(
        r'Administradora[:\s]+([A-ZÁÉÍÓÚÑ][\s\S]+?(?:S\.A\.|AGF))',
        full_text,
        re.IGNORECASE
    )
    if match:
        nombre = match.group(1).strip()
        nombre = re.sub(r'\s+', ' ', nombre)
        return nombre

    return None
```

---

## ⏱️ PROBLEMA #2: TIEMPO DE RESCATE

### 📊 Variantes de Expresión (131 PDFs)

| Variante | Cantidad | Ejemplo |
|----------|----------|---------|
| **Días directo** | 46 | `"10 días corridos"` |
| **Otro (Máximo, MAYÚSCULAS)** | 36 | `"Máximo 10 días corridos"` |
| **Hasta X días** | 25 | `"Hasta 10 días corridos"` |
| **Dentro de un plazo** | 11 | `"Dentro de un plazo no mayor a..."` |
| **A más tardar** | 6 | `"A más tardar 10 días corridos"` |
| **Se hará dentro** | 2 | `"Se hará dentro de un plazo..."` |

### 🔍 Ejemplos Reales de Fragmentación

#### Caso 1: "Dentro de un plazo" fragmentado (10152_UNICA.pdf)
```
L9:  Tolerancia al Riesgo: R3 Plazo Rescates: Dentro de un plazo no
L10: mutuo cuya cartera este compuesta principalmente por
L11: mayor a 10 días corridos.
```
**Valor completo**: `Dentro de un plazo no mayor a 10 días corridos`
**Problema**: L10 contiene texto de OTRA columna que interrumpe la frase.

#### Caso 2: "Se hará dentro de un" fragmentado (10331_UNICA.pdf)
```
L9:  Plazo Rescates: Se hará dentro de un
L10: de una cartera diversificada compuesta
L11: Tolerancia al Riesgo: Alta plazo no mayor de 10
L12: principalmente por acciones o instrumentos de
```
**Valor completo**: `Se hará dentro de un plazo no mayor de 10 días`
**Problema**: La continuación está en L11, pero mezclada con "Tolerancia al Riesgo".

#### Caso 3: Valor completo en misma línea (10049_UNICA.pdf)
```
L9: Plazo Rescates: 10 días corridos
```
**Valor**: `10 días corridos`
**Estado**: ✅ Funciona correctamente

### ❌ Por qué falla el código actual

El código actual en [fondos_mutuos.py:2082-2196](sprint1/fondos_mutuos.py#L2082-L2196):

1. Busca el patrón `plazo no mayor a X días` en una **línea continua**
2. Pero en el 15% de casos, el texto está **fragmentado con saltos de línea**
3. No maneja el caso donde texto de otra columna interrumpe la frase

### ✅ SOLUCIÓN PROPUESTA

```python
def _extract_tiempo_rescate_v3(self, full_text: str, sections: Dict) -> Optional[str]:
    """
    Extracción de Tiempo de Rescate con soporte para:
    1. Texto fragmentado en múltiples líneas
    2. Múltiples variantes de expresión
    """

    # PASO 1: Buscar "Plazo Rescates:" y capturar contexto amplio
    context_match = re.search(
        r'Plazo\s+Rescates?[:\s]+(.{1,300})',
        full_text,
        re.IGNORECASE | re.DOTALL  # DOTALL permite que . capture \n
    )

    if not context_match:
        return None

    raw_context = context_match.group(1)

    # PASO 2: Normalizar saltos de línea → espacios
    normalized = re.sub(r'\s+', ' ', raw_context).strip()

    # PASO 3: Aplicar patterns sobre texto normalizado
    patterns = [
        # "Dentro de un plazo no mayor a X días corridos"
        r'(?:Dentro\s+de\s+un\s+)?plazo\s+no\s+mayor\s+(?:a|de)\s+(\d+)\s+días?\s*(corridos|hábiles)?',

        # "Se hará dentro de un plazo no mayor de X días"
        r'Se\s+hará\s+dentro\s+de\s+un\s+plazo\s+no\s+mayor\s+(?:a|de)\s+(\d+)',

        # "A más tardar X días corridos"
        r'[Aa]\s+más\s+tardar\s+(\d+)\s+días?\s*(corridos|hábiles)?',

        # "Hasta X días corridos"
        r'[Hh]asta\s+(\d+)\s+días?\s*(corridos|hábiles)?',

        # "Máximo X días"
        r'[Mm]áximo\s+(\d+)\s+días?\s*(corridos|hábiles)?',

        # "X días corridos" directo
        r'^(\d+)\s+días?\s*(corridos|hábiles|calendario)?',

        # "X DÍAS CORRIDOS" (mayúsculas)
        r'^(\d+)\s+D[IÍ]AS?\s*(CORRIDOS|H[AÁ]BILES)?',

        # "1 día hábil bancario"
        r'(\d+)\s+d[ií]as?\s+h[aá]biles?\s+bancarios?',
    ]

    for pattern in patterns:
        match = re.search(pattern, normalized, re.IGNORECASE)
        if match:
            dias = match.group(1)
            tipo = match.group(2) if len(match.groups()) >= 2 and match.group(2) else 'corridos'

            # Normalizar tipo
            tipo_lower = tipo.lower() if tipo else 'corridos'
            if 'hábil' in tipo_lower or 'habil' in tipo_lower:
                tipo = 'hábiles'
            elif 'bancario' in tipo_lower:
                tipo = 'hábiles bancarios'
            else:
                tipo = 'corridos'

            return f"{dias} días {tipo}"

    return None
```

---

## 📅 PROBLEMA #3: HORIZONTE DE INVERSIÓN

### 📊 Categorías de Valores (131 PDFs)

| Categoría | Cantidad | Porcentaje | Ejemplo |
|-----------|----------|------------|---------|
| **Mediano y Largo** | 37 | 28.2% | `"Mediano y Largo Plazo"` |
| **Numérico (años)** | 31 | 23.7% | `"Desde 3 años"` |
| **Largo Plazo** | 26 | 19.8% | `"Largo Plazo"` |
| **Corto Plazo** | 14 | 10.7% | `"Corto Plazo"` |
| **Mediano Plazo** | 10 | 7.6% | `"Mediano Plazo"` |
| **Desde X** | 3 | 2.3% | `"Desde 180 días"` |
| **Numérico (meses)** | 2 | 1.5% | `"Desde 6 meses"` |
| **Otro/Corrupto** | 3 | 2.3% | Texto corrupto OCR |
| **No encontrado** | 1 | 0.8% | - |

### 🔍 Ejemplos Reales de Problemas

#### Caso 1: Texto extra después de valor (9043_UNICA.pdf)
```
L11: instrumentos de capitalización y deuda emitidos por las Horizonte de Inversión: Mediano y Largo Plazo. mayor a 10 días corridos.
```
**Valor extraído actualmente**: `"Mediano y Largo Plazo. mayor a 10 días corridos."`
**Valor correcto**: `"Mediano y Largo Plazo"`
**Problema**: El texto del tiempo de rescate (`mayor a 10 días corridos`) está en la misma línea.

#### Caso 2: Valor numérico con texto extra (10002_UNICA.pdf)
```
L12: títulos representativos de índices de deuda. Horizonte de Inversión: Desde 3 años Duración: Indefinido
```
**Valor extraído actualmente**: `"Desde 3 años Duración: Indefinido"`
**Valor correcto**: `"Desde 3 años"` → normalizado a `"Largo Plazo (3+ años)"`
**Problema**: El campo "Duración" está en la misma línea.

#### Caso 3: Texto corrupto OCR (10224_UNICA.pdf)
```
L17: un como mínimo el 60% de los activos en instrumentos de HHHHoooorrrriiiizzzzoooonnnntttteeee
```
**Problema**: OCR corrupto con letras repetidas.

### ❌ Por qué falla el código actual

El código actual en [fondos_mutuos.py:2715-2796](sprint1/fondos_mutuos.py#L2715-L2796):

1. Captura hasta `\n` o `.` o 100 caracteres
2. Pero muchos valores tienen **texto adicional** en la misma línea
3. No tiene **lookahead** para detectar el siguiente campo

### ✅ SOLUCIÓN PROPUESTA

```python
def _extract_horizonte_v3(self, full_text: str) -> Optional[str]:
    """
    Extracción de Horizonte con:
    1. Lookahead para detener antes del siguiente campo
    2. Lista blanca de valores válidos
    3. Normalización de formatos numéricos
    """

    # PASO 1: Buscar con lookahead para evitar capturar campos siguientes
    # Detectar campos que comúnmente siguen a Horizonte
    next_fields = r'(?=\s*(?:Duración|Uso\s+de\s+los|Beneficios|Tolerancia|Plazo|Rescate))'

    match = re.search(
        rf'Horizonte\s+(?:de\s+)?Inversión[:\s]+(.+?)(?:\.|{next_fields}|$)',
        full_text,
        re.IGNORECASE
    )

    if not match:
        return None

    valor_raw = match.group(1).strip()

    # PASO 2: Normalizar y validar
    valor_lower = valor_raw.lower()

    # Clasificar por keywords
    if 'largo' in valor_lower and 'mediano' in valor_lower:
        return 'Mediano y Largo Plazo'
    elif 'largo' in valor_lower:
        return 'Largo Plazo'
    elif 'mediano' in valor_lower and 'corto' in valor_lower:
        return 'Corto y Mediano Plazo'
    elif 'mediano' in valor_lower:
        return 'Mediano Plazo'
    elif 'corto' in valor_lower:
        return 'Corto Plazo'

    # Formato numérico
    match_anos = re.search(r'(?:desde|superior\s+a?|más\s+de)?\s*(\d+)\s*años?', valor_lower)
    if match_anos:
        anos = int(match_anos.group(1))
        if anos <= 1:
            return 'Corto Plazo'
        elif anos <= 3:
            return 'Mediano Plazo'
        else:
            return 'Largo Plazo'

    match_meses = re.search(r'(?:desde|superior\s+a?)?\s*(\d+)\s*(?:meses?|días?)', valor_lower)
    if match_meses:
        valor = int(match_meses.group(1))
        if 'día' in valor_lower:
            # Días → convertir a meses
            valor = valor / 30
        if valor < 12:
            return 'Corto Plazo'
        elif valor <= 36:
            return 'Mediano Plazo'
        else:
            return 'Largo Plazo'

    # Si no se puede clasificar, retornar valor limpio
    return valor_raw[:50] if valor_raw else None
```

---

## 🔴 PROBLEMA ADICIONAL: TEXTO CORRUPTO OCR

### 📊 Estadísticas

| Tipo de Corrupción | Cantidad | Porcentaje |
|-------------------|----------|------------|
| Caracteres extraños | 35 | 26.7% |
| Letras repetidas (AAAA) | 10 | 7.6% |
| **Total PDFs con problemas** | **45** | **34.4%** |

### 🔍 Ejemplos

```
# Letras repetidas (cada carácter x4)
AAAAddddmmmmiiiinnnniiiissssttttrrrraaaaddddoooorrrraaaa::::
→ Decodificado: Administradora:

# Caracteres extraños
FFFFoooonnnnddddoooo MMMMuuuuttttuuuuoooo
→ Decodificado: Fondo Mutuo
```

### ✅ SOLUCIÓN: Pre-procesamiento OCR

```python
def _normalize_ocr_text(self, text: str) -> str:
    """Normalizar texto con OCR corrupto"""

    # Patrón: cada letra repetida N veces (típicamente 4)
    # Ejemplo: "AAAAddddmmmmiiii" → "Admi"

    def dedup_chars(match):
        char = match.group(1)
        return char

    # Detectar y corregir letras repetidas
    normalized = re.sub(r'([A-Za-záéíóúñÁÉÍÓÚÑ])\1{3,}', dedup_chars, text)

    return normalized
```

---

## 📋 RESUMEN DE MEJORAS REQUERIDAS

### Prioridad Alta (Impacto > 30%)

| # | Mejora | Campo | Impacto |
|---|--------|-------|---------|
| 1 | Captura multi-línea con `re.DOTALL` | Administradora | +35% |
| 2 | Normalización de `\n` antes de regex | Tiempo Rescate | +15% |
| 3 | Pre-procesamiento OCR corrupto | Todos | +34% PDFs |

### Prioridad Media (Impacto 10-30%)

| # | Mejora | Campo | Impacto |
|---|--------|-------|---------|
| 4 | Lookahead para campos siguientes | Horizonte | +10% |
| 5 | Extracción tabular especializada | Administradora | +20% |
| 6 | Patterns para variantes adicionales | Tiempo Rescate | +10% |

### Prioridad Baja (Mejoras de calidad)

| # | Mejora | Campo | Impacto |
|---|--------|-------|---------|
| 7 | Validación con lista blanca | Horizonte | Calidad |
| 8 | Post-procesamiento de limpieza | Todos | Calidad |

---

## 🎯 PLAN DE IMPLEMENTACIÓN

### Fase 1: Pre-procesamiento (1 función nueva)
- [ ] `_normalize_ocr_text()`: Normalizar texto corrupto

### Fase 2: Administradora (reescribir función)
- [ ] Detectar formato tabular vs. con dos puntos
- [ ] Captura multi-línea hasta "S.A." o "AGF"
- [ ] Limpieza de RUN, moneda, patrimonio del nombre

### Fase 3: Tiempo de Rescate (mejorar función)
- [ ] Capturar contexto amplio (300 chars)
- [ ] Normalizar saltos de línea
- [ ] Agregar patterns para todas las variantes

### Fase 4: Horizonte (mejorar función)
- [ ] Agregar lookahead para campos siguientes
- [ ] Normalizar valores numéricos a categorías
- [ ] Validar con lista blanca

---

_Documento actualizado: 2026-01-15_
_PDFs analizados: 131_
_Próxima acción: Implementar mejoras en orden de prioridad_

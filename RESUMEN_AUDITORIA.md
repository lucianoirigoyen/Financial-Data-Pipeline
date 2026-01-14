# AUDITORÍA EXHAUSTIVA DE EXTRACCIÓN DE DATOS
## Pipeline ETL Fondos Mutuos - Análisis Completo

**Fecha**: 2026-01-13  
**Archivos analizados**: 13 Excel + 13 PDFs  
**Método**: Cross-referencia Excel ↔ PDF + Análisis de código fuente  

---

## RESUMEN EJECUTIVO

### Estadísticas Generales
- **Total fondos procesados**: 13
- **Fondos con errores**: 13 (100%)
- **Total errores detectados**: 48

### Distribución por Tipo de Error
| Tipo de Error | Cantidad | % |
|---------------|----------|---|
| **Extracción Fallida** | 39 | 81% |
| **Extracción Incorrecta** | 6 | 13% |
| **Inconsistencia Lógica** | 3 | 6% |

---

## TOP 5 CAMPOS PROBLEMÁTICOS

### 1️⃣ PATRIMONIO FONDO (12 errores - 92% tasa de fallo)

**Problema**: Campo crítico completamente ausente en 12/13 fondos.

**Causa raíz identificada**:
- **Código**: Función `_extract_patrimonio_fondo` (línea 1341-1380)
- **Regex**: Busca literalmente "Patrimonio Fondo" o "Patrimonio Total"
- **Fallo real**: **Mayoría de PDFs NO contienen este campo** - solo tienen "Patrimonio Serie"

**Evidencia de PDFs**:
- PDF 10198 (Mbi Deuda Chilena): Solo "Patrimonio Serie: 384062533" ❌ sin Patrimonio Fondo
- PDF 8043 (Banchile-Acciones): Solo "Patrimonio Serie: $5.157.587.611" ❌
- PDF 8290 (Itau Mix): Tiene AMBOS campos pero regex falla de todos modos ❌

**Diagnóstico**: 
- **Violación de invariante ETL**: Código asume que campo existe en todos los PDFs
- **Diseño erróneo**: No distingue entre "campo ausente en PDF" vs "regex fallido"

---

### 2️⃣ ADMINISTRADOR (12 errores - 92% tasa de fallo)

**Problema**: Campo con extracción fallida (NaN) o texto corrupto.

**Ejemplos reales de texto INCORRECTO extraído**:
```
❌ Banchile-Acciones → "por cualquier entidad bancaria. Banchile Administradora General de Fondos"
✅ Esperado → "BANCHILE ADMINISTRADORA GENERAL DE FONDOS S.A."

❌ Itau Mix → "Comentario Manager ITAU ADMINISTRADORA GENERAL DE FONDOS"
✅ Esperado → "ITAU ADMINISTRADORA GENERAL DE FONDOS S.A."
```

**Causa raíz identificada**:
- **Código**: Líneas 1898-1939
- **Regex problemático**:
  ```python
  r'por\s+([A-ZÁÉÍÓÚÑ][A-Za-záéíóúñ\s\.]+(?:S\.A\.|SA|AGF))'
  ```
- **Problema**: Regex DEMASIADO AMBIGUO - captura texto previo al nombre oficial
- **Validación débil**: Líneas 1927-1936 permiten texto corrupto con keywords genéricos

**Fondos afectados**: 12/13 (Mbi Deuda Chilena, Liquidez X, Chile Sostenible, Banchile-Acciones, Bice Liquidez Pesos, Fm Bch Global Acc, Itau Mix, Renta Bonos Chile, Renta Argentina, y otros)

---

### 3️⃣ INVERSIÓN MÍNIMA (10 errores - 77% tasa de fallo)

**Problema CRÍTICO**: Confusión de campos - Inversión Mínima = Patrimonio Serie (valores idénticos).

**Ejemplos de inconsistencia lógica IMPOSIBLE**:
```
❌ Fm Bch Global Acc (8088):
   - Inversión mínima: $88,693,885
   - Patrimonio Serie: CLP 88,693,885
   → Son IDÉNTICOS - ¡Inversión mínima no puede ser 100% del patrimonio!

❌ Activo 2045 (9609):
   - Inversión mínima: $823,568
   - Patrimonio Serie: CLP 823,568
   → Idénticos - ERROR EVIDENTE
```

**Causa raíz identificada**:
- **Código**: Función `_extract_inversion_minima` (línea 1275-1339)
- **Regex**: `r'([A-Z]{3})\s*\$?\s*([\d.,]+)|\$\s*([\d.,]+)\s*([A-Z]{3})?'`
- **Fallo lógico**: NO valida si número ya pertenece a otro campo antes de asignar
- **Validación tardía**: Línea 1486-1491 detecta inconsistencia DESPUÉS de asignación - solo loggea warning, no corrige

**Overlap de regex detectado**:
- `monto_minimo` y `patrimonio_serie` buscan mismo patrón: `$XXX,XXX,XXX`
- Sin diferenciación contextual → captura campo equivocado

---

### 4️⃣ TOLERANCIA AL RIESGO (5 errores - 38% tasa de fallo)

**Problema**: Campo crítico de perfil de inversor queda en NaN.

**Causa raíz identificada**:
- **Código**: Líneas 2148-2206
- **Regex**: `r'Tolerancia\s+al\s+riesgo\s*[:\s]*\s*(Baja|Media|Alta|Moderada|Conservadora|Agresiva)'`
- **Fallo**: PDFs con **formato de tabla o layout multi-columna** rompen regex lineal
- **Ejemplo PDF**: PDF 10198 tiene "Tolerancia al Riesgo: Bajo" en recuadro/tabla - regex NO lo captura

**Fondos afectados**: Mbi Deuda Chilena, Liquidez X, Renta Argentina, Activo 2045, Activo 2055

**Evidencia de PDF vs Excel**:
```
PDF 10198 (Mbi Deuda Chilena):
  Tolerancia al Riesgo: Bajo
  Horizonte de Inversión: Mediano Plazo

Excel generado:
  Tolerancia al riesgo: NaN ❌
  Horizonte de inversión: Mediano Plazo ✅
```

---

### 5️⃣ TIEMPO DE RESCATE (3 errores - 23% tasa de fallo)

**Problema**: Campo faltante a pesar de estar presente en PDFs.

**Causa raíz identificada**:
- **Código**: NO hay función dedicada para extraer este campo
- **Método actual**: Búsqueda ad-hoc sin regex robusto
- **Dependencia**: Formato exacto de PDF ("Plazo Rescates: X días")

**Evidencia de PDFs**:
```
PDF 8043 (Banchile-Acciones):
  "Plazo Rescates: Dentro de un plazo no mayor a 10 días corridos"
  Excel → Tiempo de rescate: NaN ❌

PDF 8088 (Fm Bch Global Acc):
  "Plazo Rescates: Dentro de un plazo no mayor a 10 días corridos"
  Excel → Tiempo de rescate: NaN ❌
```

---

## PUNTOS DE FALLA SILENCIOSA DETECTADOS

### 1. Loop de regex sin logging de fallo
**Ubicación**: Línea 1912-1913 (administradora_patterns)
```python
for pattern, pattern_name in administradora_patterns:
    match = re.search(pattern, texto_completo, ...)
    if match:
        # ... extracción
```
**Problema**: Si NINGÚN pattern hace match → campo queda `None` SIN warning  
**Impacto**: 12 fondos con administradora incorrecta/faltante - usuario no sabe por qué falló

---

### 2. Validaciones post-asignación (inútiles)
**Ubicación**: Líneas 1486-1491
```python
if inv_minima and pat_serie:
    if inv_minima >= pat_serie:
        logger.error("[VALIDACIÓN] Inversión mínima >= Patrimonio Serie")
```
**Problema**: Detecta inconsistencia DESPUÉS de asignar valor  
**Impacto**: Logguea error pero NO corrige - dato corrupto llega al Excel

---

### 3. Extracción de patrimonio_fondo sin detección de ausencia
**Ubicación**: Función `_extract_patrimonio_fondo`
```python
def _extract_patrimonio_fondo(self, full_text: str) -> Optional[Dict]:
    for linea in full_text.split('\n'):
        if 'patrimonio fondo' in linea.lower():
            # ... extracción
    return None  # ← Retorna None sin distinguir motivo
```
**Problema**: No diferencia entre:
  - "Regex falló" vs
  - "Campo no existe en PDF"

**Impacto**: 12 fondos con `patrimonio_fondo = NaN` - mayoría porque PDF NO tiene el campo

---

## VALIDACIONES SUGERIDAS

### Validación 1: Inversión Mínima vs Patrimonio Serie
```python
if monto_minimo and patrimonio_serie:
    if monto_minimo > patrimonio_serie * 0.1:
        raise ValueError("Inversión mínima NO puede ser >10% del patrimonio serie")
```
**Razón**: Encontrados 5 fondos donde inversión mínima > 10% patrimonio  
**Tipo**: VALIDACION_LOGICA  

---

### Validación 2: Administradora - Texto válido
```python
if 'por cualquier' in administradora or 'Comentario' in administradora or admin is NaN:
    raise ValueError("Administradora contiene texto corrupto")
```
**Razón**: 12 fondos con administradora mal extraída  
**Tipo**: VALIDACION_FORMATO

---

### Validación 3: Campos obligatorios no nulos
```python
required_fields = ['Administrador', 'Tolerancia al riesgo', 'Horizonte de inversión', 'TAC']
for field in required_fields:
    if pd.isna(data[field]):
        raise ValueError(f"Campo obligatorio '{field}' es NaN - falla de extracción")
```
**Razón**: Campos críticos no pueden ser NaN - indican falla de extracción  
**Tipo**: VALIDACION_COMPLETITUD

---

## ANÁLISIS DE REGEX - INVENTARIO COMPLETO

### Total de regex en pipeline:
- **Regex estáticos**: ~15-20 patrones definidos como variables globales
- **Regex dinámicos**: Múltiples patrones generados en loops (ej: `administradora_patterns` con 7 variantes)

### Fragilidad del sistema de regex:
| Aspecto | Nivel | Impacto |
|---------|-------|---------|
| **Dependencia de layout PDF** | ALTA | PDFs con tablas/columnas rompen extracción |
| **Dependencia de keywords exactos** | ALTA | Variaciones de texto → fallo masivo |
| **Dependencia de formato** | CRÍTICA | 92% de fondos con múltiples errores |

### Overlaps de regex detectados:
1. **monto_minimo ↔ patrimonio_serie**: Ambos buscan patrón `$XXX,XXX,XXX` → confusión
2. **administradora ↔ texto genérico**: Regex captura fragmentos de frases aleatorias

---

## INVARIANTES ETL VIOLADOS

### ✅ Invariante respetado:
- **Campo faltante = NaN explícito** (NO defaults hardcodeados)

### ❌ Invariantes violados:

1. **Un campo = una fuente de verdad**
   - `monto_minimo` captura valor de `patrimonio_serie`
   - `administradora` captura fragmentos de texto no relacionados

2. **Patrimonio Fondo ≥ Patrimonio Serie**
   - Imposible validar: 12/13 fondos con `patrimonio_fondo = NaN`

3. **Inversión Mínima << Patrimonio Serie**
   - Fondos 8088 y 9609: `inv_minima = patrimonio_serie` (violación total)

---

## CAMPOS CON EXTRACCIÓN CORRECTA (para contraste)

| Campo | Fondos OK | Razón del éxito |
|-------|-----------|-----------------|
| **TAC** | 11/13 (85%) | Formato muy consistente - "TAC Serie (IVA incluido) X.XX%" |
| **TAC Industria** | 13/13 (100%) | Estandarizado por regulación CMF |
| **Horizonte inversión** | 12/13 (92%) | Valores limitados (Corto/Mediano/Largo) - fácil normalizar |
| **Patrimonio Serie** | 11/13 (85%) | SIEMPRE presente en PDFs - regex robusto |

---

## HALLAZGOS CLAVE DE CROSS-REFERENCIA PDF ↔ EXCEL

### 1. ADMINISTRADOR
- **PDF 8043**: "BANCHILE ADMINISTRADORA GENERAL DE FONDOS S.A."
- **Excel generado**: "por cualquier entidad bancaria. Banchile Administradora General de Fondos"
- **Diagnóstico**: Regex captura texto de frase circundante

### 2. TOLERANCIA AL RIESGO
- **PDF 10198**: "Tolerancia al Riesgo: Bajo"
- **Excel generado**: `NaN`
- **Diagnóstico**: Layout de tabla/recuadro rompe regex lineal

### 3. PATRIMONIO FONDO
- **PDF 10198**: Solo tiene "Patrimonio Serie: 384062533"
- **Excel generado**: `patrimonio_fondo = NaN`
- **Diagnóstico**: Campo NO existe en mayoría de PDFs - error de diseño

### 4. INVERSIÓN MÍNIMA
- **PDF 8088**: "Monto Mínimo: No tiene"
- **Excel generado**: `$88,693,885` (= Patrimonio Serie)
- **Diagnóstico**: Regex confunde campos - captura valor incorrecto

### 5. TIEMPO RESCATE
- **PDF 8043**: "Plazo Rescates: Dentro de un plazo no mayor a 10 días corridos"
- **Excel generado**: `NaN`
- **Diagnóstico**: No hay función dedicada - búsqueda ad-hoc falla

---

## CAUSAS RAÍZ DOCUMENTADAS

### Nivel 1: Diseño de regex
- Patrones demasiado ambiguos
- No validación de contexto
- No diferenciación entre campos similares

### Nivel 2: Arquitectura de extracción
- Asume estructura de línea única (falla con tablas/columnas)
- No manejo de PDFs con layout complejo
- Falta de funciones dedicadas para campos críticos

### Nivel 3: Validación y logging
- Validaciones post-asignación (inútiles)
- Fallas silenciosas sin warning
- No distinción entre "regex falló" vs "campo ausente"

---

## ARCHIVOS GENERADOS

1. **ERRORES_EXTRACCION_REAL.json** (completo)
   - 48 errores documentados con ejemplos
   - Análisis de código fuente línea por línea
   - Causas raíz identificadas
   - Validaciones sugeridas
   - Invariantes ETL violados

2. **RESUMEN_AUDITORIA.md** (este documento)
   - Resumen ejecutivo
   - Top 5 campos problemáticos
   - Hallazgos de cross-referencia PDF ↔ Excel

---

## CONCLUSIÓN

**Estado del pipeline**: CRÍTICO

- **100% de fondos** con errores de extracción
- **92% de fondos** con administradora incorrecta/faltante
- **92% de fondos** sin patrimonio del fondo
- **77% de fondos** con inversión mínima incorrecta

**Causa principal**: 
- Regex frágiles dependientes de layout PDF exacto
- Falta de validación cruzada entre campos
- Ausencia de manejo de PDFs con formato tabular

**Acción requerida**:
1. Rediseñar regex con validación de contexto
2. Implementar extracción table-aware (detectar tablas en PDF)
3. Agregar validaciones pre-asignación
4. Logging exhaustivo de fallos de regex

---

**Generado por**: Claude Sonnet 4.5 (ETL Auditor Agent)  
**Fecha**: 2026-01-13  
**Método**: Análisis exhaustivo Excel ↔ PDF + Code review

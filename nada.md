1.1 Crear función _normalize_ocr_text()

1.1.1 Detectar patrón de letras repetidas (ej: AAAAdddd → Ad)
1.1.2 Implementar regex ([A-Za-záéíóúñ])\1{3,} para deduplicar
1.1.3 Manejar casos mixtos (mayúsculas/minúsculas)
1.2 Integrar normalización en el flujo

1.2.1 Llamar _normalize_ocr_text() al inicio de extract_data_with_structure()
1.2.2 Aplicar sobre full_text antes de cualquier extracción
1.2.3 Impacto: 34.4% de PDFs con texto corrupto
ETAPA 2: EXTRACCIÓN ADMINISTRADORA (Prioridad: ALTA - 92% error actual)
2.1 Reescribir _extract_administradora_v2() → _extract_administradora_v3()

2.2 Estrategia 1: Formato Tabular (77% de casos)

2.2.1 Detectar header Administradora RUN Moneda Patrimonio
2.2.2 Capturar líneas siguientes hasta encontrar S.A. o AGF
2.2.3 Concatenar partes fragmentadas (40% en 2 líneas, 10% en 3+)
2.2.4 Limpiar texto intercalado:
Remover RUN (4-6 dígitos)
Remover moneda (CLP/USD/UF)
Remover patrimonio ($X.XXX.XXX)
Remover serie y monto mínimo
2.3 Estrategia 2: Formato con dos puntos (11% de casos)

2.3.1 Buscar Administradora: o Administradora :
2.3.2 Usar re.DOTALL para captura multi-línea
2.3.3 Capturar hasta S.A. o AGF
2.4 Estrategia 3: Formato sin dos puntos (12% de casos)

2.4.1 Buscar Administradora seguido de nombre en mayúsculas
2.4.2 Aplicar misma lógica de captura multi-línea
2.5 Validación y limpieza final

2.5.1 Verificar que contiene "ADMINISTRADORA" o "FONDOS"
2.5.2 Verificar longitud mínima (>15 caracteres)
2.5.3 Normalizar espacios múltiples
ETAPA 3: EXTRACCIÓN TIEMPO DE RESCATE (Prioridad: MEDIA)
3.1 Reescribir _extract_tiempo_rescate_v2() → _extract_tiempo_rescate_v3()

3.2 Paso 1: Captura de contexto amplio

3.2.1 Buscar Plazo Rescates?: con re.IGNORECASE | re.DOTALL
3.2.2 Capturar 300 caracteres de contexto
3.2.3 Normalizar \n → (espacio)
3.3 Paso 2: Implementar todos los patterns de variantes

3.3.1 "Dentro de un plazo no mayor a/de X días" (11 PDFs)
3.3.2 "Se hará dentro de un plazo no mayor" (2 PDFs)
3.3.3 "A más tardar X días" (6 PDFs)
3.3.4 "Hasta X días" (25 PDFs)
3.3.5 "Máximo X días" (parte de los 36 "otro")
3.3.6 "X días corridos/hábiles" directo (46 PDFs)
3.3.7 "X DÍAS CORRIDOS" mayúsculas
3.3.8 "X días hábiles bancarios"
3.4 Paso 3: Normalización de salida

3.4.1 Extraer número de días
3.4.2 Normalizar tipo: "corridos", "hábiles", "hábiles bancarios"
3.4.3 Formato estándar: "X días {tipo}"
ETAPA 4: EXTRACCIÓN HORIZONTE DE INVERSIÓN (Prioridad: MEDIA-BAJA)
4.1 Reescribir _extract_horizonte_v2() → _extract_horizonte_v3()

4.2 Paso 1: Captura con lookahead

4.2.1 Definir campos siguientes: Duración|Uso de los|Beneficios|Tolerancia|Plazo|Rescate
4.2.2 Usar lookahead (?=\s*(?:campo1|campo2|...)) para detener captura
4.2.3 Detener también en . o fin de texto
4.3 Paso 2: Clasificación por keywords

4.3.1 "largo" + "mediano" → "Mediano y Largo Plazo"
4.3.2 Solo "largo" → "Largo Plazo"
4.3.3 "mediano" + "corto" → "Corto y Mediano Plazo"
4.3.4 Solo "mediano" → "Mediano Plazo"
4.3.5 Solo "corto" → "Corto Plazo"
4.4 Paso 3: Conversión de formatos numéricos

4.4.1 "Desde X años" → clasificar por rango:
≤1 año → Corto Plazo
1-3 años → Mediano Plazo
3 años → Largo Plazo

4.4.2 "Desde X meses" → convertir a meses y clasificar
4.4.3 "Desde X días" → convertir a meses (÷30) y clasificar
ETAPA 5: INTEGRACIÓN Y PRUEBAS
5.1 Actualizar llamadas en extract_data_with_structure()

5.1.1 Reemplazar llamada a _extract_administradora_v2 por _extract_administradora_v3
5.1.2 Reemplazar llamada a _extract_tiempo_rescate_v2 por _extract_tiempo_rescate_v3
5.1.3 Reemplazar llamada a función horizonte por _extract_horizonte_v3
5.2 Ejecutar pipeline completa sobre 131 PDFs

5.2.1 Ejecutar main.py
5.2.2 Verificar mejoras en tasas de extracción
5.2.3 Comparar resultados antes/después
5.3 Ajustes finos

5.3.1 Identificar casos que siguen fallando
5.3.2 Ajustar patterns según resultados
5.3.3 Re-ejecutar hasta alcanzar >90% éxito
RESUMEN DE IMPACTO ESPERADO
Campo	Éxito Actual	Éxito Esperado
Administradora	~8%	>85%
Tiempo Rescate	~50%	>90%
Horizonte	~85%	>95%

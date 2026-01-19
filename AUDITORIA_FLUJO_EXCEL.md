# AUDITORÍA EXHAUSTIVA DEL PIPELINE DE EXTRACCIÓN DE FONDOS MUTUOS

**Fecha actualización**: 2026-01-19
**Estado actual del pipeline**: Funcional con mejoras pendientes
**Versión**: 2.0 (Revisión crítica aplicada)

---

## RESUMEN DE ESTADO ACTUAL

| Campo | Precisión | Fallos Identificados |
|-------|-----------|----------------------|
| Administradora | 100% (54/54) | - |
| Tiempo Rescate | 96.3% (52/54) | 10727, 8949 |
| Patrimonio Serie | 87.0% (47/54) | 10141, 10225, 10607, 8074, 8076, 9095, 9699 |
| Moneda | 98.1% (53/54) | 9095 |
| Horizonte Inversión | 100% (54/54) | - |

**ALERTA**: Los PDFs listados como fallos no están disponibles en `data/pdfs/`. Esto requiere verificación antes de implementar soluciones.

---

## PROBLEMAS CONCEPTUALES IDENTIFICADOS

### 1. Falta de Validación de Datos Previos
Los fallos reportados en `validation_results.txt` pueden ser:
- Errores reales de extracción
- Falsos positivos por nombres de archivo incorrectos
- Problemas en el pipeline de descarga/almacenamiento

**Acción requerida**: Verificar existencia real de PDFs antes de implementar soluciones.

### 2. Ambigüedad en Valores Nulos
Actualmente `None` puede significar:
- Error en extracción
- Dato no existe en el PDF
- Fondo interno sin patrimonio público
- Serie nueva sin operaciones

**Acción requerida**: Implementar sistema de clasificación explícito.

### 3. Falta de Metadatos de Extracción
No se almacena:
- Qué patrón se usó para extraer cada campo
- Nivel de confianza de la extracción
- Página donde se encontró la información
- Versión del extractor usado

---

## FASE 1: PREPARACIÓN (CRÍTICO)

### TAREA 0.1: Verificar PDFs Faltantes
**Prioridad**: CRÍTICA
**Antes de cualquier implementación**

```python
import os
from pathlib import Path

def verificar_pdfs_faltantes():
    """Verificar si los PDFs reportados como fallos existen realmente"""

    pdfs_reportados_fallos = {
        'tiempo_rescate': ['10727', '8949'],
        'patrimonio_serie': ['10141', '10225', '10607', '8074', '8076', '9095', '9699'],
        'moneda': ['9095']
    }

    directorio_pdfs = Path('data/pdfs')
    pdfs_existentes = {f.stem.split('_')[0] for f in directorio_pdfs.glob('*.pdf')}

    reporte = {
        'existentes': [],
        'faltantes': [],
        'posibles_errores_nombres': []
    }

    for campo, ids in pdfs_reportados_fallos.items():
        for pdf_id in ids:
            if pdf_id in pdfs_existentes:
                reporte['existentes'].append((campo, pdf_id))
            else:
                # Buscar nombres similares
                similares = [p for p in pdfs_existentes if pdf_id in p or p in pdf_id]
                if similares:
                    reporte['posibles_errores_nombres'].append((campo, pdf_id, similares))
                else:
                    reporte['faltantes'].append((campo, pdf_id))

    return reporte
```

### TAREA 0.2: Crear Dataset Gold Standard
**Prioridad**: CRÍTICA

```python
# Estructura para dataset de validación manual
GOLD_STANDARD = {
    '8077': {
        'administradora': 'Santander Asset Management S.A.',
        'tiempo_rescate': {'valor': 10, 'tipo': 'corridos'},
        'patrimonio_serie': {'valor': None, 'tipo': 'internal_fund', 'razon': 'aportes_efectuados'},
        'moneda': 'CLP',
        'horizonte_inversion': 'Corto Plazo'
    },
    '8238': {
        'administradora': 'Scotia Administradora General de Fondos Chile S.A.',
        'tiempo_rescate': {'valor': 10, 'tipo': 'corridos'},
        'patrimonio_serie': {'valor': 214624733, 'tipo': 'numeric', 'moneda': 'USD'},
        'moneda': 'USD',
        'horizonte_inversion': 'Mediano Plazo'
    },
    # Agregar 10-15 PDFs más con casos límite
}
```

### TAREA 0.3: Implementar Sistema de Logging Estructurado
**Prioridad**: CRÍTICA

```python
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Optional
import json

@dataclass
class ExtractionMetadata:
    pdf_id: str
    campo: str
    valor: Any
    patron_usado: str
    confianza: float
    pagina: int
    timestamp: datetime
    administradora: str
    version_extractor: str

    def to_dict(self):
        return {
            'pdf_id': self.pdf_id,
            'campo': self.campo,
            'valor': self.valor,
            'patron_usado': self.patron_usado,
            'confianza': self.confianza,
            'pagina': self.pagina,
            'timestamp': self.timestamp.isoformat(),
            'administradora': self.administradora,
            'version_extractor': self.version_extractor
        }

class ExtractionLogger:
    def __init__(self, log_file='extraction_debug.log'):
        self.logger = logging.getLogger('extraction')
        self.logger.setLevel(logging.DEBUG)

        # Handler para archivo JSON estructurado
        json_handler = logging.FileHandler(f'{log_file}.jsonl')
        json_handler.setLevel(logging.INFO)

        # Handler para consola (errores)
        console_handler = logging.StreamHandler()
        console_handler.setLevel(logging.WARNING)

        self.logger.addHandler(json_handler)
        self.logger.addHandler(console_handler)

    def log_extraction(self, metadata: ExtractionMetadata):
        self.logger.info(json.dumps(metadata.to_dict()))

    def log_error(self, pdf_id: str, campo: str, error: str, contexto: dict = None):
        self.logger.error(json.dumps({
            'type': 'error',
            'pdf_id': pdf_id,
            'campo': campo,
            'error': error,
            'contexto': contexto or {},
            'timestamp': datetime.now().isoformat()
        }))
```

### TAREA 0.4: Definir Schema con Metadatos
**Prioridad**: CRÍTICA

```python
from enum import Enum
from typing import Optional, Union
from dataclasses import dataclass

class PatrimonioTipo(Enum):
    NUMERIC = "numeric"           # Valor numérico extraído
    INTERNAL_FUND = "internal"    # Fondo interno sin patrimonio público
    NEW_SERIES = "new_series"     # Serie nueva sin operaciones
    NOT_FOUND = "not_found"       # No se encontró en el PDF
    EXTRACTION_ERROR = "error"    # Error durante extracción

class DiaTipo(Enum):
    CORRIDOS = "corridos"
    HABILES = "habiles"
    HABILES_BANCARIOS = "habiles_bancarios"

@dataclass
class PatrimonioResult:
    valor: Optional[float]
    tipo: PatrimonioTipo
    moneda: Optional[str]
    razon: Optional[str] = None  # Para casos especiales
    confianza: float = 1.0

@dataclass
class TiempoRescateResult:
    valor: int
    tipo_dias: DiaTipo
    texto_original: str
    confianza: float = 1.0

@dataclass
class ExtractionResult:
    pdf_id: str
    administradora: Optional[str]
    tiempo_rescate: Optional[TiempoRescateResult]
    patrimonio_serie: Optional[PatrimonioResult]
    moneda: Optional[str]
    horizonte_inversion: Optional[str]
    metadata: dict  # Información adicional de extracción
```

---

## FASE 2: EXTRACTORES (ALTA PRIORIDAD)

### TAREA 1.1: Patrón Unificado para Tiempo Rescate
**Prioridad**: ALTA
**Mejora sobre versión anterior**: Un solo patrón robusto en lugar de múltiples frágiles

```python
import re
from typing import Optional, Tuple

class TiempoRescateExtractor:
    """Extractor robusto para tiempo de rescate"""

    # Patrón unificado que cubre todas las variantes
    PATRON_PRINCIPAL = re.compile(
        r'(?:hasta|m[aá]ximo|no\s+mayor\s+a?|dentro\s+de\s+(?:un\s+)?plazo\s+(?:m[aá]ximo\s+de\s+)?)?'
        r'(\d{1,3})\s*'
        r'd[ií]as?\s*'
        r'(corridos?|h[aá]biles?(?:\s*bancarios?)?)?',
        re.IGNORECASE
    )

    # Patrones de fallback
    PATRON_SOLO_NUMERO = re.compile(r'(\d{1,2})\s*(?:D[IÍ]AS?|DIAS?)\s*(CORRIDOS?)?', re.IGNORECASE)

    def extraer(self, texto: str) -> Optional[TiempoRescateResult]:
        """Extrae tiempo de rescate del texto"""

        # Buscar en contexto de "rescate" o "plazo"
        contexto = self._buscar_contexto(texto)
        if not contexto:
            return None

        # Intentar patrón principal
        match = self.PATRON_PRINCIPAL.search(contexto)
        if match:
            return self._procesar_match(match, confianza=1.0)

        # Fallback: patrón simple
        match = self.PATRON_SOLO_NUMERO.search(contexto)
        if match:
            return self._procesar_match(match, confianza=0.8)

        return None

    def _buscar_contexto(self, texto: str) -> Optional[str]:
        """Busca sección relevante del texto"""
        patrones_contexto = [
            r'(?:plazo\s+(?:de\s+)?rescate[s]?|rescate[s]?)[:\s]*(.{0,100})',
            r'(?:tiempo\s+(?:de\s+)?rescate)[:\s]*(.{0,100})',
        ]

        for patron in patrones_contexto:
            match = re.search(patron, texto, re.IGNORECASE)
            if match:
                return match.group(0)

        return texto[:2000]  # Primeros 2000 caracteres como fallback

    def _procesar_match(self, match, confianza: float) -> TiempoRescateResult:
        """Procesa el match y retorna resultado estructurado"""
        valor = int(match.group(1))
        tipo_texto = match.group(2) if len(match.groups()) > 1 else None

        if tipo_texto:
            tipo_lower = tipo_texto.lower()
            if 'bancario' in tipo_lower:
                tipo = DiaTipo.HABILES_BANCARIOS
            elif 'habil' in tipo_lower or 'hábil' in tipo_lower:
                tipo = DiaTipo.HABILES
            else:
                tipo = DiaTipo.CORRIDOS
        else:
            tipo = DiaTipo.CORRIDOS  # Default

        return TiempoRescateResult(
            valor=valor,
            tipo_dias=tipo,
            texto_original=match.group(0),
            confianza=confianza
        )
```

### TAREA 2.1: Clasificador de Patrimonios Especiales
**Prioridad**: ALTA
**Mejora**: Clasificación explícita en lugar de None ambiguo

```python
class PatrimonioExtractor:
    """Extractor con clasificación de casos especiales"""

    # Indicadores de fondos internos
    INDICADORES_INTERNO = [
        r'aportes\s+efectuados\s+por\s+cuenta\s+y\s+riesgo',
        r'por\s+cuenta\s+(?:y\s+riesgo\s+)?del\s+inversionista',
        r'fondo\s+(?:de\s+)?uso\s+interno',
    ]

    # Indicadores de series nuevas
    INDICADORES_NUEVA = [
        r'en\s+proceso\s+de\s+inscripci[oó]n',
        r'sin\s+operaciones',
        r'serie\s+nueva',
        r'a\s+partir\s+de\s+\d{4}',
        r'pr[oó]ximamente',
    ]

    # Patrones de extracción de valor
    PATRONES_VALOR = [
        (r'patrimonio\s+serie[:\s]*\$?\s*([\d.,]+)', 'CLP'),
        (r'patrimonio\s+serie[:\s]*USD\s*([\d.,]+)', 'USD'),
        (r'patrimonio\s+serie[:\s]*([\d.,]+)\s*(?:pesos|clp)', 'CLP'),
        (r'\$\s*([\d.,]+(?:\.\d{3})+)', 'CLP'),  # Formato $1.234.567
        (r'USD\s*([\d.,]+)', 'USD'),
    ]

    def extraer(self, texto: str, paginas: list = None) -> PatrimonioResult:
        """Extrae y clasifica patrimonio de serie"""

        # 1. Verificar si es fondo interno
        for patron in self.INDICADORES_INTERNO:
            if re.search(patron, texto, re.IGNORECASE):
                return PatrimonioResult(
                    valor=None,
                    tipo=PatrimonioTipo.INTERNAL_FUND,
                    moneda=None,
                    razon='aportes_efectuados',
                    confianza=0.95
                )

        # 2. Verificar si es serie nueva
        for patron in self.INDICADORES_NUEVA:
            if re.search(patron, texto, re.IGNORECASE):
                return PatrimonioResult(
                    valor=None,
                    tipo=PatrimonioTipo.NEW_SERIES,
                    moneda=None,
                    razon='serie_nueva',
                    confianza=0.90
                )

        # 3. Intentar extraer valor numérico
        for patron, moneda in self.PATRONES_VALOR:
            match = re.search(patron, texto, re.IGNORECASE)
            if match:
                valor_str = match.group(1)
                valor = self._normalizar_valor(valor_str)
                if valor and valor > 0:
                    return PatrimonioResult(
                        valor=valor,
                        tipo=PatrimonioTipo.NUMERIC,
                        moneda=moneda,
                        confianza=0.95
                    )

        # 4. Intentar extracción por tablas si hay páginas
        if paginas:
            resultado = self._extraer_de_tabla(paginas)
            if resultado:
                return resultado

        # 5. No encontrado
        return PatrimonioResult(
            valor=None,
            tipo=PatrimonioTipo.NOT_FOUND,
            moneda=None,
            razon='no_encontrado',
            confianza=0.0
        )

    def _normalizar_valor(self, valor_str: str) -> Optional[float]:
        """Normaliza string a valor numérico"""
        try:
            # Remover separadores de miles (puntos en formato chileno)
            valor_str = valor_str.replace('.', '').replace(',', '.')
            return float(valor_str)
        except ValueError:
            return None

    def _extraer_de_tabla(self, paginas: list) -> Optional[PatrimonioResult]:
        """Extrae patrimonio de tablas estructuradas"""
        for pagina in paginas:
            tablas = pagina.extract_tables()
            for tabla in tablas:
                for fila in tabla:
                    if any('patrimonio' in str(celda).lower() for celda in fila if celda):
                        for celda in fila:
                            if celda and re.match(r'[\d.,]+', str(celda)):
                                valor = self._normalizar_valor(str(celda))
                                if valor:
                                    return PatrimonioResult(
                                        valor=valor,
                                        tipo=PatrimonioTipo.NUMERIC,
                                        moneda='CLP',  # Inferir moneda del contexto
                                        confianza=0.85
                                    )
        return None
```

### TAREA 2.5: Extracción por Tablas con pdfplumber
**Prioridad**: ALTA

```python
class TableExtractor:
    """Extractor especializado para tablas de PDF"""

    def __init__(self, pdf_path: str):
        self.pdf_path = pdf_path

    def extraer_tabla_caracteristicas(self) -> dict:
        """Extrae la tabla principal de características del fondo"""
        import pdfplumber

        resultados = {}

        with pdfplumber.open(self.pdf_path) as pdf:
            for i, pagina in enumerate(pdf.pages[:2]):  # Solo primeras 2 páginas
                tablas = pagina.extract_tables()

                for tabla in tablas:
                    if self._es_tabla_caracteristicas(tabla):
                        resultados.update(self._parsear_tabla_caracteristicas(tabla))

        return resultados

    def _es_tabla_caracteristicas(self, tabla: list) -> bool:
        """Verifica si la tabla contiene características del fondo"""
        keywords = ['administradora', 'moneda', 'patrimonio', 'rescate', 'run']
        tabla_texto = ' '.join(str(celda).lower() for fila in tabla for celda in fila if celda)
        return any(kw in tabla_texto for kw in keywords)

    def _parsear_tabla_caracteristicas(self, tabla: list) -> dict:
        """Convierte tabla en diccionario de características"""
        resultados = {}

        # Identificar estructura: filas o columnas
        if self._es_formato_filas(tabla):
            for fila in tabla:
                if len(fila) >= 2:
                    key = str(fila[0]).lower().strip() if fila[0] else ''
                    value = str(fila[1]).strip() if fila[1] else ''

                    if 'administradora' in key:
                        resultados['administradora'] = value
                    elif 'moneda' in key:
                        resultados['moneda'] = value
                    elif 'patrimonio' in key and 'serie' in key:
                        resultados['patrimonio_serie'] = value
                    elif 'rescate' in key or 'plazo' in key:
                        resultados['tiempo_rescate'] = value
        else:
            # Formato columnas: encabezados en primera fila
            resultados = self._parsear_formato_columnas(tabla)

        return resultados

    def _es_formato_filas(self, tabla: list) -> bool:
        """Determina si la tabla tiene formato clave-valor por filas"""
        if not tabla or len(tabla) < 2:
            return False

        # Si primera columna tiene labels conocidos
        labels_conocidos = ['administradora', 'moneda', 'patrimonio', 'run', 'serie']
        primera_columna = [str(fila[0]).lower() if fila and fila[0] else '' for fila in tabla]

        return any(label in col for label in labels_conocidos for col in primera_columna)

    def _parsear_formato_columnas(self, tabla: list) -> dict:
        """Parsea tabla con encabezados en primera fila"""
        if len(tabla) < 2:
            return {}

        encabezados = [str(h).lower().strip() if h else '' for h in tabla[0]]
        valores = tabla[1]  # Primera fila de datos

        resultados = {}
        for i, enc in enumerate(encabezados):
            if i < len(valores) and valores[i]:
                if 'administradora' in enc:
                    resultados['administradora'] = str(valores[i])
                elif 'moneda' in enc:
                    resultados['moneda'] = str(valores[i])
                elif 'patrimonio' in enc:
                    resultados['patrimonio_serie'] = str(valores[i])

        return resultados
```

### TAREA 4.2: Sistema de Fallback con Confianza
**Prioridad**: ALTA

```python
from typing import Callable, List, Tuple, Any, Optional
from abc import ABC, abstractmethod

class ExtractionStrategy(ABC):
    """Estrategia base para extracción"""

    @abstractmethod
    def extract(self, texto: str, paginas: list = None) -> Tuple[Any, float]:
        """Retorna (valor, confianza)"""
        pass

class FallbackExtractor:
    """Sistema de extracción con múltiples estrategias y fallback"""

    def __init__(self):
        self.estrategias = {}
        self.logger = ExtractionLogger()

    def registrar_estrategias(self, campo: str, estrategias: List[Tuple[Callable, float]]):
        """
        Registra estrategias para un campo
        estrategias: Lista de (funcion, confianza_base)
        """
        self.estrategias[campo] = estrategias

    def extraer(self, campo: str, texto: str, paginas: list = None,
                umbral_confianza: float = 0.7) -> Tuple[Any, float, str]:
        """
        Extrae campo usando estrategias en orden de prioridad
        Retorna: (valor, confianza_final, estrategia_usada)
        """
        if campo not in self.estrategias:
            raise ValueError(f"Campo no configurado: {campo}")

        for estrategia, confianza_base in self.estrategias[campo]:
            try:
                resultado = estrategia(texto, paginas)

                if resultado is not None:
                    # Calcular confianza final
                    if isinstance(resultado, tuple) and len(resultado) == 2:
                        valor, confianza_estrategia = resultado
                    else:
                        valor = resultado
                        confianza_estrategia = 1.0

                    confianza_final = confianza_base * confianza_estrategia

                    if confianza_final >= umbral_confianza:
                        return valor, confianza_final, estrategia.__name__

            except Exception as e:
                self.logger.log_error(
                    pdf_id='unknown',
                    campo=campo,
                    error=str(e),
                    contexto={'estrategia': estrategia.__name__}
                )
                continue

        return None, 0.0, 'none'

# Configuración del extractor con fallback
def configurar_extractor_fallback() -> FallbackExtractor:
    extractor = FallbackExtractor()

    tiempo_extractor = TiempoRescateExtractor()
    patrimonio_extractor = PatrimonioExtractor()

    extractor.registrar_estrategias('tiempo_rescate', [
        (tiempo_extractor.extraer, 1.0),
        (lambda t, p: extraer_tiempo_tabla(p), 0.9),
        (lambda t, p: extraer_tiempo_seccion(t), 0.7),
    ])

    extractor.registrar_estrategias('patrimonio_serie', [
        (patrimonio_extractor.extraer, 1.0),
        (lambda t, p: extraer_patrimonio_regex(t), 0.85),
        (lambda t, p: extraer_patrimonio_pagina2(p), 0.7),
    ])

    return extractor
```

---

## FASE 3: VALIDACIÓN (MEDIA PRIORIDAD)

### TAREA 3.2: Normalización de Monedas
**Prioridad**: MEDIA

```python
class MonedaNormalizer:
    """Normaliza diferentes representaciones de moneda"""

    MONEDA_MAP = {
        # Pesos chilenos
        'pesos': 'CLP',
        'peso': 'CLP',
        'peso chileno': 'CLP',
        '$': 'CLP',
        'clp': 'CLP',

        # Dólares
        'dolares': 'USD',
        'dólares': 'USD',
        'dolar': 'USD',
        'dólar': 'USD',
        'us$': 'USD',
        'usd': 'USD',

        # UF
        'uf': 'CLF',
        'unidad de fomento': 'CLF',
        'clf': 'CLF',

        # Euro
        'euro': 'EUR',
        'euros': 'EUR',
        'eur': 'EUR',
    }

    @classmethod
    def normalizar(cls, moneda_raw: str) -> str:
        """Normaliza moneda a código ISO"""
        if not moneda_raw:
            return 'UNKNOWN'

        moneda_lower = moneda_raw.lower().strip()
        return cls.MONEDA_MAP.get(moneda_lower, moneda_raw.upper())

    @classmethod
    def es_moneda_valida(cls, moneda: str) -> bool:
        """Verifica si es un código de moneda válido"""
        codigos_validos = {'CLP', 'USD', 'CLF', 'EUR', 'UNKNOWN'}
        return moneda in codigos_validos
```

### TAREA 4.1: Detección de Formato por Administradora
**Prioridad**: MEDIA

```python
from dataclasses import dataclass
from typing import Dict, List

@dataclass
class FormatoAdministradora:
    nombre: str
    patrones_identificacion: List[str]
    formato_tiempo_rescate: str
    formato_patrimonio: str
    usa_mayusculas: bool
    multipagina: bool

class DetectorAdministradora:
    """Detecta administradora y su formato específico"""

    FORMATOS = {
        'santander': FormatoAdministradora(
            nombre='Santander Asset Management S.A.',
            patrones_identificacion=[r'santander\s+asset', r'santander\s+chile'],
            formato_tiempo_rescate='Hasta X días corridos',
            formato_patrimonio='standard',
            usa_mayusculas=False,
            multipagina=False
        ),
        'scotia': FormatoAdministradora(
            nombre='Scotia Administradora General de Fondos Chile S.A.',
            patrones_identificacion=[r'scotia\s+fondos', r'scotiabank', r'scotia\s+administradora'],
            formato_tiempo_rescate='X DÍAS CORRIDOS',
            formato_patrimonio='USD X.XXX.XXX',
            usa_mayusculas=True,
            multipagina=False
        ),
        'larrainvial': FormatoAdministradora(
            nombre='LarrainVial Asset Management',
            patrones_identificacion=[r'larrain\s*vial', r'lv\s+asset'],
            formato_tiempo_rescate='X días corridos',
            formato_patrimonio='$X.XXX.XXX.XXX',
            usa_mayusculas=False,
            multipagina=False
        ),
        'bci': FormatoAdministradora(
            nombre='BCI Asset Management',
            patrones_identificacion=[r'bci\s+asset', r'bci\s+corredor', r'bci\s+administradora'],
            formato_tiempo_rescate='Hasta X días corridos',
            formato_patrimonio='standard',
            usa_mayusculas=False,
            multipagina=False
        ),
        'security': FormatoAdministradora(
            nombre='Security Administradora General de Fondos S.A.',
            patrones_identificacion=[r'security\s+administradora'],
            formato_tiempo_rescate='X DIAS CORRIDOS',
            formato_patrimonio='variable',
            usa_mayusculas=True,
            multipagina=False
        ),
        'banchile': FormatoAdministradora(
            nombre='Banchile Administradora General de Fondos S.A.',
            patrones_identificacion=[r'banchile\s+administradora'],
            formato_tiempo_rescate='Dentro de un plazo no mayor a X días',
            formato_patrimonio='distribuido',
            usa_mayusculas=False,
            multipagina=True
        ),
        'penta': FormatoAdministradora(
            nombre='Penta Administradora General de Fondos S.A.',
            patrones_identificacion=[r'penta\s+administradora'],
            formato_tiempo_rescate='Dentro de un plazo máximo de X días hábiles',
            formato_patrimonio='antiguo',
            usa_mayusculas=False,
            multipagina=False
        ),
        'itau': FormatoAdministradora(
            nombre='Itaú Asset Management',
            patrones_identificacion=[r'ita[uú]\s+asset', r'ita[uú]\s+chile', r'ita[uú]\s+administradora'],
            formato_tiempo_rescate='Máximo X días corridos',
            formato_patrimonio='tabla_compleja',
            usa_mayusculas=False,
            multipagina=False
        ),
        'sura': FormatoAdministradora(
            nombre='SURA Asset Management',
            patrones_identificacion=[r'sura\s+asset', r'sura\s+administradora'],
            formato_tiempo_rescate='X días corridos',
            formato_patrimonio='seccion_separada',
            usa_mayusculas=False,
            multipagina=False
        ),
    }

    @classmethod
    def detectar(cls, texto: str) -> Tuple[str, FormatoAdministradora]:
        """
        Detecta administradora del texto
        Retorna: (codigo, formato)
        """
        texto_lower = texto.lower()

        for codigo, formato in cls.FORMATOS.items():
            for patron in formato.patrones_identificacion:
                if re.search(patron, texto_lower):
                    return codigo, formato

        return 'desconocido', None
```

### TAREA 4.4: Validación de Coherencia Avanzada
**Prioridad**: MEDIA

```python
from typing import List, Tuple

class CoherenceValidator:
    """Validador de coherencia entre campos extraídos"""

    def __init__(self):
        self.rules = [
            self._validate_moneda_patrimonio,
            self._validate_tiempo_rescate_range,
            self._validate_admin_formato,
            self._validate_patrimonio_positivo,
        ]

    def validar(self, datos: ExtractionResult) -> List[Tuple[str, str]]:
        """
        Valida coherencia de datos extraídos
        Retorna: Lista de (regla, mensaje_error)
        """
        errores = []

        for rule in self.rules:
            resultado = rule(datos)
            if resultado:
                errores.append(resultado)

        return errores

    def _validate_moneda_patrimonio(self, datos: ExtractionResult) -> Optional[Tuple[str, str]]:
        """Verifica consistencia entre moneda y formato de patrimonio"""
        if not datos.moneda or not datos.patrimonio_serie:
            return None

        moneda = datos.moneda
        patrimonio = datos.patrimonio_serie

        if patrimonio.tipo != PatrimonioTipo.NUMERIC:
            return None

        # USD no debería tener símbolo peso en texto original
        if moneda == 'USD' and patrimonio.moneda == 'CLP':
            return ('moneda_patrimonio',
                    f"Moneda declarada USD pero patrimonio extraído en CLP")

        if moneda == 'CLP' and patrimonio.moneda == 'USD':
            return ('moneda_patrimonio',
                    f"Moneda declarada CLP pero patrimonio extraído en USD")

        return None

    def _validate_tiempo_rescate_range(self, datos: ExtractionResult) -> Optional[Tuple[str, str]]:
        """Verifica que tiempo rescate esté en rango válido"""
        if not datos.tiempo_rescate:
            return None

        valor = datos.tiempo_rescate.valor

        if valor < 1:
            return ('tiempo_rescate_range', f"Tiempo rescate menor a 1 día: {valor}")

        if valor > 30:
            return ('tiempo_rescate_range', f"Tiempo rescate inusualmente alto: {valor} días")

        return None

    def _validate_admin_formato(self, datos: ExtractionResult) -> Optional[Tuple[str, str]]:
        """Verifica coherencia entre administradora y formato detectado"""
        # Implementar validación específica por administradora
        return None

    def _validate_patrimonio_positivo(self, datos: ExtractionResult) -> Optional[Tuple[str, str]]:
        """Verifica que patrimonio numérico sea positivo"""
        if not datos.patrimonio_serie:
            return None

        if datos.patrimonio_serie.tipo == PatrimonioTipo.NUMERIC:
            if datos.patrimonio_serie.valor <= 0:
                return ('patrimonio_positivo',
                        f"Patrimonio no puede ser negativo o cero: {datos.patrimonio_serie.valor}")

        return None
```

---

## FASE 4: OPTIMIZACIÓN (BAJA PRIORIDAD)

### TAREA 4.3: Logging Detallado (Expandido)
Ya implementado en TAREA 0.3

### TAREA 1.2: Normalizar Días Hábiles/Corridos
**Prioridad**: BAJA

```python
class DiasNormalizer:
    """Normaliza y convierte entre tipos de días"""

    # Factor de conversión aproximado
    FACTOR_HABILES_A_CORRIDOS = 1.4  # 5 hábiles ≈ 7 corridos

    @classmethod
    def normalizar_a_corridos(cls, valor: int, tipo: DiaTipo) -> int:
        """Convierte días hábiles a corridos para comparación"""
        if tipo == DiaTipo.CORRIDOS:
            return valor

        return int(valor * cls.FACTOR_HABILES_A_CORRIDOS)

    @classmethod
    def formatear_display(cls, resultado: TiempoRescateResult) -> str:
        """Formatea para display"""
        tipo_str = {
            DiaTipo.CORRIDOS: 'días corridos',
            DiaTipo.HABILES: 'días hábiles',
            DiaTipo.HABILES_BANCARIOS: 'días hábiles bancarios'
        }

        return f"{resultado.valor} {tipo_str.get(resultado.tipo_dias, 'días')}"
```

---

## GESTIÓN DE ERRORES

```python
class ExtractionError(Exception):
    """Base exception for extraction errors"""
    pass

class PatternNotFoundError(ExtractionError):
    """When no pattern matches"""
    def __init__(self, campo: str, patrones_intentados: List[str]):
        self.campo = campo
        self.patrones_intentados = patrones_intentados
        super().__init__(f"No se encontró patrón para {campo}")

class AmbiguousExtractionError(ExtractionError):
    """When multiple patterns match with similar confidence"""
    def __init__(self, campo: str, resultados: List[Tuple[Any, float]]):
        self.campo = campo
        self.resultados = resultados
        super().__init__(f"Extracción ambigua para {campo}: {len(resultados)} resultados")

class CoherenceError(ExtractionError):
    """When extracted data fails coherence checks"""
    def __init__(self, errores: List[Tuple[str, str]]):
        self.errores = errores
        super().__init__(f"Errores de coherencia: {errores}")
```

---

## CHECKLIST DE IMPLEMENTACIÓN REVISADO

### FASE 1: PREPARACIÓN (Crítico)
```
[ ] 0.1 - Verificar existencia real de PDFs faltantes
[ ] 0.2 - Crear dataset gold standard (10-15 PDFs)
[ ] 0.3 - Implementar sistema de logging estructurado
[ ] 0.4 - Definir schema completo con metadatos
```

### FASE 2: EXTRACTORES (Alta Prioridad)
```
[ ] 1.1 - Patrón unificado tiempo rescate
[ ] 2.1 - Clasificador patrimonios especiales
[ ] 2.5 - Extracción por tablas pdfplumber
[ ] 4.2 - Sistema fallback con confianza
```

### FASE 3: VALIDACIÓN (Media Prioridad)
```
[ ] 3.2 - Normalización de monedas
[ ] 4.1 - Detección formato por administradora
[ ] 4.4 - Validación coherencia avanzada
```

### FASE 4: OPTIMIZACIÓN (Baja Prioridad)
```
[ ] 1.2 - Normalización días hábiles/corridos
[ ] 2.2 - Patrón específico USD
[ ] 2.3 - Patrón específico CLP
[ ] 2.4 - Detección series nuevas
[ ] 3.1 - Formato Fondo de Inversión
```

---

## MÉTRICAS DE ÉXITO

### Objetivos Post-Implementación
| Campo | Actual | Objetivo |
|-------|--------|----------|
| Administradora | 100% | 100% |
| Tiempo Rescate | 96.3% | 99%+ |
| Patrimonio Serie | 87.0% | 95%+ |
| Moneda | 98.1% | 99%+ |
| Horizonte Inversión | 100% | 100% |

### KPIs de Calidad
- **Cobertura**: % de campos extraídos (no None/error)
- **Precisión**: % de campos correctos vs gold standard
- **Confianza promedio**: Promedio de scores de confianza
- **Tasa de errores**: % de excepciones durante extracción

---

**Documento actualizado**: 2026-01-19
**Versión**: 2.0 (Con revisión crítica)
**Total de tareas**: 17 (reorganizadas en 4 fases)
**PDFs revisados**: 15+ de 52 disponibles
**Administradoras documentadas**: 9

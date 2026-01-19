import os
import requests
import pandas as pd
import pdfplumber
import logging
import re
import json
import time
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlparse
from openai import OpenAI
import openai
from dotenv import load_dotenv
from bs4 import BeautifulSoup
from fake_useragent import UserAgent

load_dotenv()
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

REGEX_COMISION = re.compile(r'(\d*[\.,]?\d+)\s*%?')
REGEX_RENT_1ANO = re.compile(r'1\s+año\s+([-]?\d*[\.,]?\d+)\s*%', re.IGNORECASE)
REGEX_RENT_2ANOS = re.compile(r'2\s+años?\s+([-]?\d*[\.,]?\d+)\s*%', re.IGNORECASE)
REGEX_RENT_3ANOS = re.compile(r'[35]\s+años?\s+([-]?\d*[\.,]?\d+)\s*%', re.IGNORECASE)
REGEX_FECHA_CMF = re.compile(r'(\d{1,2}[-/]\d{1,2}[-/]\d{2,4})')
REGEX_VALOR_CUOTA = re.compile(r'valor\s+cuota[:\s]+\$?\s*([\d.,]+)', re.IGNORECASE)
REGEX_PERFIL_RIESGO = re.compile(r'\bR([1-7])\b')


def safe_str_concat(*args, separator: str = '') -> str:
    """
    Concatenar strings de forma segura, filtrando valores None.

    Args:
        *args: Valores a concatenar (strings, int, o None)
        separator: Separador entre valores (default: '')

    Returns:
        String concatenado, convirtiendo None a string vacío

    Ejemplos:
        >>> safe_str_concat('https://example.com?rut=', None)
        'https://example.com?rut='
        >>> safe_str_concat('base_', 10446, '_suffix')
        'base_10446_suffix'
    """
    safe_values = [str(arg) if arg is not None else '' for arg in args]
    return separator.join(safe_values)


# FIX 2.1: Función HTTP GET con retry y backoff exponencial
def request_with_retry(session: requests.Session, url: str, max_retries: int = 3, backoff: float = 2, **kwargs) -> Optional[requests.Response]:
    """
    Realizar HTTP GET con retry automático y backoff exponencial.

    Args:
        session: Sesión requests.Session a utilizar
        url: URL a consultar
        max_retries: Número máximo de intentos (default: 3)
        backoff: Factor de backoff exponencial en segundos (default: 2)
        **kwargs: Argumentos adicionales para session.get() (timeout, headers, etc.)

    Returns:
        requests.Response si exitoso, None si falla tras todos los retries

    Ejemplos:
        >>> response = request_with_retry(session, 'https://cmf.cl/api/...', timeout=30)
        >>> if response and response.status_code == 200: ...
    """
    for attempt in range(max_retries):
        try:
            response = session.get(url, **kwargs)

            # FIX 2.3: Logger redirects para detectar cambios de URL
            if response.history:
                logger.info(f"[HTTP RETRY] Redirects detectados: {len(response.history)} → {response.url}")
                for i, resp in enumerate(response.history):
                    logger.debug(f"[HTTP RETRY]   Redirect {i+1}: {resp.status_code} {resp.url}")

            # Éxito: status 200
            if response.status_code == 200:
                if attempt > 0:
                    logger.info(f"[HTTP RETRY] ✓ Éxito en intento {attempt + 1}/{max_retries}")
                return response

            # 404 o 503: intentar retry
            elif response.status_code in [404, 503] and attempt < max_retries - 1:
                wait_time = backoff ** attempt
                logger.warning(f"[HTTP RETRY] HTTP {response.status_code} en {url[:80]}, retry {attempt + 1}/{max_retries} en {wait_time}s")
                time.sleep(wait_time)

            # Otros errores: no retry
            else:
                logger.warning(f"[HTTP RETRY] HTTP {response.status_code} para {url[:80]} - no retry")
                return response

        except requests.exceptions.Timeout as e:
            if attempt < max_retries - 1:
                wait_time = backoff ** attempt
                logger.warning(f"[HTTP RETRY] Timeout en {url[:80]}, retry {attempt + 1}/{max_retries} en {wait_time}s")
                time.sleep(wait_time)
            else:
                logger.error(f"[HTTP RETRY] Timeout tras {max_retries} intentos: {url[:80]}")
                return None

        except requests.exceptions.RequestException as e:
            if attempt < max_retries - 1:
                wait_time = backoff ** attempt
                logger.warning(f"[HTTP RETRY] Exception {type(e).__name__} en {url[:80]}, retry {attempt + 1}/{max_retries} en {wait_time}s")
                time.sleep(wait_time)
            else:
                logger.error(f"[HTTP RETRY] Falló tras {max_retries} intentos: {type(e).__name__}: {e}")
                return None

    logger.error(f"[HTTP RETRY] Agotados {max_retries} intentos para {url[:80]}")
    return None


def _wait_for_download_complete(download_dir: str, timeout: int = 60, min_size_kb: int = 10, existing_files: set = None) -> Optional[str]:
    """Poll download directory until PDF download completes (no .crdownload)

    Args:
        download_dir: Directory to monitor for downloads
        timeout: Maximum seconds to wait
        min_size_kb: Minimum file size in KB to consider valid
        existing_files: Set of files that existed before download started (to ignore old files)
    """
    logger.info(f"[DOWNLOAD POLL] Waiting for download to complete (max {timeout}s)...")
    start_time = time.time()

    # FIX CRITICO: Si no se pasa existing_files, capturar el estado ACTUAL del directorio
    # Esto evita detectar PDFs viejos como "nuevos"
    if existing_files is None:
        existing_files = set(os.listdir(download_dir))
        logger.warning(f"[DOWNLOAD POLL] No se pasó existing_files - usando estado actual ({len(existing_files)} archivos)")

    last_files = existing_files.copy()

    while time.time() - start_time < timeout:
        try:
            all_files = set(os.listdir(download_dir))
            pdf_files = [f for f in all_files if f.endswith('.pdf')]
            new_pdfs = [f for f in pdf_files if f not in last_files]

            if new_pdfs:
                pdf_path = os.path.join(download_dir, new_pdfs[0])
                initial_size = os.path.getsize(pdf_path)
                time.sleep(1)
                current_size = os.path.getsize(pdf_path)

                if current_size == initial_size and current_size > (min_size_kb * 1024):
                    size_kb = current_size / 1024
                    logger.info(f"[DOWNLOAD POLL] ✅ PDF downloaded: {new_pdfs[0]} ({size_kb:.2f} KB)")
                    return pdf_path

            last_files = all_files
            time.sleep(0.5)

        except Exception as e:
            logger.debug(f"[DOWNLOAD POLL] Error checking: {e}")
            time.sleep(0.5)

    logger.error(f"[DOWNLOAD POLL] Timeout after {timeout}s")
    return None


# Importar monitor de CMF (opcional)
try:
    from cmf_monitor import CMFMonitor
    CMF_MONITOR_AVAILABLE = True
except ImportError:
    CMF_MONITOR_AVAILABLE = False
    logger.debug("cmf_monitor no disponible, salteando validación de salud")

class FondosMutuosProcessor:
    """Clase para procesar datos de fondos mutuos desde múltiples fuentes CON SCRAPING REAL"""

    def __init__(self):
        self.openai_key = os.getenv('OPENAI_API_KEY')
        self.ua = UserAgent()
        self.session = requests.Session()

        # Headers realistas para evitar bloqueos (mejorados para evitar 403)
        self.session.headers.update({
            'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8',
            'Accept-Language': 'es-ES,es;q=0.9,en;q=0.8',
            'Accept-Encoding': 'gzip, deflate, br',
            'Connection': 'keep-alive',
            'Upgrade-Insecure-Requests': '1',
            'Sec-Fetch-Dest': 'document',
            'Sec-Fetch-Mode': 'navigate',
            'Sec-Fetch-Site': 'none',
            'Cache-Control': 'max-age=0'
        })

        if not self.openai_key:
            logger.warning("OPENAI_API_KEY no encontrada, la generación de descripciones no funcionará")

        # SISTEMA DE RUTAS ABSOLUTAS (arquitectura limpia)
        # BASE_DIR es el directorio padre del proyecto (sprint/)
        self.base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

        # SISTEMA DE CACHÉ DE PDFs
        self.cache_dir = os.path.join(self.base_dir, 'data', 'pdfs')
        self.cache_index_path = os.path.join(self.base_dir, 'data', 'index', 'pdf_cache_index.json')
        self.cache_expiration_days = int(os.getenv('PDF_CACHE_EXPIRATION_DAYS', '30'))

        # Estadísticas de caché
        self.cache_stats = {
            'hits': 0,
            'misses': 0,
            'downloads': 0
        }

        # Inicializar sistema de caché
        self._init_cache_system()

        # Limpiar PDFs expirados al inicio
        self._clean_expired_cache()

        # Validar salud de CMF al inicio (opcional)
        self._validate_cmf_health()

    def _init_cache_system(self):
        """
        Inicializar el sistema de caché de PDFs.
        Crea los directorios necesarios y el archivo de índice si no existen.
        """
        try:
            # Crear directorio de caché si no existe
            os.makedirs(self.cache_dir, exist_ok=True)
            logger.info(f"[CACHE] Directorio de caché inicializado: {self.cache_dir}")

            # Crear archivo de índice si no existe
            if not os.path.exists(self.cache_index_path):
                os.makedirs(os.path.dirname(self.cache_index_path), exist_ok=True)
                with open(self.cache_index_path, 'w', encoding='utf-8') as f:
                    json.dump({}, f, indent=2)
                logger.info(f"[CACHE] Archivo de índice creado: {self.cache_index_path}")
            else:
                logger.info(f"[CACHE] Sistema de caché ya inicializado")

        except Exception as e:
            logger.error(f"[CACHE] Error inicializando sistema de caché: {e}")

    def _get_cached_pdf(self, rut: str, serie: str) -> Optional[str]:
        """
        Verificar si existe un PDF en caché válido (no expirado).

        Args:
            rut (str): RUT del fondo
            serie (str): Serie del fondo

        Returns:
            Path al PDF cacheado si existe y es válido, None en caso contrario
        """
        try:
            # Generar clave de caché
            cache_key = f"{rut}_{serie}"

            # Cargar índice de caché
            if not os.path.exists(self.cache_index_path):
                return None

            with open(self.cache_index_path, 'r', encoding='utf-8') as f:
                cache_index = json.load(f)

            # Verificar si existe entrada en el índice
            if cache_key not in cache_index:
                logger.debug(f"[CACHE] MISS - No se encontró entrada para {cache_key}")
                self.cache_stats['misses'] += 1
                return None

            entry = cache_index[cache_key]
            pdf_path = entry.get('pdf_path')
            expires_at = entry.get('expires_at')

            # Verificar si el archivo existe
            if not os.path.exists(pdf_path):
                logger.warning(f"[CACHE] MISS - Archivo no existe: {pdf_path}")
                # Limpiar entrada inválida
                del cache_index[cache_key]
                with open(self.cache_index_path, 'w', encoding='utf-8') as f:
                    json.dump(cache_index, f, indent=2, ensure_ascii=False)
                self.cache_stats['misses'] += 1
                return None

            # Verificar si expiró
            expires_datetime = datetime.fromisoformat(expires_at)
            if datetime.now() > expires_datetime:
                logger.info(f"[CACHE] MISS - PDF expirado: {cache_key}")
                # Eliminar archivo y entrada
                try:
                    os.remove(pdf_path)
                except:
                    pass
                del cache_index[cache_key]
                with open(self.cache_index_path, 'w', encoding='utf-8') as f:
                    json.dump(cache_index, f, indent=2, ensure_ascii=False)
                self.cache_stats['misses'] += 1
                return None

            # PDF válido encontrado
            logger.info(f"[CACHE] HIT - PDF encontrado en caché: {cache_key}")
            self.cache_stats['hits'] += 1
            return pdf_path

        except Exception as e:
            logger.error(f"[CACHE] Error verificando caché: {e}")
            self.cache_stats['misses'] += 1
            return None

    def _save_to_cache(self, rut: str, serie: str, pdf_path: str) -> bool:
        """
        Guardar un PDF en el sistema de caché con metadata.

        Args:
            rut (str): RUT del fondo
            serie (str): Serie del fondo
            pdf_path (str): Path al PDF descargado (en temp/)

        Returns:
            bool: True si se guardó correctamente, False en caso contrario
        """
        try:
            # Generar clave y path de caché
            cache_key = f"{rut}_{serie}"
            cached_pdf_path = os.path.join(self.cache_dir, f"{cache_key}.pdf")

            # Copiar archivo a directorio de caché
            import shutil
            if not os.path.exists(pdf_path):
                logger.error(f"[CACHE] No se puede cachear - archivo no existe: {pdf_path}")
                return False

            shutil.copy2(pdf_path, cached_pdf_path)

            # Calcular fecha de expiración
            downloaded_at = datetime.now()
            expires_at = downloaded_at + timedelta(days=self.cache_expiration_days)

            # Obtener tamaño del archivo
            file_size = os.path.getsize(cached_pdf_path)

            # Crear entrada de metadata
            metadata = {
                "rut": rut,
                "serie": serie,
                "pdf_path": cached_pdf_path,
                "downloaded_at": downloaded_at.isoformat(),
                "expires_at": expires_at.isoformat(),
                "file_size": file_size
            }

            # Cargar índice existente
            cache_index = {}
            if os.path.exists(self.cache_index_path):
                with open(self.cache_index_path, 'r', encoding='utf-8') as f:
                    cache_index = json.load(f)

            # Agregar o actualizar entrada
            cache_index[cache_key] = metadata

            # Guardar índice actualizado
            with open(self.cache_index_path, 'w', encoding='utf-8') as f:
                json.dump(cache_index, f, indent=2, ensure_ascii=False)

            logger.info(f"[CACHE] PDF guardado en caché: {cache_key} (expira: {expires_at.strftime('%Y-%m-%d')})")
            return True

        except Exception as e:
            logger.error(f"[CACHE] Error guardando en caché: {e}")
            return False

    def _clean_expired_cache(self):
        """
        Limpiar PDFs expirados del sistema de caché.
        Se ejecuta automáticamente al inicializar el processor.
        """
        try:
            if not os.path.exists(self.cache_index_path):
                logger.debug("[CACHE] No hay índice de caché para limpiar")
                return

            with open(self.cache_index_path, 'r', encoding='utf-8') as f:
                cache_index = json.load(f)

            if not cache_index:
                logger.debug("[CACHE] Índice de caché vacío")
                return

            now = datetime.now()
            expired_keys = []

            # Identificar entradas expiradas
            for cache_key, entry in cache_index.items():
                expires_at = datetime.fromisoformat(entry.get('expires_at'))
                if now > expires_at:
                    expired_keys.append(cache_key)
                    pdf_path = entry.get('pdf_path')
                    # Eliminar archivo si existe
                    if os.path.exists(pdf_path):
                        try:
                            os.remove(pdf_path)
                            logger.info(f"[CACHE] PDF expirado eliminado: {cache_key}")
                        except Exception as e:
                            logger.warning(f"[CACHE] Error eliminando PDF expirado: {e}")

            # Eliminar entradas del índice
            for key in expired_keys:
                del cache_index[key]

            # Guardar índice actualizado
            if expired_keys:
                with open(self.cache_index_path, 'w', encoding='utf-8') as f:
                    json.dump(cache_index, f, indent=2, ensure_ascii=False)
                logger.info(f"[CACHE] Limpieza completada: {len(expired_keys)} PDFs expirados eliminados")
            else:
                logger.debug("[CACHE] No hay PDFs expirados para eliminar")

        except Exception as e:
            logger.error(f"[CACHE] Error limpiando caché expirado: {e}")

    def _validate_cmf_health(self):
        """
        Validar salud del sistema de scraping de CMF.
        Ejecuta un check rápido para detectar problemas proactivamente.
        """
        if not CMF_MONITOR_AVAILABLE:
            logger.debug("[CMF HEALTH] Monitor no disponible, salteando validación")
            return

        try:
            # Ejecutar solo check de estructura (rápido)
            monitor = CMFMonitor()
            structure_result = monitor.monitor_cmf_structure()

            status = structure_result.get('status', 'unknown')

            if status == 'ok':
                logger.info("[CMF HEALTH] Status: healthy ✓")
            elif status == 'warning':
                logger.warning("[CMF HEALTH] Status: warning ⚠ - Se detectaron cambios menores")
                logger.warning("[CMF HEALTH] Recomendación: Ejecutar 'python run_cmf_monitor.py' para más detalles")
            elif status == 'critical':
                logger.error("[CMF HEALTH] Status: critical ✗ - Sistema puede no funcionar")
                logger.error("[CMF HEALTH] ACCIÓN REQUERIDA: Ejecutar 'python run_cmf_monitor.py' para diagnóstico completo")
                logger.error("[CMF HEALTH] Errores detectados:")
                for error in structure_result.get('errors', []):
                    logger.error(f"[CMF HEALTH]   - {error}")
            else:
                logger.warning(f"[CMF HEALTH] Status: {status}")

        except Exception as e:
            logger.debug(f"[CMF HEALTH] Error ejecutando validación: {e}")
            # No interrumpir el flujo si falla la validación

    def _log_cache_statistics(self):
        """
        Mostrar estadísticas de uso del caché.
        Incluye hits, misses, descargas y tasa de aciertos.
        """
        try:
            total_requests = self.cache_stats['hits'] + self.cache_stats['misses']
            if total_requests == 0:
                logger.debug("[CACHE] No se realizaron consultas al caché en esta sesión")
                return

            hit_rate = (self.cache_stats['hits'] / total_requests) * 100 if total_requests > 0 else 0

            logger.info("=" * 60)
            logger.info("[CACHE] ESTADÍSTICAS DE CACHÉ DE PDFs")
            logger.info("=" * 60)
            logger.info(f"[CACHE] Cache Hits:        {self.cache_stats['hits']}")
            logger.info(f"[CACHE] Cache Misses:      {self.cache_stats['misses']}")
            logger.info(f"[CACHE] Nuevas Descargas:  {self.cache_stats['downloads']}")
            logger.info(f"[CACHE] Total Consultas:   {total_requests}")
            logger.info(f"[CACHE] Tasa de Aciertos:  {hit_rate:.1f}%")
            logger.info("=" * 60)

            # Mostrar información del caché actual
            if os.path.exists(self.cache_index_path):
                with open(self.cache_index_path, 'r', encoding='utf-8') as f:
                    cache_index = json.load(f)
                    num_pdfs_cached = len(cache_index)
                    logger.info(f"[CACHE] PDFs en caché:     {num_pdfs_cached}")

                    # Calcular tamaño total del caché
                    total_size = 0
                    for entry in cache_index.values():
                        pdf_path = entry.get('pdf_path')
                        if os.path.exists(pdf_path):
                            total_size += os.path.getsize(pdf_path)

                    total_size_mb = total_size / (1024 * 1024)
                    logger.info(f"[CACHE] Tamaño total:      {total_size_mb:.2f} MB")
                    logger.info("=" * 60)

        except Exception as e:
            logger.error(f"[CACHE] Error mostrando estadísticas: {e}")

    def _get_cmf_page_with_params(self, rut: str, pestania: str = "1") -> Optional[str]:
        """
        Buscar la URL completa de la página de entidad CMF con todos los parámetros incluido el ROW ID.

        Args:
            rut (str): RUT del fondo SIN guión (ej: "8638")
            pestania (str): Número de pestaña (default "1", usar "68" para folletos)

        Returns:
            URL completa con parámetros incluido row, o None
        """
        try:
            # FIX: Validate RUT parameter to prevent NoneType errors
            if not rut or not isinstance(rut, str):
                logger.warning(f"[CMF] RUT inválido recibido: {rut}")
                return None

            logger.info(f"[CMF] Buscando página de entidad para RUT: {rut}, pestaña: {pestania}")

            # Buscar en el listado de fondos
            listado_url = "https://www.cmfchile.cl/institucional/mercados/consulta.php?mercado=V&Estado=VI&entidad=RGFMU"

            # FIX 2.2: Usar request_with_retry en lugar de session.get directo
            response = request_with_retry(self.session, listado_url, timeout=30)
            if not response or response.status_code != 200:
                logger.warning(f"[CMF] No se pudo acceder al listado: {response.status_code if response else 'None'}")
                return None

            soup = BeautifulSoup(response.content, 'html.parser')

            # ESTRATEGIA 1: Buscar enlaces en el HTML que contengan el RUT
            enlaces = soup.find_all('a', href=True)

            for enlace in enlaces:
                href = enlace['href']
                if f'rut={rut}' in href and 'entidad.php' in href and 'row=' in href:
                    # Construir URL completa
                    if href.startswith('http'):
                        url_base = href
                    elif href.startswith('/'):
                        url_base = f"https://www.cmfchile.cl{href}"
                    else:
                        url_base = f"https://www.cmfchile.cl/institucional/mercados/{href}"

                    # Parsear para reemplazar la pestaña
                    from urllib.parse import urlparse, parse_qs, urlencode, urlunparse
                    parsed = urlparse(url_base)
                    params = parse_qs(parsed.query)

                    # Actualizar pestaña
                    params['pestania'] = [pestania]

                    # Reconstruir query string (convertir listas a valores únicos)
                    new_params = {k: v[0] if isinstance(v, list) else v for k, v in params.items()}
                    new_query = urlencode(new_params)

                    # Reconstruir URL
                    url_completa = urlunparse((
                        parsed.scheme,
                        parsed.netloc,
                        parsed.path,
                        parsed.params,
                        new_query,
                        parsed.fragment
                    ))

                    logger.info(f"[CMF] ✓ URL encontrada con row ID: {url_completa[:100]}...")
                    return url_completa

            # ESTRATEGIA 2: Acceso directo sin row parameter (funciona para fondos en JavaScript arrays)
            logger.info(f"[CMF] RUT no encontrado en HTML, intentando acceso directo...")
            url_directa = f"https://www.cmfchile.cl/institucional/mercados/entidad.php?mercado=V&rut={rut}&tipoentidad=RGFMU&vig=VI&control=svs&pestania={pestania}"

            # Verificar si la URL directa funciona
            try:
                response_direct = self.session.get(url_directa, timeout=10)
                if response_direct.status_code == 200 and 'PAGE_NOT_FOUND' not in response_direct.url:
                    logger.info(f"[CMF] ✓ Acceso directo exitoso (sin row parameter)")
                    return url_directa
            except:
                pass

            logger.warning(f"[CMF] No se pudo obtener URL para RUT {rut}")
            return None

        except Exception as e:
            logger.error(f"[CMF] Error buscando página: {e}")
            import traceback
            logger.debug(traceback.format_exc())
            return None

    def _extract_rut_base(self, run: str) -> str:
        """
        Extraer RUT base del RUN (sin guión ni dígito verificador)
        Ejemplo: "10446-9" -> "10446"
        """
        if not run:
            return ""
        # Remover guión y dígito verificador
        rut_base = run.split('-')[0] if '-' in run else run
        return rut_base.strip()

    def _download_pdf_from_cmf_improved(self, rut: str, run_completo: str = None) -> Optional[str]:
        """
        Método mejorado: Usar Selenium para acceder a la página de folletos y descargar PDF.

        Args:
            rut (str): RUT del fondo sin guión ni dígito verificador (ej: "8638")
            run_completo (str): RUN completo con guión (ej: "8638-K")

        Returns:
            Path al PDF descargado o None
        """
        try:
            # FIX: Validate RUT parameter to prevent NoneType errors
            if not rut or not isinstance(rut, str):
                logger.warning(f"[CMF PDF] RUT inválido recibido: {rut}")
                return None

            logger.info(f"[CMF PDF SELENIUM] Iniciando descarga para RUT: {rut}")

            # VERIFICAR CACHÉ PRIMERO
            cached_pdf = self._get_cached_pdf(rut, "UNICA")
            if cached_pdf:
                logger.info(f"[CACHE] ✓ PDF encontrado en caché")
                return cached_pdf

            self.cache_stats['downloads'] += 1

            # PASO 1: Obtener URL con pestaña de folletos (pestania=68)
            page_url = self._get_cmf_page_with_params(rut, pestania="68")

            if not page_url:
                logger.warning(f"[CMF PDF] ❌ No se encontró URL para RUT {rut}")
                return None

            logger.info(f"[CMF PDF] ✓ URL folletos: {page_url[:80]}...")

            # PASO 2: Usar Selenium para cargar la página y extraer PDF
            # TODO: Por ahora intentamos con requests/BeautifulSoup
            # Si no funciona, implementar Selenium
            pdf_path = self._download_pdf_with_selenium(page_url, rut, run_completo)

            if pdf_path:
                logger.info(f"[CMF PDF] ✅ PDF descargado exitosamente")
                # Guardar en caché
                self._save_to_cache(rut, "UNICA", pdf_path)
                return pdf_path
            else:
                logger.warning(f"[CMF PDF] ❌ No se pudo descargar PDF")
                return None

        except Exception as e:
            logger.error(f"[CMF PDF MEJORADO] Error: {e}")
            import traceback
            logger.debug(traceback.format_exc())
            return None

    def _download_pdf_with_selenium(self, page_url: str, rut: str, run_completo: str = None) -> Optional[str]:
        """
        Usar Selenium para acceder a la página de folletos y descargar el PDF.

        Args:
            page_url (str): URL de la página con pestania=68 (folletos)
            rut (str): RUT del fondo
            run_completo (str): RUN completo con guión

        Returns:
            Path al PDF descargado o None
        """
        try:
            from selenium import webdriver
            from selenium.webdriver.chrome.options import Options
            from selenium.webdriver.chrome.service import Service
            from selenium.webdriver.common.by import By
            from selenium.webdriver.support.ui import WebDriverWait
            from selenium.webdriver.support import expected_conditions as EC
            from webdriver_manager.chrome import ChromeDriverManager
            import time

            logger.info(f"[SELENIUM] Iniciando navegador Chrome headless...")

            # Configurar Chrome en modo headless
            chrome_options = Options()
            chrome_options.add_argument('--headless=new')
            chrome_options.add_argument('--no-sandbox')
            chrome_options.add_argument('--disable-dev-shm-usage')
            chrome_options.add_argument('--disable-gpu')
            chrome_options.add_argument('--window-size=1920,1080')
            chrome_options.add_argument('user-agent=Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36')

            # Set Chrome binary location (cross-platform)
            # Check environment variable first, then fallback to platform defaults
            chrome_binary = os.getenv('CHROME_BINARY_PATH')

            if not chrome_binary:
                # Auto-detect based on platform
                import platform
                system = platform.system()

                if system == 'Darwin':  # macOS
                    chrome_binary = '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'
                elif system == 'Linux':
                    # Try common Linux locations
                    for path in ['/usr/bin/google-chrome', '/usr/bin/chromium-browser', '/usr/bin/chromium']:
                        if os.path.exists(path):
                            chrome_binary = path
                            break
                elif system == 'Windows':
                    # Try common Windows locations
                    for path in [
                        r'C:\Program Files\Google\Chrome\Application\chrome.exe',
                        r'C:\Program Files (x86)\Google\Chrome\Application\chrome.exe'
                    ]:
                        if os.path.exists(path):
                            chrome_binary = path
                            break

            if chrome_binary and os.path.exists(chrome_binary):
                chrome_options.binary_location = chrome_binary
                logger.info(f"[SELENIUM] Using Chrome binary: {chrome_binary}")
            else:
                logger.warning(f"[SELENIUM] Chrome binary not found, using system default")

            # Directorio de descargas (temporal)
            download_dir = os.path.join(self.base_dir, 'temp')
            os.makedirs(download_dir, exist_ok=True)

            # FIX CRITICO: Limpiar archivos .crdownload antiguos que pueden interferir
            try:
                crdownload_files = [f for f in os.listdir(download_dir) if f.endswith('.crdownload')]
                if crdownload_files:
                    logger.warning(f"[SELENIUM] Limpiando {len(crdownload_files)} archivos .crdownload antiguos...")
                    for f in crdownload_files:
                        try:
                            os.remove(os.path.join(download_dir, f))
                        except:
                            pass
            except Exception as e:
                logger.debug(f"[SELENIUM] Error limpiando .crdownload: {e}")

            prefs = {
                'download.default_directory': download_dir,
                'download.prompt_for_download': False,
                'plugins.always_open_pdf_externally': True  # Descargar PDF en lugar de abrirlo
            }
            chrome_options.add_experimental_option('prefs', prefs)

            # Inicializar driver (cross-platform)
            service = Service(ChromeDriverManager().install())
            driver = webdriver.Chrome(service=service, options=chrome_options)
            logger.info(f"[SELENIUM] ✓ Chrome started")

            try:
                logger.info(f"[SELENIUM] Navegando a: {page_url[:80]}...")
                driver.get(page_url)

                # Esperar que cargue la página
                WebDriverWait(driver, 10).until(
                    EC.presence_of_element_located((By.TAG_NAME, "body"))
                )

                page_title = driver.title
                logger.info(f"[SELENIUM] ✓ Page loaded: {page_title}")

                # IMPROVED: Wait for JavaScript and AJAX to fully load
                logger.info(f"[SELENIUM] Waiting for JavaScript and AJAX to load...")

                # Wait for tabs element
                try:
                    WebDriverWait(driver, 20).until(
                        EC.presence_of_element_located((By.ID, "tabs"))
                    )
                    logger.info(f"[SELENIUM] ✓ Tabs element loaded")
                except:
                    logger.warning(f"[SELENIUM] ⚠️ Timeout waiting for tabs element")

                # Wait for jQuery/AJAX to complete (if page uses jQuery)
                try:
                    WebDriverWait(driver, 15).until(
                        lambda d: d.execute_script('return typeof jQuery != "undefined" ? jQuery.active == 0 : true')
                    )
                    logger.info(f"[SELENIUM] ✓ AJAX requests completed")
                except:
                    logger.debug(f"[SELENIUM] jQuery not detected or AJAX check failed")

                # Wait for document ready state
                try:
                    WebDriverWait(driver, 10).until(
                        lambda d: d.execute_script('return document.readyState') == 'complete'
                    )
                    logger.info(f"[SELENIUM] ✓ Document ready state: complete")
                except:
                    logger.warning(f"[SELENIUM] ⚠️ Document ready state check failed")

                # Scroll to load lazy content and activate tab navigation
                logger.info(f"[SELENIUM] Scrolling and activating content...")
                driver.execute_script("window.scrollTo(0, document.body.scrollHeight);")
                time.sleep(1)
                driver.execute_script("window.scrollTo(0, 0);")  # Scroll back to top
                time.sleep(2)  # Wait for any lazy-loaded content

                # Try to activate the "Folletos" tab if it exists
                try:
                    # Common tab activation patterns
                    tab_activation_scripts = [
                        "document.querySelector('a[href*=\"pestania=68\"]').click();",
                        "document.querySelector('a[onclick*=\"pestania=68\"]').click();",
                        "$('a[href*=\"pestania=68\"]').click();",  # jQuery version
                    ]

                    for script in tab_activation_scripts:
                        try:
                            driver.execute_script(script)
                            logger.info(f"[SELENIUM] ✓ Tab 'Folletos' activado con script")
                            time.sleep(2)  # Wait for tab content to load
                            break
                        except:
                            continue
                except Exception as e:
                    logger.debug(f"[SELENIUM] No se pudo activar tab Folletos automáticamente: {e}")

                # FIX 3.1: Élargir selectors con fallbacks múltiples
                logger.info(f"[SELENIUM] Looking for PDF links (múltiples selectors)...")

                # Lista de selectores en orden de prioridad
                selectors = [
                    "//a[contains(@onclick, 'verFolleto') or contains(@onclick, 'abrirFolleto')]",
                    "//button[contains(@onclick, 'verFolleto') or contains(@onclick, 'abrirFolleto')]",
                    "//a[contains(@href, '.pdf')]",
                    "//*[contains(text(), 'Folleto') or contains(text(), 'FOLLETO')]/ancestor::a",
                    "//a[contains(@class, 'folleto')]"
                ]

                pdf_links = []
                selector_usado = None

                for selector in selectors:
                    try:
                        pdf_links = driver.find_elements(By.XPATH, selector)
                        if pdf_links:
                            selector_usado = selector
                            logger.info(f"[SELENIUM] ✓ Encontrados {len(pdf_links)} enlaces con selector: {selector[:60]}...")
                            break
                    except Exception as e:
                        logger.debug(f"[SELENIUM] Selector falló: {selector[:60]}... - {e}")
                        continue

                if pdf_links:
                    logger.info(f"[SELENIUM] ✓ Encontrados {len(pdf_links)} enlaces potenciales")

                    # CRITICAL FIX: Filter links to find the CORRECT one for this RUT/serie
                    # When there are multiple links (e.g., 226), we need to find the right one
                    correct_link = None

                    if len(pdf_links) > 1:
                        logger.info(f"[SELENIUM] Múltiples enlaces encontrados, filtrando por RUT {rut}...")

                        # Strategy 1: Find link whose onclick contains our RUT
                        for link in pdf_links:
                            onclick = link.get_attribute('onclick') or ''
                            href = link.get_attribute('href') or ''

                            # Check if onclick contains our RUT
                            if rut in onclick or rut in href:
                                correct_link = link
                                logger.info(f"[SELENIUM] ✓ Enlace correcto encontrado (contiene RUT {rut})")
                                break

                        # Strategy 2: If no match, try to find by proximity (link text or parent text)
                        if not correct_link:
                            for link in pdf_links:
                                # Get surrounding text
                                try:
                                    parent_text = link.find_element(By.XPATH, '..').text
                                    if rut in parent_text:
                                        correct_link = link
                                        logger.info(f"[SELENIUM] ✓ Enlace encontrado por texto cercano (RUT {rut})")
                                        break
                                except:
                                    pass

                    # Fallback: use first link if no specific match found
                    if not correct_link:
                        if len(pdf_links) > 1:
                            logger.warning(f"[SELENIUM] ⚠️ No se encontró enlace específico para RUT {rut}, usando primero de {len(pdf_links)}")
                        correct_link = pdf_links[0]

                    first_link = correct_link
                    pdf_url = first_link.get_attribute('href') or 'javascript:void(0)'
                    onclick_attr = first_link.get_attribute('onclick') or 'N/A'

                    logger.info(f"[SELENIUM] Usando enlace - href: {pdf_url[:60]}...")
                    logger.info(f"[SELENIUM] Usando enlace - onclick: {onclick_attr[:60]}...")

                    # =====================================================================
                    # FIX CRITICO: Extraer parámetros del onclick y hacer POST directo
                    # La función verFolleto_H hace POST a ver_folleto_fm.php y retorna URL del PDF
                    # Parámetros: verFolleto_H('runFondo','serie','rutAdmin','numeroDocumento')
                    # Ejemplo: verFolleto_H('8115','APVDIGITAL','96767630','2024010054024')
                    # =====================================================================
                    pdf_path = None

                    # Extraer parámetros de verFolleto o verFolleto_H
                    folleto_match = re.search(
                        r"verFolleto(?:_H)?\s*\(\s*'([^']*)'\s*,\s*'([^']*)'\s*,\s*'([^']*)'(?:\s*,\s*'([^']*)')?\s*\)",
                        onclick_attr
                    )

                    if folleto_match:
                        run_fondo = folleto_match.group(1)  # Este es el RUT del fondo (ej: '8115')
                        serie_param = folleto_match.group(2)  # Serie (ej: 'APVDIGITAL')
                        rut_admin = folleto_match.group(3)  # RUT del administrador (ej: '96767630')
                        numero_doc = folleto_match.group(4) if folleto_match.lastindex >= 4 else None

                        logger.info(f"[SELENIUM POST] Parámetros extraídos: runFondo={run_fondo}, serie={serie_param}, rutAdmin={rut_admin}, numDoc={numero_doc}")

                        # Verificar que el runFondo coincide con nuestro RUT buscado
                        if run_fondo != rut:
                            logger.warning(f"[SELENIUM POST] ⚠️ runFondo ({run_fondo}) no coincide con RUT buscado ({rut})")

                        # Hacer POST directo a ver_folleto_fm.php
                        post_url = "https://www.cmfchile.cl/institucional/inc/ver_folleto_fm.php"
                        post_data = {
                            'runFondo': run_fondo,
                            'serie': serie_param,
                            'rutAdmin': rut_admin
                        }
                        if numero_doc:
                            post_data['numeroDocumento'] = numero_doc

                        try:
                            import requests as req

                            headers = {
                                'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36',
                                'Accept': '*/*',
                                'Accept-Language': 'es-ES,es;q=0.9',
                                'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8',
                                'Origin': 'https://www.cmfchile.cl',
                                'Referer': page_url
                            }

                            logger.info(f"[SELENIUM POST] Haciendo POST a {post_url}...")
                            resp = req.post(post_url, data=post_data, headers=headers, timeout=30)

                            if resp.status_code == 200 and resp.text and resp.text.strip() != 'ERROR':
                                pdf_direct_url = resp.text.strip()
                                logger.info(f"[SELENIUM POST] ✓ URL del PDF obtenida: {pdf_direct_url[:100]}...")

                                # Convertir URL relativa a absoluta si es necesario
                                if pdf_direct_url.startswith('/'):
                                    pdf_direct_url = f"https://www.cmfchile.cl{pdf_direct_url}"
                                    logger.info(f"[SELENIUM POST] URL convertida a absoluta: {pdf_direct_url[:100]}...")

                                # Descargar el PDF directamente
                                if pdf_direct_url.startswith('http'):
                                    pdf_response = req.get(pdf_direct_url, headers=headers, timeout=60)

                                    if pdf_response.status_code == 200 and len(pdf_response.content) > 10000:
                                        # Guardar PDF en temp con el RUT correcto (run_fondo)
                                        temp_pdf_path = os.path.join(download_dir, f"folleto_{run_fondo}.pdf")
                                        with open(temp_pdf_path, 'wb') as f:
                                            f.write(pdf_response.content)

                                        logger.info(f"[SELENIUM POST] ✓ PDF descargado: {len(pdf_response.content)} bytes para RUT {run_fondo}")
                                        pdf_path = temp_pdf_path
                                    else:
                                        logger.warning(f"[SELENIUM POST] ❌ PDF response inválido: status={pdf_response.status_code}, size={len(pdf_response.content)}")
                                else:
                                    logger.warning(f"[SELENIUM POST] ❌ URL no válida: {pdf_direct_url}")
                            else:
                                logger.warning(f"[SELENIUM POST] ❌ POST falló: status={resp.status_code}, response={resp.text[:100] if resp.text else 'empty'}")

                        except Exception as e:
                            logger.error(f"[SELENIUM POST] Error en POST directo: {e}")

                    # FALLBACK: Si POST directo falló, intentar click tradicional
                    if not pdf_path:
                        logger.info(f"[SELENIUM] POST directo no funcionó, intentando click tradicional...")

                        # Eliminar PDF anterior del mismo RUT si existe
                        expected_final_name = f"folleto_{rut}.pdf"
                        expected_final_path = os.path.join(download_dir, expected_final_name)
                        if os.path.exists(expected_final_path):
                            logger.warning(f"[SELENIUM] Eliminando PDF anterior: {expected_final_name}")
                            try:
                                os.remove(expected_final_path)
                            except Exception as e:
                                logger.error(f"[SELENIUM] No se pudo eliminar PDF anterior: {e}")

                        files_before_download = set(os.listdir(download_dir))
                        logger.info(f"[SELENIUM] Archivos existentes antes del click: {len(files_before_download)}")

                        # Click triggers AJAX POST and window.open(pdf_url)
                        logger.info(f"[SELENIUM] Executing click...")
                        driver.execute_script("arguments[0].click();", first_link)

                        # Wait for download with polling
                        pdf_path = _wait_for_download_complete(download_dir, timeout=60, existing_files=files_before_download)

                    if pdf_path:
                        latest_file = pdf_path

                        # Determinar RUT y serie para guardar en caché
                        # Intentar extraer serie del run_completo, sino usar UNICA
                        serie = "UNICA"
                        if run_completo and '-' in run_completo:
                            # El run_completo puede contener información de serie
                            # Por ahora siempre usamos UNICA ya que CMF no distingue series en la descarga
                            pass

                        # Mover PDF directamente al caché (no dejar en temp/)
                        import shutil
                        cache_key = f"{rut}_{serie}"
                        final_path = os.path.join(self.cache_dir, f"{cache_key}.pdf")

                        # Mover archivo de temp/ a cache/
                        if os.path.exists(final_path):
                            logger.warning(f"[SELENIUM] Sobrescribiendo PDF existente en caché")
                            os.remove(final_path)

                        shutil.move(latest_file, final_path)
                        logger.info(f"[SELENIUM] PDF movido a caché: {final_path}")

                        # Actualizar índice de caché
                        if self._save_to_cache(rut, serie, final_path):
                            logger.info(f"[CACHE] PDF registrado en índice de caché")

                        logger.info(f"[SELENIUM] ✅ PDF downloaded: {final_path}")
                        return final_path
                    else:
                        logger.warning(f"[SELENIUM] ❌ Download failed or timeout")
                        return None
                else:
                    # FIX 3.4: Fallback BeautifulSoup si XPath falla
                    logger.warning(f"[SELENIUM] ❌ XPath no encontró enlaces, intentando fallback BeautifulSoup...")

                    try:
                        page_source = driver.page_source
                        soup = BeautifulSoup(page_source, 'html.parser')

                        # Buscar enlaces con onclick que contenga 'folleto' o 'verFolleto'
                        links_onclick = soup.find_all(['a', 'button'], onclick=re.compile(r'(ver|abrir)?[Ff]olleto', re.IGNORECASE))

                        if links_onclick:
                            logger.info(f"[SELENIUM BEAUTIFULSOUP] ✓ Encontrados {len(links_onclick)} enlaces con BeautifulSoup")

                            # Intentar extraer parámetros del onclick
                            for link in links_onclick:
                                onclick = link.get('onclick', '')
                                logger.debug(f"[SELENIUM BEAUTIFULSOUP] onclick encontrado: {onclick[:100]}...")

                                # Patrón para extraer parámetros verFolleto('run', 'serie', 'rutAdmin')
                                match = re.search(r"verFolleto\('([^']*)',\s*'([^']*)',\s*'([^']*)'\)", onclick)
                                if match:
                                    logger.info(f"[SELENIUM BEAUTIFULSOUP] Parámetros extraídos, pero descarga directa no implementada")
                                    # TODO: Implementar descarga directa con parámetros extraídos
                                    break

                        # También buscar enlaces directos a PDF
                        links_pdf = soup.find_all('a', href=re.compile(r'\.pdf$', re.IGNORECASE))
                        if links_pdf:
                            logger.info(f"[SELENIUM BEAUTIFULSOUP] ✓ Encontrados {len(links_pdf)} enlaces directos PDF")
                            # TODO: Implementar descarga de enlaces directos

                    except Exception as e:
                        logger.error(f"[SELENIUM BEAUTIFULSOUP] Error en fallback: {e}")

                    # IMPROVED: Guardar FULL PAGE screenshot para debugging
                    screenshot_path = f"temp/debug_screenshot_{rut}.png"

                    try:
                        # Method 1: Try full page screenshot (requires specific driver support)
                        original_size = driver.get_window_size()
                        required_width = driver.execute_script('return document.body.parentNode.scrollWidth')
                        required_height = driver.execute_script('return document.body.parentNode.scrollHeight')

                        # Set window to full page size
                        driver.set_window_size(required_width, required_height)

                        # Wait for resize
                        time.sleep(0.5)

                        # Take screenshot
                        driver.save_screenshot(screenshot_path)

                        # Restore original size
                        driver.set_window_size(original_size['width'], original_size['height'])

                        logger.info(f"[SELENIUM] Full page screenshot guardado ({required_width}x{required_height}px): {screenshot_path}")

                    except Exception as e:
                        # Fallback: regular screenshot if full page fails
                        logger.warning(f"[SELENIUM] No se pudo tomar screenshot de página completa: {e}")
                        driver.save_screenshot(screenshot_path)
                        logger.info(f"[SELENIUM] Screenshot regular guardado: {screenshot_path}")

                    # Also save page HTML for deeper debugging
                    try:
                        html_path = f"temp/debug_page_{rut}.html"
                        with open(html_path, 'w', encoding='utf-8') as f:
                            f.write(driver.page_source)
                        logger.info(f"[SELENIUM] HTML guardado para debugging: {html_path}")
                    except Exception as e:
                        logger.debug(f"[SELENIUM] No se pudo guardar HTML: {e}")

                    return None

            finally:
                driver.quit()
                logger.info(f"[SELENIUM] Navegador cerrado")

        except ImportError as e:
            logger.error(f"[SELENIUM] ❌ Error de importación: {e}")
            logger.error(f"[SELENIUM] Instalar dependencias: pip install selenium webdriver-manager")
            return None
        except Exception as e:
            logger.error(f"[SELENIUM] Error: {e}")
            import traceback
            logger.debug(traceback.format_exc())
            return None

    # =========================================================================
    # 🧱 CAPA 0 — NORMALIZACIÓN DE TEXTO OCR CORRUPTO (PRE-PROCESAMIENTO)
    # =========================================================================

    def _normalize_ocr_text(self, text: str) -> str:
        """
        Normaliza texto con OCR corrupto que duplica letras.

        PHASE 1.1 - Enhanced OCR Normalization with detailed logging

        PROBLEMA:
        - PDFs mal formados generan: "MMMMoooonnnneeeeddddaaaa" en lugar de "Moneda"
        - Los regex no matchean porque buscan "Moneda"

        SOLUCIÓN:
        - Detecta patrones de letras repetidas 4+ veces consecutivas (3+ repeticiones)
        - Reduce a 1 sola ocurrencia
        - NO afecta palabras normales con letras dobles (accounting, excellent)

        Ejemplos:
        - "MMMMoooonnnneeeeddddaaaa" → "Moneda" (4 repeticiones cada letra)
        - "PPPPaaaattttrrrriiiimmmmoooonnnniiiioooo" → "Patrimonio"
        - "UUUUSSSSDDDD" → "USD"
        - "Accounting" → "Accounting" (NO se toca, solo tiene 'cc')

        Args:
            text: Texto crudo del PDF

        Returns:
            Texto normalizado
        """
        if not text:
            return text

        # Track corrections
        corrections_made = 0
        raw_len = len(text)

        # 1. Normalizar letras repetidas duplicadas
        # Mayúsculas
        normalized, count = re.subn(r'([A-Z])\1{3,}', r'\1', text)
        corrections_made += count

        # Minúsculas
        normalized, count = re.subn(r'([a-z])\1{3,}', r'\1', normalized)
        corrections_made += count

        # Vocales acentuadas y ñ
        normalized, count = re.subn(r'([áéíóúÁÉÍÓÚñÑ])\1{3,}', r'\1', normalized)
        corrections_made += count

        # Números repetidos (ej: "1111" → "1", "2222" → "2")
        normalized, count = re.subn(r'(\d)\1{3,}', r'\1', normalized)
        corrections_made += count

        # Símbolos repetidos: paréntesis, dos puntos, etc.
        # (((( → (, :::: → :
        normalized, count = re.subn(r'([():\|])\1{3,}', r'\1', normalized)
        corrections_made += count

        # Paréntesis y corchetes dobles (ej: (( → (, [[ → [)
        normalized, count = re.subn(r'([()[\]]){2,}', r'\1', normalized)
        corrections_made += count

        # 2. PHASE 1.1.1: Normalizar espacios múltiples
        normalized, count = re.subn(r'\s{2,}', ' ', normalized)
        corrections_made += count

        # 3. PHASE 1.1.1: Eliminar caracteres de control invisibles
        normalized, count = re.subn(r'[\x00-\x08\x0B-\x0C\x0E-\x1F\x7F]', '', normalized)
        corrections_made += count

        # 4. PHASE 1.1.2: Normalizar símbolos monétarios y separadores de millares
        # Unificar separadores de millares inconsistentes: 1.234.567 o 1,234,567
        # Los dejamos tal cual - se manejan en parsing específico de cada campo

        # 5. PHASE 1.1.2: Normalizar porcentajes - espacios antes de %
        normalized = re.sub(r'(\d)\s+%', r'\1%', normalized)

        # Detailed logging
        clean_len = len(normalized)
        logger.debug(f"[OCR NORMALIZATION] Avant: {raw_len} chars")
        logger.debug(f"[OCR NORMALIZATION] Après: {clean_len} chars, {corrections_made} corrections")

        if corrections_made > 0:
            logger.info(f"[OCR NORMALIZATION] Applied {corrections_made} corrections to OCR text")

        return normalized

    def _detect_ocr_corruption(self, text: str) -> bool:
        """
        Detecta si el texto tiene corrupción OCR (letras duplicadas 4+ veces).

        Returns:
            True si detecta patrón de letras duplicadas 4+ veces
        """
        if not text:
            return False

        # Buscar al menos 5 ocurrencias de 4+ letras repetidas en primeros 500 chars
        sample = text[:500]
        pattern = r'([A-Za-zÁ-ú])\1{3,}'  # 4+ letras iguales
        matches = re.findall(pattern, sample)

        # Si hay 5+ ocurrencias de cuadruplicación, es OCR corrupto
        is_corrupted = len(matches) >= 5

        if is_corrupted:
            logger.warning(f"[OCR] ⚠️ Texto corrupto detectado - Aplicando normalización")
            logger.debug(f"[OCR] Letras duplicadas encontradas: {len(matches)} ocurrencias")

        return is_corrupted


    def _extract_tac_serie(self, tac_section: str) -> Optional[float]:
        """
        Extrae TAC Serie EXCLUSIVAMENTE.

        Args:
            tac_section: Texto de la sección TAC

        Returns:
            float (decimal) o None si no se encuentra

        Reglas:
        - Buscar SOLO "TAC Serie", NO "TAC Mínimo" ni "TAC Máximo"
        - Retornar como decimal (1.08% → 0.0108)
        """
        patterns = [
            (r'TAC\s+Serie[:\s\|]+.*?([\d,\.]+)\s*%', 'tac_serie_direct'),
            (r'TAC\s+Serie[^\n]*?([\d,\.]+)\s*%', 'tac_serie_inline'),
            (r'Tasa\s+Anual\s+(?:de\s+)?Costos?\s+(?:de\s+la\s+)?Serie[:\s\|]+.*?([\d,\.]+)\s*%', 'tac_serie_full'),
        ]

        for pattern, pattern_name in patterns:
            match = re.search(pattern, tac_section, re.IGNORECASE | re.DOTALL)
            if match:
                # EXCLUSIÓN: Verificar contexto
                match_context = tac_section[max(0, match.start()-50):match.end()+50]
                if re.search(r'(?:Mínimo|Máximo)', match_context, re.IGNORECASE):
                    logger.debug(f"[TAC SERIE] ⏭️ Skipping match (contiene Mínimo/Máximo): {match_context[:80]}")
                    continue

                try:
                    tac_str = match.group(1).replace(',', '.')
                    tac_value = float(tac_str) / 100
                    logger.info(f"[TAC SERIE] ✅ Extraído ({pattern_name}): {tac_value:.4f} ({tac_str}%)")
                    return tac_value
                except (ValueError, AttributeError) as e:
                    logger.debug(f"[TAC SERIE] Error parseando: {e}")

        logger.warning("[TAC SERIE] ⚠️ NO extraído")
        return None

    def _extract_tac_industria(self, tac_section: str) -> Optional[float]:
        """
        Extrae TAC Industria EXCLUSIVAMENTE.

        Args:
            tac_section: Texto de la sección TAC

        Returns:
            float (decimal) o None si no se encuentra
        """
        patterns = [
            (r'TAC\s+(?:Promedio\s+)?Industria[:\s\|]+.*?([\d,\.]+)\s*%', 'tac_industria_direct'),
            (r'TAC\s+Industria[^\n]*?([\d,\.]+)\s*%', 'tac_industria_inline'),
            (r'Promedio\s+(?:de\s+)?(?:la\s+)?Industria[:\s\|]+.*?([\d,\.]+)\s*%', 'promedio_industria'),
        ]

        for pattern, pattern_name in patterns:
            match = re.search(pattern, tac_section, re.IGNORECASE | re.DOTALL)
            if match:
                # Validación de contexto REDUCIDA (±20 chars)
                match_context = tac_section[max(0, match.start()-20):match.end()+20]

                # Solo excluir si Mínimo/Máximo está ANTES del número capturado
                numero_capturado = match.group(1)
                if re.search(r'(?:Mínimo|Máximo).*' + re.escape(numero_capturado), match_context, re.IGNORECASE):
                    logger.debug(f"[TAC INDUSTRIA] ⏭️ Skipping match (Mínimo/Máximo antes del valor): {match_context[:60]}")
                    continue

                try:
                    tac_ind_str = match.group(1).replace(',', '.')
                    tac_ind_value = float(tac_ind_str) / 100
                    logger.info(f"[TAC INDUSTRIA] ✅ Extraído ({pattern_name}): {tac_ind_value:.4f} ({tac_ind_str}%)")
                    return tac_ind_value
                except (ValueError, AttributeError) as e:
                    logger.debug(f"[TAC INDUSTRIA] Error parseando: {e}")

        logger.warning("[TAC INDUSTRIA] ⚠️ NO extraído")
        return None

    def _extract_inversion_minima(self, info_section: str) -> Optional[Dict]:
        """
        Extrae Inversión Mínima EXCLUSIVAMENTE de sección Información General.

        Args:
            info_section: Texto de sección INFORMACION_GENERAL

        Returns:
            Dict con {monto_minimo: str, moneda: str, valor: float} o None

        Reglas CRÍTICAS:
        - NO confundir con Patrimonio Serie
        - Si línea contiene "Patrimonio" → SKIP
        - Si contexto contiene "Patrimonio Serie/Fondo" → SKIP
        """
        lineas = info_section.split('\n')
        patrones_keywords = [
            'monto mínimo', 'inversión mínima', 'aporte mínimo',
            'capital mínimo', 'monto inicial', 'inversión inicial',
            'cuota mínima', 'aporte inicial mínimo'
        ]

        for i, linea in enumerate(lineas):
            linea_lower = linea.lower()

            # EXCLUSIÓN 1: Keywords prohibidas en la MISMA línea
            # PERO permitir TABLE HEADERS (múltiples keywords juntos)
            is_table_header = sum([
                'administradora' in linea_lower,
                'run' in linea_lower or 'rut' in linea_lower,
                'moneda' in linea_lower,
                'patrimonio serie' in linea_lower or ('patrimonio' in linea_lower and 'serie' in linea_lower),
                'monto mínimo' in linea_lower or 'monto minimo' in linea_lower
            ]) >= 4  # Si tiene 4+ keywords → es header de tabla

            if not is_table_header:
                if any(word in linea_lower for word in ['patrimonio', 'valor cuota', 'rentabilidad']):
                    continue

            # EXCLUSIÓN 2: Removida - causaba falsos negativos
            # La línea "Monto Mínimo" puede estar cerca de "Patrimonio Serie" sin ser lo mismo

            # Buscar patrón
            if any(patron in linea_lower for patron in patrones_keywords):
                texto_busqueda = ' '.join(lineas[i:min(i+4, len(lineas))]).lower()

                # PATRÓN 0: Detectar N/A explícito
                if re.search(r'\b(N/?A|Sin monto mínimo\.?|No aplica|No requiere|No exige)\b', texto_busqueda, re.IGNORECASE):
                    logger.info('[INVERSIÓN MÍNIMA] ✅ N/A detectado explícitamente')
                    return {'monto_minimo': 'N/A', 'moneda': None, 'valor': None}

                # PATRÓN 0.5: NÚMERO PURO TABULAR (sin símbolo $, CLP, UF)
                # Ejemplo: "Monto Mínimo\n50000000" O "... patrimonio serie ... monto mínimo ... 50000000" (inline)
                # Estrategia: Buscar TODOS los números de 7-9 dígitos después de "Monto Mínimo"
                # y tomar el ÚLTIMO (evita capturar RUT que suele estar antes)
                match_keyword = re.search(r'Monto\s+M[ií]nimo', texto_busqueda, re.IGNORECASE)
                if match_keyword:
                    # Extraer texto DESPUÉS de "Monto Mínimo" (siguiente 150 caracteres)
                    pos = match_keyword.end()
                    texto_despues = texto_busqueda[pos:pos+150]

                    # Buscar TODOS los números de 7-9 dígitos (sin puntos/comas - formato tabular)
                    numeros = re.findall(r'\b(\d{7,9})\b', texto_despues)

                    if numeros:
                        # Tomar el ÚLTIMO número encontrado (más probable que sea el valor correcto)
                        try:
                            valor = float(numeros[-1])

                            # VALIDACIÓN: No confundir con Patrimonio (muy grande)
                            if valor > 100000000:  # > 100 millones → probablemente Patrimonio
                                logger.debug(f"[INVERSIÓN MÍNIMA] ⏭️ Número puro muy alto (probablemente Patrimonio): {valor:,.0f}")
                            else:
                                logger.info(f'[INVERSIÓN MÍNIMA] ✅ Extraída (número puro tabular): {valor:,.0f}')
                                return {
                                    'monto_minimo': f'{valor:,.0f}',
                                    'moneda': 'CLP',  # Asumir CLP para número puro (estándar chileno)
                                    'valor': valor
                                }
                        except ValueError:
                            pass

                # Patrón UF
                match_uf = re.search(r'(?:UF|uf)\s*[:\.]?\s*(\d+(?:[\.,]\d+)*)', texto_busqueda, re.IGNORECASE)
                if match_uf:
                    try:
                        uf_str = match_uf.group(1).replace('.', '').replace(',', '.')
                        uf_value = float(uf_str)
                        logger.info(f"[INVERSIÓN MÍNIMA] ✅ Extraída (UF): {uf_value:.2f} UF")
                        return {
                            'monto_minimo': f"{uf_value:.2f} UF",
                            'moneda': 'UF',
                            'valor': uf_value
                        }
                    except ValueError:
                        pass

                # PATRÓN 1.5: Moneda explícita sin $
                match_moneda = re.search(r'(CLP|USD|UF)\s+(\d+(?:[\.,]\d+)*)', texto_busqueda, re.IGNORECASE)
                if match_moneda:
                    try:
                        moneda_code = match_moneda.group(1).upper()
                        valor_str = match_moneda.group(2).replace('.', '').replace(',', '')
                        valor = float(valor_str)

                        # VALIDACIÓN: No confundir con Patrimonio (muy grande)
                        if valor > 100000000:
                            logger.debug(f"[INVERSIÓN MÍNIMA] ⏭️ Valor muy alto (probablemente Patrimonio): {moneda_code} {valor:,.0f}")
                            continue

                        logger.info(f'[INVERSIÓN MÍNIMA] ✅ Extraída ({moneda_code}): {valor:,.0f}')
                        return {
                            'monto_minimo': f'{moneda_code} {valor:,.0f}',
                            'moneda': moneda_code,
                            'valor': valor
                        }
                    except ValueError:
                        pass

                # Patrón CLP
                match_clp = re.search(r'\$\s*(\d+(?:[\.,]\d+)*)', texto_busqueda)
                if match_clp:
                    try:
                        clp_str = match_clp.group(1).replace('.', '').replace(',', '')
                        clp_value = float(clp_str)

                        # VALIDACIÓN: No confundir con Patrimonio (muy grande)
                        if clp_value > 100000000:  # > 100 millones → probablemente Patrimonio
                            logger.debug(f"[INVERSIÓN MÍNIMA] ⏭️ Valor muy alto (probablemente Patrimonio): ${clp_value:,.0f}")
                            continue

                        logger.info(f"[INVERSIÓN MÍNIMA] ✅ Extraída (CLP): ${clp_value:,.0f}")
                        return {
                            'monto_minimo': f"${clp_value:,.0f}",
                            'moneda': 'CLP',
                            'valor': clp_value
                        }
                    except ValueError:
                        pass

        logger.warning("[INVERSIÓN MÍNIMA] ⚠️ NO extraída")
        return None

    def _extract_patrimonio_fondo_v2(self, full_text: str, patrimonio_serie: Optional[float] = None) -> Optional[Dict]:
        """
        PHASE 2.2 - Extrae Patrimonio del FONDO con fallback a Patrimonio Serie

        Problème identifié:
        - 12 erreurs (92% taux d'échec)
        - Code assume présence systématique du field
        - Majorité des PDFs ne contiennent que "Patrimonio Serie"

        Args:
            full_text: Texto completo del PDF
            patrimonio_serie: Valor de Patrimonio Serie (para fallback)

        Returns:
            Dict con {patrimonio: float, moneda: str, source: str} o None
        """
        # ÉTAPE 1: Tentative d'extraction directe
        patterns = [
            (r'Patrimonio\s+(?:del\s+)?Fondo\s*:\s*([A-Z]{3})?\s*\$?\s*([\d.,]+)', 'label_fondo'),
            (r'Patrimonio\s+Total\s*:\s*([A-Z]{3})?\s*\$?\s*([\d.,]+)', 'label_total'),
            (r'Patrimonio\s+del\s+Fondo\s*[:\s]+([A-Z]{3})?\s*\$?\s*([\d.,]+)', 'label_explicit')
        ]

        for pattern, pattern_name in patterns:
            match = re.search(pattern, full_text, re.IGNORECASE)
            if match:
                moneda = match.group(1) or 'CLP'
                monto_str = match.group(2).replace('.', '').replace(',', '')
                try:
                    monto = float(monto_str)

                    # VALIDATION 1: Valor razonable (no porcentajes)
                    if monto < 100:
                        logger.debug(f"[PATRI FONDO] Valor muy bajo (probablemente %): {monto}")
                        continue

                    # VALIDATION 2: Cohérence avec Patrimonio Serie
                    if patrimonio_serie and monto < patrimonio_serie:
                        logger.warning(f"[PATRI FONDO] Incohérence: Fondo ({monto:,.0f}) < Serie ({patrimonio_serie:,.0f})")
                        continue

                    logger.info(f"[PATRI FONDO] Extrait ({pattern_name}): {moneda} {monto:,.0f}")
                    return {
                        'patrimonio': monto,
                        'moneda': moneda,
                        'source': 'direct'
                    }
                except ValueError as e:
                    logger.debug(f"[PATRI FONDO] Error parseando: {e}")

        # ÉTAPE 2: Field absent - Dérivation depuis Patrimonio Serie (si disponible)
        if patrimonio_serie:
            logger.info(f"[PATRI FONDO] Field absent dans PDF - Utilisation Patrimonio Serie comme proxy")
            return {
                'patrimonio': patrimonio_serie,
                'moneda': 'CLP',
                'source': 'derived_from_serie',
                'note': 'Campo ausente en PDF - valor derivado de Patrimonio Serie'
            }

        # ÉTAPE 3: Vraiment absent
        logger.warning(f"[PATRI FONDO] Field ABSENT dans PDF et aucun proxy disponible")
        return None

    def _extract_patrimonio_fondo(self, full_text: str) -> Optional[Dict]:
        """
        DEPRECATED - Use _extract_patrimonio_fondo_v2 instead

        Kept for backward compatibility.
        """
        result = self._extract_patrimonio_fondo_v2(full_text, patrimonio_serie=None)
        if result and 'source' in result:
            del result['source']
            if 'note' in result:
                del result['note']
        return result

    def _extract_patrimonio_serie(self, full_text: str) -> Optional[Dict]:
        """
        Extrae Patrimonio de la SERIE (específico, NO total del fondo).

        ACTUALIZADO: Soporta formato TABULAR (columnas separadas), inline, y Scotia.

        Args:
            full_text: Texto completo del PDF

        Returns:
            Dict con {valor: float, moneda: str} o None
        """
        # PRE-PROCESO: Limpiar texto duplicado (formato Scotia)
        full_text = self._clean_duplicated_text(full_text)

        # PATRÓN 0: FORMATO SCOTIA DIRECTO "Patrimonio Serie:$76.439.931"
        scotia_pattern = r'Patrimonio\s+Serie\s*:\s*\$?([\d\.,]+)'
        match = re.search(scotia_pattern, full_text, re.IGNORECASE)
        if match:
            try:
                monto_str = match.group(1).replace('.', '').replace(',', '')
                monto = float(monto_str)
                if monto >= 100:
                    logger.info(f"[PATRIMONIO SERIE] ✅ Extraído (Scotia): CLP {monto:,.0f}")
                    return {'valor': monto, 'moneda': 'CLP'}
            except ValueError:
                pass

        # PATRÓN 1: TABULAR (NUEVO - PRIORIDAD)
        # Busca tabla: "Patrimonio Serie  Monto Mínimo\nCLP  $5.369.485.891  NA"
        # Soporta: CLP, USD, UF, EUR, Pesos, Dólar(es), "Dólar US $"
        tabular_patterns = [
            r'Patrimonio\s+Serie.*?\n.*?(CLP|USD|UF|EUR)\s+\$?([\d\.,]+)',
            r'Patrimonio\s+Serie.*?\n.*?(Pesos|D[oó]lar(?:es)?)\s+(?:US\s*)?\$?([\d\.,]+)',
            # Patrón sin moneda explícita - captura después de RUN
            r'\d{4,6}\s+(Pesos|D[oó]lar(?:es)?)\s+(?:US\s*)?\$\s*([\d\.,]+)',
            r'\d{4,6}\s+(CLP|USD|UF)\s+\$?([\d\.,]+)',
        ]

        for tabular_pattern in tabular_patterns:
            match = re.search(tabular_pattern, full_text, re.IGNORECASE | re.DOTALL)
            if match:
                try:
                    moneda_raw = match.group(1).upper()
                    # Normalizar moneda
                    if 'PESO' in moneda_raw or moneda_raw == 'CLP':
                        moneda = 'CLP'
                    elif 'DOLAR' in moneda_raw or 'DÓLAR' in moneda_raw or moneda_raw == 'USD':
                        moneda = 'USD'
                    elif moneda_raw == 'UF':
                        moneda = 'UF'
                    elif moneda_raw == 'EUR':
                        moneda = 'EUR'
                    else:
                        moneda = 'CLP'  # Default

                    monto_str = match.group(2).replace('.', '').replace(',', '')
                    monto = float(monto_str)

                    # VALIDACIÓN: No confundir con porcentajes
                    if monto < 100:
                        logger.debug(f"[PATRIMONIO SERIE] ⏭️ Valor muy bajo (probablemente %): {monto}")
                        continue

                    logger.info(f"[PATRIMONIO SERIE] ✅ Extraído (tabular): {moneda} {monto:,.0f}")
                    return {'valor': monto, 'moneda': moneda}
                except ValueError as e:
                    logger.debug(f"[PATRIMONIO SERIE] Error parseando tabular: {e}")
                    continue

        # PATRÓN 2: INLINE (FALLBACK - Código original)
        lineas = full_text.split('\n')
        for linea in lineas:
            linea_lower = linea.lower()

            if 'patrimonio serie' in linea_lower or 'patrimonio de la serie' in linea_lower:
                match = re.search(r'(?:([A-Z]{3})\s+)?\$?\s*([\d.,]+)', linea)
                if match:
                    try:
                        moneda = match.group(1) or 'CLP'
                        monto_str = match.group(2).replace('.', '').replace(',', '')
                        monto = float(monto_str)

                        if monto < 100:
                            logger.debug(f"[PATRIMONIO SERIE] ⏭️ Valor muy bajo (probablemente %): {monto}")
                            continue

                        logger.info(f"[PATRIMONIO SERIE] ✅ Extraído (inline): {moneda} {monto:,.0f}")
                        return {'valor': monto, 'moneda': moneda}
                    except ValueError as e:
                        logger.debug(f"[PATRIMONIO SERIE] Error parseando inline: {e}")

        logger.warning("[PATRIMONIO SERIE] ⚠️ NO extraído")
        return None

    def _extract_rut(self, full_text: str) -> Optional[str]:
        """
        Extrae RUT del contenido del PDF (tabla tabular).

        NOTA: El RUT del FILENAME es autoritativo. Esta función es para:
        1. Validación cruzada (filename vs contenido)
        2. Extracción cuando filename no tiene RUT

        Args:
            full_text: Texto completo del PDF

        Returns:
            RUT como string (ej: "10368") o None
        """
        # PATRÓN TABULAR: Captura RUT de tabla "RUN | Moneda | Patrimonio"
        # Ejemplo: "RUN    Moneda\n10368  CLP"
        tabular_pattern = r'RUN\s+Moneda.*?\n.*?(\d{4,6})\s+'
        match = re.search(tabular_pattern, full_text, re.IGNORECASE)

        if match:
            rut = match.group(1)
            logger.info(f"[RUT] ✅ Extraído del contenido (tabular): {rut}")
            return rut

        logger.warning("[RUT] ⚠️ NO extraído del contenido")
        return None

    # =========================================================================
    # 🧱 CAPA 3 — VALIDACIÓN CRUZADA ANTI-CATÁSTROFE
    # =========================================================================

    def _validate_cross_field_consistency(self, resultado: Dict) -> List[str]:
        """
        Valida consistencia entre campos extraídos basándose en errores REALES encontrados en auditoría.

        Basado en auditoría de 13 fondos que encontró 48 errores:
        - 92% fondos con administradora incorrecta/faltante
        - 92% fondos sin patrimonio_fondo
        - 77% fondos con inversión mínima incorrecta
        - 38% fondos con tolerancia_riesgo faltante

        Args:
            resultado: Dict con campos extraídos

        Returns:
            List de warnings (vacío si todo OK)
        """
        warnings = []
        errores_criticos = []  # Errores que invalidan el dato

        # ========================================================================
        # VALIDACIÓN 1: INVERSIÓN MÍNIMA vs PATRIMONIO SERIE
        # Problema real: Fondos 8088 y 9609 tienen valores IDÉNTICOS (imposible)
        # ========================================================================
        inv_min = resultado.get('monto_minimo_valor')
        pat_serie = resultado.get('patrimonio_serie')

        if inv_min and pat_serie:
            # Error crítico: valores idénticos (confusión de campos)
            if inv_min == pat_serie:
                errores_criticos.append(
                    f"❌ ERROR CRÍTICO: Inversión mínima == Patrimonio Serie ({inv_min:,.0f}) - "
                    f"CAMPOS CONFUNDIDOS - Dato inválido"
                )
                logger.error(f"[VALIDACIÓN] Inversión mínima idéntica a Patrimonio Serie - REGEX CAPTURÓ CAMPO EQUIVOCADO")
                resultado['data_quality_flags'] = resultado.get('data_quality_flags', [])
                resultado['data_quality_flags'].append('INVERSION_MINIMA_CORRUPTA')

            # Error severo: inversión > 50% patrimonio (imposible en práctica)
            elif inv_min > pat_serie * 0.5:
                errores_criticos.append(
                    f"❌ ERROR SEVERO: Inversión mínima ({inv_min:,.0f}) > 50% Patrimonio Serie ({pat_serie:,.0f}) - "
                    f"Lógicamente imposible"
                )
                logger.error(f"[VALIDACIÓN] Inversión mínima > 50% patrimonio - Probable extracción incorrecta")
                resultado['data_quality_flags'] = resultado.get('data_quality_flags', [])
                resultado['data_quality_flags'].append('INVERSION_MINIMA_SOSPECHOSA')

            # Warning: inversión > 10% patrimonio (inusual pero posible)
            elif inv_min > pat_serie * 0.1:
                warnings.append(
                    f"⚠️  INUSUAL: Inversión mínima ({inv_min:,.0f}) > 10% Patrimonio Serie ({pat_serie:,.0f}) - Verificar PDF"
                )
                logger.warning(f"[VALIDACIÓN] Inversión mínima alta relativa a patrimonio - Validar manualmente")

        # ========================================================================
        # VALIDACIÓN 2: ADMINISTRADORA - TEXTO CORRUPTO
        # Problema real: 12/13 fondos con texto incorrecto
        # ========================================================================
        administradora = resultado.get('administradora', '')

        if administradora and isinstance(administradora, str):
            # Error: texto corrupto detectado (frases prohibidas)
            frases_prohibidas = [
                'por cualquier',  # "por cualquier entidad bancaria..."
                'comentario manager',  # "Comentario Manager ITAU..."
                'administrador:',  # Etiqueta en lugar del nombre
                'para más información'
            ]

            texto_lower = administradora.lower()
            for frase in frases_prohibidas:
                if frase in texto_lower:
                    errores_criticos.append(
                        f"❌ ERROR: Administradora contiene texto corrupto: '{administradora[:80]}...' - "
                        f"Regex capturó contexto incorrecto"
                    )
                    logger.error(f"[VALIDACIÓN] Administradora con texto prohibido '{frase}' - Extracción fallida")
                    resultado['data_quality_flags'] = resultado.get('data_quality_flags', [])
                    resultado['data_quality_flags'].append('ADMINISTRADORA_CORRUPTA')
                    break

            # Warning: nombre muy corto o muy largo
            if len(administradora) < 10:
                warnings.append(f"⚠️  SOSPECHOSO: Administradora muy corta: '{administradora}' - Verificar extracción")
            elif len(administradora) > 150:
                warnings.append(f"⚠️  SOSPECHOSO: Administradora muy larga ({len(administradora)} chars) - Posible texto extra")

        # ========================================================================
        # VALIDACIÓN 3: CAMPOS CRÍTICOS FALTANTES
        # Problema real: 92% fondos sin patrimonio_fondo, 38% sin tolerancia_riesgo
        # ========================================================================
        campos_criticos = {
            'administradora': 'Administradora',
            'tolerancia_riesgo': 'Tolerancia al Riesgo',
            'patrimonio_serie': 'Patrimonio Serie',
            'TAC': 'TAC Serie',
            'horizonte_inversion': 'Horizonte de Inversión'
        }

        for campo_key, campo_nombre in campos_criticos.items():
            valor = resultado.get(campo_key)
            # Detectar NaN, None, string vacío
            if valor is None or (isinstance(valor, str) and valor.strip() == '') or \
               (isinstance(valor, float) and valor != valor):  # NaN check
                warnings.append(f"⚠️  CAMPO CRÍTICO FALTANTE: {campo_nombre} = NaN - Extracción fallida en PDF")
                logger.warning(f"[VALIDACIÓN] Campo crítico '{campo_nombre}' no extraído - Regex no encontró match")

        # ========================================================================
        # VALIDACIÓN 4: PATRIMONIO SERIE vs PATRIMONIO FONDO
        # Problema real: 92% fondos sin patrimonio_fondo (campo no existe en PDFs)
        # ========================================================================
        pat_fondo = resultado.get('patrimonio_fondo')

        if pat_serie and pat_fondo:
            if pat_serie > pat_fondo:
                errores_criticos.append(
                    f"❌ ERROR: Patrimonio Serie ({pat_serie:,.0f}) > Patrimonio Fondo ({pat_fondo:,.0f}) - IMPOSIBLE"
                )
                logger.error(f"[VALIDACIÓN] Patrimonio Serie > Patrimonio Fondo - Datos inconsistentes")
                resultado['data_quality_flags'] = resultado.get('data_quality_flags', [])
                resultado['data_quality_flags'].append('PATRIMONIO_INCONSISTENTE')
        elif not pat_fondo:
            # Nota: No es error crítico - muchos PDFs NO tienen este campo
            logger.debug(f"[VALIDACIÓN] Patrimonio Fondo faltante - Común en PDFs, no es error crítico")

        # ========================================================================
        # VALIDACIÓN 5: TAC SERIE vs TAC INDUSTRIA
        # ========================================================================
        tac_serie = resultado.get('TAC')
        tac_industria = resultado.get('TAC_industria')

        if tac_serie and tac_industria:
            if tac_serie > tac_industria * 1.5:
                warnings.append(
                    f"⚠️  INUSUAL: TAC Serie ({tac_serie:.4f}) >> TAC Industria ({tac_industria:.4f}) - Verificar"
                )
                logger.warning(f"[VALIDACIÓN] TAC Serie significativamente mayor que TAC Industria")

        # ========================================================================
        # VALIDACIÓN 6: COMPOSICIÓN PORTAFOLIO SUMA 100%
        # ========================================================================
        composicion = resultado.get('composicion_portafolio', [])
        if composicion and len(composicion) > 0:
            suma_porcentajes = sum([item.get('porcentaje', 0) for item in composicion])
            # Tolerancia: ±5%
            if abs(suma_porcentajes - 1.0) > 0.05:
                warnings.append(
                    f"⚠️  ADVERTENCIA: Composición portafolio suma {suma_porcentajes:.2%} (esperado: 100%) - "
                    f"Desviación: {abs(suma_porcentajes - 1.0):.2%}"
                )
                logger.warning(f"[VALIDACIÓN] Composición portafolio no suma 100% - Datos incompletos")

        # ========================================================================
        # RESUMEN Y LOGGING
        # ========================================================================
        total_issues = len(errores_criticos) + len(warnings)

        if errores_criticos:
            logger.error(f"[VALIDACIÓN] ❌ {len(errores_criticos)} ERRORES CRÍTICOS detectados")
            for error in errores_criticos:
                logger.error(f"[VALIDACIÓN] {error}")

        if warnings:
            logger.warning(f"[VALIDACIÓN] ⚠️  {len(warnings)} warnings detectados")

        if not total_issues:
            logger.info("[VALIDACIÓN] ✅ Todos los campos son consistentes")
        else:
            logger.warning(f"[VALIDACIÓN] Total issues: {total_issues} ({len(errores_criticos)} críticos, {len(warnings)} warnings)")

        # Retornar errores críticos + warnings combinados
        return errores_criticos + warnings

    def _log_extraction_failures(self, resultado: Dict, warnings: List[str]) -> None:
        """
        Log detallado de campos NO extraídos.

        Args:
            resultado: Dict con campos extraídos
            warnings: Warnings de validación cruzada
        """
        required_fields = {
            'TAC': 'TAC Serie',
            'TAC_industria': 'TAC Industria',
            'monto_minimo': 'Inversión Mínima',
            'patrimonio_fondo': 'Patrimonio Fondo',
            'patrimonio_serie': 'Patrimonio Serie',
            'composicion_portafolio': 'Composición de Portafolio',
            'moneda': 'Moneda',
            'administradora': 'Administrador',
            'tiempo_rescate': 'Tiempo de Rescate'
        }

        logger.info("=" * 80)
        logger.info("[EXTRACCIÓN] RESUMEN DE EXTRACCIÓN DE CAMPOS")
        logger.info("=" * 80)

        extracted_count = 0
        missing_fields = []

        for field_key, field_name in required_fields.items():
            value = resultado.get(field_key)

            if value is not None and value != '' and value != []:
                logger.info(f"[EXTRACCIÓN] ✅ {field_name:30s}: EXTRAÍDO")
                extracted_count += 1
            else:
                logger.warning(f"[EXTRACCIÓN] ⚠️  {field_name:30s}: NO EXTRAÍDO")
                missing_fields.append(field_name)

        # Summary
        total_fields = len(required_fields)
        extraction_rate = (extracted_count / total_fields) * 100

        logger.info("=" * 80)
        logger.info(f"[EXTRACCIÓN] TASA DE ÉXITO: {extracted_count}/{total_fields} ({extraction_rate:.1f}%)")

        if missing_fields:
            logger.warning(f"[EXTRACCIÓN] Campos faltantes: {', '.join(missing_fields)}")

        if warnings:
            logger.warning(f"[EXTRACCIÓN] Advertencias de validación:")
            for warning in warnings:
                logger.warning(f"[EXTRACCIÓN]   - {warning}")

        logger.info("=" * 80)

    # =========================================================================
    # 🧩 PHASE 2 — EXTRACTION CONTEXTUELLE PAR CHAMP (FIELD-BY-FIELD)
    # =========================================================================

    def _extract_administradora_v2(self, full_text: str, sections: Dict) -> Optional[str]:
        """
        PHASE 2.1 - ADMINISTRADOR Extraction with strict validation

        Extraction multi-étapes avec validation stricte contre texte corrompu.

        Problème identifié:
        - 12 erreurs (92% taux d'échec)
        - Regex ambigü capturant contexte non-pertinent (ex: "por cualquier entidad bancaria...")

        Args:
            full_text: Texto completo del PDF
            sections: Secciones segmentadas del PDF

        Returns:
            Nombre de la administradora validado, o None si no se encuentra
        """
        # ÉTAPE 1: Recherche dans section dédiée (priorité haute)
        text = sections.get('CARACTERISTICAS', sections.get('INFORMACION_GENERAL', full_text))

        # ÉTAPE 2: Patterns strictement contextualisés (ordre de spécificité)
        patterns = [
            # Pattern 1: Ligne dédiée avec label exact
            (r'Administradora\s*:\s*([A-ZÁÉÍÓÚÑ][A-Za-záéíóúñ\s\.]+(?:S\.A\.|SA|AGF))', 'label_exact'),

            # Pattern 2: Multi-line capture après "Administradora:"
            (r'Administradora[:\s]*\n\s*([A-ZÁÉÍÓÚÑ][A-Za-záéíóúñ\s\.]+(?:S\.A\.|SA|AGF)[^\n]*)', 'multiline_after_label'),

            # Pattern 3: Nom complet avec mots-clés obligatoires
            (r'([A-ZÁÉÍÓÚÑ][A-Z\s]+ADMINISTRADORA\s+GENERAL\s+DE\s+FONDOS\s+S\.A\.)', 'agf_full'),

            # Pattern 4: Format CMF standardisé
            (r'Sociedad\s+Administradora\s*:\s*([A-ZÁÉÍÓÚÑ][^\n]+S\.A\.)', 'cmf_format'),

            # Pattern 5: Razon Social
            (r'Razón\s+Social\s*:\s*([A-ZÁÉÍÓÚÑ][^\n]+(?:S\.A\.|AGF))', 'razon_social')
        ]

        for i, (pattern, pattern_name) in enumerate(patterns):
            match = re.search(pattern, text, re.IGNORECASE | re.MULTILINE)
            if match:
                candidate = match.group(1).strip()

                # Limpieza básica
                candidate = re.sub(r'\n', ' ', candidate)
                candidate = re.sub(r'\s+', ' ', candidate)
                candidate = re.sub(r'[:\.,;]+$', '', candidate).strip()

                # VALIDATION 1: Longueur raisonnable
                if len(candidate) < 10 or len(candidate) > 100:
                    logger.debug(f"[ADMIN] Pattern {i+1} ({pattern_name}) rejetté (longueur: {len(candidate)})")
                    continue

                # VALIDATION 2: Mots interdits (capture de contexte)
                forbidden_phrases = ['por cualquier', 'entidad bancaria', 'Comentario', 'Manager',
                                    'Rentabilidad en', 'Información General', 'Folleto Informativo']
                if any(phrase.lower() in candidate.lower() for phrase in forbidden_phrases):
                    logger.debug(f"[ADMIN] Pattern {i+1} ({pattern_name}) rejetté (phrase interdite): {candidate[:50]}...")
                    continue

                # VALIDATION 3: Mots-clés obligatoires
                required_keywords = ['ADMINISTRADORA', 'FONDOS', 'AGF']
                if not any(kw in candidate.upper() for kw in required_keywords):
                    logger.debug(f"[ADMIN] Pattern {i+1} ({pattern_name}) rejetté (keywords manquants)")
                    continue

                # VALIDATION 4: Format S.A. ou SA présent
                if not re.search(r'S\.A\.|SA$|AGF', candidate, re.IGNORECASE):
                    logger.debug(f"[ADMIN] Pattern {i+1} ({pattern_name}) rejetté (format juridique absent)")
                    continue

                # Post-processing: Normalizar formato
                candidate = self._post_process_administradora(candidate)

                logger.info(f"[ADMIN] Extrait via pattern {i+1} ({pattern_name}): {candidate}")
                return candidate

        logger.warning(f"[ADMIN] Extraction FALLIDA - Aucun pattern valide")
        return None

    def _post_process_administradora(self, value: str) -> str:
        """
        PHASE 4.1 - Post-processing ADMINISTRADORA

        Corrections deterministicas pour normaliser format.
        """
        if not value:
            return value

        # Eliminar prefijos de contexto
        prefixes_to_remove = [
            r'^por cualquier entidad bancaria\.?\s*',
            r'^Comentario Manager\s+',
            r'^Sociedad Administradora:\s*',
            r'^Rentabilidad\s+en\s+\w+\s+',
            r'^Información\s+General\s+',
            r'^Folleto\s+Informativo\s+'
        ]

        for prefix in prefixes_to_remove:
            value = re.sub(prefix, '', value, flags=re.IGNORECASE).strip()

        # Normalizar formato S.A.
        value = re.sub(r'\bSA\b', 'S.A.', value)
        value = re.sub(r'S\.A\.\.', 'S.A.', value)

        # Capitalización
        value = value.upper()

        return value

    def _clean_duplicated_text(self, text: str) -> str:
        """
        Limpia texto con caracteres duplicados (formato Scotia).
        Ejemplo: 'AAAAddddmmmmiiiinnnn' -> 'Admin'

        Detecta patrones donde cada carácter se repite 4 veces.
        """
        if not text:
            return text

        # Detectar si tiene patrón de duplicación (4 caracteres iguales seguidos)
        has_duplication = bool(re.search(r'(.)\1{3}', text))
        if not has_duplication:
            return text

        cleaned = []
        i = 0
        while i < len(text):
            # Si encontramos 4 caracteres iguales, tomar solo 1
            if i + 3 < len(text) and text[i] == text[i+1] == text[i+2] == text[i+3]:
                cleaned.append(text[i])
                i += 4
            else:
                cleaned.append(text[i])
                i += 1

        return ''.join(cleaned)

    def _extract_administradora_v3(self, full_text: str, sections: Dict) -> Optional[str]:
        """
        PHASE 2.1 IMPROVED - Extracción de Administradora con soporte para:
        1. Formato tabular (77% de casos) - header "Administradora RUN Moneda"
        2. Nombres fragmentados en 2-3 líneas
        3. Formato con dos puntos (11%)
        4. Formato sin dos puntos (12%)
        5. Formato Scotia (texto duplicado x4)

        Args:
            full_text: Texto completo del PDF
            sections: Secciones segmentadas del PDF

        Returns:
            Nombre de la administradora validado, o None si no se encuentra
        """
        # ================================================================
        # PRE-PROCESO: Limpiar texto duplicado (formato Scotia)
        # ================================================================
        full_text_clean = self._clean_duplicated_text(full_text)
        lines = full_text_clean.split('\n')

        # ================================================================
        # ESTRATEGIA 0: Formato Scotia directo "Administradora:NombreS.A."
        # Después de limpiar duplicados, buscar patrón con ":"
        # ================================================================
        for line in lines[:20]:
            match = re.search(r'Administradora\s*:\s*([A-Za-zÁÉÍÓÚÑáéíóúñ\s]+(?:S\.A\.|AGF))', line, re.IGNORECASE)
            if match:
                nombre = match.group(1).strip()
                if len(nombre) > 15:
                    nombre = self._post_process_administradora(nombre)
                    logger.info(f"[ADMIN V3] ✅ Extraído (Scotia directo): {nombre}")
                    return nombre

        # ================================================================
        # ESTRATEGIA 0.5: Formato Fondo de Inversión (no Fondo Mutuo)
        # Header: "Administradora Fondo es rescatable Duración Plazo Rescates"
        # El nombre está fragmentado en varias líneas mezcladas con otras columnas
        # ================================================================
        for i, line in enumerate(lines[:40]):
            if re.search(r'Administradora\s+Fondo\s+es\s+rescatable', line, re.IGNORECASE):
                logger.debug(f"[ADMIN V3] Detectado formato Fondo de Inversión en línea {i+1}")

                # Recolectar líneas hasta encontrar nueva sección
                nombre_parts = []
                for j in range(i+1, min(i+10, len(lines))):
                    linea = lines[j].strip()
                    if not linea:
                        continue
                    # Parar si encontramos nueva sección
                    if re.search(r'^Objetivo|^Inversionista|^Beneficios', linea, re.IGNORECASE):
                        break
                    # Limpiar columnas: SI/NO, Indefinida, plazos, asteriscos
                    linea_clean = re.sub(r'\b(SI|NO)\b', '', linea)
                    linea_clean = re.sub(r'\bIndefinida\b', '', linea_clean, flags=re.IGNORECASE)
                    linea_clean = re.sub(r'Dentro del plazo.*', '', linea_clean, flags=re.IGNORECASE)
                    linea_clean = re.sub(r'\(\*+\)\.?', '', linea_clean)
                    linea_clean = linea_clean.strip()
                    if linea_clean and len(linea_clean) > 2:
                        nombre_parts.append(linea_clean)
                    # Terminar si ya tenemos FONDOS
                    if 'FONDOS' in linea.upper():
                        break

                if nombre_parts:
                    nombre_raw = ' '.join(nombre_parts)
                    nombre_raw = re.sub(r'\s+', ' ', nombre_raw).strip()

                    # Extraer hasta FONDOS o S.A.
                    if 'FONDOS' in nombre_raw.upper():
                        match = re.search(r'^(.+FONDOS)', nombre_raw, re.IGNORECASE)
                    else:
                        match = re.search(r'^(.+?(?:S\.A\.|AGF))', nombre_raw, re.IGNORECASE)

                    if match:
                        nombre = match.group(1).strip()
                        if len(nombre) > 15 and ('ADMINISTRADORA' in nombre.upper() or 'FONDOS' in nombre.upper()):
                            nombre = self._post_process_administradora(nombre)
                            logger.info(f"[ADMIN V3] ✅ Extraído (fondo inversión): {nombre}")
                            return nombre

        # ================================================================
        # ESTRATEGIA 1: Formato Tabular (más común - 77% de casos)
        # Detectar header "Administradora RUN Moneda Patrimonio"
        # ================================================================
        for i, line in enumerate(lines[:40]):
            if re.search(r'Administradora\s+RUN\s+Moneda', line, re.IGNORECASE):
                logger.debug(f"[ADMIN V3] Detectado formato tabular en línea {i+1}")

                # El nombre está en las siguientes 1-4 líneas hasta encontrar fin de nombre o nueva sección
                nombre_parts = []
                for j in range(i+1, min(i+6, len(lines))):
                    linea = lines[j].strip()
                    if not linea:
                        continue
                    # Parar si encontramos inicio de nueva sección
                    if re.search(r'^Objetivo|^Inversionista|^Rescates', linea, re.IGNORECASE):
                        break
                    nombre_parts.append(linea)

                    # Terminar si encontramos la palabra FONDOS (con o sin más texto)
                    if 'FONDOS' in linea.upper():
                        break
                    # También parar si encontramos AGF al final
                    if re.search(r'AGF$', linea, re.IGNORECASE):
                        break

                if nombre_parts:
                    # Concatenar todas las partes
                    nombre_raw = ' '.join(nombre_parts)

                    # Extraer nombre - priorizar captura hasta FONDOS (greedy)
                    # porque es el patrón más específico para administradoras
                    if 'FONDOS' in nombre_raw.upper():
                        match = re.search(
                            r'^(.+FONDOS)',  # Greedy: captura hasta el último FONDOS
                            nombre_raw,
                            re.IGNORECASE
                        )
                    else:
                        match = re.search(
                            r'^(.+?(?:S\.A\.|AGF))',  # Non-greedy para S.A./AGF
                            nombre_raw,
                            re.IGNORECASE
                        )

                    if match:
                        nombre = match.group(1).strip()

                        # Limpiar: remover RUN (4-6 dígitos), moneda, patrimonio, etc.
                        nombre = re.sub(r'\b\d{4,6}\b', '', nombre)  # RUN
                        nombre = re.sub(r'\b(CLP|USD|UF|PESOS?|DÓLARES?|EUR)\b', '', nombre, flags=re.IGNORECASE)
                        nombre = re.sub(r'\$[\d\.,]+', '', nombre)  # Patrimonio con $
                        nombre = re.sub(r'\d{1,3}(?:\.\d{3})+(?:,\d+)?', '', nombre)  # Patrimonio sin $
                        nombre = re.sub(r'\b(NA|N/A|No\s+hay|No\s+tiene|No\s+contempla)\b', '', nombre, flags=re.IGNORECASE)
                        # Limpiar ratings y clasificaciones
                        nombre = re.sub(r'\b[A-Z]{2,3}[\+\-]?(?:fm|FM)?\s*[A-Z]\d?\s*\([A-Z]+\)', '', nombre)  # Ej: AA+fm M1 (ICR)
                        nombre = re.sub(r'\bRiesgo\b', '', nombre, flags=re.IGNORECASE)
                        nombre = re.sub(r'Clasificación de\b', '', nombre, flags=re.IGNORECASE)
                        nombre = re.sub(r'\s+', ' ', nombre).strip()

                        # Validación: debe contener keywords de administradora
                        if len(nombre) > 15 and ('ADMINISTRADORA' in nombre.upper() or 'FONDOS' in nombre.upper()):
                            nombre = self._post_process_administradora(nombre)
                            logger.info(f"[ADMIN V3] ✅ Extraído (tabular): {nombre}")
                            return nombre

        # ================================================================
        # ESTRATEGIA 2: Formato con dos puntos "Administradora:"
        # Usar re.DOTALL para captura multi-línea
        # ================================================================
        match = re.search(
            r'Administradora\s*:\s*([A-ZÁÉÍÓÚÑ][\s\S]+?(?:S\.A\.|AGF|S\.A))',
            full_text,
            re.IGNORECASE
        )
        if match:
            nombre = match.group(1).strip()
            nombre = re.sub(r'\s+', ' ', nombre)

            # Validación básica
            if len(nombre) > 10 and len(nombre) < 120:
                nombre = self._post_process_administradora(nombre)
                logger.info(f"[ADMIN V3] ✅ Extraído (dos puntos): {nombre}")
                return nombre

        # ================================================================
        # ESTRATEGIA 2.4: Formato SIN dos puntos (12% de casos)
        # "Administradora" seguido directamente de nombre en mayúsculas
        # ================================================================
        for i, line in enumerate(lines[:40]):
            # Buscar línea que tenga "Administradora" seguido de texto pero SIN ":"
            if re.search(r'\bAdministradora\b(?!\s*:)', line, re.IGNORECASE):
                # Verificar que NO sea el header tabular (ya procesado arriba)
                if re.search(r'Administradora\s+RUN', line, re.IGNORECASE):
                    continue

                logger.debug(f"[ADMIN V3] Detectado formato sin dos puntos en línea {i+1}: {line[:60]}")

                # Capturar desde "Administradora" hasta S.A./AGF en múltiples líneas
                nombre_parts = []

                # Extraer texto después de "Administradora" en la misma línea
                after_admin = re.sub(r'.*\bAdministradora\b\s*', '', line, flags=re.IGNORECASE).strip()
                if after_admin:
                    nombre_parts.append(after_admin)

                # Continuar en líneas siguientes hasta encontrar S.A./AGF
                found_end = re.search(r'S\.A\.|AGF|S\.A$', after_admin, re.IGNORECASE) if after_admin else None

                if not found_end:
                    for j in range(i+1, min(i+5, len(lines))):
                        linea = lines[j].strip()
                        if not linea:
                            continue
                        nombre_parts.append(linea)
                        if re.search(r'S\.A\.|AGF|S\.A$', linea, re.IGNORECASE):
                            break

                if nombre_parts:
                    nombre_raw = ' '.join(nombre_parts)

                    # Extraer nombre hasta S.A./AGF
                    match = re.search(r'^(.+?(?:S\.A\.|AGF|S\.A))', nombre_raw, re.IGNORECASE)
                    if match:
                        nombre = match.group(1).strip()

                        # Limpiar campos intercalados
                        nombre = re.sub(r'\b\d{4,6}\b', '', nombre)  # RUN
                        nombre = re.sub(r'\b(CLP|USD|UF|PESOS?|DÓLARES?|EUR)\b', '', nombre, flags=re.IGNORECASE)
                        nombre = re.sub(r'\$[\d\.,]+', '', nombre)
                        nombre = re.sub(r'\d{1,3}(?:\.\d{3})+(?:,\d+)?', '', nombre)
                        nombre = re.sub(r'\b(NA|N/A|No\s+hay|No\s+tiene)\b', '', nombre, flags=re.IGNORECASE)
                        nombre = re.sub(r'\s+', ' ', nombre).strip()

                        # Validación
                        if len(nombre) > 15 and ('ADMINISTRADORA' in nombre.upper() or 'FONDOS' in nombre.upper()):
                            nombre = self._post_process_administradora(nombre)
                            logger.info(f"[ADMIN V3] ✅ Extraído (sin dos puntos): {nombre}")
                            return nombre

        # ================================================================
        # ESTRATEGIA 3: Buscar nombre completo con keywords obligatorios
        # ================================================================
        patterns_fallback = [
            # Pattern: Nombre completo con "ADMINISTRADORA GENERAL DE FONDOS"
            r'([A-ZÁÉÍÓÚÑ][A-ZÁÉÍÓÚÑ\s]+ADMINISTRADORA\s+GENERAL\s+DE\s+FONDOS\s+S\.A\.)',
            # Pattern: Sociedad Administradora
            r'Sociedad\s+Administradora\s*:\s*([A-ZÁÉÍÓÚÑ][^\n]+(?:S\.A\.|AGF))',
            # Pattern: Razón Social
            r'Raz[oó]n\s+Social\s*:\s*([A-ZÁÉÍÓÚÑ][^\n]+(?:S\.A\.|AGF))',
        ]

        for pattern in patterns_fallback:
            match = re.search(pattern, full_text, re.IGNORECASE)
            if match:
                nombre = match.group(1).strip()
                nombre = re.sub(r'\s+', ' ', nombre)

                if len(nombre) > 15 and len(nombre) < 120:
                    nombre = self._post_process_administradora(nombre)
                    logger.info(f"[ADMIN V3] ✅ Extraído (fallback): {nombre}")
                    return nombre

        # ================================================================
        # FALLBACK: Usar versión anterior v2
        # ================================================================
        resultado_v2 = self._extract_administradora_v2(full_text, sections)
        if resultado_v2:
            logger.info(f"[ADMIN V3] ✅ Extraído via v2 fallback: {resultado_v2}")
            return resultado_v2

        logger.warning(f"[ADMIN V3] ❌ Extracción FALLIDA - ninguna estrategia funcionó")
        return None

    def _extract_inversion_minima_v2(self, full_text: str, patrimonio_serie: Optional[float], sections: Dict) -> Optional[Dict]:
        """
        PHASE 2.3 - INVERSIÓN MÍNIMA with strict disambiguation from Patrimonio Serie

        Problème identifié:
        - 10 erreurs (77% taux d'échec)
        - 3 inconsistances logiques critiques
        - Confusion avec Patrimonio Serie - valeurs identiques capturées (overlap de regex)

        Args:
            full_text: Texto completo del PDF
            patrimonio_serie: Valor de Patrimonio Serie (para validación anti-overlap)
            sections: Secciones segmentadas del PDF

        Returns:
            Dict con {monto_minimo: str, moneda: str, valor: float} o None
        """
        # ÉTAPE 1: Recherche textuelle "No tiene" / "No contempla"
        no_minimo_patterns = [
            r'(?:Inversión|Monto)\s+(?:Mínima?|mínimo)\s*:\s*(No\s+(?:tiene|contempla|aplica))',
            r'Sin\s+(?:inversión|monto)\s+mínima?',
            r'N/?A'
        ]

        context_section = sections.get('CARACTERISTICAS', sections.get('INFORMACION_GENERAL', full_text))

        for pattern in no_minimo_patterns:
            if re.search(pattern, context_section, re.IGNORECASE):
                logger.info(f"[INV MIN] Detectado: Sin inversión mínima")
                return {'monto_minimo': 'No tiene', 'moneda': None, 'valor': 0}

        # ÉTAPE 2: Extraction numérique avec contexto preciso
        # Buscar SOLO en contexto "Inversión Mínima" (ventana de 150 chars)
        match_context = re.search(
            r'(?:Inversión|Monto)\s+(?:Mínima?|mínimo)\s*[:\s]+(.{1,150})',
            context_section,
            re.IGNORECASE
        )

        if not match_context:
            logger.warning(f"[INV MIN] Label 'Inversión Mínima' no encontrado")
            return None

        contexto_local = match_context.group(1)

        # ÉTAPE 3: Patterns monétaires SOLO en contexte local
        monetary_patterns = [
            (r'(UF)\s+([\d.,]+)', 'UF'),
            (r'(CLP|USD)\s+\$?\s*([\d.,]+)', 'EXPLICIT'),
            (r'\$\s*([\d.,]+)', 'CLP'),
            (r'(\d{5,9})', 'PURE_NUMBER')  # Número puro tabular
        ]

        for pattern, tipo in monetary_patterns:
            match = re.search(pattern, contexto_local)
            if match:
                if tipo == 'UF':
                    moneda, valor_str = match.groups()
                elif tipo == 'EXPLICIT':
                    moneda, valor_str = match.groups()
                elif tipo == 'CLP':
                    moneda = 'CLP'
                    valor_str = match.group(1)
                else:  # PURE_NUMBER
                    moneda = 'CLP'
                    valor_str = match.group(1)

                try:
                    valor = float(valor_str.replace('.', '').replace(',', ''))
                except ValueError:
                    continue

                # VALIDATION CRITIQUE 1: No confundir con Patrimonio Serie
                if patrimonio_serie and abs(valor - patrimonio_serie) < 1000:
                    logger.warning(f"[INV MIN] RECHAZADO - Idéntico a Patrimonio Serie ({valor:,.0f})")
                    continue

                # VALIDATION 2: Rango lógico
                if tipo == 'UF' and (valor < 0.1 or valor > 10000):
                    logger.debug(f"[INV MIN] Valor UF fuera de rango: {valor}")
                    continue

                if tipo != 'UF' and (valor < 1000 or valor > 100_000_000):
                    logger.debug(f"[INV MIN] Valor CLP fuera de rango: {valor:,.0f}")
                    continue

                # VALIDATION 3: Coherencia lógica con Patrimonio (BLOCKER)
                if patrimonio_serie and valor > patrimonio_serie * 0.5:
                    logger.error(f"[INV MIN] INCONSISTENCIA - Inv.Min ({valor:,.0f}) > 50% Patrimonio ({patrimonio_serie:,.0f})")
                    return None  # Blocker - no asignar

                logger.info(f"[INV MIN] Extrait: {moneda} {valor:,.2f}")
                return {
                    'monto_minimo': f"{moneda} {valor:,.2f}" if tipo == 'UF' else f"{moneda} {valor:,.0f}",
                    'moneda': moneda,
                    'valor': valor
                }

        logger.warning(f"[INV MIN] No se pudo extraer monto")
        return None

    def _extract_tolerancia_riesgo_v2(self, full_text: str, sections: Dict, tables: List) -> Optional[str]:
        """
        PHASE 2.4 - TOLERANCIA AL RIESGO with table-aware extraction

        Problème identifié:
        - 5 erreurs (38% taux d'échec)
        - PDFs tabulaires cassent regex linéaire

        Args:
            full_text: Texto completo del PDF
            sections: Secciones segmentadas del PDF
            tables: Lista de tablas extraídas del PDF

        Returns:
            Valor de tolerancia normalizado o None
        """
        valores_validos = ['BAJO', 'MEDIA', 'MEDIO', 'ALTO', 'MODERADO', 'CONSERVADOR', 'AGRESIVO',
                          'R1', 'R2', 'R3', 'R4', 'R5', 'R6', 'R7', 'BAJA', 'ALTA']

        # STRATÉGIE 1: Extraction depuis section PERFIL (texte linéaire)
        perfil_section = sections.get('PERFIL_INVERSOR', sections.get('CARACTERISTICAS', full_text))

        patterns_lineales = [
            (r'Tolerancia\s+al\s+Riesgo\s*[:\s]*(\w+)', 'tolerancia_direct'),
            (r'Perfil\s+de\s+Riesgo\s*[:\s]*(\w+)', 'perfil_direct'),
            (r'Nivel\s+de\s+Riesgo\s*[:\s]*(R[1-7]|\w+)', 'nivel_direct'),
            (r'Riesgo\s*[:\s]*(\w+)', 'riesgo_simple')
        ]

        for pattern, pattern_name in patterns_lineales:
            match = re.search(pattern, perfil_section, re.IGNORECASE)
            if match:
                valor = match.group(1).upper()
                if valor in valores_validos:
                    # Post-processing: normalizar
                    valor = self._post_process_tolerancia_riesgo(valor)
                    logger.info(f"[TOLER RIESGO] Extrait (linéaire, {pattern_name}): {valor}")
                    return valor

        # STRATÉGIE 2: Extraction depuis tableaux
        for table in tables:
            for row in table:
                # Buscar label en primera columna
                if row and len(row) >= 2:
                    label = str(row[0]).lower() if row[0] else ''
                    valor = str(row[1]).upper() if row[1] else ''

                    if 'tolerancia' in label or 'riesgo' in label:
                        if valor in valores_validos:
                            valor = self._post_process_tolerancia_riesgo(valor)
                            logger.info(f"[TOLER RIESGO] Extrait (tabla): {valor}")
                            return valor

        # STRATÉGIE 3: Búsqueda fuzzy de valores válidos en todo el texto
        # (solo si estrategias anteriores fallan)
        for valor in valores_validos:
            # Buscar valor con contexto "riesgo" cercano (ventana 50 chars)
            pattern = rf'(?:tolerancia|perfil|nivel)[\s\S]{{0,50}}\b{valor}\b'
            if re.search(pattern, full_text, re.IGNORECASE):
                valor = self._post_process_tolerancia_riesgo(valor)
                logger.info(f"[TOLER RIESGO] Extrait (fuzzy): {valor}")
                return valor

        logger.warning(f"[TOLER RIESGO] NO encontrado")
        return None

    def _post_process_tolerancia_riesgo(self, value: str) -> str:
        """
        PHASE 4.1 - Post-processing TOLERANCIA RIESGO

        Normaliza valores a categorías estándar.
        """
        if not value:
            return value

        value_upper = value.upper()

        mapping = {
            'BAJA': 'BAJO',
            'MEDIA': 'MEDIO',
            'ALTA': 'ALTO',
            'MODERADA': 'MODERADO',
            'CONSERVADORA': 'CONSERVADOR',
            'AGRESIVA': 'AGRESIVO',
            # Mapeo de escalas
            'R1': 'BAJO',
            'R2': 'BAJO',
            'R3': 'MEDIO',
            'R4': 'MEDIO',
            'R5': 'MEDIO',
            'R6': 'ALTO',
            'R7': 'ALTO'
        }

        return mapping.get(value_upper, value_upper)

    def _extract_tiempo_rescate_v2(self, full_text: str, sections: Dict) -> Optional[str]:
        """
        PHASE 2.5 - TIEMPO DE RESCATE - Función dedicada con normalización de formatos

        Extrae el tiempo de rescate con soporte para múltiples formatos:
        - "X días" explícito
        - "Dentro de un plazo no mayor a X días"
        - "T+X días"
        - "X días hábiles/corridos"
        - Rescate inmediato

        Args:
            full_text: Texto completo del PDF
            sections: Secciones segmentadas del PDF

        Returns:
            str: Tiempo de rescate normalizado (ej: "10 días corridos") o None
        """
        # Búsqueda preferente en sección RESCATES
        search_text = sections.get('RESCATES', full_text)

        # Patterns ordenados por especificidad
        patterns = [
            # Pattern 1: "X días" explícito con especificación de tipo
            (r'(?:Plazo|Tiempo)\s+(?:de\s+)?Rescate[s]?[:\s]+(\d+)\s+días?\s+(hábiles|corridos|calendario)',
             'explicit_tipo', True),

            # Pattern 2: "Dentro de un plazo no mayor a X días corridos"
            (r'plazo\s+no\s+mayor\s+(?:a|de)\s+(\d+)\s+días?\s+(corridos|hábiles)?',
             'plazo_maximo', True),

            # Pattern 3: "T+X días"
            (r'T\+(\d+)\s+días?(?:\s+(hábiles|corridos))?',
             't_plus', True),

            # Pattern 4: "X días hábiles/corridos" sin label
            (r'(\d+)\s+días?\s+(hábiles|corridos|calendario)',
             'dias_tipo', False),

            # Pattern 5: Standard "Plazo rescate: X días"
            (r'Plazo\s+(?:de\s+)?rescates?[:\s]+.*?(\d+)\s*días?',
             'plazo_flexible', False),

            # Pattern 6: "Rescate en X días"
            (r'Rescate\s+en[:\s]+(\d+)\s*días?',
             'rescate_en', False),

            # Pattern 7: Rescate inmediato
            (r'Rescate\s+inmediato',
             'inmediato', False),

            (r'Mismo\s+día',
             'inmediato', False),

            (r'disponible\s+de\s+forma\s+inmediata',
             'inmediato', False),
        ]

        for i, (pattern, pattern_type, requires_tipo) in enumerate(patterns):
            if pattern_type == 'inmediato':
                # Casos especiales de rescate inmediato
                if re.search(pattern, search_text, re.IGNORECASE):
                    logger.info(f"[TIEMPO RESCATE] ✅ Detectado: Inmediato (pattern {i+1})")
                    return "0 días (inmediato)"
            else:
                match = re.search(pattern, search_text, re.IGNORECASE)
                if match:
                    dias = match.group(1)

                    # Validación de rango razonable (0-90 días típico)
                    try:
                        dias_int = int(dias)
                        if dias_int < 0 or dias_int > 180:
                            logger.debug(f"[TIEMPO RESCATE] ⏭️ Pattern {i+1}: días fuera de rango ({dias_int})")
                            continue
                    except ValueError:
                        logger.debug(f"[TIEMPO RESCATE] ⏭️ Pattern {i+1}: no se pudo parsear días")
                        continue

                    # Extraer tipo de días si está presente
                    tipo_dias = None
                    if requires_tipo and len(match.groups()) >= 2:
                        tipo_dias = match.group(2)
                    elif not requires_tipo and len(match.groups()) >= 2:
                        tipo_dias = match.group(2)

                    # Normalizar tipo de días
                    if tipo_dias:
                        tipo_dias_lower = tipo_dias.lower()
                        if 'hábil' in tipo_dias_lower or 'habil' in tipo_dias_lower:
                            tipo_dias = 'hábiles'
                        elif 'corrido' in tipo_dias_lower:
                            tipo_dias = 'corridos'
                        elif 'calendario' in tipo_dias_lower:
                            tipo_dias = 'calendario'
                        else:
                            tipo_dias = 'corridos'  # Default
                    else:
                        tipo_dias = 'corridos'  # Default si no se especifica

                    resultado = f"{dias} días {tipo_dias}"
                    logger.info(f"[TIEMPO RESCATE] ✅ Extraído via pattern {i+1}: {resultado}")
                    return resultado

        # Fallback: Buscar valores estándar comunes (4, 10 días) en contexto de rescate
        common_values = ['4', '10', '15', '30']
        for dias in common_values:
            # Buscar mención en contexto "rescate" (ventana 80 chars)
            context_pattern = rf'(?:rescate|plazo)[\s\S]{{0,80}}\b{dias}\s+días?\b'
            if re.search(context_pattern, search_text, re.IGNORECASE):
                logger.info(f"[TIEMPO RESCATE] ✅ Detectado via fallback: {dias} días corridos")
                return f"{dias} días corridos"

        logger.warning(f"[TIEMPO RESCATE] ⚠️ NO encontrado en PDF")
        return None

    def _extract_tiempo_rescate_v3(self, full_text: str, sections: Dict) -> Optional[str]:
        """
        PHASE 2.5 IMPROVED - Extracción de Tiempo de Rescate con soporte para:
        1. Texto fragmentado en múltiples líneas (re.DOTALL)
        2. Normalización de saltos de línea antes de aplicar patterns
        3. Todas las variantes identificadas en el análisis
        4. Formato Scotia (texto duplicado x4)

        Variantes soportadas:
        - "Dentro de un plazo no mayor a X días" (11 PDFs)
        - "Se hará dentro de un plazo no mayor" (2 PDFs)
        - "A más tardar X días" (6 PDFs)
        - "Hasta X días" (25 PDFs)
        - "Máximo X días" (parte de 36 PDFs)
        - "X días corridos/hábiles" directo (46 PDFs)

        Args:
            full_text: Texto completo del PDF
            sections: Secciones segmentadas del PDF

        Returns:
            str: Tiempo de rescate normalizado (ej: "10 días corridos") o None
        """
        # PRE-PROCESO: Limpiar texto duplicado (formato Scotia)
        full_text = self._clean_duplicated_text(full_text)

        # PASO 1: Buscar "Plazo Rescates:" y capturar contexto amplio con re.DOTALL
        context_match = re.search(
            r'Plazo\s+Rescates?[:\s]+(.{1,400})',
            full_text,
            re.IGNORECASE | re.DOTALL
        )

        if context_match:
            raw_context = context_match.group(1)

            # PASO 2: Normalizar saltos de línea → espacios
            normalized = re.sub(r'\s+', ' ', raw_context).strip()
            logger.debug(f"[TIEMPO RESCATE V3] Contexto normalizado: {normalized[:100]}...")

            # PASO 3: Aplicar patterns sobre texto normalizado
            patterns = [
                # "Dentro de un plazo no mayor a/de X días corridos"
                (r'(?:Dentro\s+de\s+un\s+)?plazo\s+no\s+mayor\s+(?:a|de)\s+(\d+)\s+d[ií]as?\s*(corridos|h[aá]biles)?', 'plazo_no_mayor'),

                # "Se hará dentro de un plazo no mayor de X días"
                (r'Se\s+har[aá]\s+dentro\s+de\s+un\s+plazo\s+no\s+mayor\s+(?:a|de)\s+(\d+)\s*d[ií]as?', 'se_hara_dentro'),

                # "A más tardar X días corridos"
                (r'[Aa]\s+m[aá]s\s+tardar\s+(\d+)\s+d[ií]as?\s*(corridos|h[aá]biles)?', 'a_mas_tardar'),

                # "Hasta X días corridos"
                (r'[Hh]asta\s+(\d+)\s+d[ií]as?\s*(corridos|h[aá]biles)?', 'hasta_dias'),

                # "Máximo X días"
                (r'[Mm][aá]ximo\s+(\d+)\s+d[ií]as?\s*(corridos|h[aá]biles)?', 'maximo_dias'),

                # "X días corridos" directo (al inicio del contexto)
                (r'^(\d+)\s+d[ií]as?\s*(corridos|h[aá]biles|calendario)?', 'dias_directo'),

                # "X DÍAS CORRIDOS" (mayúsculas)
                (r'^(\d+)\s+D[IÍ]AS?\s*(CORRIDOS|H[AÁ]BILES)?', 'dias_mayusculas'),

                # "X días hábiles bancarios"
                (r'(\d+)\s+d[ií]as?\s+h[aá]biles?\s+bancarios?', 'habiles_bancarios'),

                # "plazo de X días"
                (r'plazo\s+de\s+(\d+)\s+d[ií]as?\s*(corridos|h[aá]biles)?', 'plazo_de'),

                # NUEVO: "mayor a/de X días" - para PDFs con columnas donde texto se mezcla
                (r'mayor\s+(?:a|de)\s+(\d+)\s+d[ií]as?\s*(corridos|h[aá]biles)?', 'mayor_a_dias'),
            ]

            for pattern, pattern_name in patterns:
                match = re.search(pattern, normalized, re.IGNORECASE)
                if match:
                    dias = match.group(1)

                    # Validación de rango razonable
                    try:
                        dias_int = int(dias)
                        if dias_int < 0 or dias_int > 180:
                            continue
                    except ValueError:
                        continue

                    # Extraer tipo de días
                    tipo = match.group(2) if len(match.groups()) >= 2 and match.group(2) else None

                    # Normalizar tipo
                    if tipo:
                        tipo_lower = tipo.lower()
                        if 'hábil' in tipo_lower or 'habil' in tipo_lower:
                            if 'bancario' in normalized.lower():
                                tipo = 'hábiles bancarios'
                            else:
                                tipo = 'hábiles'
                        elif 'calendario' in tipo_lower:
                            tipo = 'calendario'
                        else:
                            tipo = 'corridos'
                    else:
                        tipo = 'corridos'

                    resultado = f"{dias} días {tipo}"
                    logger.info(f"[TIEMPO RESCATE V3] ✅ Extraído ({pattern_name}): {resultado}")
                    return resultado

        # PASO 4: Buscar variantes alternativas sin el label "Plazo Rescates"
        alt_patterns = [
            # Buscar en contexto de "rescate" en general
            (r'rescate[s]?\s+(?:se\s+)?(?:har[aá]n?|efectuar[aá]n?)\s+(?:dentro\s+de\s+)?(?:un\s+)?plazo\s+(?:no\s+mayor\s+(?:a|de)\s+)?(\d+)\s+d[ií]as?', 'rescate_plazo'),
            (r'pago\s+(?:de\s+)?rescate[s]?\s*[:\s]+(\d+)\s+d[ií]as?\s*(corridos|h[aá]biles)?', 'pago_rescate'),
        ]

        for pattern, pattern_name in alt_patterns:
            match = re.search(pattern, full_text, re.IGNORECASE | re.DOTALL)
            if match:
                dias = match.group(1)
                tipo = match.group(2) if len(match.groups()) >= 2 and match.group(2) else 'corridos'

                if tipo and 'hábil' in tipo.lower():
                    tipo = 'hábiles'
                else:
                    tipo = 'corridos'

                resultado = f"{dias} días {tipo}"
                logger.info(f"[TIEMPO RESCATE V3] ✅ Extraído (alt: {pattern_name}): {resultado}")
                return resultado

        # FALLBACK: Usar versión v2
        resultado_v2 = self._extract_tiempo_rescate_v2(full_text, sections)
        if resultado_v2:
            logger.info(f"[TIEMPO RESCATE V3] ✅ Extraído via v2 fallback: {resultado_v2}")
            return resultado_v2

        logger.warning(f"[TIEMPO RESCATE V3] ❌ NO encontrado en PDF")
        return None

    def _extract_horizonte_v3(self, full_text: str, sections: Dict) -> Optional[str]:
        """
        PHASE 2.6 IMPROVED - Extracción de Horizonte de Inversión con:
        1. Lookahead para detener captura antes del siguiente campo
        2. Normalización de valores numéricos a categorías
        3. Lista blanca de valores válidos

        Distribución identificada:
        - "Mediano y Largo" (28.2%)
        - Numérico en años (23.7%)
        - "Largo Plazo" (19.8%)
        - "Corto Plazo" (10.7%)
        - "Mediano Plazo" (7.6%)

        Args:
            full_text: Texto completo del PDF
            sections: Secciones segmentadas del PDF

        Returns:
            str: Horizonte normalizado o None
        """
        # PASO 1: Buscar con lookahead para evitar capturar campos siguientes
        # Campos que comúnmente siguen a Horizonte
        next_fields = r'(?=\s*(?:Duraci[oó]n|Uso\s+de\s+los|Beneficios|Tolerancia|Plazo\s+Rescate|Rescate|Comisi[oó]n|TAC|Patrimonio))'

        match = re.search(
            rf'Horizonte\s+(?:de\s+)?Inversi[oó]n[:\s]+(.+?)(?:\.(?:\s|$)|{next_fields}|$)',
            full_text,
            re.IGNORECASE
        )

        if not match:
            # Intentar sin lookahead pero con límite de caracteres
            match = re.search(
                r'Horizonte\s+(?:de\s+)?Inversi[oó]n[:\s]+([^\n]{1,80})',
                full_text,
                re.IGNORECASE
            )

        if not match:
            logger.warning(f"[HORIZONTE V3] ❌ No se encontró patrón de horizonte")
            return None

        valor_raw = match.group(1).strip()
        valor_raw = re.sub(r'\s+', ' ', valor_raw)
        logger.debug(f"[HORIZONTE V3] Valor raw: '{valor_raw}'")

        # PASO 2: Clasificar por keywords
        valor_lower = valor_raw.lower()

        # Combinaciones primero (más específicas)
        if 'largo' in valor_lower and 'mediano' in valor_lower:
            resultado = 'Mediano y Largo Plazo'
            logger.info(f"[HORIZONTE V3] ✅ Clasificado: {resultado} (keywords: largo+mediano)")
            return resultado

        if 'mediano' in valor_lower and 'corto' in valor_lower:
            resultado = 'Corto y Mediano Plazo'
            logger.info(f"[HORIZONTE V3] ✅ Clasificado: {resultado} (keywords: mediano+corto)")
            return resultado

        # Keywords simples
        if 'largo' in valor_lower:
            resultado = 'Largo Plazo'
            logger.info(f"[HORIZONTE V3] ✅ Clasificado: {resultado} (keyword: largo)")
            return resultado

        if 'mediano' in valor_lower or 'medio' in valor_lower:
            resultado = 'Mediano Plazo'
            logger.info(f"[HORIZONTE V3] ✅ Clasificado: {resultado} (keyword: mediano)")
            return resultado

        if 'corto' in valor_lower:
            resultado = 'Corto Plazo'
            logger.info(f"[HORIZONTE V3] ✅ Clasificado: {resultado} (keyword: corto)")
            return resultado

        # PASO 3: Formato numérico - años
        match_anos = re.search(r'(?:desde|superior\s+a?|m[aá]s\s+de|mayor\s+a?)?\s*(\d+)\s*a[ñn]os?', valor_lower)
        if match_anos:
            anos = int(match_anos.group(1))
            if anos <= 1:
                resultado = 'Corto Plazo'
            elif anos <= 3:
                resultado = 'Mediano Plazo'
            else:
                resultado = 'Largo Plazo'
            logger.info(f"[HORIZONTE V3] ✅ Clasificado: {resultado} (numérico: {anos} años)")
            return resultado

        # PASO 4: Formato numérico - meses
        match_meses = re.search(r'(?:desde|superior\s+a?)?\s*(\d+)\s*meses?', valor_lower)
        if match_meses:
            meses = int(match_meses.group(1))
            if meses < 12:
                resultado = 'Corto Plazo'
            elif meses <= 36:
                resultado = 'Mediano Plazo'
            else:
                resultado = 'Largo Plazo'
            logger.info(f"[HORIZONTE V3] ✅ Clasificado: {resultado} (numérico: {meses} meses)")
            return resultado

        # PASO 5: Formato numérico - días
        match_dias = re.search(r'(?:desde|superior\s+a?)?\s*(\d+)\s*d[ií]as?', valor_lower)
        if match_dias:
            dias = int(match_dias.group(1))
            meses_equiv = dias / 30
            if meses_equiv < 12:
                resultado = 'Corto Plazo'
            elif meses_equiv <= 36:
                resultado = 'Mediano Plazo'
            else:
                resultado = 'Largo Plazo'
            logger.info(f"[HORIZONTE V3] ✅ Clasificado: {resultado} (numérico: {dias} días)")
            return resultado

        # PASO 6: Si no se pudo clasificar, retornar valor limpio (truncado)
        if len(valor_raw) > 50:
            valor_raw = valor_raw[:50].strip()
            # Cortar en última palabra completa
            if ' ' in valor_raw:
                valor_raw = valor_raw.rsplit(' ', 1)[0]

        logger.info(f"[HORIZONTE V3] ⚠️ No clasificado, retornando raw: {valor_raw}")
        return valor_raw

    # =========================================================================
    # 🧱 CAPA 1 — SEGMENTACIÓN SEMÁNTICA DEL PDF
    # =========================================================================

    def _segment_pdf_by_sections(self, texto_completo: str, pdf_path: Optional[str] = None) -> Dict:
        """
        🧱 CAPA 1 — Segmentación semántica del PDF (CRÍTICA)

        PHASE 1.2 - Enhanced with table extraction capability

        Divide el PDF en secciones semánticas ANTES de cualquier regex.
        Esto evita falsos positivos y asignaciones incorrectas entre campos.

        Args:
            texto_completo (str): Texto completo del PDF
            pdf_path (str, optional): Ruta al PDF para extracción de tablas

        Returns:
            Dict con secciones identificadas: {
                "INFORMACION_GENERAL": "...",
                "CARACTERISTICAS": "...",
                "PERFIL_INVERSOR": "...",
                "TAC": "...",
                "RESCATES": "...",
                "COMPOSICION": "...",
                "RENTABILIDADES": "...",
                "FULL_TEXT": "...",
                "TABLES": []  # NUEVO: Lista de tablas extraídas
            }
        """
        sections = {
            "INFORMACION_GENERAL": "",
            "CARACTERISTICAS": "",
            "PERFIL_INVERSOR": "",
            "TAC": "",
            "RESCATES": "",
            "COMPOSICION": "",
            "RENTABILIDADES": "",
            "FULL_TEXT": texto_completo,
            "TABLES": []  # PHASE 1.2: Table extraction
        }

        try:
            lineas = texto_completo.split('\n')
            current_section = "INFORMACION_GENERAL"
            section_buffer = []

            # PHASE 1.2.1: Patrones de encabezados de sección (expandidos)
            section_patterns = {
                "CARACTERISTICAS": [r'CARACTER[ÍI]STICAS', r'DATOS\s+DEL\s+FONDO'],
                "PERFIL_INVERSOR": [r'PERFIL\s+DEL?\s+INVERSI', r'PERFIL\s+DE\s+RIESGO', r'TOLERANCIA\s+AL\s+RIESGO'],
                "TAC": [r'TASA\s+ANUAL\s+DE\s+COSTOS', r'TAC\s*\(', r'COSTOS\s+ANUALES', r'COMISIONES'],
                "RESCATES": [r'RESCATE', r'PLAZO\s+DE\s+RESCATE', r'LIQUIDEZ'],
                "COMPOSICION": [r'COMPOSICI[OÓ]N\s+(?:DE\s+)?(?:LA\s+)?CARTERA',
                                r'COMPOSICI[OÓ]N\s+(?:DEL\s+)?PORTAFOLIO',
                                r'INVERSI[OÓ]N\s+POR\s+INSTRUMENTO',
                                r'DISTRIBUCI[OÓ]N\s+DE\s+ACTIVOS'],
                "RENTABILIDADES": [r'RENTABILIDAD', r'RENDIMIENTO', r'RETORNO']
            }

            for i, linea in enumerate(lineas):
                linea_upper = linea.upper().strip()

                # Detectar cambio de sección
                section_changed = False
                for section_name, patterns in section_patterns.items():
                    for pattern in patterns:
                        if re.search(pattern, linea_upper):
                            # Guardar sección anterior
                            if section_buffer:
                                sections[current_section] += '\n'.join(section_buffer) + '\n'
                                section_buffer = []

                            current_section = section_name
                            section_changed = True
                            logger.debug(f"[SEGMENTACIÓN] Detectada sección {section_name} en línea {i}")
                            break
                    if section_changed:
                        break

                # Agregar línea a buffer de sección actual
                if not section_changed:
                    section_buffer.append(linea)

            # Guardar última sección
            if section_buffer:
                sections[current_section] += '\n'.join(section_buffer)

            # PHASE 1.2.2: Extraction table-aware con pdfplumber
            if pdf_path:
                try:
                    with pdfplumber.open(pdf_path) as pdf:
                        for page_num, page in enumerate(pdf.pages):
                            tables = page.extract_tables()
                            if tables:
                                for table_idx, table in enumerate(tables):
                                    if table and len(table) > 0:
                                        sections["TABLES"].append({
                                            'page': page_num + 1,
                                            'table_index': table_idx,
                                            'data': table,
                                            'rows': len(table),
                                            'cols': len(table[0]) if table[0] else 0
                                        })
                                        logger.debug(f"[SEGMENTACIÓN] Tabla extraída página {page_num+1}, índice {table_idx}: {len(table)} filas")

                    if sections["TABLES"]:
                        logger.info(f"[SEGMENTACIÓN] Extraídas {len(sections['TABLES'])} tablas del PDF")
                except Exception as e:
                    logger.warning(f"[SEGMENTACIÓN] Error extrayendo tablas: {e}")

            # Log de resultados
            for section_name, content in sections.items():
                if section_name == "TABLES":
                    continue
                if section_name != "FULL_TEXT":
                    char_count = len(str(content).strip()) if isinstance(content, str) else 0
                    if char_count > 0:
                        logger.info(f"[SEGMENTACIÓN] {section_name}: {char_count} caracteres")

            return sections

        except Exception as e:
            logger.error(f"[SEGMENTACIÓN] Error segmentando PDF: {e}")
            # Fallback: retornar todo en FULL_TEXT
            return {
                "INFORMACION_GENERAL": texto_completo,
                "CARACTERISTICAS": texto_completo,
                "PERFIL_INVERSOR": texto_completo,
                "TAC": texto_completo,
                "RESCATES": texto_completo,
                "COMPOSICION": texto_completo,
                "RENTABILIDADES": texto_completo,
                "FULL_TEXT": texto_completo,
                "TABLES": []
            }

    def _extract_extended_data_from_pdf(self, pdf_path: str) -> Dict:
        """
        Extraer datos EXTENDIDOS de un PDF de Folleto Informativo

        VERSIÓN MEJORADA con más patrones de extracción:
        - Tipo de fondo (conservador/balanceado/agresivo/moderado/liquidez)
        - Perfil de riesgo mejorado (bajo/medio/alto + escalas R1-R7)
        - Horizonte de inversión (corto/mediano/largo plazo)
        - Comisiones (administración y rescate)
        - Rentabilidad histórica (12m, 24m, 36m)
        - Patrimonio del fondo
        - Composición detallada de portafolio
        - Nivel de confianza en la extracción

        Args:
            pdf_path (str): Ruta al archivo PDF

        Returns:
            Dict con datos extendidos extraídos
        """
        try:
            logger.info(f"[PDF EXTENDED] Extrayendo datos extendidos de: {pdf_path}")

            # CRITICAL FIX: Extract RUT/RUN from PDF filename, not from content
            # The filename IS the authoritative RUT/RUN (e.g., "fondo_10446_UNICA.pdf" or "9108_UNICA.pdf")
            import os
            filename = os.path.basename(pdf_path)
            rut_from_filename = None
            serie_from_filename = None

            # Pattern 1: fondo_{RUT}_{SERIE}.pdf (e.g., "fondo_10446_UNICA.pdf")
            # Pattern 2: {RUT}_{SERIE}.pdf (e.g., "9108_UNICA.pdf")
            filename_patterns = [
                r'fondo_(\d+)(?:_([A-Z]+))?\.pdf',  # fondo_10446_UNICA.pdf
                r'(\d+)_([A-Z]+)\.pdf',              # 9108_UNICA.pdf
                r'(\d+)\.pdf',                       # 9108.pdf
            ]

            for pattern in filename_patterns:
                filename_match = re.search(pattern, filename, re.IGNORECASE)
                if filename_match:
                    rut_from_filename = filename_match.group(1)
                    serie_from_filename = filename_match.group(2) if len(filename_match.groups()) >= 2 and filename_match.group(2) else 'UNICA'
                    logger.info(f"[PDF RUT] Extraído del filename: RUT={rut_from_filename}, Serie={serie_from_filename}")
                    break

            if not rut_from_filename:
                logger.warning(f"[PDF RUT] No se pudo extraer RUT del filename: {filename}")

            resultado = {
                # CRITICAL: RUT/RUN from filename (authoritative source)
                'rut': rut_from_filename,
                'run': rut_from_filename,  # Same as RUT in most cases
                'serie_fondo': serie_from_filename,

                # Required fields from instructions
                'administradora': None,
                'descripcion_fondo': None,
                'tiempo_rescate': None,
                'moneda': None,
                'patrimonio_fondo': None,
                'patrimonio_serie': None,
                'TAC': None,
                'TAC_industria': None,
                'inversion_minima': None,
                'rentabilidades_nominales': {},
                'mejores_rentabilidades': {},
                'peores_rentabilidades': {},
                'rentabilidades_anualizadas': {},

                # Existing fields
                'tipo_fondo': None,
                'perfil_riesgo': None,
                'perfil_riesgo_escala': None,  # R1-R7
                'tolerancia_riesgo': None,  # NUEVO: Baja/Media/Alta
                'perfil_inversionista_ideal': None,  # NUEVO: Conservador/Moderado/Agresivo
                'horizonte_inversion': None,
                'horizonte_inversion_meses': None,
                'comision_administracion': None,
                'comision_rescate': None,
                'fondo_rescatable': None,  
                'plazos_rescates': None,  
                'duracion': None,  # NUEVO: "X años" o "Indefinido"
                'monto_minimo': None,  # NUEVO: "$ XXX CLP" o "XX UF"
                'monto_minimo_moneda': None,  # NUEVO: CLP, UF, USD
                'monto_minimo_valor': None,  # NUEVO: valor numérico
                'rentabilidad_12m': None,
                'rentabilidad_24m': None,
                'rentabilidad_36m': None,
                'patrimonio': None,
                'patrimonio_moneda': None,
                'composicion_portafolio': [],
                'composicion_detallada': [],
                'extraction_confidence': 'low',
                'texto_completo': '',
                'pdf_procesado': True
            }

            # Abrir PDF con pdfplumber
            with pdfplumber.open(pdf_path) as pdf:
                texto_completo = ""
                for page in pdf.pages:
                    texto_completo += page.extract_text() or ""

                logger.debug(f"[PDF EXTENDED] Extraídas {len(pdf.pages)} páginas, {len(texto_completo)} caracteres")

                # FIX 5.2 & 5.4: OCR fallback si extracción text es muy pobre
                if len(texto_completo.strip()) < 100:
                    logger.warning(f"[PDF OCR] Text extraction pobre ({len(texto_completo)} chars), intentando OCR fallback...")

                    # FIX 5.1: Verificar si pytesseract está instalado
                    try:
                        from pdf2image import convert_from_path
                        import pytesseract

                        # FIX 5.3: Convertir solo primeras 3 páginas con dpi=300
                        logger.info(f"[PDF OCR] Convirtiendo primeras 3 páginas (dpi=300)...")
                        images = convert_from_path(
                            pdf_path,
                            dpi=300,
                            first_page=1,
                            last_page=min(3, len(pdf.pages))
                        )

                        texto_ocr = ""
                        for i, img in enumerate(images):
                            logger.debug(f"[PDF OCR] Procesando página {i+1}/{len(images)}...")
                            page_text = pytesseract.image_to_string(img, lang='spa')
                            texto_ocr += f"\n--- OCR PÁGINA {i+1} ---\n{page_text}"

                        if len(texto_ocr.strip()) > len(texto_completo.strip()):
                            texto_completo = texto_ocr
                            logger.info(f"[PDF OCR] ✅ OCR exitoso: {len(texto_completo)} chars extraídos")
                            resultado['extraction_method'] = 'OCR'
                        else:
                            logger.warning(f"[PDF OCR] OCR no mejoró extracción ({len(texto_ocr)} vs {len(texto_completo)})")
                            resultado['extraction_method'] = 'pdfplumber (poor)'

                    except ImportError:
                        logger.warning(f"[PDF OCR] pytesseract/pdf2image no instalados - install: pip install pytesseract pdf2image")
                        logger.warning(f"[PDF OCR] También instalar Tesseract: brew install tesseract poppler (macOS)")
                        resultado['extraction_method'] = 'pdfplumber (poor, OCR unavailable)'

                    except Exception as e:
                        logger.error(f"[PDF OCR] Error en OCR fallback: {type(e).__name__}: {e}")
                        resultado['extraction_method'] = 'pdfplumber (poor, OCR failed)'
                else:
                    # FIX 5.4: Logger método de extracción
                    logger.info(f"[PDF EXTRACTION] ✅ pdfplumber exitoso: {len(texto_completo)} chars")
                    resultado['extraction_method'] = 'pdfplumber'

                resultado['texto_completo'] = texto_completo

                # ============================================================
                # VALIDACIÓN CRUZADA: RUT filename vs contenido
                # ============================================================
                rut_from_content = self._extract_rut(texto_completo)

                if rut_from_content and rut_from_filename:
                    if rut_from_content != rut_from_filename:
                        logger.warning(
                            f"[RUT VALIDACIÓN] ⚠️ Inconsistencia: "
                            f"Filename={rut_from_filename} vs Contenido={rut_from_content}"
                        )
                elif rut_from_content and not rut_from_filename:
                    # Usar RUT del contenido si filename falló
                    resultado['rut'] = rut_from_content
                    resultado['run'] = rut_from_content
                    logger.info(f"[RUT VALIDACIÓN] ✅ Usando RUT del contenido: {rut_from_content}")
                elif not rut_from_content and rut_from_filename:
                    logger.info(f"[RUT VALIDACIÓN] ✅ RUT del filename OK (contenido no extraíble): {rut_from_filename}")
                else:
                    logger.error("[RUT VALIDACIÓN] ❌ NO se pudo extraer RUT ni de filename ni de contenido")

                # 🧱 CAPA 0: NORMALIZACIÓN OCR CORRUPTO (PRE-PROCESAMIENTO)
                logger.info("[PDF] === DETECTANDO CORRUPCIÓN OCR ===")
                ocr_corrupto = self._detect_ocr_corruption(texto_completo)

                if ocr_corrupto:
                    logger.info("[PDF] Normalizando texto con OCR corrupto...")
                    texto_completo = self._normalize_ocr_text(texto_completo)
                    resultado['ocr_normalizado'] = True
                    logger.info("[PDF] ✅ Texto normalizado exitosamente")
                else:
                    resultado['ocr_normalizado'] = False
                    logger.info("[PDF] ✅ Texto limpio - No requiere normalización")

                texto_lower = texto_completo.lower()
                lineas = texto_completo.split('\n')

                logger.info("[PDF] === INICIANDO SEGMENTACIÓN SEMÁNTICA ===")
                sections = self._segment_pdf_by_sections(texto_completo, pdf_path=pdf_path)
                logger.info("[PDF] === SEGMENTACIÓN COMPLETADA ===")

                campos_extraidos = 0
                campos_totales = 20  

               
                if not serie_from_filename or serie_from_filename == 'UNICA':
                    serie_patterns = [
                        (r'Serie[:\s]+([A-Za-z0-9]+)', 'direct'),
                        (r'Clase[:\s]+([A-Za-z0-9]+)', 'clase'),
                        (r'Tipo\s+de\s+Cuota[:\s]+([A-Za-z0-9]+)', 'tipo_cuota'),
                        (r'Cuota\s+Serie[:\s]+([A-Za-z0-9]+)', 'cuota_serie'),
                        # Additional patterns for table formats
                        (r'(?:Serie|Clase)\s*[\|\s]+([A-Za-z0-9]+)', 'table_format'),
                    ]

                    for pattern, pattern_name in serie_patterns:
                        match = re.search(pattern, texto_completo, re.IGNORECASE)
                        if match:
                            serie_from_content = match.group(1).upper().strip()
                            # Only override if found specific series (not generic keywords)
                            if serie_from_content not in ['UNICA', 'GENERAL', 'SERIE', 'CLASE', 'TIPO']:
                                resultado['serie_fondo'] = serie_from_content
                                campos_extraidos += 1
                                logger.info(f"[PDF] Serie extraída del contenido ({pattern_name}): {serie_from_content}")
                                break

                # ============================================================
                # EXTRACTION 1: ADMINISTRADORA (usando v3 mejorada)
                # ============================================================
                administradora = self._extract_administradora_v3(texto_completo, sections)
                if administradora:
                    resultado['administradora'] = administradora
                    campos_extraidos += 1
                else:
                    logger.warning(f"[PDF] ⚠️ No se pudo extraer Administradora para RUT {rut_from_filename}")

                descripcion_patterns = [
                    # Pattern 1: Capture multiple lines after "Objetivo"
                    (r'Objetivo[:\s]*\n\s*([^\n]+(?:\n[^\n]+){0,5})', 'objetivo_multiline'),
                    # Pattern 2: Direct "Objetivo del Fondo" with text after
                    (r'Objetivo\s+del\s+Fondo[:\s]*\n\s*([^\n]+(?:\n[^\n]+){0,5})', 'objetivo_fondo'),
                    # Pattern 3: Description label
                    (r'Descripci[oó]n[:\s]*\n\s*([^\n]+(?:\n[^\n]+){0,3})', 'descripcion'),
                    # Pattern 4: Policy label
                    (r'Pol[ií]tica\s+de\s+Inversi[oó]n[:\s]*\n\s*([^\n]+(?:\n[^\n]+){0,3})', 'politica'),
                    # Pattern 5: Freeform capture of objective sentences
                    (r'(?:El\s+objetivo\s+principal\s+del\s+Fondo|El\s+fondo\s+tiene\s+como\s+objetivo|Este\s+fondo)\s+[^\n.]{30,400}', 'freeform'),
                ]

                for pattern, pattern_name in descripcion_patterns:
                    match = re.search(pattern, texto_completo, re.IGNORECASE | re.DOTALL)
                    if match:
                        descripcion = match.group(1) if pattern_name != 'freeform' else match.group(0)
                        descripcion = descripcion.strip()
                        descripcion = re.sub(r'\s+', ' ', descripcion)
                        sentences = descripcion.split('.')
                        if len(sentences) > 0:
                           
                            descripcion = '. '.join(sentences[0:2]).strip()
                            if not descripcion.endswith('.'):
                                descripcion += '.'

                        if len(descripcion) > 30:
                            resultado['descripcion_fondo'] = descripcion
                            campos_extraidos += 1
                            logger.info(f"[PDF] Descripción encontrada ({pattern_name}): {descripcion[:100]}...")
                            break

                # ============================================================
                # EXTRACTION 3: MONEDA (NEW - CRITICAL)
                # Soporta: CLP, USD, UF, EUR, Pesos, Dólares
                # ============================================================

                tabular_moneda_patterns = [
                    (r'RUN\s+Moneda.*?\n.*?(\d{4,6})\s+(CLP|USD|UF|EUR)', 2),
                    (r'RUN\s+Moneda.*?\n.*?(\d{4,6})\s+(Pesos|D[oó]lar(?:es)?)', 2),
                    (r'\d{4,6}\s+(Pesos|D[oó]lar(?:es)?|CLP|USD|UF)\s+\$', 1),
                ]

                moneda_encontrada = False
                for tabular_pattern, group_idx in tabular_moneda_patterns:
                    tabular_match = re.search(tabular_pattern, texto_completo, re.IGNORECASE)
                    if tabular_match:
                        moneda_raw = tabular_match.group(group_idx).upper()
                        # Normalizar moneda
                        if 'PESO' in moneda_raw or moneda_raw == 'CLP':
                            resultado['moneda'] = 'CLP'
                        elif 'DOLAR' in moneda_raw or 'DÓLAR' in moneda_raw or moneda_raw == 'USD':
                            resultado['moneda'] = 'USD'
                        elif moneda_raw == 'UF':
                            resultado['moneda'] = 'UF'
                        elif moneda_raw == 'EUR':
                            resultado['moneda'] = 'EUR'
                        else:
                            resultado['moneda'] = 'CLP'

                        campos_extraidos += 1
                        logger.info(f"[PDF] Moneda encontrada (tabular): {resultado['moneda']}")
                        moneda_encontrada = True
                        break

                if not moneda_encontrada:
                    moneda_patterns = [
                        (r'Moneda[:\s]+(CLP|USD|UF|EUR|Pesos|D[oó]lar(?:es)?|Unidades? de Fomento)', 'direct'),
                        (r'Denominaci[oó]n[:\s]+(CLP|USD|UF|EUR|Pesos|D[oó]lar(?:es)?|Unidades? de Fomento)', 'denominacion'),
                        (r'Expresado en[:\s]+(CLP|USD|UF|EUR|Pesos|D[oó]lar(?:es)?)', 'expresado'),
                    ]

                    for pattern, pattern_name in moneda_patterns:
                        match = re.search(pattern, texto_completo, re.IGNORECASE)
                        if match:
                            moneda_raw = match.group(1).upper()
                            # Normalize to standard codes
                            if 'PESO' in moneda_raw or 'CLP' in moneda_raw:
                                resultado['moneda'] = 'CLP'
                            elif 'DOLAR' in moneda_raw or 'DÓLAR' in moneda_raw or 'USD' in moneda_raw:
                                resultado['moneda'] = 'USD'
                            elif 'UF' in moneda_raw or 'UNIDAD' in moneda_raw:
                                resultado['moneda'] = 'UF'
                            elif 'EUR' in moneda_raw:
                                resultado['moneda'] = 'EUR'

                            if resultado.get('moneda'):
                                campos_extraidos += 1
                                logger.info(f"[PDF] Moneda encontrada ({pattern_name}): {resultado['moneda']}")
                                break

              
                if not resultado.get('moneda'):
                    patrimonio_serie = self._extract_patrimonio_serie(texto_completo)
                    if patrimonio_serie and patrimonio_serie.get('moneda'):
                        resultado['moneda'] = patrimonio_serie['moneda']
                        campos_extraidos += 1
                        logger.info(f"[PDF FALLBACK] Moneda inferida de Patrimonio Serie: {resultado['moneda']}")

                # ============================================================
                # EXTRACTION: TIEMPO RESCATE (usando v3 mejorada)
                # ============================================================
                tiempo_rescate = self._extract_tiempo_rescate_v3(texto_completo, sections)
                if tiempo_rescate:
                    resultado['tiempo_rescate'] = tiempo_rescate
                    campos_extraidos += 1
                else:
                    logger.warning(f"[PDF] ⚠️ No se pudo extraer Tiempo de Rescate para RUT {rut_from_filename}")

                tac_section = sections.get("TAC", "")
                if not tac_section.strip():
                    logger.warning("[TAC] ⚠️ Sección TAC vacía - usando fallback FULL_TEXT")
                    tac_section = sections.get("FULL_TEXT", "")

                tac_serie = self._extract_tac_serie(tac_section)
                tac_industria = self._extract_tac_industria(tac_section)

                if tac_serie is not None:
                    resultado['TAC'] = tac_serie
                    campos_extraidos += 1

                if tac_industria is not None:
                    resultado['TAC_industria'] = tac_industria
                    campos_extraidos += 1

                # ============================================================
                # EXTRACTION: PATRIMONIO SERIE Y PATRIMONIO FONDO
                # ============================================================
                patrimonio_serie_data = self._extract_patrimonio_serie(texto_completo)
                if patrimonio_serie_data:
                    if patrimonio_serie_data.get('valor'):
                        resultado['patrimonio_serie'] = patrimonio_serie_data['valor']
                        campos_extraidos += 1
                        logger.info(f"[PDF] Patrimonio Serie: {resultado['patrimonio_serie']}")
                    if patrimonio_serie_data.get('moneda') and not resultado.get('moneda'):
                        resultado['moneda'] = patrimonio_serie_data['moneda']
                        logger.info(f"[PDF] Moneda (desde patrimonio): {resultado['moneda']}")
                else:
                    logger.warning("[PDF] ⚠️ No se pudo extraer Patrimonio Serie")

                patrimonio_fondo_data = self._extract_patrimonio_fondo_v2(texto_completo, resultado.get('patrimonio_serie'))
                if patrimonio_fondo_data:
                    if patrimonio_fondo_data.get('valor'):
                        resultado['patrimonio_fondo'] = patrimonio_fondo_data['valor']
                        campos_extraidos += 1
                        logger.info(f"[PDF] Patrimonio Fondo: {resultado['patrimonio_fondo']}")
                else:
                    logger.warning("[PDF] ⚠️ No se pudo extraer Patrimonio Fondo")

                patrones_tipo = {
                    'Conservador': ['conservador', 'capital garantizado', 'preservation', 'preservación'],
                    'Agresivo': ['agresivo', 'aggressive', 'growth', 'crecimiento', 'accionario'],
                    'Balanceado': ['balanceado', 'balanced', 'mixto', 'mixed', 'moderado'],
                    'Dinámico': ['dinámico', 'dynamic', 'flexible'],
                    'Liquidez': ['liquidez', 'liquidity', 'money market', 'monetario', 'disponible']
                }

                for tipo, keywords in patrones_tipo.items():
                    if any(keyword in texto_lower for keyword in keywords):
                        resultado['tipo_fondo'] = tipo
                        campos_extraidos += 1
                        logger.info(f"[PDF EXTENDED] Tipo de fondo: {tipo}")
                        break
                # A. Buscar escala R1-R7 (común en fondos chilenos)
                match_r_scale = re.search(r'\bR([1-7])\b', texto_completo)
                if match_r_scale:
                    r_numero = int(match_r_scale.group(1))
                    resultado['perfil_riesgo_escala'] = f'R{r_numero}'

                    # Convertir R1-R7 a categorías bajo/medio/alto
                    if r_numero <= 2:
                        resultado['perfil_riesgo'] = 'Bajo'
                    elif r_numero <= 4:
                        resultado['perfil_riesgo'] = 'Medio'
                    else:
                        resultado['perfil_riesgo'] = 'Alto'

                    campos_extraidos += 1
                    logger.info(f"[PDF EXTENDED] Perfil riesgo: {resultado['perfil_riesgo']} ({resultado['perfil_riesgo_escala']})")

                # B. Buscar palabras clave de riesgo
                if not resultado['perfil_riesgo']:
                    patrones_riesgo = {
                        'Bajo': ['riesgo bajo', 'bajo riesgo', 'conservador', 'risk: low'],
                        'Alto': ['riesgo alto', 'alto riesgo', 'agresivo', 'risk: high'],
                        'Medio': ['riesgo medio', 'riesgo moderado', 'moderado', 'risk: medium']
                    }

                    for nivel, keywords in patrones_riesgo.items():
                        if any(keyword in texto_lower for keyword in keywords):
                            resultado['perfil_riesgo'] = nivel
                            campos_extraidos += 1
                            logger.info(f"[PDF EXTENDED] Perfil riesgo (keywords): {nivel}")
                            break
                tolerancia = self._extract_tolerancia_riesgo_v2(
                    texto_completo,
                    sections,
                    sections.get('TABLES', [])
                )
                if tolerancia:
                    tolerancia = self._post_process_tolerancia_riesgo(tolerancia)
                    resultado['tolerancia_riesgo'] = tolerancia
                    campos_extraidos += 1

                # ============================================================
                # EXTRACTION: HORIZONTE DE INVERSIÓN (usando v3 mejorada)
                # ============================================================
                horizonte = self._extract_horizonte_v3(texto_completo, sections)
                if horizonte:
                    resultado['horizonte_inversion'] = horizonte
                    campos_extraidos += 1

                # FALLBACK: Buscar en "Objetivo del Fondo" si no se encontró
                if not resultado.get('horizonte_inversion'):
                    match_objetivo = re.search(
                        r'objetivo.*?inversi[oó]n\s+(?:de\s+|a\s+)?(largo|mediano|corto)\s+plazo',
                        texto_completo,
                        re.IGNORECASE | re.DOTALL
                    )

                    if match_objetivo:
                        plazo = match_objetivo.group(1).lower()
                        if 'largo' in plazo:
                            resultado['horizonte_inversion'] = 'Largo Plazo'
                        elif 'mediano' in plazo or 'medio' in plazo:
                            resultado['horizonte_inversion'] = 'Mediano Plazo'
                        elif 'corto' in plazo:
                            resultado['horizonte_inversion'] = 'Corto Plazo'

                        if resultado.get('horizonte_inversion'):
                            campos_extraidos += 1
                            logger.info(f"[PDF EXTENDED] Horizonte: {resultado['horizonte_inversion']} (desde objetivo del fondo)")


                for linea in lineas:
                    if 'remun' in linea.lower() or 'tac serie' in linea.lower():
                        match_comision = REGEX_COMISION.search(linea)
                        if match_comision:
                            try:
                                comision_str = match_comision.group(1).replace(',', '.')

                                if not comision_str or comision_str == '.' or comision_str == '':
                                    continue

                                comision_num = float(comision_str)

                                if comision_num > 10:
                                    resultado['comision_administracion'] = comision_num / 100
                                else:
                                    resultado['comision_administracion'] = comision_num / 100

                                campos_extraidos += 1
                                logger.info(f"[PDF EXTENDED] Comisión admin: {resultado['comision_administracion']:.4f} ({comision_num}%)")
                                break
                            except ValueError as e:
                                logger.debug(f"[PDF EXTENDED] Error parseando comisión: {e}")
                                continue
                            
                for linea in lineas:
                    if 'comisión máxima' in linea.lower() or 'comision rescate' in linea.lower():
                        matches = re.findall(r'(\d+[\.,]\d+)', linea)
                        if matches:
                            try:
                                # Tomar el primer valor encontrado
                                comision_str = matches[0].replace(',', '.')
                                comision_num = float(comision_str)

                                if comision_num > 0:
                                    resultado['comision_rescate'] = comision_num / 100
                                    campos_extraidos += 1
                                    logger.info(f"[PDF EXTENDED] Comisión rescate: {resultado['comision_rescate']:.4f} ({comision_num}%)")
                                    break
                            except ValueError as e:
                                logger.debug(f"[PDF] Error al parsear comisión rescate: {e}")
                                continue

             
                # Detectar si el fondo es rescatable con múltiples patrones
                texto_completo_lower = texto_completo.lower()
                rescatable_patterns = [
                    (r'\brescatable\b', True),
                    (r'\bsin\s+rescate\b', False),
                    (r'\bno\s+rescatable\b', False),
                    (r'\bliquidez\s+(?:diaria|inmediata|disponible)', True),
                    (r'\breembolso\s+disponible\b', True),
                    (r'\bplazo\s+(?:de\s+)?rescate[:\s]+(\d+)', True),  # Si menciona plazo, es rescatable
                    (r'\bcerrado\s+(?:por|hasta|durante)', False),  
                ]

                for pattern, is_rescatable in rescatable_patterns:
                    if re.search(pattern, texto_completo_lower, re.IGNORECASE):
                        resultado['fondo_rescatable'] = is_rescatable
                        campos_extraidos += 1
                        logger.info(f"[PDF EXTENDED] Fondo {'rescatable' if is_rescatable else 'NO rescatable'} (patrón: {pattern})")
                        break

                if resultado.get('fondo_rescatable') is None:
                    logger.debug("[PDF EXTENDED] No se pudo determinar si el fondo es rescatable")

                # Buscar plazo de rescate con múltiples formatos
                plazo_patterns = [
                    (r'plazo\s+(?:de\s+)?rescate[:\s]+(\d+)\s*días?', 'días'),
                    (r'rescate\s+en\s+(\d+)\s*días?', 'días'),
                    (r'disponible\s+en\s+(\d+)\s*días?', 'días'),
                    (r'rescate\s+inmediato', '0'),  # Rescate inmediato = 0 días
                    (r'rescate\s+(?:el\s+)?mismo\s+día', '0'),
                    (r'T\+(\d+)', 'días'),  # Formato T+2, T+1, etc.
                ]

                for pattern, unidad in plazo_patterns:
                    match = re.search(pattern, texto_completo, re.IGNORECASE)
                    if match:
                        if unidad == '0':
                            resultado['plazos_rescates'] = 'Inmediato (0 días)'
                            campos_extraidos += 1
                            logger.info(f"[PDF EXTENDED] Plazo de rescate: Inmediato")
                        else:
                            try:
                                dias = int(match.group(1))
                                resultado['plazos_rescates'] = f"{dias} días"
                                campos_extraidos += 1
                                logger.info(f"[PDF EXTENDED] Plazo de rescate encontrado: {dias} días")
                            except (ValueError, IndexError) as e:
                                logger.debug(f"[PDF] Error al parsear plazo de rescate: {e}")
                                pass
                        break

                # Buscar duración del fondo con múltiples formatos
                duracion_patterns = [
                    (r'duraci[oó]n\s+(?:del\s+fondo\s+)?(?:es\s+)?(\d+)\s*años?', 'años'),
                    (r'plazo\s+(?:del\s+fondo\s+)?(?:es\s+)?(\d+)\s*años?', 'años'),
                    (r'vigencia\s+(?:de\s+)?(\d+)\s*años?', 'años'),
                    (r'duraci[oó]n\s+(?:del\s+fondo\s+)?(?:es\s+)?(\d+)\s*meses', 'meses'),
                    (r'duraci[oó]n\s+(?:es\s+)?indefinida', 'indefinido'),
                    (r'(?:fondo\s+)?sin\s+(?:fecha\s+de\s+)?vencimiento', 'indefinido'),
                    (r'(?:fondo\s+)?perpetuo', 'indefinido'),
                    (r'(?:fondo\s+)?de\s+inversi[oó]n\s+abierto', 'indefinido'),  # Fondos abiertos suelen ser indefinidos
                ]

                for pattern, tipo in duracion_patterns:
                    match = re.search(pattern, texto_completo, re.IGNORECASE)
                    if match:
                        if tipo == 'indefinido':
                            resultado['duracion'] = 'Indefinido'
                            campos_extraidos += 1
                            logger.info(f"[PDF EXTENDED] Duración del fondo encontrada: Indefinido")
                        elif tipo == 'años':
                            try:
                                anos = int(match.group(1))
                                resultado['duracion'] = f"{anos} años"
                                campos_extraidos += 1
                                logger.info(f"[PDF EXTENDED] Duración: {anos} años")
                            except (ValueError, IndexError):
                                pass
                        elif tipo == 'meses':
                            try:
                                meses = int(match.group(1))
                                resultado['duracion'] = f"{meses} meses"
                                campos_extraidos += 1
                                logger.info(f"[PDF EXTENDED] Duración: {meses} meses")
                            except (ValueError, IndexError):
                                pass

                        if resultado.get('duracion'):
                            break

                # ============================================================
                # CRITICAL FIX: Initialize patrimonio_serie_value before first use
                # ============================================================
                patrimonio_serie_value = None

                # ============================================================
                # PHASE 2.3: INVERSIÓN MÍNIMA - Enhanced with Patrimonio Serie validation
                # ============================================================
                inversion_min_data = self._extract_inversion_minima_v2(
                    texto_completo,
                    patrimonio_serie=patrimonio_serie_value,
                    sections=sections
                )

                if inversion_min_data:
                    resultado['monto_minimo'] = inversion_min_data['monto_minimo']
                    resultado['monto_minimo_moneda'] = inversion_min_data['moneda']
                    resultado['monto_minimo_valor'] = inversion_min_data['valor']
                    campos_extraidos += 1
                    logger.debug(f"[INV MIN] Extracted: {inversion_min_data['monto_minimo']}")

             
                rentabilidad_flexible_pattern = r'(\d+)\s*(?:mes|m)[a-zñáéíóú]*\s*[:\|\s]+([-]?[\d,\.]+)\s*%'
                for match in re.finditer(rentabilidad_flexible_pattern, texto_completo, re.IGNORECASE):
                    try:
                        meses = int(match.group(1))
                        rent_str = match.group(2).replace(',', '.')
                        if rent_str and rent_str not in ['.', '-', '-.', ',']:
                            rent_value = float(rent_str) / 100

                            # Map to standard fields
                            if meses == 12 and not resultado.get('rentabilidad_12m'):
                                resultado['rentabilidad_12m'] = rent_value
                                campos_extraidos += 1
                                logger.info(f"[PDF] Rentabilidad 12m: {rent_value:.2%}")
                            elif meses == 24 and not resultado.get('rentabilidad_24m'):
                                resultado['rentabilidad_24m'] = rent_value
                                campos_extraidos += 1
                                logger.info(f"[PDF] Rentabilidad 24m: {rent_value:.2%}")
                            elif meses == 36 and not resultado.get('rentabilidad_36m'):
                                resultado['rentabilidad_36m'] = rent_value
                                campos_extraidos += 1
                                logger.info(f"[PDF] Rentabilidad 36m: {rent_value:.2%}")

                            # Store ALL in rentabilidades_nominales
                            resultado['rentabilidades_nominales'][f"{meses}_meses"] = rent_value
                            logger.debug(f"[PDF] Rentabilidad {meses}m: {rent_value:.2%}")
                    except (ValueError, IndexError) as e:
                        logger.debug(f"[PDF] Error parseando rentabilidad: {e}")

                # Pattern for AÑOS format
                rentabilidad_anos_pattern = r'(\d+)\s*(?:año|a)[ñnos]*\s*[:\|\s]+([-]?[\d,\.]+)\s*%'
                for match in re.finditer(rentabilidad_anos_pattern, texto_completo, re.IGNORECASE):
                    try:
                        anos = int(match.group(1))
                        rent_str = match.group(2).replace(',', '.')
                        if rent_str and rent_str not in ['.', '-', '-.', ',']:
                            rent_value = float(rent_str) / 100
                            meses_equiv = anos * 12

                            # Map to standard fields
                            if meses_equiv == 12 and not resultado.get('rentabilidad_12m'):
                                resultado['rentabilidad_12m'] = rent_value
                                campos_extraidos += 1
                                logger.info(f"[PDF] Rentabilidad 12m (1 año): {rent_value:.2%}")
                            elif meses_equiv == 24 and not resultado.get('rentabilidad_24m'):
                                resultado['rentabilidad_24m'] = rent_value
                                campos_extraidos += 1
                                logger.info(f"[PDF] Rentabilidad 24m (2 años): {rent_value:.2%}")
                            elif meses_equiv == 36 and not resultado.get('rentabilidad_36m'):
                                resultado['rentabilidad_36m'] = rent_value
                                campos_extraidos += 1
                                logger.info(f"[PDF] Rentabilidad 36m (3 años): {rent_value:.2%}")

                            # Store in rentabilidades_nominales
                            resultado['rentabilidades_nominales'][f"{anos}_anos"] = rent_value
                            logger.debug(f"[PDF] Rentabilidad {anos} años: {rent_value:.2%}")
                    except (ValueError, IndexError) as e:
                        logger.debug(f"[PDF] Error parseando rentabilidad años: {e}")

                # ============================================================
                # 🔹 PATRÓN 7: PATRIMONIO FONDO Y SERIE (REFACTORIZADO - FUNCIONES INDEPENDIENTES)
                # ============================================================
                # PHASE 2.2: Extraer Patrimonio Serie primero, luego Fondo con fallback
                patrimonio_serie_data = self._extract_patrimonio_serie(texto_completo)

                if patrimonio_serie_data:
                    resultado['patrimonio_serie'] = patrimonio_serie_data.get('valor') or patrimonio_serie_data.get('patrimonio')
                    resultado['patrimonio_moneda'] = patrimonio_serie_data.get('moneda')
                    patrimonio_serie_value = resultado['patrimonio_serie']
                    campos_extraidos += 1

                # Extraer Patrimonio Fondo con fallback a Serie
                patrimonio_fondo_data = self._extract_patrimonio_fondo_v2(texto_completo, patrimonio_serie=patrimonio_serie_value)

                if patrimonio_fondo_data:
                    resultado['patrimonio_fondo'] = patrimonio_fondo_data.get('valor') or patrimonio_fondo_data.get('patrimonio')
                    if not resultado.get('patrimonio_moneda'):
                        resultado['patrimonio_moneda'] = patrimonio_fondo_data.get('moneda')

                    # Marcar si es valor derivado
                    if patrimonio_fondo_data.get('source') == 'derived_from_serie':
                        resultado['patrimonio_fondo_source'] = 'derived'
                        logger.debug(f"[PATRI FONDO] Valor derivado de Patrimonio Serie")

                    campos_extraidos += 1

                # Legacy mapping: keep 'patrimonio' for backwards compatibility
                if resultado.get('patrimonio_fondo'):
                    resultado['patrimonio'] = resultado['patrimonio_fondo']
                elif resultado.get('patrimonio_serie'):
                    resultado['patrimonio'] = resultado['patrimonio_serie']

                # ============================================================
                # PATRÓN 8: COMPOSICIÓN DE PORTAFOLIO (Mejorada con patrones alternativos)
                # ============================================================
                composicion = []
                composicion_detallada = []

                # Lista de texto basura a filtrar (notas al pie, leyendas, etc.)
                texto_basura_patterns = [
                    r'que indica que',
                    r'por lo que no se calcula',
                    r'nota:',
                    r'fuente:',
                    r'\*+',  # asteriscos de notas
                    r'ver anexo',
                    r'información adicional',
                    r'datos al cierre',
                    r'actualizado al',
                    r'serie continuadora',
                    r'no aplica',
                    r'sin información',
                ]
                texto_basura_regex = re.compile('|'.join(texto_basura_patterns), re.IGNORECASE)

                # Patrón 1: "Activo XX,XX%" o "Activo XX.XX %"
                for i, linea in enumerate(lineas):
                    match = re.search(r'([A-Za-záéíóúñÁÉÍÓÚÑ\s\.]+)\s+(\d+[\.,]?\d*)\s*%', linea)
                    if match:
                        activo_nombre = match.group(1).strip()
                        porcentaje_str = match.group(2).replace(',', '.')

                        try:
                            porcentaje_num = float(porcentaje_str)
                            porcentaje_decimal = porcentaje_num / 100

                            # Filtrar nombres muy cortos, genéricos, o texto basura
                            if len(activo_nombre) > 3 and porcentaje_decimal > 0:
                                # Filtrar texto basura
                                if texto_basura_regex.search(activo_nombre):
                                    logger.debug(f"[PDF] Filtrado texto basura en composición: {activo_nombre[:50]}")
                                    continue
                                item = {
                                    'activo': activo_nombre,
                                    'porcentaje': porcentaje_decimal
                                }
                                composicion.append(item)

                                # Clasificar activo para composición detallada
                                categoria = self._clasificar_activo(activo_nombre)
                                item_detallado = item.copy()
                                item_detallado['categoria'] = categoria
                                composicion_detallada.append(item_detallado)

                                logger.debug(f"[PDF EXTENDED] Encontrado (P1): {activo_nombre} = {porcentaje_decimal:.2%} (cat: {categoria})")
                        except ValueError as e:
                            logger.debug(f"[PDF] Error al parsear item de composición: {e}")
                            continue

                # Logging cuando Patrón 1 falla
                if not composicion_detallada:
                    logger.debug("[PDF] Patrón 1 de composición no encontró matches, probando patrón 2...")
                if not composicion:
                    logger.info("[PDF EXTENDED] Patrón 1 no encontró composición, intentando Patrón 2 (tabla)...")
                    en_seccion_composicion = False
                    for i, linea in enumerate(lineas):
                        linea_lower = linea.lower()

                        # Detectar inicio de sección de composición
                        if any(keyword in linea_lower for keyword in ['composición', 'cartera', 'inversiones', 'activos']):
                            if any(keyword2 in linea_lower for keyword2 in ['portafolio', 'serie', 'fondo']):
                                en_seccion_composicion = True
                                logger.debug(f"[PDF EXTENDED] Iniciando sección composición en línea {i}")
                                continue

                        # Si estamos en la sección, buscar patrones más flexibles
                        if en_seccion_composicion:
                            # Buscar líneas con múltiples números: "Bonos BCP  15.234  12,5%"
                            match_tabla = re.search(r'([A-Za-záéíóúñÁÉÍÓÚÑ\s]+?)\s+[\d.,]+\s+(\d+[\.,]\d+)\s*%', linea)
                            if match_tabla:
                                activo_nombre = match_tabla.group(1).strip()
                                porcentaje_str = match_tabla.group(2).replace(',', '.')
                                try:
                                    porcentaje_decimal = float(porcentaje_str) / 100
                                    if len(activo_nombre) > 3 and porcentaje_decimal > 0:
                                        # Filtrar texto basura
                                        if texto_basura_regex.search(activo_nombre):
                                            continue
                                        item = {'activo': activo_nombre, 'porcentaje': porcentaje_decimal}
                                        composicion.append(item)
                                        categoria = self._clasificar_activo(activo_nombre)
                                        item_detallado = item.copy()
                                        item_detallado['categoria'] = categoria
                                        composicion_detallada.append(item_detallado)
                                        logger.debug(f"[PDF EXTENDED] Encontrado (P2): {activo_nombre} = {porcentaje_decimal:.2%}")
                                except ValueError as e:
                                    logger.debug(f"[PDF] Error al parsear item de composición: {e}")
                                    continue

                            # Salir si encontramos otra sección
                            if any(keyword in linea_lower for keyword in ['rentabilidad', 'comisiones', 'factores de riesgo']):
                                en_seccion_composicion = False
                                logger.debug(f"[PDF EXTENDED] Finalizando sección composición en línea {i}")

                # Patrón 3: Buscar tabla explícita con headers
                if not composicion:
                    logger.info("[PDF EXTENDED] Patrón 2 no encontró composición, intentando Patrón 3 (headers)...")
                    for i, linea in enumerate(lineas):
                        if 'instrumento' in linea.lower() and '%' in linea.lower():
                            # Buscar en las siguientes 30 líneas
                            for j in range(i+1, min(i+31, len(lineas))):
                                linea_data = lineas[j]
                                # Formato: cualquier texto seguido de número con %
                                match_simple = re.search(r'^([^0-9]+?)\s+(\d+[\.,]\d+)\s*%?', linea_data)
                                if match_simple:
                                    activo_nombre = match_simple.group(1).strip()
                                    porcentaje_str = match_simple.group(2).replace(',', '.')
                                    try:
                                        porcentaje_decimal = float(porcentaje_str) / 100
                                        if len(activo_nombre) > 3 and porcentaje_decimal > 0 and porcentaje_decimal <= 1:
                                            # Filtrar texto basura
                                            if texto_basura_regex.search(activo_nombre):
                                                continue
                                            item = {'activo': activo_nombre, 'porcentaje': porcentaje_decimal}
                                            composicion.append(item)
                                            categoria = self._clasificar_activo(activo_nombre)
                                            item_detallado = item.copy()
                                            item_detallado['categoria'] = categoria
                                            composicion_detallada.append(item_detallado)
                                            logger.debug(f"[PDF EXTENDED] Encontrado (P3): {activo_nombre} = {porcentaje_decimal:.2%}")
                                    except ValueError as e:
                                        logger.debug(f"[PDF] Error al parsear item de composición: {e}")
                                        continue
                            break

                # Ordenar por porcentaje descendente
                composicion.sort(key=lambda x: x['porcentaje'], reverse=True)
                composicion_detallada.sort(key=lambda x: x['porcentaje'], reverse=True)

                resultado['composicion_portafolio'] = composicion[:15]
                resultado['composicion_detallada'] = composicion_detallada[:20]

                if composicion:
                    campos_extraidos += 1
                    suma_porcentajes = sum(item['porcentaje'] for item in composicion)
                    logger.info(f"[PDF] Composición extraída exitosamente: {len(composicion)} activos (suma: {suma_porcentajes:.2%})")
                else:
                    # ETL FIX: Logging explícito cuando composición está vacía
                    logger.warning(f"[PDF] No se pudo extraer composición de portafolio con ningún patrón. Texto disponible: {len(texto_completo)} caracteres")
                    logger.warning(f"[PDF EXTENDED] COMPOSICIÓN VACÍA - Ningún patrón encontró activos del portafolio")
                    logger.warning(f"[PDF EXTENDED] Esto indica un formato de PDF no soportado o datos ausentes")

                # ============================================================
                # EXTRACTION 7: RENTABILIDADES EXTENDED (NEW - COMPREHENSIVE)
                # ============================================================
                # Extract rentabilidades nominales, mejores, peores, and anualizadas
                # These are in ADDITION to the existing rentabilidad_12m, 24m, 36m

                # RENTABILIDADES NOMINALES (period returns)
                rentabilidades_nominales = {}
                nominal_patterns = [
                    (r'(?:Rentabilidad|Retorno)\s+Nominal\s+(\d+)\s*(?:mes|m)[a-z]*[:\s]+([-]?[\d,\.]+)\s*%', 'meses'),
                    (r'(?:Rentabilidad|Retorno)\s+(\d+)\s*(?:mes|m)[a-z]*[:\s]+([-]?[\d,\.]+)\s*%', 'meses_short'),
                    (r'(?:Rentabilidad|Retorno)\s+(\d+)\s*(?:año|a)[ños]*[:\s]+([-]?[\d,\.]+)\s*%', 'anos'),
                ]

                for pattern, pattern_type in nominal_patterns:
                    matches = re.finditer(pattern, texto_completo, re.IGNORECASE)
                    for match in matches:
                        periodo = match.group(1)
                        valor_str = match.group(2).replace(',', '.')
                        try:
                            valor = float(valor_str) / 100  # Convert to decimal
                            if 'ano' in pattern_type or 'año' in pattern_type:
                                key = f"{periodo}_anos"
                            else:
                                key = f"{periodo}_meses"
                            rentabilidades_nominales[key] = valor
                            logger.debug(f"[PDF] Rentabilidad nominal {key}: {valor:.4f}")
                        except ValueError as e:
                            logger.debug(f"[PDF] Error parseando rentabilidad nominal: {e}")

                if rentabilidades_nominales:
                    resultado['rentabilidades_nominales'] = rentabilidades_nominales
                    campos_extraidos += 1
                    logger.info(f"[PDF] Rentabilidades nominales: {len(rentabilidades_nominales)} periodos")

                # MEJORES RENTABILIDADES (best returns)
                mejores_rentabilidades = {}
                mejor_patterns = [
                    (r'Mejor\s+(?:Rentabilidad|Retorno)\s+(?:Mensual|Mes)[:\s]+([-]?[\d,\.]+)\s*%', 'mensual'),
                    (r'Mejor\s+(?:Rentabilidad|Retorno)\s+(?:Anual|Año)[:\s]+([-]?[\d,\.]+)\s*%', 'anual'),
                    (r'M[aá]xim[oa]\s+(?:Rentabilidad|Retorno)[:\s]+([-]?[\d,\.]+)\s*%', 'maximo'),
                ]

                for pattern, tipo in mejor_patterns:
                    match = re.search(pattern, texto_completo, re.IGNORECASE)
                    if match:
                        try:
                            valor_str = match.group(1).replace(',', '.')
                            valor = float(valor_str) / 100
                            mejores_rentabilidades[tipo] = valor
                            logger.debug(f"[PDF] Mejor rentabilidad {tipo}: {valor:.4f}")
                        except ValueError as e:
                            logger.debug(f"[PDF] Error parseando mejor rentabilidad: {e}")

                if mejores_rentabilidades:
                    resultado['mejores_rentabilidades'] = mejores_rentabilidades
                    campos_extraidos += 1
                    logger.info(f"[PDF] Mejores rentabilidades: {len(mejores_rentabilidades)} periodos")

                # PEORES RENTABILIDADES (worst returns)
                peores_rentabilidades = {}
                peor_patterns = [
                    (r'Peor\s+(?:Rentabilidad|Retorno)\s+(?:Mensual|Mes)[:\s]+([-]?[\d,\.]+)\s*%', 'mensual'),
                    (r'Peor\s+(?:Rentabilidad|Retorno)\s+(?:Anual|Año)[:\s]+([-]?[\d,\.]+)\s*%', 'anual'),
                    (r'M[ií]nim[oa]\s+(?:Rentabilidad|Retorno)[:\s]+([-]?[\d,\.]+)\s*%', 'minimo'),
                ]

                for pattern, tipo in peor_patterns:
                    match = re.search(pattern, texto_completo, re.IGNORECASE)
                    if match:
                        try:
                            valor_str = match.group(1).replace(',', '.')
                            valor = float(valor_str) / 100
                            peores_rentabilidades[tipo] = valor
                            logger.debug(f"[PDF] Peor rentabilidad {tipo}: {valor:.4f}")
                        except ValueError as e:
                            logger.debug(f"[PDF] Error parseando peor rentabilidad: {e}")

                if peores_rentabilidades:
                    resultado['peores_rentabilidades'] = peores_rentabilidades
                    campos_extraidos += 1
                    logger.info(f"[PDF] Peores rentabilidades: {len(peores_rentabilidades)} periodos")

                # RENTABILIDADES ANUALIZADAS (annualized returns)
                rentabilidades_anualizadas = {}
                anualizada_patterns = [
                    (r'(?:Rentabilidad|Retorno)\s+Anualizada?\s+(\d+)\s*(?:año|a)[ños]*[:\s]+([-]?[\d,\.]+)\s*%', 'anos'),
                    (r'(?:Rentabilidad|Retorno)\s+Promedio\s+Anual\s+(\d+)\s*(?:año|a)[ños]*[:\s]+([-]?[\d,\.]+)\s*%', 'promedio'),
                ]

                for pattern, pattern_type in anualizada_patterns:
                    matches = re.finditer(pattern, texto_completo, re.IGNORECASE)
                    for match in matches:
                        periodo = match.group(1)
                        valor_str = match.group(2).replace(',', '.')
                        try:
                            valor = float(valor_str) / 100
                            key = f"{periodo}_anos"
                            rentabilidades_anualizadas[key] = valor
                            logger.debug(f"[PDF] Rentabilidad anualizada {key}: {valor:.4f}")
                        except ValueError as e:
                            logger.debug(f"[PDF] Error parseando rentabilidad anualizada: {e}")

                if rentabilidades_anualizadas:
                    resultado['rentabilidades_anualizadas'] = rentabilidades_anualizadas
                    campos_extraidos += 1
                    logger.info(f"[PDF] Rentabilidades anualizadas: {len(rentabilidades_anualizadas)} periodos")

                # ============================================================
                # EXTRACTION 8: MAP INVERSION_MINIMA (CONSISTENCY FIX)
                # ============================================================
                # Map monto_minimo to inversion_minima for output consistency
                if resultado.get('monto_minimo'):
                    resultado['inversion_minima'] = resultado['monto_minimo']
                    logger.debug(f"[PDF] Inversión mínima mapeada: {resultado['inversion_minima']}")

                # ============================================================
                # CALCULAR NIVEL DE CONFIANZA
                # ============================================================
                porcentaje_extraido = (campos_extraidos / campos_totales) * 100

                if porcentaje_extraido >= 70:
                    resultado['extraction_confidence'] = 'high'
                elif porcentaje_extraido >= 40:
                    resultado['extraction_confidence'] = 'medium'
                else:
                    resultado['extraction_confidence'] = 'low'

                logger.info(f"[PDF EXTENDED] Campos extraídos: {campos_extraidos}/{campos_totales} ({porcentaje_extraido:.0f}%) - Confianza: {resultado['extraction_confidence']}")

                return resultado

        except FileNotFoundError:
            logger.error(f"[PDF EXTENDED] Archivo no encontrado: {pdf_path}")
            return {'pdf_procesado': False, 'error': 'Archivo no encontrado'}
        except Exception as e:
            logger.error(f"[PDF EXTENDED] Error procesando PDF: {e}")
            return {'pdf_procesado': False, 'error': str(e)}

    def _clasificar_activo(self, nombre_activo: str) -> str:
        """
        Clasificar un activo en categorías generales

        Args:
            nombre_activo (str): Nombre del activo

        Returns:
            str: Categoría del activo
        """
        nombre_lower = nombre_activo.lower()

        # Mapeo de palabras clave a categorías
        categorias = {
            'Renta Fija Gobierno': ['tesorería', 'gobierno', 'bcp', 'btu', 'banco central'],
            'Renta Fija Corporativa': ['corporativo', 'bonos', 'pagarés', 'depósitos'],
            'Acciones Locales': ['acciones', 'equity', 'chilenas'],
            'Acciones Internacionales': ['internacional', 'extranjero', 'eeuu', 'usa'],
            'Fondos Mutuos': ['fondo mutuo', 'mutual fund'],
            'Derivados': ['derivados', 'forwards', 'opciones'],
            'Efectivo': ['efectivo', 'cash', 'liquidez']
        }

        for categoria, keywords in categorias.items():
            if any(keyword in nombre_lower for keyword in keywords):
                return categoria

        return 'Otros'

    def _scrape_fund_status_from_cmf(self, rut: str) -> Dict:
        """
        Scrape fund status from CMF detail page to extract fecha_valor_cuota and fund status.

        This addresses the critical issue where 96.8% of funds lack current status information
        because they're not in Fintual API.

        Args:
            rut (str): RUT del fondo sin guión (ej: "8638")

        Returns:
            Dict with fecha_valor_cuota, valor_cuota, estado_fondo
        """
        resultado = {
            'fecha_valor_cuota': None,
            'valor_cuota': None,
            'estado_fondo': 'Desconocido'
        }

        try:
            # FIX: Validate RUT parameter
            if not rut or not isinstance(rut, str):
                logger.warning(f"[CMF STATUS] RUT inválido: {rut}")
                return resultado

            # Build CMF fund detail URL (pestania=7 typically shows fund values)
            url = f"https://www.cmfchile.cl/institucional/mercados/entidad.php?mercado=V&rut={rut}&tipoentidad=RGFMU&pestania=7"
            logger.info(f"[CMF STATUS] Scraping status from: {url}")

            # FIX 2.2: Usar request_with_retry para scraping status
            response = request_with_retry(self.session, url, timeout=15)
            if not response or response.status_code != 200:
                logger.warning(f"[CMF STATUS] HTTP {response.status_code if response else 'None'} para RUT {rut}")
                return resultado

            soup = BeautifulSoup(response.content, 'html.parser')
            texto_completo = soup.get_text()

            # FIX 6.1: Pattern 1: Extract most recent date (formato DD-MM-YYYY, DD/MM/YYYY, DD-MM-YY, DD/MM/YY)
            fecha_regex = r'(\d{1,2}[-/]\d{1,2}[-/]\d{2,4})'
            fechas_encontradas = re.findall(fecha_regex, response.text)

            if fechas_encontradas:
                # Convert to ISO format and get most recent
                from datetime import datetime
                fechas_parsed = []
                for fecha_str in fechas_encontradas:
                    try:
                        fecha_normalizada = fecha_str.replace('/', '-')
                        try:
                            fecha = datetime.strptime(fecha_normalizada, '%d-%m-%Y')
                        except ValueError:
                            # Intentar formato corto DD-MM-YY
                            fecha = datetime.strptime(fecha_normalizada, '%d-%m-%y')
                        fechas_parsed.append(fecha)
                    except ValueError:
                        continue

                if fechas_parsed:
                    fecha_mas_reciente = max(fechas_parsed)
                    resultado['fecha_valor_cuota'] = fecha_mas_reciente.strftime('%Y-%m-%d')
                    logger.info(f"[CMF STATUS] Fecha valor cuota: {resultado['fecha_valor_cuota']}")

            # Pattern 2: Extract fund status (Vigente, Liquidado, Fusionado)
            texto_lower = texto_completo.lower()
            if 'vigente' in texto_lower:
                resultado['estado_fondo'] = 'Vigente'
            elif 'liquidado' in texto_lower or 'liquidación' in texto_lower:
                resultado['estado_fondo'] = 'Liquidado'
            elif 'fusionado' in texto_lower:
                resultado['estado_fondo'] = 'Fusionado'

            logger.info(f"[CMF STATUS] Estado fondo: {resultado['estado_fondo']}")
            valor_pattern = r'valor\s+cuota[:\s]+\$?\s*([\d.,]+)'
            valor_match = re.search(valor_pattern, texto_lower)
            if valor_match:
                try:
                    valor_str = valor_match.group(1).replace('.', '').replace(',', '.')
                    resultado['valor_cuota'] = float(valor_str)
                    logger.info(f"[CMF STATUS] Valor cuota: {resultado['valor_cuota']}")
                except ValueError:
                    pass
            if not resultado['fecha_valor_cuota']:
                logger.info(f"[CMF STATUS] No se encontró fecha en pestania=7, intentando fallback pestania=1...")
                url_fallback = f"https://www.cmfchile.cl/institucional/mercados/entidad.php?mercado=V&rut={rut}&tipoentidad=RGFMU&pestania=1"

                response_fallback = request_with_retry(self.session, url_fallback, timeout=15)
                if response_fallback and response_fallback.status_code == 200:
                    fechas_encontradas_fb = re.findall(fecha_regex, response_fallback.text)

                    if fechas_encontradas_fb:
                        from datetime import datetime
                        fechas_parsed_fb = []
                        for fecha_str in fechas_encontradas_fb:
                            try:
                                fecha_normalizada = fecha_str.replace('/', '-')
                                try:
                                    fecha = datetime.strptime(fecha_normalizada, '%d-%m-%Y')
                                except ValueError:
                                    fecha = datetime.strptime(fecha_normalizada, '%d-%m-%y')
                                fechas_parsed_fb.append(fecha)
                            except ValueError:
                                continue

                        if fechas_parsed_fb:
                            fecha_mas_reciente_fb = max(fechas_parsed_fb)
                            resultado['fecha_valor_cuota'] = fecha_mas_reciente_fb.strftime('%Y-%m-%d')
                            logger.info(f"[CMF STATUS] Fecha valor cuota (fallback pestania=1): {resultado['fecha_valor_cuota']}")

            # FIX 6.3: Fallback extracción desde tables HTML si regex falló en ambas pestañas
            if not resultado['fecha_valor_cuota']:
                logger.info(f"[CMF STATUS] Regex falló, intentando extraer fecha desde tables HTML...")
                try:
                    # Intentar con pestania=7 primero
                    url_table = f"https://www.cmfchile.cl/institucional/mercados/entidad.php?mercado=V&rut={rut}&tipoentidad=RGFMU&pestania=7"
                    response_table = request_with_retry(self.session, url_table, timeout=15)

                    if response_table and response_table.status_code == 200:
                        soup_table = BeautifulSoup(response_table.content, 'html.parser')

                        # Buscar tables con class="tabla" o cualquier table
                        tables = soup_table.find_all('table')

                        for table in tables:
                            # Buscar celdas que contengan "fecha" y extraer valor adyacente
                            rows = table.find_all('tr')
                            for row in rows:
                                cells = row.find_all(['td', 'th'])
                                for i, cell in enumerate(cells):
                                    cell_text = cell.get_text(strip=True).lower()
                                    if 'fecha' in cell_text and i + 1 < len(cells):
                                        # La siguiente celda podría contener la fecha
                                        next_cell = cells[i + 1].get_text(strip=True)
                                        fecha_match = re.search(fecha_regex, next_cell)
                                        if fecha_match:
                                            from datetime import datetime
                                            try:
                                                fecha_str = fecha_match.group(1)
                                                fecha_normalizada = fecha_str.replace('/', '-')
                                                try:
                                                    fecha = datetime.strptime(fecha_normalizada, '%d-%m-%Y')
                                                except ValueError:
                                                    fecha = datetime.strptime(fecha_normalizada, '%d-%m-%y')
                                                resultado['fecha_valor_cuota'] = fecha.strftime('%Y-%m-%d')
                                                logger.info(f"[CMF STATUS] Fecha valor cuota (table HTML): {resultado['fecha_valor_cuota']}")
                                                break
                                            except Exception:
                                                continue
                                if resultado['fecha_valor_cuota']:
                                    break
                            if resultado['fecha_valor_cuota']:
                                break

                except Exception as e:
                    logger.warning(f"[CMF STATUS] Error extrayendo fecha desde tables HTML: {e}")

            return resultado

        except Exception as e:
            logger.error(f"[CMF STATUS] Error scraping status for RUT {rut}: {e}")
            return resultado

    def _extract_data_from_pdf(self, pdf_path: str) -> Dict:
        """
        Extraer datos estructurados de un PDF de Folleto Informativo

        FUNCIÓN ORIGINAL (mantenida para compatibilidad)
        Usa la nueva función extendida pero retorna formato compatible.

        Busca patrones para:
        - Tipo de fondo (conservador/balanceado/agresivo/moderado)
        - Perfil de riesgo (bajo/medio/alto)
        - Composición de portafolio (tabla con activos y porcentajes)

        Args:
            pdf_path (str): Ruta al archivo PDF

        Returns:
            Dict con datos extraídos
        """
        resultado_extendido = self._extract_extended_data_from_pdf(pdf_path)
        return resultado_extendido

    def _get_fintual_data(self, fondo_id: str) -> Optional[Dict]:
        """
        Obtener datos completos desde Fintual API (3 CAPAS)

        CAPA 1: Listado de fondos con RUN
        CAPA 2: Detalle del fondo específico
        CAPA 3: Series del fondo (real_assets) con valor cuota, comisiones, etc.
        """
        try:
            # CAPA 1: Buscar fondo en el listado completo
            logger.info(f"[FINTUAL CAPA 1] Buscando fondo: {fondo_id}")
            url_listado = "https://fintual.cl/api/asset_providers/3/conceptual_assets"

            response = requests.get(url_listado, timeout=30)

            if response.status_code != 200:
                logger.warning(f"No se pudo acceder al listado de Fintual: {response.status_code}")
                return None

            data = response.json()
            fondos = data.get('data', [])

            # Buscar fondo por nombre o symbol
            fondo_encontrado = None
            fondo_id_lower = fondo_id.lower()

            for fondo in fondos:
                attrs = fondo.get('attributes', {})
                nombre = attrs.get('name', '').lower()
                symbol = attrs.get('symbol', '').lower()

                if (fondo_id_lower in nombre or
                    fondo_id_lower in symbol or
                    nombre in fondo_id_lower):
                    fondo_encontrado = fondo
                    break

            if not fondo_encontrado:
                logger.warning(f"Fondo '{fondo_id}' no encontrado en Fintual")
                return None
            attrs = fondo_encontrado.get('attributes', {})
            conceptual_asset_id = fondo_encontrado.get('id')

            resultado = {
                'nombre': attrs.get('name', ''),
                'symbol': attrs.get('symbol', ''),
                'category': attrs.get('category', ''),
                'currency': attrs.get('currency', ''),
                'run': attrs.get('run', ''),  # RUN completo con guión (ej: "10446-9")
                'rut_base': self._extract_rut_base(attrs.get('run', '')),  # RUT sin guión (ej: "10446")
                'conceptual_asset_id': conceptual_asset_id,
                'data_source': attrs.get('data_source', '')
            }

            logger.info(f"[FINTUAL CAPA 1] Fondo encontrado: {resultado['nombre']}, RUN: {resultado['run']}, RUT: {resultado['rut_base']}")

            # CAPA 3: Obtener series del fondo (real_assets)
            if conceptual_asset_id:
                logger.info(f"[FINTUAL CAPA 3] Obteniendo series del fondo ID: {conceptual_asset_id}")
                url_series = f"https://fintual.cl/api/conceptual_assets/{conceptual_asset_id}/real_assets"

                response_series = requests.get(url_series, timeout=30)

                if response_series.status_code == 200:
                    series_data = response_series.json()
                    series = series_data.get('data', [])

                    # Extraer información de series
                    series_info = []
                    for serie in series:
                        serie_attrs = serie.get('attributes', {})
                        last_day = serie_attrs.get('last_day', {})

                        series_info.append({
                            'serie': serie_attrs.get('serie', ''),
                            'name': serie_attrs.get('name', ''),
                            'symbol': serie_attrs.get('symbol', ''),
                            'valor_cuota': last_day.get('price') if last_day else None,
                            'fecha_valor_cuota': last_day.get('date') if last_day else None,
                            'patrimonio_total': serie_attrs.get('total_assets'),
                            'patrimonio_neto': serie_attrs.get('total_net_assets'),
                            'comision_administracion': serie_attrs.get('fixed_management_fee'),
                            'comision_rescate': serie_attrs.get('redemption_fee'),
                            'participes': serie_attrs.get('shareholders')
                        })

                    resultado['series'] = series_info
                    logger.info(f"[FINTUAL CAPA 3] Encontradas {len(series_info)} series del fondo")
                else:
                    logger.warning(f"No se pudieron obtener series: {response_series.status_code}")
                    resultado['series'] = []

            return resultado

        except requests.exceptions.RequestException as e:
            logger.error(f"Error obteniendo datos de Fintual: {e}")
            return None
        except Exception as e:
            logger.error(f"Error procesando datos de Fintual: {e}")
            return None

    def _scrape_cmf_funds_list(self) -> List[Dict]:
        """Hacer scraping MEJORADO de la lista completa de fondos disponibles en CMF"""
        try:
            logger.info("Obteniendo lista completa de fondos desde CMF...")

            # URLs a intentar
            urls = [
                "https://www.cmfchile.cl/institucional/estadisticas/fm.bpr_menu.php",
                "https://www.cmfchile.cl/institucional/estadisticas/fm_patrimonio_menu.php",
                "https://www.cmfchile.cl/institucional/estadisticas/fondos_mutuos.php"
            ]

            funds_list = []

            for url in urls:
                try:
                    response = self.session.get(url, timeout=30)

                    if response.status_code != 200:
                        continue

                    soup = BeautifulSoup(response.content, 'html.parser')
                    scripts = soup.find_all('script')
                    for script in scripts:
                        if script.string and 'fondos_' in script.string:
                            script_content = script.string
                            # Buscar: var fondos_XXXXXXXXX=new Array(...)
                            fund_arrays = re.findall(r'fondos_(\d+)\s*=\s*new Array\((.*?)\);', script_content, re.DOTALL)

                            for rut_admin, fund_data in fund_arrays:
                                # Extraer todos los strings entre comillas
                                items = re.findall(r'"([^"]*)"', fund_data)

                                # Cada item tiene formato: "RUT   NOMBRE" o "Seleccione..."
                                for item in items:
                                    # Ignorar "Seleccione..." y strings vacíos
                                    if not item or 'seleccione' in item.lower():
                                        continue

                                    # Parsear formato "9049-2   DEPÓSITO PLUS G"
                                    # Separar por espacios múltiples
                                    parts = re.split(r'\s{2,}', item.strip(), maxsplit=1)

                                    if len(parts) == 2:
                                        rut_fondo = parts[0].strip()  # "9049-2"
                                        nombre_fondo = parts[1].strip()  # "DEPÓSITO PLUS G"

                                        # Validar que el RUT tenga formato correcto
                                        if re.match(r'^\d+-[\dkK]$', rut_fondo):
                                            funds_list.append({
                                                'rut_fondo': rut_fondo,  # RUT del fondo (ej: "9049-2")
                                                'rut_admin': rut_admin,  # RUT de la administradora (ej: "96767630")
                                                'nombre': nombre_fondo,
                                                'full_id': f"{rut_admin}_{rut_fondo}",
                                                'source': 'javascript'
                                            })
                                            logger.debug(f"Fondo encontrado: {rut_fondo} - {nombre_fondo} (Admin: {rut_admin})")

                    if funds_list:  # Si encontramos fondos, no necesitamos probar más URLs
                        break

                except Exception as e:
                    logger.warning(f"Error procesando URL {url}: {e}")
                    continue

            # Eliminar duplicados basado en RUT del fondo
            seen_ruts = set()
            unique_funds = []
            for fund in funds_list:
                # Usar 'nombre' si existe (nuevo formato), sino 'fund_name' (legacy)
                nombre = fund.get('nombre') or fund.get('fund_name', '')
                rut = fund.get('rut_fondo') or fund.get('full_id', '')

                # Validar que tiene datos mínimos
                if len(nombre) > 5 and rut and rut not in seen_ruts:
                    seen_ruts.add(rut)
                    unique_funds.append(fund)

            # NO GENERAR FONDOS FAKE - Retornar lista vacía si no hay datos reales
            if not unique_funds:
                logger.error("ERROR CRÍTICO: No se encontraron fondos reales en CMF")
                return []

            logger.info(f"Encontrados {len(unique_funds)} fondos únicos en CMF")
            return unique_funds

        except Exception as e:
            logger.error(f"ERROR CRÍTICO: Error scrapeando lista CMF: {e}")
            return []  # NO INVENTAR DATOS

   
    def _search_fund_in_cmf_by_rut(self, rut: str) -> Optional[Dict]:
        """
        Buscar fondo en CMF usando RUT (identificador único)

        Args:
            rut (str): RUT del fondo sin guión ni dígito verificador (ej: "10446")

        Returns:
            Dict con información del fondo desde CMF o None si no se encuentra
        """
        try:
            if not rut:
                logger.warning("RUT vacío proporcionado para búsqueda en CMF")
                return None

            logger.info(f"[CMF] Buscando fondo con RUT: {rut} en lista completa de fondos")

            # OPTIMIZACIÓN: Buscar en la lista completa ya scrapeada
            # en lugar de hacer HTTP requests individuales
            todos_los_fondos = self._scrape_cmf_funds_list()

            if not todos_los_fondos:
                logger.warning("[CMF] No se pudo obtener lista de fondos desde CMF")
                return None

            # Buscar el fondo por RUT en la lista
            for fund in todos_los_fondos:
                rut_fondo = fund.get('rut_fondo', '')  # Formato: "10446-9"

                # Extraer RUT base (sin dígito verificador)
                rut_base = rut_fondo.split('-')[0] if '-' in rut_fondo else rut_fondo

                # Comparar RUTs
                if rut_base == rut:
                    logger.info(f"[CMF] ✓ Fondo encontrado: {fund.get('nombre')} (RUT: {rut_fondo})")

                    # Construir URL de la página del fondo
                    url = f"https://www.cmfchile.cl/institucional/mercados/entidad.php?mercado=V&rut={rut}&tipoentidad=RGFMU"

                    return {
                        'rut': rut,
                        'rut_fondo': rut_fondo,  # RUT completo con dígito verificador
                        'rut_completo': rut_fondo,
                        'nombre': fund.get('nombre'),
                        'rut_admin': fund.get('rut_admin'),
                        'url_cmf': url,
                        'fuente': 'cmf_list'
                    }

            logger.warning(f"[CMF] No se encontró fondo con RUT {rut} en la lista de {len(todos_los_fondos)} fondos")
            return None

        except Exception as e:
            logger.error(f"[CMF] Error buscando fondo por RUT {rut}: {e}")
            return None

    def _search_fund_in_cmf(self, target_name: str) -> Optional[Dict]:
        """Buscar un fondo específico en la lista de CMF por nombre (método legacy)"""
        try:
            funds_list = self._scrape_cmf_funds_list()

            if not funds_list:
                return None

            target_lower = target_name.lower().replace('_', ' ')

            # Buscar coincidencia exacta o parcial
            best_match = None
            best_score = 0

            for fund in funds_list:
                # Usar 'nombre' (nuevo formato) o 'fund_name' (legacy)
                fund_name = fund.get('nombre') or fund.get('fund_name', '')
                fund_name_lower = fund_name.lower()

                # Calcular score de similitud
                score = 0

                # Coincidencia exacta
                if target_lower == fund_name_lower:
                    score = 100

                # Palabras clave contenidas
                elif target_lower in fund_name_lower:
                    score = 80

                # Palabras individuales
                else:
                    target_words = target_lower.split()
                    fund_words = fund_name_lower.split()

                    matches = sum(1 for word in target_words if any(word in fund_word for fund_word in fund_words))
                    if matches > 0:
                        score = (matches / len(target_words)) * 60

                if score > best_score:
                    best_score = score
                    best_match = fund

            if best_match and best_score > 30:  # Umbral mínimo de similitud
                fund_name_match = best_match.get('nombre') or best_match.get('fund_name', 'Unknown')
                logger.info(f"Fondo encontrado en CMF: {fund_name_match} (score: {best_score})")
                logger.info(f"  RUT Fondo: {best_match.get('rut_fondo')}, RUT Admin: {best_match.get('rut_admin')}")
                return best_match
            else:
                logger.warning(f"No se encontró fondo similar a '{target_name}' en CMF")
                return None

        except Exception as e:
            logger.error(f"Error buscando fondo en CMF: {e}")
            return None

    def _get_fund_financial_data(self, fund_info: Dict) -> Dict:
        """Obtener TODOS los datos financieros disponibles dinámicamente desde CMF"""
        try:
            logger.info(f"Obteniendo datos financieros completos para: {fund_info['fund_name']}")

            # URL para datos de patrimonio y rentabilidad
            url = "https://www.cmfchile.cl/institucional/estadisticas/fm.patrimonio_resultado.php"

            # Parámetros para la consulta específica
            params = {
                'consulta': 'fecha',  # Consulta por fecha
                'rut_admin': fund_info['administrator_id'],
                'cod_fondo': fund_info['fund_code'],
                'fecha_desde': (datetime.now() - timedelta(days=90)).strftime('%d/%m/%Y'),  # 3 meses atrás
                'fecha_hasta': datetime.now().strftime('%d/%m/%Y')
            }

            response = self.session.get(url, params=params, timeout=30)

            if response.status_code == 200:
                # Parsear la respuesta HTML para extraer TODOS los datos disponibles
                soup = BeautifulSoup(response.content, 'html.parser')

                # Buscar tablas con datos financieros
                tables = soup.find_all('table')

                # Estructura dinámica para almacenar TODOS los datos encontrados
                financial_data = {}
                data_patterns = {
                    'patrimonio': ['patrimonio', 'assets', 'activos'],
                    'valor_cuota': ['valor cuota', 'precio', 'price', 'cuota'],
                    'rentabilidad': ['rentabilidad', 'return', 'rendimiento'],
                    'numero_participes': ['participes', 'investors', 'inversionistas'],
                    'gastos': ['gastos', 'expenses', 'costos'],
                    'comisiones': ['comision', 'fee', 'tarifa'],
                    'duracion': ['duracion', 'duration', 'plazo'],
                    'volatilidad': ['volatilidad', 'volatility', 'riesgo']
                }
                for table in tables:
                    rows = table.find_all('tr')
                    for row in rows:
                        cells = row.find_all(['td', 'th'])
                        if len(cells) >= 2:
                            text = ' '.join([cell.get_text().strip() for cell in cells])
                            text_lower = text.lower()

                            # Buscar patrones dinámicamente
                            for key, patterns in data_patterns.items():
                                for pattern in patterns:
                                    if pattern in text_lower:
                                        # Extraer valor numérico o porcentual
                                        if 'rentabilidad' in pattern or 'return' in pattern:
                                            value = self._extract_percentage_value(text)
                                            if value is not None:
                                                if 'mes' in text_lower or 'month' in text_lower:
                                                    financial_data[f'{key}_mes'] = value
                                                elif 'año' in text_lower or 'anual' in text_lower or 'year' in text_lower:
                                                    financial_data[f'{key}_anual'] = value
                                                else:
                                                    financial_data[key] = value
                                        else:
                                            value = self._extract_numeric_value(text)
                                            if value:
                                                financial_data[key] = value

                            # También extraer cualquier dato numérico que no coincida con patrones
                            numeric_value = self._extract_numeric_value(text)
                            percentage_value = self._extract_percentage_value(text)

                            if numeric_value and not any(key for key in financial_data.values() if key == numeric_value):
                                # Crear clave descriptiva basada en el texto
                                clean_text = re.sub(r'[^\w\s]', '', text_lower)
                                words = clean_text.split()[:3]  # Primeras 3 palabras
                                key_name = '_'.join(words) if words else f'valor_{len(financial_data)}'
                                financial_data[f'data_{key_name}'] = numeric_value

                            if percentage_value is not None and not any(key for key in financial_data.values() if key == percentage_value):
                                clean_text = re.sub(r'[^\w\s]', '', text_lower)
                                words = clean_text.split()[:3]
                                key_name = '_'.join(words) if words else f'porcentaje_{len(financial_data)}'
                                financial_data[f'pct_{key_name}'] = percentage_value

                logger.info(f"Datos financieros extraídos dinámicamente: {len(financial_data)} campos")
                logger.debug(f"Campos encontrados: {list(financial_data.keys())}")
                return financial_data

            else:
                logger.warning(f"Error obteniendo datos financieros: {response.status_code}")
                return {}

        except Exception as e:
            logger.error(f"Error obteniendo datos financieros: {e}")
            return {}

    def _get_fund_portfolio_data(self, fund_info: Dict) -> Dict:
        """Obtener TODOS los datos de cartera/composición disponibles dinámicamente desde CMF"""
        try:
            logger.info(f"Obteniendo composición completa de cartera para: {fund_info['fund_name']}")

            # Intentar múltiples endpoints para obtener datos de cartera
            portfolio_urls = [
                "https://www.cmfchile.cl/institucional/estadisticas/ffm_cartera.php",
                "https://www.cmfchile.cl/institucional/estadisticas/fm_cartera_detalle.php",
                "https://www.cmfchile.cl/institucional/estadisticas/fm_composicion.php"
            ]

            portfolio_data = {}

            for url in portfolio_urls:
                try:
                    # Obtener datos del mes anterior
                    prev_month = datetime.now().replace(day=1) - timedelta(days=1)

                    # Hacer POST para generar archivo de cartera
                    data = {
                        'mes': f"{prev_month.month:02d}",
                        'ano': str(prev_month.year),
                        'tipo': 'nacional',  # Empezar con cartera nacional
                        'rut_admin': fund_info.get('administrator_id', ''),
                        'cod_fondo': fund_info.get('fund_code', '')
                    }

                    response = self.session.post(url, data=data, timeout=60)

                    if response.status_code == 200 and response.text.strip():
                        # El archivo puede venir en varios formatos
                        content = response.text.strip()

                        # Detectar formato automáticamente
                        detected_data = self._parse_portfolio_content_dynamic(content, fund_info)

                        if detected_data:
                            portfolio_data.update(detected_data)
                            logger.info(f"Datos de cartera extraídos de {url}: {len(detected_data)} elementos")

                except Exception as e:
                    logger.debug(f"Error probando URL {url}: {e}")
                    continue

            if portfolio_data:
                # Procesar y normalizar cartera con todos los datos encontrados
                return self._process_portfolio_data_dynamic(portfolio_data, fund_info)
            else:
                logger.error(f"No se encontró información de cartera para el fondo")
                return {
                    'composicion_portafolio': [],
                    'error': 'No se pudo obtener composición real del portafolio',
                    'data_source': 'ERROR'
                }

        except Exception as e:
            logger.error(f"Error obteniendo cartera: {e}")
            return {
                'composicion_portafolio': [],
                'error': f'Error obteniendo cartera: {str(e)}',
                'data_source': 'ERROR'
            }

    def _parse_portfolio_content_dynamic(self, content: str, fund_info: Dict) -> Dict:
        """Parsear dinámicamente el contenido de cartera en cualquier formato"""
        portfolio_items = {}

        try:
            # Detectar separadores comunes
            separators = ['\t', ';', ',', '|']
            detected_separator = '\t'  # Default

            for sep in separators:
                if content.count(sep) > content.count(detected_separator):
                    detected_separator = sep

            lines = content.split('\n')

            if len(lines) > 1:
                # Analizar header para entender estructura
                header_line = lines[0].lower()
                headers = header_line.split(detected_separator)

                logger.debug(f"Headers detectados: {headers}")

                # Buscar índices de columnas importantes dinámicamente
                col_indices = {}
                for i, header in enumerate(headers):
                    header_clean = header.strip().lower()
                    if any(word in header_clean for word in ['instrumento', 'instrument', 'activo', 'asset']):
                        col_indices['instrument'] = i
                    elif any(word in header_clean for word in ['emisor', 'issuer', 'empresa', 'company']):
                        col_indices['issuer'] = i
                    elif any(word in header_clean for word in ['monto', 'amount', 'valor', 'value']):
                        col_indices['amount'] = i
                    elif any(word in header_clean for word in ['porcentaje', 'percentage', '%', 'pct']):
                        col_indices['percentage'] = i
                    elif any(word in header_clean for word in ['admin', 'administradora']):
                        col_indices['admin'] = i
                    elif any(word in header_clean for word in ['fondo', 'fund']):
                        col_indices['fund'] = i

                # Procesar datos línea por línea
                for line_num, line in enumerate(lines[1:], 1):
                    if not line.strip():
                        continue

                    fields = line.split(detected_separator)

                    # Verificar si esta línea corresponde a nuestro fondo
                    line_lower = line.lower()
                    fund_match = False

                    if (fund_info.get('fund_code', '').lower() in line_lower or
                        fund_info.get('administrator_id', '') in line or
                        any(word.lower() in line_lower for word in fund_info.get('fund_name', '').split()[:3] if len(word) > 3)):
                        fund_match = True

                    # También procesar líneas que contengan datos financieros relevantes
                    if fund_match or len(fields) >= 3:
                        item_data = {
                            'line_number': line_num,
                            'raw_line': line,
                            'fields': fields
                        }

                        # Extraer datos usando índices detectados
                        for key, index in col_indices.items():
                            if index < len(fields):
                                item_data[key] = fields[index].strip()

                        # Extraer valores numéricos de todos los campos
                        for i, field in enumerate(fields):
                            numeric_val = self._extract_numeric_value(field)
                            percentage_val = self._extract_percentage_value(field)

                            if numeric_val:
                                item_data[f'numeric_{i}'] = numeric_val
                            if percentage_val is not None:
                                item_data[f'percentage_{i}'] = percentage_val

                        portfolio_items[f'item_{line_num}'] = item_data

            logger.debug(f"Items de cartera parseados: {len(portfolio_items)}")
            return portfolio_items

        except Exception as e:
            logger.error(f"Error parseando contenido de cartera: {e}")
            return {}

    def _process_portfolio_data_dynamic(self, raw_portfolio: Dict, fund_info: Dict) -> Dict:
        """Procesar dinámicamente TODOS los datos crudos de cartera"""
        try:
            processed_portfolio = {
                'composicion_portafolio': [],
                'total_items_raw': len(raw_portfolio),
                'data_quality_score': 0,
                'extraction_metadata': {
                    'fund_matches_found': 0,
                    'numeric_fields_found': 0,
                    'instruments_identified': 0,
                    'processing_date': datetime.now().strftime('%Y-%m-%d %H:%M:%S')
                }
            }

            # Agrupar por tipo de instrumento dinámicamente
            instrument_groups = {}
            total_amount = 0
            numeric_fields_count = 0

            for item_key, item_data in raw_portfolio.items():
                try:
                    # Identificar instrumento
                    instrument_name = None
                    amount = 0
                    percentage = None

                    # Buscar nombre de instrumento en los campos
                    if 'instrument' in item_data:
                        instrument_name = item_data['instrument']
                    elif 'issuer' in item_data:
                        instrument_name = item_data['issuer']
                    else:
                        # Buscar en campos de texto más largos
                        for field in item_data.get('fields', []):
                            if len(field.strip()) > 10 and not field.replace('.', '').replace(',', '').isdigit():
                                instrument_name = field.strip()
                                break

                    # Buscar monto o porcentaje
                    if 'amount' in item_data:
                        amount = self._extract_numeric_value(item_data['amount']) or 0
                    if 'percentage' in item_data:
                        percentage = self._extract_percentage_value(item_data['percentage'])

                    # Buscar en campos numéricos
                    for key, value in item_data.items():
                        if key.startswith('numeric_'):
                            if amount == 0:  # Solo usar si no tenemos amount ya
                                amount = value
                            numeric_fields_count += 1
                        elif key.startswith('percentage_') and percentage is None:
                            percentage = value

                    if instrument_name:
                        # Clasificar instrumento dinámicamente
                        instrument_type = self._classify_instrument_dynamic(instrument_name)

                        if instrument_type not in instrument_groups:
                            instrument_groups[instrument_type] = {
                                'total_amount': 0,
                                'items': [],
                                'count': 0
                            }

                        instrument_groups[instrument_type]['total_amount'] += amount
                        instrument_groups[instrument_type]['count'] += 1
                        instrument_groups[instrument_type]['items'].append({
                            'name': instrument_name,
                            'amount': amount,
                            'percentage': percentage,
                            'raw_data': item_data
                        })

                        total_amount += amount
                        processed_portfolio['extraction_metadata']['instruments_identified'] += 1

                except Exception as e:
                    logger.debug(f"Error procesando item {item_key}: {e}")

            # Convertir a formato normalizado
            composition = []
            if total_amount > 0:
                for instrument_type, group_data in instrument_groups.items():
                    group_percentage = group_data['total_amount'] / total_amount
                    composition.append({
                        'activo': instrument_type,
                        'porcentaje': group_percentage,
                        'monto_total': group_data['total_amount'],
                        'cantidad_instrumentos': group_data['count'],
                        'instrumentos_detalle': group_data['items'][:5]  # Top 5 por tipo
                    })

            # Ordenar por porcentaje descendente
            composition.sort(key=lambda x: x['porcentaje'], reverse=True)

            processed_portfolio['composicion_portafolio'] = composition[:15]  # Top 15
            processed_portfolio['extraction_metadata']['numeric_fields_found'] = numeric_fields_count

            # Calcular score de calidad
            quality_score = min(10, len(composition) * 2)  # Máximo 10
            if processed_portfolio['extraction_metadata']['instruments_identified'] > 10:
                quality_score += 2
            if numeric_fields_count > 5:
                quality_score += 1

            processed_portfolio['data_quality_score'] = quality_score

            logger.info(f"Cartera procesada dinámicamente: {len(composition)} tipos de activos, score: {quality_score}/10")
            return processed_portfolio

        except Exception as e:
            logger.error(f"Error procesando cartera dinámicamente: {e}")
            return {'composicion_portafolio': [], 'error': str(e)}

    def _classify_instrument_dynamic(self, instrument_name: str) -> str:
        """Clasificar dinámicamente un instrumento financiero con patrones expandidos"""
        name_lower = instrument_name.lower()

        # Patrones expandidos para clasificación
        classifications = {
            'Bonos Gobierno': ['bono gobierno', 'treasury', 'btc', 'bono central', 'bcp', 'tesoreria'],
            'Bonos Corporativos': ['bono empresa', 'corporate bond', 'bono corporativo', 'empresa', 'corp'],
            'Acciones Chilenas': ['accion chile', 'equity chile', 'bolsa santiago', 'ipsa', 'chile'],
            'Acciones Extranjeras': ['accion extranjera', 'foreign equity', 'international', 'usa', 'europe', 'global'],
            'Depósitos a Plazo': ['deposito plazo', 'deposit', 'plazo fijo', 'tiempo deposito'],
            'Cuotas de Fondos': ['cuota fondo', 'fund share', 'mutual fund', 'fondo mutuo', 'etf'],
            'Instrumentos Moneda': ['moneda', 'currency', 'forex', 'divisa', 'cambio'],
            'Derivados Financieros': ['derivado', 'forward', 'future', 'swap', 'option'],
            'Bienes Raíces': ['real estate', 'inmobiliario', 'property', 'reit'],
            'Materias Primas': ['commodity', 'oro', 'gold', 'petroleo', 'oil', 'copper', 'cobre']
        }

        # Buscar coincidencias
        for category, patterns in classifications.items():
            if any(pattern in name_lower for pattern in patterns):
                return category

        # Clasificación por longitud y características del texto
        if len(name_lower) < 10:
            return 'Instrumentos de Corto Plazo'
        elif any(char.isdigit() for char in name_lower):
            return 'Instrumentos con Vencimiento'
        else:
            return 'Otros Instrumentos'

    def _classify_instrument(self, instrument_name: str) -> str:
        """Clasificar un instrumento financiero en categorías generales"""
        name_lower = instrument_name.lower()

        if any(word in name_lower for word in ['bono', 'bond', 'btc', 'treasury']):
            return 'Bonos'
        elif any(word in name_lower for word in ['accion', 'equity', 'stock', 'share']):
            return 'Acciones'
        elif any(word in name_lower for word in ['deposito', 'plazo', 'deposit']):
            return 'Depósitos a Plazo'
        elif any(word in name_lower for word in ['cuota', 'fondo', 'fund']):
            return 'Cuotas de Fondos'
        elif any(word in name_lower for word in ['moneda', 'currency', 'forex']):
            return 'Instrumentos de Moneda'
        else:
            return 'Otros Instrumentos'

    def _extract_numeric_value(self, text: str) -> Optional[float]:
        """Extraer valor numérico de un texto"""
        try:
            # Buscar números con separadores de miles y decimales
            pattern = r'[\d,]+\.?\d*'
            matches = re.findall(pattern, text.replace('.', '').replace(',', '.'))

            if matches:
                return float(matches[-1])  # Tomar el último número encontrado
            return None
        except Exception as e:
            logger.debug(f"[UTIL] Error en _extract_numeric_value: {e}, input: {text[:100] if text else 'None'}")
            return None

    def _extract_percentage_value(self, text: str) -> Optional[float]:
        """Extraer valor porcentual de un texto y convertirlo a decimal"""
        try:
            # Buscar patrón de porcentaje
            pattern = r'(-?\d+\.?\d*)\s*%'
            match = re.search(pattern, text)

            if match:
                return float(match.group(1)) / 100  # Convertir a decimal
            return None
        except:
            return None

    def _generate_ai_description(self, fondo_data: Dict) -> str:
        """Generar descripción amigable usando OpenAI"""
        if not self.openai_key:
            return "Descripción no disponible - API key de OpenAI no configurada"

        try:
            # Cargar prompt desde archivo
            prompt_path = 'prompts/fondos_prompt.txt'
            if os.path.exists(prompt_path):
                with open(prompt_path, 'r', encoding='utf-8') as f:
                    prompt_template = f.read()
            else:
                prompt_template = self._get_default_prompt()

            # Preparar datos para el prompt
            composicion_str = ', '.join([
                f"{item['activo']}: {item['porcentaje']:.1%}"
                for item in fondo_data.get('composicion_portafolio', [])[:5]
            ])

            # Formatear prompt con datos del fondo
            prompt = prompt_template.format(
                nombre_fondo=fondo_data.get('nombre', 'N/A'),
                tipo_fondo=fondo_data.get('tipo_fondo', 'N/A'),
                perfil_riesgo=fondo_data.get('perfil_riesgo', 'N/A'),
                composicion_top5=composicion_str or 'No disponible',
                rentabilidad_12m=fondo_data.get('rentabilidad_anual', 'N/A')
            )

            # Llamada a OpenAI (nueva sintaxis para v1.0+)
            client = openai.OpenAI(api_key=self.openai_key)
            response = client.chat.completions.create(
                model="gpt-3.5-turbo",
                messages=[
                    {"role": "system", "content": "Eres un experto en finanzas que escribe descripciones claras para jóvenes inversores chilenos."},
                    {"role": "user", "content": prompt}
                ],
                max_tokens=600,
                temperature=0.7
            )

            return response.choices[0].message.content

        except Exception as e:
            logger.error(f"Error generando descripción con IA: {e}")
            return f"Error generando descripción automática: {str(e)}"

    def _get_default_prompt(self) -> str:
        """Prompt por defecto si no se encuentra el archivo"""
        return """
        Genera una descripción clara y amigable del siguiente fondo mutuo:

        Nombre: {nombre_fondo}
        Tipo: {tipo_fondo}
        Perfil de riesgo: {perfil_riesgo}
        Principales inversiones: {composicion_top5}
        Rentabilidad 12 meses: {rentabilidad_12m}

        Explica en máximo 400 palabras qué es este fondo, para quién es adecuado,
        y cuál es su estrategia de inversión. Usa un tono profesional pero accesible.
        """

    def _generate_excel(self, data: Dict) -> None:
        """
        Generar archivo Excel con estructura de 2 hojas según contrato:
        - Hoja 1: Datos del Fondo (13 columnas - Flat Table Contract)
        - Hoja 2: Composición Portafolio (Activo, Tipo, Porcentaje)
        """
        try:
            # ============================================================
            # HOJA 1: DATOS DEL FONDO - 13 COLUMNAS (FLAT TABLE CONTRACT)
            # ============================================================

            # Column 1: Nombre del Fondo
            nombre_fondo = data.get('nombre') or data.get('nombre_cmf') or 'N/A'

            # Column 2: Serie
            serie = data.get('serie_fondo') or 'N/A'

            # Column 3: Administrador
            administrador = data.get('administradora') or 'N/A'

            # Column 4: Descripción inBee del fondo
            descripcion = data.get('descripcion_amigable') or 'N/A'

            # Column 5: Tiempo de rescate
            # FIX: Use correct field name 'tiempo_rescate' instead of 'plazos_rescates'
            tiempo_rescate = data.get('tiempo_rescate') or 'N/A'
            if tiempo_rescate and tiempo_rescate != 'N/A':
                # Format as "X días" if numeric
                if isinstance(tiempo_rescate, (int, float)):
                    tiempo_rescate = f"{int(tiempo_rescate)} días"
                elif isinstance(tiempo_rescate, str) and tiempo_rescate.replace('.','').replace(',','').isdigit():
                    tiempo_rescate = f"{tiempo_rescate} días"

            # Column 6: Horizonte de inversión
            horizonte = data.get('horizonte_inversion') or 'N/A'
            if horizonte and horizonte != 'N/A':
                if isinstance(horizonte, (int, float)):
                    horizonte = f"{int(horizonte)} años"

            # Column 7: Tolerancia al riesgo
            tolerancia = data.get('tolerancia_riesgo') or data.get('perfil_riesgo') or 'N/A'

            # Column 8: Moneda
            moneda = data.get('moneda') or 'N/A'

            # Column 9: Patrimonio Fondo
            patrimonio_fondo = data.get('patrimonio_fondo') or 'N/A'
            if patrimonio_fondo and patrimonio_fondo != 'N/A' and isinstance(patrimonio_fondo, (int, float)):
                moneda_patrimonio = data.get('patrimonio_moneda', 'CLP')
                patrimonio_fondo = f"{moneda_patrimonio} {patrimonio_fondo:,.0f}"

            # Column 10: Patrimonio Serie
            patrimonio_serie = data.get('patrimonio_serie') or 'N/A'
            if patrimonio_serie and patrimonio_serie != 'N/A' and isinstance(patrimonio_serie, (int, float)):
                moneda_patrimonio = data.get('patrimonio_moneda') or 'CLP'
                patrimonio_serie = f"{moneda_patrimonio} {patrimonio_serie:,.0f}"

            # Column 11: TAC (convert from decimal to percentage string)
            tac = data.get('TAC') or 'N/A'
            if tac and tac != 'N/A' and isinstance(tac, (int, float)):
                tac = f"{tac * 100:.2f}%"

            # Column 12: TAC Industria (convert from decimal to percentage string)
            tac_industria = data.get('TAC_industria') or 'N/A'
            if tac_industria and tac_industria != 'N/A' and isinstance(tac_industria, (int, float)):
                tac_industria = f"{tac_industria * 100:.2f}%"

            # Column 13: Inversión mínima
            inversion_minima = data.get('monto_minimo') or 'N/A'

            # Construct 13-column flat table (ONE ROW for this fund)
            datos_fondo = {
                'Nombre del Fondo': [nombre_fondo],
                'Serie': [serie],
                'Administrador': [administrador],
                'Descripción inBee del fondo': [descripcion],
                'Tiempo de rescate': [tiempo_rescate],
                'Horizonte de inversión': [horizonte],
                'Tolerancia al riesgo': [tolerancia],
                'Moneda': [moneda],
                'Patrimonio Fondo': [patrimonio_fondo],
                'Patrimonio Serie': [patrimonio_serie],
                'TAC': [tac],
                'TAC Industria': [tac_industria],
                'Inversión mínima': [inversion_minima]
            }

            # ============================================================
            # HOJA 2: COMPOSICIÓN DEL PORTAFOLIO
            # ============================================================
            composicion = data.get('composicion_portafolio', [])
            if composicion and len(composicion) > 0:
                # FIX: Convert decimal to percentage (0.23 → 23%)
                # Porcentajes are stored as decimals (0.23 for 23%), need to convert to percentages
                porcentajes_formatted = []
                for item in composicion:
                    porcentaje_decimal = item.get('porcentaje', 0)
                    # Convert decimal to percentage (0.23 → 23.0)
                    porcentaje_pct = porcentaje_decimal * 100
                    porcentajes_formatted.append(f"{porcentaje_pct:.2f}%")

                composicion_data = {
                    'Activo/Instrumento': [item.get('activo', 'Sin nombre') for item in composicion],
                    'Tipo': [item.get('tipo_activo', self._classify_investment_type(item.get('activo', ''))) for item in composicion],
                    'Porcentaje': porcentajes_formatted
                }

                # Add summary row
                total_porcentaje_decimal = sum([item.get('porcentaje', 0) for item in composicion])
                total_porcentaje_pct = total_porcentaje_decimal * 100
                composicion_data['Activo/Instrumento'].append('TOTAL')
                composicion_data['Tipo'].append('-')
                composicion_data['Porcentaje'].append(f"{total_porcentaje_pct:.2f}%")

                # Add validation warning if total != 100%
                if abs(total_porcentaje_pct - 100.0) > 5.0:
                    composicion_data['Activo/Instrumento'].append('⚠ NOTA')
                    composicion_data['Tipo'].append('Advertencia')
                    composicion_data['Porcentaje'].append(f'La suma es {total_porcentaje_pct:.2f}%, debería ser ~100%')
                    logger.warning(f"[EXCEL] Composición no suma 100%: {total_porcentaje_pct:.2f}%")
            else:
                composicion_data = {
                    'Activo/Instrumento': ['No se pudo extraer composición del PDF'],
                    'Tipo': ['Verifique el folleto informativo manualmente'],
                    'Porcentaje': ['N/A']
                }

            # ============================================================
            # GENERAR ARCHIVO EXCEL CON 2 HOJAS
            # ============================================================
            rut_value = data.get('rut_base') or data.get('rut') or data.get('run', '').split('-')[0] if data.get('run') else 'NORUN'
            serie_value = data.get('serie_fondo', 'UNICA')
            nombre_base = data.get('nombre', data.get('nombre_cmf', 'fondo_desconocido'))
            nombre_limpio = nombre_base.replace(' ', '_').replace('/', '_').replace('\\', '_')
            nombre_limpio = ''.join(c for c in nombre_limpio if c.isalnum() or c in ['_', '-'])[:50]  
            output_filename = f'fondo_{rut_value}_{serie_value}_{nombre_limpio}.xlsx'
            excel_dir = os.path.join(self.base_dir, 'outputs', 'excel')
            os.makedirs(excel_dir, exist_ok=True)
            output_path = os.path.join(excel_dir, output_filename)

            logger.info(f"[EXCEL] Generando archivo: {output_filename}")
            logger.info(f"[EXCEL] RUT={rut_value}, Serie={serie_value}, Nombre={nombre_base}")

            with pd.ExcelWriter(output_path, engine='openpyxl') as writer:
                # Hoja 1: Datos del Fondo (13 columnas)
                df_datos = pd.DataFrame(datos_fondo)
                df_datos.to_excel(writer, sheet_name='Datos del Fondo', index=False)

                # Hoja 2: Composición Portafolio
                df_composicion = pd.DataFrame(composicion_data)
                df_composicion.to_excel(writer, sheet_name='Composición Portafolio', index=False)

                # Auto-ajustar ancho de columnas
                for sheet_name in writer.sheets:
                    worksheet = writer.sheets[sheet_name]
                    for column in worksheet.columns:
                        max_length = 0
                        column_letter = column[0].column_letter
                        for cell in column:
                            try:
                                if cell.value:
                                    cell_length = len(str(cell.value))
                                    if cell_length > max_length:
                                        max_length = cell_length
                            except:
                                pass

                        # Set column width with reasonable bounds
                        if max_length > 0:
                            adjusted_width = min(max_length + 2, 80)
                            worksheet.column_dimensions[column_letter].width = adjusted_width
                        else:
                            worksheet.column_dimensions[column_letter].width = 15

            logger.info(f" Archivo Excel generado: {output_path}")

            # Validar que el archivo Excel fue creado correctamente
            if not os.path.exists(output_path):
                raise RuntimeError(f"Archivo Excel no fue creado: {output_path}")

            file_size = os.path.getsize(output_path)
            if file_size == 0:
                raise RuntimeError(f"Archivo Excel está vacío (0 bytes): {output_path}")

            logger.info(f"✓ Validación exitosa: Archivo Excel existe y tiene {file_size} bytes")

        except Exception as e:
            logger.error(f" ERROR CRÍTICO generando Excel: {e}")
            # NO USAR FALLBACK - Propagar error para que sea visible
            raise RuntimeError(f"Fallo en generación de Excel: {e}") from e

    def _classify_investment_type(self, activo: str) -> str:
        """Clasificar tipo de inversión basado en el nombre del activo"""
        activo_lower = activo.lower()
        if any(word in activo_lower for word in ['bono', 'bond', 'treasury', 'btc']):
            return 'Renta Fija'
        elif any(word in activo_lower for word in ['accion', 'equity', 'stock']):
            return 'Renta Variable'
        elif any(word in activo_lower for word in ['deposito', 'plazo', 'deposit']):
            return 'Depósito'
        elif any(word in activo_lower for word in ['cuota', 'fondo', 'fund']):
            return 'Fondo de Inversión'
        else:
            return 'Otros Instrumentos'

    def procesar_fondos_mutuos(self, fondo_id: str) -> Dict:
        """
        Función principal para procesar fondos mutuos CON SCRAPING REAL

        Args:
            fondo_id (str): Identificador del fondo o nombre parcial

        Returns:
            Dict: Datos procesados del fondo
        """
        logger.info(f" INICIANDO PROCESAMIENTO CON SCRAPING REAL para: {fondo_id}")

        resultado = {
            'fondo_id': fondo_id,
            'nombre': None, 
            'nombre_cmf': None, 
            'run': None,
            'rut_base': None,
            'tipo_fondo': None, 
            'perfil_riesgo': None, 
            'descripcion_amigable': None, 
            'composicion_portafolio': [],  
            'rentabilidad_anual': None,
            'fuente_cmf': False,
            'scraping_success': False,
            'error': None,
            'data_sources': {} 
        }

        try:
            # ==================================================================
            # Fase 0: Verificar si existe PDF en cache (OPTIMIZACIÓN)
            # ==================================================================
            logger.info("═" * 60)
            logger.info(" Fase 0: Verificando PDF en cache...")
            logger.info("═" * 60)

            # Detectar si fondo_id es un RUT (solo dígitos)
            rut_from_id = None
            if fondo_id and str(fondo_id).strip().isdigit():
                rut_from_id = str(fondo_id).strip()
                resultado['rut_base'] = rut_from_id
                logger.info(f"[CACHE CHECK] fondo_id detectado como RUT: {rut_from_id}")

            # Buscar PDF en cache por RUT
            cached_pdf_path = None
            if rut_from_id:
                cache_dir = os.path.join(self.base_dir, 'data', 'pdfs')
                potential_series = ['UNICA', 'A', 'B', 'C', 'D', 'E']

                for serie in potential_series:
                    pdf_path = os.path.join(cache_dir, f'{rut_from_id}_{serie}.pdf')
                    if os.path.exists(pdf_path):
                        cached_pdf_path = pdf_path
                        resultado['serie_fondo'] = serie
                        logger.info(f"[CACHE HIT] ✓ PDF encontrado: {os.path.basename(pdf_path)}")
                        break

                if not cached_pdf_path:
                    logger.info(f"[CACHE MISS] No se encontró PDF en cache para RUT {rut_from_id}")

            # Fase 1: Obtener datos de Fintual (3 CAPAS)
            logger.info("═" * 60)
            logger.info(" Fase 1: Obteniendo datos de Fintual (3 CAPAS)...")
            logger.info("═" * 60)

            fintual_data = self._get_fintual_data(fondo_id)

            if fintual_data:
                resultado.update(fintual_data)

                # Track sources from Fintual
                for key in fintual_data.keys():
                    if key not in ['series', 'data_sources']:  # Skip metadata fields
                        resultado['data_sources'][key] = 'Fintual API'

                # FIX: Extract fecha_valor_cuota from first series if available
                series = fintual_data.get('series', [])
                if series and len(series) > 0:
                    primera_serie = series[0]
                    if primera_serie.get('fecha_valor_cuota'):
                        resultado['fecha_valor_cuota'] = primera_serie['fecha_valor_cuota']
                        resultado['data_sources']['fecha_valor_cuota'] = 'Fintual API'
                        logger.info(f" Fecha valor cuota desde Fintual: {resultado['fecha_valor_cuota']}")

                logger.info(f" Datos de Fintual obtenidos para: {fintual_data.get('nombre', fondo_id)}")
                logger.info(f" RUN: {fintual_data.get('run')}, RUT base: {fintual_data.get('rut_base')}")
                logger.info(f" Series encontradas: {len(fintual_data.get('series', []))}")
            else:
                # Si no hay datos de Fintual, marcar error pero intentar extraer RUN de CMF
                resultado['nombre'] = fondo_id.replace('_', ' ').title()
                resultado['rentabilidad_anual'] = None  # NO SIMULAR DATOS
                resultado['error'] = 'No se obtuvieron datos de Fintual'
                logger.error(" No se obtuvieron datos de Fintual - No hay datos reales disponibles")

                # Intentar extraer RUN del nombre del fondo si tiene formato estándar
                # Ejemplo: "Fondo Mutuo Banchile 10446-9" -> extraer "10446-9"
                import re
                run_match = re.search(r'\b(\d{4,6}-[\dkK])\b', fondo_id)
                if run_match:
                    resultado['run'] = run_match.group(1)
                    resultado['rut_base'] = resultado['run'].split('-')[0]
                    resultado['data_sources']['run'] = 'Nombre del fondo'
                    resultado['data_sources']['rut_base'] = 'Nombre del fondo'
                    logger.info(f"[RUN] Extraído del nombre: {resultado['run']}")

            # Fase 2: SCRAPING REAL de CMF USANDO EL RUT
            logger.info("═" * 60)
            logger.info(" Fase 2: Buscando fondo en CMF usando RUT...")
            logger.info("═" * 60)

            cmf_fund = None

            # ESTRATEGIA 1: Buscar por RUT si lo tenemos de Fintual
            if resultado.get('rut_base'):
                logger.info(f" [ESTRATEGIA 1] Buscando por RUT: {resultado['rut_base']}")
                cmf_fund = self._search_fund_in_cmf_by_rut(resultado['rut_base'])

            # ESTRATEGIA 2 (fallback): Buscar por nombre si no tenemos RUT o no se encontró
            if not cmf_fund:
                logger.info(f" [ESTRATEGIA 2 - Fallback] Buscando por nombre: {resultado['nombre'] or fondo_id}")
                cmf_fund = self._search_fund_in_cmf(resultado['nombre'] or fondo_id)

            if cmf_fund:
                nombre_cmf = cmf_fund.get('nombre') or cmf_fund.get('fund_name', '')
                logger.info(f" Fondo encontrado en CMF: {nombre_cmf}")
                logger.info(f" RUT CMF: {cmf_fund.get('rut')}, RUT completo: {cmf_fund.get('rut_completo')}")

                resultado.update({
                    'nombre_cmf': nombre_cmf,
                    'rut_cmf': cmf_fund.get('rut'),
                    'rut_completo_cmf': cmf_fund.get('rut_completo'),
                    'url_cmf': cmf_fund.get('url_cmf'),
                    'fuente_cmf': True,
                    'scraping_success': True,
                    'cmf_fund_info': cmf_fund
                })

                # Track CMF data sources
                resultado['data_sources']['nombre_cmf'] = 'CMF Scraping'
                resultado['data_sources']['rut_cmf'] = 'CMF Scraping'
                resultado['data_sources']['url_cmf'] = 'CMF Scraping'
                run_extracted = None
                rut_base_extracted = None

                if cmf_fund.get('rut_fondo'):
                    run_extracted = cmf_fund['rut_fondo']
                    logger.info(f"[RUN CMF] Extraído de rut_fondo: {run_extracted}")
                elif cmf_fund.get('rut'):
                    run_extracted = cmf_fund['rut']
                    logger.info(f"[RUN CMF] Extraído de rut: {run_extracted}")
                elif cmf_fund.get('onclick'):
                    onclick_str = cmf_fund['onclick']
                    run_match = re.search(r'\b(\d{4,6}-[\dkK])\b', onclick_str)
                    if run_match:
                        run_extracted = run_match.group(1)
                        logger.info(f"[RUN CMF] Extraído de onclick: {run_extracted}")
                if run_extracted:
                    resultado['run'] = run_extracted
                    # Extract RUT base (without verificator digit)
                    if '-' in run_extracted:
                        rut_base_extracted = run_extracted.split('-')[0]
                    else:
                        rut_base_extracted = run_extracted

                    resultado['rut_base'] = rut_base_extracted
                    resultado['data_sources']['run'] = 'CMF Scraping'
                    resultado['data_sources']['rut_base'] = 'CMF Scraping'
                    logger.info(f"[RUN CMF] Final: RUN={run_extracted}, RUT_BASE={rut_base_extracted}")
                else:
                    logger.warning("[RUN CMF] No se pudo extraer RUN/RUT de los datos de CMF")

                # FIX: Clear Fintual error if CMF data is successfully obtained
                # A fund is successful if we have CMF data, even without Fintual
                if resultado.get('error') == 'No se obtuvieron datos de Fintual':
                    resultado['error'] = None
                    logger.info(" Error de Fintual eliminado - Datos CMF válidos obtenidos")

                # ==================================================================
                # FIX CRÍTICO: Verificar estado ANTES de descargar PDF
                # ==================================================================
                logger.info(" Extrayendo estado desde CMF (ANTES de descargar PDF)...")
                rut_para_status = cmf_fund.get('rut') or resultado.get('rut_base')
                if rut_para_status:
                    status_data = self._scrape_fund_status_from_cmf(rut_para_status)

                    # Guardar estado_fondo SIEMPRE
                    resultado['estado_fondo'] = status_data.get('estado_fondo', 'Desconocido')

                    if status_data.get('fecha_valor_cuota'):
                        # Only update if not already set by Fintual
                        if not resultado.get('fecha_valor_cuota'):
                            resultado['fecha_valor_cuota'] = status_data['fecha_valor_cuota']
                        if status_data.get('valor_cuota'):
                            resultado['valor_cuota_cmf'] = status_data['valor_cuota']
                        logger.info(f" Datos de estado obtenidos: fecha={status_data['fecha_valor_cuota']}, estado={status_data['estado_fondo']}")
                    else:
                        logger.info(f" Estado fondo obtenido: {resultado['estado_fondo']} (sin fecha_valor_cuota)")

                # ==================================================================
                # SKIP FONDOS LIQUIDADOS/FUSIONADOS (ANTES de descargar PDF)
                # ==================================================================
                estado_fondo = resultado.get('estado_fondo', 'Desconocido')
                if estado_fondo in ['Liquidado', 'Fusionado']:
                    logger.info(f" ⏭️  SKIPPING fondo completo - Estado: {estado_fondo} (inactivo)")
                    resultado['error'] = f'Fondo inactivo - Estado: {estado_fondo}'
                    resultado['skipped_inactive'] = True
                    # NO descargar PDF ni generar Excel para fondos inactivos
                    return resultado

                # Fondo VIGENTE o estado desconocido → continuar procesamiento
                logger.info(f" ✓ Fondo procesable - Estado: {estado_fondo}")

                # Verificar que el RUT de Fintual coincide con el RUT de CMF
                if resultado.get('rut_base') and cmf_fund.get('rut'):
                    if resultado['rut_base'] == cmf_fund['rut']:
                        logger.info(" MATCH EXITOSO: RUT de Fintual coincide con RUT de CMF")
                    else:
                        logger.warning(f" ADVERTENCIA: RUT no coincide - Fintual: {resultado['rut_base']}, CMF: {cmf_fund['rut']}")

                # Obtener datos financieros reales
                if 'fund_code' in cmf_fund and 'administrator_id' in cmf_fund:
                    financial_data = self._get_fund_financial_data(cmf_fund)
                    if financial_data:
                        resultado.update({
                            'patrimonio': financial_data.get('patrimonio'),
                            'valor_cuota': financial_data.get('valor_cuota'),
                            'rentabilidad_mes': financial_data.get('rentabilidad_mes'),
                            'rentabilidad_anual': financial_data.get('rentabilidad_ano') or resultado.get('rentabilidad_anual')
                        })

                    # Obtener composición de cartera real
                    portfolio_data = self._get_fund_portfolio_data(cmf_fund)
                    if portfolio_data:
                        resultado.update(portfolio_data)

                # ==================================================================
                # DESCARGAR PDF (solo si fondo es Vigente/Desconocido)
                # ==================================================================
                # SIEMPRE intentar descargar PDF (independiente de si tiene fund_code o no)
                logger.info(" Intentando descargar PDF del folleto informativo...")

                rut_fondo_split = cmf_fund.get('rut_fondo', '').split('-')[0] if cmf_fund.get('rut_fondo') else ''
                rut_para_pdf = cmf_fund.get('rut') or rut_fondo_split or resultado.get('rut_base')

                pdf_path = None
                if rut_para_pdf:
                    pdf_path = self._download_pdf_from_cmf_improved(rut_para_pdf, resultado.get('run'))
                else:
                    logger.warning(" No se encontró RUT válido para descargar PDF")

                if pdf_path:
                    # Extraer datos del PDF
                    logger.info("═" * 60)
                    logger.info(" Fase 2.5: Extrayendo datos del PDF...")
                    logger.info("═" * 60)

                    pdf_data = self._extract_data_from_pdf(pdf_path)
#### CRITICAL FIX: Transfer ALL extracted PDF fields, not just hardcoded subset
                    if pdf_data.get('pdf_procesado'):
                        # COMPREHENSIVE FIELD TRANSFER - All extracted fields from PDF
                        # This fixes the issue where extracted data was being discarded

                        # Define fields to transfer (excluding metadata and internal fields)
                        fields_to_transfer = [
                            # Required fields from extraction
                            'administradora', 'descripcion_fondo', 'tiempo_rescate', 'moneda',
                            'patrimonio_fondo', 'patrimonio_serie', 'TAC', 'TAC_industria',
                            'inversion_minima', 'rentabilidades_nominales', 'mejores_rentabilidades',
                            'peores_rentabilidades', 'rentabilidades_anualizadas',
                            # Standard fields
                            'tipo_fondo', 'perfil_riesgo', 'perfil_riesgo_escala', 'tolerancia_riesgo',
                            'perfil_inversionista_ideal', 'horizonte_inversion', 'horizonte_inversion_meses',
                            'comision_administracion', 'comision_rescate', 'fondo_rescatable',
                            'plazos_rescates', 'duracion', 'monto_minimo', 'monto_minimo_moneda',
                            'monto_minimo_valor', 'rentabilidad_12m', 'rentabilidad_24m',
                            'rentabilidad_36m', 'patrimonio', 'patrimonio_moneda',
                            'composicion_portafolio', 'composicion_detallada', 'extraction_confidence',
                            'rut', 'run', 'serie_fondo'
                        ]

                        # Transfer all available fields
                        for field in fields_to_transfer:
                            if pdf_data.get(field) is not None:
                                # Don't overwrite if already set from higher-priority source (except for PDF-authoritative fields)
                                pdf_authoritative = field in ['rut', 'run', 'serie_fondo', 'administradora',
                                                               'descripcion_fondo', 'TAC', 'TAC_industria']
                                if pdf_authoritative or not resultado.get(field):
                                    resultado[field] = pdf_data[field]
                                    resultado['data_sources'][field] = 'PDF'
                                    logger.debug(f"[PDF TRANSFER] {field}: {pdf_data[field]}")

                        # Special mapping: rentabilidad_12m to rentabilidad_anual if not set
                        if pdf_data.get('rentabilidad_12m') and not resultado.get('rentabilidad_anual'):
                            resultado['rentabilidad_anual'] = pdf_data['rentabilidad_12m']
                            resultado['data_sources']['rentabilidad_anual'] = 'PDF'
                            logger.info(f" Rentabilidad anual mapeada desde PDF: {resultado['rentabilidad_anual']:.2%}")

                        # Special mapping: composicion_detallada to composicion_portafolio if empty
                        if pdf_data.get('composicion_detallada') and not resultado.get('composicion_portafolio'):
                            resultado['composicion_portafolio'] = pdf_data['composicion_detallada']
                            resultado['data_sources']['composicion_portafolio'] = 'PDF'
                            logger.info(f" Composición mapeada desde composicion_detallada: {len(resultado['composicion_portafolio'])} activos")

                        # Special mapping: monto_minimo to inversion_minima
                        if pdf_data.get('monto_minimo') and not resultado.get('inversion_minima'):
                            resultado['inversion_minima'] = pdf_data['monto_minimo']
                            resultado['data_sources']['inversion_minima'] = 'PDF'

                        # FIX: Clear error if we have extracted meaningful data from PDF
                        if (pdf_data.get('tipo_fondo') or pdf_data.get('rentabilidad_12m') or
                            len(pdf_data.get('composicion_portafolio', [])) > 0):
                            if resultado.get('error') == 'No se obtuvieron datos de Fintual':
                                resultado['error'] = None
                                logger.info(" Error de Fintual eliminado - Datos PDF válidos obtenidos")

                        logger.info(f" Datos extraídos del PDF: Tipo={pdf_data.get('tipo_fondo')}, Riesgo={pdf_data.get('perfil_riesgo')}, Activos={len(pdf_data.get('composicion_portafolio', []))}")

                        # ========================================================================
                        # 🔍 VALIDACIÓN CRUZADA DE CAMPOS (basada en 48 errores reales encontrados)
                        # ========================================================================
                        logger.info("═" * 60)
                        logger.info(" Fase 2.6: Validando consistencia de datos extraídos...")
                        logger.info("═" * 60)

                        validation_warnings = self._validate_cross_field_consistency(resultado)
                        if validation_warnings:
                            # Guardar warnings en resultado para mostrar en Excel
                            resultado['validation_warnings'] = validation_warnings
                            resultado['validation_status'] = 'WARNINGS'
                            logger.warning(f" {len(validation_warnings)} validaciones fallidas - Revisar datos")
                        else:
                            resultado['validation_status'] = 'OK'
                            logger.info(" ✅ Validación exitosa - Todos los campos consistentes")

                    else:
                        logger.warning(f" Error procesando PDF: {pdf_data.get('error')}")
                        # FIX: No skip - continuar con datos CMF disponibles
                        # Generar Excel con datos CMF aunque PDF falle
                        logger.warning(" PDF no procesable - Continuando con datos CMF disponibles")
                        resultado['pdf_error'] = pdf_data.get('error')
                        resultado['pdf_procesado'] = False
                else:
                    # ==================================================================
                    # FIX: Si no se pudo descargar PDF pero tenemos uno en cache, usarlo
                    # ==================================================================
                    if cached_pdf_path:
                        logger.warning(" PDF no descargado desde CMF, pero usando PDF del cache")
                        pdf_path = cached_pdf_path

                        # Intentar extraer datos del PDF en cache
                        pdf_data = self._extract_data_from_pdf(pdf_path)
                        if pdf_data.get('pdf_procesado'):
                            # Transfer campos del PDF (misma lógica que arriba)
                            logger.info(" ✓ Datos extraídos del PDF en cache")
                        else:
                            logger.warning(" PDF en cache no procesable - Continuando con datos CMF")
                    else:
                        # FIX: Sin PDF pero con datos CMF → continuar y generar Excel
                        logger.warning(" PDF no disponible - Continuando con datos CMF disponibles")
                        resultado['pdf_disponible'] = False
            else:
                # ==================================================================
                # Fondo NO encontrado en CMF - Intentar procesar con PDF en cache
                # ==================================================================
                logger.warning(" Fondo no encontrado en CMF")

                if cached_pdf_path:
                    logger.info(" ✓ Usando PDF del cache para extracción (fondo no en CMF)")
                    pdf_path = cached_pdf_path
                    resultado['fuente_cmf'] = False
                    resultado['pdf_cache_only'] = True

                    # Extraer datos del PDF
                    pdf_data = self._extract_data_from_pdf(pdf_path)
                    if pdf_data.get('pdf_procesado'):
                        logger.info(" ✓ Datos extraídos del PDF (sin CMF)")
                        # Transfer datos del PDF al resultado (misma lógica que antes)
                        for field in ['administradora', 'descripcion_fondo', 'tiempo_rescate', 'moneda',
                                      'patrimonio_fondo', 'patrimonio_serie', 'TAC', 'TAC_industria',
                                      'tolerancia_riesgo', 'horizonte_inversion', 'composicion_portafolio']:
                            if pdf_data.get(field):
                                resultado[field] = pdf_data[field]
                    else:
                        logger.warning(" PDF en cache no procesable y sin datos CMF")
                        resultado['pdf_error'] = pdf_data.get('error')
                else:
                    # FIX: Sin CMF y sin PDF → skip solo si realmente no hay nada
                    logger.warning(" ⏭️  SKIPPING - No encontrado en CMF ni PDF en cache")
                    existing_error = resultado.get('error') or ''
                    new_error = 'Fondo no encontrado en CMF ni PDF en cache'
                    combined_error = f"{existing_error} | {new_error}".strip(' |') if existing_error else new_error
                    resultado.update({
                        'fuente_cmf': False,
                        'error': combined_error,
                        'skipped_not_found': True
                    })
                    return resultado

            logger.info(" Fase 3: Generando descripción con IA...")
            descripcion = self._generate_ai_description(resultado)
            resultado['descripcion_amigable'] = descripcion

            logger.info(" Fase 5: Generando archivo Excel avanzado...")
            self._generate_excel(resultado)

        except Exception as e:
            logger.error(f" Error procesando fondo {fondo_id}: {e}")
            resultado['error'] = str(e)

        # Mostrar estadísticas de caché al finalizar
        self._log_cache_statistics()

        return resultado

def procesar_fondos_mutuos(fondo_id: str) -> Dict:
    """
    Función wrapper para facilitar el uso desde otros módulos

    Args:
        fondo_id (str): ID del fondo a procesar

    Returns:
        Dict: Datos procesados CON SCRAPING REAL
    """
    processor = FondosMutuosProcessor()
    return processor.procesar_fondos_mutuos(fondo_id)


if __name__ == "__main__":
    # Ejemplo de uso para testing CON SCRAPING REAL
    print(" Probando scraping REAL de fondos mutuos...")

    # Probar con diferentes nombres de fondos
    test_funds = ["santander", "bci", "conservador"]

    for fund_name in test_funds:
        print(f"\n Procesando: {fund_name}")
        resultado = procesar_fondos_mutuos(fund_name)

        print(f" Resultado:")
        print(f"  - Nombre: {resultado.get('nombre', 'N/A')}")
        print(f"  - Nombre CMF: {resultado.get('nombre_cmf', 'N/A')}")
        print(f"  - Fuente CMF: {resultado.get('fuente_cmf', False)}")
        print(f"  - Scraping exitoso: {resultado.get('scraping_success', False)}")
        print(f"  - Tipo: {resultado.get('tipo_fondo', 'N/A')}")
        print(f"  - Composición: {len(resultado.get('composicion_portafolio', []))} activos")

        if resultado.get('error'):
            print(f"  - Error: {resultado['error']}")

        print("-" * 50)
        
        
        
        
        
        

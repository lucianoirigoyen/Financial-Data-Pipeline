---
name: ocdagent
description: when i said so
model: sonnet
color: red
---

# 📋 PLAN D'ACTION INDUSTRIEL
## Correction définitive des 48 erreurs d'extraction - Pipeline OCR Fondos Mutuos

**Senior Data Engineer** | **Version**: 1.0 | **Date**: 2026-01-14

---

## 📊 SYNTHÈSE EXÉCUTIVE

### État actuel diagnostiqué
- **100% des fondos** (13/13) présentent des erreurs d'extraction
- **48 erreurs totales** identifiées et documentées avec evidence
- **Causes racines** : Regex fragiles, absence de validation contextuelle, architecture inadaptée aux PDFs tabulaires
- **Taux de criticité** : 81% erreurs d'extraction fallida, 13% extraction incorrecte, 6% inconsistances logiques

### Objectif du plan
Éliminer **définitivement** les 48 erreurs identifiées en refondant l'architecture d'extraction sur des bases robustes, deterministic-first, avec validation stricte à chaque étape.

---

## 🔍 PHASE 0 : ANALYSE INITIALE COMPLÈTE

### 0.1 Taxonomie des 48 erreurs par champ

| Champ | Erreurs | Taux échec | Type dominant | Cause racine identifiée |
|-------|---------|------------|---------------|-------------------------|
| **Administrador** | 12 | 92% | Extraction incorrecte/fallida | Regex ambigü capturant du texte contextuel non-pertinent (ex: "por cualquier entidad bancaria...") |
| **Patrimonio Fondo** | 12 | 92% | Extraction fallida | Field absent dans majorité des PDFs (seulement "Patrimonio Serie" présent) - violation d'invariant ETL |
| **Inversión Mínima** | 10 | 77% | Inconsistance logique | Confusion avec "Patrimonio Serie" - valeurs identiques capturées (overlap de regex) |
| **Tolerancia al Riesgo** | 5 | 38% | Extraction fallida | PDFs avec format tabulaire/multi-colonnes cassent regex linéaire |
| **Tiempo de Rescate** | 3 | 23% | Extraction fallida | Absence de fonction dédiée, recherche ad-hoc fragile |
| **TAC** | 2 | 15% | Extraction fallida | Format inconsistant dans PDFs minoritaires |
| **Horizonte Inversión** | 1 | 8% | Extraction fallida | Cas edge non géré |

### 0.2 Patterns d'erreur OCR identifiés

**Erreur Type A - Capture textuelle ambiguë** (ADMINISTRADOR)
```
❌ Texte extrait : "por cualquier entidad bancaria. Banchile Administradora General de Fondos"
✅ Attendu       : "BANCHILE ADMINISTRADORA GENERAL DE FONDOS S.A."
📍 Cause        : Regex r'por\s+([A-ZÁÉÍÓÚÑ]...)' capture contexte précédent
```

**Erreur Type B - Field inexistant assumé présent** (PATRIMONIO FONDO)
```
❌ Résultat : NaN (12/13 fondos)
📄 PDF 10198: Contient "Patrimonio Serie: 384062533" SANS "Patrimonio Fondo"
📍 Cause    : Code assume présence systématique du field - pas de fallback
```

**Erreur Type C - Overlap de regex** (INVERSIÓN MÍNIMA)
```
❌ Fondo 8088 : Inversión mínima = $88,693,885 (identique à Patrimonio Serie)
📍 Cause     : Deux regex cherchent pattern '$XXX,XXX,XXX' sans différenciation contextuelle
```

**Erreur Type D - Layout tabulaire non géré** (TOLERANCIA AL RIESGO)
```
❌ PDF 10198 : Tolerancia presente ("Bajo") mais extraction = NaN
📍 Cause     : Valeur dans tableau/encadré - regex linéaire ne capture pas
```

### 0.3 Structure OCR réelle analysée

Les PDFs présentent **3 layouts distincts** :
1. **Linéaire** (30%) : Texte séquentiel `Label: Valeur\n`
2. **Tabulaire** (50%) : Colonnes séparées, valeurs alignées verticalement
3. **Hybride** (20%) : Sections linéaires + tableaux de métriques

**Implication critique** : La stratégie d'extraction DOIT être layout-aware.

---

## 🎯 PHASE 1 : NORMALISATION OCR & NETTOYAGE

### 1.1 Prétraitement du texte OCR brut

**Objectif** : Produire un texte normalisé, désambiguïsé, prêt pour extraction.

#### Tâches concrètes :

**1.1.1 Détection et correction noise OCR**
- Remplacer artefacts communs : `|` → `I`, `0` → `O` dans contexte alphabétique
- Normaliser espaces multiples → espace unique
- Éliminer caractères de contrôle invisibles

**1.1.2 Normalisation typographique**
- Unifier séparateurs de milliers : `1.234.567` et `1,234,567` → format canonique
- Normaliser symboles monétaires : `$`, `CLP`, `UF` → format standard
- Standardiser pourcentages : `2.5 %`, `2,5%` → `2.5%`

**1.1.3 Logging détaillé**
```python
logger.debug(f"[OCR NORMALIZATION] Avant: {len(raw_text)} chars, {noise_count} artefacts")
logger.debug(f"[OCR NORMALIZATION] Après: {len(clean_text)} chars, {corrections_made} corrections")
```

#### Implémentation :
- Créer fonction `normalize_ocr_text(raw_text: str) -> str` dans [fondos_mutuos.py](sprint1/fondos_mutuos.py)
- Intégrer dans pipeline principal avant extraction de champs

#### Impact sur erreurs :
Réduit ambiguïté pour 15-20% des extractions (indirectement améliore tous les champs).

---

### 1.2 Segmentation documentaire intelligente

**Objectif** : Diviser le PDF en sections sémantiques pour extraction ciblée.

#### Tâches concrètes :

**1.2.1 Détection de sections**
- Identifier headers : `CARACTERÍSTICAS`, `PERFIL DEL INVERSIONISTA`, `COMISIONES`, `RENTABILIDAD`
- Délimiter blocs textuels par proximité sémantique

**1.2.2 Extraction table-aware**
- Utiliser `pdfplumber.page.extract_tables()` pour détecter structures tabulaires
- Parser colonnes et lignes séparément
- Reconstruire mapping `label → valeur` depuis structure de table

**1.2.3 Création de contextes d'extraction**
```python
sections = {
    'caracteristicas': extract_section(text, start='CARACTERÍSTICAS', end='COMISIONES'),
    'perfil_inversor': extract_section(text, start='PERFIL', end='RENTABILIDAD'),
    'tablas_metricas': extract_tables(pdf_page)
}
```

#### Implémentation :
- Créer fonction `segment_pdf_content(pdf_path: str) -> Dict[str, str]`
- Modifier `_extract_extended_data_from_pdf` pour utiliser sections
- Extraire tables avec `pdfplumber` et les passer aux extracteurs

#### Impact sur erreurs :
Élimine **100% des erreurs Type D** (5 erreurs TOLERANCIA AL RIESGO).

---

## 🧩 PHASE 2 : EXTRACTION CONTEXTUELLE PAR CHAMP

### 2.1 ADMINISTRADOR - Refonte complète

**Problème actuel** : Regex ambigü capturant contexte non-pertinent (12 erreurs).

#### Tâches concrètes :

**2.1.1 Patterns strictement contextualisés**
```python
def extract_administradora_v2(full_text: str, sections: Dict) -> Optional[str]:
    """
    Extraction multi-étapes avec validation stricte.
    """
    # ÉTAPE 1: Recherche dans section dédiée (priorité haute)
    if 'caracteristicas' in sections:
        text = sections['caracteristicas']
    else:
        text = full_text

    # ÉTAPE 2: Patterns strictement contextualisés (ordre de spécificité)
    patterns = [
        # Pattern 1: Ligne dédiée avec label exact
        r'Administradora\s*:\s*([A-ZÁÉÍÓÚÑ][A-Za-záéíóúñ\s\.]+(?:S\.A\.|SA|AGF))',

        # Pattern 2: Nom complet avec mots-clés obligatoires
        r'([A-ZÁÉÍÓÚÑ][A-Z\s]+ADMINISTRADORA GENERAL DE FONDOS S\.A\.)',

        # Pattern 3: Format CMF standardisé
        r'Sociedad Administradora\s*:\s*([A-ZÁÉÍÓÚÑ][^\n]+S\.A\.)'
    ]

    for i, pattern in enumerate(patterns):
        match = re.search(pattern, text, re.IGNORECASE | re.MULTILINE)
        if match:
            candidate = match.group(1).strip()

            # VALIDATION 1: Longueur raisonnable
            if len(candidate) < 10 or len(candidate) > 100:
                logger.debug(f"[ADMIN] Pattern {i+1} rejetté (longueur: {len(candidate)})")
                continue

            # VALIDATION 2: Mots interdits (capture de contexte)
            forbidden_phrases = ['por cualquier', 'entidad bancaria', 'Comentario', 'Manager']
            if any(phrase in candidate for phrase in forbidden_phrases):
                logger.debug(f"[ADMIN] Pattern {i+1} rejetté (phrase interdite): {candidate[:50]}")
                continue

            # VALIDATION 3: Mots-clés obligatoires
            required_keywords = ['ADMINISTRADORA', 'FONDOS', 'AGF']
            if not any(kw in candidate.upper() for kw in required_keywords):
                logger.debug(f"[ADMIN] Pattern {i+1} rejetté (keywords manquants)")
                continue

            # VALIDATION 4: Format S.A. ou SA présent
            if not re.search(r'S\.A\.|SA$', candidate):
                logger.debug(f"[ADMIN] Pattern {i+1} rejetté (format juridique absent)")
                continue

            logger.info(f"[ADMIN] ✅ Extrait via pattern {i+1}: {candidate}")
            return candidate.upper()  # Normaliser en majuscules

    logger.warning(f"[ADMIN] ⚠️ Extraction FALLIDA - Aucun pattern valide")
    return None
```

**2.1.2 Règles de validation strictes**
- ✅ Longueur : 10-100 caractères
- ✅ Présence de : `ADMINISTRADORA` OU `AGF` OU `FONDOS`
- ✅ Format juridique : `S.A.` ou `SA`
- ❌ Rejet si contient : `por cualquier`, `entidad bancaria`, `Comentario Manager`

#### Implémentation :
- Remplacer fonction `_extract_administradora` (lignes 1898-1939) dans [fondos_mutuos.py:1898-1939](sprint1/fondos_mutuos.py#L1898-L1939)
- Ajouter validations strictes avant assignation
- Logger chaque rejection avec raison

#### Impact :
Élimine **12 erreurs ADMINISTRADOR**.

---

### 2.2 PATRIMONIO FONDO - Gestion d'absence du field

**Problème actuel** : Code assume présence du field - 12 extractions NaN.

**Analyse de réalité** : Majorité des PDFs **ne contiennent PAS** "Patrimonio Fondo", seulement "Patrimonio Serie".

#### Tâches concrètes :

**2.2.1 Détection explicite d'absence**
```python
def extract_patrimonio_fondo_v2(full_text: str, patrimonio_serie: Optional[float]) -> Optional[Dict]:
    """
    Extraction avec détection explicite d'absence.
    """
    # ÉTAPE 1: Tentative d'extraction directe
    patterns = [
        r'Patrimonio\s+(?:del\s+)?Fondo\s*:\s*([A-Z]{3})?\s*\$?\s*([\d.,]+)',
        r'Patrimonio\s+Total\s*:\s*([A-Z]{3})?\s*\$?\s*([\d.,]+)'
    ]

    for pattern in patterns:
        match = re.search(pattern, full_text, re.IGNORECASE)
        if match:
            moneda = match.group(1) or 'CLP'
            monto_str = match.group(2).replace('.', '').replace(',', '')
            monto = float(monto_str)

            # VALIDATION 1: Cohérence avec Patrimonio Serie
            if patrimonio_serie and monto < patrimonio_serie:
                logger.warning(f"[PATRI FONDO] ⚠️ Incohérence: Fondo ({monto:,.0f}) < Serie ({patrimonio_serie:,.0f})")
                continue

            logger.info(f"[PATRI FONDO] ✅ Extrait: {moneda} {monto:,.0f}")
            return {'patrimonio': monto, 'moneda': moneda, 'source': 'direct'}

    # ÉTAPE 2: Field absent - Dérivation depuis Patrimonio Serie (si disponible)
    if patrimonio_serie:
        logger.info(f"[PATRI FONDO] 🔄 Field absent dans PDF - Utilisation Patrimonio Serie comme proxy")
        return {
            'patrimonio': patrimonio_serie,
            'moneda': 'CLP',
            'source': 'derived_from_serie',
            'note': 'Campo ausente en PDF - valor derivado de Patrimonio Serie'
        }

    # ÉTAPE 3: Vraiment absent
    logger.warning(f"[PATRI FONDO] ❌ Field ABSENT dans PDF et aucun proxy disponible")
    return None
```

**2.2.2 Règles de gestion**
- Si "Patrimonio Fondo" explicite → valider cohérence avec Serie (Fondo ≥ Serie)
- Si absent mais "Patrimonio Serie" disponible → utiliser comme proxy avec flag `derived`
- Logging explicite de la stratégie utilisée

#### Implémentation :
- Modifier fonction `_extract_patrimonio_fondo` (lignes 1341-1377) dans [fondos_mutuos.py:1341-1377](sprint1/fondos_mutuos.py#L1341-L1377)
- Passer `patrimonio_serie` comme paramètre
- Ajouter logique de fallback avec flagging

#### Impact :
Réduit erreurs PATRIMONIO FONDO de 12 → 0 (avec flagging explicite des valeurs dérivées).

---

### 2.3 INVERSIÓN MÍNIMA - Désambiguïsation stricte

**Problème actuel** : Confusion avec Patrimonio Serie (10 erreurs, dont inconsistances logiques critiques).

#### Tâches concrètes :

**2.3.1 Extraction contextuelle avec blacklist**
```python
def extract_inversion_minima_v2(full_text: str, patrimonio_serie: Optional[float], sections: Dict) -> Optional[Dict]:
    """
    Extraction avec protection contre overlap Patrimonio Serie.
    """
    # ÉTAPE 1: Recherche textuelle "No tiene" / "No contempla"
    no_minimo_patterns = [
        r'(?:Inversión|Monto)\s+(?:Mínima?|mínimo)\s*:\s*(No\s+(?:tiene|contempla|aplica))',
        r'Sin\s+(?:inversión|monto)\s+mínima?'
    ]

    for pattern in no_minimo_patterns:
        if re.search(pattern, full_text, re.IGNORECASE):
            logger.info(f"[INV MIN] ✅ Detectado: Sin inversión mínima")
            return {'monto_minimo': 'No tiene', 'valor': 0}

    # ÉTAPE 2: Extraction numérique avec contexto preciso
    context_section = sections.get('caracteristicas', full_text)

    # Buscar SOLO en contexto "Inversión Mínima" (ventana de 100 chars)
    match_context = re.search(
        r'(?:Inversión|Monto)\s+(?:Mínima?|mínimo)\s*[:\s]+(.{1,100})',
        context_section,
        re.IGNORECASE
    )

    if not match_context:
        logger.warning(f"[INV MIN] ⚠️ Label 'Inversión Mínima' no encontrado")
        return None

    contexto_local = match_context.group(1)

    # ÉTAPE 3: Patterns monétaires SOLO en contexte local
    monetary_patterns = [
        (r'(UF)\s+([\d.,]+)', 'UF'),
        (r'(CLP|USD)\s+\$?\s*([\d.,]+)', 'EXPLICIT'),
        (r'\$\s*([\d.,]+)', 'CLP')
    ]

    for pattern, tipo in monetary_patterns:
        match = re.search(pattern, contexto_local)
        if match:
            if tipo == 'UF':
                moneda, valor_str = match.groups()
            elif tipo == 'EXPLICIT':
                moneda, valor_str = match.groups()
            else:
                moneda = 'CLP'
                valor_str = match.group(1)

            valor = float(valor_str.replace('.', '').replace(',', ''))

            # VALIDATION CRITIQUE 1: No confundir con Patrimonio Serie
            if patrimonio_serie and abs(valor - patrimonio_serie) < 1000:
                logger.warning(f"[INV MIN] 🚫 RECHAZADO - Idéntico a Patrimonio Serie ({valor:,.0f})")
                continue

            # VALIDATION 2: Rango lógico (1 UF - 10M CLP típico)
            if tipo == 'UF' and (valor < 0.1 or valor > 10000):
                logger.debug(f"[INV MIN] ⏭️ Valor UF fuera de rango: {valor}")
                continue

            if tipo != 'UF' and (valor < 1000 or valor > 100_000_000):
                logger.debug(f"[INV MIN] ⏭️ Valor CLP fuera de rango: {valor:,.0f}")
                continue

            # VALIDATION 3: Coherencia lógica con Patrimonio
            if patrimonio_serie and valor > patrimonio_serie * 0.5:
                logger.error(f"[INV MIN] ❌ INCONSISTENCIA - Inv.Min ({valor:,.0f}) > 50% Patrimonio ({patrimonio_serie:,.0f})")
                # Blocker - no asignar
                return None

            logger.info(f"[INV MIN] ✅ Extrait: {moneda} {valor:,.2f}")
            return {'monto_minimo': f"{moneda} {valor:,.2f}", 'moneda': moneda, 'valor': valor}

    logger.warning(f"[INV MIN] ⚠️ No se pudo extraer monto")
    return None
```

**2.3.2 Règles strictes**
- ✅ Chercher **uniquement** dans fenêtre de 100 chars après label "Inversión Mínima"
- ✅ Rejeter si valeur identique à Patrimonio Serie (±1000 CLP tolérance)
- ✅ Rejeter si Inv.Min > 50% Patrimonio Serie (impossible logiquement)
- ✅ Validation de plage : 1-10M CLP ou 0.1-10000 UF

#### Implémentation :
- Refactoriser fonction `_extract_inversion_minima` (lignes 1275-1339) dans [fondos_mutuos.py:1275-1339](sprint1/fondos_mutuos.py#L1275-L1339)
- Passer `patrimonio_serie` et `sections` comme paramètres
- Ajouter validations pre-assignation (blocker si inconsistance)

#### Impact :
Élimine **10 erreurs INVERSIÓN MÍNIMA** + **3 inconsistances logiques**.

---

### 2.4 TOLERANCIA AL RIESGO - Extraction table-aware

**Problème actuel** : PDFs tabulaires cassent regex linéaire (5 erreurs).

#### Tâches concrètes :

**2.4.1 Multi-stratégie d'extraction**
```python
def extract_tolerancia_riesgo_v2(full_text: str, sections: Dict, tables: List) -> Optional[str]:
    """
    Extraction hybrid: texte linéaire + tableaux.
    """
    valores_validos = ['BAJO', 'MEDIA', 'ALTO', 'MODERADO', 'CONSERVADOR', 'AGRESIVO',
                       'R1', 'R2', 'R3', 'R4', 'R5', 'R6', 'R7']

    # STRATÉGIE 1: Extraction depuis section PERFIL (texte linéaire)
    perfil_section = sections.get('perfil_inversor', full_text)

    patterns_lineales = [
        r'Tolerancia\s+al\s+Riesgo\s*:\s*(\w+)',
        r'Perfil\s+de\s+Riesgo\s*:\s*(\w+)',
        r'Nivel\s+de\s+Riesgo\s*:\s*(R[1-7]|\w+)'
    ]

    for pattern in patterns_lineales:
        match = re.search(pattern, perfil_section, re.IGNORECASE)
        if match:
            valor = match.group(1).upper()
            if valor in valores_validos:
                logger.info(f"[TOLER RIESGO] ✅ Extrait (linéaire): {valor}")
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
                        logger.info(f"[TOLER RIESGO] ✅ Extrait (tabla): {valor}")
                        return valor

    # STRATÉGIE 3: Búsqueda fuzzy de valores válidos en todo el texto
    # (solo si estrategias anteriores fallan)
    for valor in valores_validos:
        # Buscar valor con contexto "riesgo" cercano (ventana 50 chars)
        pattern = rf'(?:tolerancia|perfil|nivel)[\s\S]{{0,50}}\b{valor}\b'
        if re.search(pattern, full_text, re.IGNORECASE):
            logger.info(f"[TOLER RIESGO] ✅ Extrait (fuzzy): {valor}")
            return valor

    logger.warning(f"[TOLER RIESGO] ⚠️ NO encontrado")
    return None
```

**2.4.2 Priorités d'extraction**
- Prioridad 1: Texto linéaire section PERFIL
- Prioridad 2: Tableaux structurés (label-valor parsing)
- Prioridad 3: Fuzzy search avec validation de proximité contextuelle
- Whitelist stricte de valeurs valides

#### Implémentation :
- Modifier fonction pour extraire tolerancia (lignes 2148-2206) dans [fondos_mutuos.py:2148-2206](sprint1/fondos_mutuos.py#L2148-L2206)
- Passer `sections` et `tables` comme paramètres
- Implémenter les 3 stratégies en cascade

#### Impact :
Élimine **5 erreurs TOLERANCIA AL RIESGO**.

---

### 2.5 TIEMPO DE RESCATE - Fonction dédiée

**Problème actuel** : Pas de fonction dédiée, recherche ad-hoc (3 erreurs).

#### Tâches concrètes :

**2.5.1 Création fonction spécialisée**
```python
def extract_tiempo_rescate_v2(full_text: str) -> Optional[str]:
    """
    Extraction avec normalisation de formats variés.
    """
    patterns = [
        # Pattern 1: "X días" explicit
        r'(?:Plazo|Tiempo)\s+(?:de\s+)?Rescate[s]?\s*:\s*(\d+)\s+días?',

        # Pattern 2: "Dentro de un plazo no mayor a X días"
        r'plazo\s+no\s+mayor\s+a\s+(\d+)\s+días?\s+corridos',

        # Pattern 3: "T+X días"
        r'T\+(\d+)\s+días?',

        # Pattern 4: "X días hábiles/corridos"
        r'(\d+)\s+días?\s+(hábiles|corridos|calendario)'
    ]

    for i, pattern in enumerate(patterns):
        match = re.search(pattern, full_text, re.IGNORECASE)
        if match:
            dias = match.group(1)
            tipo_dias = match.group(2) if len(match.groups()) > 1 else 'corridos'

            resultado = f"{dias} días {tipo_dias}"
            logger.info(f"[TIEMPO RESCATE] ✅ Extrait via pattern {i+1}: {resultado}")
            return resultado

    # Búsqueda de valores estándar comunes (4, 10 días)
    if re.search(r'rescate\s+inmediato', full_text, re.IGNORECASE):
        logger.info(f"[TIEMPO RESCATE] ✅ Detectado: Inmediato")
        return "0 días (inmediato)"

    logger.warning(f"[TIEMPO RESCATE] ⚠️ NO encontrado")
    return None
```

#### Implémentation :
- Créer nouvelle fonction dédiée dans [fondos_mutuos.py](sprint1/fondos_mutuos.py)
- Intégrer dans pipeline d'extraction principal
- Appeler fonction pour tous les PDFs

#### Impact :
Élimine **3 erreurs TIEMPO DE RESCATE**.

---

### 2.6 TAC - Patterns de fallback robustes

**Problème actuel** : 2 extractions fallidas (15% taux échec).

#### Tâches concrètes :

**2.6.1 Patterns additionnels**
- Ajouter patterns alternatifs pour formats non-standards
- Recherche dans sections dédiées `COMISIONES`
- Fallback sur extraction depuis tableaux

#### Implémentation :
- Identifier patterns manquants dans PDFs 10584 et autres
- Ajouter patterns à fonction existante
- Tester sur PDFs problématiques

#### Impact :
Élimine **2 erreurs TAC**.

---

### 2.7 HORIZONTE INVERSIÓN - Gestion cas edge

**Problème actuel** : 1 extraction fallida (8% taux échec).

#### Tâches concrètes :

**2.7.1 Normalisation fuzzy**
- Ajouter mapping de variantes : `Corto Plazo` / `Corto` / `CP` → `Corto Plazo`
- Recherche case-insensitive
- Validation contre whitelist

#### Implémentation :
- Modifier fonction d'extraction horizonte
- Ajouter normalisation post-extraction
- Tester cas edge identifié

#### Impact :
Élimine **1 erreur HORIZONTE INVERSIÓN**.

---

## ✅ PHASE 3 : VALIDATION & SCORING DE CONFIANCE

### 3.1 Système de validation multi-niveau

**Objectif** : Chaque field extrait passe par validation avant assignation.

#### Tâches concrètes :

**3.1.1 Classe ValidationResult**
```python
class ValidationResult:
    def __init__(self, is_valid: bool, confidence: float, errors: List[str]):
        self.is_valid = is_valid
        self.confidence = confidence  # 0.0 - 1.0
        self.errors = errors
```

**3.1.2 Validateurs par campo**

**ADMINISTRADORA**
```python
def validate_administradora(value: str, context: Dict) -> ValidationResult:
    """Validación ADMINISTRADOR."""
    errors = []
    confidence = 1.0

    # V1: Formato S.A. presente
    if not re.search(r'S\.A\.|SA$', value):
        errors.append("Falta formato jurídico S.A.")
        confidence -= 0.3

    # V2: Keywords obligatorios
    required = ['ADMINISTRADORA', 'FONDOS', 'AGF']
    if not any(kw in value.upper() for kw in required):
        errors.append("Falta keywords obligatorios")
        confidence -= 0.4

    # V3: Frases prohibidas
    forbidden = ['por cualquier', 'Comentario', 'Manager']
    if any(phrase in value for phrase in forbidden):
        errors.append(f"Contiene frase prohibida")
        return ValidationResult(False, 0.0, errors)

    # V4: Longitud razonable
    if len(value) < 10 or len(value) > 100:
        errors.append(f"Longitud anormal: {len(value)} chars")
        confidence -= 0.2

    is_valid = confidence >= 0.6
    return ValidationResult(is_valid, max(confidence, 0.0), errors)
```

**INVERSIÓN MÍNIMA**
```python
def validate_inversion_minima(value: Dict, context: Dict) -> ValidationResult:
    """Validación INVERSIÓN MÍNIMA."""
    errors = []
    confidence = 1.0

    if value.get('monto_minimo') == 'No tiene':
        return ValidationResult(True, 1.0, [])

    monto = value.get('valor', 0)
    patrimonio_serie = context.get('patrimonio_serie', {}).get('patrimonio')

    # V1: Coherencia lógica con Patrimonio Serie
    if patrimonio_serie:
        if abs(monto - patrimonio_serie) < 1000:
            errors.append(f"Idéntico a Patrimonio Serie")
            return ValidationResult(False, 0.0, errors)

        if monto > patrimonio_serie * 0.5:
            errors.append(f"Inv.Min > 50% Patrimonio")
            return ValidationResult(False, 0.0, errors)

    # V2: Rango típico
    if value.get('moneda') == 'UF':
        if not (0.1 <= monto <= 10000):
            errors.append(f"Monto UF fuera de rango: {monto}")
            confidence -= 0.3
    else:
        if not (1000 <= monto <= 100_000_000):
            errors.append(f"Monto CLP fuera de rango: {monto:,.0f}")
            confidence -= 0.3

    is_valid = confidence >= 0.7
    return ValidationResult(is_valid, confidence, errors)
```

**PATRIMONIO FONDO**
```python
def validate_patrimonio_fondo(value: Dict, context: Dict) -> ValidationResult:
    """Validación PATRIMONIO FONDO."""
    errors = []
    confidence = 1.0

    patrimonio_serie = context.get('patrimonio_serie', {}).get('patrimonio')
    monto = value.get('patrimonio')

    # V1: Si derivado, bajar confidence
    if value.get('source') == 'derived_from_serie':
        confidence = 0.7
        errors.append("Valor derivado (campo ausente en PDF)")

    # V2: Coherencia Fondo >= Serie
    if patrimonio_serie and monto < patrimonio_serie:
        errors.append(f"Patrimonio Fondo < Serie")
        return ValidationResult(False, 0.0, errors)

    is_valid = confidence >= 0.5
    return ValidationResult(is_valid, confidence, errors)
```

#### Implémentation :
- Créer validateurs inline dans les fonctions d'extraction
- Valider immédiatement après extraction
- Bloquer assignation si validation échoue

---

### 3.2 Scoring de confiance global

**Objectif** : Score de qualité 0-100% par extraction.

#### Tâches concrètes :

**3.2.1 Fonction de scoring**
```python
def compute_extraction_quality_score(extracted_data: Dict, validations: Dict[str, ValidationResult]) -> float:
    """
    Score basé sur completitud, confidence, coherencia.
    """
    campos_obligatorios = [
        'administradora', 'tolerancia_riesgo', 'horizonte_inversion',
        'tac', 'patrimonio_serie'
    ]

    # Métrica 1: Completitud
    campos_extraidos = sum(1 for c in campos_obligatorios if extracted_data.get(c) is not None)
    completitud_score = campos_extraidos / len(campos_obligatorios)

    # Métrica 2: Confidence promedio
    confidences = [v.confidence for v in validations.values() if v.is_valid]
    confidence_avg = sum(confidences) / len(confidences) if confidences else 0.0

    # Métrica 3: Coherencia
    coherencia_score = 1.0 if all(v.is_valid for v in validations.values()) else 0.5

    # Score ponderado
    final_score = (
        completitud_score * 0.4 +
        confidence_avg * 0.4 +
        coherencia_score * 0.2
    ) * 100

    return final_score
```

**3.2.2 Seuils de qualité**
- Score < 50% → **QUARANTINE** (flag pour review)
- Score 50-75% → **WARNING** (loggé)
- Score > 75% → **PASS**

#### Implémentation :
- Ajouter fonction de scoring après validations
- Logger score pour chaque fondo (pas de fichier séparé)

---

## 🔧 PHASE 4 : POST-PROCESSING & CORRECTIONS

### 4.1 Corrections déterministes

**Objectif** : Normaliser valeurs extraites.

#### Tâches concrètes :

**4.1.1 Post-processing ADMINISTRADORA**
```python
def post_process_administradora(value: str) -> str:
    """Corrections deterministicas."""
    if not value:
        return value

    # Eliminar prefijos de contexto
    prefixes_to_remove = [
        r'^por cualquier entidad bancaria\.?\s*',
        r'^Comentario Manager\s+',
        r'^Sociedad Administradora:\s*'
    ]

    for prefix in prefixes_to_remove:
        value = re.sub(prefix, '', value, flags=re.IGNORECASE).strip()

    # Normalizar formato S.A.
    value = re.sub(r'\bSA\b', 'S.A.', value)
    value = re.sub(r'S\.A\.\.', 'S.A.', value)

    # Capitalización
    value = value.upper()

    return value
```

**4.1.2 Post-processing TOLERANCIA RIESGO**
```python
def post_process_tolerancia_riesgo(value: str) -> str:
    """Normalización de valores."""
    mapping = {
        'BAJA': 'BAJO',
        'MEDIA': 'MEDIO',
        'ALTA': 'ALTO',
        'MODERADA': 'MODERADO',
        'CONSERVADORA': 'CONSERVADOR',
        'AGRESIVA': 'AGRESIVO'
    }

    return mapping.get(value.upper(), value.upper()) if value else value
```

#### Implémentation :
- Créer fonctions de post-processing inline
- Aplicar después de extraction y validation
- Logger transformaciones aplicadas

---

### 4.2 Logging exhaustivo de fallos

**Objectif** : Traçabilité complète de chaque fallo.

#### Tâches concrètes :

**4.2.1 Logger détaillé**
```python
def log_extraction_failure(field_name: str, pdf_path: str, attempted_patterns: List[str], full_text_snippet: str):
    """
    Logger détaillé de fallo.
    """
    logger.error(f"[EXTRACTION FAILURE] Campo: {field_name}")
    logger.error(f"[EXTRACTION FAILURE] PDF: {pdf_path}")
    logger.error(f"[EXTRACTION FAILURE] Patterns intentados: {len(attempted_patterns)}")

    for i, pattern in enumerate(attempted_patterns):
        logger.debug(f"[EXTRACTION FAILURE]   Pattern {i+1}: {pattern}")

    logger.debug(f"[EXTRACTION FAILURE] Snippet texto (500 chars):")
    logger.debug(full_text_snippet[:500])
```

#### Implémentation :
- Integrar logging en chaque fonction d'extraction
- Logger cuando ningún pattern hace match
- Incluir snippet de texto pour debugging

---

## 📊 PHASE 5 : MESURE DE PROGRESSION

### 5.1 Nettoyage et relance

**Objectif** : Mesurer amélioration sur données fraîches.

#### Tâches concrètes :

**5.1.1 Suppression des données**
```bash
# Supprimer tous les PDFs et Excels
rm -rf data/pdfs/*.pdf
rm -rf data/output/*.xlsx
```

**5.1.2 Relance complète**
- Exécuter pipeline depuis début
- Télécharger PDFs
- Extraire toutes les données
- Générer Excels

#### Implémentation :
- Script de nettoyage avant relance
- Exécution complète du pipeline
- Pas de sauvegarde intermédiaire

---

### 5.2 Calcul de progression

**Objectif** : Comparer baseline vs résultats actuels.

#### Tâches concrètes :

**5.2.1 Métriques de base**
```python
def calculate_progression():
    """
    Compare baseline (48 erreurs) vs résultats actuels.
    """
    baseline_errors = 48

    # Compter erreurs dans Excels générés
    current_errors = count_errors_in_generated_excels()

    # Calculer progression
    improvement = baseline_errors - current_errors
    percentage = (improvement / baseline_errors) * 100

    logger.info(f"[PROGRESSION] Baseline: {baseline_errors} erreurs")
    logger.info(f"[PROGRESSION] Actuelles: {current_errors} erreurs")
    logger.info(f"[PROGRESSION] Amélioration: {improvement} erreurs corrigées ({percentage:.1f}%)")
```

#### Implémentation :
- Fonction simple de comptage d'erreurs
- Comparaison avant/après
- Logger résultat uniquement (pas de fichier)

---

## 📈 MÉTRIQUES DE SUCCÈS

### Objectifs quantitatifs

| Métrique | État Actuel | Objectif Post-Implémentation |
|----------|-------------|------------------------------|
| **Fondos sans erreurs** | 0/13 (0%) | ≥11/13 (85%) |
| **Erreurs ADMINISTRADOR** | 12 | 0 |
| **Erreurs PATRIMONIO FONDO** | 12 | ≤2 (campo ausente legítimo) |
| **Erreurs INVERSIÓN MÍNIMA** | 10 | 0 |
| **Erreurs TOLERANCIA RIESGO** | 5 | 0 |
| **Inconsistencias lógicas** | 3 | 0 |
| **Quality Score promedio** | ~35% | ≥80% |

---

## 🗂️ ANNEXES

### A. Mapping erreurs → Solutions

| ID Error | Champ | Fondo | Solution Phase |
|----------|-------|-------|----------------|
| E01-E12 | Administrador | Varios | Phase 2.1 |
| E13-E24 | Patrimonio Fondo | Varios | Phase 2.2 |
| E25-E34 | Inversión Mínima | Varios | Phase 2.3 |
| E35-E39 | Tolerancia Riesgo | Varios | Phase 2.4 |
| E40-E42 | Tiempo Rescate | Varios | Phase 2.5 |
| E43-E44 | TAC | 10584, otros | Phase 2.6 |
| E45 | Horizonte Inversión | Edge case | Phase 2.7 |
| E46-E48 | Inconsistencias lógicas | 8088, 9609 | Phase 2.3 |

### B. Checklist de validation finale

Avant considérer complete :

- [ ] Quality score moyen ≥80% sur 13 PDFs
- [ ] Aucun campo avec taux d'erreur >10%
- [ ] Administrador: 0 erreurs
- [ ] Inversión Mínima: 0 inconsistances logiques
- [ ] Tolerancia Riesgo: ≥11/13 extraídos
- [ ] Métriques de progression calculées

---

## 🚀 ORDRE D'EXÉCUTION RECOMMANDÉ

### Semaine 1 : Fondations
1. Phase 1.1 : Normalisation OCR
2. Phase 1.2 : Segmentation documentaire
3. Tests sur 3 PDFs

### Semaine 2 : Corrections critiques
4. Phase 2.1 : ADMINISTRADOR (12 erreurs)
5. Phase 2.3 : INVERSIÓN MÍNIMA (10 erreurs + 3 inconsistances)
6. Tests sur 13 PDFs - mesure progression

### Semaine 3 : Corrections moyennes
7. Phase 2.2 : PATRIMONIO FONDO (12 erreurs)
8. Phase 2.4 : TOLERANCIA AL RIESGO (5 erreurs)
9. Phase 2.5 : TIEMPO DE RESCATE (3 erreurs)
10. Tests complets

### Semaine 4 : Finalisation
11. Phase 2.6-2.7 : TAC et HORIZONTE (3 erreurs)
12. Phase 3 : Validations
13. Phase 4 : Post-processing
14. Phase 5 : Mesure de progression finale

---

**FIN DU PLAN D'ACTION**

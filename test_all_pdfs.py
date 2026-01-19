#!/usr/bin/env python3
"""
Script para probar extracción de todos los PDFs en caché.
Valida los campos corregidos: Administradora, Tiempo Rescate, Patrimonio.
"""

import sys
import os
sys.path.insert(0, '/Users/lucianoleroi/Desktop/Fran/sprint')

from sprint1.fondos_mutuos import FondosMutuosProcessor
from pathlib import Path
import logging

# Silenciar logs de pdfplumber y otros
logging.getLogger('pdfplumber').setLevel(logging.ERROR)
logging.getLogger('pdfminer').setLevel(logging.ERROR)
logging.basicConfig(level=logging.ERROR, format='%(message)s')

def main():
    pdf_dir = Path('/Users/lucianoleroi/Desktop/Fran/sprint/data/pdfs')
    pdfs = list(pdf_dir.glob('*_UNICA.pdf'))
    
    print(f"\n{'='*60}")
    print(f" VALIDACIÓN MASIVA DE PDFs")
    print(f"{'='*60}")
    print(f" Total PDFs a procesar: {len(pdfs)}")
    print(f"{'='*60}\n")
    
    processor = FondosMutuosProcessor()
    
    # Contadores
    stats = {
        'total': 0,
        'administradora_ok': 0,
        'administradora_fail': [],
        'tiempo_rescate_ok': 0,
        'tiempo_rescate_fail': [],
        'patrimonio_serie_ok': 0,
        'patrimonio_serie_fail': [],
        'moneda_ok': 0,
        'moneda_fail': [],
        'horizonte_ok': 0,
        'horizonte_fail': [],
    }
    
    for i, pdf_path in enumerate(sorted(pdfs)):  # Todos los PDFs
        rut = pdf_path.stem.split('_')[0]
        stats['total'] += 1
        
        try:
            # Extraer datos del PDF usando método correcto
            result = processor._extract_extended_data_from_pdf(str(pdf_path))
            
            # Verificar campos
            admin = result.get('administradora')
            if admin and admin != 'N/A' and len(str(admin)) > 10:
                stats['administradora_ok'] += 1
            else:
                stats['administradora_fail'].append(rut)
            
            tiempo = result.get('tiempo_rescate')
            if tiempo and tiempo != 'N/A':
                stats['tiempo_rescate_ok'] += 1
            else:
                stats['tiempo_rescate_fail'].append(rut)
            
            patrimonio = result.get('patrimonio_serie')
            if patrimonio and patrimonio != 'N/A' and (isinstance(patrimonio, (int, float)) and patrimonio > 0):
                stats['patrimonio_serie_ok'] += 1
            else:
                stats['patrimonio_serie_fail'].append(rut)
            
            moneda = result.get('moneda')
            if moneda and moneda != 'N/A':
                stats['moneda_ok'] += 1
            else:
                stats['moneda_fail'].append(rut)
                
            horizonte = result.get('horizonte_inversion')
            if horizonte and horizonte != 'N/A':
                stats['horizonte_ok'] += 1
            else:
                stats['horizonte_fail'].append(rut)
            
            # Progreso
            if (i + 1) % 25 == 0:
                print(f"  Procesados: {i+1}/{len(pdfs)}")
                
        except Exception as e:
            print(f"  ERROR en {rut}: {str(e)[:60]}")
            stats['administradora_fail'].append(rut)
            stats['tiempo_rescate_fail'].append(rut)
            stats['patrimonio_serie_fail'].append(rut)
            stats['moneda_fail'].append(rut)
            stats['horizonte_fail'].append(rut)
    
    # Mostrar resultados
    total = stats['total']
    print(f"\n{'='*60}")
    print(f" RESULTADOS FINALES")
    print(f"{'='*60}")
    print(f" Total procesados: {total}")
    print(f"{'='*60}")
    
    campos = [
        ('Administradora', 'administradora_ok', 'administradora_fail'),
        ('Tiempo Rescate', 'tiempo_rescate_ok', 'tiempo_rescate_fail'),
        ('Patrimonio Serie', 'patrimonio_serie_ok', 'patrimonio_serie_fail'),
        ('Moneda', 'moneda_ok', 'moneda_fail'),
        ('Horizonte Inversión', 'horizonte_ok', 'horizonte_fail'),
    ]
    
    for nombre, ok_key, fail_key in campos:
        ok = stats[ok_key]
        pct = (ok / total * 100) if total > 0 else 0
        emoji = "✅" if pct >= 80 else "⚠️" if pct >= 50 else "❌"
        print(f" {emoji} {nombre:20}: {ok:3}/{total} ({pct:5.1f}%)")
        if pct < 80 and len(stats[fail_key]) > 0:
            print(f"      Fallos: {', '.join(stats[fail_key][:5])}{'...' if len(stats[fail_key]) > 5 else ''}")
    
    print(f"{'='*60}\n")
    
    # Guardar detalle de fallos
    with open('/Users/lucianoleroi/Desktop/Fran/sprint/validation_results.txt', 'w') as f:
        f.write(f"Total: {total}\n\n")
        for nombre, ok_key, fail_key in campos:
            ok = stats[ok_key]
            pct = (ok / total * 100) if total > 0 else 0
            f.write(f"{nombre}: {ok}/{total} ({pct:.1f}%)\n")
            if stats[fail_key]:
                f.write(f"  Fallos: {', '.join(stats[fail_key])}\n")
            f.write("\n")

if __name__ == '__main__':
    main()

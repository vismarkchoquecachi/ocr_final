# lee los json de respuestas de la ia y guarda sus campos en sql server
# no llama a la ia, solo lee lo que main.py dejo en las carpetas respuestas_ia de cada pdf
# las busca en todas las subcarpetas de la salida, por ejemplo año-mes/año-mes-dia/codigo/pdf/respuestas_ia
# python cargar_sql.py --prueba muestra lo que se insertaria sin insertar nada
# python cargar_sql.py inserta los documentos que todavia no estan en la tabla
# --carpeta ruta busca las respuestas en otra carpeta y sus subcarpetas
import argparse
import json
import sys
from pathlib import Path

import config
from procesamiento import crear_registro, separar_respuesta
from sql import RepositorioSql


def leer_respuesta(ruta):
    # cada json es una llamada a la ia con las paginas de un pdf, puede traer varios documentos de pago
    # devuelve la lista de registros listos para sql server y none, o una lista vacia y el motivo
    # utf-8-sig lee igual los archivos guardados con bom, por ejemplo desde el bloc de notas
    contenido = json.loads(ruta.read_text(encoding="utf-8-sig"))
    estado = contenido.get("estado")

    if estado == "error":
        return [], "la IA no devolvió datos: " + str(contenido.get("error") or "sin detalle")

    datos = contenido.get("respuesta")
    if not isinstance(datos, dict):
        return [], "el archivo no tiene respuesta"

    enviadas = [int(numero) for numero in contenido["paginas"]]
    documentos, _, _ = separar_respuesta(datos, enviadas)

    if len(documentos) == 0:
        return [], "excluida"

    auditoria = {
        "_archivo_hash_sha256": contenido.get("huella_pdf", ""),
        "_modelo": contenido.get("modelo", ""),
    }

    registros = []
    for primera, paginas, campos in documentos:
        # crear_registro limpia y valida cada campo, y marca el documento para revisar si falta algo
        registro = crear_registro(contenido["archivo_origen"], primera, campos, None, auditoria)

        # en la columna JsonCrudo quedan las paginas, la respuesta de la ia y sus metricas
        registro.JsonCrudo["paginas"] = paginas
        registro.JsonCrudo["respuesta"] = datos
        registro.JsonCrudo["metricas"] = contenido.get("metricas")
        registro.JsonCrudo["archivo_respuesta"] = ruta.name
        registros.append(registro)

    return registros, None


def cargar(configuracion, carpeta, prueba):
    if not carpeta.is_dir():
        print(f"ERROR: no existe la carpeta de respuestas {carpeta}", file=sys.stderr)
        return 1

    # solo los json que estan dentro de una carpeta de respuestas, asi no se toman otros json de la salida
    archivos = sorted(r for r in carpeta.rglob("*.json") if r.parent.name == configuracion.carpeta_respuestas)
    print(f"Carpeta de salida: {carpeta}")
    print(f"Archivos encontrados: {len(archivos)}")

    insertadas = 0
    existentes = 0
    excluidas = 0
    sin_datos = 0
    ilegibles = 0
    errores = 0

    repositorio = RepositorioSql(
        configuracion.sql_servidor,
        configuracion.sql_base_datos,
        configuracion.sql_usuario,
        configuracion.sql_clave,
        configuracion.sql_tabla,
    )
    repositorio.conectar()

    try:
        print(f"SQL Server conectado: {configuracion.sql_servidor}/{configuracion.sql_base_datos}\n")

        for ruta in archivos:
            # ruta desde la carpeta de salida, los nombres de archivo se repiten entre carpetas
            nombre = str(ruta.relative_to(carpeta))

            try:
                registros, motivo = leer_respuesta(ruta)
            except (json.JSONDecodeError, KeyError, TypeError, ValueError, OSError) as error:
                ilegibles = ilegibles + 1
                print(f"  {nombre}: no se pudo leer ({error})")
                continue

            if len(registros) == 0:
                if motivo == "excluida":
                    excluidas = excluidas + 1
                else:
                    sin_datos = sin_datos + 1
                    print(f"  {nombre}: no se carga, {motivo}")
                continue

            # un registro por documento de pago, se identifica por su primera pagina
            for registro in registros:
                paginas = ", ".join(str(numero) for numero in registro.JsonCrudo["paginas"])
                detalle = f"{nombre} páginas {paginas}"

                # el documento ya esta en la tabla, no se toca
                if repositorio.existe(registro.ArchivoOrigen, registro.NumPagina, ""):
                    existentes = existentes + 1
                    continue

                estado = "REVISAR" if registro.Revisar else "OK"

                if prueba:
                    insertadas = insertadas + 1
                    print(f"  Se insertaría: {detalle} ({estado})")
                    continue

                try:
                    repositorio.guardar(registro)
                    insertadas = insertadas + 1
                    print(f"  Insertada: {detalle} ({estado})")
                except Exception as error:
                    errores = errores + 1
                    print(f"  No se pudo insertar {detalle}: {error}")

    finally:
        repositorio.cerrar()

    if prueba:
        print(f"\nSe insertarían: {insertadas}")
    else:
        print(f"\nInsertadas: {insertadas}")

    print(f"Ya estaban en SQL Server: {existentes}")
    print(f"Respuestas sin documentos de pago (no se cargan): {excluidas}")
    print(f"Sin datos por error de la IA: {sin_datos}")
    print(f"Archivos ilegibles: {ilegibles}")
    print(f"Errores al insertar: {errores}")

    if prueba:
        print("\nModo prueba, no se insertó nada. Ejecute sin --prueba para insertar.")

    if errores > 0 or ilegibles > 0:
        return 1

    return 0


def principal():
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    lector = argparse.ArgumentParser(description="Guarda en SQL Server las respuestas de la IA de la carpeta de salida.")
    lector.add_argument("--carpeta", type=Path, help="carpeta donde se buscan las respuestas, con sus subcarpetas (si no se indica, carpeta_salida de .env)")
    lector.add_argument("--prueba", action="store_true", help="muestra lo que se insertaría sin insertar nada")
    argumentos = lector.parse_args()

    try:
        configuracion = config.cargar()

        if configuracion.sql_servidor == "":
            raise ValueError("Falta sql_servidor en .env.")

        if configuracion.sql_usuario != "" and configuracion.sql_clave == "":
            raise ValueError("Falta sql_clave en .env para el usuario de SQL Server.")

        carpeta = argumentos.carpeta
        if carpeta is None:
            carpeta = configuracion.salida

        carpeta = carpeta.expanduser().resolve()
        return cargar(configuracion, carpeta, argumentos.prueba)

    except Exception as error:
        print(f"\nERROR: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(principal())

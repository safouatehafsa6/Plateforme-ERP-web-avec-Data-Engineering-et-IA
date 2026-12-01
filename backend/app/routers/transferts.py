"""API d'import/export : périmètre limité aux tables métier explicitement autorisées."""
import io, os, subprocess, tempfile
from datetime import date
import json
import logging
from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, UploadFile, File
from fastapi.responses import JSONResponse, Response
from psycopg2 import sql
from app.db import get_pool_entreprise
from app.security.auth_dependency import exiger_role_admin
from app.security.audit import journaliser
from app.services import import_donnees, transferts

router=APIRouter(prefix="/api/transferts",tags=["import-export"])

@router.get("/formats")
def formats(utilisateur:dict=Depends(exiger_role_admin)):
    return {
      "import":["CSV","TXT","XLS","XLSX","ODS","JSON","XML","YAML","SQLite","DBF","ZIP","TAR","GZ"],
      "export":["CSV","XLSX","ODS","JSON","XML","YAML","DBF","SQLite","RTF","ODT","ZIP","TAR","GZ","BAK PostgreSQL"],
      "note":"CDX est un fichier d’index associé à certaines bases DBF, pas un format autonome de données.",
      "non_pris_en_charge":{
        "BAK":"Sauvegarde SQL Server : nécessite un moteur SQL Server pour être restaurée ; non importable ici.",
        "CDX":"Index FoxPro : la table DBF est lue, l’index n’est pas interprété.",
        "SQL":"Scripts SQL : non exécutés (risque d’injection) ; utilisez CSV, XLSX ou JSON.",
        "DOC/DOCX/PDF/ODT/RTF/images":"Documents non tabulaires : utilisez le module IDP (OCR)."
      }
    }

def _liste(valeur):
    return [v.strip() for v in valeur.split(",") if v.strip()] if valeur else None


@router.get("/export/{table}")
def exporter(table:str, request:Request, format:str=Query("csv"), date_debut:date|None=None, date_fin:date|None=None,
             categorie:str|None=None, colonnes:str|None=Query(None, description="Colonnes a exporter, separees par des virgules (defaut : toutes)"),
             recherche:str|None=Query(None, max_length=100, description="Texte a trouver dans n'importe quelle colonne"),
             utilisateur:dict=Depends(exiger_role_admin)):
    fmt=format.lower()
    if fmt not in transferts.FORMATS_EXPORT:
        raise HTTPException(422,"Format non disponible dans cette route. Les sauvegardes complètes (BAK) sont gérées par le module de sauvegarde.")
    if date_debut and date_fin and date_debut>date_fin: raise HTTPException(422,"La date de début doit précéder la date de fin.")
    pool=get_pool_entreprise(utilisateur["nomBase"]); conn=pool.getconn()
    try:
        with conn.cursor() as cur:
            cols,rows=transferts.lire_lignes(cur,table,date_debut,date_fin,categorie,_liste(colonnes),recherche)
        payload,mime=transferts.encoder(cols,rows,fmt,table)
    except ValueError as e: raise HTTPException(422,str(e))
    finally: pool.putconn(conn)
    _tracer_export(request,utilisateur,table,fmt,len(rows))
    return Response(payload,media_type=mime,headers={"Content-Disposition":f'attachment; filename="{table}_export.{fmt}"',"Cache-Control":"no-store",
                    "X-Checksum-SHA256":transferts.sha256_hex(payload),"X-Lignes-Exportees":str(len(rows))})


def _tracer_export(request,utilisateur,table,fmt,nb):
    try:
        journaliser("export_donnees",gravite="info",succes=True,type_compte="interne",utilisateur_id=utilisateur.get("id"),
                    email=utilisateur.get("email"),entreprise_id=utilisateur.get("entrepriseId"),request=request,
                    details={"table":table,"format":fmt,"nb":nb})
    except Exception:
        pass  # la trace ne doit jamais empecher un export legitime


@router.get("/export-lot")
def exporter_lot(request:Request, tables:str=Query(...,description="Tables separees par des virgules"), format:str=Query("csv"),
                 date_debut:date|None=None, date_fin:date|None=None, utilisateur:dict=Depends(exiger_role_admin)):
    """Sauvegarde selective : une archive ZIP avec un fichier par table et un manifeste d'integrite (SHA-256)."""
    liste=_liste(tables) or []
    pool=get_pool_entreprise(utilisateur["nomBase"]); conn=pool.getconn()
    try:
        with conn.cursor() as cur:
            payload,resume=transferts.exporter_lot(cur,liste,format,date_debut=date_debut,date_fin=date_fin)
    except ValueError as e: raise HTTPException(422,str(e))
    finally: pool.putconn(conn)
    _tracer_export(request,utilisateur,",".join(t for t,_ in resume),"lot_"+format.lower(),sum(n for _,n in resume))
    return Response(payload,media_type="application/zip",headers={"Content-Disposition":'attachment; filename="export_lot.zip"',"Cache-Control":"no-store",
                    "X-Checksum-SHA256":transferts.sha256_hex(payload),"X-Lignes-Exportees":str(sum(n for _,n in resume))})


@router.post("/verifier-integrite")
async def verifier_integrite(fichier:UploadFile=File(...), utilisateur:dict=Depends(exiger_role_admin)):
    """Controle une archive exportee : chaque fichier doit correspondre a la somme SHA-256 de son manifeste."""
    contenu=await fichier.read(transferts.EXPORT_LIMITE_VERIFICATION+1)
    if len(contenu)>transferts.EXPORT_LIMITE_VERIFICATION: raise HTTPException(413,"Archive limitee a 100 Mo.")
    try: return transferts.verifier_integrite(contenu)
    except ValueError as e: raise HTTPException(422,str(e))

@router.post("/import/{table}")
async def importer(table:str, fichier:UploadFile=File(...), format:str|None=None,
                   utilisateur:dict=Depends(exiger_role_admin)):
    fmt=(format or (fichier.filename.rsplit(".",1)[-1] if fichier.filename and "." in fichier.filename else "")).lower()
    if fmt not in transferts.FORMATS_IMPORT: raise HTTPException(415,"Format non pris en charge.")
    data=await fichier.read()
    if len(data)>25*1024*1024: raise HTTPException(413,"Fichier limité à 25 Mo.")
    if table not in transferts.TABLES_AUTORISEES: raise HTTPException(403,"Table non autorisée.")
    try: records=transferts.decoder(data,fmt)
    except Exception as e: raise HTTPException(422,f"Fichier invalide : {e}")
    if fmt == "dbf" and records:
        # DBF limite les noms de champs à 10 caractères : on rétablit l'ordre
        # physique des colonnes de la table cible avant validation.
        pool=get_pool_entreprise(utilisateur["nomBase"]); c=pool.getconn()
        try:
            with c.cursor() as cur:
                cur.execute("SELECT column_name FROM information_schema.columns WHERE table_schema='public' AND table_name=%s ORDER BY ordinal_position",(table,))
                db_cols=[r[0] for r in cur.fetchall()]
        finally: pool.putconn(c)
        records=[{col: list(row.values())[i] for i,col in enumerate(db_cols) if i < len(row) and col!="id"} for row in records]
    if not isinstance(records,list) or not records: raise HTTPException(422,"Le fichier ne contient aucune ligne.")
    if len(records)>10000: raise HTTPException(413,"Maximum 10 000 lignes par import.")
    if not all(isinstance(r,dict) for r in records): raise HTTPException(422,"Chaque ligne doit être un objet.")
    pool=get_pool_entreprise(utilisateur["nomBase"]); conn=pool.getconn(); inserted=0
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("SELECT column_name, is_generated, is_identity FROM information_schema.columns WHERE table_schema='public' AND table_name=%s",(table,))
                meta={r[0]:r[1:] for r in cur.fetchall()}
                if not meta: raise HTTPException(404,"Table inexistante.")
                allowed={c for c,(generated,identity) in meta.items() if generated=="NEVER" and identity=="NO" and c!="id"}
                for idx,record in enumerate(records,1):
                    unknown=set(record)-allowed
                    if unknown: raise HTTPException(422,f"Colonnes inconnues/interdites à la ligne {idx} : {', '.join(sorted(unknown))}")
                    cols=list(record)
                    if not cols: continue
                    q=sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(sql.Identifier(table),sql.SQL(",").join(map(sql.Identifier,cols)),sql.SQL(",").join(sql.Placeholder()*len(cols)))
                    cur.execute(q,[record[c] for c in cols]); inserted+=1
    finally: pool.putconn(conn)
    return {"message":"Import terminé dans une transaction.","table":table,"lignes_importees":inserted}


# ---------------------------------------------------------------- import guide : apercu puis execution
_log = logging.getLogger("erp.import")


def _mapping_depuis_formulaire(brut):
    if not brut:
        return None
    try:
        mapping = json.loads(brut)
    except ValueError:
        raise HTTPException(422, "Le mapping doit etre un objet JSON {colonne_fichier: colonne_cible|null}.")
    if not isinstance(mapping, dict) or not all(isinstance(k, str) and (v is None or isinstance(v, str)) for k, v in mapping.items()):
        raise HTTPException(422, "Le mapping doit etre un objet JSON {colonne_fichier: colonne_cible|null}.")
    return mapping


async def _lire_upload(fichier: UploadFile) -> bytes:
    data = await fichier.read(import_donnees.TAILLE_MAX_OCTETS + 1)
    if len(data) > import_donnees.TAILLE_MAX_OCTETS:
        raise HTTPException(413, "Fichier limite a 25 Mo.")
    return data


@router.post("/import/{table}/apercu")
async def apercu_import(table: str, fichier: UploadFile = File(...), mapping: str | None = Form(None),
                        format: str | None = Form(None), utilisateur: dict = Depends(exiger_role_admin)):
    """Analyse le fichier SANS rien ecrire : format detecte, correspondance des champs, erreurs ligne par ligne, doublons."""
    data = await _lire_upload(fichier)
    pool = get_pool_entreprise(utilisateur["nomBase"]); conn = pool.getconn()
    try:
        with conn.cursor() as cur:
            rapport, _ = import_donnees.preparer(cur, table, fichier.filename, data, _mapping_depuis_formulaire(mapping), format)
        conn.rollback()  # apercu : lecture seule
    except PermissionError as e:
        raise HTTPException(403, str(e))
    except LookupError as e:
        raise HTTPException(404, str(e))
    except ValueError as e:
        raise HTTPException(422, f"Fichier non conforme : {e}")
    except HTTPException:
        conn.rollback()
        raise
    except Exception as e:
        conn.rollback()
        _log.warning("apercu import : fichier illisible (%s)", type(e).__name__)
        raise HTTPException(422, "Fichier illisible ou corrompu.")
    finally:
        pool.putconn(conn)
    return rapport


@router.post("/import/{table}/executer")
async def executer_import(request: Request, table: str, fichier: UploadFile = File(...), mapping: str | None = Form(None),
                          format: str | None = Form(None), doublons: str = Form("ignorer"), erreurs: str = Form("strict"),
                          utilisateur: dict = Depends(exiger_role_admin)):
    """Importe le fichier. doublons : ignorer | mettre_a_jour | refuser. erreurs : strict (tout ou rien) | partiel."""
    data = await _lire_upload(fichier)
    pool = get_pool_entreprise(utilisateur["nomBase"]); conn = pool.getconn()
    resultat = rapport = None
    try:
        with conn:
            with conn.cursor() as cur:
                rapport, lignes = import_donnees.preparer(cur, table, fichier.filename, data, _mapping_depuis_formulaire(mapping), format)
                resultat = import_donnees.executer(cur, table, rapport, lignes, doublons, erreurs)
    except import_donnees.ImportRefuse as e:
        _auditer(request, utilisateur, table, False, {"motif": "refuse", "anomalies": e.rapport.get("nb_erreurs")})
        return JSONResponse(status_code=422, content={"message": e.message, "rapport": json.loads(json.dumps(e.rapport, default=str))})
    except PermissionError as e:
        raise HTTPException(403, str(e))
    except LookupError as e:
        raise HTTPException(404, str(e))
    except ValueError as e:
        raise HTTPException(422, f"Fichier non conforme : {e}")
    except HTTPException:
        raise
    except Exception as e:
        _log.warning("import : echec inattendu (%s)", type(e).__name__)
        raise HTTPException(422, "Fichier illisible ou corrompu.")
    finally:
        pool.putconn(conn)
    _auditer(request, utilisateur, table, True, {"format": rapport["format"], **{k: resultat[k] for k in ("importees", "mises_a_jour", "ignorees", "rejetees")}})
    return {"message": "Import termine.", "table": table, "format": rapport["format"], "avertissement": rapport["avertissement"],
            "lignes_total": rapport["lignes_total"], **resultat}


def _auditer(request, utilisateur, table, succes, details):
    try:
        journaliser("import_donnees", gravite="info" if succes else "avertissement", succes=succes, type_compte="interne",
                    utilisateur_id=utilisateur.get("id"), email=utilisateur.get("email"),
                    entreprise_id=utilisateur.get("entrepriseId"), request=request, details={"table": table, **details})
    except Exception:  # l'audit ne doit jamais faire echouer un import
        _log.warning("audit import indisponible")

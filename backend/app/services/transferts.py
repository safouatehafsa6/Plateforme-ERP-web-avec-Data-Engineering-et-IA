"""Import/export métier sécurisé pour les tables autorisées du tenant courant."""
from __future__ import annotations
import re, unicodedata, hashlib, csv, gzip, io, json, sqlite3, tarfile, zipfile, os, tempfile
from datetime import date, datetime
from decimal import Decimal
from xml.etree.ElementTree import Element, SubElement, tostring
from psycopg2 import sql

TABLES_AUTORISEES = {
    "client", "fournisseur", "produit", "commande", "achat", "bon_livraison",
    "devis", "facture", "ligne_achat", "ligne_bon_livraison", "ligne_commande",
    "ligne_devis", "ligne_facture", "mouvement_stock", "paiement", "departement",
}
FORMATS_IMPORT = {"csv", "txt", "xls", "xlsx", "json", "xml", "yaml", "sqlite", "dbf", "ods", "zip", "tar", "gz"}
FORMATS_EXPORT = {"csv", "txt", "xls", "xlsx", "ods", "json", "xml", "yaml", "sqlite", "dbf", "sql", "pdf", "docx", "odt", "rtf", "zip", "tar", "gz"}
FORMATS_EXPORT_LOT = FORMATS_EXPORT - {"zip", "tar", "gz"}          # un fichier par table dans l'archive
EXPORT_LIGNES_MAX_DOCUMENT = 5000                                    # PDF / DOCX : documents de lecture, pas de donnees en masse
EXPORT_TABLES_MAX_LOT = 20
EXPORT_LIMITE_VERIFICATION = 100 * 1024 * 1024

def _json_value(v):
    if isinstance(v, (datetime, date)): return v.isoformat()
    if isinstance(v, Decimal): return float(v)
    if isinstance(v, bytes): return v.hex()
    return v

def lire_lignes(cur, table, date_debut=None, date_fin=None, categorie=None, colonnes=None, recherche=None):
    if table not in TABLES_AUTORISEES:
        raise ValueError("Table non autorisée.")
    cur.execute("SELECT column_name FROM information_schema.columns WHERE table_schema='public' AND table_name=%s ORDER BY ordinal_position", (table,))
    toutes=[r[0] for r in cur.fetchall()]
    if not toutes: raise ValueError("Table absente de cette base.")
    cols=toutes
    if colonnes:
        inconnues=[c for c in colonnes if c not in toutes]
        if inconnues: raise ValueError("Colonne inconnue : "+", ".join(inconnues[:3]))
        cols=[c for c in toutes if c in set(colonnes)]   # ordre de la table conserve
    clauses=[]; params=[]
    if recherche:
        motif="%"+recherche[:100].replace("\\","\\\\").replace("%","\\%").replace("_","\\_")+"%"
        clauses.append(sql.SQL("(")+sql.SQL(" OR ").join(sql.SQL("{}::text ILIKE %s").format(sql.Identifier(c)) for c in toutes)+sql.SQL(")"))
        params.extend([motif]*len(toutes))
    date_col=next((c for c in ("date_creation","date","date_commande","date_achat","date_livraison","date_devis","date_facture","date_mouvement","date_paiement","created_at") if c in toutes),None)
    cat_col=next((c for c in ("categorie","categorie_id","category","categorie_nom") if c in toutes),None)
    if (date_debut or date_fin) and not date_col: raise ValueError("Aucune colonne de date reconnue pour cette table.")
    if date_debut: clauses.append(sql.SQL("{} >= %s").format(sql.Identifier(date_col))); params.append(date_debut)
    if date_fin:
        # Inclure toute la journée finale pour les colonnes timestamp.
        clauses.append(sql.SQL("{} < (%s + INTERVAL '1 day')").format(sql.Identifier(date_col))); params.append(date_fin)
    if categorie:
        if not cat_col: raise ValueError("Aucune colonne de catégorie reconnue pour cette table.")
        clauses.append(sql.SQL("{} = %s").format(sql.Identifier(cat_col))); params.append(categorie)
    q=sql.SQL("SELECT {} FROM {}").format(sql.SQL(",").join(map(sql.Identifier,cols)),sql.Identifier(table))
    if clauses: q += sql.SQL(" WHERE ") + sql.SQL(" AND ").join(clauses)
    q += sql.SQL(" ORDER BY {}").format(sql.Identifier("id") if "id" in cols else sql.SQL("1"))
    cur.execute(q,params)
    return cols, [[_json_value(v) for v in row] for row in cur.fetchall()]

def _noms_dbf(cols):
    """Noms de champs DBF : ASCII, 10 caracteres maximum, uniques. Un nom tronque reste reconnaissable a l'import
    (la correspondance des champs accepte un prefixe de 10 caracteres)."""
    noms=[]; pris=set()
    for c in cols:
        base=unicodedata.normalize("NFKD",str(c)).encode("ascii","ignore").decode("ascii")
        base=re.sub(r"[^A-Za-z0-9_]","_",base).strip("_") or "CHAMP"
        if not base[0].isalpha(): base="C"+base
        nom=base[:10].upper(); k=2
        while nom in pris:
            suffixe=f"_{k}"; nom=(base[:10-len(suffixe)]+suffixe).upper(); k+=1
        pris.add(nom); noms.append(nom)
    return noms

def _encodage_dbf(cols,textes):
    """Page de codes unique du fichier : Windows-1252 (francais), Windows-1256 (arabe avec accents minuscules), sinon UTF-8
    (sans perte, mais reconnu surtout par cet ERP). Jamais de '?' silencieux."""
    echantillon="".join(map(str,cols))+"".join("".join(t) for t in textes)
    for enc in ("cp1252","cp1256"):
        try: echantillon.encode(enc); return enc
        except UnicodeEncodeError: continue
    return "utf8"

def sha256_hex(contenu: bytes) -> str:
    return hashlib.sha256(contenu).hexdigest()

def construire_manifeste(fichiers):
    """fichiers : [(table, nom_fichier, colonnes, nb_lignes, contenu_bytes)] -> manifeste d'integrite."""
    return {"version": 1, "genere_le": datetime.now().isoformat(timespec="seconds"),
            "fichiers": [{"table": t, "fichier": nom, "colonnes": list(c), "lignes": n, "sha256": sha256_hex(contenu), "octets": len(contenu)}
                         for t, nom, c, n, contenu in fichiers]}

def exporter_lot(cur, tables, fmt, **filtres):
    """Sauvegarde selective : une archive ZIP avec un fichier par table + manifeste d'integrite."""
    fmt=fmt.lower()
    if fmt not in FORMATS_EXPORT_LOT: raise ValueError("Format non disponible pour un export multi-tables.")
    tables=list(dict.fromkeys(t.strip() for t in tables if t.strip()))
    if not tables: raise ValueError("Indiquez au moins une table.")
    if len(tables)>EXPORT_TABLES_MAX_LOT: raise ValueError(f"Maximum {EXPORT_TABLES_MAX_LOT} tables par export.")
    fichiers=[]
    for t in tables:
        cols,rows=lire_lignes(cur,t,**filtres)
        contenu,_=encoder(cols,rows,fmt,t)
        fichiers.append((t,f"{t}.{fmt}",cols,len(rows),contenu))
    b=io.BytesIO()
    with zipfile.ZipFile(b,"w",zipfile.ZIP_DEFLATED) as z:
        for _,nom,_,_,contenu in fichiers: z.writestr(nom,contenu)
        z.writestr("manifest.json",json.dumps(construire_manifeste(fichiers),ensure_ascii=False,indent=2))
    return b.getvalue(),[(t,n) for t,_,_,n,_ in fichiers]

def verifier_integrite(data: bytes) -> dict:
    """Controle d'une archive ZIP exportee : chaque fichier doit correspondre a la somme SHA-256 du manifeste."""
    try: z=zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile: raise ValueError("Archive ZIP illisible ou corrompue.")
    with z:
        if "manifest.json" not in z.namelist(): raise ValueError("Aucun manifeste d'integrite dans l'archive.")
        try: manifeste=json.loads(z.read("manifest.json"))
        except ValueError: raise ValueError("Manifeste d'integrite illisible.")
        resultats=[]
        for f in manifeste.get("fichiers",[]):
            nom=f.get("fichier","")
            if nom not in z.namelist():
                resultats.append({"fichier":nom,"ok":False,"motif":"fichier absent"}); continue
            calcule=sha256_hex(z.read(nom))
            resultats.append({"fichier":nom,"lignes":f.get("lignes"),"ok":calcule==f.get("sha256"),
                              **({} if calcule==f.get("sha256") else {"motif":"somme de controle differente (fichier modifie ou corrompu)"})})
        attendus={f.get("fichier") for f in manifeste.get("fichiers",[])}
        en_trop=[n for n in z.namelist() if n!="manifest.json" and n not in attendus]
    return {"valide":all(r["ok"] for r in resultats) and not en_trop and bool(resultats),"fichiers":resultats,
            "fichiers_non_declares":en_trop,"genere_le":manifeste.get("genere_le")}

def encoder(cols, rows, fmt, table="export"):
    fmt=fmt.lower()
    records=[dict(zip(cols,row)) for row in rows]
    if fmt=="json": return json.dumps(records,ensure_ascii=False,indent=2,default=str).encode(), "application/json"
    if fmt=="csv":
        s=io.StringIO(newline=""); w=csv.DictWriter(s,fieldnames=cols); w.writeheader(); w.writerows(records)
        return s.getvalue().encode("utf-8-sig"),"text/csv; charset=utf-8"
    if fmt=="txt":
        s=io.StringIO(newline=""); w=csv.writer(s,delimiter="\t"); w.writerow(cols); w.writerows(rows)
        return s.getvalue().encode("utf-8-sig"),"text/plain; charset=utf-8"
    if fmt=="xls":
        if len(rows)>65535 or len(cols)>256: raise ValueError("Le format XLS est limite a 65 535 lignes et 256 colonnes : utilisez XLSX.")
        import xlwt
        wb=xlwt.Workbook(encoding="utf-8"); ws=wb.add_sheet("Export")
        for j,c in enumerate(cols): ws.write(0,j,str(c)[:255])
        for i,r in enumerate(rows,1):
            for j,v in enumerate(r):
                if v is None: continue
                ws.write(i,j, v if isinstance(v,(int,float)) and not isinstance(v,bool) else str(v)[:32767])
        b=io.BytesIO(); wb.save(b); return b.getvalue(),"application/vnd.ms-excel"
    if fmt=="sql":
        def ident(x): return '"'+str(x).replace('"','""')+'"'
        def lit(v):
            if v is None: return "NULL"
            if isinstance(v,bool): return "TRUE" if v else "FALSE"
            if isinstance(v,(int,float)): return repr(v)
            return "'"+str(v).replace("'","''").replace("\x00","")+"'"
        entete=f"-- Export de la table {table} : {len(rows)} ligne(s)\n-- Script rejouable : ON CONFLICT DO NOTHING (aucun doublon cree)\nBEGIN;\n"
        corps="".join(f"INSERT INTO {ident(table)} ({', '.join(map(ident,cols))}) VALUES ({', '.join(lit(v) for v in r)}) ON CONFLICT DO NOTHING;\n" for r in rows)
        return (entete+corps+"COMMIT;\n").encode("utf-8"),"application/sql; charset=utf-8"
    if fmt in ("pdf","docx"):
        if len(rows)>EXPORT_LIGNES_MAX_DOCUMENT:
            raise ValueError(f"Le format {fmt.upper()} est limite a {EXPORT_LIGNES_MAX_DOCUMENT} lignes : filtrez les donnees ou utilisez XLSX.")
        titre=f"Export {table} - {len(rows)} ligne(s) - {datetime.now().strftime('%d/%m/%Y %H:%M')}"
        if fmt=="docx":
            from docx import Document
            doc=Document(); doc.add_heading(titre,level=2)
            t=doc.add_table(rows=1,cols=len(cols)); t.style="Table Grid"
            for j,c in enumerate(cols):
                t.rows[0].cells[j].text=str(c)
                for p in t.rows[0].cells[j].paragraphs:
                    for r_ in p.runs: r_.bold=True
            for row in rows:
                cells=t.add_row().cells
                for j,v in enumerate(row): cells[j].text="" if v is None else str(v)[:500]
            b=io.BytesIO(); doc.save(b)
            return b.getvalue(),"application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        # Les polices PDF standard ne couvrent que l'alphabet latin : refus explicite plutot qu'un document illisible.
        try:
            (titre+"".join(map(str,cols))+"".join(str(v) for r in rows for v in r if v is not None)).encode("cp1252")
        except UnicodeEncodeError:
            raise ValueError("Le PDF ne peut pas afficher ces caracteres (arabe ou autre alphabet) : utilisez DOCX, XLSX ou CSV.")
        from reportlab.lib import colors
        from reportlab.lib.pagesizes import A4, landscape
        from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
        from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
        from xml.sax.saxutils import escape
        petit=ParagraphStyle("c",fontName="Helvetica",fontSize=6.5,leading=8)
        gras=ParagraphStyle("h",parent=petit,fontName="Helvetica-Bold")
        b=io.BytesIO(); doc=SimpleDocTemplate(b,pagesize=landscape(A4),leftMargin=20,rightMargin=20,topMargin=24,bottomMargin=24,title=titre)
        donnees=[[Paragraph(escape(str(c)),gras) for c in cols]]+[[Paragraph(escape("" if v is None else str(v)[:300]),petit) for v in r] for r in rows]
        largeur=(landscape(A4)[0]-40)/max(1,len(cols))
        tab=Table(donnees,colWidths=[largeur]*len(cols),repeatRows=1)
        tab.setStyle(TableStyle([("GRID",(0,0),(-1,-1),0.25,colors.grey),("BACKGROUND",(0,0),(-1,0),colors.HexColor("#e8e8e8")),("VALIGN",(0,0),(-1,-1),"TOP")]))
        doc.build([Paragraph(escape(titre),getSampleStyleSheet()["Heading4"]),Spacer(1,6),tab])
        return b.getvalue(),"application/pdf"
    if fmt=="xlsx":
        from openpyxl import Workbook
        b=io.BytesIO(); wb=Workbook(); ws=wb.active; ws.title="Export"; ws.append(cols)
        for r in rows: ws.append([v if not isinstance(v,(dict,list)) else json.dumps(v,ensure_ascii=False) for v in r])
        wb.save(b); return b.getvalue(),"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    if fmt=="xml":
        root=Element("rows")
        for row in records:
            node=SubElement(root,"row")
            for k,v in row.items(): SubElement(node,k.replace(" ","_")).text="" if v is None else str(v)
        return tostring(root,encoding="utf-8",xml_declaration=True),"application/xml"
    if fmt=="yaml":
        import yaml
        return yaml.safe_dump(records,allow_unicode=True,sort_keys=False).encode(),"application/yaml"
    if fmt=="sqlite":
        con=sqlite3.connect(":memory:")
        con.execute("CREATE TABLE export_data ("+",".join('"'+c.replace('"','""')+'" TEXT' for c in cols)+")")
        con.executemany("INSERT INTO export_data VALUES ("+",".join("?" for _ in cols)+")",rows)
        con.commit(); payload=con.serialize(); con.close()
        return payload,"application/vnd.sqlite3"
    if fmt=="dbf":
        import dbf
        textes=[[("" if v is None else str(v)) for v in r] for r in rows]
        noms=_noms_dbf(cols)
        encodage=_encodage_dbf(list(cols),textes)
        largeurs=[]
        for j,c in enumerate(cols):
            largeur=max([1,len(str(c).encode(encodage))]+[len(t[j].encode(encodage)) for t in textes])
            if largeur>254:
                raise ValueError(f"Le format DBF limite chaque valeur a 254 caracteres (colonne {c}) : utilisez CSV, XLSX ou JSON.")
            largeurs.append(largeur)
        with tempfile.TemporaryDirectory() as tmp:
            path=os.path.join(tmp,"export.dbf")
            schema="; ".join(f"{n} C({w})" for n,w in zip(noms,largeurs))
            table=dbf.Table(path,schema,codepage=encodage); table.open(mode=dbf.READ_WRITE)
            for t in textes: table.append(tuple(t))
            table.close()
            with open(path,"rb") as f: payload=f.read()
        return payload,"application/x-dbf"
    if fmt in ("zip","tar","gz"):
        payload,mime=encoder(cols,rows,"csv",table)
        if fmt=="gz": return gzip.compress(payload),"application/gzip"
        manifeste=json.dumps(construire_manifeste([(table,"donnees.csv",cols,len(rows),payload)]),ensure_ascii=False,indent=2).encode()
        b=io.BytesIO()
        if fmt=="zip":
            with zipfile.ZipFile(b,"w",zipfile.ZIP_DEFLATED) as z:
                z.writestr("donnees.csv",payload); z.writestr("manifest.json",manifeste)
            return b.getvalue(),"application/zip"
        with tarfile.open(fileobj=b,mode="w") as t:
            for nom,contenu in (("donnees.csv",payload),("manifest.json",manifeste)):
                info=tarfile.TarInfo(nom); info.size=len(contenu); t.addfile(info,io.BytesIO(contenu))
        return b.getvalue(),"application/x-tar"
    if fmt=="ods":
        from odf.opendocument import OpenDocumentSpreadsheet
        from odf.table import Table, TableRow, TableCell
        from odf.text import P
        b=io.BytesIO(); doc=OpenDocumentSpreadsheet(); tab=Table(name="Export"); doc.spreadsheet.addElement(tab)
        for row in [cols]+rows:
            tr=TableRow()
            for v in row:
                cell=TableCell(); cell.addElement(P(text="" if v is None else str(v))); tr.addElement(cell)
            tab.addElement(tr)
        doc.save(b); return b.getvalue(),"application/vnd.oasis.opendocument.spreadsheet"
    if fmt=="rtf":
        def esc(x): return str(x or "").replace("\\","\\\\").replace("{","\\{").replace("}","\\}").replace("\n","\\line ")
        lines=["\\b "+" | ".join(map(esc,cols))+"\\b0"]
        lines += [" | ".join(esc(x) for x in r) for r in rows]
        return ("{\\rtf1\\ansi\\deff0\\pard "+ "\\par ".join(lines)+"}").encode("ascii","backslashreplace"),"application/rtf"
    if fmt=="odt":
        from odf.opendocument import OpenDocumentText
        from odf.text import P
        doc=OpenDocumentText()
        for row in [cols]+rows: doc.text.addElement(P(text=" | ".join("" if v is None else str(v) for v in row)))
        b=io.BytesIO(); doc.save(b); return b.getvalue(),"application/vnd.oasis.opendocument.text"
    raise ValueError("Format d'export non pris en charge.")

def _texte(data: bytes) -> str:
    """Decode un fichier texte : UTF-8 (avec ou sans BOM), sinon Windows-1252 (exports Excel francais), sinon Latin-1."""
    for enc in ("utf-8-sig", "cp1252"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1")

def _csv_records(data: bytes):
    """CSV/TXT delimite : separateur (, ; tabulation |) detecte automatiquement sur les premieres lignes."""
    text = _texte(data)
    echantillon = "\n".join(text.splitlines()[:20])
    meilleur, score_max = ",", (-1.0, 0)
    for d in (",", ";", "\t", "|"):
        lignes = list(csv.reader(io.StringIO(echantillon), delimiter=d))
        if not lignes or len(lignes[0]) < 2:
            continue
        coherence = sum(1 for l in lignes if len(l) == len(lignes[0])) / len(lignes)
        if (coherence, len(lignes[0])) > score_max:
            meilleur, score_max = d, (coherence, len(lignes[0]))
    return list(csv.DictReader(io.StringIO(text), delimiter=meilleur, restkey="__extra__"))

def _verifier_zip_office(data: bytes):
    """Protection contre les bombes de decompression (XLSX/ODS sont des archives ZIP)."""
    try:
        infos = zipfile.ZipFile(io.BytesIO(data)).infolist()
    except zipfile.BadZipFile:
        raise ValueError("Fichier corrompu ou non conforme.")
    if len(infos) > 5000 or sum(i.file_size for i in infos) > 200 * 1024 * 1024:
        raise ValueError("Archive non sure ou trop volumineuse.")

def decoder(data: bytes, fmt: str):
    fmt=fmt.lower()
    if fmt in ("csv","txt"):
        return _csv_records(data)
    if fmt=="xls":
        import xlrd
        wb=xlrd.open_workbook(file_contents=data,on_demand=True); ws=wb.sheet_by_index(0)
        if ws.nrows<1: return []
        headers=[str(c.value) for c in ws.row(0)]
        def _val(c):
            if c.ctype==xlrd.XL_CELL_DATE: return xlrd.xldate.xldate_as_datetime(c.value,wb.datemode)
            if c.ctype==xlrd.XL_CELL_NUMBER and float(c.value).is_integer(): return int(c.value)
            return c.value
        return [dict(zip(headers,[_val(c) for c in ws.row(i)])) for i in range(1,ws.nrows)]
    if fmt=="json":
        obj=json.loads(data.decode("utf-8")); return obj if isinstance(obj,list) else obj.get("rows",[])
    if fmt=="xlsx":
        _verifier_zip_office(data)
        from openpyxl import load_workbook
        ws=load_workbook(io.BytesIO(data),read_only=True,data_only=True).active
        it=ws.iter_rows(values_only=True); headers=[str(x) for x in next(it)]
        return [dict(zip(headers,r)) for r in it]
    if fmt=="yaml":
        import yaml
        obj=yaml.safe_load(data.decode("utf-8")); return obj if isinstance(obj,list) else obj.get("rows",[])
    if fmt=="xml":
        from defusedxml.ElementTree import fromstring
        root=fromstring(data); return [{c.tag:c.text for c in row} for row in root]
    if fmt=="ods":
        _verifier_zip_office(data)
        from odf.opendocument import load
        from odf.table import Table, TableRow, TableCell
        from odf.teletype import extractText
        doc=load(io.BytesIO(data)); tables=doc.spreadsheet.getElementsByType(Table)
        if not tables: raise ValueError("Aucune feuille ODS trouvée.")
        rows=[]
        for tr in tables[0].getElementsByType(TableRow):
            values=[]
            for cell in tr.getElementsByType(TableCell):
                values.append(extractText(cell))
            if values: rows.append(values)
        if not rows: return []
        headers=[str(x) for x in rows[0]]
        return [dict(zip(headers,row)) for row in rows[1:] if any(v!="" for v in row)]
    if fmt=="zip":
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            members=[m for m in archive.infolist() if not m.is_dir() and m.filename!="manifest.json"]
            if len(members)!=1 or not members[0].filename.lower().endswith(".csv"):
                raise ValueError("L'archive ZIP doit contenir exactement un fichier CSV.")
            info=members[0]
            if info.file_size>25*1024*1024 or info.filename.startswith(("/","\\\\")) or ".." in info.filename.replace("\\\\","/").split("/"):
                raise ValueError("Archive ZIP non sûre ou trop volumineuse.")
            return decoder(archive.read(info), "csv")
    if fmt=="tar":
        with tarfile.open(fileobj=io.BytesIO(data),mode="r:*") as archive:
            members=[m for m in archive.getmembers() if m.isfile() and m.name!="manifest.json"]
            if len(members)!=1 or not members[0].name.lower().endswith(".csv"):
                raise ValueError("L'archive TAR doit contenir exactement un fichier CSV.")
            info=members[0]
            if info.size>25*1024*1024 or info.name.startswith(("/","\\\\")) or ".." in info.name.replace("\\\\","/").split("/"):
                raise ValueError("Archive TAR non sûre ou trop volumineuse.")
            stream=archive.extractfile(info)
            if stream is None: raise ValueError("Fichier CSV absent de l'archive.")
            return decoder(stream.read(25*1024*1024+1),"csv")
    if fmt=="gz":
        with gzip.GzipFile(fileobj=io.BytesIO(data),mode="rb") as stream:
            payload=stream.read(25*1024*1024+1)
        if len(payload)>25*1024*1024: raise ValueError("Archive GZ décompressée trop volumineuse.")
        return decoder(payload,"csv")
    if fmt=="dbf":
        from dbfread import DBF
        with tempfile.NamedTemporaryFile(suffix=".dbf") as f:
            f.write(data); f.flush()
            try:
                t=DBF(f.name,load=True)                      # encodage declare dans l'en-tete (cp1252, cp850, cp1256...)
                if t.encoding in (None,"ascii"): raise LookupError
            except (LookupError,ValueError,UnicodeDecodeError):
                try: t=DBF(f.name,load=True,encoding="utf-8")   # export de cet ERP en UTF-8 (UTF-8 strict : echoue sur du Windows-1252 accentue)
                except UnicodeDecodeError: t=DBF(f.name,load=True,encoding="cp1252")  # en-tete absent ou inconnu
            return [dict(r) for r in t]
    if fmt=="sqlite":
        con=sqlite3.connect(":memory:"); con.deserialize(data)
        names=con.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall()
        if len(names)!=1: raise ValueError("Le fichier SQLite doit contenir exactement une table de données.")
        table=names[0][0]; cur=con.execute('SELECT * FROM "'+table.replace('"','""')+'"'); cols=[d[0] for d in cur.description]
        rows=[dict(zip(cols,r)) for r in cur.fetchall()]; con.close(); return rows
    raise ValueError("Format d'import non pris en charge. Formats acceptés : CSV, TXT, XLS, XLSX, ODS, JSON, XML, YAML, DBF, SQLite, ZIP, TAR et GZ.")

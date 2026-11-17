#!/usr/bin/env python3
"""Déploiement d'un site o2switch par FTPS explicite (port 21), sans SSH ni rsync.

o2switch filtre les ports SSH par IP source : la seule voie stable depuis GitHub
Actions est le FTPS explicite. Ce script fait donc tout avec la bibliothèque
standard (ftplib + urllib) :

  1. envoie l'arborescence construite dans ``releases/<sha>/`` ;
  2. recopie cette release à la racine servie (le lien symbolique ``current`` est
     impossible en FTP : c'est « le dossier racine » qui bascule) ;
  3. écrit ``version.txt`` = sha à la racine et dans la release ;
  4. contrôle HTTP 200 sur la page d'accueil et ``version.txt`` == sha ;
  5. en cas d'échec : remet la release précédente en place, re-contrôle, puis
     sort en erreur ;
  6. ne garde que les N dernières releases.

Variables d'environnement : FTP_HOST, FTP_USER, FTP_PASSWORD.
Aucun secret n'est affiché, ni en cas de succès ni en cas d'erreur.
"""
from __future__ import annotations

import argparse
import ftplib
import os
import posixpath
import re
import ssl
import sys
import tempfile
import time
import urllib.error
import urllib.request
from urllib.parse import urljoin

# Entrées de la racine servie qu'on ne touche jamais (servies par l'hébergeur).
EXCLUS_RACINE = {"releases", "cgi-bin", ".well-known", ".htaccess", ".htpasswd", ".ftpquota"}
NOM_VERSION = "version.txt"


def log(msg: str) -> None:
    print(f"[deploy-o2switch] {msg}", flush=True)


def resume(msg: str) -> None:
    """Ajoute une ligne au résumé du job GitHub, sans jamais de secret."""
    chemin = os.environ.get("GITHUB_STEP_SUMMARY")
    if not chemin:
        return
    try:
        with open(chemin, "a", encoding="utf-8") as fh:
            fh.write(msg + "\n")
    except OSError:
        pass


class Deployeur:
    def __init__(self, hote: str, user: str, mdp: str) -> None:
        self.hote = hote
        self.user = user
        self.mdp = mdp
        self.ftp: ftplib.FTP_TLS | None = None

    # --- connexion -------------------------------------------------------
    def connecter(self) -> None:
        # Le serveur o2switch ne sert pas la chaîne intermédiaire complète : la
        # vérification stricte échoue. On chiffre quand même (le mot de passe ne
        # circule jamais en clair) et on le dit, au lieu de tomber en FTP simple.
        for verifier in (True, False):
            ctx = ssl.create_default_context()
            if not verifier:
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
            ftp = ftplib.FTP_TLS(context=ctx)
            try:
                ftp.connect(self.hote, 21, timeout=60)
                ftp.login(self.user, self.mdp)
            except ssl.SSLError as exc:
                try:
                    ftp.close()
                except Exception:  # noqa: BLE001
                    pass
                if verifier:
                    log(f"chaîne TLS incomplète côté serveur ({exc.reason if hasattr(exc, 'reason') else exc})"
                        " → FTPS chiffré sans vérification d'identité")
                    continue
                raise
            ftp.prot_p()          # chiffre aussi le canal de données
            ftp.set_pasv(True)
            self.ftp = ftp
            log(f"FTPS connecté sur {self.hote} ({ftp.pwd()})")
            return
        raise RuntimeError("connexion FTPS impossible")

    def fermer(self) -> None:
        if self.ftp is not None:
            try:
                self.ftp.quit()
            except Exception:  # noqa: BLE001
                try:
                    self.ftp.close()
                except Exception:  # noqa: BLE001
                    pass
            self.ftp = None

    # --- primitives ------------------------------------------------------
    def mkdirs(self, chemin: str) -> None:
        """Crée récursivement un chemin relatif à la racine du compte."""
        courant = ""
        for part in [p for p in chemin.split("/") if p]:
            courant = f"{courant}/{part}" if courant else part
            try:
                self.ftp.mkd(courant)
            except ftplib.error_perm as exc:
                if not str(exc).startswith("550"):
                    raise

    def existe(self, chemin: str) -> bool:
        try:
            self.ftp.size(chemin)
            return True
        except ftplib.error_perm:
            pass
        try:
            self.ftp.nlst(chemin)
            return True
        except ftplib.error_perm:
            return False

    def lister(self, chemin: str) -> list[tuple[str, str, int]]:
        """Liste (nom, type, taille) ; type = 'd' ou 'f'. MLSD, sinon NLST."""
        out: list[tuple[str, str, int]] = []
        try:
            for nom, faits in self.ftp.mlsd(chemin, facts=["type", "size"]):
                if nom in (".", ".."):
                    continue
                typ = faits.get("type", "file")
                taille = int(faits.get("size") or 0)
                out.append((nom, "d" if typ in ("dir", "cdir", "pdir") else "f", taille))
            return out
        except Exception:  # noqa: BLE001  (dossier absent : MLSD refuse)
            pass
        # Repli : liste simple, taille inconnue (-1).
        try:
            for nom in self.ftp.nlst(chemin):
                base = posixpath.basename(nom.rstrip("/"))
                if base in (".", ".."):
                    continue
                out.append((base, "f", -1))
        except Exception:  # noqa: BLE001  (dossier absent : 450/550)
            pass
        return out

    def mtime(self, chemin: str) -> float:
        try:
            rep = self.ftp.sendcmd(f"MDTM {chemin}")
            # 213 YYYYMMDDHHMMSS
            horo = rep.split()[-1]
            return time.mktime(time.strptime(horo, "%Y%m%d%H%M%S"))
        except Exception:  # noqa: BLE001
            return 0.0

    def ecrire(self, chemin: str, contenu: str) -> None:
        import io

        self.ftp.storbinary(f"STOR {chemin}", io.BytesIO(contenu.encode()))

    def envoyer_arbre(self, local: str, distant: str, tailles_existantes: dict[str, int] | None = None) -> int:
        """Envoie un arbre local dans ``distant``. Retourne le nombre de fichiers envoyés."""
        envoyes = 0
        tailles_existantes = tailles_existantes or {}
        for racine, _dirs, fichiers in os.walk(local):
            rel = os.path.relpath(racine, local)
            sous_distant = distant if rel == "." else posixpath.join(distant, rel.replace(os.sep, "/"))
            self.mkdirs(sous_distant)
            for nom in fichiers:
                chemin_local = os.path.join(racine, nom)
                chemin_distant = posixpath.join(sous_distant, nom)
                taille = os.path.getsize(chemin_local)
                if tailles_existantes.get(chemin_distant) == taille:
                    continue
                with open(chemin_local, "rb") as fh:
                    self.ftp.storbinary(f"STOR {chemin_distant}", fh, blocksize=65536)
                envoyes += 1
        return envoyes

    def telecharger_arbre(self, distant: str, local: str) -> int:
        """Descend un dossier distant dans un dossier local (pour un retour arrière)."""
        n = 0
        for nom, typ, _taille in self.lister(distant):
            src = posixpath.join(distant, nom)
            dst = os.path.join(local, nom)
            if typ == "d":
                os.makedirs(dst, exist_ok=True)
                n += self.telecharger_arbre(src, dst)
            else:
                os.makedirs(os.path.dirname(dst) or local, exist_ok=True)
                with open(dst, "wb") as fh:
                    self.ftp.retrbinary(f"RETR {src}", fh.write)
                n += 1
        return n

    def supprimer(self, chemin: str) -> None:
        for nom, typ, _taille in self.lister(chemin):
            cible = posixpath.join(chemin, nom)
            if typ == "d":
                self.supprimer(cible)
                try:
                    self.ftp.rmd(cible)
                except ftplib.error_perm:
                    pass
            else:
                try:
                    self.ftp.delete(cible)
                except ftplib.error_perm:
                    pass

    def arbre_distant(self, distant: str, exlus_racine: set[str] | None = None,
                      _prefixe: str = "") -> tuple[set[str], set[str]]:
        """Retourne (fichiers, dossiers) relatifs sous ``distant``."""
        fichiers: set[str] = set()
        dossiers: set[str] = {""}
        for nom, typ, _taille in self.lister(distant):
            if not _prefixe and exlus_racine and nom in exlus_racine:
                continue
            rel = nom if not _prefixe else f"{_prefixe}/{nom}"
            if typ == "d":
                fichiers_sous, dossiers_sous = self.arbre_distant(
                    posixpath.join(distant, nom), None, rel)
                fichiers |= fichiers_sous
                dossiers |= dossiers_sous
                dossiers.add(rel)
            else:
                fichiers.add(rel)
        return fichiers, dossiers


def arbre_local(local: str) -> tuple[set[str], set[str]]:
    fichiers: set[str] = set()
    dossiers: set[str] = {""}
    for racine, _dirs, noms in os.walk(local):
        rel = os.path.relpath(racine, local)
        prefixe = "" if rel == "." else rel.replace(os.sep, "/")
        if prefixe:
            dossiers.add(prefixe)
        for nom in noms:
            fichiers.add(f"{prefixe}/{nom}" if prefixe else nom)
    return fichiers, dossiers


def publier(dep: Deployeur, local: str, racine: str, sha: str) -> int:
    """Envoie ``local`` vers la racine servie, en supprimant ce qui a disparu."""
    fichiers, _dossiers = arbre_local(local)
    distants, _ = dep.arbre_distant(racine, exlus_racine=EXCLUS_RACINE)
    envoyes = dep.envoyer_arbre(local, racine)
    # Suppression des fichiers présents en ligne et absents de la release.
    obsoletes = distants - fichiers - {NOM_VERSION}
    for rel in sorted(obsoletes):
        try:
            dep.ftp.delete(posixpath.join(racine, rel))
        except ftplib.error_perm:
            pass
    return envoyes


def controler(base_url: str, sha: str, essais: int = 6, attente: int = 5) -> tuple[bool, list[str]]:
    """Contrôle HTTP : page d'accueil 200 et version.txt == sha."""
    notes: list[str] = []
    url_version = urljoin(base_url.rstrip("/") + "/", NOM_VERSION)
    servie = ""
    for essai in range(essais):
        try:
            ctx = ssl.create_default_context()
            with urllib.request.urlopen(base_url, timeout=30, context=ctx) as rep:
                code = rep.status
            notes.append(f"page d'accueil : HTTP {code}")
            with urllib.request.urlopen(url_version, timeout=30, context=ctx) as rep:
                servie = rep.read().decode("utf-8", "replace").strip()
                code_v = rep.status
            notes.append(f"{NOM_VERSION} : HTTP {code_v}, contenu « {servie} »")
            if code == 200 and code_v == 200 and servie == sha:
                return True, notes
            if servie and servie != sha:
                # Le fichier est bien servi mais avec une autre valeur : inutile
                # d'attendre, ce n'est pas de la propagation.
                return False, notes
        except urllib.error.HTTPError as exc:
            notes.append(f"HTTP {exc.code} sur {url_version if essai else base_url}")
        except Exception as exc:  # noqa: BLE001
            notes.append(f"{type(exc).__name__} : {exc}")
        if essai < essais - 1:
            time.sleep(attente)
    return False, notes


def releases_existantes(dep: Deployeur, racine: str) -> list[tuple[float, str]]:
    dossier = posixpath.join(racine, "releases") if racine else "releases"
    out = []
    for nom, typ, _ in dep.lister(dossier):
        if typ != "d" or not re.fullmatch(r"[0-9a-f]{7,40}", nom):
            continue
        out.append((dep.mtime(posixpath.join(dossier, nom)), nom))
    out.sort(reverse=True)  # plus récent d'abord
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Déploiement FTPS d'un site o2switch")
    ap.add_argument("--source", required=True, help="dossier local à publier (ex. dist)")
    ap.add_argument("--remote", default=".", help="chemin distant relatif au compte FTP")
    ap.add_argument("--base-url", required=True, help="URL publique du site (ou du sous-dossier)")
    ap.add_argument("--sha", default=os.environ.get("GITHUB_SHA", ""), help="version déployée")
    ap.add_argument("--keep", type=int, default=5, help="nombre de releases conservées")
    ap.add_argument("--simuler-echec", action="store_true",
                    help="casse volontairement le contrôle pour éprouver le retour arrière")
    args = ap.parse_args(argv)

    hote, user, mdp = (os.environ.get(k, "").strip() for k in ("FTP_HOST", "FTP_USER", "FTP_PASSWORD"))
    if not (hote and user and mdp):
        log("secrets FTP_HOST / FTP_USER / FTP_PASSWORD manquants")
        return 2
    if not args.sha:
        log("sha de version inconnu (--sha ou GITHUB_SHA)")
        return 2
    if not os.path.isdir(args.source):
        log(f"dossier source absent : {args.source}")
        return 2

    sha = args.sha
    racine = "" if args.remote in (".", "./", "") else args.remote.strip("/")
    release = posixpath.join(racine, "releases", sha) if racine else f"releases/{sha}"

    dep = Deployeur(hote, user, mdp)
    try:
        dep.connecter()
        precedentes = releases_existantes(dep, racine)
        precedente = next((n for _t, n in precedentes if n != sha), "")
        log(f"release précédente : {precedente or '(aucune)'}")

        # 1. envoi de la release
        dep.mkdirs(release)
        nb = dep.envoyer_arbre(args.source, release)
        dep.ecrire(posixpath.join(release, NOM_VERSION), sha)
        log(f"release {sha} : {nb} fichier(s) envoyé(s) dans {release}")

        # 2. bascule du dossier racine (le « current » d'un FTP, c'est la racine)
        nb = publier(dep, args.source, racine, sha)
        racine_txt = posixpath.join(racine, NOM_VERSION) if racine else NOM_VERSION
        dep.ecrire(racine_txt, sha)
        log(f"racine « {args.remote} » mise à jour : {nb} fichier(s)")

        if args.simuler_echec:
            dep.ecrire(racine_txt, "controle-casse-volontairement")
            log("échec simulé : version.txt volontairement faux")

        # 3. contrôle
        ok, notes = controler(args.base_url, sha)
        for n in notes:
            log(n)

        if not ok and precedente:
            log(f"contrôle en échec → retour à la release {precedente}")
            resume(f"❌ contrôle en échec pour `{sha}` → retour arrière vers `{precedente}`")
            with tempfile.TemporaryDirectory() as tmp:
                dep.telecharger_arbre(posixpath.join(racine, "releases", precedente)
                                      if racine else f"releases/{precedente}", tmp)
                publier(dep, tmp, racine, precedente)
                # version.txt de la release précédente est dans son arbre
                chemin_version = os.path.join(tmp, NOM_VERSION)
                ancienne = open(chemin_version, encoding="utf-8").read().strip() if os.path.exists(chemin_version) else precedente
            if ancienne != precedente:
                dep.ecrire(racine_txt, ancienne)
            ok2, notes2 = controler(args.base_url, ancienne)
            for n in notes2:
                log(f"après retour arrière — {n}")
            if ok2:
                log(f"retour arrière réussi : {ancienne} de nouveau servi")
                resume(f"↩️ retour arrière réussi : `{ancienne}` de nouveau en ligne")
            else:
                log("retour arrière EN ÉCHEC : le site ne répond pas comme attendu")
                resume("🔥 retour arrière en échec, intervention humaine nécessaire")
            return 1
        if not ok:
            log("contrôle en échec et aucune release précédente : rien à restaurer")
            resume("❌ contrôle en échec, aucune release précédente")
            return 1

        resume(f"✅ `{sha}` déployé sur {args.remote} — {args.base_url}")

        # 4. purge : garder les N dernières releases
        restantes = releases_existantes(dep, racine)
        for _t, nom in restantes[args.keep:]:
            dossier = posixpath.join(racine, "releases", nom) if racine else f"releases/{nom}"
            dep.supprimer(dossier)
            try:
                dep.ftp.rmd(dossier)
            except ftplib.error_perm:
                pass
            log(f"ancienne release supprimée : {nom}")
        log(f"{min(len(restantes), args.keep)} release(s) conservée(s)")
        return 0
    finally:
        dep.fermer()


if __name__ == "__main__":
    sys.exit(main())

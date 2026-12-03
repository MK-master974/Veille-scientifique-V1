"""Point d'entrée du moteur : fait avancer la veille de la semaine d'une ou plusieurs étapes.

Lancé toutes les heures par GitHub Actions du dimanche soir au mardi.
Chaque lancement reprend où le précédent s'est arrêté (état dans travail/<semaine>/).

Usage :
  python -m pipeline.run semaine [2026-S44]     -> affiche « semaine=2026-S44 »
  python -m pipeline.run avancer [--semaine 2026-S44] [--sans-attente]
"""
import argparse
import json
import os
import sys
import time
from datetime import datetime, time as heure, timedelta
from zoneinfo import ZoneInfo

from . import collecte, controle, etapes, ia, notifications, publication
from .config import (DOSSIER_TRAVAIL, charger_catalogue, charger_config, charger_consigne,
                     domaines_du_catalogue)
from .semaines import depuis_id, semaine_precedente

ORDRE = ("collecte", "tri", "redaction", "controle", "synthese", "publication", "notification", "termine")


class Echec(RuntimeError):
    """Erreur qui doit faire échouer le lancement (GitHub envoie alors un e-mail d'alerte)."""


def decouper_en_paquets(requetes, jetons_max):
    """Découpe des requêtes en paquets dont la taille estimée ne dépasse pas jetons_max.

    Le fournisseur refuse un lot quand sa file d'attente dépasse un plafond de jetons : la veille
    2026-S46 n'a pas été publiée pour cette raison. L'ordre des requêtes est gardé ; une requête
    plus grosse que le plafond part seule.
    """
    if not jetons_max:
        return [list(requetes)]
    tailles = [ia.estimer_jetons(r["consigne"] + r["contenu"]) for r in requetes]

    def remplir(limite):
        paquets, courant, taille = [], [], 0
        for r, t in zip(requetes, tailles):
            if courant and taille + t > limite:
                paquets.append(courant)
                courant, taille = [], 0
            courant.append(r)
            taille += t
        if courant:
            paquets.append(courant)
        return paquets

    # Autant de paquets que nécessaire, de tailles voisines : pas de petit lot en fin de liste,
    # qui coûterait une attente de plus pour quelques requêtes.
    au_plus_juste = remplir(jetons_max)
    nombre = len(au_plus_juste)
    if nombre > 1:
        cible, cumul = sum(tailles) / nombre, 0
        equilibres = [[] for _ in range(nombre)]
        for r, t in zip(requetes, tailles):
            equilibres[min(nombre - 1, int((cumul + t / 2) / cible))].append(r)
            cumul += t
        poids = [sum(ia.estimer_jetons(r["consigne"] + r["contenu"]) for r in p) for p in equilibres]
        if all(equilibres) and max(poids) <= jetons_max:
            return equilibres
    return au_plus_juste


def _plafond_depasse(details):
    """Vrai si le fournisseur a refusé un lot pour dépassement du plafond de sa file d'attente."""
    erreurs = (details.get("errors") or {})
    liste = erreurs.get("data") if isinstance(erreurs, dict) else None
    return any(isinstance(e, dict) and e.get("code") == "token_limit_exceeded" for e in liste or [])


class Veille:
    def __init__(self, semaine, cfg=None, catalogue=None, dossier_site=None, maintenant=None, echeance=True):
        self.semaine = semaine
        self.cfg = cfg or charger_config()
        self.catalogue = catalogue or charger_catalogue()
        self.libelles = domaines_du_catalogue(self.catalogue)
        self.dossier = DOSSIER_TRAVAIL / semaine.id
        self.dossier.mkdir(parents=True, exist_ok=True)
        self.dossier_site = dossier_site
        self.tz = ZoneInfo(self.cfg.get("publication", {}).get("fuseau", "Europe/Paris"))
        self._maintenant = maintenant
        self.etat = self._lire("etat.json", None) or {
            "semaine": semaine.id, "etape": "collecte", "lots": {}, "couts": {},
            "stats": {}, "journal": [],
        }
        self.publie_ce_lancement = False
        self.echeance = echeance
        self._fournisseur = None

    # --- utilitaires ---------------------------------------------------------------------
    def maintenant(self):
        return self._maintenant or datetime.now(self.tz)

    def journal(self, message):
        ligne = f"{self.maintenant().strftime('%Y-%m-%d %H:%M')} {message}"
        print(ligne, flush=True)
        self.etat["journal"].append(ligne)

    def _lire(self, nom, defaut):
        try:
            return json.loads((self.dossier / nom).read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            return defaut

    def _ecrire(self, nom, donnees):
        chemin = self.dossier / nom
        tmp = chemin.with_suffix(".tmp")
        tmp.write_text(json.dumps(donnees, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(chemin)

    def sauver(self):
        self.etat["maj"] = self.maintenant().isoformat(timespec="seconds")
        self._ecrire("etat.json", self.etat)

    @property
    def fournisseur(self):
        if self._fournisseur is None:
            self._fournisseur = ia.fournisseur(self.cfg)
        return self._fournisseur

    def mode(self):
        voulu = os.environ.get("VEILLE_MODE") or self.cfg["ia"].get("mode", "lot")
        return "lot" if voulu == "lot" and self.fournisseur.lot_possible else "direct"

    def passer(self, etape):
        self.etat["etape"] = etape
        self.sauver()

    # --- appels d'IA, en lot ou en direct --------------------------------------------------
    def appeler_ia(self, nom, requetes, modele, sortie_moyenne, tolerant=False):
        """Renvoie {id: (texte, usage)} quand les résultats sont prêts, None s'il faut attendre.

        tolerant : les réponses manquantes ne font pas échouer le lancement (synthèses,
        qui ont une version de secours sans IA)."""
        if not requetes:
            return {}
        prix = self.cfg["ia"]["prix_usd_par_million"]
        mode = self.mode()
        lots = self.etat["lots"]
        if mode == "direct":
            res = self._en_direct(nom, requetes, modele)
            if not tolerant:
                self._verifier_taux(nom, requetes, res)
            return res

        info = lots.get(nom)
        if info is None:
            paquets = decouper_en_paquets(requetes, self._jetons_max_par_lot(modele))
            estime = ia.estimer_cout(requetes, modele, prix, sortie_moyenne, mode)
            info = lots[nom] = {
                "paquets": [{"ids": [r["id"] for r in p], "etat": "attente", "tentatives": 0} for p in paquets],
                "soumis_le": self.maintenant().isoformat(timespec="seconds"),
                "nb": len(requetes), "cout_estime": round(estime, 3)}
            if len(paquets) > 1:
                self.journal(f"{nom} : {len(requetes)} requêtes en {len(paquets)} lots, pour rester sous le "
                             f"plafond de file d'attente du fournisseur, coût estimé {estime:.2f} $")
        elif "paquets" not in info:
            # État enregistré avant le découpage en lots : un seul lot, décrit par sa clé « id ».
            info["paquets"] = [{"ids": [r["id"] for r in requetes], "etat": "soumis",
                                "id": info.pop("id"), "tentatives": info.pop("tentatives", 1)}]

        par_id = {r["id"]: r for r in requetes}
        directs = {k: tuple(v) for k, v in self._lire(f"direct-{nom}.json", {}).items()}

        def en_direct(paquet, reqs, rang, motif):
            # Un lot que le fournisseur n'accepte pas ne doit pas empêcher la publication : ses
            # requêtes partent en traitement immédiat, au prix plein.
            message = (f"{nom} : {rang} {motif} ; {len(reqs)} requêtes traitées en direct, au prix plein")
            self.journal(message)
            if os.environ.get("GITHUB_ACTIONS"):
                print(f"::warning::{message}", flush=True)
            stats = self.etat["stats"]
            stats["requetes_en_direct_apres_refus"] = stats.get("requetes_en_direct_apres_refus", 0) + len(reqs)
            directs.update(self._en_direct(nom, reqs, modele))
            self._ecrire(f"direct-{nom}.json", {k: list(v) for k, v in directs.items()})
            paquet["etat"] = "direct"
            self.sauver()

        i = 0
        while i < len(info["paquets"]):
            paquet, nb = info["paquets"][i], len(info["paquets"])
            if paquet["etat"] in ("termine", "direct"):
                i += 1
                continue
            reqs = [par_id[x] for x in paquet["ids"] if x in par_id]
            rang = f"lot {i + 1}/{nb}" if nb > 1 else "lot"

            if paquet["etat"] == "attente":
                # Un seul lot en file d'attente à la fois : le suivant part quand le précédent est fini.
                if paquet["tentatives"] >= 2:
                    en_direct(paquet, reqs, rang, "non accepté après deux essais")
                    continue
                paquet["tentatives"] += 1
                try:
                    paquet["id"] = self.fournisseur.soumettre_lot(reqs, modele, f"veille {self.semaine.id} {nom}")
                except Exception as e:  # noqa: BLE001 — une soumission refusée ne doit pas arrêter la veille
                    self.journal(f"{nom} : {rang}, soumission refusée ({type(e).__name__} : {str(e)[:200]})")
                    self.sauver()
                    if paquet["tentatives"] >= 2:
                        continue                       # repli en direct au tour suivant de la boucle
                    return None                        # nouvel essai au prochain lancement
                paquet["etat"] = "soumis"
                paquet["soumis_le"] = self.maintenant().isoformat(timespec="seconds")
                suffixe = f", coût estimé {info['cout_estime']:.2f} $" if nb == 1 else ""
                self.journal(f"{nom} : {rang} de {len(reqs)} requêtes soumis ({paquet['id']}){suffixe}")
                self.sauver()
                return None

            statut, details = self.fournisseur.etat_lot(paquet["id"])
            if statut == "en_cours":
                compte = details.get("request_counts") or {}
                avancement = f"{compte.get('completed', '?')}/{compte.get('total', '?')}"
                heures, limite = self._age_heures(paquet), self.cfg["ia"].get("attente_max_lot_heures")
                if limite and heures is not None and heures > limite:
                    # Un lot qui traîne ne doit pas faire manquer la publication (semaine 2026-S48).
                    if paquet.get("annulation") and heures > limite + 1:
                        en_direct(paquet, reqs, rang, f"toujours en cours après {heures:.0f} h, annulation sans effet")
                        continue
                    if not paquet.get("annulation"):
                        try:
                            self.fournisseur.annuler_lot(paquet["id"])
                        except Exception as e:  # noqa: BLE001 — sans annulation possible, on passe en direct
                            en_direct(paquet, reqs, rang, f"en cours depuis {heures:.0f} h et impossible à "
                                                          f"annuler ({type(e).__name__})")
                            continue
                        paquet["annulation"] = True
                        self.journal(f"{nom} : {rang} en cours depuis {heures:.0f} h ({avancement}) : annulation "
                                     f"demandée, les réponses déjà prêtes seront gardées")
                        self.sauver()
                        return None
                self.journal(f"{nom} : {rang} en cours ({avancement})")
                return None
            if statut == "partiel":
                # Lot expiré ou annulé : ses réponses prêtes servent, les autres partent en direct.
                paquet["etat"], paquet["partiel"] = "termine", True
                self.journal(f"{nom} : {rang} arrêté avant la fin ({details.get('status')}) : réponses "
                             f"prêtes gardées, le reste traité en direct")
                self.sauver()
                continue
            if statut == "echec":
                if _plafond_depasse(details) and len(reqs) > 1 and not paquet.get("divise"):
                    # Le lot dépasse le plafond de file d'attente du fournisseur : deux lots moitié
                    # moins gros, au même tarif, plutôt que le prix plein.
                    milieu = len(reqs) // 2
                    info["paquets"][i:i + 1] = [
                        {"ids": [r["id"] for r in moitie], "etat": "attente", "tentatives": 0, "divise": True}
                        for moitie in (reqs[:milieu], reqs[milieu:])]
                    self.journal(f"{nom} : {rang} refusé, plafond de file d'attente du fournisseur dépassé ; "
                                 f"coupé en deux lots")
                    self.sauver()
                    continue
                if paquet["tentatives"] >= 2:
                    en_direct(paquet, reqs, rang,
                              f"en échec deux fois ({details.get('status')}, {details.get('errors')})")
                    continue
                self.journal(f"{nom} : {rang} en échec ({details.get('status')}), nouvelle soumission")
                paquet["etat"] = "attente"
                continue
            paquet["etat"] = "termine"
            if nb > 1:
                self.journal(f"{nom} : {rang} terminé")
            self.sauver()

        res = {}
        for paquet in info["paquets"]:
            if paquet["etat"] == "termine":
                res.update(self.fournisseur.resultats_lot(self.fournisseur.etat_lot(paquet["id"])[1]))
        self._compter(nom, res, modele, mode)
        res.update(directs)
        manquants = [r for r in requetes if res.get(r["id"], (None,))[0] is None]
        if manquants:
            self.journal(f"{nom} : {len(manquants)} réponse(s) manquante(s) dans le lot, reprise en direct")
            if any(p.get("partiel") for p in info["paquets"]):
                stats = self.etat["stats"]
                stats["requetes_en_direct_apres_refus"] = (stats.get("requetes_en_direct_apres_refus", 0)
                                                           + len(manquants))
                if os.environ.get("GITHUB_ACTIONS"):
                    print(f"::warning::{nom} : {len(manquants)} requêtes d'un lot arrêté avant la fin "
                          f"traitées en direct, au prix plein", flush=True)
            repris = self.fournisseur.direct(manquants, modele, 4)
            self._compter(nom, repris, modele, "direct")
            res.update(repris)
        if not tolerant:
            self._verifier_taux(nom, requetes, res)
        return res

    def _age_heures(self, paquet):
        """Heures écoulées depuis la soumission d'un lot ; None si elle n'est pas datée."""
        try:
            soumis = datetime.fromisoformat(paquet["soumis_le"])
        except (KeyError, TypeError, ValueError):
            return None
        return (self.maintenant() - soumis).total_seconds() / 3600

    def _jetons_max_par_lot(self, modele):
        """Taille maximale d'un lot pour ce modèle, en jetons estimés ; None : pas de découpage."""
        reglage = self.cfg["ia"].get("jetons_max_par_lot")
        return reglage.get(modele) if isinstance(reglage, dict) else reglage

    def _en_direct(self, nom, requetes, modele):
        """Traitement immédiat, avec un second essai pour les réponses manquantes."""
        res = self.fournisseur.direct(requetes, modele, self.cfg["ia"].get("requetes_simultanees", 8))
        manquants = [r for r in requetes if res.get(r["id"], (None,))[0] is None]
        if manquants:
            self.journal(f"{nom} : {len(manquants)} réponse(s) manquante(s), nouvel essai")
            res.update(self.fournisseur.direct(manquants, modele, 4))
        self._compter(nom, res, modele, "direct")
        return res

    def _verifier_taux(self, nom, requetes, res):
        """Une panne d'IA ne doit pas publier une semaine vide : au-delà de 30 % de réponses
        absentes, le lancement échoue et GitHub envoie une alerte."""
        absentes = [r["id"] for r in requetes if res.get(r["id"], (None,))[0] is None]
        if len(requetes) >= 5 and len(absentes) / len(requetes) > 0.3:
            exemple = next((u.get("erreur") for t, u in res.values() if t is None and isinstance(u, dict)
                            and u.get("erreur")), "réponses vides")
            raise Echec(f"{nom} : {len(absentes)} réponses manquantes sur {len(requetes)} ({exemple})")

    def _compter(self, nom, res, modele, mode):
        usages = [u for _, u in res.values() if isinstance(u, dict)]
        cout = ia.cout_reel(usages, modele, self.cfg["ia"]["prix_usd_par_million"], mode)
        self.etat["couts"][nom] = round(self.etat["couts"].get(nom, 0) + cout, 4)

    def budget_restant(self):
        return float(self.cfg["ia"].get("budget_max_usd_semaine", 8)) - sum(self.etat["couts"].values()) \
            - sum(l.get("cout_estime", 0) for k, l in self.etat["lots"].items() if k not in self.etat["couts"])

    # --- étapes -----------------------------------------------------------------------------
    def etape_collecte(self):
        refs = collecte.collecter(self.semaine, self.cfg, self.journal)
        self._ecrire("references.json", refs)
        self.etat["stats"]["candidates"] = len(refs)
        self.journal(f"Collecte : {len(refs)} références candidates")
        self.passer("tri")
        return True

    def etape_tri(self):
        refs = self._lire("references.json", [])
        consigne = charger_consigne("tri", self.catalogue)
        modele = self.cfg["ia"]["modele_tri"]
        prix = self.cfg["ia"]["prix_usd_par_million"]
        if "tri" not in self.etat["lots"]:
            # Garde-fou budgétaire : la moitié du budget au plus pour le tri.
            plafond = self.budget_restant() / 2
            reqs = etapes.requetes_tri(refs, consigne)
            while reqs and ia.estimer_cout(reqs, modele, prix, 200, self.mode()) > plafond:
                reqs = reqs[: int(len(reqs) * 0.9)]
            if len(reqs) < len(refs):
                self.journal(f"Tri : budget atteint, {len(refs) - len(reqs)} références non triées")
                self.etat["stats"]["non_triees_budget"] = len(refs) - len(reqs)
                refs = refs[: len(reqs)]
                self._ecrire("references.json", refs)
        reqs = etapes.requetes_tri(refs, consigne)
        res = self.appeler_ia("tri", reqs, modele, 200)
        if res is None:
            return False
        valides = set(self.libelles)
        tris = {}
        for ref in refs:
            texte, _ = res.get(f"tri:{ref['id']}", (None, {}))
            tris[ref["id"]] = etapes.lire_tri(texte, ref, valides, self.cfg.get("preuve"))
        self._ecrire("tri.json", tris)
        inclus = sum(t.get("inclure", False) for t in tris.values())
        self.etat["stats"]["retenues_tri"] = inclus
        self.journal(f"Tri : {inclus} références retenues sur {len(refs)}")
        self.passer("redaction")
        return True

    def etape_redaction(self):
        refs = {r["id"]: r for r in self._lire("references.json", [])}
        tris = self._lire("tri.json", {})
        modele = self.cfg["ia"]["modele_redaction"]
        prix = self.cfg["ia"]["prix_usd_par_million"]
        consigne = charger_consigne("redaction")
        maximum = int(self.cfg.get("selection", {}).get("max_fiches", 1200))
        selection, ecartes = etapes.selectionner(tris, maximum)
        reqs = etapes.requetes_redaction(selection, refs, self.libelles, consigne)
        if "redaction" not in self.etat["lots"]:
            plafond = self.budget_restant() * 0.85
            while reqs and ia.estimer_cout(reqs, modele, prix, 900, self.mode()) > plafond:
                reqs = reqs[: int(len(reqs) * 0.9)]
            if len(reqs) < len(selection):
                self.journal(f"Rédaction : budget atteint, {len(selection) - len(reqs)} études les moins "
                             f"prioritaires non rédigées")
            if ecartes:
                self.journal(f"Rédaction : plafond de {maximum} fiches, {len(ecartes)} études écartées")
            self.etat["selection"] = [r["id"].split(":", 1)[1] for r in reqs]
            self.sauver()
        ids = self.etat.get("selection", [])
        selection = [tris[i] for i in ids]
        reqs = etapes.requetes_redaction(selection, refs, self.libelles, consigne)
        res = self.appeler_ia("redaction", reqs, modele, 900)
        if res is None:
            return False
        self._ecrire("redaction.json", {k.split(":", 1)[1]: v[0] for k, v in res.items()})
        self.journal(f"Rédaction : {len(res)} réponses reçues")
        self.passer("controle")
        return True

    def etape_controle(self):
        refs = {r["id"]: r for r in self._lire("references.json", [])}
        tris = self._lire("tri.json", {})
        brutes = self._lire("redaction.json", {})
        fiches, rejets = [], []
        for ident, texte in brutes.items():
            fiche, erreurs = etapes.lire_redaction(texte, refs[ident], tris[ident], self.cfg.get("preuve"))
            if fiche:
                fiches.append(fiche)
            else:
                rejets.append({"id": ident, "url": refs[ident]["url"], "motifs": erreurs})
        if os.environ.get("VEILLE_SANS_RESEAU") != "1" and self.cfg.get("controle", {}).get("crossref", True):
            fiches, exclues = controle.verifier_externe(fiches, self.cfg.get("email_contact", ""), self.journal)
            rejets += [{"id": e["id"], "url": refs[e["id"]]["url"], "motifs": [e["motif"]]} for e in exclues]
        self._ecrire("fiches.json", fiches)
        self._ecrire("rejets.json", rejets)
        self.etat["stats"].update({"fiches": len(fiches), "rejetees_controle": len(rejets)})
        self.journal(f"Contrôle : {len(fiches)} fiches conformes, {len(rejets)} écartées")
        self.passer("synthese")
        return True

    def etape_synthese(self):
        fiches = self._lire("fiches.json", [])
        groupes = etapes.fiches_par_domaine(fiches)
        consigne = charger_consigne("synthese")
        modele = self.cfg["ia"]["modele_synthese"]
        reqs = etapes.requetes_synthese(groupes, self.libelles, consigne)
        res = self.appeler_ia("synthese", reqs, modele, 600, tolerant=True)
        if res is None:
            return False
        syntheses, replis = {}, 0
        for domaine, fiches_dom in groupes.items():
            texte, _ = res.get(f"synthese:{domaine}", (None, {}))
            syntheses[domaine], repli = etapes.lire_synthese(texte, fiches_dom)
            replis += repli
        self._ecrire("syntheses.json", syntheses)
        self.journal(f"Synthèses : {len(syntheses)} sous-champs ({replis} complétée(s) sans IA)")
        self.passer("publication")
        return True

    def etape_publication(self):
        fiches = self._lire("fiches.json", [])
        syntheses = self._lire("syntheses.json", {})
        stats = {**self.etat["stats"], "cout_usd": round(sum(self.etat["couts"].values()), 2)}
        kw = {"dossier": self.dossier_site} if self.dossier_site else {}
        publication.publier_semaine(self.semaine, fiches, syntheses, stats, self.cfg, self.catalogue, **kw)
        self.publie_ce_lancement = True
        self.journal(f"Publication : {len(fiches)} fiches en ligne, coût IA {stats['cout_usd']} $")
        self.passer("notification")
        return False  # on laisse le site se déployer avant de notifier (lancement suivant)

    def etape_notification(self):
        debut = heure.fromisoformat(self.cfg.get("publication", {}).get("notifier_a_partir_de", "07:30"))
        maintenant = self.maintenant()
        if not (debut <= maintenant.time() <= heure(21, 0)):
            self.journal("Notification : en attente de l'heure d'envoi")
            return False
        fiches = self._lire("fiches.json", [])
        premier_lundi = maintenant.weekday() == 0 and maintenant.day <= 7
        notifications.notifier_semaine(self.semaine.id, fiches, self.catalogue, self.cfg,
                                       premier_lundi, self.journal)
        self.passer("termine")
        return False

    # --- boucle -----------------------------------------------------------------------------
    def avancer(self):
        if self.etat["etape"] == "termine":
            print(f"{self.semaine.id} : veille déjà terminée")
            return False
        kw = {"dossier": self.dossier_site} if self.dossier_site else {}
        if self.etat["etape"] == "collecte" and publication.semaine_publiee(self.semaine.id, **kw):
            print(f"{self.semaine.id} : déjà publiée, rien à faire")
            return False
        if self.etat["etape"] == "collecte":
            # PubMed date ses entrées à l'heure de la côte est des États-Unis : on attend que
            # le dimanche y soit terminé (lundi 5 h UTC) pour ne manquer aucune entrée.
            debut = datetime.combine(self.semaine.dimanche + timedelta(days=1), heure(5, 0), ZoneInfo("UTC"))
            if self.maintenant() < debut:
                print(f"{self.semaine.id} : collecte prévue à partir du lundi 5 h UTC")
                return False
        self.verifier_echeance()
        while self.etat["etape"] != "termine":
            etape = self.etat["etape"]
            continuer = getattr(self, f"etape_{etape}")()
            self.sauver()
            if not continuer:
                # Vrai si l'on attend la fin d'un lot d'IA : attendre sur place a alors un sens.
                return etape in ("tri", "redaction", "synthese")
        return False

    def verifier_echeance(self):
        """La veille doit être publiée au plus tard le jeudi 23 h (heure de Paris).

        Jusqu'au 2 décembre 2026 l'échéance était le mardi 23 h : la semaine 2026-S48, ralentie
        par le fournisseur d'IA et par les lancements de GitHub, n'a pas été publiée."""
        limite = datetime.combine(self.semaine.dimanche + timedelta(days=4), heure(23, 0), self.tz)
        if self.echeance and self.maintenant() > limite and ORDRE.index(self.etat["etape"]) < ORDRE.index("notification"):
            raise Echec(f"{self.semaine.id} : veille non publiée à l'échéance (étape {self.etat['etape']})")


def avancer_en_attendant(veille, minutes, attendre=None, horloge=time.monotonic, pas=300):
    """Fait avancer la veille et, tant qu'un lot d'IA est en cours, attend sur place puis recommence.

    GitHub ne garantit pas un lancement par heure (quatre en deux jours pour 2026-S48) : un
    lancement ne compte donc plus sur le suivant. minutes : durée maximale de l'attente ; 0 pour
    ne pas attendre, None pour attendre sans limite."""
    attendre = attendre or ia.attendre
    debut = horloge()
    en_attente = veille.avancer()
    while en_attente and (minutes is None or horloge() - debut + pas <= minutes * 60):
        attendre(pas)
        en_attente = veille.avancer()


def _sortie_github(cle, valeur):
    chemin = os.environ.get("GITHUB_OUTPUT")
    if chemin:
        with open(chemin, "a", encoding="utf-8") as f:
            f.write(f"{cle}={valeur}\n")


def main(argv=None):
    p = argparse.ArgumentParser(prog="pipeline.run")
    sous = p.add_subparsers(dest="commande", required=True)
    s = sous.add_parser("semaine")
    s.add_argument("id", nargs="?", default="")
    a = sous.add_parser("avancer")
    a.add_argument("--semaine", default="")
    a.add_argument("--sans-echeance", action="store_true",
                   help="lancement manuel : ne pas exiger une publication avant jeudi 23 h")
    a.add_argument("--sans-attente", action="store_true",
                   help="en mode lot, attend sur place la fin des lots, sans limite (utile en local)")
    a.add_argument("--attendre", type=int, default=0, metavar="MINUTES",
                   help="en mode lot, attend sur place la fin des lots pendant ce temps au plus")
    sous.add_parser("initialiser", help="écrit catalogue, réglages publics et index vide du site")
    args = p.parse_args(argv)

    cfg = charger_config()
    if args.commande == "initialiser":
        publication.initialiser_site(cfg, charger_catalogue())
        print("site/data prêt")
        return 0
    fuseau = cfg.get("publication", {}).get("fuseau", "Europe/Paris")
    demandee = (args.id if args.commande == "semaine" else args.semaine).strip()
    semaine = depuis_id(demandee) if demandee else semaine_precedente(fuseau=fuseau)

    if args.commande == "semaine":
        print(f"semaine={semaine.id}")
        return 0

    veille = Veille(semaine, cfg, echeance=not args.sans_echeance)
    try:
        avancer_en_attendant(veille, minutes=None if args.sans_attente else args.attendre)
    except Echec as e:
        veille.journal(f"ÉCHEC : {e}")
        veille.sauver()
        print(f"::error::{e}", file=sys.stderr)
        return 1
    except ia.ErreurIA as e:
        veille.journal(f"ÉCHEC IA : {e}")
        veille.sauver()
        print(f"::error::{e}", file=sys.stderr)
        return 1
    finally:
        _sortie_github("publie", "true" if veille.publie_ce_lancement else "false")
        _sortie_github("etape", veille.etat["etape"])
    return 0


if __name__ == "__main__":
    sys.exit(main())

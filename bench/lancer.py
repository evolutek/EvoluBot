#!/usr/bin/env python3
"""Runs the benchmark in parallel lanes, one per quota, and resumes from the journal after any stop.

  lancer.py run [--repetitions N] [--voie NOM] [--max-processus N]
  lancer.py etat
  lancer.py classement
  lancer.py juges
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter, defaultdict
from pathlib import Path

RACINE = Path(__file__).resolve().parent
RESULTATS = Path(os.environ.get("BENCH_RESULTATS", RACINE / "resultats"))
JOURNAL = RESULTATS / "journal.jsonl"
JUGEMENTS = RESULTATS / "jugements.jsonl"
PAUSES = RESULTATS / "pauses.json"
PROMPTFOO = ["npx", "--yes", "promptfoo@0.124.1", "eval"]

# These connections share one quota across their models; the others limit each model separately.
QUOTA_COMMUN = {"cloudflare-ai", "openrouter"}
# One judge for every model, its own family included: the panel showed no self-preference.
JUGE = "groq/qwen/qwen3.8-27b"
# Second opinions on the same stored answers, kept apart from the ranking: do the results depend on the judge?
# The comparison marks with * the cells where a judge grades its own family.
PANEL = ["zai-api/glm-4.5-flash", "groq/openai/gpt-oss-120b"]
# Main judges until mistral-large-4 left the provider's catalogue (2026-11-13). Their verdicts stay
# in the panel journal for comparison; nothing asks them again.
ANCIENS_JUGES = ["mistral/mistral-large-4"]
FAMILLES = {"ministral": "mistral", "magistral": "mistral", "codestral": "mistral", "leanstral": "mistral",
            "mistral": "mistral", "qwq": "qwen", "qwen": "qwen", "glm": "glm", "gpt-oss": "gpt-oss"}

TAILLE_LOT = 5
PAUSE_MIN_S = 60
PAUSE_MAX_S = 3600
MAX_LIMITES_PAR_EPREUVE = 5
MAX_ERREURS_PAR_EPREUVE = 3
MAX_REFUS_MODELE = 3

TROP_GROS = re.compile(r"too large|too long|context.?length|maximum context|reduce the length|exceeds? .*tokens", re.I)
LIMITE = re.compile(r"rate.?limit|quota|cooldown|too many requests|all accounts", re.I)

verrou = threading.Lock()


def epreuves():
    liste = []
    for fichier in sorted(RACINE.glob("themes/*/tests/*.yaml")):
        dossier = fichier.parents[1]
        for bloc in re.split(r"(?m)^(?=- description:)", fichier.read_text()):
            m = re.match(r"- description: *(.+)", bloc)
            if not m:
                continue
            brut = m.group(1).strip()
            if brut[0] == '"':
                description = json.loads(brut)
            elif brut[0] == "'":
                description = brut[1:-1].replace("''", "'")
            else:
                description = brut
            meta = re.search(r"capacite: *(\w+), *niveau: *(\w+)", bloc)
            liste.append({
                "description": description,
                "dossier": dossier,
                "theme": dossier.name,
                "capacite": meta.group(1),
                "niveau": meta.group(2),
                "juge": "llm-rubric" in bloc,
                # Same order for every model, so partial results compare the same cases.
                "ordre": hashlib.sha256(description.encode()).hexdigest(),
            })
    return liste


def modeles():
    return re.findall(r"(?m)^  label: (.+)$", (RACINE / "providers.yaml").read_text())


def demasquer(masque):
    """Reads the status and upstream text encoded by lib/omniroute.js."""
    brut = bytes.fromhex(masque.translate(str.maketrans("ghijklmnop", "0123456789"))).decode(errors="replace")
    code, _, texte = brut.partition(" ")
    return int(code), texte


def voie_de(modele):
    fournisseur = modele.split("/")[0]
    return fournisseur if fournisseur in QUOTA_COMMUN else modele


def famille(modele):
    return next((f for nom, f in FAMILLES.items() if nom in modele.lower()), modele)


def lire_journal(fichier=JOURNAL):
    if not fichier.exists():
        return []
    lignes = []
    for ligne in fichier.read_text().splitlines():
        try:
            lignes.append(json.loads(ligne))
        except json.JSONDecodeError:
            pass  # a line cut short by a crash; the case simply runs again
    return lignes


def noter(ligne, fichier=JOURNAL):
    ligne["date"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    with verrou, fichier.open("a") as f:
        f.write(json.dumps(ligne, ensure_ascii=False) + "\n")


class Juges:
    """Pauses for the judges, shared by every lane: cases needing a paused judge wait, the others go on."""

    def __init__(self):
        self.jusqua = defaultdict(float)
        self.suite = Counter()

    def libre(self, juge):
        return time.time() >= self.jusqua[juge]

    def limite(self, juge):
        with verrou:
            self.jusqua[juge] = time.time() + min(PAUSE_MIN_S * 2 ** self.suite[juge], PAUSE_MAX_S)
            self.suite[juge] += 1

    def reussite(self, juge):
        with verrou:
            self.suite[juge] = 0


class Voie(threading.Thread):
    def __init__(self, nom, modeles_voie, cas, faits, morts, juges, places, repetitions, etat_pauses):
        super().__init__(name=nom, daemon=True)
        self.nom = nom
        self.modeles = modeles_voie
        self.cas = cas
        self.faits = faits
        self.morts = morts
        self.juges = juges
        self.places = places
        self.repetitions = repetitions
        self.etat_pauses = etat_pauses
        self.limites = Counter()
        self.erreurs = Counter()
        self.rates = Counter()
        self.reussites = 0
        self.reussites_au_delai = {}
        self.refus = Counter()
        self.repos = {}
        self.repos_suite = Counter()
        self.pause_suite = 0
        self.reussi_depuis_pause = True
        self.cache_seul = False

    def restant(self):
        for rep in range(self.repetitions):
            vus = False
            for modele in self.modeles:
                if modele in self.morts:
                    continue
                for c in self.cas:
                    if (modele, c["description"], rep) not in self.faits:
                        vus = True
                        yield rep, modele, c
            if vus:
                return  # a repetition starts only once the previous one is finished everywhere

    def lot_suivant(self):
        restants = list(self.restant())
        if not restants:
            return None, None, []
        rep = restants[0][0]
        fait = Counter(m for (m, _, r) in self.faits if r == rep)
        par_theme = Counter((m, theme) for (m, _, r), theme in self.faits.items() if r == rep)
        maintenant = time.time()
        possibles = [
            t for t in restants
            if self.repos.get(t[1], 0) <= maintenant and (not t[2]["juge"] or self.juges.libre(self.juge_pour(t[1])))
        ]
        if not possibles:
            return rep, None, []
        # A case that already failed waits for the others, so it cannot hold them back.
        possibles = [t for t in possibles if not self.rates[(t[1], t[2]["description"], rep)]] or possibles
        # Least-served model and theme first, so that a shared quota spreads evenly over its models.
        modele = min({t[1] for t in possibles}, key=lambda m: (fait[m], m))
        du_modele = [t[2] for t in possibles if t[1] == modele]
        theme = min({c["theme"] for c in du_modele}, key=lambda n: (par_theme[(modele, n)], n))
        lot = sorted(
            (c for c in du_modele if c["theme"] == theme),
            key=lambda c: (self.limites[(k := (modele, c["description"], rep))] + self.erreurs[k], c["ordre"]),
        )
        return rep, modele, lot[:TAILLE_LOT]

    def lancer_lot(self, rep, modele, lot):
        motif = "^(" + "|".join(re.escape(c["description"]) for c in lot) + ")$"
        slug = re.sub(r"\W+", "-", self.nom)
        env = dict(
            os.environ,
            BENCH_REP=str(rep),
            BENCH_JUGE=self.juge_pour(modele),
            BENCH_REPONSES=str(RESULTATS / "reponses"),
            PROMPTFOO_CONFIG_DIR=str(RESULTATS / "promptfoo" / slug),
            PROMPTFOO_DISABLE_TELEMETRY="1",
            PROMPTFOO_DISABLE_UPDATE="1",
        )
        if self.cache_seul:
            env["BENCH_CACHE_SEUL"] = "1"
            # A panel judge may generate a long verdict at a few tokens per second.
            env["BENCH_DELAI_MS"] = "840000"
        with tempfile.TemporaryDirectory(prefix="banc-") as tmp:
            sortie = Path(tmp) / "sortie.json"
            cmd = PROMPTFOO + [
                "-c", str(lot[0]["dossier"] / "promptfooconfig.yaml"),
                "--filter-pattern", motif,
                "--filter-providers", "^" + re.escape(modele) + "$",
                "-j", "1", "--no-write", "--no-table", "--no-progress-bar", "--no-cache",
                "-o", str(sortie),
            ]
            try:
                p = subprocess.run(cmd, env=env, cwd=RACINE, capture_output=True, text=True,
                                   timeout=900 * len(lot))
            except subprocess.TimeoutExpired:
                return None, "promptfoo hors délai"
            if not sortie.exists():
                return None, (p.stderr or p.stdout)[-400:]
            return json.loads(sortie.read_text())["results"]["results"], None

    def pause(self, secondes, raison):
        with verrou:
            self.etat_pauses[self.nom] = {"jusqua": time.time() + secondes, "raison": raison[:200]}
            PAUSES.write_text(json.dumps(self.etat_pauses, ensure_ascii=False, indent=1))
        fin = time.time() + secondes
        while time.time() < fin:
            time.sleep(min(5, max(0, fin - time.time())))
        with verrou:
            self.etat_pauses.pop(self.nom, None)

    def enregistrer(self, rep, modele, c, statut, **extra):
        cle = (modele, c["description"], rep)
        self.faits[cle] = c["theme"]
        if c["juge"] and statut == "note":
            extra["juge"] = JUGE
        noter({
            "modele": modele, "description": c["description"], "rep": rep, "statut": statut,
            "theme": c["theme"], "capacite": c["capacite"], "niveau": c["niveau"], **extra,
        })

    def juge_pour(self, modele):
        return JUGE

    def juge_limite(self, modele, raison):
        self.juges.limite(self.juge_pour(modele))
        print(f"[juge {self.juge_pour(modele)}] pause : {raison}", flush=True)

    def reposer(self, modele, code, texte):
        # Only this model rests, so a lane with a shared quota keeps serving the others.
        # When the quota itself is exhausted they all come to rest in turn, which pauses the lane.
        n = self.repos_suite[modele]
        attente = min(PAUSE_MIN_S * 2 ** n, PAUSE_MAX_S)
        self.repos[modele] = time.time() + attente
        self.repos_suite[modele] = n + 1
        self.reussi_depuis_pause = False
        with verrou:
            self.etat_pauses[modele] = {"jusqua": self.repos[modele], "raison": f"{code} {texte[:150]}"}
            PAUSES.write_text(json.dumps(self.etat_pauses, ensure_ascii=False, indent=1))
        print(f"[{self.nom}] {modele} au repos {attente} s : {code} {texte[:120]}", flush=True)

    def reagir(self, rep, modele, c, code, texte):
        cle = (modele, c["description"], rep)
        if "live catalog" in texte:
            # OmniRoute's own catalogue going through a bad refresh, not something the model cannot do.
            self.reposer(modele, code, texte)
        elif TROP_GROS.search(texte) or code == 413:
            self.enregistrer(rep, modele, c, "impossible", raison=texte[:200])
        elif code == 429 or LIMITE.search(texte):
            # Counted only if the lane worked since its last rest: an exhausted quota blames no case.
            if self.reussi_depuis_pause:
                self.limites[cle] += 1
                if self.limites[cle] >= MAX_LIMITES_PAR_EPREUVE:
                    self.enregistrer(rep, modele, c, "impossible", raison="limite à chaque essai : " + texte[:150])
            self.reposer(modele, code, texte)
        elif (code in (401, 402, 403, 404) or code >= 500) and re.search(r"retry_after|reset after", texte):
            self.reposer(modele, code, texte)  # OmniRoute's upstream cooldown, not a refusal
        elif code in (401, 402, 403, 404):
            self.refus[modele] += 1
            self.reposer(modele, code, texte)
            if self.refus[modele] >= MAX_REFUS_MODELE:
                self.morts.add(modele)
                noter({"modele_mort": modele, "raison": f"{code} {texte[:200]}"})
        elif code >= 500:
            self.erreurs[cle] += 1
            if self.erreurs[cle] >= MAX_ERREURS_PAR_EPREUVE:
                self.enregistrer(rep, modele, c, "erreur", raison=f"{code} {texte[:200]}")
        else:
            self.enregistrer(rep, modele, c, "impossible", raison=f"{code} {texte[:200]}")

    def traiter(self, rep, modele, lot, resultats):
        """Returns the reason to pause this lane, if any."""
        par_description = {c["description"]: c for c in lot}
        arret = None
        sauts = {}
        vus = set()
        rendues = {(r.get("testCase") or {}).get("description") for r in resultats}
        for c in lot:
            # A case promptfoo never returns would otherwise be picked again forever.
            if c["description"] not in rendues:
                cle = (modele, c["description"], rep)
                self.erreurs[cle] += 1
                if self.erreurs[cle] >= MAX_ERREURS_PAR_EPREUVE:
                    self.enregistrer(rep, modele, c, "erreur", raison="épreuve non renvoyée par promptfoo")
        for r in resultats:
            c = par_description.get((r.get("testCase") or {}).get("description"))
            if c is None:
                continue
            cle = (modele, c["description"], rep)
            erreur = r.get("error") or ""
            notation = json.dumps(r.get("gradingResult") or {}, ensure_ascii=False)

            saut = re.search(r"BENCH_SKIP (modele|juge) ([a-p]+)", erreur + " " + notation)
            if saut:
                sauts.setdefault(saut.group(1), demasquer(saut.group(2)))
                continue
            if "BENCH_RESEAU" in erreur or "BENCH_RESEAU" in notation:
                arret = "réseau : " + (erreur or notation)[:150]
                self.rates[cle] += 1
                # A timeout blames the case only if the lane graded something else since this case's
                # previous one: while the provider is slow on everything, no case is given up.
                if "timeout" in erreur + notation and self.reussites_au_delai.get(cle) != self.reussites:
                    self.reussites_au_delai[cle] = self.reussites
                    self.erreurs[cle] += 1
                    if self.erreurs[cle] >= MAX_ERREURS_PAR_EPREUVE:
                        self.enregistrer(rep, modele, c, "erreur", raison="hors délai à chaque essai")
                continue
            m = re.search(r"BENCH_HTTP juge ([a-p]+)", erreur + " " + notation)
            if m:
                vus.add("juge")
                self.juge_limite(modele, "%d %s" % demasquer(m.group(1)))
                continue

            if "BENCH_ABSENT" in erreur:
                self.enregistrer(rep, modele, c, "erreur", raison="réponse du modèle non gardée")
                continue

            m = re.search(r"BENCH_HTTP modele ([a-p]+)", erreur)
            if m:
                vus.add("modele")
                self.reagir(rep, modele, c, *demasquer(m.group(1)))
                continue

            # A judge answer promptfoo cannot read says nothing about the model: never let it become a score.
            if re.search(r'malformed response|"No output"|Could not extract JSON', notation):
                self.erreurs[cle] += 1
                self.rates[cle] += 1
                print(f"[juge {self.juge_pour(modele)}] réponse illisible sur : {c['description'][:60]}", flush=True)
                if self.erreurs[cle] >= MAX_ERREURS_PAR_EPREUVE:
                    self.enregistrer(rep, modele, c, "erreur", raison="réponse du juge illisible")
                continue

            if erreur and r.get("failureReason") == 2:
                self.erreurs[cle] += 1
                if self.erreurs[cle] >= MAX_ERREURS_PAR_EPREUVE:
                    self.enregistrer(rep, modele, c, "erreur", raison=erreur[:200])
                continue

            usage = r.get("tokenUsage") or {}
            self.enregistrer(
                rep, modele, c, "note", reussi=bool(r.get("success")), score=r.get("score"),
                latence_ms=r.get("latencyMs"), jetons=usage.get("total"), raison=(r.get("gradingResult") or {}).get("reason", "")[:300],
            )
            self.refus[modele] = 0
            self.repos_suite[modele] = 0
            self.reussi_depuis_pause = True
            self.reussites += 1
            if c["juge"]:
                self.juges.reussite(self.juge_pour(modele))
        if "juge" in sauts and "juge" not in vus:
            self.juge_limite(modele, f"{sauts['juge'][0]} {sauts['juge'][1][:280]}")
        if "modele" in sauts and "modele" not in vus:
            self.reagir(rep, modele, lot[0], *sauts["modele"])
        return arret

    def run(self):
        while True:
            rep, modele, lot = self.lot_suivant()
            if rep is None:
                print(f"[{self.nom}] terminé", flush=True)
                return
            if not lot:
                self.pause(PAUSE_MIN_S, "en attente du juge ou d'un modèle au repos")
                continue
            with self.places:
                resultats, panne = self.lancer_lot(rep, modele, lot)
            if panne is not None:
                print(f"[{self.nom}] panne : {panne}", flush=True)
                self.pause(PAUSE_MIN_S, panne)
                continue
            arret = self.traiter(rep, modele, lot, resultats)
            print(f"[{self.nom}] {modele} {lot[0]['theme']} : {len(lot)} épreuves" + (f", pause : {arret}" if arret else ""), flush=True)
            if arret:
                attente = min(PAUSE_MIN_S * 2 ** self.pause_suite, PAUSE_MAX_S)
                self.pause_suite += 1
                self.reussi_depuis_pause = False
                self.pause(attente, arret)
            else:
                self.pause_suite = 0


class VoieJuge(Voie):
    """Grades again, with one panel judge, the answers the main lanes have already scored, from the stored answers only."""

    def __init__(self, juge, cas, juges, places, etat_pauses):
        faits = {(l["modele"], l["description"], l["rep"]): l["theme"]
                 for l in lire_journal(JUGEMENTS) if l.get("juge") == juge}
        super().__init__(f"juge {juge}", [], cas, faits, set(), juges, places, 1, etat_pauses)
        self.juge = juge
        self.cache_seul = True
        self.par_description = {c["description"]: c for c in cas if c["juge"]}

    def juge_pour(self, modele):
        return self.juge

    def restant(self):
        for l in lire_journal():
            c = self.par_description.get(l.get("description"))
            if c and l["statut"] == "note" and (l["modele"], l["description"], l["rep"]) not in self.faits:
                yield l["rep"], l["modele"], c

    def lot_suivant(self):
        rep, modele, lot = super().lot_suivant()
        # The main lanes keep adding answers to grade: this lane waits for them instead of ending.
        return (0, None, []) if rep is None else (rep, modele, lot)

    def enregistrer(self, rep, modele, c, statut, **extra):
        self.faits[(modele, c["description"], rep)] = c["theme"]
        noter({
            "juge": self.juge, "modele": modele, "description": c["description"], "rep": rep, "statut": statut,
            "theme": c["theme"], "capacite": c["capacite"], "niveau": c["niveau"], **extra,
        }, JUGEMENTS)


def verifier_bac_a_sable():
    # A grader failure counts as a wrong answer: without this, a broken sandbox would score every code case 0.
    try:
        p = subprocess.run(["bwrap", "--unshare-all", "--ro-bind", "/", "/", "--proc", "/proc", "true"],
                           capture_output=True, text=True, timeout=30)
    except OSError as e:
        sys.exit(f"bac à sable indisponible : {e}")
    if p.returncode != 0:
        sys.exit(f"bac à sable indisponible : {p.stderr.strip()}")


def run(args):
    for variable in ("OMNIROUTE_URL", "OMNIROUTE_BENCH_KEY"):
        if variable not in os.environ:
            sys.exit(f"{variable} manquant")
    verifier_bac_a_sable()
    RESULTATS.mkdir(exist_ok=True)
    cas = sorted(epreuves(), key=lambda c: c["ordre"])
    faits = {}
    morts = set()
    for ligne in lire_journal():
        if "modele_mort" in ligne:
            morts.add(ligne["modele_mort"])
        else:
            faits[(ligne["modele"], ligne["description"], ligne["rep"])] = ligne["theme"]
    voies = defaultdict(list)
    for modele in modeles():
        voies[voie_de(modele)].append(modele)
    if args.voie:
        voies = {n: m for n, m in voies.items() if n in args.voie}
    print(f"{len(cas)} épreuves, {sum(map(len, voies.values()))} modèles, {len(voies)} voies, {len(faits)} résultats déjà acquis", flush=True)
    juges = Juges()
    places = threading.Semaphore(args.max_processus)
    etat_pauses = {}
    fils = [
        Voie(n, m, cas, {cle: t for cle, t in faits.items() if cle[0] in m}, morts, juges, places, args.repetitions, etat_pauses)
        for n, m in voies.items()
    ]
    fils += [VoieJuge(j, cas, juges, places, etat_pauses) for j in PANEL if not args.voie]
    for f in fils:
        f.start()
    for f in fils:
        f.join()


def etat(_):
    lignes = lire_journal()
    total = len(epreuves())
    par_modele = defaultdict(Counter)
    morts = {}
    for l in lignes:
        if "modele_mort" in l:
            morts[l["modele_mort"]] = l["raison"]
        else:
            par_modele[l["modele"]][l["statut"]] += 1
    pauses = json.loads(PAUSES.read_text()) if PAUSES.exists() else {}
    print(f"{'modèle':50} {'fait':>9}  notés impossibles erreurs")
    for modele in modeles():
        c = par_modele[modele]
        fin = f"  MORT : {morts[modele][:60]}" if modele in morts else ""
        p = next((x for x in (pauses.get(modele), pauses.get(voie_de(modele))) if x and x["jusqua"] > time.time()), None)
        if p:
            fin = f"  pause {int(p['jusqua'] - time.time())} s : {p['raison'][:60]}"
        print(f"{modele:50} {sum(c.values()):4}/{total:<4}  {c['note']:5} {c['impossible']:11} {c['erreur']:7}{fin}")
    a_juge = {c["description"] for c in epreuves() if c["juge"]}
    a_juger = sum(l.get("statut") == "note" and l["description"] in a_juge for l in lignes)
    faits = Counter(l["juge"] for l in lire_journal(JUGEMENTS))
    print("\npanel de juges (sur les épreuves déjà notées par le juge principal)")
    for juge in PANEL:
        p = pauses.get(f"juge {juge}")
        fin = f"  pause {int(p['jusqua'] - time.time())} s" if p and p["jusqua"] > time.time() else ""
        print(f"{juge:50} {faits[juge]:5}/{a_juger:<5}{fin}")


def classement(_):
    notes = defaultdict(list)
    latences = defaultdict(list)
    for l in lire_journal():
        if "modele_mort" in l or l["statut"] == "erreur":
            continue
        score = (l.get("score") or 0) if l["statut"] == "note" else 0
        notes[(l["theme"], l["niveau"], l["modele"])].append(score)
        notes[(l["theme"], "tous", l["modele"])].append(score)
        if l.get("latence_ms"):
            latences[l["modele"]].append(l["latence_ms"])
    total = Counter((c["theme"], c["niveau"]) for c in epreuves())
    for (theme, niveau), n in list(total.items()):
        total[(theme, "tous")] += n
    sortie = ["# Classement du banc d'essai", "", "Généré par `lancer.py classement`. Une épreuve impossible (modèle incapable de la traiter) compte 0 ; la couverture dit combien d'épreuves sont déjà passées.", ""]
    for theme, niveau in sorted(total):
        rangs = sorted(
            ((sum(s) / len(s), m, len(s)) for (t, n, m), s in notes.items() if (t, n) == (theme, niveau)),
            key=lambda r: -r[0],
        )
        if not rangs:
            continue
        sortie += [f"## {theme}, {niveau}", "", "| Rang | Modèle | Score /100 | Couverture | Latence médiane |", "|---|---|---|---|---|"]
        for i, (score, m, n) in enumerate(rangs, 1):
            lat = f"{statistics.median(latences[m]) / 1000:.1f} s" if latences[m] else "—"
            sortie.append(f"| {i} | {m} | {score * 100:.0f} | {n}/{total[(theme, niveau)]} | {lat} |")
        sortie.append("")
    RESULTATS.mkdir(exist_ok=True)
    (RESULTATS / "classement.md").write_text("\n".join(sortie))
    print("\n".join(sortie))


def juges(_):
    """Agreement of each panel judge with the main one, on the same answers, and the ranking each would give."""
    principal = {(l["modele"], l["description"], l["rep"]): l for l in lire_journal()
                 if l.get("statut") == "note" and l["description"] in {c["description"] for c in epreuves() if c["juge"]}}
    panel = defaultdict(dict)
    for l in lire_journal(JUGEMENTS):
        if l.get("statut") == "note":
            panel[l["juge"]][(l["modele"], l["description"], l["rep"])] = l
    print(f"{len(principal)} épreuves à juge notées par le juge principal\n")
    print(f"{'juge':32} {'notées':>7} {'même verdict':>13} {'écart moyen':>12}")
    for juge in PANEL + ANCIENS_JUGES:
        communs = [k for k in panel[juge] if k in principal]
        if not communs:
            print(f"{juge:32} {0:7}")
            continue
        accord = sum(panel[juge][k]["reussi"] == principal[k]["reussi"] for k in communs) / len(communs)
        ecart = statistics.mean(abs((panel[juge][k]["score"] or 0) - (principal[k]["score"] or 0)) for k in communs)
        print(f"{juge:32} {len(communs):7} {accord * 100:12.0f} % {ecart * 100:11.0f}")
    print("\nScore moyen des épreuves à juge, par juge contre le juge principal, sur les mêmes épreuves (* : le juge note sa propre famille ; — : pas encore jugé)\n")
    modeles_vus = sorted({k[0] for k in principal})
    print(f"{'modèle':46} {'principal':>9} " + " ".join(f"{j.split('/')[-1][:12]:>12}" for j in PANEL + ANCIENS_JUGES))
    for m in modeles_vus:
        cellules = []
        for juge in PANEL + ANCIENS_JUGES:
            communs = [k for k in panel[juge] if k[0] == m and k in principal]
            soi = "*" if famille(juge) == famille(m) else " "
            cellules.append(f"{statistics.mean(panel[juge][k]['score'] or 0 for k in communs) * 100:4.0f}{soi}vs {statistics.mean(principal[k]['score'] or 0 for k in communs) * 100:3.0f}" if communs else "—")
        tous = [principal[k]["score"] or 0 for k in principal if k[0] == m]
        print(f"{m[:46]:46} {statistics.mean(tous) * 100:9.0f} " + " ".join(f"{x:>12}" for x in cellules))


def changer_juge(_):
    """Aligns the journals on JUGE after it replaced another main judge. Run it with the benchmark stopped.

    Each graded case takes the verdict JUGE gave it as a panel judge, and its former verdict moves to the
    panel journal under its judge's name. A case JUGE has not graded leaves the journal and is graded again.
    """
    a_juge = {c["description"] for c in epreuves() if c["juge"]}
    cle = lambda l: (l["modele"], l["description"], l["rep"])
    jugements = lire_journal(JUGEMENTS)
    du_juge = {cle(l): l for l in jugements if l["juge"] == JUGE and l["statut"] == "note"}
    deja = {(l["juge"], cle(l)) for l in jugements}
    journal, repris, a_refaire = [], 0, 0
    panel = [l for l in jugements if l["juge"] != JUGE]
    for l in lire_journal():
        if l.get("statut") != "note" or l["description"] not in a_juge or l.get("juge") == JUGE:
            journal.append(l)
            continue
        # Lines written before the judge was recorded: gpt-oss-120b graded Mistral's models, mistral-large-4 the rest.
        ancien = l.get("juge") or ("groq/openai/gpt-oss-120b" if l["modele"].startswith("mistral/") else ANCIENS_JUGES[0])
        if (ancien, cle(l)) not in deja:
            panel.append({**l, "juge": ancien})
        nouveau = du_juge.get(cle(l))
        if nouveau is None:
            a_refaire += 1
            continue
        journal.append({**l, "juge": JUGE, **{k: nouveau.get(k) for k in ("reussi", "score", "raison")}})
        repris += 1
    if not repris and not a_refaire:
        print("rien à changer")
        return
    jour = time.strftime("%Y-%m-%dT%H%M%S")
    for fichier, lignes in ((JOURNAL, journal), (JUGEMENTS, panel)):
        shutil.copy2(fichier, fichier.with_name(f"{fichier.stem}-avant-{jour}.jsonl"))
        provisoire = fichier.with_suffix(".tmp")
        provisoire.write_text("".join(json.dumps(l, ensure_ascii=False) + "\n" for l in lignes))
        provisoire.replace(fichier)
    print(f"{repris} verdicts repris de {JUGE}, {a_refaire} épreuves à rejuger")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sous = parser.add_subparsers(dest="commande", required=True)
    r = sous.add_parser("run")
    r.add_argument("--repetitions", type=int, default=1)
    r.add_argument("--voie", action="append")
    r.add_argument("--max-processus", type=int, default=8)
    r.set_defaults(fn=run)
    sous.add_parser("etat").set_defaults(fn=etat)
    sous.add_parser("classement").set_defaults(fn=classement)
    sous.add_parser("juges").set_defaults(fn=juges)
    sous.add_parser("changer-juge").set_defaults(fn=changer_juge)
    args = parser.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()

# Banc d'essai

Les épreuves du [banc d'essai](../docs/llm/banc-essai.md), pour [promptfoo](https://github.com/promptfoo/promptfoo). Toutes les données sont **fictives** : le club « Mécanova » de [fixtures/club-fictif.md](fixtures/club-fictif.md) n'existe pas, ses membres non plus.

## Organisation

| Chemin | Contenu |
|---|---|
| `themes/<lettre>-<thème>/promptfooconfig.yaml` | un thème : son prompt système, ses outils s'il en a, ses épreuves |
| `themes/<lettre>-<thème>/tests/<capacité>.yaml` | les épreuves d'une capacité, trois niveaux (`facile`, `moyen`, `difficile`) |
| `fixtures/` | données fictives partagées : le club, ses membres, ses mails, ses salons |
| `providers.yaml` | les modèles à comparer, générés depuis OmniRoute par `models.sh` |
| `juge.yaml` | le juge des rubriques ; `lancer.py` choisit son modèle |
| `lancer.py` | lance le banc par voies, le reprend, donne l'état et le classement |
| `lib/omniroute.js` | le fournisseur promptfoo vers OmniRoute |

Chaque épreuve porte ses métadonnées : `theme`, `capacite` (par exemple `A2`), `niveau`. Le classement se calcule en les regroupant.

## Lancer

Depuis un poste d'administrateur, tunnel ouvert vers OmniRoute (`ssh -i ~/.ssh/<sa clé> -N -L 20128:127.0.0.1:20128 grand-conseil@evo-serv1`, détails dans [infra](https://github.com/evolutek/infra), page `docs/omniroute.md`), avec la clé du banc créée dans OmniRoute (connexions : toutes, puisque les données sont fictives) :

```sh
export OMNIROUTE_URL=http://127.0.0.1:20128/v1
export OMNIROUTE_BENCH_KEY=…   # lue dans le trousseau au lancement, jamais écrite dans un fichier
./models.sh                    # régénère providers.yaml : les modèles de texte de nos connexions
./lancer.py run                # jusqu'à la fin, sur plusieurs jours ; se relance sans rien perdre
./lancer.py etat               # où en est chaque modèle, et les pauses en cours
./lancer.py classement         # classement par thème et par niveau, à tout moment
./lancer.py juges              # accord des juges du panel avec le juge principal
./lancer.py changer-juge       # aligne les journaux après un changement de juge principal
```

Le code écrit par les modèles (thème G) tourne dans un bac à sable, sans quoi il pourrait lire ou effacer les fichiers du poste : il faut `bwrap` (bubblewrap), et le banc refuse d'exécuter ce code sans lui.

## Comment le banc avance

Les offres gratuites limitent les appels, et chaque fournisseur à sa façon. `lancer.py` est fait pour qu'une limite n'arrête jamais le reste :

- **Une voie par quota.** Un modèle a sa propre voie chez les fournisseurs qui comptent par modèle (Groq, Z.ai, Mistral) ; Cloudflare et OpenRouter, au quota commun, ont une seule voie pour tous leurs modèles. Une voie en pause ne retient pas les autres.
- **Pas d'attente dans promptfoo.** Son fournisseur OpenAI patiente plusieurs minutes sur un 429 ; [`lib/omniroute.js`](lib/omniroute.js) fait un seul essai et rend la main. Le modèle limité se met alors au repos (1 min, puis le double, jusqu'à 1 h) et réessaie seul : il repart dès que le quota revient, sans connaître l'heure de sa remise à zéro. Sa voie continue avec ses autres modèles ; si le quota commun est épuisé, ils se mettent au repos à leur tour.
- **Reprise.** Chaque résultat s'ajoute à `journal.jsonl` dès qu'il est connu. Après un arrêt, une panne de tunnel ou une mise en veille, `run` repart de ce qui manque. Les réponses des modèles sont gardées (`reponses/`) : rejouer une épreuve dont le juge a échoué ne dépense pas de quota.
- **Même ordre pour tous.** Les épreuves passent dans le même ordre mélangé pour tous les modèles, et les modèles d'une voie à tour de rôle : un classement partiel compare déjà les mêmes épreuves.
- **Le juge a ses pauses.** Si le juge est limité, seules les épreuves qui ont besoin de lui attendent.

Une épreuve se termine dans l'un de ces états :

| État | Sens | Dans le classement |
|---|---|---|
| `note` | passée et notée | son score |
| `impossible` | refusée pour de bon (prompt trop long, format non pris en charge) | 0 : le modèle ne sait pas le faire |
| `erreur` | panne qui persiste après 3 essais, y compris un dépassement de délai quand le reste de la voie répond | ignorée |

Un modèle qui répond 401, 402, 403 ou 404 trois fois de suite est noté mort et écarté, sauf si OmniRoute annonce une remise à zéro (`retry_after`) : ce modèle se met alors au repos seul, sans retenir sa voie. Il en va de même pour une erreur 5xx avec remise à zéro annoncée. Pour le retester, retirer sa ligne `modele_mort` du journal.

## Panel de juges

Le classement repose sur un seul juge principal, `qwen3.8-27b`, qui note tous les modèles, sa propre famille comprise. Pour savoir si les notes dépendent du juge, un panel (`PANEL` dans `lancer.py` : `glm-4.5-flash`, `gpt-oss-120b`) renote les mêmes réponses, déjà gardées : il ne réinterroge jamais les modèles testés. Chaque juge du panel a sa voie et son journal (`jugements.jsonl`), et ne compte pas dans le classement.

`./lancer.py juges` donne, pour chaque juge, la part de verdicts identiques au juge principal, l'écart moyen de score, et le score qu'il donne à chaque modèle. Une étoile marque un juge qui note sa propre famille.

Jusqu'au 13 novembre 2026, le juge principal était `mistral-large-4` (et `gpt-oss-120b` pour les modèles de Mistral). Ce modèle a quitté le catalogue du fournisseur avant la fin du banc. `qwen3.8-27b`, qui avait déjà renoté toutes les réponses dans le panel avec le même verdict dans 89 % des cas, l'a remplacé. Les verdicts de l'ancien juge restent dans `jugements.jsonl` et dans la comparaison.

Pour changer de juge principal : modifier `JUGE`, arrêter le banc, puis lancer `./lancer.py changer-juge`. Chaque épreuve reprend le verdict que le nouveau juge lui a donné dans le panel, l'ancien verdict passe dans `jugements.jsonl`, et une épreuve que le nouveau juge n'a pas notée est rejugée. Les deux journaux sont sauvegardés avant.

Les résultats vont dans `resultats/`, ou dans le dossier donné par `BENCH_RESULTATS`. Ils ne contiennent que des données fictives. `--repetitions N` rejoue tout N fois, une fois le passage précédent terminé partout ; `--voie NOM` limite le lancement à une voie.

## Écrire une épreuve

- Une capacité, un fichier, trois niveaux au moins.
- Vérification automatique quand c'est possible (`equals`, `contains`, `is-json`, `javascript`) ; sinon une rubrique `llm-rubric` précise, qui dit ce qui vaut des points et ce qui en retire.
- Les noms, mails, numéros et adresses viennent de `fixtures/` ou sont inventés de façon évidente (domaine `mecanova.example`, numéros `06 00 00 00 xx`).

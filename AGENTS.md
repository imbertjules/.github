# .github, workflows réutilisables — guide pour les assistants de code

Dépôt des workflows GitHub Actions réutilisables, appelés par les dépôts de
sites. Il n'en contient qu'un pour l'instant : `deploy-o2switch`, la mise en
production d'un site par FTPS avec contrôle et retour arrière. Le détail
(étapes, exemple d'appel, limites connues) est dans `README.md` ; ne le lire
que si la tâche le demande.

## Où est quoi

| Chemin | Rôle |
|---|---|
| `.github/workflows/deploy-o2switch.yml` | workflow réutilisable (`workflow_call`) : entrées, construction selon `techno`, appel du script |
| `scripts/deploy_o2switch.py` | envoi FTPS dans `releases/<sha>/`, bascule de la racine servie, `version.txt`, contrôle, retour arrière, purge des anciennes releases |
| `README.md` | mode d'emploi et exemple d'appel depuis un dépôt de site |

## Vérifier un changement

Aucun test automatisé dans ce dépôt, et aucun workflow qui s'y déclenche : le
workflow ne tourne que lorsqu'un autre dépôt l'appelle. Le seul essai prévu est
l'entrée `simuler_echec_controle: true`, à n'utiliser que sur une cible de
test (voir `README.md`). Dire clairement qu'un changement n'a pas été essayé.

## Règles du projet

- Les dépôts de sites appellent ce workflow sur `@main` : tout changement
  fusionné ici s'applique à leur prochaine mise en production. Ne pas renommer
  ni retirer une entrée (`inputs`) sans garder la compatibilité.
- Dans un dépôt de site, une fusion vers la branche `prod` vaut mise en
  production. Un assistant ne pousse jamais sur `prod` : il ouvre une pull
  request vers la branche de travail.
- Les identifiants FTP sont des secrets du dépôt appelant (`FTP_HOST`,
  `FTP_USER`, `FTP_PASSWORD`) : jamais de valeur dans ce dépôt ni dans les
  journaux.
- Transport : FTPS explicite, pas de SSH ni de rsync.
- Les entrées `releases/`, `cgi-bin/`, `.well-known/`, `.htaccess` et
  `.htpasswd` de la racine distante ne doivent jamais être touchées.
- Le contrôle (page d'accueil en 200 et `version.txt` égal au sha) et le retour
  à la release précédente en cas d'échec doivent rester en place.
- Commentaires, README et messages de commit en français.

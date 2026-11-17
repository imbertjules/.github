# .github — workflows réutilisables de l'usine

## `deploy-o2switch` — mise en production o2switch

Une fusion vers la branche **`prod`** d'un dépôt de production vaut accord de mise
en production (décision de Jules, 16/11/2026). Personne d'autre que Jules ne pousse
sur `prod` : un agent ouvre une PR vers la branche d'atelier, Jules fusionne.

Le workflow envoie le site chez o2switch **par FTPS explicite (port 21)** — le SSH
est filtré par IP source chez o2switch, donc pas de rsync, pas de clé SSH. Les
secrets d'un dépôt sont `FTP_HOST`, `FTP_USER`, `FTP_PASSWORD`.

### Ce qu'il fait

1. construit le site selon `techno` (`static` : rien à faire, `node` : `npm ci` + `npm run build`, `php` : rien) ;
2. envoie le dossier `dossier_source` dans `releases/<sha>/` du compte FTP ;
3. bascule la **racine servie** (`remote_path`) sur cette release — un FTP ne sait
   pas créer de lien symbolique, « current » c'est donc le dossier racine lui-même ;
4. écrit `version.txt` = sha (racine servie et release) ;
5. contrôle : page d'accueil HTTP 200 **et** `version.txt` == sha ;
6. en cas d'échec : remet la release précédente en place, re-contrôle, puis échoue ;
7. ne garde que les `garder` dernières releases (5 par défaut).

### Appel depuis un dépôt de site

```yaml
name: mise en prod o2switch
on:
  push:
    branches: [prod]
concurrency:
  group: prod-o2switch
  cancel-in-progress: false
jobs:
  deploy:
    uses: imbertjules/.github/.github/workflows/deploy-o2switch.yml@main
    with:
      techno: node
      dossier_source: dist
      remote_path: mon-domaine.fr        # relatif à la racine du compte FTP
      base_url: https://www.mon-domaine.fr/
    secrets: inherit
```

`secrets: inherit` fonctionne si les trois secrets sont posés sur le dépôt.
`remote_path` vaut `.` quand le compte FTP est déjà enraciné sur le site.

### Tester le retour arrière

`simuler_echec_controle: true` fausse volontairement `version.txt` après la bascule :
le contrôle échoue pour de vrai, la release précédente est remise en place et le job
échoue. À n'utiliser que sur une cible de test (`remote_path: mon-domaine.fr/cd-test`).

### Limites connues

- Pas de lien symbolique en FTP : la bascule réécrit la racine servie (petit temps
  de mélange possible entre deux fichiers, quelques secondes).
- Les entrées `releases/`, `cgi-bin/`, `.well-known/`, `.htaccess`, `.htpasswd` de la
  racine ne sont jamais touchées.
- Les sites PHP servis par Passenger, les applications Node/Python (lumina, voxwrist)
  et le Matomo ne passent pas par ce workflow : ce ne sont pas des sites statiques.

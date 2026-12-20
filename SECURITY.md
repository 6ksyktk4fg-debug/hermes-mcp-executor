# Security Policy

## Portée

Ce projet expose un agent Hermes (exécution de commandes, accès fichiers) via
MCP/HTTP. Une mauvaise configuration peut donner un accès complet à l'hôte :

- gardez le service sur **loopback** et derrière un tunnel/réseau privé chiffré ;
- utilisez un **jeton Bearer fort** (fichier `HERMES_TOKEN_FILE`, hors du dépôt) ;
- ne commitez jamais de jetons, clés privées, certificats ou fichiers `.env`.

## Signaler une vulnérabilité

Merci de ne pas ouvrir d'issue publique. Utilisez le **signalement privé de
GitHub** (« Private vulnerability reporting », onglet Security → Report a
vulnerability) ; à défaut, contactez le mainteneur via le profil du compte en
restant volontairement générique. Correctifs visés sous 14 jours selon
gravité.
